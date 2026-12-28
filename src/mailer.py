"""Gmail sending and sheet reading shared by the alert emails."""
from __future__ import annotations

import os
import re
import smtplib
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any

Row = dict[str, str]


def recipients() -> list[str]:
    """EMAIL_TO holds one or more addresses separated by commas, semicolons or new lines."""
    found = [a.strip() for a in re.split(r"[,;\n]", os.environ.get("EMAIL_TO", "")) if a.strip()]
    return list(dict.fromkeys(found))


def send(sender_name: str, subject: str, html: str) -> None:
    """Send through Gmail with an app password (not the account's real password)."""
    sender, to = os.environ["GMAIL_ADDRESS"].strip(), recipients()
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, formataddr((sender_name, sender)), ", ".join(to)
    msg.set_content("This alert needs an email app that can show HTML.")
    msg.add_alternative(html, subtype="html")
    password = "".join(os.environ["GMAIL_APP_PASSWORD"].split())   # Google shows it with spaces
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
            smtp.login(sender, password)
            refused = smtp.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        # Only the error type: the full message can contain email addresses.
        hint = " (check GMAIL_ADDRESS and GMAIL_APP_PASSWORD)" if isinstance(e, smtplib.SMTPAuthenticationError) else ""
        raise SystemExit(f"Email NOT sent: {type(e).__name__}{hint}") from None
    if refused:
        print(f"WARNING: {len(refused)} of {len(to)} recipients were refused")


def configured() -> bool:
    return bool(os.environ.get("GMAIL_ADDRESS") and os.environ.get("GMAIL_APP_PASSWORD") and recipients())


def read_rows(book: Any, tab: str) -> list[Row]:
    import gspread
    try:
        values = book.worksheet(tab).get_all_values()
    except gspread.WorksheetNotFound:
        return []
    return [dict(zip(values[0], v, strict=False)) for v in values[1:] if any(v)] if values else []
