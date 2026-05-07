"""
fetch_data.py
Downloads and caches:
  1. Census ACS demographic data (population, poverty rate, median income)
  2. Census tract boundaries from Census cartographic boundary shapefiles
  3. Food pantry locations — two sources merged:
       a. NYC Open Data Facilities Database (primary source)
       b. OpenStreetMap Overpass API        (supplement / gap fill)

Run once before compute_scores.py.
"""

import requests
import json
import os
import time
import struct
import zipfile
import io
import sys

from config import (
    COUNTIES, ACS_YEAR, ACS_VARIABLES, CENSUS_API_KEY,
    BOUNDING_BOX, DATA_DIR
)

os.makedirs(DATA_DIR, exist_ok=True)


def _configured_county_geoids():
    return {
        f"{state_fips}{county_fips}"
        for state_fips, county_list in COUNTIES.items()
        for county_fips in county_list
    }


def _warn_missing_counties(found_geoids, label):
    expected = _configured_county_geoids()
    missing = sorted(expected - set(found_geoids))
    if missing:
        print(f"  WARNING: {label} missing configured counties: {', '.join(missing)}")


# ── 1. Census ACS Data ─────────────────────────────────────────────

def fetch_acs_data():
    print("\n[1/3] Fetching Census ACS data...")
    all_rows = []

    for state_fips, county_list in COUNTIES.items():
        county_str = ",".join(county_list)
        params = {
            "get": ",".join(ACS_VARIABLES),
            "for": "tract:*",
            "in": f"state:{state_fips} county:{county_str}",
        }
        if CENSUS_API_KEY:
            params["key"] = CENSUS_API_KEY

        url = f"https://api.census.gov/data/{ACS_YEAR}/acs/acs5"
        try:
            resp = requests.get(url, params=params, timeout=30)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"  ERROR state {state_fips}: {e}")
            continue

        try:
            rows = resp.json()
        except Exception:
            print(f"  ERROR state {state_fips}: Census API returned non-JSON response.")
            print(f"  Response preview: {resp.text[:300]}")
            print(f"  Status code: {resp.status_code}")
            continue

        if not isinstance(rows, list) or len(rows) < 2:
            print(f"  ERROR state {state_fips}: Unexpected response: {str(rows)[:200]}")
            continue

        headers = rows[0]
        data_rows = rows[1:]

        for row in data_rows:
            all_rows.append(dict(zip(headers, row)))

        print(f"  State {state_fips}: {len(data_rows)} tracts")
        time.sleep(0.5)

    found_counties = {
        f"{row.get('state', '')}{row.get('county', '')}"
        for row in all_rows
        if row.get("state") and row.get("county")
    }
    _warn_missing_counties(found_counties, "ACS fetch")

    path = os.path.join(DATA_DIR, "acs_data.json")
    with open(path, "w") as f:
        json.dump(all_rows, f)
    print(f"  Saved {len(all_rows)} records → {path}")
    return all_rows


# ── 2. Census Tract Boundaries (Census Cartographic Boundary Files) ────────
#
# Downloads cb_2022_{state}_tract_500k.zip directly from census.gov FTP.
# Parses the SHP + DBF files in memory using only Python stdlib (struct, zipfile).
# No geopandas or external libraries needed.

CBF_BASE = "https://www2.census.gov/geo/tiger/GENZ2022/shp"


def _parse_dbf(data):
    """Parse a dBASE III DBF file. Returns list of attribute dicts."""
    num_records = struct.unpack_from('<I', data, 4)[0]
    header_size = struct.unpack_from('<H', data, 8)[0]

    fields = []
    pos = 32
    while pos < header_size - 1 and data[pos] != 0x0D:
        raw  = data[pos:pos + 11]
        name = raw.split(b'\x00')[0].decode('ascii', errors='replace')
        flen = data[pos + 16]
        fields.append((name, flen))
        pos += 32

    records = []
    pos = header_size
    for _ in range(num_records):
        if pos >= len(data):
            break
        deleted = (data[pos] == 0x2A)
        pos += 1
        rec = {}
        for name, flen in fields:
            val = data[pos:pos + flen].decode('ascii', errors='replace').strip()
            rec[name] = val
            pos += flen
        if not deleted:
            records.append(rec)
    return records


def _ring_signed_area(ring):
    """Return signed area for a closed coordinate ring."""
    if len(ring) < 4:
        return 0.0
    area = 0.0
    for i in range(len(ring) - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        area += (x1 * y2) - (x2 * y1)
    return area / 2.0


def _point_in_ring_xy(point, ring):
    """Ray casting test using a 2D point against a single ring."""
    px, py = point
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        intersects = ((yi > py) != (yj > py)) and (
            px < (xj - xi) * (py - yi) / (yj - yi) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def _ring_contains_ring(outer, inner):
    """Use the first vertex of the inner ring to test containment."""
    if not outer or not inner:
        return False
    return _point_in_ring_xy(inner[0], outer)


def _parts_to_geojson(parts, points):
    """
    Convert shapefile polygon parts into GeoJSON Polygon or MultiPolygon.

    Census shapefiles may encode multipart tracts as multiple exterior rings,
    with interior holes following as additional rings. We infer grouping by
    ring orientation and containment.
    """
    rings = []
    for i, start in enumerate(parts):
        end = parts[i + 1] if i + 1 < len(parts) else len(points)
        ring = points[start:end]
        if not ring:
            continue
        if ring[0] != ring[-1]:
            ring = ring + [ring[0]]
        rings.append(ring)

    if not rings:
        return None

    polygons = []
    current = None

    for ring in rings:
        signed_area = _ring_signed_area(ring)
        is_hole = signed_area > 0

        if current is None or not is_hole:
            current = [ring]
            polygons.append(current)
            continue

        placed = False
        for polygon in reversed(polygons):
            if _ring_contains_ring(polygon[0], ring):
                polygon.append(ring)
                placed = True
                break

        if not placed:
            current = [ring]
            polygons.append(current)

    if len(polygons) == 1:
        return {"type": "Polygon", "coordinates": polygons[0]}
    return {"type": "MultiPolygon", "coordinates": polygons}


def _parse_shp(data, dbf_records, county_set):
    """
    Parse a Census SHP file (polygon type). Returns GeoJSON features
    filtered to tracts whose GEOID[:5] is in county_set.
    """
    features = []
    pos = 100       # skip 100-byte file header
    rec_idx = 0

    while pos < len(data) - 8:
        content_len  = struct.unpack_from('>i', data, pos + 4)[0]  # 16-bit words
        next_rec     = pos + 8 + content_len * 2
        pos         += 8

        shape_type = struct.unpack_from('<i', data, pos)[0]
        pos        += 4

        if shape_type in (5, 15, 25):   # Polygon / PolygonZ / PolygonM
            pos += 32                   # skip bounding box (4 doubles)

            num_parts  = struct.unpack_from('<i', data, pos)[0]; pos += 4
            num_points = struct.unpack_from('<i', data, pos)[0]; pos += 4

            parts = list(struct.unpack_from(f'<{num_parts}i', data, pos))
            pos  += 4 * num_parts

            pts = []
            for _ in range(num_points):
                x, y = struct.unpack_from('<2d', data, pos)
                pts.append([x, y])
                pos += 16

            attrs = dbf_records[rec_idx] if rec_idx < len(dbf_records) else {}
            geoid = attrs.get('GEOID', '')

            if not county_set or geoid[:5] in county_set:
                geometry = _parts_to_geojson(parts, pts)
                if not geometry:
                    pos = next_rec
                    rec_idx += 1
                    continue

                features.append({
                    'type': 'Feature',
                    'geometry': geometry,
                    'properties': {
                        'GEOID':    geoid,
                        'STATEFP':  attrs.get('STATEFP', ''),
                        'COUNTYFP': attrs.get('COUNTYFP', ''),
                        'TRACTCE':  attrs.get('TRACTCE', ''),
                        'NAME':     attrs.get('NAME', ''),
                    },
                })

        pos = next_rec
        rec_idx += 1

    return features


def fetch_tract_boundaries():
    print("\n[2/3] Fetching census tract boundaries (Census shapefiles)...")
    all_features = []

    for state_fips, county_list in COUNTIES.items():
        county_set = {state_fips + c for c in county_list}
        url = f"{CBF_BASE}/cb_2022_{state_fips}_tract_500k.zip"

        print(f"  Downloading state {state_fips}...")
        try:
            resp = requests.get(url, timeout=120)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"  ERROR state {state_fips}: {e}")
            continue

        try:
            zf       = zipfile.ZipFile(io.BytesIO(resp.content))
            names    = zf.namelist()
            shp_name = next((n for n in names if n.lower().endswith('.shp')), None)
            dbf_name = next((n for n in names if n.lower().endswith('.dbf')), None)
            if not shp_name or not dbf_name:
                print(f"  ERROR state {state_fips}: SHP/DBF not found in zip")
                continue
            shp_data = zf.read(shp_name)
            dbf_data = zf.read(dbf_name)
        except Exception as e:
            print(f"  ERROR state {state_fips}: could not read zip — {e}")
            continue

        dbf_records = _parse_dbf(dbf_data)
        features    = _parse_shp(shp_data, dbf_records, county_set)
        all_features.extend(features)
        print(f"  State {state_fips}: {len(features)} tracts in target counties")

    found_counties = {
        f"{feat['properties'].get('STATEFP', '')}{feat['properties'].get('COUNTYFP', '')}"
        for feat in all_features
        if feat.get("properties")
    }
    _warn_missing_counties(found_counties, "tract boundary fetch")

    geojson = {"type": "FeatureCollection", "features": all_features}
    path = os.path.join(DATA_DIR, "tracts.geojson")
    with open(path, "w") as f:
        json.dump(geojson, f)
    print(f"  Saved {len(all_features)} tract geometries → {path}")
    return geojson


# ── 3a. NYC Open Data — Facilities Database (primary source, 5 boroughs) ──

# NYC Planning Facilities Database: official city record of social services.
# Filtered to food pantries, soup kitchens, and food distribution sites.
NYC_FACILITIES_URL = "https://data.cityofnewyork.us/resource/ji82-xba5.json"

NYC_FOOD_TYPES = {
    "FOOD PANTRY",
    "SOUP KITCHEN",
    "FOOD BANK",
    "FOOD DISTRIBUTION",
    "EMERGENCY FOOD",
}

NYC_POSITIVE_KEYWORDS = [
    "food pantry",
    "food bank",
    "food distribution",
    "food assistance",
    "soup kitchen",
    "meal",
    "hunger",
    "emergency food",
]

NYC_NEGATIVE_KEYWORDS = [
    "compost",
    "textiles",
    "summer only feeding site",
    "summer meals",
    "summer feeding",
    "garden",
]


def _looks_like_food_assistance(row):
    searchable_fields = [
        row.get("factype", ""),
        row.get("facsubgrp", ""),
        row.get("facname", ""),
        row.get("services", ""),
        row.get("program_name", ""),
        row.get("description", ""),
    ]
    combined = " ".join(str(value).strip().lower() for value in searchable_fields if value)
    if not combined:
        return False
    if any(keyword in combined for keyword in NYC_NEGATIVE_KEYWORDS):
        return False
    return any(keyword in combined for keyword in NYC_POSITIVE_KEYWORDS)

def fetch_nyc_open_data_pantries():
    print("  [3a] NYC Open Data Facilities Database...")
    pantries = []
    offset = 0
    limit  = 1000

    while True:
        params = {
            "$limit":  limit,
            "$offset": offset,
        }
        try:
            resp = requests.get(NYC_FACILITIES_URL, params=params, timeout=30)
            resp.raise_for_status()
            rows = resp.json()
        except requests.RequestException as e:
            print(f"    ERROR: {e}")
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

            if not _looks_like_food_assistance(row):
                continue

            addr_parts = [
                row.get("address", ""),
                row.get("city", ""),
                row.get("state", ""),
                row.get("zipcode", ""),
            ]
            address = ", ".join(p for p in addr_parts if p)

            # Operator type → readable label
            optype_raw = (row.get("optype") or "").strip()
            optype_map = {
                "Non-Profit Organization": "Non-Profit",
                "City Government":         "City Agency",
                "State Government":        "State Agency",
                "Federal Government":      "Federal Agency",
                "Private":                 "Private",
                "Religious Institution":   "Religious Organization",
            }
            optype = optype_map.get(optype_raw, optype_raw) or ""

            # Facility type → readable label
            factype_raw = (row.get("factype") or "food pantry").strip()
            factype_map = {
                "FOOD PANTRY":       "Food Pantry",
                "SOUP KITCHEN":      "Soup Kitchen",
                "FOOD BANK":         "Food Bank",
                "FOOD DISTRIBUTION": "Food Distribution",
                "EMERGENCY FOOD":    "Emergency Food",
            }
            factype = factype_map.get(factype_raw.upper(), factype_raw.title())

            pantries.append({
                "id":       f"nyc_{row.get('uid', offset)}",
                "lat":      lat,
                "lon":      lon,
                "name":     row.get("facname") or row.get("facility_name") or "Food Pantry",
                "type":     factype,
                "operator": row.get("opname", "").strip(),
                "optype":   optype,
                "capacity": row.get("capacity", "").strip(),
                "phone":    row.get("phone", "").strip(),
                "website":  row.get("url", "").strip(),
                "email":    row.get("email", "").strip(),
                "address":  address,
                "source":   "NYC Open Data",
            })

        offset += limit
        if len(rows) < limit:
            break
        time.sleep(0.2)

    print(f"    {len(pantries)} locations from NYC Open Data")
    return pantries


# ── 3b. OpenStreetMap Overpass (supplement for NJ, CT, and gaps) ───

def fetch_overpass_pantries():
    print("  [3b] OpenStreetMap Overpass API (NJ, CT, supplement)...")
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
        resp = requests.post(
            "https://overpass-api.de/api/interpreter",
            data={"data": query},
            timeout=120,
        )
        resp.raise_for_status()
        osm = resp.json()
    except requests.RequestException as e:
        print(f"    ERROR: {e} — skipping Overpass")
        return []

    pantries = []
    for el in osm.get("elements", []):
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if lat is None or lon is None:
            continue

        tags        = el.get("tags", {})
        housenumber = tags.get("addr:housenumber", "")
        street      = tags.get("addr:street", "")
        address     = tags.get("addr:full") or f"{housenumber} {street}".strip()

        pantries.append({
            "id":            f"osm_{el.get('id')}",
            "lat":           lat,
            "lon":           lon,
            "name":          tags.get("name", "Food Pantry"),
            "type":          tags.get("social_facility") or tags.get("amenity", "food_bank"),
            "opening_hours": tags.get("opening_hours", ""),
            "phone":         tags.get("phone", ""),
            "website":       tags.get("website", ""),
            "address":       address,
            "source":        "OpenStreetMap",
        })

    print(f"    {len(pantries)} locations from OpenStreetMap")
    return pantries


# ── 3. Merge all pantry sources, deduplicate by proximity ──────────

def _round_coord(v, places=3):
    return round(float(v), places)

def fetch_pantry_locations():
    print("\n[3/3] Fetching food pantry locations (multiple sources)...")

    nyc_pantries = fetch_nyc_open_data_pantries()
    osm_pantries = fetch_overpass_pantries()

    # Deduplicate: if two points are within ~100m (0.001 deg), keep NYC Open Data version
    seen = set()
    merged = []

    def coord_key(lat, lon):
        return (_round_coord(lat), _round_coord(lon))

    for p in nyc_pantries:
        key = coord_key(p["lat"], p["lon"])
        seen.add(key)
        merged.append(p)

    for p in osm_pantries:
        key = coord_key(p["lat"], p["lon"])
        if key not in seen:
            seen.add(key)
            merged.append(p)

    source_counts = {}
    for pantry in merged:
        source = pantry.get("source", "Unknown")
        source_counts[source] = source_counts.get(source, 0) + 1

    path = os.path.join(DATA_DIR, "pantries_raw.json")
    with open(path, "w") as f:
        json.dump(merged, f)
    print(f"  Total: {len(merged)} pantry locations saved → {path}")
    print(f"  ({len(nyc_pantries)} NYC Open Data + {len(osm_pantries)} OSM, deduplicated)")
    print(f"  Source breakdown: {source_counts}")
    return merged


# ── Main ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 55)
    print("Food Pantry Access — Data Fetch")
    print("NYC Tri-State (5 Boroughs + NJ + CT Fairfield)")
    print("=" * 55)

    fetch_acs_data()
    fetch_tract_boundaries()
    fetch_pantry_locations()

    print("\n✓ All data fetched.")
    print("  Sources: NYC Open Data Facilities DB + OpenStreetMap supplement")
    print("  Next step: python compute_scores.py")
