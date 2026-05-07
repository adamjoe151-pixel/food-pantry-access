"""
analyze.py — Food Pantry Access Analyzer
NYC Tri-State Area: 5 Boroughs + NJ + CT Fairfield

Single-file pipeline:
  1. Fetch Census ACS demographic data
  2. Fetch census tract boundaries (Census shapefiles)
  3. Fetch food pantry locations (NYC Open Data + OpenStreetMap)
  4. Assign pantries to tracts (ray-casting point-in-polygon)
  5. Score each tract and print a full terminal report

No external libraries required — stdlib only (requests is the only dep).
Run: python3 analyze.py
"""

import requests
import json
import os
import time
import struct
import zipfile
import io
import sys
from collections import defaultdict

# ── Configuration ─────────────────────────────────────────────────

CENSUS_API_KEY = ""   # optional — free at api.census.gov/data/key_signup.html

COUNTIES = {
    "36": ["005", "047", "061", "081", "085"],  # NY: Bronx, Brooklyn, Manhattan, Queens, Staten Island
    "34": ["003", "017", "013", "039", "031"],  # NJ: Bergen, Hudson, Essex, Union, Passaic
    "09": ["001"],                               # CT: Fairfield
}

COUNTY_NAMES = {
    "36005": "Bronx",
    "36047": "Brooklyn",
    "36061": "Manhattan",
    "36081": "Queens",
    "36085": "Staten Island",
    "34003": "Bergen, NJ",
    "34017": "Hudson, NJ",
    "34013": "Essex, NJ",
    "34039": "Union, NJ",
    "34031": "Passaic, NJ",
    "09001": "Fairfield, CT",
}

BOUNDING_BOX = "40.35,-74.60,41.40,-73.40"

LOW_INCOME_POVERTY_THRESHOLD = 0.20   # poverty rate >= 20%
LOW_INCOME_INCOME_FRACTION   = 0.80   # median income <= 80% of area median
ADEQUATE_DENSITY_THRESHOLD   = 1.0    # >= 1 pantry per 10,000 residents

ACS_YEAR = "2022"
ACS_VARIABLES = [
    "NAME",
    "B01003_001E",  # Total population
    "B17001_001E",  # Population for poverty determination
    "B17001_002E",  # Below poverty level
    "B19013_001E",  # Median household income
]

DATA_DIR = "data"
os.makedirs(DATA_DIR, exist_ok=True)

CACHE = {
    "acs":      os.path.join(DATA_DIR, "acs_data.json"),
    "tracts":   os.path.join(DATA_DIR, "tracts.geojson"),
    "pantries": os.path.join(DATA_DIR, "pantries_raw.json"),
}


# ── Helpers ───────────────────────────────────────────────────────

def _configured_county_geoids():
    return {
        f"{state}{county}"
        for state, counties in COUNTIES.items()
        for county in counties
    }


def _warn_missing(found, label):
    missing = sorted(_configured_county_geoids() - set(found))
    if missing:
        print(f"  WARNING: {label} missing counties: {', '.join(missing)}")


# ── 1. Census ACS ─────────────────────────────────────────────────

def fetch_acs():
    print("[1/3] Fetching Census ACS demographic data...")
    all_rows = []

    for state, county_list in COUNTIES.items():
        params = {
            "get": ",".join(ACS_VARIABLES),
            "for": "tract:*",
            "in":  f"state:{state} county:{','.join(county_list)}",
        }
        if CENSUS_API_KEY:
            params["key"] = CENSUS_API_KEY

        try:
            resp = requests.get(
                f"https://api.census.gov/data/{ACS_YEAR}/acs/acs5",
                params=params, timeout=30
            )
            resp.raise_for_status()
            rows = resp.json()
        except Exception as e:
            print(f"  ERROR state {state}: {e}")
            continue

        if not isinstance(rows, list) or len(rows) < 2:
            print(f"  ERROR state {state}: unexpected response")
            continue

        headers, data_rows = rows[0], rows[1:]
        for row in data_rows:
            all_rows.append(dict(zip(headers, row)))
        print(f"  State {state}: {len(data_rows)} tracts")
        time.sleep(0.5)

    found = {f"{r.get('state','')}{r.get('county','')}" for r in all_rows}
    _warn_missing(found, "ACS")
    with open(CACHE["acs"], "w") as f:
        json.dump(all_rows, f)
    print(f"  Saved {len(all_rows)} ACS records")
    return all_rows


# ── 2. Census Tract Boundaries ────────────────────────────────────

CBF_BASE = "https://www2.census.gov/geo/tiger/GENZ2022/shp"


def _parse_dbf(data):
    num_records = struct.unpack_from('<I', data, 4)[0]
    header_size = struct.unpack_from('<H', data, 8)[0]
    fields, pos = [], 32
    while pos < header_size - 1 and data[pos] != 0x0D:
        name = data[pos:pos+11].split(b'\x00')[0].decode('ascii', errors='replace')
        flen = data[pos+16]
        fields.append((name, flen))
        pos += 32
    records, pos = [], header_size
    for _ in range(num_records):
        if pos >= len(data):
            break
        deleted = (data[pos] == 0x2A)
        pos += 1
        rec = {}
        for name, flen in fields:
            rec[name] = data[pos:pos+flen].decode('ascii', errors='replace').strip()
            pos += flen
        if not deleted:
            records.append(rec)
    return records


def _ring_signed_area(ring):
    if len(ring) < 4:
        return 0.0
    area = sum(
        (ring[i][0] * ring[i+1][1]) - (ring[i+1][0] * ring[i][1])
        for i in range(len(ring) - 1)
    )
    return area / 2.0


def _point_in_ring(px, py, ring):
    inside, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _parts_to_geojson(parts, points):
    rings = []
    for i, start in enumerate(parts):
        end = parts[i+1] if i+1 < len(parts) else len(points)
        ring = points[start:end]
        if not ring:
            continue
        if ring[0] != ring[-1]:
            ring = ring + [ring[0]]
        rings.append(ring)
    if not rings:
        return None
    polygons, current = [], None
    for ring in rings:
        is_hole = _ring_signed_area(ring) > 0
        if current is None or not is_hole:
            current = [ring]
            polygons.append(current)
        else:
            placed = False
            for poly in reversed(polygons):
                if _point_in_ring(ring[0][0], ring[0][1], poly[0]):
                    poly.append(ring)
                    placed = True
                    break
            if not placed:
                current = [ring]
                polygons.append(current)
    if len(polygons) == 1:
        return {"type": "Polygon", "coordinates": polygons[0]}
    return {"type": "MultiPolygon", "coordinates": polygons}


def _parse_shp(data, dbf_records, county_set):
    features, pos, rec_idx = [], 100, 0
    while pos < len(data) - 8:
        content_len = struct.unpack_from('>i', data, pos+4)[0]
        next_rec    = pos + 8 + content_len * 2
        pos        += 8
        shape_type  = struct.unpack_from('<i', data, pos)[0]
        pos        += 4
        if shape_type in (5, 15, 25):
            pos       += 32
            num_parts  = struct.unpack_from('<i', data, pos)[0]; pos += 4
            num_points = struct.unpack_from('<i', data, pos)[0]; pos += 4
            parts      = list(struct.unpack_from(f'<{num_parts}i', data, pos)); pos += 4 * num_parts
            pts = []
            for _ in range(num_points):
                x, y = struct.unpack_from('<2d', data, pos)
                pts.append([x, y])
                pos += 16
            attrs = dbf_records[rec_idx] if rec_idx < len(dbf_records) else {}
            geoid = attrs.get('GEOID', '')
            if not county_set or geoid[:5] in county_set:
                geom = _parts_to_geojson(parts, pts)
                if geom:
                    features.append({
                        'type': 'Feature', 'geometry': geom,
                        'properties': {
                            'GEOID':    geoid,
                            'STATEFP':  attrs.get('STATEFP', ''),
                            'COUNTYFP': attrs.get('COUNTYFP', ''),
                            'NAME':     attrs.get('NAME', ''),
                        },
                    })
        pos = next_rec
        rec_idx += 1
    return features


def fetch_tracts():
    print("[2/3] Fetching census tract boundaries...")
    all_features = []
    for state, county_list in COUNTIES.items():
        county_set = {state + c for c in county_list}
        url = f"{CBF_BASE}/cb_2022_{state}_tract_500k.zip"
        print(f"  Downloading state {state}...")
        try:
            resp = requests.get(url, timeout=120)
            resp.raise_for_status()
            zf       = zipfile.ZipFile(io.BytesIO(resp.content))
            names    = zf.namelist()
            shp_data = zf.read(next(n for n in names if n.endswith('.shp')))
            dbf_data = zf.read(next(n for n in names if n.endswith('.dbf')))
        except Exception as e:
            print(f"  ERROR state {state}: {e}")
            continue
        feats = _parse_shp(shp_data, _parse_dbf(dbf_data), county_set)
        all_features.extend(feats)
        print(f"  State {state}: {len(feats)} tracts")
    found = {
        f"{f['properties'].get('STATEFP','')}{f['properties'].get('COUNTYFP','')}"
        for f in all_features
    }
    _warn_missing(found, "boundaries")
    fc = {"type": "FeatureCollection", "features": all_features}
    with open(CACHE["tracts"], "w") as f:
        json.dump(fc, f)
    print(f"  Saved {len(all_features)} tract geometries")
    return fc


# ── 3. Pantry Locations ───────────────────────────────────────────

NYC_FACILITIES_URL = "https://data.cityofnewyork.us/resource/ji82-xba5.json"

NYC_POSITIVE = ["food pantry","food bank","food distribution","food assistance","soup kitchen","meal","hunger","emergency food"]
NYC_NEGATIVE = ["compost","textiles","summer only feeding site","summer meals","summer feeding","garden"]

OPTYPE_MAP = {
    "Non-Profit Organization": "Non-Profit",
    "City Government":         "City Agency",
    "State Government":        "State Agency",
    "Federal Government":      "Federal Agency",
    "Religious Institution":   "Religious Organization",
}

FACTYPE_MAP = {
    "FOOD PANTRY":       "Food Pantry",
    "SOUP KITCHEN":      "Soup Kitchen",
    "FOOD BANK":         "Food Bank",
    "FOOD DISTRIBUTION": "Food Distribution",
    "EMERGENCY FOOD":    "Emergency Food",
}


def _is_food_assistance(row):
    text = " ".join(str(row.get(f,"")).lower() for f in
                    ["factype","facsubgrp","facname","services","program_name","description"])
    if any(k in text for k in NYC_NEGATIVE):
        return False
    return any(k in text for k in NYC_POSITIVE)


def fetch_nyc_pantries():
    pantries, offset = [], 0
    while True:
        try:
            rows = requests.get(NYC_FACILITIES_URL,
                                params={"$limit": 1000, "$offset": offset},
                                timeout=30).json()
        except Exception:
            break
        if not rows:
            break
        for row in rows:
            lat = row.get("latitude") or row.get("lat")
            lon = row.get("longitude") or row.get("lon")
            if not lat or not lon:
                continue
            try:
                lat, lon = float(lat), float(lon)
            except (ValueError, TypeError):
                continue
            if not _is_food_assistance(row):
                continue
            address = ", ".join(p for p in [
                row.get("address",""), row.get("city",""),
                row.get("state",""),   row.get("zipcode",""),
            ] if p)
            pantries.append({
                "id":       f"nyc_{row.get('uid', offset)}",
                "lat":      lat, "lon": lon,
                "name":     row.get("facname") or "Food Pantry",
                "type":     FACTYPE_MAP.get((row.get("factype") or "").upper(), (row.get("factype") or "Food Pantry").title()),
                "operator": (row.get("opname") or "").strip(),
                "optype":   OPTYPE_MAP.get((row.get("optype") or "").strip(), (row.get("optype") or "").strip()),
                "capacity": (row.get("capacity") or "").strip(),
                "phone":    (row.get("phone") or "").strip(),
                "website":  (row.get("url") or "").strip(),
                "email":    (row.get("email") or "").strip(),
                "address":  address,
                "source":   "NYC Open Data",
            })
        offset += 1000
        if len(rows) < 1000:
            break
        time.sleep(0.2)
    return pantries


def fetch_osm_pantries():
    bbox  = BOUNDING_BOX
    query = f"""
[out:json][timeout:90];
(
  node["amenity"="food_bank"]({bbox});
  node["amenity"="social_facility"]["social_facility"="food_bank"]({bbox});
  node["amenity"="social_facility"]["social_facility"="soup_kitchen"]({bbox});
  node["amenity"="soup_kitchen"]({bbox});
  node["social_facility"~"food_bank|soup_kitchen|food_pantry"]({bbox});
  way["amenity"="food_bank"]({bbox});
  way["amenity"="social_facility"]["social_facility"="food_bank"]({bbox});
  way["amenity"="social_facility"]["social_facility"="soup_kitchen"]({bbox});
);
out center;
"""
    try:
        resp = requests.post("https://overpass-api.de/api/interpreter",
                             data={"data": query}, timeout=120)
        resp.raise_for_status()
        osm = resp.json()
    except Exception as e:
        print(f"  OSM error: {e} — skipping")
        return []
    pantries = []
    for el in osm.get("elements", []):
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if lat is None or lon is None:
            continue
        tags    = el.get("tags", {})
        address = tags.get("addr:full") or (f"{tags.get('addr:housenumber','')} {tags.get('addr:street','')}").strip()
        pantries.append({
            "id":           f"osm_{el.get('id')}",
            "lat":          lat, "lon": lon,
            "name":         tags.get("name", "Food Pantry"),
            "type":         tags.get("social_facility") or tags.get("amenity", "food_bank"),
            "operator":     "", "optype": "", "capacity": "",
            "opening_hours": tags.get("opening_hours", ""),
            "phone":        tags.get("phone", ""),
            "website":      tags.get("website", ""),
            "email":        "",
            "address":      address,
            "source":       "OpenStreetMap",
        })
    return pantries


def fetch_pantries():
    print("[3/3] Fetching food pantry locations...")
    nyc = fetch_nyc_pantries()
    print(f"  NYC Open Data: {len(nyc)} locations")
    osm = fetch_osm_pantries()
    print(f"  OpenStreetMap: {len(osm)} locations")
    seen, merged = set(), list(nyc)
    for p in nyc:
        seen.add((round(p["lat"], 3), round(p["lon"], 3)))
    for p in osm:
        key = (round(p["lat"], 3), round(p["lon"], 3))
        if key not in seen:
            seen.add(key)
            merged.append(p)
    print(f"  Total (deduplicated): {len(merged)}")
    with open(CACHE["pantries"], "w") as f:
        json.dump(merged, f)
    return merged


# ── 4. Geometry helpers ───────────────────────────────────────────

def _bbox(geom):
    gtype, coords = geom["type"], geom["coordinates"]
    flat = (
        [c for ring in coords for c in ring]       if gtype == "Polygon"
        else [c for poly in coords for ring in poly for c in ring]
    )
    if not flat:
        return None
    xs, ys = [c[0] for c in flat], [c[1] for c in flat]
    return min(xs), min(ys), max(xs), max(ys)


def _pip(lon, lat, geom):
    gtype, coords = geom["type"], geom["coordinates"]
    if gtype == "Polygon":
        return _point_in_ring(lon, lat, coords[0]) and not any(
            _point_in_ring(lon, lat, h) for h in coords[1:]
        )
    if gtype == "MultiPolygon":
        for poly in coords:
            if _point_in_ring(lon, lat, poly[0]) and not any(
                _point_in_ring(lon, lat, h) for h in poly[1:]
            ):
                return True
    return False


# ── 5. Scoring ────────────────────────────────────────────────────

def score_tract(pantries_per_10k, poverty_rate, median_income, area_median):
    low_income = (
        poverty_rate >= LOW_INCOME_POVERTY_THRESHOLD
        or (median_income > 0 and median_income <= LOW_INCOME_INCOME_FRACTION * area_median)
    )
    adequate = pantries_per_10k >= ADEQUATE_DENSITY_THRESHOLD
    if low_income and not adequate:
        return "underserved"
    if low_income and adequate:
        return "well_covered"
    if not low_income and adequate:
        return "oversupplied"
    return "neutral"


# ── 6. Report ─────────────────────────────────────────────────────

W = 62  # report width

def rule(char="─"):
    return char * W

def header(title):
    print(f"\n{rule('═')}")
    print(f"  {title}")
    print(rule('═'))

def section(title):
    print(f"\n  {title}")
    print(f"  {rule()}")


def print_report(scored, pantry_features, area_median, score_counts, source_counts, pantries_raw):
    header("FOOD PANTRY ACCESS — NYC TRI-STATE AREA")

    total_pop       = sum(t["population"] for t in scored)
    underserved_pop = sum(t["population"] for t in scored if t["score"] == "underserved")
    well_pop        = sum(t["population"] for t in scored if t["score"] == "well_covered")
    total_tracts    = len(scored)

    print(f"\n  Coverage area : 5 NYC boroughs + 10 NJ/CT counties")
    print(f"  ACS vintage   : {ACS_YEAR} 5-year estimates")
    print(f"  Pantry sources: NYC Open Data + OpenStreetMap")
    print(f"  Area median income (AMI): ${area_median:,}")

    # ── Overall score breakdown ──
    section("TRACT SCORES")
    LABELS = {
        "underserved":  "Underserved   (low income, low density)",
        "well_covered": "Well Covered  (low income, adequate density)",
        "oversupplied": "Oversupplied  (high income, adequate density)",
        "neutral":      "Neutral       (high income, low density)",
        "no_data":      "No Data       (population = 0)",
    }
    for sc, label in LABELS.items():
        cnt = score_counts.get(sc, 0)
        pct = cnt / total_tracts * 100 if total_tracts else 0
        bar = "█" * int(pct / 2)
        print(f"  {label:<44} {cnt:>5}  {pct:>5.1f}%  {bar}")

    print(f"\n  Total tracts   : {total_tracts:,}")
    print(f"  Total pantries : {len(pantries_raw):,}")
    print(f"  Total pop      : {total_pop:,}")
    print(f"\n  {underserved_pop:,} people ({underserved_pop/total_pop*100:.1f}%) live in UNDERSERVED tracts")
    print(f"  {well_pop:,} people ({well_pop/total_pop*100:.1f}%) live in WELL-COVERED tracts")

    # ── By county ──
    section("BY COUNTY")
    county_data = defaultdict(lambda: {"tracts": 0, "pop": 0, "pantries": 0,
                                        "underserved": 0, "well_covered": 0})
    for t in scored:
        c = t["county_name"]
        county_data[c]["tracts"]      += 1
        county_data[c]["pop"]         += t["population"]
        county_data[c]["pantries"]    += t["pantry_count"]
        county_data[c]["underserved"] += 1 if t["score"] == "underserved" else 0
        county_data[c]["well_covered"] += 1 if t["score"] == "well_covered" else 0

    print(f"  {'County':<20} {'Tracts':>6}  {'Pop':>9}  {'Pantries':>8}  {'Unserved':>8}  {'WellCvrd':>8}")
    print(f"  {'─'*20}  {'─'*6}  {'─'*9}  {'─'*8}  {'─'*8}  {'─'*8}")
    for name in sorted(county_data):
        d = county_data[name]
        print(
            f"  {name:<20}  {d['tracts']:>6}  {d['pop']:>9,}  "
            f"{d['pantries']:>8}  {d['underserved']:>8}  {d['well_covered']:>8}"
        )

    # ── Top underserved tracts ──
    section("TOP 20 UNDERSERVED TRACTS  (by population)")
    underserved = sorted(
        [t for t in scored if t["score"] == "underserved"],
        key=lambda t: t["population"], reverse=True
    )[:20]
    print(f"  {'GEOID':<12} {'County':<20} {'Pop':>7}  {'Poverty':>7}  {'Med Inc':>9}  {'Pantries':>8}")
    print(f"  {'─'*12}  {'─'*20}  {'─'*7}  {'─'*7}  {'─'*9}  {'─'*8}")
    for t in underserved:
        inc = f"${t['median_income']:,}" if t['median_income'] > 0 else "N/A"
        print(
            f"  {t['geoid']:<12}  {t['county_name']:<20}  "
            f"{t['population']:>7,}  {t['poverty_rate']*100:>6.1f}%  "
            f"{inc:>9}  {t['pantry_count']:>8}"
        )

    # ── Well-covered examples ──
    section("TOP 15 WELL-COVERED TRACTS  (low income + adequate pantry access)")
    well = sorted(
        [t for t in scored if t["score"] == "well_covered"],
        key=lambda t: t["pantries_per_10k"], reverse=True
    )[:15]
    print(f"  {'GEOID':<12} {'County':<20} {'Pop':>7}  {'Poverty':>7}  {'Per 10k':>7}  {'Pantries':>8}")
    print(f"  {'─'*12}  {'─'*20}  {'─'*7}  {'─'*7}  {'─'*7}  {'─'*8}")
    for t in well:
        print(
            f"  {t['geoid']:<12}  {t['county_name']:<20}  "
            f"{t['population']:>7,}  {t['poverty_rate']*100:>6.1f}%  "
            f"{t['pantries_per_10k']:>7.2f}  {t['pantry_count']:>8}"
        )

    # ── Pantry breakdown ──
    section("PANTRY BREAKDOWN BY COUNTY")
    county_pantries = defaultdict(list)
    for p in pantry_features:
        geoid = p["tract_geoid"] or ""
        county_fips = geoid[:5] if len(geoid) >= 5 else "unknown"
        name = COUNTY_NAMES.get(county_fips, county_fips or "Unassigned")
        county_pantries[name].append(p)

    for name in sorted(county_pantries):
        pantries_in_county = county_pantries[name]
        type_counts = defaultdict(int)
        for p in pantries_in_county:
            type_counts[p["type"] or "Unknown"] += 1
        type_str = ", ".join(f"{v} {k}" for k, v in sorted(type_counts.items(), key=lambda x: -x[1]))
        print(f"\n  {name}  ({len(pantries_in_county)} pantries)")
        print(f"    Types: {type_str}")
        # list first 5 pantries
        for p in pantries_in_county[:5]:
            addr = p["address"] or "no address"
            op   = f" [{p['operator']}]" if p.get("operator") else ""
            print(f"    • {p['name']}{op}  —  {addr}")
        if len(pantries_in_county) > 5:
            print(f"    ... and {len(pantries_in_county)-5} more")

    # ── Methodology ──
    section("METHODOLOGY")
    print(f"  Low income defined as:")
    print(f"    poverty rate >= {LOW_INCOME_POVERTY_THRESHOLD*100:.0f}%")
    print(f"    OR median income <= {LOW_INCOME_INCOME_FRACTION*100:.0f}% of AMI (${area_median * LOW_INCOME_INCOME_FRACTION:,.0f})")
    print(f"  Adequate pantry density: >= {ADEQUATE_DENSITY_THRESHOLD} pantry per 10,000 residents")
    print(f"  Pantry data: NYC Open Data Facilities DB + OpenStreetMap (Overpass API)")
    print(f"  Demographic data: ACS {ACS_YEAR} 5-year estimates, Census Bureau")
    print(f"  Spatial join: ray-casting point-in-polygon (stdlib only, no GIS libraries)")

    print(f"\n{rule('═')}\n")


# ── Main ──────────────────────────────────────────────────────────

def run(use_cache=False):
    print(rule('═'))
    print("  Food Pantry Access Analyzer — NYC Tri-State")
    print(rule('═'))

    # Fetch (or load from cache)
    if use_cache and all(os.path.exists(p) for p in CACHE.values()):
        print("\nUsing cached data (pass use_cache=False to re-fetch)...")
        with open(CACHE["acs"])      as f: acs_rows    = json.load(f)
        with open(CACHE["tracts"])   as f: tracts_fc   = json.load(f)
        with open(CACHE["pantries"]) as f: pantries_raw = json.load(f)
        print(f"  {len(acs_rows)} ACS records")
        print(f"  {len(tracts_fc['features'])} tract geometries")
        print(f"  {len(pantries_raw)} pantry locations")
    else:
        print()
        acs_rows     = fetch_acs()
        tracts_fc    = fetch_tracts()
        pantries_raw = fetch_pantries()

    # Build ACS lookup
    acs_by_geoid = {}
    for row in acs_rows:
        geoid = row.get("state","") + row.get("county","") + row.get("tract","")
        try:
            pop           = int(row.get("B01003_001E") or 0)
            poverty_pop   = int(row.get("B17001_001E") or 0)
            poverty_below = int(row.get("B17001_002E") or 0)
            med_income    = int(row.get("B19013_001E") or -1)
            if med_income < 0:
                med_income = -1
        except (ValueError, TypeError):
            pop, poverty_pop, poverty_below, med_income = 0, 0, 0, -1
        acs_by_geoid[geoid] = {
            "population":   pop,
            "poverty_rate": round(poverty_below / poverty_pop, 4) if poverty_pop else 0,
            "median_income": med_income,
        }

    incomes = [v["median_income"] for v in acs_by_geoid.values() if v["median_income"] > 0]
    area_median = sorted(incomes)[len(incomes)//2] if incomes else 75000
    print(f"\n  Area median household income: ${area_median:,}")

    # Build bounding box index
    print("\nBuilding tract index...")
    tract_index = []
    for feat in tracts_fc["features"]:
        geom  = feat.get("geometry")
        geoid = feat["properties"].get("GEOID","")
        if not geom:
            continue
        bbox = _bbox(geom)
        tract_index.append((geoid, geom, bbox))

    # Assign pantries to tracts
    print(f"Assigning {len(pantries_raw)} pantries to tracts...")
    pantry_counts   = {}
    pantry_features = []
    for i, p in enumerate(pantries_raw):
        lon, lat    = p["lon"], p["lat"]
        assigned    = None
        for geoid, geom, bbox in tract_index:
            if bbox is None:
                continue
            mn, ms, mx, my = bbox
            if not (mn <= lon <= mx and ms <= lat <= my):
                continue
            if _pip(lon, lat, geom):
                assigned = geoid
                break
        if assigned:
            pantry_counts[assigned] = pantry_counts.get(assigned, 0) + 1
        pantry_features.append({
            "name":     p.get("name",""),
            "type":     p.get("type",""),
            "optype":   p.get("optype",""),
            "operator": p.get("operator",""),
            "capacity": p.get("capacity",""),
            "phone":    p.get("phone",""),
            "email":    p.get("email",""),
            "website":  p.get("website",""),
            "address":  p.get("address",""),
            "source":   p.get("source",""),
            "tract_geoid": assigned,
        })
        if (i+1) % 100 == 0:
            print(f"  ...{i+1}/{len(pantries_raw)}")

    assigned_count = sum(1 for p in pantry_features if p["tract_geoid"])
    print(f"  {assigned_count}/{len(pantries_raw)} pantries assigned to a tract")

    # Score tracts
    print("Scoring tracts...")
    scored       = []
    score_counts = defaultdict(int)
    source_counts = defaultdict(int)
    for p in pantries_raw:
        source_counts[p.get("source","Unknown")] += 1

    for feat in tracts_fc["features"]:
        props  = feat.get("properties", {})
        geoid  = props.get("GEOID","")
        cfips  = geoid[:5]
        acs    = acs_by_geoid.get(geoid, {})
        pop    = acs.get("population", 0)
        pov    = acs.get("poverty_rate", 0)
        inc    = acs.get("median_income", -1)
        count  = pantry_counts.get(geoid, 0)
        p10k   = round(count / pop * 10000, 4) if pop > 0 else 0
        sc     = "no_data" if pop == 0 else score_tract(p10k, pov, inc, area_median)
        score_counts[sc] += 1
        scored.append({
            "geoid":            geoid,
            "county_name":      COUNTY_NAMES.get(cfips, cfips),
            "population":       pop,
            "poverty_rate":     pov,
            "median_income":    inc,
            "pantry_count":     count,
            "pantries_per_10k": p10k,
            "score":            sc,
        })

    print_report(scored, pantry_features, area_median, score_counts, source_counts, pantries_raw)


if __name__ == "__main__":
    # Pass --cache to skip re-fetching if data files already exist
    use_cache = "--cache" in sys.argv
    run(use_cache=use_cache)
