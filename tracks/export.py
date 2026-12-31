"""Check the pfaedle result and write the track file both map projects read.

Usage:
  python tracks/export.py PFAEDLE_OUT_DIR OSM_JSON OBSERVED_JSON ASSIGN_JSON OUT_JSON
      [--region regions/hamburg.json] [--previous OLD_JSON] [--force]

Output: {"osm_base", "generated_at", "attribution", "platforms": [...], "tracks": [...],
"issues": [...]}; one track per platform pair, coordinates [lon, lat]. Issues: shape
ends away from the stop, reversals, detours, pairs pfaedle drew nothing for, observed
pairs with a platform not placed on OSM, and platforms of a station placed much further
apart than observed (platform_spread). The observed tracks are not compared: their
geometry is what this build replaces. With --previous, a result with more issues than the
previous file is not written (exit code 2) unless --force is given.

With "route_check" in the region's tracks settings, every pair is also routed on the OSM
network (route.py). A pfaedle shape that is missing or reverses is replaced by that path
if one exists (track "source": "router"). Notes, which do not count as issues: replaced
shapes, routed paths that start or end on another track than the placed platform
(platform_track), and pfaedle shapes further than ROUTE_DIFF_M from the routed path.

Also a note per platform whose observed point lies across from its OSM track by more than
OFFSET_FAR_M, or by more than OFFSET_M while another track is OFFSET_GAIN_M closer
(platform_offset): then the platform is probably placed on the wrong track.
"""

import argparse
import collections
import csv
import itertools
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

from geo import OsmExtract, load_observed, stop_id, turn_angles
from route import Router
from shapely.geometry import Point
from shapely.strtree import STRtree

END_OFFSET_M = 2.5
REVERSAL_DEG = 120.0
DETOUR_FACTOR = 2.5
DETOUR_SLACK_M = 500.0
SPREAD_M = 40.0
ROUTE_DIFF_M = 30.0
OFFSET_M = 3.0
OFFSET_GAIN_M = 1.5
OFFSET_FAR_M = 10.0
OFFSET_SEARCH_M = 30.0
ATTRIBUTION = "© OpenStreetMap contributors (ODbL)"


def read_shapes(out_dir: Path):
    """trip_id -> [(lon, lat), ...] from pfaedle's shapes.txt and trips.txt."""
    with open(out_dir / "shapes.txt", newline="", encoding="utf-8") as f:
        shapes = collections.defaultdict(list)
        for r in csv.DictReader(f):
            shapes[r["shape_id"]].append(
                (int(r["shape_pt_sequence"]), float(r["shape_pt_lon"]), float(r["shape_pt_lat"]))
            )
    with open(out_dir / "trips.txt", newline="", encoding="utf-8") as f:
        return {r["trip_id"]: [(lon, lat) for _, lon, lat in sorted(shapes[r["shape_id"]])] for r in csv.DictReader(f)}


def check(trip, coords, stops, proj):
    """Issues of one shape."""
    issues = []
    line = proj.line(coords)
    a, b = trip.split("__")
    for end, sid in ((coords[0], a), (coords[-1], b)):
        s = stops[sid]
        d = math.dist(proj.xy(*end), proj.xy(s["lon"], s["lat"]))
        if d > END_OFFSET_M:
            issues.append({"trip": trip, "kind": "end_offset", "value": round(d, 1)})
    turn = max(turn_angles([proj.xy(*c) for c in coords]), default=0.0)
    if turn > REVERSAL_DEG:
        issues.append({"trip": trip, "kind": "reversal", "value": round(turn)})
    straight = math.dist(proj.xy(*coords[0]), proj.xy(*coords[-1]))
    if line.length > DETOUR_FACTOR * straight + DETOUR_SLACK_M:
        issues.append({"trip": trip, "kind": "detour", "value": round(line.length)})
    return issues


def spread_issues(assign, observed, proj):
    """Platforms of a station placed SPREAD_M further apart than their observed points."""
    seen = {
        (p["station_id"], p["name"]): proj.xy(p["lon"], p["lat"])
        for p in observed["platforms"]
        if p.get("lon") is not None
    }
    by_station = collections.defaultdict(list)
    for r in assign:
        if r["way"] and (r["station_id"], r["platform"]) in seen:
            by_station[r["station_id"]].append(r)
    issues = []
    for station, rows in sorted(by_station.items()):
        for a, b in itertools.combinations(sorted(rows, key=lambda r: r["platform"]), 2):
            placed = math.dist(proj.xy(a["lon"], a["lat"]), proj.xy(b["lon"], b["lat"]))
            gap = placed - math.dist(seen[(station, a["platform"])], seen[(station, b["platform"])])
            if gap > SPREAD_M:
                issues.append(
                    {
                        "trip": f"{station} {a['platform']}/{b['platform']}",
                        "kind": "platform_spread",
                        "value": round(gap),
                    }
                )
    return issues


def lateral(line, p):
    """Distance of point p across line, ignoring how far along or beyond its ends p lies."""
    s = line.project(p)
    q, a, b = line.interpolate(s), line.interpolate(max(0.0, s - 5)), line.interpolate(min(line.length, s + 5))
    dx, dy = b.x - a.x, b.y - a.y
    n = math.hypot(dx, dy) or 1.0
    return abs((p.x - q.x) * -dy / n + (p.y - q.y) * dx / n)


def offset_notes(assign, observed, osm, railway):
    """Platforms whose observed point lies across from their track (see module docstring)."""
    proj = osm.proj
    seen = {
        (p["station_id"], p["name"]): Point(proj.xy(p["lon"], p["lat"]))
        for p in observed["platforms"]
        if p.get("lon") is not None
    }
    ways = {w["id"]: osm.line(w) for w in osm.tracks(railway)}
    ids = list(ways)
    tree = STRtree([ways[i] for i in ids])
    notes = []
    for r in assign:
        p = seen.get((r["station_id"], r["platform"]))
        if not r["way"] or p is None or r["way"] not in ways:
            continue
        own = lateral(ways[r["way"]], p)
        others = [
            lateral(ways[ids[j]], p)
            for j in tree.query(p.buffer(OFFSET_SEARCH_M))
            if ids[j] != r["way"] and ways[ids[j]].distance(p) <= OFFSET_SEARCH_M
        ]
        if own > OFFSET_FAR_M or (own > OFFSET_M and min(others, default=math.inf) < own - OFFSET_GAIN_M):
            trip = f"{r['station_id']} {r['platform']}"
            notes.append({"trip": trip, "kind": "platform_offset", "value": round(own, 1)})
    return notes


def build(shapes, osm, observed, assign, extra_pairs, router=None, railway="subway"):
    proj = osm.proj
    stops = {stop_id(r["station_id"], r["platform"]): r for r in assign if r["way"]}
    lines = {}
    for s in observed.get("segments", []):
        lines[(s["from_station_id"], s["to_station_id"])] = s.get("lines") or []
    for (a, b), v in list(lines.items()):
        if not v:
            lines[(a, b)] = lines.get((b, a), [])
    seen = [
        (r["from_station_id"], r["from_platform"], r["to_station_id"], r["to_platform"])
        for r in observed["segment_tracks"]
    ]
    pairs = list(dict.fromkeys(seen + [tuple(p) for p in [*extra_pairs, *observed.get("extra_pairs", [])]]))
    seen = set(seen)
    tracks, issues, notes = [], [], []
    for a_st, a_pl, b_st, b_pl in pairs:
        sa, sb = stop_id(a_st, a_pl), stop_id(b_st, b_pl)
        if sa not in stops or sb not in stops:
            if a_pl and b_pl:
                issues.append({"trip": f"{sa}__{sb}", "kind": "unplaced"})
            continue
        trip = f"{sa}__{sb}"
        coords = shapes.get(trip)
        if coords and len(coords) < 2:
            coords = None
        found = check(trip, coords, stops, proj) if coords else [{"trip": trip, "kind": "missing"}]
        source = "pfaedle"
        routed = router.path((a_st, a_pl), (b_st, b_pl)) if router else None
        if routed:
            routed, moved = routed
            if moved:
                notes.append({"trip": trip, "kind": "platform_track", "value": "/".join(moved)})
            bad = [i["kind"] for i in found if i["kind"] in ("missing", "reversal")]
            if bad:
                notes.append({"trip": trip, "kind": "replaced", "value": bad[0]})
                coords, source = routed, "router"
                found = check(trip, coords, stops, proj)
            else:
                diff = proj.line(coords).hausdorff_distance(proj.line(routed))
                if diff > ROUTE_DIFF_M:
                    notes.append({"trip": trip, "kind": "router_differs", "value": round(diff)})
        issues += found
        if not coords:
            continue
        special = (a_st, a_pl, b_st, b_pl) not in seen
        tracks.append(
            {
                "from_station_id": a_st,
                "from_platform": a_pl,
                "to_station_id": b_st,
                "to_platform": b_pl,
                "lines": lines.get((a_st, b_st), []),
                "special": special,
                "length_m": round(proj.line(coords).length),
                "source": source,
                "coordinates": [[round(lon, 6), round(lat, 6)] for lon, lat in coords],
            }
        )
    issues += spread_issues(assign, observed, proj)
    notes += offset_notes(assign, observed, osm, railway)
    platforms = [
        {k: r[k] for k in ("station_id", "platform", "lon", "lat", "way", "track_ref")} for r in assign if r["way"]
    ]
    return {
        "osm_base": osm.osm_base,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "attribution": ATTRIBUTION,
        "platforms": platforms,
        "tracks": tracks,
        "issues": issues,
        "notes": notes,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("pfaedle_out", type=Path)
    ap.add_argument("osm", type=Path)
    ap.add_argument("observed", type=Path)
    ap.add_argument("assign", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--region", type=Path)
    ap.add_argument("--previous", type=Path)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    region = json.loads(a.region.read_text(encoding="utf-8")).get("tracks", {}) if a.region else {}
    osm = OsmExtract(a.osm)
    assign = json.loads(a.assign.read_text(encoding="utf-8"))
    observed = load_observed(a.observed)
    railway = region.get("railway", "subway")
    router = Router(osm, assign, railway) if region.get("route_check") else None
    result = build(read_shapes(a.pfaedle_out), osm, observed, assign, region.get("extra_pairs", []), router, railway)
    counts = collections.Counter(i["kind"] for i in result["issues"])
    print(f"{len(result['tracks'])} tracks, issues: {dict(counts) or 'none'}")
    for i in result["issues"]:
        print(f"  {i['kind']}: {i['trip']} {i.get('value', '')}")
    for i in result["notes"]:
        print(f"  note {i['kind']}: {i['trip']} {i['value']}")
    if a.previous and a.previous.exists() and not a.force:
        before = len(json.loads(a.previous.read_text(encoding="utf-8")).get("issues", []))
        if len(result["issues"]) > before:
            print(
                f"not written: {len(result['issues'])} issues, previous file has {before} (--force to write)",
                file=sys.stderr,
            )
            return 2
    a.out.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
