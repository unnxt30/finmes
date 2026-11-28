"""Generate hledger journal entries from parsed Txn records.

Deterministic write path: the journal is derived state, regenerable from raw
SMS + the mapping table. Dedup state lives in the journal itself as key: tags.
"""

import hashlib
import fcntl
import os
import re
import tomllib
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

from finmes.parser import Txn, parse


@dataclass
class Mappings:
    """Ask-once mapping tables from mappings.toml.

    accounts: masked bank id (as it appears in SMS) -> hledger account
    senders:  SMS sender-id prefix -> hledger account (for SMS with no account number)
    payees:   exact payee string -> hledger account; an assets:/liabilities:
              target makes the entry a transfer leg, no special casing.
    """

    accounts: dict[str, str] = field(default_factory=dict)
    senders: dict[str, str] = field(default_factory=dict)
    markers: dict[str, str] = field(default_factory=dict)
    payees: dict[str, str] = field(default_factory=dict)

    @classmethod
    def loads(cls, text: str) -> "Mappings":
        data = tomllib.loads(text)
        return cls(
            accounts=data.get("accounts", {}),
            senders=data.get("senders", {}),
            markers=data.get("markers", {}),
            payees=data.get("payees", {}),
        )

    @classmethod
    def load(cls, path: Path) -> "Mappings":
        return cls.loads(Path(path).read_text())

    def source_account(self, txn: Txn, sender: str) -> str:
        """The bank/card account the money moved through."""
        if txn.account and txn.account in self.accounts:
            return self.accounts[txn.account]
        for prefix, account in self.senders.items():
            if sender.startswith(prefix):
                return account
        # iOS-automation payloads carry no real sender; match raw text instead.
        for marker, account in self.markers.items():
            if marker in txn.raw:
                return account
        return "assets:bank:unknown"

    def target_account(self, payee: str, direction: str, *, amount: Decimal | None = None,
                       currency: str = "INR", received_at: datetime | None = None) -> str:
        """The category (or transfer) account for the other side of the entry."""
        if payee in self.payees:
            return self.payees[payee]
        if (direction == "debit" and currency == "INR" and amount is not None
                and 0 < amount < 100 and received_at is not None):
            at = received_at.time()
            if time(9) <= at < time(12) or time(15) <= at < time(20):
                return "expenses:transport:commuting"
        return "expenses:unknown" if direction == "debit" else "income:unknown"


# Deterministic descriptions for SMS that name no counterparty (card payment
# confirmations, cashback, reversals). Checked in order against the raw text.
_SYNTH_PAYEES = [
    ("CASHBACK SBI Card", "SBI Card cashback"),
    ("credited to your SBI Credit Card", "SBI Card payment"),
    ("ICICI Bank Credit Card", "ICICI credit card payment"),
    ("as reversal", "UPI reversal"),
    # IOB debit SMS never name the counterparty; a distinct payee keeps them
    # mappable (vs an "unknown" bucket shared across SMS types).
    ("Debited to SB-", "IOB debit"),
]


def synthesize_payee(txn: Txn) -> str:
    for marker, payee in _SYNTH_PAYEES:
        if marker in txn.raw:
            return payee
    return "unknown"


def _fmt_amount(txn: Txn) -> str:
    amt = txn.amount.quantize(Decimal("0.01"))
    return f"₹{amt}" if txn.currency == "INR" else f"{amt} {txn.currency}"


def _location_tags(location) -> str:
    """', lat:X, lon:Y' rendered into the tag comment, or ''. The iOS shortcut
    sends lat/lon as strings; coerce and round to 5 decimals (~1 m)."""
    if not location:
        return ""
    try:
        lat = round(float(location["lat"]), 5)
        lon = round(float(location["lon"]), 5)
    except (KeyError, TypeError, ValueError):
        return ""
    return f", lat:{lat}, lon:{lon}"


def render_entry(txn: Txn, sender: str, mappings: Mappings, location=None,
                 received_at: datetime | None = None) -> str:
    """One hledger entry. The amount sits on the account money flowed INTO:
    the category account for debits, the bank/card account for credits."""
    payee = txn.counterparty or synthesize_payee(txn)
    source = mappings.source_account(txn, sender)
    target = mappings.target_account(payee, txn.direction, amount=txn.amount,
                                     currency=txn.currency, received_at=received_at)
    tags = f"key:{dedup_key(txn)}, channel:{txn.channel}"
    if txn.ref:
        tags += f", ref:{txn.ref}"
    if received_at is not None:
        tags += f", time:{received_at:%H:%M}"
    tags += _location_tags(location)
    amount = _fmt_amount(txn)
    if txn.direction == "debit":
        first, second = f"{target}  {amount}", source
    else:
        first, second = f"{source}  {amount}", target
    return (
        f"{txn.date.isoformat()} {payee}  ; {tags}\n"
        f"    {first}\n"
        f"    {second}\n"
    )


_KEY_RE = re.compile(r"\bkey:([^\s,]+)")


def existing_keys(journal_dir: Path) -> set[str]:
    """Dedup state = key: tags already in the journal. No sidecar files."""
    keys: set[str] = set()
    for path in Path(journal_dir).glob("*.journal"):
        # macOS archive transfers can create binary ._*.journal metadata.
        # Match hledger's normal include behavior by skipping hidden files.
        if path.name.startswith(".") or not path.is_file():
            continue
        keys.update(_KEY_RE.findall(path.read_text()))
    return keys


@contextmanager
def journal_lock(journal_dir: Path):
    """Serialize append and historical rewrite across host and container."""
    fd = os.open(journal_dir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@dataclass
class Summary:
    added: int = 0
    duplicate: int = 0
    unparsed: int = 0
    unknown_payees: set[str] = field(default_factory=set)


def ingest(
    records: Iterable[tuple[str, str, date, dict | None] |
                      tuple[str, str, date, dict | None, datetime | None]],
    journal_dir: Path,
    mappings: Mappings,
) -> Summary:
    """Parse (sender, body, received, location) records and append new entries
    to <year>.journal files. Idempotent: entries whose dedup key is already in
    the journal (or earlier in the same batch) are skipped."""
    journal_dir = Path(journal_dir)
    with journal_lock(journal_dir):
        return _ingest_locked(records, journal_dir, mappings)


def _ingest_locked(records, journal_dir: Path, mappings: Mappings) -> Summary:
    seen = existing_keys(journal_dir)
    summary = Summary()
    for record in records:
        sender, body, received, location = record[:4]
        received_at = record[4] if len(record) == 5 else None
        txn = parse(sender, body, received=received)
        if txn is None:
            summary.unparsed += 1
            continue
        key = dedup_key(txn)
        if key in seen:
            summary.duplicate += 1
            continue
        seen.add(key)
        payee = txn.counterparty or synthesize_payee(txn)
        if mappings.target_account(payee, txn.direction, amount=txn.amount,
                                   currency=txn.currency, received_at=received_at) in {
                                       "expenses:unknown", "income:unknown"}:
            summary.unknown_payees.add(payee)
        year_file = journal_dir / f"{txn.date.year}.journal"
        with year_file.open("a") as f:
            if year_file.stat().st_size:
                f.write("\n")
            f.write(render_entry(txn, sender, mappings, location=location,
                                 received_at=received_at))
        summary.added += 1
    return summary


def dedup_key(txn: Txn) -> str:
    """Stable identity for a parsed SMS: <ref-or-hash>.<masked-acct>.<direction>.

    Ref alone is not unique — self-transfers emit two SMS (debit + credit legs)
    sharing one UPI/IMPS ref. The masked account is the raw SMS value, not the
    mapped hledger account, so keys survive mapping changes.
    """
    if txn.ref:
        ident = txn.ref
    else:
        ident = hashlib.sha1(f"{txn.date.isoformat()}|{txn.raw}".encode()).hexdigest()[:12]
    return f"{ident}.{txn.account or 'na'}.{txn.direction}"
