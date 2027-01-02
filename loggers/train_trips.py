"""Live state of all trains in Germany, held in memory for spontaneous lookups.

Long-distance trains come from the OpenBoards MQTT broker of bahnvorhersage.de
(station boards, joined into trips here), regional trains and S-Bahn from the
nationwide SIRI ET feed. For a region, regional trains can also be taken from
DB OpenBoards directly (OPENBOARDS_STATIONS), which is more up to date.
Trips are dropped KEEP_HOURS after their last stop;
nothing is archived. Only the long-distance trips are saved to
DATA_DIR/train_trips_state.json, replaced in one step, to survive a restart.
DATA_DIR/train_coverage_YYYYMMDD.jsonl gets one short line per finished
long-distance trip (expected and seen stops) and is deleted after COVERAGE_DAYS.

Usage:
  python train_trips.py            run the service
  python train_trips.py 1072       show trains by number (asks the service)
  python train_trips.py RE7        show running trains of a line
  python train_trips.py unknown    stops without name or coordinates
  python train_trips.py pairs      pairs of stops for tracks/rail_network.py (JSON)
  python train_trips.py stats      state of the service
  python train_trips.py coverage   summary of the coverage files
  python train_trips.py compare    OpenBoards against SIRI for the same trains
  python train_trips.py forecasts  forecasts against actual times, see forecast_log.py

HTTP, for diagnosis only: /trains?number=1072, /trains?line=RE7[&all=1], /stats,
/compare, /unknown (times in epoch seconds). The map and lookups for users are
served by train_web.py from Redis.

Environment:
  OPENBOARDS_MQTT_USER, OPENBOARDS_MQTT_PASSWORD   broker login (empty: no long-distance trains)
  OPENBOARDS_MQTT_HOST, OPENBOARDS_MQTT_PORT       default openboards.bahnvorhersage.de, 1883
  OPENBOARDS_STATIONS   EVA numbers to poll, comma-separated or a .csv table with
                   a column eva, e.g. of stations/filter_stations.py (default none)
  OPENBOARDS_TYPES      transport types to poll (default REGIONAL_TRAIN)
  OPENBOARDS_WINDOW     minutes to look ahead (default 120)
  GTI_ARCHIVE      gti_live.sqlite of HVVMap, read only, for forecasts (default none)
  DB_CLIENT_ID, DB_API_KEY   DB API Marketplace credentials for these requests
  SIRI_URL, DELFI_CERT, DELFI_KEY   see siri_logger.py (empty SIRI_URL: no regional trains)
  SIRI_INTERVAL    seconds between SIRI polls (default 120)
  SIRI_SKIP_OPERATORS, SIRI_SKIP_CATEGORIES   not a train (default webUET and Bus)
  STATIONS_CSV     table of stations/openstation_netex.py: names, DHID to EVA number
  STATION_COORDS   table with eva, lat, lon for the map (default none)
  DELFI_GTFS       nationwide DELFI timetable, e.g. /gtfs/delfi_gtfs_*.zip (the newest
                   is used), for stops missing in these tables (default none)
  REDIS_HOST, REDIS_DB   Redis that gets the data for train_web.py (default none, 0)
  KEEP_HOURS       hours to keep a trip after its last stop (default 3)
  COVERAGE_DAYS    days to keep the coverage and forecast files (default 14)
  DATA_DIR, PORT   default /data, 8080
"""

import argparse
import csv
import html
import json
import logging
import os
import re
import signal
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import brotli
import paho.mqtt.client as mqtt
import requests

import forecast_log
import openboards_poll
import siri_logger
import stop_places
import train_cache
import train_map
from train_view import (
    LONG_DISTANCE,
    current_messages,
    describe,
    planned_time,
    record,
    settled,
    short_title,
    title,
)

TZ = ZoneInfo("Europe/Berlin")
MQTT_HOST = os.environ.get(
    "OPENBOARDS_MQTT_HOST", "openboards.bahnvorhersage.de"
)
MQTT_PORT = int(os.environ.get("OPENBOARDS_MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("OPENBOARDS_MQTT_USER", "")
MQTT_PASSWORD = os.environ.get("OPENBOARDS_MQTT_PASSWORD", "")
OPENBOARDS_URL = os.environ.get(
    "OPENBOARDS_URL",
    "https://apis.deutschebahn.com/db-api-marketplace/apis/open-boards/v1",
)
OPENBOARDS_STATIONS = os.environ.get("OPENBOARDS_STATIONS", "")
OPENBOARDS_TYPES = os.environ.get("OPENBOARDS_TYPES", "REGIONAL_TRAIN")
OPENBOARDS_WINDOW = int(os.environ.get("OPENBOARDS_WINDOW", "120"))
GTI_ARCHIVE = os.environ.get("GTI_ARCHIVE", "")
SIRI_INTERVAL = int(os.environ.get("SIRI_INTERVAL", "120"))
SKIP_OPERATORS = set(os.environ.get("SIRI_SKIP_OPERATORS", "webUET").split(","))
SKIP_CATEGORIES = set(os.environ.get("SIRI_SKIP_CATEGORIES", "Bus").split(","))
STATIONS_CSV = os.environ.get("STATIONS_CSV", "")
STATION_COORDS = os.environ.get("STATION_COORDS", "")
DELFI_GTFS = os.environ.get("DELFI_GTFS", "")
REDIS_HOST = os.environ.get("REDIS_HOST", "")
KEEP_S = float(os.environ.get("KEEP_HOURS", "3")) * 3600
COVERAGE_DAYS = int(os.environ.get("COVERAGE_DAYS", "14"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
PORT = int(os.environ.get("PORT", "8080"))
SAVE_INTERVAL = 300
FINISHED_AFTER_S = 900
SAME_CALL_S = 3600
# Permanent attributes such as bicycle transport are left out.
MESSAGE_KINDS = {
    "risCauseCodes": "reason",
    "disruptions": "disruption",
    "notes": "note",
    "risQualityDeviations": "equipment",
}
BATCH = 200
SIRI_ID = re.compile(r"(\d+)-(.+?)-(\d+)-(\d{6})(?:_|$)")

log = logging.getLogger("train_trips")
stop_requested = threading.Event()


def epoch(text):
    return int(datetime.fromisoformat(text).timestamp()) if text else None


def is_german(eva):
    return len(eva) == 7 and eva.startswith("80")


def new_stop(eva):
    return {
        "eva": eva,
        "arr_planned": None,
        "arr": None,
        "arr_real": False,
        "arr_cancelled": False,
        "dep_planned": None,
        "dep": None,
        "dep_real": False,
        "dep_cancelled": False,
        "platform": None,
        "platform_planned": None,
        "messages": {},
    }


def last_time(trip):
    times = [
        t
        for s in trip["stops"]
        for t in (s["arr"], s["arr_planned"], s["dep"], s["dep_planned"])
        if t
    ]
    return max(times, default=0)


def find_stop(trip, eva, planned):
    """The stop at a station; a second call there is a stop of its own."""
    for stop in trip["stops"]:
        if stop["eva"] == eva and any(
            t and abs(t - planned) < SAME_CALL_S
            for t in (stop["arr_planned"], stop["dep_planned"])
        ):
            return stop
    stop = new_stop(eva)
    trip["stops"].append(stop)
    return stop


def merge_route(route, entry, kind):
    """Route as [eva, cancelled] per stop, extended by one board entry.

    A departure lists the following stops, an arrival the previous ones,
    nearest first.
    """
    eva = entry["evaNumber"]
    info = entry["journeyInfo"]
    here = next((i for i, (e, _) in enumerate(route) if e == eva), None)
    via = [
        [v["evaNumber"], bool(v.get("cancelled"))]
        for v in entry["transport"].get("via") or []
    ]
    ends = [
        [info[k]["evaNumber"], bool(info[k].get("cancelled"))]
        for k in ("origin", "destination")
    ]
    if kind == "departures":
        before = route[:here] if here is not None else ends[:1]
        after = via + ends[1:]
    else:
        before = ends[:1] + via[::-1]
        after = route[here + 1 :] if here is not None else ends[1:]
    before = [r for r in before if r[0] != eva]
    after = [r for r in after if r[0] != eva]
    return before + [[eva, bool(entry.get("cancelled"))]] + after


def plain(text):
    """Text without markup and line breaks."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text or "")).split())


def board_messages(board):
    """{ID: message} of a board. The IDs are only valid within this board."""
    result = {}
    for bucket, kind in MESSAGE_KINDS.items():
        for message in (board.get("messages") or {}).get(bucket) or []:
            description = (message.get("descriptions") or [{}])[0]
            long = plain(description.get("text"))
            text = plain(description.get("textShort")) or long
            if text:
                entry = {"kind": kind, "text": text}
                if long and long != text:
                    entry["long"] = long
                result[message["messageID"]] = entry
    return result


def numbers(refs):
    return [str(r.get("journeyNumber")) for r in refs or []]


class Trips:
    def __init__(self):
        self.lock = threading.RLock()
        self.openboards = {}
        self.siri = {}
        self.names = {}
        self.dhid_eva = {}
        self.eva_dhid = {}
        self.coordinates = {}
        self.since = int(time.time())
        self.board_ts = None
        self.siri_ts = None
        self.messages = 0
        self.poller = None
        self.forecasts = None

    def load_stations(self, path):
        with open(path, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                evas = [e for e in (row.get("EVA") or "").split(";") if e]
                dhid = ":".join(row["id"].removeprefix("dhid:").split(":")[:3])
                for eva in evas:
                    self.names[eva] = row["name"]
                    self.eva_dhid[eva] = dhid
                    self.dhid_eva.setdefault(dhid, eva)

    def load_coordinates(self, path):
        self.coordinates, names = train_map.load_coordinates(path)
        self.names = {**names, **self.names}

    def unknown_stops(self):
        """Stops without name or coordinates, the most frequent first."""
        found = {}
        with self.lock:
            for trips in (self.openboards, self.siri):
                for trip in trips.values():
                    for stop in trip["stops"]:
                        eva = stop["eva"]
                        if eva in self.names and eva in self.coordinates:
                            continue
                        entry = found.setdefault(
                            eva,
                            {
                                "name": self.names.get(eva),
                                "position": eva in self.coordinates,
                                "count": 0,
                                "example": f"{trip['source']} {title(trip)}",
                            },
                        )
                        entry["count"] += 1
        return dict(sorted(found.items(), key=lambda x: -x[1]["count"]))

    def complete_stops(self, places):
        """Fill in unknown stops from stop_places.StopPlaces."""
        wanted = {
            ref: self.eva_dhid.get(ref) or stop_places.station(ref)
            for ref in self.unknown_stops()
            if ref
        }
        places.update(set(wanted.values()))
        with self.lock:
            for ref, key in wanted.items():
                if key in places.places:
                    name, lon, lat = places.places[key]
                    self.names.setdefault(ref, name)
                    self.coordinates.setdefault(ref, (lon, lat))

    def add_board(self, kind, board):
        ts = epoch(board.get("scrapeTs")) or int(time.time())
        with self.lock:
            self.messages += 1
            self.board_ts = max(self.board_ts or 0, ts)
            for place in board.get("stopPlaces") or []:
                names = place.get("localizedNames") or [{}]
                if names[0].get("name"):
                    self.names[place["evaNumber"]] = names[0]["name"]
            messages = board_messages(board)
            for entry in board.get(kind) or []:
                self.add_entry(kind, entry, ts, messages)

    def add_entry(self, kind, entry, ts, messages):
        info = entry["journeyInfo"]
        transport = entry["transport"]
        start = epoch(info["scheduledStartTime"])
        trip = self.openboards.setdefault(
            entry["journeyId"],
            {
                "source": "openboards",
                "number": str(info["headerJourneyNumber"]),
                "operator": info["headerAdministrationId"],
                "origin": info["origin"]["evaNumber"],
                "start": start,
                "partial": start < self.since,
                "route": [],
                "stops": [],
                "seen": {},
                "updated": 0,
            },
        )
        eva = entry["evaNumber"]
        seen_key = f"{kind}|{eva}|{entry['timeSchedule']}"
        # Neighbouring stations repeat the entry on their own boards.
        if ts < trip["seen"].get(seen_key, 0):
            return
        trip["seen"][seen_key] = ts
        trip["revision"] = trip.get("revision", 0) + 1
        planned = epoch(entry["timeSchedule"])
        stop = find_stop(trip, eva, planned)
        side = "dep" if kind == "departures" else "arr"
        stop[f"{side}_planned"] = planned
        stop[side] = (
            None
            if entry.get("timeType") == "SCHEDULE"
            else epoch(entry.get("time"))
        )
        stop[f"{side}_real"] = entry.get("timeType") == "REAL"
        stop[f"{side}_ts"] = ts
        stop[f"{side}_cancelled"] = bool(entry.get("cancelled"))
        stop["messages"] = {
            **stop["messages"],
            side: [
                messages[i]
                for i in entry.get("messages") or []
                if i in messages
            ],
        }
        for field, key in (
            ("platform", "platform"),
            ("platform_planned", "platformSchedule"),
        ):
            stop[field] = (entry.get(key) or {}).get("name") or stop[field]
        trip["stops"].sort(key=planned_time)
        trip["route"] = merge_route(trip["route"], entry, kind)
        if ts < trip["updated"]:
            return
        trip["updated"] = ts
        trip["type"] = transport.get("type")
        trip["category"] = transport.get("category")
        trip["line"] = (transport.get("line") or {}).get("name")
        trip["destination"] = info["destination"]["evaNumber"]
        trip["cancelled"] = bool(info.get("journeyCancelled"))
        for field, key in (
            ("coupled_with", "travelsWith"),
            ("continues", "continuationFor"),
            ("continued_by", "continuationBy"),
        ):
            if entry.get(key):
                trip[field] = numbers(entry[key])

    def eva(self, ref):
        """EVA number of a SIRI stop, the reference itself if unknown."""
        if not (ref or "").startswith("de:"):
            return ref
        parts = ref.split(":")[:3]
        if parts[-1] in self.names:  # named by EVA number: de:02000:8000147
            return parts[-1]
        return self.dhid_eva.get(":".join(parts), ref)

    def add_siri(self, ts, journeys):
        trips = {}
        for j in journeys:
            match = SIRI_ID.match(j["id"] or "")
            stops = []
            for ref, done, arr_p, arr, dep_p, dep, platform, off in j["calls"]:
                stop = new_stop(self.eva(ref))
                stop.update(
                    arr_planned=arr_p,
                    arr=arr,
                    arr_real=bool(done),
                    arr_cancelled=bool(off),
                    dep_planned=dep_p,
                    dep=dep,
                    dep_real=bool(done),
                    dep_cancelled=bool(off),
                    platform=platform,
                )
                stops.append(stop)
            if not stops:
                continue
            # Added stops of a diversion are listed last.
            stops.sort(key=planned_time)
            trips[f"{j['date']}|{j['id']}"] = {
                "source": "siri",
                "number": match[1] if match else None,
                "operator": (j["op"] or "").split("#")[0],
                "origin": match[3] if match else stops[0]["eva"],
                "start": planned_time(stops[0]),
                "destination": stops[-1]["eva"],
                "category": j["cat"],
                "line": j["line"],
                "cancelled": bool(j["cancel"]),
                "stops": stops,
                "updated": ts,
            }
        with self.lock:
            self.siri.update(trips)
            self.siri_ts = ts

    def station(self, ref):
        """DHID of a station given by EVA number or by the ID of a stop."""
        if ref.startswith("de:"):
            parts = ref.split(":")[:3]
            return self.eva_dhid.get(parts[-1], ":".join(parts))
        return self.eva_dhid.get(ref, ref)

    def regional_pairs(self):
        """(OpenBoards trip, same trip in SIRI or None) of regional trains."""
        key = lambda t: (t["number"], t["operator"], t["origin"])
        siri = defaultdict(list)
        for trip in self.siri.values():
            siri[key(trip)].append(trip)
        for trip in self.openboards.values():
            if trip.get("type") in LONG_DISTANCE:
                continue
            others = (
                t
                for t in siri[key(trip)]
                if abs(t["start"] - trip["start"]) < 12 * 3600
            )
            yield trip, next(others, None)

    def views(self):
        """{ID: trip}, trains known to both sources once, newest times first."""
        result = {}
        paired = set()
        for trip, other in self.regional_pairs():
            if other:
                paired.add(id(other))
                stops = train_map.merge_stops(other["stops"], trip["stops"])
                revision = [trip.get("revision"), other["updated"]]
                trip = {
                    **trip,
                    "stops": stops,
                    "route": [],
                    "revision": revision,
                }
            result[f"{trip['operator']}-{trip['number']}-{trip['start']}"] = (
                trip
            )
        for trips in (self.openboards, self.siri):
            for trip in trips.values():
                if id(trip) in paired:
                    continue
                key = f"{trip['operator']}-{trip['number']}-{trip['start']}"
                result.setdefault(key, trip)
        return result

    def changed(self, published):
        """Records of the trips that differ from the published versions.

        Yields lists of (ID, version, number, line, last time, JSON of the
        record); the lock is free in between.
        """
        with self.lock:
            views = self.views()
            versions = {
                key: (
                    trip["source"],
                    trip.get("revision"),
                    trip["updated"],
                    sum(
                        (s["eva"] in self.names)
                        + (s["eva"] in self.coordinates)
                        for s in trip["stops"]
                    ),
                )
                for key, trip in views.items()
            }
        for key in published.keys() - versions.keys():
            del published[key]
        keys = [k for k, v in versions.items() if published.get(k) != v]
        for i in range(0, len(keys), BATCH):
            with self.lock:
                batch = [
                    (
                        key,
                        versions[key],
                        views[key]["number"],
                        views[key]["line"],
                        last_time(views[key]),
                        json.dumps(
                            record(views[key], self.names, self.coordinates),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    )
                    for key in keys[i : i + BATCH]
                ]
            yield batch

    def pairs(self):
        """Consecutive stops of all trains, for tracks/rail_network.py."""
        pairs = {}
        with self.lock:
            for trip in self.views().values():
                kind = train_map.group(trip, LONG_DISTANCE)
                evas = [
                    s["eva"]
                    for s in trip["stops"]
                    if not (s["arr_cancelled"] or s["dep_cancelled"])
                ]
                for a, b in zip(evas, evas[1:]):
                    if a == b or not {a, b} <= self.coordinates.keys():
                        continue
                    pair = pairs.setdefault(
                        (a, b, kind),
                        {
                            "from": a,
                            "to": b,
                            "kind": kind,
                            "start": self.coordinates[a],
                            "end": self.coordinates[b],
                            "from_name": self.names.get(a, a),
                            "to_name": self.names.get(b, b),
                            "example": title(trip),
                            "count": 0,
                        },
                    )
                    pair["count"] += 1
        return {"pairs": list(pairs.values())}

    def positions(self, now=None):
        now = now or int(time.time())
        trains = []
        unknown = 0
        with self.lock:
            for key, trip in self.views().items():
                if trip["cancelled"]:
                    continue
                stops = settled(trip["stops"])
                section = train_map.locate(stops, self.coordinates, now)
                if not section:
                    status = describe(trip, self.names, now)["status"]
                    unknown += status == "running"
                    continue
                trains.append(
                    {
                        "id": key,
                        "label": short_title(trip),
                        "number": trip["number"],
                        "line": trip["line"],
                        "coupled": trip.get("coupled_with") or [],
                        "origin": train_map.short_name(
                            self.names.get(trip["origin"], "")
                        ),
                        "destination": train_map.short_name(
                            self.names.get(train_map.destination(trip), "")
                        ),
                        "group": train_map.group(trip, LONG_DISTANCE),
                        "section": [*section["from"], *section["to"]],
                        "departure": section["departure"],
                        "arrival": section["arrival"],
                        "next": self.names.get(section["next"]),
                        "delay": section["delay"],
                        "reasons": current_messages(stops, now)[0],
                    }
                )
        return {"now": now, "trains": trains, "without_position": unknown}

    def stations(self):
        """Stops of the known trains as GeoJSON, with their number of trains."""
        count, long_distance = Counter(), Counter()
        with self.lock:
            for trips in (self.openboards, self.siri):
                for trip in trips.values():
                    evas = {s["eva"] for s in trip["stops"]}
                    count.update(evas)
                    if trip.get("type") in LONG_DISTANCE:
                        long_distance.update(evas)
            return {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {
                            "type": "Point",
                            "coordinates": self.coordinates[eva],
                        },
                        "properties": {
                            "name": self.names[eva],
                            "trains": n,
                            "long": long_distance[eva],
                        },
                    }
                    for eva, n in count.items()
                    if eva in self.coordinates and eva in self.names
                ],
            }

    def expire(self, now):
        """Drop old trips, return the newly finished long-distance ones."""
        finished = []
        with self.lock:
            for trips in (self.openboards, self.siri):
                for key in [
                    k for k, t in trips.items() if last_time(t) < now - KEEP_S
                ]:
                    del trips[key]
            for trip in self.openboards.values():
                if last_time(trip) < now - FINISHED_AFTER_S and not trip.get(
                    "counted"
                ):
                    trip["counted"] = True
                    if (
                        trip.get("type") in LONG_DISTANCE
                        and not trip["partial"]
                        and not trip["cancelled"]
                    ):
                        finished.append(coverage_record(trip))
        return finished

    def find(self, number=None, line=None, everything=False, now=None):
        now = now or int(time.time())
        found = []
        with self.lock:
            for trips in (self.openboards, self.siri):
                for trip in trips.values():
                    if number and trip["number"] != number:
                        continue
                    if line and (trip["line"] or "").lower() != line.lower():
                        continue
                    view = describe(trip, self.names, now)
                    if number or everything or view["status"] == "running":
                        found.append(view)
        return sorted(found, key=lambda t: t["start"])

    def stats(self, now=None):
        now = now or int(time.time())
        result = {"since": self.since, "messages": self.messages}
        if self.poller:
            result["requests"] = self.poller.calls
            result["groups"] = len(self.poller.due)
        if self.forecasts:
            result["forecasts"] = {
                "open": len(self.forecasts.events),
                "gti_rows": self.forecasts.gti_rows,
                "gti_matched": self.forecasts.gti_matched,
            }
        with self.lock:
            for name, trips, ts in (
                ("openboards", self.openboards, self.board_ts),
                ("siri", self.siri, self.siri_ts),
            ):
                states = Counter(
                    describe(t, self.names, now)["status"]
                    for t in trips.values()
                )
                result[name] = {
                    "trips": len(trips),
                    "age": ts and now - ts,
                    **states,
                }
        return result

    def compare(self, now=None):
        """Expected arrivals at upcoming stops in OpenBoards and SIRI."""
        now = now or int(time.time())
        same, differences = 0, []
        missing = Counter()
        with self.lock:
            for trip, other in self.regional_pairs():
                if describe(trip, self.names, now)["status"] != "running":
                    continue
                if not other:
                    missing[trip["operator"]] += 1
                    continue
                same += 1
                theirs = {
                    (s["eva"], s["arr_planned"]): s["arr"]
                    for s in other["stops"]
                }
                for stop in trip["stops"]:
                    arr = theirs.get((stop["eva"], stop["arr_planned"]))
                    if arr and stop["arr"] and stop["arr"] > now:
                        differences.append(round((stop["arr"] - arr) / 60))
        return {
            "trains_in_both": same,
            "only_openboards": dict(missing.most_common()),
            "siri_age": self.siri_ts and now - self.siri_ts,
            "minutes_openboards_later": dict(
                sorted(Counter(differences).items())
            ),
        }

    def save(self, path):
        with self.lock:
            text = json.dumps(
                {
                    "saved": int(time.time()),
                    "trips": self.openboards,
                    "names": self.names,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def restore(self, path):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except ValueError as exc:
            log.warning("cannot read %s: %s", path, exc)
            return
        self.names.update(state["names"])
        self.openboards = state["trips"]
        for trip in self.openboards.values():
            trip["stops"] = [{**new_stop(s["eva"]), **s} for s in trip["stops"]]
        # Boards reach 5 minutes back; a longer pause leaves gaps.
        if self.since - state["saved"] > 300:
            for trip in self.openboards.values():
                trip["partial"] |= trip["start"] < self.since


def coverage_record(trip):
    expected = {e for e, off in trip["route"] if not off and is_german(e)}
    seen = {s["eva"] for s in trip["stops"]} & expected
    live = {s["eva"] for s in trip["stops"] if s["arr"] or s["dep"]} & expected
    return {
        "date": f"{datetime.fromtimestamp(trip['start'], TZ):%Y-%m-%d}",
        "category": trip["category"],
        "number": trip["number"],
        "expected": len(expected),
        "seen": len(seen),
        "realtime": len(live),
        "missing": sorted(expected - seen),
    }


def write_coverage(records, now):
    if records:
        day = datetime.fromtimestamp(now, TZ)
        path = DATA_DIR / f"train_coverage_{day:%Y%m%d}.jsonl"
        with open(path, "a", encoding="utf-8") as f:
            f.writelines(json.dumps(r) + "\n" for r in records)
    for path in DATA_DIR.glob("train_coverage_*.jsonl"):
        if path.stat().st_mtime < now - COVERAGE_DAYS * 86400:
            path.unlink()


def print_coverage():
    totals = defaultdict(Counter)
    missing = Counter()
    for path in sorted(DATA_DIR.glob("train_coverage_*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            total = totals[record["category"]]
            total["trips"] += 1
            total["complete"] += record["seen"] == record["expected"]
            for key in ("expected", "seen", "realtime"):
                total[key] += record[key]
            missing.update(record["missing"])
    print(
        f"{'category':<10}{'trips':>7}{'complete':>10}"
        f"{'stops':>8}{'seen':>8}{'realtime':>10}"
    )
    for category, t in sorted(totals.items(), key=lambda x: -x[1]["trips"]):
        stops = max(t["expected"], 1)
        print(
            f"{category:<10}{t['trips']:>7}"
            f"{t['complete'] / t['trips']:>10.1%}{t['expected']:>8}"
            f"{t['seen'] / stops:>8.1%}{t['realtime'] / stops:>10.1%}"
        )
    if missing:
        top = ", ".join(f"{e}: {n}" for e, n in missing.most_common(15))
        print(f"missing most often: {top}")


def clock(ts):
    return f"{datetime.fromtimestamp(ts, TZ):%H:%M}" if ts else "  –  "


def minutes(delay):
    return "no realtime" if delay is None else f"{round(delay / 60):+d} min"


def print_train(train, with_stops):
    name = lambda key: train[f"{key}_name"] or train[key]
    stop_names = {s["eva"]: s["name"] or s["eva"] for s in train["stops"]}
    place = ""
    if train["status"] == "running":
        where = stop_names.get(train["last_stop"], "?")
        place = (
            f", at {where}"
            if train["at_stop"]
            else f", {where} -> {stop_names[train['next_stop']]}"
        )
    print(
        f"{title(train)} {name('origin')} {clock(train['start'])}"
        f" -> {name('destination')}: {train['status']}{place},"
        f" {minutes(train['delay'])} [{train['source']},"
        f" {train['age'] // 60} min old]"
    )
    if not with_stops:
        return
    for text in train["reasons"]:
        print(f"  reason: {text}")
    for notice in train["notices"]:
        print(f"  {notice['kind']}: {notice['text']}")
    print(f"  {'arrival':<12}{'departure':<11}{'track':>6}")
    for s in train["stops"]:
        columns = []
        for kind in ("arr", "dep"):
            planned = s[f"{kind}_planned"]
            live = s[kind]
            shift = (
                f"{round((live - planned) / 60):+d}" if live and planned else ""
            )
            if shift and s.get(f"{kind}_estimated"):
                shift = f"~{shift}"
            columns.append(f"{clock(planned)} {shift:<5}")
        platform = s["platform"] or s["platform_planned"] or ""
        note = "  cancelled" if s["cancelled"] else ""
        print(
            f"  {' '.join(columns)} {platform:>6}"
            f"  {s['name'] or s['eva']}{note}"
        )
    without = [s["name"] or s["eva"] for s in train["stops_without_data"]]
    if without:
        print(f"  no data for: {', '.join(without)}")


def query(text):
    if text == "coverage":
        print_coverage()
        return
    if text == "forecasts":
        forecast_log.print_forecasts(DATA_DIR)
        return
    base = f"http://127.0.0.1:{PORT}"
    if text in ("stats", "compare", "unknown", "pairs"):
        url = f"{base}/{text}"
    else:
        key = "number" if text.isdigit() else "line"
        url = f"{base}/trains?{urllib.parse.urlencode({key: text})}"
    with urllib.request.urlopen(url, timeout=30) as response:
        result = json.load(response)
    if text == "unknown":
        for eva, s in result.items():
            place = "" if s["position"] else "no coordinates"
            print(
                f"{s['count']:>5}  {eva:<28} {s['name'] or '-':<32}"
                f" {place:<15} {s['example']}"
            )
        return
    if text == "pairs":
        print(json.dumps(result, ensure_ascii=False))
        return
    if text in ("stats", "compare"):
        print(json.dumps(result, indent=1))
        return
    if not result["trains"]:
        print("no train found")
    for train in result["trains"]:
        print_train(train, text.isdigit())


def make_handler(trips):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            args = dict(urllib.parse.parse_qsl(url.query))
            number, line = args.get("number"), args.get("line")
            if url.path == "/stats":
                self.reply(200, trips.stats())
            elif url.path == "/unknown":
                self.reply(200, trips.unknown_stops())
            elif url.path == "/pairs":
                self.reply(200, trips.pairs())
            elif url.path == "/compare":
                self.reply(200, trips.compare())
            elif url.path == "/trains" and (number or line):
                found = trips.find(number, line, args.get("all") == "1")
                self.reply(200, {"trains": found})
            else:
                self.reply(
                    404, {"error": "use /trains?number=, ?line=, /stats"}
                )

        def reply(self, status, content):
            body = json.dumps(content, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def start_mqtt(trips):
    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("MQTT connection refused: %s", reason_code)
            return
        client.subscribe("openboards/v1/#")
        log.info("MQTT connected")

    def on_disconnect(client, userdata, flags, reason_code, properties):
        log.warning("MQTT disconnected: %s", reason_code)

    def on_message(client, userdata, message):
        try:
            board = json.loads(brotli.decompress(message.payload))
            trips.add_board(message.topic.rsplit("/", 1)[-1], board)
        except (ValueError, KeyError, TypeError, brotli.error) as exc:
            log.warning("%s: %r", message.topic, exc)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.connect_async(MQTT_HOST, MQTT_PORT)
    client.loop_start()
    return client


def is_train(head):
    operator = (head.get("OperatorRef") or "").split("#")[0]
    return (
        operator not in SKIP_OPERATORS
        and head.get("ProductCategoryRef") not in SKIP_CATEGORIES
    )


def poll_siri(trips):
    state = {}
    while not stop_requested.is_set():
        try:
            data = siri_logger.fetch(None, state)
            if data:
                ts, journeys = siri_logger.parse(data, is_train)
                if ts and ts != trips.siri_ts:
                    trips.add_siri(ts, journeys)
                    log.info("SIRI: %d journeys", len(journeys))
        except (
            requests.RequestException,
            OSError,
            ValueError,
            ET.ParseError,
        ) as exc:
            log.warning("SIRI poll failed: %s", exc)
        stop_requested.wait(SIRI_INTERVAL)


def watch_stops(trips, places):
    while not stop_requested.wait(60):
        try:
            trips.complete_stops(places)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            log.warning("stop lookup failed: %r", exc)


def serve():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop_requested.set())
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    state_file = DATA_DIR / "train_trips_state.json"
    trips = Trips()
    trips.restore(state_file)
    if STATIONS_CSV:
        trips.load_stations(STATIONS_CSV)
    else:
        log.warning("no STATIONS_CSV: stops of private operators stay DHIDs")
    if STATION_COORDS:
        trips.load_coordinates(STATION_COORDS)
    if DELFI_GTFS:
        places = stop_places.StopPlaces(Path(DELFI_GTFS), DATA_DIR)
        threading.Thread(
            target=watch_stops, args=(trips, places), daemon=True
        ).start()
    client = start_mqtt(trips) if MQTT_USER else None
    if siri_logger.URL:
        threading.Thread(target=poll_siri, args=(trips,), daemon=True).start()
    if OPENBOARDS_STATIONS:
        trips.poller = openboards_poll.Poller(
            openboards_poll.load_evas(OPENBOARDS_STATIONS),
            OPENBOARDS_TYPES.split(","),
            os.environ["DB_CLIENT_ID"],
            os.environ["DB_API_KEY"],
            OPENBOARDS_URL,
            OPENBOARDS_WINDOW,
            trips.add_board,
        )
        threading.Thread(
            target=trips.poller.run, args=(stop_requested,), daemon=True
        ).start()
        trips.forecasts = forecast_log.ForecastLog(trips, DATA_DIR, GTI_ARCHIVE)
        threading.Thread(
            target=trips.forecasts.run,
            args=(stop_requested, COVERAGE_DAYS),
            daemon=True,
        ).start()
    if REDIS_HOST:
        publisher = train_cache.Publisher(
            trips, train_cache.connect(REDIS_HOST), KEEP_S
        )
        threading.Thread(
            target=publisher.run, args=(stop_requested,), daemon=True
        ).start()
    else:
        log.warning("no REDIS_HOST: nothing to show for train_web.py")
    server = ThreadingHTTPServer(("", PORT), make_handler(trips))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    saved = time.monotonic()
    while not stop_requested.wait(30):
        now = int(time.time())
        write_coverage(trips.expire(now), now)
        if time.monotonic() - saved >= SAVE_INTERVAL:
            trips.save(state_file)
            saved = time.monotonic()
    if client:
        client.disconnect()
        client.loop_stop()
    trips.save(state_file)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument(
        "query",
        nargs="?",
        help="number, line, stats, unknown, coverage, compare or forecasts",
    )
    args = parser.parse_args()
    if args.query:
        query(args.query)
    else:
        serve()


if __name__ == "__main__":
    main()
