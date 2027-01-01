"""Realtime per stop from the latest DELFI and SIRI snapshots of the loggers.

Reads latest.json (delfi_logger.py) and siri[_NAME]_latest.json (siri_logger.py)
and writes one JSON file, replaced in one step:

  {"generated": 1798809000,
   "sources": {"delfi": {"ts": ..., "fetched": ..., "entries": 812}, ...},
   "stops": {"U1|de:02000:10950|2027-01-01T13:05":
               {"delfi": {"delay": 60, "cancelled": 0, "platform": null},
                "siri_vbn": {"delay": 60, "cancelled": 0, "platform": "2"}}, ...}}

Keys as in numbers/train_numbers.py: line, station (de:<AGS>:<number>) and planned
local departure. Each source is listed separately; whether a cancellation holds
is for the reader to decide. Only departures from WINDOW_BACK_S before now to
WINDOW_AHEAD_S after now are written, and only at stations of the timetable or
the station table (feeds carry lines of the same name from other regions).

DELFI trip updates often carry only delays, so the static timetable (zip from
gtfs/filter_gtfs.py) supplies planned times and line names; a delay holds for
the following stops until the next update. SIRI stops named by EVA number are
mapped to their DHID with the station table (stations/filter_stations.py).

Usage:
  python realtime_stops.py --delfi /data/delfi/latest.json \\
      --siri siri=/data/siri/siri_latest.json --siri siri_vbn=/data/siri/siri_vbn_latest.json \\
      --gtfs "/data/gtfs/hamburg_gtfs_*.zip" --stations /data/gtfs/stations_hamburg.csv --out /data/realtime/realtime_stops.json
"""

import argparse
import csv
import io
import json
import logging
import os
import signal
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Berlin")
WINDOW_BACK_S = 2 * 3600
WINDOW_AHEAD_S = 3 * 3600
TRIP_CANCELED, STOP_SKIPPED, STOP_NO_DATA = 3, 1, 2

log = logging.getLogger("realtime_stops")
stop_requested = False


def station(stop_id):
    return ":".join(stop_id.split(":")[:3])


def gtfs_secs(text):
    h, m, s = (int(x) for x in text.split(":"))
    return h * 3600 + m * 60 + s


def newest_zip(path: Path):
    """path itself, the newest match of a glob like /data/gtfs/hamburg_gtfs_*.zip, or in
    a directory the newest *_gtfs_*.zip that is not a complete feed (delfi_gtfs_*)."""
    if "*" in path.name:
        zips = path.parent.glob(path.name)
    elif path.is_dir():
        zips = (z for z in path.glob("*_gtfs_*.zip") if not z.name.startswith("delfi_"))
    else:
        return path
    return max(zips, key=lambda z: (z.stem.rsplit("_", 1)[-1], z.name), default=None)


class Timetable:
    """Line names and planned departures per trip from a GTFS zip."""

    def __init__(self, path: Path):
        self.path = path
        with zipfile.ZipFile(path) as z:
            rows = lambda name: csv.DictReader(io.TextIOWrapper(z.open(name), encoding="utf-8-sig"))
            self.route_names = {r["route_id"]: r["route_short_name"] for r in rows("routes.txt")}
            self.trip_route = {r["trip_id"]: r["route_id"] for r in rows("trips.txt")}
            self.stops = {}
            for r in rows("stop_times.txt"):
                t = r["departure_time"] or r["arrival_time"]
                if t:
                    row = (int(r["stop_sequence"]), r["stop_id"], gtfs_secs(t))
                    self.stops.setdefault(r["trip_id"], []).append(row)
        for s in self.stops.values():
            s.sort()
        self.stations = {station(stop_id) for s in self.stops.values() for _, stop_id, _ in s}
        log.info("timetable %s: %d trips", path.name, len(self.stops))

    def line(self, trip_id, route_id):
        route = self.trip_route.get(trip_id, route_id)
        if route in self.route_names:
            return self.route_names[route]
        parts = route.split(":")
        return parts[2] if len(parts) > 2 and parts[0] == "de" else None


def local_key(line, stop_id, at: datetime):
    return f"{line}|{station(stop_id)}|{at.strftime('%Y-%m-%dT%H:%M')}"


def delfi_entries(trips, timetable):
    """(key, planned epoch, entry) for every departure of the trip updates."""
    for t in trips:
        line = timetable.line(t["id"], t["route"]) if timetable else None
        if not line:
            continue
        cancelled_trip = t["rel"] == TRIP_CANCELED
        updates = {}
        for seq, stop_id, arr_delay, dep_time, dep_delay, rel in t["stops"]:
            # A stop moved to another platform appears as SKIPPED plus a new stop_id
            if seq in updates and rel == STOP_SKIPPED:
                continue
            updates[seq] = (stop_id, arr_delay, dep_time, dep_delay, rel)
        by_station = {station(u[0]): u for u in updates.values()}
        static = timetable.stops.get(t["id"]) if timetable else None
        if static:
            if not t.get("date"):
                continue  # no service date: planned times unknown
            base = datetime.strptime(t["date"], "%Y%m%d").replace(tzinfo=TZ)
            delay = None
            for seq, stop_id, secs in static:
                planned = base + timedelta(seconds=secs)
                u = updates.get(seq)
                if u and station(u[0]) != station(stop_id):
                    u = by_station.get(station(stop_id))
                cancelled = cancelled_trip
                if u:
                    _, arr_delay, dep_time, dep_delay, rel = u
                    if rel == STOP_SKIPPED:
                        cancelled = True
                    elif rel == STOP_NO_DATA:
                        delay = None
                    elif dep_delay is not None:
                        delay = dep_delay
                    elif dep_time is not None:
                        delay = dep_time - int(planned.timestamp())
                    elif arr_delay is not None:
                        delay = arr_delay
                if delay is None and not cancelled:
                    continue
                yield local_key(line, stop_id, planned), int(planned.timestamp()), {
                    "delay": delay, "cancelled": int(cancelled), "platform": None}
        else:
            # added trips: planned time from the update itself
            for seq, (stop_id, arr_delay, dep_time, dep_delay, rel) in updates.items():
                if dep_time is None:
                    continue
                planned = dep_time - (dep_delay or 0)
                at = datetime.fromtimestamp(planned, TZ)
                yield local_key(line, stop_id, at), planned, {
                    "delay": dep_delay or 0, "cancelled": int(cancelled_trip or rel == STOP_SKIPPED), "platform": None}


def siri_entries(journeys, eva_dhid):
    for j in journeys:
        line = j.get("line")
        if not line:
            continue
        for stop, served, aimed_arr, arr, aimed_dep, dep, platform, cancelled in j["calls"]:
            if aimed_dep is None:
                continue
            stop_id = stop if stop.startswith("de:") else eva_dhid.get(stop)
            if not stop_id:
                continue
            cancelled = int(bool(cancelled or j.get("cancel")))
            if dep is None and not cancelled:
                continue
            at = datetime.fromtimestamp(aimed_dep, TZ)
            yield local_key(line, stop_id, at), aimed_dep, {
                "delay": None if dep is None else dep - aimed_dep, "cancelled": cancelled, "platform": platform}


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("cannot read %s: %s", path, exc)
        return None


def load_stations(path):
    if not path:
        return {}
    with open(path, encoding="utf-8") as f:
        return {r["eva"]: r["dhid"] for r in csv.DictReader(f) if r.get("eva") and r.get("dhid")}


def build(delfi, sirens, timetable, eva_dhid, now):
    stops, sources = {}, {}
    known = set(eva_dhid.values()) | (timetable.stations if timetable else set())
    inputs = ([("delfi", delfi, lambda d: delfi_entries(d["trips"], timetable))] if delfi else []) + [
        (name, data, lambda d: siri_entries(d["journeys"], eva_dhid)) for name, data in sirens if data
    ]
    for name, data, entries in inputs:
        n = 0
        for key, planned, entry in entries(data):
            if now - WINDOW_BACK_S <= planned <= now + WINDOW_AHEAD_S and (
                not known or key.split("|")[1] in known
            ):
                stops.setdefault(key, {})[name] = entry
                n += 1
        sources[name] = {"ts": data.get("ts"), "fetched": data.get("fetched"), "entries": n}
    return {"generated": now, "sources": sources, "stops": stops}


def write(out: Path, result):
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(result, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--delfi", type=Path, help="latest.json of delfi_logger.py")
    ap.add_argument("--siri", action="append", default=[], help="NAME=PATH of a siri[_NAME]_latest.json")
    ap.add_argument("--gtfs", type=Path, help="filtered GTFS zip, a glob like DIR/hamburg_gtfs_*.zip, or a directory")
    ap.add_argument("--stations", help="station table with eva, dhid (stations/filter_stations.py)")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--interval", type=int, default=int(os.environ.get("INTERVAL", "30")))
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: globals().update(stop_requested=True))
    signal.signal(signal.SIGINT, lambda *_: globals().update(stop_requested=True))
    sirens = [(n, Path(p)) for n, _, p in (s.partition("=") for s in a.siri)]
    if a.delfi and not a.gtfs:
        log.warning("no --gtfs: DELFI trip updates without timetable are skipped")
    timetable, tt_key, eva_dhid = None, None, load_stations(a.stations)
    while not stop_requested:
        started = time.monotonic()
        try:
            zpath = newest_zip(a.gtfs) if a.gtfs else None
            if zpath and (zpath, zpath.stat().st_mtime) != tt_key:
                timetable, tt_key = Timetable(zpath), (zpath, zpath.stat().st_mtime)
            result = build(
                load_json(a.delfi) if a.delfi else None,
                [(n, load_json(p)) for n, p in sirens],
                timetable,
                eva_dhid,
                int(time.time()),
            )
            write(a.out, result)
            log.info("%d stops: %s", len(result["stops"]),
                     ", ".join(f"{k} {v['entries']}" for k, v in result["sources"].items()))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            log.warning("update failed: %s", exc)
        if a.once:
            break
        deadline = started + a.interval
        while not stop_requested and time.monotonic() < deadline:
            time.sleep(min(1.0, deadline - time.monotonic()))


if __name__ == "__main__":
    main()
