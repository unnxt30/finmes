"""Recover payment channels for existing journal entries from parsed SMS."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path

from finmes.categories import HEADER_RE, KEY_RE, _save_journal_updates
from finmes.journal import _fmt_amount, dedup_key, journal_lock
from finmes.parser import parse

CHANNEL_TAG = re.compile(r"(?:^|,)\s*channel:\S+")


def tag_payment_channels(
    journal_dir: Path,
    records: Iterable[tuple[str, str, date, dict | None, datetime | None]],
    *,
    apply: bool = False,
) -> Counter[str]:
    """Add channel tags to exact matches while preserving postings and existing tags."""
    channels = defaultdict(set)
    for sender, body, received, _, _ in records:
        if txn := parse(sender, body, received):
            channels[dedup_key(txn), txn.date.isoformat(), _fmt_amount(txn)].add(txn.channel)

    counts: Counter[str] = Counter()
    updates = {}
    with journal_lock(journal_dir):
        for path in sorted(journal_dir.glob("[0-9][0-9][0-9][0-9].journal")):
            blocks = path.read_text().split("\n\n")
            changed = False
            for index, block in enumerate(blocks):
                header, sep, postings = block.partition("\n")
                match = HEADER_RE.match(header)
                if not match or not (key := KEY_RE.search(match[3])):
                    continue
                if CHANNEL_TAG.search(match[3]):
                    counts["already tagged"] += 1
                    continue
                # Finmes posts the explicit amount on the first account for
                # both debits and credits, regardless of its current category.
                first_posting = postings.partition("\n")[0].strip().split(maxsplit=1)
                amount = first_posting[1] if len(first_posting) == 2 else ""
                matching = channels.get((key[1], match[1], amount), set())
                if len(matching) != 1:
                    counts["ambiguous" if matching else "no matching alert"] += 1
                    continue
                channel = next(iter(matching))
                blocks[index] = f"{header}, channel:{channel}{sep}{postings}"
                counts["tagged"] += 1
                changed = True
            if changed:
                updates[path] = "\n\n".join(blocks)
        if apply and updates:
            _save_journal_updates(journal_dir, updates)
    return counts
