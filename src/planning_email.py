"""Builds the planning alerts email from the leads sheet's "Changes" tab, which the private
nsw-da-scraper repo fills every night (sent by send_emails.py)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from src.mailer import read_rows

LOG_TAB = "Email log"
LOG_COLUMNS = ["sent_at", "covers_to", "changes", "subject"]
MIN_COST = 300_000     # shown only; council_links.py in nsw-da-scraper applies it
SENDER_NAME = "NSW Planning Alerts"
MAX_PER_SECTION = 60
# Retail first, then everything else.
GROUP_ORDER = ["SSD: Supermarket", "Council DA: Supermarket", "Council DA:", "SSD: Retail", "SSD: Other"]


def au_date(iso: str) -> str:
    """2026-12-21 (with or without a time) -> 21/12/2026; anything else unchanged."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso or "")
    return f"{m[3]}/{m[2]}/{m[1]}" if m else (iso or "")


def _rank(change: dict) -> int:
    g = change.get("group", "")
    return next((i for i, p in enumerate(GROUP_ORDER) if g.startswith(p)), len(GROUP_ORDER))


def _card(c: dict) -> str:
    e = {k: escape(str(v or "")) for k, v in c.items()}
    link = e.get("portal_link", "")
    name = e.get("project_name") or e.get("da_number")
    title = f'<a href="{link}" style="color:#0b4f8a">{name}</a>' if link.startswith("http") else name
    if c.get("change") == "status":
        status = f'{e.get("old_status") or "(blank)"} &rarr; <b>{e.get("new_status") or "(blank)"}</b>'
    else:
        status = f'Status: <b>{e.get("new_status") or "not stated"}</b>'
    address = e.get("address", "") if e.get("address") != e.get("project_name") else ""
    where = " &middot; ".join(filter(None, [address, e.get("council")]))
    if e.get("address"):
        maps = "https://www.google.com/maps/search/?api=1&query=" + quote_plus(f"{c['address']} NSW")
        where += f' (<a href="{escape(maps)}">map</a>)'
    facts = " &middot; ".join(filter(None, [
        e.get("development_type"), e.get("da_number"),
        f'est. cost {e["est_cost"]}' if e.get("est_cost") else "",
        f'lodged {au_date(e["lodgement_date"])}' if e.get("lodgement_date") else ""]))
    find = ""
    if c.get("group", "").startswith("Council DA") and not link:
        ref = f'<b>{e["council_ref"]}</b>' if e.get("council_ref") else "not given yet"
        tracker = (f' (<a href="{e["tracker_link"]}">open council tracker</a>)'
                   if e.get("tracker_link", "").startswith("http") else "")
        find = f'<div style="font-size:13px">Council reference: {ref}{tracker}</div>'
    desc = str(c.get("description") or "")
    desc = escape(desc[:300] + ("…" if len(desc) > 300 else ""))
    return (f'<div style="border-left:4px solid #0b4f8a;padding:6px 12px;margin:0 0 14px">'
            f'<div style="font-size:16px;font-weight:bold">{title}</div>'
            f'<div style="margin:3px 0">{status}</div>'
            f'<div style="color:#444">{where}</div><div style="color:#666;font-size:13px">{facts}</div>{find}'
            + (f'<div style="font-size:13px;margin-top:4px">{desc}</div>' if desc else "") + "</div>")


def build_email(changes: list[dict], sheet_url: str, warning: str = "",
                today: str | None = None) -> tuple[str, str]:
    """(subject, html)."""
    today = today or datetime.now(timezone(timedelta(hours=10))).strftime("%d/%m/%Y")
    changes = sorted(changes, key=lambda c: (_rank(c), c.get("group", "")))
    new = [c for c in changes if c.get("change") == "new"]
    moved = [c for c in changes if c.get("change") == "status"]
    summary = (f"{len(new)} new, {len(moved)} status change{'s' if len(moved) != 1 else ''}"
               if changes else "no changes")
    subject = f"NSW planning alerts {today}: {'CHECK INCOMPLETE, ' if warning else ''}{summary}"
    def count(prefix):
        n, m = (sum(c.get("group", "").startswith(prefix) for c in x) for x in (new, moved))
        return f"{n} new, {m} status change{'s' if m != 1 else ''}"
    parts = [f'<h2 style="margin:0 0 4px">NSW planning alerts</h2><p style="color:#666;margin:0 0 16px">'
             f'{today}<br>State Significant Developments (all types): {count("SSD")}<br>'
             f'Council DAs (retail, shop top, commercial, from ${MIN_COST:,}): {count("Council")}</p>']
    if warning:
        parts.append(f'<p style="background:#fdecea;padding:10px">{escape(warning)}</p>')
    for heading, items in (("New projects", new), ("Status changes", moved)):
        if not items:
            continue
        parts.append(f'<h3 style="border-bottom:1px solid #ccc">{heading} ({len(items)})</h3>')
        group = None
        for c in items[:MAX_PER_SECTION]:
            if c.get("group") != group:
                group = c.get("group")
                parts.append(f'<p style="font-weight:bold;color:#555;margin:14px 0 8px">{escape(str(group))}</p>')
            parts.append(_card(c))
        if len(items) > MAX_PER_SECTION:
            parts.append(f"<p>…and {len(items) - MAX_PER_SECTION} more in the Changes tab.</p>")
    if not changes and not warning:
        parts.append("<p>Nothing new and no status changes since the last email.</p>")
    parts.append(f'<p><a href="{escape(sheet_url)}">Open the sheet</a></p>')
    return subject, ('<div style="font-family:Arial,sans-serif;font-size:14px;max-width:680px">'
                     + "".join(parts) + "</div>")


def run_warning(last_run: dict, now: datetime) -> str:
    """Say so if today's check failed, so silence is never mistaken for 'no changes'."""
    try:
        age = now - datetime.strptime(last_run.get("run_at", ""), "%Y-%m-%d %H:%M")
    except ValueError:
        age = timedelta(days=99)
    if age > timedelta(hours=20):
        return "Today's check did not finish, so changes may be missing. They will be picked up by the next successful run."
    if "FAILED" in last_run.get("notes", ""):
        return "The State register could not be read fully today, so SSD changes may be missing. Council leads are up to date."
    return ""


def prepare(book: Any, now: datetime) -> tuple[str, str, list[str]]:
    """(subject, html, "Email log" row to add once it is sent)."""
    covered = max((r.get("covers_to", "") for r in read_rows(book, LOG_TAB)), default="")
    pending = [c for c in read_rows(book, "Changes") if c.get("detected_at", "") > covered]
    runs = read_rows(book, "Runs")
    subject, html = build_email(
        pending, f"https://docs.google.com/spreadsheets/d/{book.id}",
        run_warning(runs[-1] if runs else {}, now.replace(tzinfo=None)),
        now.astimezone(ZoneInfo("Australia/Sydney")).strftime("%d/%m/%Y"))
    return subject, html, [now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                           max((c["detected_at"] for c in pending), default=covered), str(len(pending)), subject]
