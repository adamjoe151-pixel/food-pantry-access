"""
compute_scores.py
Reads cached data from data/ and produces:
  data/scored_tracts.geojson  — census tracts with access scores
  data/pantries.geojson       — pantry points with tract assignment
  data/stats.json             — summary statistics

Scoring logic (from research/config):
  Underserved   = low income + low pantry density  (red)
  Well Covered  = low income + adequate density     (green)
  Oversupplied  = high income + adequate density    (yellow)
  Neutral       = high income + low density         (gray)

No external geospatial libraries needed — uses pure Python
ray-casting for point-in-polygon.
"""

import json
import os

from config import (
    DATA_DIR, COUNTY_NAMES,
    LOW_INCOME_POVERTY_THRESHOLD, LOW_INCOME_INCOME_FRACTION,
    ADEQUATE_DENSITY_THRESHOLD,
)


# ── Point-in-Polygon (pure Python ray casting) ────────────────────

def _point_in_ring(lon, lat, ring):
    """Ray casting test for a single coordinate ring."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / (yj - yi) + xi
        ):
            inside = not inside
        j = i
    return inside


def point_in_geometry(lon, lat, geometry):
    """Test whether (lon, lat) falls inside a GeoJSON Polygon or MultiPolygon."""
    gtype = geometry.get("type")
    coords = geometry.get("coordinates", [])

    if gtype == "Polygon":
        if not _point_in_ring(lon, lat, coords[0]):
            return False
        for hole in coords[1:]:
            if _point_in_ring(lon, lat, hole):
                return False
        return True

    if gtype == "MultiPolygon":
        for polygon in coords:
            if _point_in_ring(lon, lat, polygon[0]):
                in_hole = any(_point_in_ring(lon, lat, h) for h in polygon[1:])
                if not in_hole:
                    return True
        return False

    return False


def get_bbox(geometry):
    """Return (min_lon, min_lat, max_lon, max_lat) for pre-filtering."""
    gtype = geometry.get("type")
    coords = geometry.get("coordinates", [])

    if gtype == "Polygon":
        flat = [c for ring in coords for c in ring]
    elif gtype == "MultiPolygon":
        flat = [c for poly in coords for ring in poly for c in ring]
    else:
        return None

    if not flat:
        return None

    lons = [c[0] for c in flat]
    lats = [c[1] for c in flat]
    return min(lons), min(lats), max(lons), max(lats)


# ── Scoring ───────────────────────────────────────────────────────

def score_tract(pantries_per_10k, poverty_rate, median_income, area_median_income):
    """
    Returns one of: 'underserved', 'well_covered', 'oversupplied', 'neutral'
    """
    low_income = (
        poverty_rate >= LOW_INCOME_POVERTY_THRESHOLD
        or (median_income > 0 and median_income <= LOW_INCOME_INCOME_FRACTION * area_median_income)
    )
    adequate = pantries_per_10k >= ADEQUATE_DENSITY_THRESHOLD

    if low_income and not adequate:
        return "underserved"
    if low_income and adequate:
        return "well_covered"
    if not low_income and adequate:
        return "oversupplied"
    return "neutral"


# ── Main ──────────────────────────────────────────────────────────

def compute():
    print("=" * 55)
    print("Food Pantry Access — Compute Scores")
    print("=" * 55)

    # Load data
    print("\nLoading cached data...")
    with open(os.path.join(DATA_DIR, "tracts.geojson")) as f:
        tracts_fc = json.load(f)
    with open(os.path.join(DATA_DIR, "acs_data.json")) as f:
        acs_rows = json.load(f)
    with open(os.path.join(DATA_DIR, "pantries_raw.json")) as f:
        pantries_raw = json.load(f)

    print(f"  {len(tracts_fc['features'])} tract geometries")
    print(f"  {len(acs_rows)} ACS records")
    print(f"  {len(pantries_raw)} pantry locations")

    source_counts = {}
    for pantry in pantries_raw:
        source = pantry.get("source", "Unknown")
        source_counts[source] = source_counts.get(source, 0) + 1

    # Build ACS lookup keyed by 11-digit GEOID
    acs_by_geoid = {}
    for row in acs_rows:
        state  = row.get("state", "")
        county = row.get("county", "")
        tract  = row.get("tract", "")
        geoid  = state + county + tract

        try:
            pop           = int(row.get("B01003_001E") or 0)
            poverty_pop   = int(row.get("B17001_001E") or 0)
            poverty_below = int(row.get("B17001_002E") or 0)
            med_income    = int(row.get("B19013_001E") or -1)
            # Census uses -666666666 as a null/suppressed sentinel — normalize to -1
            if med_income < 0:
                med_income = -1
        except (ValueError, TypeError):
            pop, poverty_pop, poverty_below, med_income = 0, 0, 0, -1

        poverty_rate = poverty_below / poverty_pop if poverty_pop > 0 else 0

        acs_by_geoid[geoid] = {
            "population":    pop,
            "poverty_rate":  round(poverty_rate, 4),
            "median_income": med_income,
        }

    # Compute area median income (used as benchmark for income scoring)
    incomes = [v["median_income"] for v in acs_by_geoid.values() if v["median_income"] > 0]
    area_median_income = sorted(incomes)[len(incomes) // 2] if incomes else 75000
    print(f"\n  Area median household income: ${area_median_income:,}")

    # Pre-compute bounding boxes for fast pre-filtering
    print("\nPreparing tract lookup index...")
    tract_index = []
    for feat in tracts_fc["features"]:
        geom = feat.get("geometry")
        if not geom:
            continue
        bbox = get_bbox(geom)
        props = feat.get("properties", {})
        geoid = props.get("GEOID") or props.get("GEOID20") or props.get("GEO_ID", "")
        tract_index.append((geoid, geom, bbox))

    # Assign each pantry to a census tract
    print(f"\nAssigning {len(pantries_raw)} pantries to tracts...")
    pantry_counts = {}   # geoid -> int
    pantry_features = []

    for i, pantry in enumerate(pantries_raw):
        lon, lat = pantry["lon"], pantry["lat"]
        assigned_geoid = None

        for geoid, geom, bbox in tract_index:
            if bbox is None:
                continue
            min_lon, min_lat, max_lon, max_lat = bbox
            if not (min_lon <= lon <= max_lon and min_lat <= lat <= max_lat):
                continue
            if point_in_geometry(lon, lat, geom):
                assigned_geoid = geoid
                break

        if assigned_geoid:
            pantry_counts[assigned_geoid] = pantry_counts.get(assigned_geoid, 0) + 1

        pantry_features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {
                "name":          pantry.get("name", ""),
                "type":          pantry.get("type", ""),
                "optype":        pantry.get("optype", ""),
                "operator":      pantry.get("operator", ""),
                "capacity":      pantry.get("capacity", ""),
                "opening_hours": pantry.get("opening_hours", ""),
                "phone":         pantry.get("phone", ""),
                "email":         pantry.get("email", ""),
                "website":       pantry.get("website", ""),
                "address":       pantry.get("address", ""),
                "source":        pantry.get("source", ""),
                "tract_geoid":   assigned_geoid,
            },
        })

        if (i + 1) % 50 == 0:
            print(f"  ...processed {i + 1}/{len(pantries_raw)} pantries")

    assigned = sum(1 for p in pantry_features if p["properties"]["tract_geoid"])
    print(f"  {assigned}/{len(pantries_raw)} pantries assigned to a tract")

    # Score each census tract
    print("\nScoring tracts...")
    scored_features = []
    score_counts = {
        "underserved": 0, "well_covered": 0,
        "oversupplied": 0, "neutral": 0, "no_data": 0,
    }

    for feat in tracts_fc["features"]:
        props = feat.get("properties", {})
        geoid = props.get("GEOID") or props.get("GEOID20") or props.get("GEO_ID", "")
        county_fips = geoid[:5] if len(geoid) >= 5 else ""

        acs = acs_by_geoid.get(geoid, {})
        population    = acs.get("population", 0)
        poverty_rate  = acs.get("poverty_rate", 0)
        median_income = acs.get("median_income", -1)
        pantry_count  = pantry_counts.get(geoid, 0)

        pantries_per_10k = round(pantry_count / population * 10000, 4) if population > 0 else 0

        if population == 0:
            sc = "no_data"
        else:
            sc = score_tract(pantries_per_10k, poverty_rate, median_income, area_median_income)

        score_counts[sc] = score_counts.get(sc, 0) + 1

        scored_features.append({
            "type": "Feature",
            "geometry": feat["geometry"],
            "properties": {
                **props,
                "geoid":            geoid,
                "county_name":      COUNTY_NAMES.get(county_fips, county_fips),
                "population":       population,
                "poverty_rate":     poverty_rate,
                "median_income":    median_income,
                "pantry_count":     pantry_count,
                "pantries_per_10k": pantries_per_10k,
                "score":            sc,
            },
        })

    # Save scored tracts GeoJSON
    scored_fc = {"type": "FeatureCollection", "features": scored_features}
    tracts_path = os.path.join(DATA_DIR, "scored_tracts.geojson")
    with open(tracts_path, "w") as f:
        json.dump(scored_fc, f)

    # Save pantries GeoJSON
    pantries_fc = {"type": "FeatureCollection", "features": pantry_features}
    pantries_path = os.path.join(DATA_DIR, "pantries.geojson")
    with open(pantries_path, "w") as f:
        json.dump(pantries_fc, f)

    # Compute and save summary stats
    total_pop = sum(f["properties"]["population"] for f in scored_features)
    underserved_pop = sum(
        f["properties"]["population"] for f in scored_features
        if f["properties"]["score"] == "underserved"
    )
    missing_counties = sorted(set(COUNTY_NAMES) - {f["properties"]["geoid"][:5] for f in scored_features})
    stats = {
        "total_tracts":        len(scored_features),
        "total_pantries":      len(pantries_raw),
        "total_population":    total_pop,
        "area_median_income":  area_median_income,
        "underserved_pop":     underserved_pop,
        "underserved_pct":     round(underserved_pop / total_pop * 100, 1) if total_pop else 0,
        "score_counts":        score_counts,
        "source_counts":       source_counts,
        "missing_counties":    missing_counties,
        "methodology": {
            "acs_year": 2022,
            "low_income_poverty_threshold": LOW_INCOME_POVERTY_THRESHOLD,
            "low_income_income_fraction": LOW_INCOME_INCOME_FRACTION,
            "adequate_density_per_10k": ADEQUATE_DENSITY_THRESHOLD,
        },
    }
    with open(os.path.join(DATA_DIR, "stats.json"), "w") as f:
        json.dump(stats, f, indent=2)

    # Print summary
    print(f"\n{'─' * 45}")
    print(f"  {'Score':<16} {'Tracts':>7}   {'%':>5}")
    print(f"{'─' * 45}")
    for sc, cnt in score_counts.items():
        pct = cnt / len(scored_features) * 100 if scored_features else 0
        print(f"  {sc:<16} {cnt:>7}   {pct:>5.1f}%")
    print(f"{'─' * 45}")
    print(f"\n  {underserved_pop:,} people ({stats['underserved_pct']}%) live in underserved tracts")
    if missing_counties:
        print(f"  WARNING: Missing configured counties in scored output: {', '.join(missing_counties)}")
    print(f"\n✓ Outputs saved to {DATA_DIR}/")
    print("  scored_tracts.geojson, pantries.geojson, stats.json")
    print("\n  Next step: python serve.py  →  open http://localhost:8080")


if __name__ == "__main__":
    compute()
