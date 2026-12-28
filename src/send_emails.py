"""Wait until 9:00 Sydney time, then send the planning and pharmacy emails.

    python -m src.send_emails            # wait, then send
    python -m src.send_emails --preview  # build both now, send and log nothing

GitHub starts scheduled jobs hours late, so the workflow is scheduled several times well
before 9:00 and waits here. The "Email log" tabs stop a second start sending twice.
"""
from __future__ import annotations

import os
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src import change_email, planning_email
from src.mailer import Row, configured, read_rows, send

SYDNEY = ZoneInfo("Australia/Sydney")
SEND_HOUR = 9
MAX_WAIT = timedelta(hours=5, minutes=40)      # GitHub ends a job after 6 hours


def next_send(now: datetime) -> datetime:
    """Today's 9:00 Sydney, or now if that has passed (a late start still sends)."""
    local = now.astimezone(SYDNEY)
    if local.hour >= 18:      # started the evening before
        local += timedelta(days=1)
    target = local.replace(hour=SEND_HOUR, minute=0, second=0, microsecond=0).astimezone(UTC)
    return max(target, now)


def sent_today(log_rows: list[Row], now: datetime) -> bool:
    today = now.astimezone(SYDNEY).date()
    for r in log_rows:
        if r.get("subject", "").startswith("Baseline"):
            continue
        try:
            sent = datetime.strptime(r.get("sent_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            continue
        if sent.astimezone(SYDNEY).date() == today:
            return True
    return False


def send_one(module: Any, sheet_id: str, preview: bool) -> None:
    from src.sheets import _ensure_tab, open_sheet
    book = open_sheet(sheet_id.strip().strip("\ufeff"), os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON"))
    now = datetime.now(UTC)
    if not preview and sent_today(read_rows(book, module.LOG_TAB), now):
        print(f"{module.SENDER_NAME}: already sent today")
        return
    subject, html, log_row = module.prepare(book, now)
    print(subject)
    if preview:
        return
    send(module.SENDER_NAME, subject, html)
    print(f"Sent at {datetime.now(SYDNEY):%H:%M:%S} Sydney time")
    _ensure_tab(book, module.LOG_TAB, module.LOG_COLUMNS).append_row(log_row, value_input_option="RAW")


def main() -> int:
    preview = "--preview" in sys.argv
    if not preview:
        if not configured():
            print("Gmail / EMAIL_TO secrets are not set")
            return 1
        wait = next_send(datetime.now(UTC)) - datetime.now(UTC)
        if wait > MAX_WAIT:
            print("Too early to wait for 9:00; a later start will send")
            return 0
        print(f"Waiting {wait} until {SEND_HOUR}:00 Sydney time", flush=True)
        time.sleep(max(0, wait.total_seconds()))
    failed = 0
    for module, var in ((planning_email, "LEADS_SHEET_ID"), (change_email, "SHEET_ID")):
        try:
            send_one(module, os.environ[var], preview)
        except (Exception, SystemExit) as e:  # noqa: BLE001 - one failing must not stop the other
            failed += 1
            print(f"{module.SENDER_NAME} FAILED: {e if isinstance(e, SystemExit) else type(e).__name__}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
