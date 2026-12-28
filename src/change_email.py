"""Builds the pharmacy register changes email, one entry per store (sent by send_emails.py)."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from src.mailer import read_rows

SENDER_NAME = "NSW Pharmacy Alerts"
LOG_TAB = "Email log"
LOG_COLUMNS = ["sent_at", "covers_to", "stores", "subject"]

OWNER_FIELDS = ("owners", "financial_interests")
NAME_FIELDS = ("trading_name", "licensee")
ADDRESS_FIELDS = ("address", "premises_details", "suburb", "postcode")
OTHER_FIELDS = ("status",)
MAX_OTHER_STORES = 12

SECTIONS = [
    ("owner", "Ownership changes"),
    ("added", "New pharmacies"),
    ("removed", "Closed or removed from the register"),
    ("details", "Name, address or status changes"),
]
# Companies named "Pharmacy O1234 Pty Ltd" (sometimes typed with a zero) are the
# pattern used by Chemist Warehouse stores.
_CW_COMPANY = re.compile(r"\bpharmacy\s*[o0]\d{3,}", re.I)

Row = dict[str, str]


def norm(text: str) -> str:
    """Ignore case, punctuation and spacing: "KANWAL" == "Kanwal"."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def au_date(iso: str) -> str:
    """2026-12-21 (with or without a time) -> 21/12/2026; anything else unchanged."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso or "")
    return f"{m[3]}/{m[2]}/{m[1]}" if m else (iso or "")


def names(value: str) -> list[str]:
    return [n.strip() for n in (value or "").split("|") if n.strip()]


def _same_person(a: str, b: str) -> bool:
    """True for a respelling such as "Bishwy Ghaly" / "Bishwy R Ghaly"."""
    if norm(a) == norm(b):
        return True
    x, y = norm(a).split(), norm(b).split()
    if len(x) < 2 or len(y) < 2 or {"pty", "ltd"} & {*x, *y}:
        return False
    return x[0] == y[0] and x[-1] == y[-1] and (set(x) <= set(y) or set(y) <= set(x))


def compare_names(old: str, new: str) -> tuple[list[str], list[str], list[str]]:
    """(left, joined, stayed)."""
    before, after = names(old), names(new)
    stayed = [n for n in after if any(_same_person(n, o) for o in before)]
    joined = [n for n in after if n not in stayed]
    left = [o for o in before if not any(_same_person(n, o) for n in after)]
    return left, joined, stayed


def other_stores(current: list[Row]) -> dict[str, list[Row]]:
    index: dict[str, list[Row]] = defaultdict(list)
    for row in current:
        for n in {norm(n) for f in OWNER_FIELDS for n in names(row.get(f, ""))}:
            index[n].append(row)
    return index


def group_stores(changes: list[Row], current: list[Row]) -> list[dict[str, Any]]:
    """One entry per store with something worth reporting."""
    by_reg = {r["registration_number"]: r for r in current}
    index = other_stores(current)
    grouped: dict[str, list[Row]] = defaultdict(list)
    for c in sorted(changes, key=lambda c: c.get("detected_at", "")):
        grouped[c["registration_number"]].append(c)

    stores = []
    for reg, items in grouped.items():
        row = by_reg.get(reg, {})
        # Several runs may be waiting: first old value to last new value.
        fields: dict[str, list[str]] = {}
        for c in items:
            if c["change_type"] == "modified":
                f = fields.setdefault(c["field_changed"], [c.get("old_value", ""), ""])
                f[1] = c.get("new_value", "")
        last = items[-1]
        store: dict[str, Any] = {"reg": reg, "row": row, "fields": {}, "kind": "",
                                 "name": row.get("trading_name", ""), "joined": []}
        if last["change_type"] == "removed" and not row:
            store |= {"kind": "removed", "name": last["old_value"]}
            stores.append(store)
            continue

        for f, (old, new) in fields.items():
            if f in OWNER_FIELDS:
                left, joined, stayed = compare_names(old, new)
                if left or joined:
                    store["fields"][f] = {"old": old, "new": new, "left": left,
                                          "joined": joined, "stayed": stayed}
                    store["joined"] += joined
            elif f in NAME_FIELDS + ADDRESS_FIELDS + OTHER_FIELDS and norm(old) != norm(new):
                store["fields"][f] = {"old": old, "new": new}
        owner_changed = any(f in store["fields"] for f in OWNER_FIELDS)
        if owner_changed and "start_date" in fields:
            store["fields"]["start_date"] = dict(zip(("old", "new"), fields["start_date"], strict=True))
        if any(c["change_type"] == "added" for c in items):
            store["kind"] = "added"
            store["joined"] = [n for f in OWNER_FIELDS for n in names(row.get(f, ""))]
            store["name"] = store["name"] or last["new_value"]
        elif owner_changed:
            store["kind"] = "owner"
        elif store["fields"]:
            store["kind"] = "details"
        else:
            continue
        store["also"] = {
            n: [r for r in index[norm(n)] if r["registration_number"] != reg]
            for n in dict.fromkeys(store["joined"])}
        store["cw"] = (any(_CW_COMPANY.search(n) for n in store["joined"])
                       and "chemist warehouse" not in store["name"].lower())
        stores.append(store)
    return stores


def _line(label: str, value: str) -> str:
    return (f'<tr><td style="color:#666;padding:2px 12px 2px 0;vertical-align:top;white-space:nowrap">'
            f'{label}</td><td style="padding:2px 0">{value}</td></tr>')


def _people(names_: list[str]) -> str:
    return "<br>".join(escape(n) for n in names_) or "none listed"


def _arrow(change: Row) -> str:
    return f'{escape(change["old"]) or "(blank)"} &rarr; <b>{escape(change["new"]) or "(blank)"}</b>'


def _card(s: dict[str, Any]) -> str:
    row, f = s["row"], s["fields"]
    address = row.get("address", "")
    full = address if norm(row.get("suburb", "")) in norm(address) else f'{address} {row.get("suburb", "")}'
    lines = []
    if full.strip():
        url = "https://www.google.com/maps/search/?api=1&query=" + quote_plus(f'{s["name"]} {full}')
        lines.append(_line("Address", f'{escape(full)} (<a href="{escape(url)}">map</a>)'))
    lines.append(_line("Registration", escape(s["reg"])))
    if s["kind"] in ("owner", "added"):
        for key, label in (("owners", "Owner"), ("financial_interests", "People with a financial interest")):
            c = f.get(key) if s["kind"] == "owner" else None
            if not c:
                value = _people(names(row.get(key, "")))
                lines.append(_line(label, value + (" (no change)" if s["kind"] == "owner" else "")))
                continue
            bits = [f"<b>New:</b> {_people(c['joined'])}"] if c["joined"] else []
            if c["left"]:
                bits.append(f'<span style="color:#a33"><b>Left:</b> {_people(c["left"])}</span>')
            if c["stayed"]:
                bits.append(f'<span style="color:#666">Stayed: {_people(c["stayed"])}</span>')
            lines.append(_line(label, "<br>".join(bits)))
        start = f.get("start_date", {}).get("new") or row.get("start_date", "")
        if start:
            lines.append(_line("Ownership start date", escape(au_date(start))))
        for person, rows in s.get("also", {}).items():
            if rows:
                shown = "<br>".join(
                    f'{escape(r.get("trading_name", ""))}, {escape(r.get("suburb", "").title())}'
                    for r in rows[:MAX_OTHER_STORES])
                more = f"<br>…and {len(rows) - MAX_OTHER_STORES} more" if len(rows) > MAX_OTHER_STORES else ""
                lines.append(_line("Same name also at", f"<b>{escape(person)}</b> ({len(rows)}):<br>{shown}{more}"))
    if "trading_name" in f:
        lines.append(_line("Store name", _arrow(f["trading_name"])))
    if "licensee" in f and f["licensee"] != f.get("trading_name"):
        lines.append(_line("Licensee", _arrow(f["licensee"])))
    if "address" in f:
        lines.append(_line("Address change", _arrow(f["address"])))
    elif "premises_details" in f:
        lines.append(_line("Premises change", _arrow(f["premises_details"])))
    if "status" in f:
        lines.append(_line("Status", _arrow(f["status"])))
    flag = ('<p style="background:#fff4d6;padding:6px 10px;margin:4px 0">Possible Chemist Warehouse conversion: '
            'the new owner has their company naming pattern.</p>' if s.get("cw") else "")
    return (f'<div style="border-left:4px solid #1d7a4f;padding:4px 12px;margin:0 0 18px">'
            f'<div style="font-size:16px;font-weight:bold">{escape(s["name"]) or escape(s["reg"])}</div>{flag}'
            f'<table style="font-size:14px;border-collapse:collapse">{"".join(lines)}</table></div>')


def build_email(changes: list[Row], current: list[Row], sheet_url: str, today: str,
                warning: str = "") -> tuple[str, str, int]:
    """(subject, html, number of stores)."""
    stores = group_stores(changes, current)
    counts = {k: sum(s["kind"] == k for s in stores) for k, _ in SECTIONS}
    labels = {"owner": "ownership change", "added": "new", "removed": "closed", "details": "other"}
    bits = [f"{n} {labels[k]}{'s' if k == 'owner' and n != 1 else ''}" for k, n in counts.items() if n]
    summary = ", ".join(bits) or "no changes"
    parts = ['<h2 style="margin:0 0 4px">NSW pharmacy register changes</h2>'
             f'<p style="color:#666;margin:0 0 16px">{today}: {summary}</p>']
    if warning:
        parts.append(f'<p style="background:#fdecea;padding:10px">{escape(warning)}</p>')
    for kind, heading in SECTIONS:
        if counts[kind]:
            parts.append(f'<h3 style="border-bottom:1px solid #ccc">{heading} ({counts[kind]})</h3>')
            parts += [_card(s) for s in stores if s["kind"] == kind]
    if any(rows for s in stores for rows in s.get("also", {}).values()):
        parts.append('<p style="color:#666;font-size:12px">"Same name also at" matches on name only, '
                     "so it can include a different person with the same name.</p>")
    if not stores and not warning:
        parts.append("<p>No meaningful changes in the latest check.</p>")
    parts.append(f'<p><a href="{escape(sheet_url)}">Open the sheet</a></p>')
    html = f'<div style="font-family:Arial,sans-serif;font-size:14px;max-width:700px">{"".join(parts)}</div>'
    return f"NSW pharmacy changes {today}: {'CHECK INCOMPLETE, ' if warning else ''}{summary}", html, len(stores)


def pending_changes(changes: list[Row], covered: str) -> list[Row]:
    """Not yet emailed; the very first email covers only the latest batch, not all history."""
    if not covered:
        latest = max((c.get("detected_at", "") for c in changes), default="")
        return [c for c in changes if c.get("detected_at") == latest]
    return [c for c in changes if c.get("detected_at", "") > covered]


def scrape_warning(last_run: Row, now: datetime) -> str:
    """Say so if the latest scrape failed, so it is never mistaken for a quiet day."""
    try:
        age = now - datetime.strptime(last_run.get("finished_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        age = timedelta(days=99)
    if last_run.get("status") != "success" or age > timedelta(hours=20):
        return ("The latest scrape did not finish in time, so changes may be missing. "
                "They will be in a later email.")
    return ""


def prepare(book: Any, now: datetime) -> tuple[str, str, list[str]]:
    """(subject, html, "Email log" row to add once it is sent)."""
    covered = max((r.get("covers_to", "") for r in read_rows(book, LOG_TAB)), default="")
    pending = pending_changes(read_rows(book, "Changes"), covered)
    runs = read_rows(book, "Runs")
    subject, html, count = build_email(
        pending, read_rows(book, "Current"), f"https://docs.google.com/spreadsheets/d/{book.id}",
        now.astimezone(ZoneInfo("Australia/Sydney")).strftime("%d/%m/%Y"),
        scrape_warning(runs[-1] if runs else {}, now))
    return subject, html, [now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                           max((c["detected_at"] for c in pending), default=covered), str(count), subject]
