"""
build_map.py — Generate an interactive food pantry access map using Python (folium).
Reads scored data from data/ and produces food_pantry_map.html, then opens it.

All code is Python. No hand-written HTML/JS.
Run: python3 build_map.py

Requires: pip3 install folium
"""

import json
import os
import webbrowser
import folium
from folium.plugins import MarkerCluster

from config import COUNTY_NAMES

DATA_DIR = "data"
OUTPUT   = "food_pantry_map.html"

# ── Color scheme (matches original map) ───────────────────────────

SCORE_COLORS = {
    "underserved":  "#e74c3c",   # red
    "well_covered": "#27ae60",   # green
    "oversupplied": "#f1c40f",   # yellow
    "neutral":      "#95a5a6",   # gray
    "no_data":      "#d5d8dc",   # light gray
}

SCORE_LABELS = {
    "underserved":  "Underserved (low income, low pantry density)",
    "well_covered": "Well Covered (low income, adequate density)",
    "oversupplied": "Possible Oversupply (higher income, adequate density)",
    "neutral":      "Neutral (higher income, low density)",
    "no_data":      "No Data",
}


def load_data():
    with open(os.path.join(DATA_DIR, "scored_tracts.geojson")) as f:
        tracts = json.load(f)
    with open(os.path.join(DATA_DIR, "pantries.geojson")) as f:
        pantries = json.load(f)
    with open(os.path.join(DATA_DIR, "stats.json")) as f:
        stats = json.load(f)
    return tracts, pantries, stats


def style_tract(feature):
    score = feature["properties"].get("score", "no_data")
    return {
        "fillColor":   SCORE_COLORS.get(score, "#d5d8dc"),
        "color":       "#333333",
        "weight":      0.5,
        "fillOpacity": 0.55,
    }


def tract_popup(props):
    geoid     = props.get("geoid", "")
    county    = props.get("county_name", "")
    pop       = props.get("population", 0)
    poverty   = props.get("poverty_rate", 0)
    income    = props.get("median_income", -1)
    count     = props.get("pantry_count", 0)
    per10k    = props.get("pantries_per_10k", 0)
    score     = props.get("score", "no_data")

    inc_str   = f"${income:,}" if income > 0 else "N/A"
    pov_str   = f"{poverty * 100:.1f}%"
    pop_str   = f"{pop:,}" if pop > 0 else "N/A"
    label     = SCORE_LABELS.get(score, score)
    color     = SCORE_COLORS.get(score, "#999")

    return (
        f"<div style='font-family:system-ui,sans-serif;font-size:13px;min-width:220px;'>"
        f"<div style='font-weight:700;font-size:14px;margin-bottom:6px;'>Tract {geoid}</div>"
        f"<div style='color:#666;margin-bottom:8px;'>{county}</div>"
        f"<div style='background:{color};color:#fff;padding:3px 8px;border-radius:3px;"
        f"display:inline-block;font-size:12px;font-weight:600;margin-bottom:8px;'>{label}</div>"
        f"<table style='width:100%;border-collapse:collapse;'>"
        f"<tr><td style='padding:2px 0;color:#666;'>Population</td><td style='text-align:right;font-weight:600;'>{pop_str}</td></tr>"
        f"<tr><td style='padding:2px 0;color:#666;'>Poverty rate</td><td style='text-align:right;font-weight:600;'>{pov_str}</td></tr>"
        f"<tr><td style='padding:2px 0;color:#666;'>Median income</td><td style='text-align:right;font-weight:600;'>{inc_str}</td></tr>"
        f"<tr><td style='padding:2px 0;color:#666;'>Pantries</td><td style='text-align:right;font-weight:600;'>{count}</td></tr>"
        f"<tr><td style='padding:2px 0;color:#666;'>Per 10k residents</td><td style='text-align:right;font-weight:600;'>{per10k:.2f}</td></tr>"
        f"</table></div>"
    )


def pantry_popup(props):
    name     = props.get("name", "Food Pantry")
    ptype    = props.get("type", "")
    optype   = props.get("optype", "")
    operator = props.get("operator", "")
    capacity = props.get("capacity", "")
    address  = props.get("address", "")
    phone    = props.get("phone", "")
    email    = props.get("email", "")
    website  = props.get("website", "")
    source   = props.get("source", "")

    type_label = ptype
    if optype:
        type_label = f"{ptype} ({optype})" if ptype else optype

    lines = [
        f"<div style='font-family:system-ui,sans-serif;font-size:13px;min-width:220px;'>",
        f"<div style='font-weight:700;font-size:14px;margin-bottom:4px;'>{name}</div>",
    ]
    if type_label:
        lines.append(f"<div style='color:#666;margin-bottom:6px;'>{type_label}</div>")
    if operator:
        lines.append(f"<div style='margin-bottom:2px;'><b>Operator:</b> {operator}</div>")
    if capacity:
        lines.append(f"<div style='margin-bottom:2px;'><b>Capacity:</b> {capacity}</div>")
    if address:
        lines.append(f"<div style='margin-bottom:2px;'>{address}</div>")
    if phone:
        lines.append(f"<div><a href='tel:{phone}'>{phone}</a></div>")
    if email:
        lines.append(f"<div><a href='mailto:{email}'>{email}</a></div>")
    if website:
        lines.append(f"<div><a href='{website}' target='_blank'>Website</a></div>")
    if source:
        lines.append(f"<div style='color:#999;font-size:11px;margin-top:6px;'>Source: {source}</div>")
    lines.append("</div>")
    return "\n".join(lines)


def build_legend():
    items = ""
    for score, label in SCORE_LABELS.items():
        color = SCORE_COLORS[score]
        items += (
            f"<div style='display:flex;align-items:center;margin-bottom:4px;'>"
            f"<span style='width:16px;height:16px;background:{color};border:1px solid #333;"
            f"display:inline-block;margin-right:8px;border-radius:2px;'></span>"
            f"<span style='font-size:12px;'>{label}</span></div>"
        )
    return (
        f"<div style='position:fixed;bottom:20px;left:20px;background:white;"
        f"padding:12px 16px;border-radius:6px;box-shadow:0 2px 8px rgba(0,0,0,0.2);"
        f"z-index:1000;font-family:system-ui,sans-serif;'>"
        f"<div style='font-weight:700;margin-bottom:8px;font-size:13px;'>Access Score</div>"
        f"{items}</div>"
    )


def build_stats_box(stats):
    sc = stats.get("score_counts", {})
    total_tracts  = stats.get("total_tracts", 0)
    total_pop     = stats.get("total_population", 0)
    total_pantry  = stats.get("total_pantries", 0)
    ami           = stats.get("area_median_income", 0)
    us_pop        = stats.get("underserved_pop", 0)
    us_pct        = stats.get("underserved_pct", 0)

    return (
        f"<div style='position:fixed;top:20px;right:20px;background:white;"
        f"padding:14px 18px;border-radius:6px;box-shadow:0 2px 8px rgba(0,0,0,0.2);"
        f"z-index:1000;font-family:system-ui,sans-serif;max-width:280px;'>"
        f"<div style='font-weight:700;font-size:15px;margin-bottom:10px;'>Food Pantry Access</div>"
        f"<div style='font-size:12px;color:#666;margin-bottom:8px;'>NYC Tri-State Area</div>"
        f"<table style='font-size:13px;width:100%;'>"
        f"<tr><td style='padding:2px 0;'>Census tracts</td><td style='text-align:right;font-weight:600;'>{total_tracts:,}</td></tr>"
        f"<tr><td>Total population</td><td style='text-align:right;font-weight:600;'>{total_pop:,}</td></tr>"
        f"<tr><td>Food pantries</td><td style='text-align:right;font-weight:600;'>{total_pantry:,}</td></tr>"
        f"<tr><td>Area median income</td><td style='text-align:right;font-weight:600;'>${ami:,}</td></tr>"
        f"<tr style='color:#e74c3c;'><td style='padding-top:8px;'>Underserved pop</td>"
        f"<td style='text-align:right;font-weight:600;padding-top:8px;'>{us_pop:,} ({us_pct}%)</td></tr>"
        f"</table></div>"
    )


def build_map():
    print("Loading data...")
    tracts, pantries, stats = load_data()

    print(f"  {len(tracts['features'])} tracts, {len(pantries['features'])} pantries")

    # Create base map centered on NYC
    m = folium.Map(
        location=[40.75, -74.0],
        zoom_start=11,
        tiles="CartoDB Positron",
        control_scale=True,
    )

    # Add tract choropleth layer
    print("Adding tract layer...")
    tract_layer = folium.GeoJson(
        tracts,
        name="Census Tracts",
        style_function=style_tract,
        popup=folium.GeoJsonPopup(
            fields=[],
            labels=False,
            localize=False,
        ),
        tooltip=folium.GeoJsonTooltip(
            fields=["geoid", "county_name", "score"],
            aliases=["Tract:", "County:", "Score:"],
            style="font-size:12px;",
        ),
    )

    # Add popups to tracts manually for richer HTML
    for feature in tracts["features"]:
        pass  # tooltips handle hover; popups added via GeoJson

    # Override: add popups using a custom approach
    tract_geojson = folium.GeoJson(
        tracts,
        name="Census Tracts",
        style_function=style_tract,
        highlight_function=lambda f: {"weight": 2, "fillOpacity": 0.7},
        tooltip=folium.GeoJsonTooltip(
            fields=["county_name", "score", "population"],
            aliases=["County:", "Score:", "Pop:"],
            style="font-size:12px;",
        ),
    )

    # Add rich popups per feature
    for feature in tracts["features"]:
        props = feature["properties"]
        popup_html = tract_popup(props)
        popup = folium.Popup(popup_html, max_width=300)
        # Attach popup to the GeoJson layer via folium's built-in
        # (We'll use a different approach - add popup to each child)

    # Simpler approach: use style_function + popup as a function
    def make_tract_feature(feature, **kwargs):
        props = feature["properties"]
        return folium.Popup(tract_popup(props), max_width=300)

    # Rebuild with proper popups
    tract_fg = folium.FeatureGroup(name="Census Tracts")
    for feature in tracts["features"]:
        props = feature["properties"]
        geom  = feature["geometry"]
        score = props.get("score", "no_data")

        geo = folium.GeoJson(
            feature,
            style_function=style_tract,
            highlight_function=lambda f: {"weight": 2, "fillOpacity": 0.7},
        )
        geo.add_child(folium.Popup(tract_popup(props), max_width=300))
        geo.add_child(folium.Tooltip(
            f"{props.get('county_name','')} | {score} | Pop: {props.get('population',0):,}",
        ))
        tract_fg.add_child(geo)

    tract_fg.add_to(m)

    # Add pantry markers in a cluster
    print("Adding pantry markers...")
    pantry_cluster = MarkerCluster(name="Food Pantries")

    for feature in pantries["features"]:
        props = feature["properties"]
        coords = feature["geometry"]["coordinates"]
        lon, lat = coords[0], coords[1]

        icon = folium.Icon(
            color="darkblue",
            icon="cutlery",
            prefix="glyphicon",
        )

        marker = folium.Marker(
            location=[lat, lon],
            popup=folium.Popup(pantry_popup(props), max_width=300),
            tooltip=props.get("name", "Food Pantry"),
            icon=icon,
        )
        pantry_cluster.add_child(marker)

    pantry_cluster.add_to(m)

    # Layer control
    folium.LayerControl(collapsed=False).add_to(m)

    # Legend
    legend_html = build_legend()
    m.get_root().html.add_child(folium.Element(legend_html))

    # Stats box
    stats_html = build_stats_box(stats)
    m.get_root().html.add_child(folium.Element(stats_html))

    # Save and open
    output_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), OUTPUT)
    m.save(output_path)
    print(f"\nMap saved to: {output_path}")
    print("Opening in browser...")
    webbrowser.open(f"file://{output_path}")


if __name__ == "__main__":
    build_map()
