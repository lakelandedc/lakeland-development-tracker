"""Refresh City of Lakeland GIS facts for Development Opportunity sites.

Reads lakeland-projects.csv, looks up each opportunity site by its parcel IDs
on the City's public ArcGIS server, and writes the results to gis_* columns.

Safeguards:
  * Hand-written columns are never changed. Only gis_* columns are written.
  * Every City layer is checked first. If a layer is missing or its fields
    were renamed, the script stops and writes nothing.
  * If a site's parcels can't be found, that site keeps its last good values.
  * Any value that differs from the last run is listed in gis-report.md.
    Unless --apply is given, the CSV is left alone when something changed,
    so a person reviews it first.
  * Hand-written zoning and flood notes are compared with GIS and any
    mismatch is flagged in the report (never auto-corrected).

Usage: python scripts/gis_refresh.py [--apply]
Writes GitHub Actions outputs: changed, errors.
"""
import csv, io, json, os, sys, time, urllib.parse, urllib.request
from datetime import date

CSV_PATH = "lakeland-projects.csv"
REPORT_PATH = "gis-report.md"
CED = "https://arcgis.lakelandgov.net/maps/rest/services/CED/"
PARCELS = "https://arcgis.lakelandgov.net/hosting/rest/services/Hosted/Property_Parcel/FeatureServer/0"

# name: (layer URL, fields we need, how to match)
#   point = layer at the parcel's center; polygon = anything touching the parcel
LAYERS = {
    "zoning":    (CED + "Zoning/FeatureServer/0", ["LABEL", "DESIGNATIO"], "point"),
    "context":   (CED + "Zoning/FeatureServer/1", ["CONTEXT"], "point"),
    "flu":       (CED + "Future_Land_Use/FeatureServer/0", ["LABEL", "DESIGNATIO"], "point"),
    "flood":     (CED + "Flood_Zones/FeatureServer/0", ["FLD_ZONE", "SFHA_TF", "STATIC_BFE"], "polygon"),
    "hist_dist": (CED + "Historic_Properties_and_Districts/FeatureServer/1", ["DISTRICT"], "point"),
    "hist_prop": (CED + "Historic_Properties_and_Districts/FeatureServer/0", ["PARCELID", "STATUS"], "parcel"),
    "cra":       (CED + "CED_Special_Areas/FeatureServer/0", ["CRA_NAME"], "point"),
    "oz":        (CED + "Opportunity_Zones/FeatureServer/0", ["GEOID10"], "point"),
}
PARCEL_FIELDS = ["parcelid", "SHAPE__Area"]

GIS_COLS = ["gis_acres", "gis_zoning", "gis_context", "gis_future_land_use", "gis_flood_zone",
            "gis_historic", "gis_cra", "gis_opportunity_zone", "gis_checked", "gis_status"]
COMPARE_COLS = [c for c in GIS_COLS if c not in ("gis_checked", "gis_status")]


class LayerError(Exception):
    pass


def call(url, params, tries=3):
    data = urllib.parse.urlencode({"f": "json", **params}).encode()
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": "LEDC-tracker-gis-refresh"})
            with urllib.request.urlopen(req, timeout=60) as r:
                out = json.load(r)
            if "error" in out:
                raise LayerError(f"{url}: {out['error'].get('message')}")
            return out
        except LayerError:
            raise
        except Exception as e:  # network hiccup: retry
            if attempt == tries - 1:
                raise LayerError(f"{url}: {e}")
            time.sleep(5 * (attempt + 1))


def check_layers():
    """Stop if any layer is gone or its fields changed."""
    problems = []
    for name, (url, fields, _) in list(LAYERS.items()) + [("parcels", (PARCELS, PARCEL_FIELDS, None))]:
        try:
            meta = call(url, {})
        except LayerError as e:
            problems.append(f"- **{name}**: layer did not respond ({e})")
            continue
        have = {f["name"] for f in meta.get("fields", [])}
        missing = [f for f in fields if f not in have]
        if missing:
            problems.append(f"- **{name}**: missing field(s) {', '.join(missing)} at {url}")
    return problems


def query(url, **p):
    return call(url + "/query", {"returnGeometry": "false", **p}).get("features", [])


def lookup(parcel_ids):
    where = "parcelid IN (%s)" % ",".join("'%s'" % i for i in parcel_ids)
    feats = call(PARCELS + "/query", {"where": where, "outFields": "parcelid,SHAPE__Area",
                                      "returnGeometry": "true", "returnCentroid": "true"})
    sr = feats.get("spatialReference")
    feats = feats.get("features", [])
    found = {f["attributes"]["parcelid"] for f in feats}
    missing = [i for i in parcel_ids if i not in found]
    if missing:
        raise LayerError("parcel(s) not found in City parcel layer: " + ", ".join(missing))

    vals = {k: [] for k in LAYERS}
    for f in feats:
        c = f.get("centroid")
        for name, (url, fields, how) in LAYERS.items():
            if how == "parcel":
                hits = query(url, where="PARCELID='%s'" % f["attributes"]["parcelid"], outFields=",".join(fields))
            else:
                geom = ({"x": c["x"], "y": c["y"], "spatialReference": sr} if how == "point"
                        else {"rings": f["geometry"]["rings"], "spatialReference": sr})
                hits = query(url, geometry=json.dumps(geom), spatialRel="esriSpatialRelIntersects",
                             geometryType="esriGeometryPoint" if how == "point" else "esriGeometryPolygon",
                             outFields=",".join(fields))
            for h in hits:
                v = h["attributes"]
                if v not in vals[name]:
                    vals[name].append(v)

    sq = sum(f["attributes"]["SHAPE__Area"] for f in feats)
    j = lambda items: "; ".join(dict.fromkeys(i for i in items if i))  # unique, in order

    flood = []
    for v in vals["flood"]:
        z = v["FLD_ZONE"] or ""
        if v.get("SFHA_TF") == "T":
            z += " (Special Flood Hazard Area"
            bfe = v.get("STATIC_BFE")
            z += f", BFE {bfe:g} ft)" if bfe not in (None, -9999) else ")"
        flood.append(z)

    hist = [f"{v['DISTRICT'].title()} district" for v in vals["hist_dist"] if v.get("DISTRICT")]
    hist += [f"Historic property ({v['STATUS']})" if v.get("STATUS") else "Historic property" for v in vals["hist_prop"]]

    return {
        "gis_acres": f"{sq / 43560:.4f} ac ({sq:,.0f} sf)",
        "gis_zoning": j(f"{v['LABEL']} {v['DESIGNATIO']}".strip() for v in vals["zoning"]) or "Not mapped",
        "gis_context": j(v["CONTEXT"] for v in vals["context"]) or "Not mapped",
        "gis_future_land_use": j(f"{v['LABEL']} {v['DESIGNATIO']}".strip() for v in vals["flu"]) or "Not mapped",
        "gis_flood_zone": j(flood) or "Outside mapped flood hazard areas",
        "gis_historic": j(hist) or "None",
        "gis_cra": j(v["CRA_NAME"] for v in vals["cra"]) or "None",
        "gis_opportunity_zone": ("Yes (tract " + j(v["GEOID10"] for v in vals["oz"]) + ")") if vals["oz"] else "No",
    }


def notes_mismatch(row, new):
    """Compare hand-written notes with GIS. Flag only; never change notes."""
    flags = []
    hand = (row.get("zoning", "") + " " + row.get("fact_zoning", "")).upper()
    codes = [z.split()[0] for z in new["gis_zoning"].split("; ") if z and z != "Not mapped"]
    if hand.strip() and codes and not all(c.upper() in hand for c in codes):
        flags.append(f"Zoning notes don't mention GIS zoning **{', '.join(codes)}**")
    sfha = "Special Flood Hazard Area" in new["gis_flood_zone"]
    fz = row.get("flood_zone", "")
    if fz and sfha and "outside" in fz.lower():
        flags.append(f"Flood notes say outside the flood zone, GIS shows **{new['gis_flood_zone']}**")
    return flags


def main():
    apply = "--apply" in sys.argv
    today = date.today().isoformat()
    raw = open(CSV_PATH, "rb").read()
    eol = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text, newline="")))
    fields = list(rows[0].keys()) if rows else []
    for c in GIS_COLS:
        if c not in fields:
            fields.append(c)

    report = [f"# City GIS check, {today}", ""]
    problems = check_layers()
    if problems:
        report += ["## Stopped: City GIS layers changed", "",
                   "Nothing was updated. One or more City layers moved, were renamed, or did not respond:", ""]
        report += problems
        report += ["", "Next step: check the City's server (https://arcgis.lakelandgov.net/maps/rest/services/CED) "
                   "and update the LAYERS list in scripts/gis_refresh.py."]
        finish(report, changed=False, errors=True)
        return

    changes, errors, flags = [], [], []
    for row in rows:
        if "opportunit" not in row.get("status", "").lower():
            continue
        ids = [p.replace("-", "").strip() for p in row.get("parcel_ids", "").split(";") if p.strip()]
        if not ids:
            errors.append(f"- **{row['name']}**: no parcel IDs in the parcel_ids column")
            continue
        try:
            new = lookup(ids)
        except LayerError as e:
            errors.append(f"- **{row['name']}**: {e} (kept last values)")
            row["gis_status"] = f"Error {today}: kept values from {row.get('gis_checked') or 'never'}"
            continue
        diffs = [(c, row.get(c, ""), new[c]) for c in COMPARE_COLS if (row.get(c) or "") != new[c]]
        if diffs:
            changes.append((row["name"], diffs))
        flags += [f"- **{row['name']}**: {f}" for f in notes_mismatch(row, new)]
        row.update(new)
        row["gis_checked"] = today
        row["gis_status"] = "OK"

    if changes:
        report += ["## Values that changed since last check", ""]
        for name, diffs in changes:
            report.append(f"**{name}**")
            report += [f"- {c}: `{old or '(blank)'}` → `{new}`" for c, old, new in diffs]
            report.append("")
    else:
        report += ["No GIS values changed since the last check.", ""]
    if flags:
        report += ["## Hand-written notes to double-check", "",
                   "GIS doesn't match the notes. Notes were not changed; review and edit by hand if needed.", ""] + flags + [""]
    if errors:
        report += ["## Sites that could not be checked", ""] + errors + [""]
    report += ["---", "GIS reflects the City's mapped data, not a legal determination. "
               "Confirm zoning with Lakeland Community & Economic Development and flood status with a FIRMette or survey."]

    if changes and not apply:
        report.insert(2, "**Not applied yet.** Review the changes below, then run the workflow again with "
                         "*apply* checked to save them.\n")
    else:
        out = io.StringIO()
        w = csv.DictWriter(out, fieldnames=fields, lineterminator=eol, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
        open(CSV_PATH, "w", encoding="utf-8", newline="").write(out.getvalue())
        report.insert(2, "Saved to lakeland-projects.csv.\n")
    finish(report, changed=bool(changes), errors=bool(errors))


def finish(report, changed, errors):
    open(REPORT_PATH, "w", encoding="utf-8").write("\n".join(report) + "\n")
    print("\n".join(report))
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a") as f:
            f.write(f"changed={'true' if changed else 'false'}\nerrors={'true' if errors else 'false'}\n")


if __name__ == "__main__":
    main()
