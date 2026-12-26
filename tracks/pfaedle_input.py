"""Write the pfaedle input: a synthetic GTFS with one trip per platform pair and the OSM tracks.

Usage:
  python tracks/pfaedle_input.py OSM_JSON OBSERVED_JSON ASSIGN_JSON OUT_DIR [--region regions/hamburg.json]

Each stop sits on the OSM track of its platform; stop names are their IDs, and the OSM
file carries no station names or stop tags, so pfaedle cannot snap a stop to a station
by name and has to use the track under it. Extra pairs never observed (special routes)
come from the region file: {"tracks": {"extra_pairs": [[from_station, from_platform,
to_station, to_platform], ...]}}.
"""

import argparse
import csv
import io
import json
import zipfile
from pathlib import Path
from xml.sax.saxutils import quoteattr

from geo import load_observed, stop_id

DROP_NODE_KEYS = {"public_transport", "name", "ref", "local_ref", "railway:ref", "uic_ref"}
DROP_RAILWAY = {"stop", "station", "halt"}


def platform_pairs(observed, extra_pairs):
    pairs = [
        (r["from_station_id"], r["from_platform"], r["to_station_id"], r["to_platform"])
        for r in observed["segment_tracks"]
    ]
    return list(dict.fromkeys(pairs + [tuple(p) for p in [*extra_pairs, *observed.get("extra_pairs", [])]]))


def trips(pairs, assign):
    """(stops by ID, trips as (from stop ID, to stop ID)) for pairs with both platforms placed."""
    stops, out = {}, []
    for a_st, a_pl, b_st, b_pl in pairs:
        a, b = assign.get((a_st, a_pl)), assign.get((b_st, b_pl))
        if not a or not b:
            continue
        sa, sb = stop_id(a_st, a_pl), stop_id(b_st, b_pl)
        stops[sa], stops[sb] = a, b
        out.append((sa, sb))
    return stops, list(dict.fromkeys(out))


def gtfs_tables(stops, trip_pairs):
    return {
        "agency.txt": [
            ["agency_id", "agency_name", "agency_url", "agency_timezone"],
            ["A", "tracks", "https://example.org", "Europe/Berlin"],
        ],
        "routes.txt": [["route_id", "agency_id", "route_short_name", "route_type"], ["R", "A", "R", "1"]],
        "calendar.txt": [
            [
                "service_id",
                "monday",
                "tuesday",
                "wednesday",
                "thursday",
                "friday",
                "saturday",
                "sunday",
                "start_date",
                "end_date",
            ],
            ["S", *["1"] * 7, "20200101", "20991231"],
        ],
        "stops.txt": [["stop_id", "stop_name", "stop_lat", "stop_lon"]]
        + [[sid, sid, x["lat"], x["lon"]] for sid, x in sorted(stops.items())],
        "trips.txt": [["route_id", "service_id", "trip_id"]] + [["R", "S", f"{a}__{b}"] for a, b in trip_pairs],
        "stop_times.txt": [["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"]]
        + [
            row
            for a, b in trip_pairs
            for row in ([f"{a}__{b}", "08:00:00", "08:00:00", a, "1"], [f"{a}__{b}", "08:02:00", "08:02:00", b, "2"])
        ],
    }


def write_gtfs(path: Path, tables):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, rows in tables.items():
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerows(rows)
            z.writestr(name, buf.getvalue())


def node_tags(tags):
    return {k: v for k, v in tags.items() if k not in DROP_NODE_KEYS and not (k == "railway" and v in DROP_RAILWAY)}


def tag_xml(tags):
    return "".join(f"<tag k={quoteattr(k)} v={quoteattr(str(v))}/>" for k, v in tags.items())


def write_osm(path: Path, elements, railway: str):
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<osm version="0.6" generator="transitfeeds-de">\n')
        for e in elements:
            if e["type"] == "node":
                tags = node_tags(e.get("tags", {}))
                head = f'<node id="{e["id"]}" lat="{e["lat"]}" lon="{e["lon"]}" version="1"'
                f.write(f"{head}>{tag_xml(tags)}</node>\n" if tags else f"{head}/>\n")
        for e in elements:
            if e["type"] == "way" and e.get("tags", {}).get("railway") == railway:
                nds = "".join(f'<nd ref="{n}"/>' for n in e["nodes"])
                f.write(f'<way id="{e["id"]}" version="1">{nds}{tag_xml(e["tags"])}</way>\n')
        f.write("</osm>\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("osm", type=Path)
    ap.add_argument("observed", type=Path)
    ap.add_argument("assign", type=Path)
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--region", type=Path)
    a = ap.parse_args(argv)
    region = json.loads(a.region.read_text(encoding="utf-8")).get("tracks", {}) if a.region else {}
    observed = load_observed(a.observed)
    assign = {(r["station_id"], r["platform"]): r for r in json.loads(a.assign.read_text(encoding="utf-8")) if r["way"]}
    stops, trip_pairs = trips(platform_pairs(observed, region.get("extra_pairs", [])), assign)
    a.out_dir.mkdir(parents=True, exist_ok=True)
    write_gtfs(a.out_dir / "pairs_gtfs.zip", gtfs_tables(stops, trip_pairs))
    elements = json.loads(a.osm.read_text(encoding="utf-8"))["elements"]
    write_osm(a.out_dir / "tracks.osm", elements, region.get("railway", "subway"))
    print(f"{len(stops)} stops, {len(trip_pairs)} trips")


if __name__ == "__main__":
    main()
