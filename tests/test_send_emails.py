from datetime import UTC, datetime, timedelta

from src.change_email import scrape_warning
from src.planning_email import build_email, run_warning
from src.send_emails import next_send, sent_today


def utc(*a):
    return datetime(*a, tzinfo=UTC)


def test_nine_am_in_summer_and_winter():
    assert next_send(utc(2026, 12, 28, 18, 0)) == utc(2026, 12, 28, 22, 0)   # daylight saving
    assert next_send(utc(2026, 7, 1, 18, 0)) == utc(2026, 7, 1, 23, 0)       # standard time
    assert next_send(utc(2026, 12, 28, 13, 30)) == utc(2026, 12, 28, 22, 0)  # after midnight Sydney
    assert next_send(utc(2026, 12, 28, 9, 0)) == utc(2026, 12, 28, 22, 0)    # evening before
    late = utc(2026, 12, 28, 23, 30)
    assert next_send(late) == late


def test_sends_once_per_sydney_day():
    now = utc(2026, 12, 28, 22, 0)
    assert not sent_today([{"sent_at": "2026-12-27T22:00:05Z", "subject": "x"}], now)
    assert sent_today([{"sent_at": "2026-12-28T22:00:05Z", "subject": "x"}], now + timedelta(hours=2))
    assert not sent_today([{"sent_at": "2026-12-28T21:00:00Z", "subject": "Baseline set"}], now)


def test_warnings():
    now = utc(2026, 12, 28, 22, 0)
    assert scrape_warning({"status": "success", "finished_at": "2026-12-28T18:00:00Z"}, now) == ""
    assert scrape_warning({"status": "failed", "finished_at": "2026-12-28T18:00:00Z"}, now)
    assert scrape_warning({"status": "success", "finished_at": "2026-12-27T18:00:00Z"}, now)
    naive = now.replace(tzinfo=None)
    assert run_warning({"run_at": "2026-12-28 10:40", "notes": ""}, naive) == ""
    assert "did not finish" in run_warning({"run_at": "2026-12-27 16:00", "notes": ""}, naive)


def test_planning_email():
    c = {"change": "new", "group": "Council DA: Shop top housing", "address": "1 A St", "da_number": "PAN-1",
         "council_ref": "DA1/26", "est_cost": "$5,000,000", "lodgement_date": "2026-12-21"}
    subject, html = build_email([c], "u", today="29/12/2026")
    assert "1 new" in subject and "DA1/26" in html and "21/12/2026" in html
