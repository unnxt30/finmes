from datetime import date
from types import SimpleNamespace

from finmes.reports import monthly_upi_report, monthly_upi_start


def test_monthly_upi_question_uses_requested_date_window():
    today = date(2026, 11, 29)
    assert monthly_upi_start(
        "Could you give me a monthly breakdown from September 2026 till today. "
        "Of my non-cards expenses? Basically my UPI expenses each month", today,
    ) == date(2026, 9, 1)
    assert monthly_upi_start("What did I spend each month on UPI since Sept 2026?", today) == date(2026, 9, 1)
    assert monthly_upi_start("Monthly non-card expenses from September 2026 till today", today) is None
    assert monthly_upi_start("Monthly UPI expenses from September 2026 to October 2026", today) is None


def test_monthly_upi_report_displays_uncategorized_debits_separately(tmp_path, monkeypatch):
    def hledger(args, **kwargs):
        assert args[args.index("-e") + 1] == "2026-11-30"
        assert "amt:>+0" in args and "not:acct:^expenses:investments?(:|$)" in args
        header = "account,period,start_date,end_date,commodity,value\n"
        if args[-1] == "tag:^channel$=^upi$":
            return SimpleNamespace(stdout=header + (
                "expenses:groceries,2026-09,2026-09-01,2026-09-30,₹,200.15\n"
                "expenses:food:chai,2026-09,2026-09-01,2026-09-30,₹,50.20\n"
                "expenses:unknown,2026-09,2026-09-01,2026-09-30,₹,36.50\n"
            ))
        assert args[-1] == "not:tag:^channel$"
        return SimpleNamespace(stdout=header + "expenses:food:chai,2026-10,2026-10-01,2026-10-31,₹,9\n")

    monkeypatch.setattr("finmes.reports.subprocess.run", hledger)
    answer = monthly_upi_report(tmp_path / "main.journal", date(2026, 9, 1), date(2026, 11, 29))
    assert "**September 2026** · ₹250.35 categorized · ₹36.50 uncategorized" in answer
    assert "**November 2026** · ₹0.00 categorized · ₹0.00 uncategorized" in answer
    assert "Another ₹9.00 in recorded expense debits has an unknown payment method." in answer
