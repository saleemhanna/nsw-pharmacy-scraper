"""Verify every pharmacy pin against its REGISTERED address and its OWN Google listing.

Shares one rule with the scraper (src/geoverify.py). The previous version took Google's top
text-search hit by name+suburb and only checked "is it a pharmacy within 75 m"; since the
scraper had placed most pins with that same top hit, it was comparing Google to itself, and
e.g. North Rocks Pharmacy (5 Lawndale Ave) sat on Priceline North Rocks marked "verified".

Per pharmacy, status + the correct pin (true_lat/true_lng):
    VERIFIED          same business on Google AND its address agrees with the register
                      -> Google shopfront   (map badge: "Google-verified doorstep")
    ADDRESS           no same-business Google listing at that address (e.g. Google still shows
                      a pre-rebrand name) -> NSW AddressPoint of the registered address
    GOOGLE_ELSEWHERE  Google lists the same name at a different address -> AddressPoint; review
    UNRESOLVED        neither source could place it -> current pin kept; review

generate_map.py moves each pin to true_lat/true_lng and shows the matching badge.

Outputs: xref_google.json (feeds the map), xref_review.csv (worst-first review list).
Cache:   .cache/xref_google_cache.json - raw Google/AddressPoint lookups, keyed by query, so
         CI only bills Google for new or re-addressed pharmacies.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from src.geoverify import hav_m, locate, resolve_collisions  # noqa: E402

# Prefer the CI/Railway secret; fall back to the public unrestricted Places key for local runs.
API_KEY = os.environ.get("GOOGLE_PLACES_API_KEY") or "AIzaSyBsCtw8rVhQpb3G91DbhvhDRyDscA4MBeM"

SRC = ROOT / "map_data.json"
OUT_JSON = ROOT / "xref_google.json"
OUT_CSV = ROOT / "xref_review.csv"
CACHE = ROOT / ".cache" / "xref_google_cache.json"
CACHE.parent.mkdir(parents=True, exist_ok=True)


def main() -> int:
    recs = json.loads(SRC.read_text(encoding="utf-8"))
    cache: dict = {}
    if CACHE.exists():
        try:
            cache = json.loads(CACHE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a corrupt cache just means a fresh run
            cache = {}
    # drop pre-geoverify rows (old cache was keyed "reg|lat|lng" -> verdict, not raw lookups)
    cache = {k: v for k, v in cache.items() if k.startswith(("G|", "AP|", "APST|"))}
    before = len(cache)
    print(f"pharmacies to verify: {len(recs)}  (cached lookups: {before})", flush=True)

    client = httpx.Client(headers={"User-Agent": "Mozilla/5.0"})
    results, counts = [], Counter()
    for i, p in enumerate(recs, 1):
        name = (p.get("trading_name") or "").strip()
        suburb = (p.get("suburb") or "").strip()
        postcode = str(p.get("postcode") or "").strip()
        address = p.get("address") or ""
        lat, lng = p.get("latitude") or 0.0, p.get("longitude") or 0.0
        pin = (lat, lng) if lat and lng else None
        loc = locate(client, name, address, suburb, postcode, pin=pin, cache=cache, key=API_KEY)
        st = loc["status"]
        true_lat, true_lng = loc.get("lat"), loc.get("lng")
        if true_lat is None and pin:                # UNRESOLVED: keep the current pin
            true_lat, true_lng = pin
        off = round(hav_m(lat, lng, true_lat, true_lng), 1) if (pin and true_lat is not None) else None
        counts[st] += 1
        results.append({
            "registration_number": p.get("registration_number", ""),
            "trading_name": name, "suburb": suburb, "postcode": postcode, "address": address,
            "status": st, "basis": loc.get("basis", ""), "dist_m": off,   # current -> correct pin
            "true_lat": true_lat, "true_lng": true_lng,
            "g_lat": loc.get("g_lat"), "g_lng": loc.get("g_lng"),
            "g_name": loc.get("g_name", ""), "g_addr": loc.get("g_addr", ""),
            "g_status": loc.get("g_status", ""),
            "ap_lat": loc.get("ap_lat"), "ap_lng": loc.get("ap_lng"), "ap_q": loc.get("ap_q", ""),
            "pin_lat": lat, "pin_lng": lng,
        })
        if i % 200 == 0:
            CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            print(f"  {i}/{len(recs)}  {dict(counts)}", flush=True)
    client.close()

    demoted = resolve_collisions(results)       # one Google shopfront can't hold two licences
    counts = Counter(r["status"] for r in results)

    CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    OUT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")

    order = {"UNRESOLVED": 0, "GOOGLE_ELSEWHERE": 1, "ADDRESS": 2, "VERIFIED": 3}
    review = sorted(results, key=lambda r: (order.get(r["status"], 9), -(r["dist_m"] or 0)))
    with OUT_CSV.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["status", "pin_moved_m", "trading_name", "suburb", "postcode",
                    "registered_address", "google_name", "google_address", "google_business_status",
                    "addresspoint_match", "true_lat", "true_lng"])
        for r in review:
            w.writerow([r["status"], r["dist_m"], r["trading_name"], r["suburb"], r["postcode"],
                        r["address"], r["g_name"], r["g_addr"], r["g_status"], r["ap_q"],
                        r["true_lat"], r["true_lng"]])

    print("\n=== verification complete ===", flush=True)
    for k in ["VERIFIED", "ADDRESS", "GOOGLE_ELSEWHERE", "UNRESOLVED"]:
        print(f"  {k:17} {counts.get(k, 0)}", flush=True)
    print(f"  collisions demoted: {demoted}", flush=True)
    print(f"  new lookups this run: {len(cache) - before}", flush=True)
    print(f"\nwrote {OUT_JSON.name} and {OUT_CSV.name}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
