from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import structlog

from src.api import NSWApiClient
from src.diff import compute_diffs
from src.geoverify import locate as geo_locate
from src.models import Pharmacy
from src.tabs import rebuild_all_tabs
from src.sheets import (
    append_changes,
    append_run,
    open_sheet,
    pharmacy_to_dict_for_diff,
    read_previous_current,
    utc_now_iso,
    write_current,
    write_ownership_changes,
)

log = structlog.get_logger()

DEFAULT_SHEET_ID = "1502YpdciO9NSeyzBEr6wf75Y5Gpan-qPXw0elKHve0c"
SNAPSHOT_PATH = Path("snapshot.json")
ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 "
POLITE_DELAY = 5.0
# Wall-clock cap for the per-run ownership detail sweep. GitHub-hosted jobs are
# killed at 6h; Phase 1 (name search) alone costs ~3h45m, so stop fetching
# detail once ~5h total has elapsed, leaving ~1h for geocoding and the writes.
DETAIL_BUDGET_SECONDS = 5 * 3600
CURSOR_PATH = Path("detail_cursor.json")
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")

STRIP_PATTERNS = [
    re.compile(r"^Shops?\s+[\d&/\s-]+,?\s*", re.IGNORECASE),
    re.compile(r"^SHOP\s+[\d&/\s-]+,?\s*", re.IGNORECASE),
    re.compile(r"^Suites?\s+[\w./&\s-]+,?\s*", re.IGNORECASE),
    re.compile(r"^Units?\s+[\d&/\s-]+,?\s*", re.IGNORECASE),
    re.compile(r"^Lots?\s+[\d&/\s-]+,?\s*", re.IGNORECASE),
    re.compile(r"^Rooms?\s+[\d&/\s-]+,?\s*", re.IGNORECASE),
    re.compile(r"^Tenancy\s+[\d&/\s-]+,?\s*", re.IGNORECASE),
    re.compile(r"^Ground\s+Floor,?\s*", re.IGNORECASE),
    re.compile(r"^Level\s+[\dA-Z]+,?\s*", re.IGNORECASE),
    re.compile(r"^MB\d+\s+", re.IGNORECASE),
    re.compile(r"^\d+[A-Z]?\s+"),
    re.compile(r"^Pharmacy\s+Shop,?\s*", re.IGNORECASE),
]
SHOPPING_CENTRE_RE = re.compile(
    r"(?:Westfield\s+[\w\s]+?,|Stockland\s+[\w\s]+?,|Castle\s+Towers\s+[\w\s]*?,|"
    r"Myer\s+Centrepoint,|"
    r"[\w\s]+?(?:Shopping\s+Centre|Shopping\s+Village|Interchange|Marketplace|"
    r"Central\s+Shopping|Plaza|Arcade|Mall))\s*,?\s*",
    re.IGNORECASE,
)
EXTRA_STRIP = [
    re.compile(r"^(?:Departure|Arrival)\s+Level\s+", re.IGNORECASE),
    re.compile(r"^Primary\s+Medical\s+Centre\s+\w+\s+", re.IGNORECASE),
    re.compile(r"^Concourse\s+", re.IGNORECASE),
]


def _clean_address(raw: str) -> str:
    addr = raw.strip()
    for pat in STRIP_PATTERNS:
        addr = pat.sub("", addr).strip()
    addr = re.sub(r"^[\d/&\s-]+,?\s*", "", addr).strip()
    addr = SHOPPING_CENTRE_RE.sub("", addr).strip()
    for pat in EXTRA_STRIP:
        addr = pat.sub("", addr).strip()
    addr = re.sub(r"^,\s*", "", addr).strip()
    addr = re.sub(r"\bCnr\b", "Corner", addr)
    if not re.search(r"\d", addr):
        addr = raw.strip()
    return addr


def _geocode(client: httpx.Client, address: str) -> tuple[float, float]:
    params = {"q": address, "format": "json", "countrycodes": "au", "limit": 1}
    try:
        r = client.get(NOMINATIM_URL, params=params, headers={
            "User-Agent": "nsw-pharmacy-scraper/0.2 (contact: info@ch-legal.com.au)"
        })
        r.raise_for_status()
        results = r.json()
        if results:
            return float(results[0]["lat"]), float(results[0]["lon"])
    except Exception:
        pass
    return 0.0, 0.0


async def _collect_all(client: NSWApiClient) -> dict[str, dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    queue = list(ALPHA.strip())
    visited: set[str] = set()

    while queue:
        term = queue.pop(0)
        if term in visited:
            continue
        visited.add(term)

        try:
            results, exceeded = await client.search_by_name(term)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                log.warning("rate_limited", term=term)
                await asyncio.sleep(30)
                queue.insert(0, term)
                continue
            raise

        for rec in results:
            reg = rec.get("licenceNumber", "")
            if reg and reg not in seen:
                seen[reg] = rec

        log.info("search_done", term=term, results=len(results), exceeded=exceeded, unique=len(seen))

        if exceeded and len(term) < 4:
            for ch in ALPHA:
                sub = term + ch
                if sub not in visited:
                    queue.append(sub)

        await asyncio.sleep(POLITE_DELAY)

    return seen


async def run() -> int:
    sheet_id = (os.environ.get("SHEET_ID") or DEFAULT_SHEET_ID).strip().strip("﻿")
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")

    started = utc_now_iso()
    job_start = time.monotonic()
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    status = "success"
    notes = ""
    total = 0
    new_count = 0
    changes_count = 0

    try:
        # Load previous snapshot for smart caching
        prev_pharmacies: dict[str, Pharmacy] = {}
        if SNAPSHOT_PATH.exists():
            prev_data = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8-sig"))
            for raw in prev_data:
                p = Pharmacy(**{**raw, "start_date": raw.get("start_date", "")})
                prev_pharmacies[p.registration_number] = p
            log.info("loaded_previous", count=len(prev_pharmacies))

        # Phase 1: name-based search for all pharmacies
        log.info("phase1_search")
        async with NSWApiClient() as client:
            all_raw = await _collect_all(client)
        log.info("phase1_done", found=len(all_raw))

        # Previous published ownership from the Current sheet -- the source of
        # truth for un-fetched (rotation-pool) pharmacies. Inheriting from the
        # sheet rather than snapshot.json means a manual sheet correction can't be
        # reverted by a stale snapshot, and an un-fetched record never diffs
        # against itself. (snapshot.json is still used for licence_id / geocode.)
        sheet_prev: dict[str, dict[str, str]] = {}
        try:
            _book_prev = open_sheet(sheet_id, sa_json)
            for _d in read_previous_current(_book_prev):
                _reg = _d.get("registration_number", "")
                if _reg:
                    sheet_prev[_reg] = _d
            log.info("loaded_sheet_prev", count=len(sheet_prev))
        except Exception as e:
            log.warning("sheet_prev_read_failed", error=str(e))

        # Parse; split into must-fetch (new, or the licence id changed) and a
        # rotation pool (unchanged in the fast search). Owners / financial
        # interests live only on the per-licence detail page, never in the search
        # payload, so to catch a change we must re-fetch detail. Doing that for
        # all ~2,000 every run overruns the 6h job cap, so we always re-fetch the
        # must-fetch set, plus a rotating slice of the unchanged pool under a
        # wall-clock budget -- the whole fleet is re-checked over a few runs.
        pharmacies: dict[str, Pharmacy] = {}
        must_fetch: list[Pharmacy] = []
        rotatable: list[Pharmacy] = []

        def _inherit_ownership(target: Pharmacy, prev: Pharmacy) -> None:
            target.latitude = prev.latitude
            target.longitude = prev.longitude
            target.start_date = prev.start_date
            target.owners = prev.owners
            target.financial_interests = re.sub(
                r"\s*\[related:[^\]]*\]", "", prev.financial_interests
            )
            target.premises_details = prev.premises_details

        def _inherit_sheet(target: Pharmacy, sp: dict[str, str]) -> None:
            """Carry ownership forward from the Current sheet (published truth)."""
            target.start_date = sp.get("start_date", "")
            target.owners = sp.get("owners", "")
            target.financial_interests = re.sub(
                r"\s*\[related:[^\]]*\]", "", sp.get("financial_interests", "")
            )
            target.premises_details = sp.get("premises_details", "")
            _sheet_coords(target, sp)

        def _sheet_coords(target: Pharmacy, sp: dict[str, str]) -> bool:
            """Carry the pin forward from the Current sheet (published truth) so a
            corrected/verified pin is never reverted by a stale snapshot geocode."""
            try:
                lat, lon = float(sp.get("latitude") or 0), float(sp.get("longitude") or 0)
            except ValueError:
                return False
            if lat and lon:
                target.latitude, target.longitude = lat, lon
                return True
            return False

        for reg, raw in all_raw.items():
            p = Pharmacy.from_api(raw)
            prev = prev_pharmacies.get(reg)
            if prev and prev.licence_id == p.licence_id:
                # Unchanged in the fast search: carry geocode forward from the
                # snapshot, and ownership forward from the Current SHEET (the
                # published truth). If this run's rotation slice reaches it, the
                # fresh detail fetch below overwrites these.
                p.latitude = prev.latitude
                p.longitude = prev.longitude
                sp = sheet_prev.get(reg)
                if sp:
                    _inherit_sheet(p, sp)
                else:
                    # Not yet in the sheet -- fall back to the snapshot.
                    _inherit_ownership(p, prev)
                rotatable.append(p)
            else:
                # New licence id (e.g. ownership transfer) but the same premises:
                # keep the sheet's verified pin instead of re-geocoding from scratch.
                sp = sheet_prev.get(reg)
                if sp and " ".join(sp.get("address", "").upper().split()) == " ".join(p.address.upper().split()):
                    _sheet_coords(p, sp)
                must_fetch.append(p)
            pharmacies[reg] = p

        # Rotation cursor: a stable, wrap-around pointer into the unchanged pool,
        # persisted between runs so each run continues where the last stopped.
        ordered_rot = sorted(rotatable, key=lambda p: p.registration_number)
        n_rot = len(ordered_rot)
        offset = 0
        if n_rot and CURSOR_PATH.exists():
            try:
                offset = int(json.loads(CURSOR_PATH.read_text()).get("offset", 0)) % n_rot
            except Exception:
                offset = 0
        rotation_seq = [ordered_rot[(offset + k) % n_rot] for k in range(n_rot)]

        log.info("detail_plan", must_fetch=len(must_fetch), rotatable=n_rot, offset=offset)

        async def _fetch_one(client: NSWApiClient, pharm: Pharmacy) -> None:
            try:
                detail = await client.fetch_detail(pharm.licence_type, pharm.licence_id)
                pharm.enrich_from_detail(detail)
            except Exception as e:
                log.error("detail_failed", reg=pharm.registration_number, error=str(e))
                # Keep last run's ownership (prefer the sheet, then snapshot) so a
                # transient failure can't blank the record or log a spurious change.
                sp = sheet_prev.get(pharm.registration_number)
                if sp:
                    _inherit_sheet(pharm, sp)
                else:
                    prev = prev_pharmacies.get(pharm.registration_number)
                    if prev:
                        _inherit_ownership(pharm, prev)

        # Phase 2: detail fetches -- all must-fetch, then the rotation slice up to
        # the time budget.
        fetched_rot = 0
        async with NSWApiClient() as client:
            for i, pharm in enumerate(must_fetch, 1):
                if time.monotonic() - job_start > DETAIL_BUDGET_SECONDS:
                    # Cold-start safety: if an empty cache makes everything a
                    # must-fetch, stop at the budget so the job still writes.
                    # Un-fetched ones become rotatable next run and rotate in.
                    log.warning("must_fetch_budget_reached", done=i - 1, total=len(must_fetch))
                    break
                if not pharm.licence_id:
                    continue
                await _fetch_one(client, pharm)
                await asyncio.sleep(POLITE_DELAY)
                if i % 50 == 0:
                    log.info("must_fetch_progress", done=i, total=len(must_fetch))
            for pharm in rotation_seq:
                if time.monotonic() - job_start > DETAIL_BUDGET_SECONDS:
                    log.info("detail_budget_reached", fetched_rot=fetched_rot,
                             remaining=n_rot - fetched_rot)
                    break
                fetched_rot += 1
                if not pharm.licence_id:
                    continue
                await _fetch_one(client, pharm)
                await asyncio.sleep(POLITE_DELAY)
                if fetched_rot % 50 == 0:
                    log.info("rotation_progress", done=fetched_rot, total=n_rot)

        new_offset = (offset + fetched_rot) % n_rot if n_rot else 0
        CURSOR_PATH.write_text(json.dumps({"offset": new_offset}), encoding="utf-8")
        log.info("rotation_done", fetched_rot=fetched_rot, next_offset=new_offset,
                 full_coverage=(fetched_rot >= n_rot))

        # Phase 3: geocode new/changed addresses
        needs_geocode = [p for p in pharmacies.values() if p.premises_details and p.latitude == 0.0]
        if needs_geocode:
            log.info("geocoding", count=len(needs_geocode))
            geo_client = httpx.Client(timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            for p in needs_geocode:
                lat = lon = 0.0
                # Primary: verified doorstep -- the SAME business (name match) at the
                # REGISTERED address on Google, else the NSW AddressPoint for that
                # address. Never Google's top hit alone (that once pinned "North Rocks
                # Pharmacy" on Priceline North Rocks).
                try:
                    loc = geo_locate(geo_client, p.trading_name, p.address, p.suburb, p.postcode,
                                     key=MAPS_API_KEY or None)
                    if loc.get("lat"):
                        lat, lon = float(loc["lat"]), float(loc["lng"])
                    log.info("geocoded", reg=p.registration_number, status=loc.get("status"),
                             google=loc.get("g_name"), addresspoint=loc.get("ap_q"))
                except Exception as e:  # noqa: BLE001 - fall through to Nominatim
                    log.warning("geoverify_failed", reg=p.registration_number, error=str(e))
                # Last resort: Nominatim address geocoding
                if lat == 0.0:
                    raw_addr = p.premises_details.rsplit(" (", 1)[0].strip()
                    cleaned = _clean_address(raw_addr)
                    for attempt in [cleaned, raw_addr, f"{p.address}, {p.suburb} NSW {p.postcode}"]:
                        if not attempt:
                            continue
                        lat, lon = _geocode(geo_client, attempt)
                        time.sleep(1.1)
                        if lat != 0.0:
                            break
                p.latitude = lat
                p.longitude = lon
            geo_client.close()

        # Cull expired — 30-day grace so the 30 June annual-renewal cliff doesn't
        # wipe pharmacies before the register posts their renewed expiry dates.
        cull_before = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%d")
        result_list = [p for p in pharmacies.values() if not (p.expiry_date and p.expiry_date[:10] < cull_before)]
        expired = len(pharmacies) - len(result_list)
        if expired:
            log.info("culled_expired", count=expired, cutoff=cull_before)

        new_count = len(must_fetch)
        total = len(result_list)

        # Save snapshot
        SNAPSHOT_PATH.write_text(
            json.dumps([p.model_dump() for p in result_list], indent=2, sort_keys=True),
            encoding="utf-8",
        )

        # Write to sheet
        book = open_sheet(sheet_id, sa_json)
        previous = read_previous_current(book)
        current_rows = [pharmacy_to_dict_for_diff(p, started) for p in result_list]
        changes = compute_diffs(previous, current_rows)
        changes_count = len(changes)
        removed = [c for c in changes if c.change_type == "removed"]
        if removed:
            log.warning("pharmacies_removed", count=len(removed),
                        items=[f"{c.registration_number} {c.old_value}" for c in removed])
        write_current(book, result_list, started)
        time.sleep(10)
        append_changes(book, changes, started)
        time.sleep(10)
        write_ownership_changes(book, result_list)
        time.sleep(10)
        rebuild_all_tabs(book, result_list)

        log.info("scrape_complete", records=total, new=new_count, changes=changes_count, expired=expired)
        notes = f"new/changed: {new_count}, rotation detail: {fetched_rot}/{n_rot}, expired culled: {expired}"

    except Exception as e:
        status = "failed"
        notes = str(e)
        log.exception("run_failed")

    finished = utc_now_iso()
    try:
        book = open_sheet(sheet_id, sa_json)
        append_run(book, {
            "started_at": started,
            "finished_at": finished,
            "postcodes_queried": 0,
            "postcodes_with_results": 0,
            "records_scraped": total,
            "records_failed": 0,
            "duplicates_dropped": 0,
            "status": status,
            "notes": notes,
        })
    except Exception:
        log.exception("run_log_failed")

    return 0 if status == "success" else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
