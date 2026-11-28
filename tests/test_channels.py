import json

from finmes.cli import main


def test_backfill_adds_only_matched_channel_tags(tmp_path):
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir()
    journal = journal_dir / "2026.journal"
    original = (
        "2026-09-14 COFFEE  ; key:123456789012.XX973.debit, time:15:00\n"
        "    expenses:food:chai  ₹150.00\n"
        "    assets:bank:icici\n\n"
        "2026-09-14 NO MATCH  ; key:123456789012.XX973.debit\n"
        "    expenses:unknown  ₹250.00\n"
        "    assets:bank:icici\n"
    )
    journal.write_text(original)
    log = tmp_path / "ingest.jsonl"
    log.write_text(json.dumps({"payload": {
        "sender": "ios", "received_at": "2026-09-14T15:00:00+05:30",
        "text": ("ICICI Bank Acct XX973 debited for Rs 150.00 on 14-Sep-26; "
                 "COFFEE credited. UPI:123456789012."),
    }}) + "\n")
    args = ["tag-channels", "--journal-dir", str(journal_dir), "--log", str(log)]
    assert main(args) == 0
    assert journal.read_text() == original
    assert main([*args, "--apply"]) == 0
    updated = original.replace("time:15:00", "time:15:00, channel:upi")
    assert journal.read_text() == updated
    assert main([*args, "--apply"]) == 0
    assert journal.read_text() == updated
    assert [backup.read_text() for backup in (tmp_path / "backups").glob("*/2026.journal")] == [original]
