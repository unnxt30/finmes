"""Deterministic hledger reports for clearly scoped spending questions."""

import calendar
import csv
import re
import subprocess
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

MONTHS = {name.lower(): number for names in (calendar.month_name, calendar.month_abbr)
          for number, name in enumerate(names) if number}
MONTHS["sept"] = 9
START_MONTH = re.compile(r"\b(from|since)\s+([a-z]+)\s+(\d{4})\b", re.I)
TO_TODAY = re.compile(r"\s+(?:(?:through|until|till|to)\s+(?:today|now)|onwards?)\b", re.I)


def monthly_upi_start(question: str, today: date) -> date | None:
    """Recognize monthly UPI spending requests with a named starting month."""
    if not (re.search(r"\bupi\b", question, re.I)
            and re.search(r"\b(?:monthly|(?:each|per|by) month|month by month)\b", question, re.I)
            and re.search(r"\b(?:expenses?|spend(?:ing)?|spent)\b", question, re.I)):
        return None
    match = START_MONTH.search(question)
    if not match or not (month := MONTHS.get(match[2].lower())) or int(match[3]) < 1:
        return None
    if match[1].lower() == "from" and not TO_TODAY.match(question[match.end():]):
        return None
    start = date(int(match[3]), month, 1)
    return start if start <= today else None


def _expense_rows(journal: Path, start: date, end: date, tags: str):
    result = subprocess.run(
        ["hledger", "-f", str(journal), "bal", "-M", "-N", "--output-format=csv", "--layout=tidy",
         "-b", start.isoformat(), "-e", (end + timedelta(days=1)).isoformat(),
         "^expenses:", "amt:>+0", "not:acct:^expenses:investments?(:|$)", tags],
        check=True, capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    return csv.DictReader(result.stdout.splitlines())


def _format_amounts(amounts):
    return " + ".join(f"₹{value:,.2f}" if currency == "₹" else f"{value:,.2f} {currency}"
                      for currency, value in sorted(amounts.items()) if value) or "₹0.00"


def monthly_upi_report(journal: Path, start: date, end: date) -> str:
    spend = defaultdict(lambda: defaultdict(Decimal))
    unknown = defaultdict(lambda: defaultdict(Decimal))
    for row in _expense_rows(journal, start, end, "tag:^channel$=^upi$"):
        amounts = unknown if row["account"].split(":")[:2] == ["expenses", "unknown"] else spend
        amounts[row["period"]][row["commodity"]] += Decimal(row["value"])

    lines = [f"**Recorded UPI expenses · {start:%d %b %Y} to {end:%d %b %Y}**"]
    month = start
    while month <= end:
        period = month.strftime("%Y-%m")
        label = f"{month:%B %Y}"
        lines.append(f"**{label}** · {_format_amounts(spend[period])} categorized"
                     f" · {_format_amounts(unknown[period])} uncategorized")
        month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    lines.append("Gross debits. Recorded transfers, investments, and refunds are outside these totals.")
    untagged = defaultdict(Decimal)
    for row in _expense_rows(journal, start, end, "not:tag:^channel$"):
        untagged[row["commodity"]] += Decimal(row["value"])
    if any(untagged.values()):
        lines.append(f"Another {_format_amounts(untagged)} in recorded expense debits has an unknown payment method.")
    return "\n".join(lines)
