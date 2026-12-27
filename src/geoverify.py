"""Verified pharmacy location: the doorstep of the SAME business at the REGISTERED address.

Used by the scraper (to place new/moved pins) and by xref_google_places.py (fortnightly QA),
so both apply one rule. A pin is never taken from Google's top hit alone. In the past that put
"North Rocks Pharmacy" on Priceline North Rocks, and the old QA check then compared Google
with itself and called it verified.

Order of evidence:
  VERIFIED          basis "name+address": Google lists the same business (brand-aware name match,
                    suburb words ignored) AND its address agrees with the register (same street +
                    number, allowing spelling/range variants; same shop number; or within 150 m of
                    the NSW AddressPoint).
                    basis "premises": Google lists exactly one pharmacy AT the registered premises
                    (same street, number, postcode and shop number) under a different name -- the
                    shopfront banner vs the register's trading name. One licence = one premises.
                    -> pin = Google shopfront.
  ADDRESS           No same-business Google listing at that address (e.g. Google still shows a
                    pre-rebrand name). -> pin = NSW AddressPoint for the registered address
                    (exact point, else nearest house number on the same street).
  GOOGLE_ELSEWHERE  Google lists a same-named business, but at a different address than the
                    register. -> pin = AddressPoint; flagged for review.
  UNRESOLVED        Neither source could place it. -> pin left as-is; flagged.
"""
from __future__ import annotations

import math
import os
import re
import time
from typing import Any

import httpx

PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
NSW_ADDR_URL = ("https://portal.spatial.nsw.gov.au/server/rest/services/"
                "NSW_Geocoded_Addressing_Theme/MapServer/1/query")
ADDR_AGREE_M = 150          # Google point vs AddressPoint, when the street text doesn't match
NEAREST_NO_MAX_GAP = 12     # nearest-house-number fallback must be within this many numbers


def places_key() -> str:
    return os.environ.get("GOOGLE_PLACES_API_KEY") or os.environ.get("GOOGLE_MAPS_API_KEY") or ""


def hav_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat, dlon = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    h = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(h), math.sqrt(1 - h))


# ------------------------------------------------------------------ address parsing
_ABBR = {"ST": "STREET", "RD": "ROAD", "AVE": "AVENUE", "AV": "AVENUE", "HWY": "HIGHWAY",
         "PDE": "PARADE", "DR": "DRIVE", "LN": "LANE", "PL": "PLACE", "CRES": "CRESCENT",
         "CR": "CRESCENT", "BVD": "BOULEVARD", "BLVD": "BOULEVARD", "CCT": "CIRCUIT",
         "TCE": "TERRACE", "CL": "CLOSE", "CT": "COURT", "SQ": "SQUARE", "ESP": "ESPLANADE",
         "GR": "GROVE", "PKWY": "PARKWAY", "WY": "WAY", "BVDE": "BOULEVARDE"}
_FULL = ["STREET", "ROAD", "AVENUE", "HIGHWAY", "PARADE", "DRIVE", "LANE", "PLACE", "CRESCENT",
         "BOULEVARD", "CIRCUIT", "TERRACE", "CLOSE", "COURT", "SQUARE", "ESPLANADE", "GROVE",
         "PARKWAY", "WAY", "MALL", "PLAZA", "PROMENADE", "ROW", "BROADWAY", "MEWS", "WALK",
         "LOOP", "RISE", "CORSO", "CIRCLE", "RIDGE", "VIEW", "QUAY", "STRAND", "BOARDWALK",
         "CONCOURSE", "GATE", "TRACK", "VISTA", "CHASE", "BOULEVARDE"]
_TYPE_ALT = "|".join(sorted(set(_FULL) | set(_ABBR), key=len, reverse=True))
# optional "unit/" prefix: "1/2 Chiswick Road" -> 2 CHISWICK ROAD, "Suite 2/107 Tumut St" -> 107
_STREET_RE = re.compile(
    r"(?<![A-Z0-9])(?:\d+[A-Z]?\s*/\s*)?(\d+[A-Z]?(?:\s*-\s*\d+[A-Z]?)?)\s+((?:[A-Z'\.]+\s+){0,3})("
    + _TYPE_ALT + r")\b")
_STREETNAME_RE = re.compile(r"((?:[A-Z'\.]+\s+){1,3}?)(" + _TYPE_ALT + r")\b")
_ADDR_NOISE = {"SHOP", "SHOPS", "SUITE", "UNIT", "LEVEL", "TENANCY", "KIOSK", "LOT", "CNR", "CORNER",
               "AND", "OF", "THE", "NSW", "SHOPPING", "CENTRE", "CENTER", "PLAZA", "VILLAGE",
               "MARKETPLACE", "SQUARE", "MALL", "ARCADE", "COMPLEX", "BUILDING", "GROUND", "FLOOR",
               "UPPER", "LOWER", "NORTH", "SOUTH", "EAST", "WEST", "OFF", "NEAR", "NEW", "OLD",
               "GREAT"} | set(_FULL) | set(_ABBR)


def _address_words(address: str, suburb: str) -> tuple[set[str], set[str]]:
    """(street-name words, distinctive place words) of a registered address, for addresses
    with no house number (corners, centre names)."""
    a = (address or "").upper().replace(",", " ").replace("&", " AND ")
    a = re.sub(r"\s+NSW\b.*$", "", a)
    sub = set((suburb or "").upper().split())
    streets: set[str] = set()
    for m in _STREETNAME_RE.finditer(a + " "):
        streets |= {w for w in re.split(r"\s+", m.group(1).strip())
                    if len(w) > 2 and w not in _ADDR_NOISE and w not in sub}
    place = {w for w in re.findall(r"[A-Z']{4,}", a) if w not in _ADDR_NOISE and w not in sub}
    return streets, place


def parse_street(address: str, suburb: str) -> tuple[list[str], str, str]:
    """Registered address -> (house numbers, street name, full street type).
    Takes the LAST 'number name type' run, so 'Shop 3 Westfield 1 Main Street' -> 1 MAIN STREET."""
    a = (address or "").upper().replace(",", " ")
    a = re.sub(r"\s+NSW\b.*$", "", a)
    if suburb:
        a = re.sub(r"\s+" + re.escape(suburb.upper()) + r"\s*$", "", a)
    a = " ".join(a.split())
    for m in reversed(list(_STREET_RE.finditer(a + " "))):
        # "Shop 39 Nepean Square", "Lot 170 Winnima Way": a shop/lot number, not a street number
        if _SHOPNUM_PREFIX.search(a[:m.start()]):
            continue
        # "13 Northbridge Plaza Sailor Bay Road": the number belongs to a centre, not a street
        if set(m.group(2).split()) & _CENTRE_WORDS or m.group(3) in _CENTRE_TYPES:
            continue
        # "3 Melville Rd Shopping Centre": followed by a centre name -> a shop number
        if re.match(r"\s*(SHOPPING|CENTRE|CENTER|PLAZA|MALL|ARCADE|VILLAGE|MARKETPLACE|SQUARE)\b",
                    a[m.end():]):
            continue
        nums = [n for n in m.group(1).replace(" ", "").split("-") if n]
        name, typ = m.group(2).strip(), _ABBR.get(m.group(3), m.group(3))
        if not name:                     # "29 Broadway": the type word is the street name
            name, typ = typ, ""
        return nums, name, typ
    return [], "", ""


_SHOPNUM_PREFIX = re.compile(r"\b(SHOPS?|SUITES?|UNITS?|KIOSKS?|TENANCY|TENANCIES|LOTS?|ROOMS?|LEVEL)\s*$")
_CENTRE_WORDS = {"CENTRE", "CENTER", "PLAZA", "SQUARE", "MALL", "ARCADE", "VILLAGE", "MARKETPLACE",
                 "SHOPPING", "BUILDING", "WESTFIELD", "CENTREPOINT", "COMPLEX", "HOSPITAL", "STATION"}
_CENTRE_TYPES = {"PLAZA", "SQUARE", "MALL", "ARCADE"}
_SHOP_RE = re.compile(r"\b(?:SHOPS?|KIOSKS?|SUITES?|UNITS?|TENANCY|ROOMS?)\s+((?:[A-Z]{0,2}\d+[A-Z]?"
                      r"(?:\s*(?:,|&|AND|-)\s*)?)+)")


def _lettered_shop_match(reg_address: str, g_addr: str) -> bool:
    """Lettered tenancy codes (T6B, MM1, GR172, SP247) are distinctive: the same code in both
    addresses (same postcode checked by the caller) is the same shop."""
    reg = set()
    for m in _SHOP_RE.finditer((reg_address or "").upper()):
        reg |= {t for t in re.findall(r"[A-Z]{1,3}\d+[A-Z]?", m.group(1))}
    gw = set(re.findall(r"[A-Z0-9]+", (g_addr or "").upper()))
    return bool(reg & gw)


def _core_shop(tok: str) -> str:
    """'G120' / 'T03' / 'B6' / '6B' / '094' / 'MM003A' -> '120' / '3' / '6' / '6' / '94' / '3'."""
    m = re.search(r"\d+", tok)
    return str(int(m.group())) if m else ""


_CENTRE_NUM_RE = re.compile(
    r"(?<![A-Z0-9/])([A-Z]{0,2}\d+[A-Z]?)(?:\s*-\s*([A-Z]{0,2}\d+[A-Z]?))?\s+(?:[A-Z']+\s+){0,3}?"
    r"(?:CENTRE|CENTER|PLAZA|SQUARE|MALL|ARCADE|VILLAGE|MARKETPLACE|SHOPPINGTOWN|WESTFIELD|"
    r"SHOPPING)\b")


def _centre_numbers(text: str) -> set[str]:
    out: set[str] = set()
    for m in _CENTRE_NUM_RE.finditer(text):
        out |= {_core_shop(t) for t in m.groups() if t}
    return out


def _shop_numbers(address: str) -> set[str]:
    out: set[str] = set()
    a = re.sub(r"\b(SHOPS?|SH|UNITS?|SUITES?)(?=\d)", r"\1 ", (address or "").upper())
    for m in _SHOP_RE.finditer(a):
        out |= {_core_shop(t) for t in re.findall(r"[A-Z]{0,2}\d+[A-Z]?", m.group(1))}
    out |= _centre_numbers(" ".join(a.replace(",", " ").split()))
    return out - {""}


def _norm_addr(s: str) -> str:
    s = (s or "").upper().replace("'", "").replace("’", "")
    for k, v in (("N", "NORTH"), ("S", "SOUTH"), ("E", "EAST"), ("W", "WEST"), ("MT", "MOUNT")):
        s = re.sub(r"\b%s\b(?=\s+[A-Z])" % k, v, s)
    return s


def _edit1(a: str, b: str, limit: int) -> bool:
    if abs(len(a) - len(b)) > limit:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
        prev = cur
    return prev[-1] <= limit


def _word_in(w: str, words: set[str]) -> bool:
    if w in words:
        return True
    lim = 2 if len(w) >= 8 else (1 if len(w) >= 5 else 0)
    return lim > 0 and any(_edit1(w, x, lim) for x in words if x[:1] == w[:1])


# ------------------------------------------------------------------ business-name matching
_GENERIC = {"pharmacy", "pharmacies", "chemist", "chemists", "the", "and", "of", "co", "pty",
            "ltd", "nsw", "inc", "au", "plus", "dispensary", "apothecary", "store", "s",
            "compounding", "health", "healthcare", "shop", "late", "night", "day", "7",
            "seven", "days", "amp", "discount", "outlet"}
# "medical", "centre" stay distinctive: "Chatswood Pharmacy" != "Medical Centre Pharmacy Chatswood"
_PHARMACY_WORDS = {"pharmacy", "pharmacies", "chemist", "chemists", "apothecary", "dispensary",
                   "compounding", "drug", "drugstore", "pharma", "pharmacist", "chemmart"}
_BRANDS = {"priceline": "priceline", "terrywhite": "terrywhite", "chemmart": "terrywhite",
           "amcal": "amcal", "blooms": "blooms", "chemistwarehouse": "cwh", "warehouse": "cwh",
           "mychemist": "cwh", "pharmacy4less": "p4l", "4less": "p4l", "goodprice": "goodprice",
           "capital": "capital", "soul": "soulpatts", "pattinson": "soulpatts",
           "nationalpharmacies": "natpharm", "directchemistoutlet": "dco", "starchem": "starchem",
           "pharmasave": "pharmasave", "chemsave": "chemsave", "discountdrugstore": "dds",
           "drugstore": "dds", "chemistdiscountcentre": "cdc", "wizard": "wizard",
           "advantage": "advantage", "alliance": "alliance", "friendlies": "friendlies",
           "superpharmacy": "superpharm", "chempro": "chempro", "livelife": "livelife",
           "cincotta": "cincotta", "malouf": "malouf", "healthsave": "healthsave",
           "unichem": "unichem", "guardian": "guardian"}
_JOIN = [("terry white", "terrywhite"), ("chemist warehouse", "chemistwarehouse"),
         ("pharmacy 4 less", "pharmacy4less"), ("pharmacy4 less", "pharmacy4less"),
         ("good price", "goodprice"), ("my chemist", "mychemist"),
         ("direct chemist outlet", "directchemistoutlet"), ("discount drug store", "discountdrugstore"),
         ("national pharmacies", "nationalpharmacies"), ("super pharmacy", "superpharmacy"),
         ("chemist discount centre", "chemistdiscountcentre"), ("live life", "livelife")]


def _tokens(name: str, suburb: str = "") -> tuple[set[str], set[str], set[str]]:
    s = (name or "").lower().replace("&", " and ").replace("+", " ")
    s = re.sub(r"['’`]", "", s)                       # Howle's == Howles, Miller's == Millers
    s = re.sub(r"\bmt\b\.?", "mount", s)                 # "Mt. Druitt" == suburb MOUNT DRUITT
    for a, b in _JOIN:
        s = s.replace(a, b)
    words = re.sub(r"[^a-z0-9 ]", " ", s).split()
    brands = {_BRANDS[w] for w in words if w in _BRANDS}
    sub = set(re.sub(r"[^a-z0-9 ]", " ", (suburb or "").lower()).split())
    distinct = {w for w in words if w not in _GENERIC and w not in _BRANDS}
    return distinct, brands, sub


def same_business(reg_name: str, g_name: str, suburb: str) -> tuple[bool, float]:
    a, brand_a, sub = _tokens(reg_name, suburb)
    b, brand_b, _ = _tokens(g_name, suburb)
    a, b = a - sub, b - sub                # suburb words never count toward a match
    if brand_a != brand_b:
        # two different chains, or a chain vs a name with nothing distinctive
        # (Priceline North Rocks != "North Rocks Pharmacy") -> different shops. A banner
        # only one side carries is fine when the distinctive words match
        # ("Frenchmans Road Pharmacy" == "Healthsave Frenchmans Road Pharmacy").
        if (brand_a and brand_b) or not a or not b:
            return False, 0.0
    if not a and not b:                    # both just "<suburb> pharmacy" (+ same brand)
        return True, 1.0
    if not a or not b:
        return False, 0.0
    j = len(a & b) / len(a | b)
    if j >= 0.5:
        return True, j
    if (a <= b or b <= a) and len(a ^ b) <= 1:
        return True, 0.5
    return False, j


def pharmacy_like(c: dict[str, Any]) -> bool:
    """A Google result that is actually a pharmacy (not the medical centre next door)."""
    if set(c.get("types") or []) & {"pharmacy", "drugstore"}:
        return True
    words = set(re.sub(r"[^a-z0-9 ]", " ", (c.get("name") or "").lower()).split())
    return bool(words & (_PHARMACY_WORDS | set(_BRANDS)))


def _num_agrees(nums: list[str], ga: str, postcode: str, exact: bool = False) -> bool:
    ints = [int(re.match(r"\d+", n).group()) for n in nums if re.match(r"\d+", n)]
    if not ints:
        return False
    lo, hi = min(ints), max(ints)
    gnums = [int(x) for x in re.findall(r"(?<![0-9])\d+(?![0-9])", ga) if x != str(postcode)]
    tol = 0 if exact else (2 if hi > lo else 4)   # ranges cover their span; single numbers +-4
    return any(lo - tol <= g <= hi + tol for g in gnums)


def generic_name(reg_name: str, suburb: str) -> bool:
    """Name is only '<suburb> pharmacy/chemist' (+generic words): it identifies nothing, so the
    address has to carry the match ("Moorebank Pharmacy" vs "Moorebank Day & Night Pharmacy")."""
    a, brands, sub = _tokens(reg_name, suburb)
    return not (a - sub) and not brands      # "Priceline Pharmacy Canterbury" does identify a shop


def address_agrees(g_addr: str, nums: list[str], sname: str, g_lat: float, g_lng: float,
                   ap: tuple[float, float] | None, reg_address: str = "", suburb: str = "",
                   postcode: str = "", strict: bool = False) -> tuple[bool, bool, bool]:
    """(agrees, text_ok, near_ok). Text: same street (fuzzy spelling) + same/adjacent number;
    or, with no street number, a shared street/place name in the same postcode; or the same
    shop number in the same postcode. Near: within 150 m of the AddressPoint."""
    ga = _norm_addr(g_addr)
    gw = set(re.findall(r"[A-Z0-9]+", ga.replace("CENTERPOINT", "CENTREPOINT")))
    same_area = bool(ga) and (str(postcode) in ga or (suburb or "").upper() in ga)
    street_ok = False
    if sname:
        sn = _norm_addr(sname)
        core = [w for w in re.findall(r"[A-Z0-9]+", sn) if len(w) > 2 and w not in ("THE", "AND")] \
            or re.findall(r"[A-Z0-9]+", sn)
        compact = re.sub(r"[^A-Z0-9]", "", ga)
        name_hit = (all(_word_in(w, gw) for w in core)
                    or (len(core) > 1 and "".join(core) in compact)              # BROAD ARROW == BROADARROW
                    or (len(core) == 1 and len(core[0]) >= 6 and core[0] in compact))  # HAYDENBROOK == HAYDEN BROOK
        street_ok = name_hit and (not nums or _num_agrees(nums, ga, postcode, exact=strict))
    elif reg_address and same_area:
        streets, place = _address_words(_norm_addr(reg_address), suburb)
        street_ok = any(_word_in(w, gw) for w in (streets | place))
    if not street_ok and same_area and reg_address:
        # same shop number: "Shop 45 Richmond Marketplace" ~ "Shop 45/78 March St"
        street_ok = (bool((_shop_numbers(reg_address) & _google_shops(g_addr)) - {"1"})  # "Shop 1" proves little
                     or _lettered_shop_match(reg_address, g_addr))
    near_ok = ap is not None and hav_m(ap[0], ap[1], g_lat, g_lng) <= ADDR_AGREE_M
    if strict:
        return street_ok, street_ok, near_ok
    return street_ok or near_ok, street_ok, near_ok


# ------------------------------------------------------------------ lookups (cache-aware)
def addresspoint_exact(client: httpx.Client, nums: list[str], sname: str, styp: str, suburb: str,
                       cache: dict | None = None) -> tuple[tuple[float, float] | None, str]:
    """Exact NSW AddressPoint for the registered street address (fast, indexed lookup)."""
    cache = cache if cache is not None else {}
    if not (nums and sname and suburb):
        return None, ""
    sub = suburb.upper()
    for n in ((["-".join(nums)] + nums) if len(nums) > 1 else nums):
        q = " ".join(x for x in (n, sname, styp, sub) if x)
        ck = "AP|" + q
        if ck not in cache:
            r = None
            for _ in range(3):
                try:
                    resp = client.get(NSW_ADDR_URL, params={
                        "where": "address = '%s'" % q.replace("'", "''"),
                        "outFields": "address", "returnGeometry": "true", "outSR": "4326",
                        "f": "json", "resultRecordCount": "1"}, timeout=30)
                    feats = resp.json().get("features", [])
                    r = [feats[0]["geometry"]["y"], feats[0]["geometry"]["x"]] if feats else []
                    break
                except Exception:  # noqa: BLE001 - network blip; retry then give up
                    time.sleep(2)
            if r is None:
                continue
            cache[ck] = r
        if cache[ck]:
            return (cache[ck][0], cache[ck][1]), q
    return None, ""


def addresspoint_street(client: httpx.Client, nums: list[str], sname: str, styp: str, suburb: str,
                        near: tuple[float, float] | None, cache: dict | None = None
                        ) -> tuple[tuple[float, float] | None, str]:
    """No exact point: the nearest house number (same parity preferred) on the same street in
    the same suburb. Bounded to 3 km around `near` so the server uses its spatial index
    (an unbounded 'LIKE %street' scan of the state table takes ~30 s)."""
    cache = cache if cache is not None else {}
    if not (nums and sname and suburb):
        return None, ""
    m = re.match(r"\d+", nums[0])
    if not m:
        return None, ""
    target = int(m.group())
    sub = suburb.upper()
    street_sub = " ".join(x for x in (sname, styp, sub) if x)
    ck = f"APST|{street_sub}"
    if ck not in cache:
        params = {"where": "address LIKE '%% %s'" % street_sub.replace("'", "''"),
                  "outFields": "address,housenumber", "returnGeometry": "true", "outSR": "4326",
                  "f": "json", "resultRecordCount": "2000"}
        if near:
            params.update(geometry=f"{near[1]},{near[0]}", geometryType="esriGeometryPoint",
                          inSR="4326", spatialRel="esriSpatialRelIntersects",
                          distance="3000", units="esriSRUnit_Meter")
        pts = None
        for _ in range(3):
            try:
                resp = client.get(NSW_ADDR_URL, params=params, timeout=60)
                pts = [[f["attributes"].get("housenumber") or "", f["geometry"]["y"], f["geometry"]["x"]]
                       for f in resp.json().get("features", [])]
                break
            except Exception:  # noqa: BLE001
                time.sleep(2)
        if pts is None:
            return None, ""
        if not pts and near:
            return None, ""          # don't cache a miss that may only be the 3 km bound
        cache[ck] = pts
    best = None
    for hn, y, x in cache[ck]:
        mm = re.match(r"\d+", str(hn))
        if not mm:
            continue
        n = int(mm.group())
        key = (abs(n - target), (n % 2) != (target % 2))
        if best is None or key < best[0]:
            best = (key, y, x, hn)
    if best and best[0][0] <= NEAREST_NO_MAX_GAP:
        return (best[1], best[2]), f"~{best[3]} {street_sub} (nearest no.)"
    return None, ""


def places_search(client: httpx.Client, query: str, bias: tuple[float, float] | None,
                  cache: dict | None = None, key: str | None = None) -> list[dict[str, Any]] | None:
    cache = cache if cache is not None else {}
    key = key or places_key()
    ck = "G|" + query + "|" + ("%.4f,%.4f" % bias if bias else "")
    if ck in cache:
        return cache[ck]
    if not key:
        return None
    body: dict[str, Any] = {"textQuery": query, "regionCode": "AU", "maxResultCount": 5}
    if bias:
        body["locationBias"] = {"circle": {"center": {"latitude": bias[0], "longitude": bias[1]},
                                           "radius": 2000.0}}
    for _ in range(4):
        try:
            r = client.post(PLACES_URL, headers={
                "X-Goog-Api-Key": key,
                "X-Goog-FieldMask": ("places.displayName,places.formattedAddress,places.location,"
                                     "places.types,places.businessStatus")},
                json=body, timeout=30)
            if r.status_code == 429:
                time.sleep(15)
                continue
            r.raise_for_status()
            out = [{"name": p.get("displayName", {}).get("text", ""),
                    "addr": p.get("formattedAddress", ""),
                    "lat": p["location"]["latitude"], "lng": p["location"]["longitude"],
                    "types": p.get("types", []), "status": p.get("businessStatus", "")}
                   for p in r.json().get("places", [])]
            cache[ck] = out
            return out
        except Exception:  # noqa: BLE001
            time.sleep(3)
    return None


# ------------------------------------------------------------------ the one rule
def locate(client: httpx.Client, name: str, address: str, suburb: str, postcode: str,
           pin: tuple[float, float] | None = None, cache: dict | None = None,
           key: str | None = None) -> dict[str, Any]:
    """Return {status, lat, lng, g_name, g_addr, g_status, ap_lat, ap_lng, ap_q, street}."""
    cache = cache if cache is not None else {}
    pin = pin if pin and pin[0] and pin[1] else None
    nums, sname, styp = parse_street(address, suburb)
    ap, apq = addresspoint_exact(client, nums, sname, styp, suburb, cache)
    street = " ".join(["-".join(nums), sname, styp]).strip() if sname else ""
    bias = ap or pin
    q1 = f"{name}, {street + ', ' if street else ''}{suburb.title()} NSW {postcode}"
    cands1 = places_search(client, q1, bias, cache, key) or []

    if ap is None and sname:
        # no exact AddressPoint: nearest house number on the street, searched around the
        # current pin, else around Google's same-business (or first) candidate
        near = pin
        if near is None:
            for c in cands1:
                if same_business(name, c["name"], suburb)[0]:
                    near = (c["lat"], c["lng"])
                    break
        if near is None and cands1:
            near = (cands1[0]["lat"], cands1[0]["lng"])
        ap, apq = addresspoint_street(client, nums, sname, styp, suburb, near, cache)

    gen = generic_name(name, suburb)

    def pick(cands):
        best = None
        for c in cands or []:
            if not pharmacy_like(c):
                continue
            ok, score = same_business(name, c["name"], suburb)
            if not ok:
                continue
            agree, st_ok, near_ok = address_agrees(c["addr"], nums, sname, c["lat"], c["lng"], ap,
                                                   address, suburb, postcode, strict=gen)
            d = hav_m(bias[0], bias[1], c["lat"], c["lng"]) if bias else 0.0
            rank = (agree, st_ok, score, -d)
            if best is None or rank > best[0]:
                best = (rank, c, agree)
        return best

    best = pick(cands1)
    cands2: list[dict[str, Any]] = []
    if best is None or not best[2]:
        cands2 = places_search(client, f"{name}, {suburb.title()} NSW {postcode}", bias, cache, key) or []
        b2 = pick(cands2)
        if b2 and (best is None or b2[0] > best[0]):
            best = b2

    out: dict[str, Any] = {"street": street, "ap_q": apq, "basis": "",
                           "ap_lat": ap[0] if ap else None, "ap_lng": ap[1] if ap else None,
                           "g_name": "", "g_addr": "", "g_status": "", "g_lat": None, "g_lng": None}
    if best is not None and best[2]:
        c = best[1]
        out.update(status="VERIFIED", basis="name+address", lat=c["lat"], lng=c["lng"],
                   g_name=c["name"], g_addr=c["addr"], g_status=c["status"], g_lat=c["lat"], g_lng=c["lng"])
        return out
    # The register's trading name often differs from the shopfront banner Google shows
    # ("Sutherland Community Pharmacy" = "TerryWhite Chemmart Sutherland", same 796 Old Princes
    # Hwy). One licence = one premises, so the pharmacy Google lists AT the registered premises
    # is this pharmacy's shopfront.
    prem = premises_match(cands1 + cands2, nums, sname, address, suburb, postcode)
    if prem is not None:
        out.update(status="VERIFIED", basis="premises", lat=prem["lat"], lng=prem["lng"],
                   g_name=prem["name"], g_addr=prem["addr"], g_status=prem["status"],
                   g_lat=prem["lat"], g_lng=prem["lng"])
        return out
    if best is not None:
        c = best[1]
        out.update(g_name=c["name"], g_addr=c["addr"], g_status=c["status"],
                   g_lat=c["lat"], g_lng=c["lng"])
        out["status"] = "GOOGLE_ELSEWHERE"
    else:
        out["status"] = "ADDRESS"
    if not ap and out["status"] == "ADDRESS":
        # no NSW AddressPoint and no same-business listing: geocode the registered address
        # itself (same postcode only). Not used to move a GOOGLE_ELSEWHERE pin: a text geocode
        # of a corner/centre address is too weak to override a same-named Google listing.
        g = address_geocode(client, address, postcode, cache, key)
        if g:
            ap = (g[0], g[1])
            out.update(ap_lat=g[0], ap_lng=g[1], ap_q=f"Google geocode of address: {g[2]}")
    if ap:
        out.update(lat=ap[0], lng=ap[1])
    else:
        out.update(status="UNRESOLVED" if out["status"] == "ADDRESS" else out["status"],
                   lat=None, lng=None)
    return out


def resolve_collisions(rows: list[dict[str, Any]]) -> int:
    """Two licences can't share one shopfront. Where 2+ VERIFIED rows claim the same Google
    listing, keep the one whose registered street address matches it (name+address beats
    premises; exact street number beats a nearby one) and demote the rest to their registered
    address. Rows need: status, basis, true_lat, true_lng, g_name, g_addr, address, suburb,
    ap_lat, ap_lng, pin_lat, pin_lng. Returns the number demoted (rows are edited in place)."""
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for r in rows:
        if r.get("status") == "VERIFIED" and r.get("true_lat") is not None:
            groups.setdefault((round(r["true_lat"], 6), round(r["true_lng"], 6), r.get("g_name")), []).append(r)

    def score(r):
        nums, _, _ = parse_street(r.get("address") or "", r.get("suburb") or "")
        ints = [int(re.match(r"\d+", n).group()) for n in nums if re.match(r"\d+", n)]
        gnums = [int(x) for x in re.findall(r"(?<![0-9])\d+(?![0-9])", r.get("g_addr") or "")]
        exact = bool(ints) and any(min(ints) <= g <= max(ints) for g in gnums)
        d = (hav_m(r["ap_lat"], r["ap_lng"], r["true_lat"], r["true_lng"])
             if r.get("ap_lat") is not None else 1e9)
        shop = bool((_shop_numbers(r.get("address") or "") & _google_shops(r.get("g_addr") or "")) - {"1"})
        distinctive = not generic_name(r.get("trading_name") or "", r.get("suburb") or "")
        return (r.get("basis") == "name+address", shop, exact, distinctive, -d)

    demoted = 0
    for claim in groups.values():
        if len(claim) < 2:
            continue
        claim.sort(key=score, reverse=True)
        for r in claim[1:]:
            demoted += 1
            r["basis"] = f"lost listing to {claim[0].get('registration_number', '')}"
            if r.get("ap_lat") is not None:
                r.update(status="ADDRESS", true_lat=r["ap_lat"], true_lng=r["ap_lng"])
            else:
                r.update(status="UNRESOLVED", true_lat=r.get("pin_lat"), true_lng=r.get("pin_lng"))
            if r.get("pin_lat") is not None and r.get("true_lat") is not None:
                r["dist_m"] = round(hav_m(r["pin_lat"], r["pin_lng"], r["true_lat"], r["true_lng"]), 1)
    return demoted


def _google_shops(g_addr: str) -> set[str]:
    gu = re.sub(r"\b(SHOPS?|SH|UNITS?|SUITES?)(?=\d)", r"\1 ", (g_addr or "").upper())
    s = set(re.findall(r"(?<![A-Z0-9])([A-Z]{0,2}\d+[A-Z]?)\s*(?:-\s*[A-Z]{0,2}\d+[A-Z]?)?\s*/", gu))
    s |= set(re.findall(r"\b(?:SHOPS?|SH|UNITS?|SUITES?)\s+([A-Z]{0,2}\d+[A-Z]?)", gu))
    return ({_core_shop(t) for t in s} | _centre_numbers(" ".join(_norm_addr(gu).replace(",", " ").split()))) - {""}


def premises_match(cands: list[dict[str, Any]], nums: list[str], sname: str, address: str,
                   suburb: str, postcode: str) -> dict[str, Any] | None:
    """The single pharmacy Google lists at exactly the registered premises: same street name,
    same street number (or inside the registered range), same postcode/suburb, and -- when the
    register gives a shop number -- the same shop number. Ambiguous (2+ pharmacies) -> None."""
    if not (nums and sname):
        return None
    ints = [int(re.match(r"\d+", n).group()) for n in nums if re.match(r"\d+", n)]
    if not ints:
        return None
    lo, hi = min(ints), max(ints)
    core = [w for w in re.findall(r"[A-Z0-9]+", _norm_addr(sname)) if len(w) > 2 and w not in ("THE", "AND")] \
        or re.findall(r"[A-Z0-9]+", _norm_addr(sname))
    at: dict[tuple[str, str], dict[str, Any]] = {}
    for c in cands:
        if not pharmacy_like(c):
            continue
        ga = _norm_addr(c.get("addr"))
        if not (str(postcode) in ga or (suburb or "").upper() in ga):
            continue
        gw = set(re.findall(r"[A-Z0-9]+", ga))
        if not all(_word_in(w, gw) for w in core):
            continue
        gnums = [int(x) for x in re.findall(r"(?<![0-9])\d+(?![0-9])", ga) if x != str(postcode)]
        if not any(lo <= g <= hi for g in gnums):
            continue
        at[(c["name"], c["addr"])] = c
    found = list(at.values())
    if not found:
        return None
    reg_shops = _shop_numbers(address)
    if reg_shops:
        hits = [c for c in found if reg_shops & _google_shops(c["addr"])]
        if len(hits) == 1:
            return hits[0]
        return None                    # 0 or 2+ shop matches: not provably this shop
    return found[0] if len(found) == 1 else None


def address_geocode(client: httpx.Client, address: str, postcode: str, cache: dict | None = None,
                    key: str | None = None) -> tuple[float, float, str] | None:
    a = " ".join((address or "").replace("\n", " ").split())
    if not a:
        return None
    if "NSW" not in a.upper():
        a += f" NSW {postcode}"
    for c in places_search(client, a, None, cache, key) or []:
        if str(postcode) and str(postcode) in (c.get("addr") or ""):
            return c["lat"], c["lng"], c.get("addr", "")
    return None
