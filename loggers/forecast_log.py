"""Compare delay forecasts of OpenBoards, SIRI and GTI with what happened.

Used by train_trips.py, makes no requests of its own. Once a minute it notes
the delay each source expects for the regional trains polled from OpenBoards.
GTI values are read from the archive of the HVVMap fetcher (gti_live.sqlite,
opened read-only; departures only). After the train has passed, one line goes
to DATA_DIR/forecasts_YYYYMMDD.jsonl.gz: the actual delay and the forecasts
LEADS_MIN minutes before.
"""

import gzip
import json
import logging
import sqlite3
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Berlin")
LEADS_MIN = (5, 10, 20)
AHEAD_S = 45 * 60
SETTLED_S = 15 * 60
GTI_MAX_AGE_S = 10 * 60
LATE_S = 180
SOURCES = ("openboards", "siri", "gti")

GTI_QUERY = """
SELECT line_name, dep_time, delay_s, last_seen_at,
       json_extract(raw, '$.station.globalId') AS stop_id
FROM departures
WHERE operating_day IN (?, ?) AND line_name LIKE 'R%'
  AND delay_s IS NOT NULL AND NOT cancelled
"""

log = logging.getLogger("forecast_log")


def read_gti(path, now):
    """{(line, stop ID, planned departure): delay} of recently seen rows."""
    today = datetime.fromtimestamp(now, TZ).date()
    days = [str(today), str(today - timedelta(days=1))]
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        rows = conn.execute(GTI_QUERY, days).fetchall()
    finally:
        conn.close()
    found = defaultdict(set)
    for line, dep_time, delay, seen_at, stop_id in rows:
        seen = datetime.fromisoformat(seen_at).timestamp()
        planned = int(datetime.fromisoformat(dep_time).timestamp())
        if stop_id and seen >= now - GTI_MAX_AGE_S:
            found[line, stop_id, planned].add(delay)
    # Two trains of a line in the same minute cannot be told apart.
    return {k: v.pop() for k, v in found.items() if len(v) == 1}


def value_at(history, ts):
    """Last noted value at the time ts."""
    value = None
    for noted, delay in history:
        if noted > ts:
            break
        value = delay
    return value


class ForecastLog:
    def __init__(self, trips, data_dir, gti_path=""):
        self.trips = trips
        self.data_dir = data_dir
        self.gti_path = gti_path
        self.events = {}
        self.gti_rows = self.gti_matched = 0

    def gti(self, now):
        if not self.gti_path:
            return {}
        try:
            rows = read_gti(self.gti_path, now)
        except sqlite3.Error as exc:
            log.warning("cannot read %s: %s", self.gti_path, exc)
            return {}
        return {
            (line, self.trips.station(stop_id), planned): delay
            for (line, stop_id, planned), delay in rows.items()
        }

    def sample(self, now):
        """Note the forecasts, return the records of settled events."""
        gti = self.gti(now)
        matched = set()
        with self.trips.lock:
            for trip, other in self.trips.regional_pairs():
                theirs = {
                    (s["eva"], s[f"{side}_planned"], side): s
                    for s in (other or {"stops": []})["stops"]
                    for side in ("arr", "dep")
                }
                for stop in trip["stops"]:
                    for side in ("arr", "dep"):
                        planned = stop[f"{side}_planned"]
                        if not planned or planned > now + AHEAD_S:
                            continue
                        key = (trip["number"], trip["operator"])
                        key += (stop["eva"], side, planned)
                        siri_stop = theirs.get((stop["eva"], planned, side))
                        station = self.trips.station(stop["eva"])
                        gti_key = (trip["line"], station, planned)
                        delay = None
                        if side == "dep" and gti_key in gti:
                            delay = gti[gti_key]
                            matched.add(gti_key)
                        self.note(key, trip, now, stop, siri_stop, delay)
        if gti:
            self.gti_rows, self.gti_matched = len(gti), len(matched)
        return self.settle(now)

    def note(self, key, trip, now, stop, siri_stop, gti_delay):
        side, planned = key[3:]
        event = self.events.get(key)
        if event is None:
            # Trains already due when first seen have no forecasts.
            if planned < now:
                return
            event = self.events[key] = {
                "line": trip["line"],
                "history": {source: [] for source in SOURCES},
                "actual": {},
                "last": planned,
            }
        delays = {"gti": gti_delay}
        for source, entry in (("openboards", stop), ("siri", siri_stop)):
            if not entry or entry[f"{side}_cancelled"] or not entry[side]:
                continue
            delays[source] = entry[side] - planned
            if entry[f"{side}_real"]:
                event["actual"][source] = delays[source]
        if "openboards" in delays:
            event["last"] = planned + delays["openboards"]
        for source, delay in delays.items():
            history = event["history"][source]
            if delay is not None and (not history or history[-1][1] != delay):
                history.append((now, delay))

    def settle(self, now):
        records = []
        for key in [
            k for k, e in self.events.items() if e["last"] < now - SETTLED_S
        ]:
            event = self.events.pop(key)
            actual = event["actual"]
            if not actual:
                continue
            number, operator, eva, side, planned = key
            truth = actual.get("openboards", actual.get("siri"))
            records.append(
                {
                    "number": number,
                    "operator": operator,
                    "line": event["line"],
                    "eva": eva,
                    "side": side,
                    "planned": planned,
                    "actual": actual,
                    "forecasts": {
                        lead: {
                            source: value_at(
                                history, planned + truth - lead * 60
                            )
                            for source, history in event["history"].items()
                        }
                        for lead in LEADS_MIN
                    },
                }
            )
        return records

    def write(self, records, now, keep_days):
        if records:
            day = datetime.fromtimestamp(now, TZ)
            path = self.data_dir / f"forecasts_{day:%Y%m%d}.jsonl.gz"
            with gzip.open(path, "at", encoding="utf-8") as f:
                f.writelines(
                    json.dumps(r, separators=(",", ":")) + "\n" for r in records
                )
        for path in self.data_dir.glob("forecasts_*.jsonl.gz"):
            if path.stat().st_mtime < now - keep_days * 86400:
                path.unlink()

    def run(self, stop, keep_days):
        while not stop.wait(60):
            now = int(time.time())
            try:
                self.write(self.sample(now), now, keep_days)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                log.warning("sample failed: %r", exc)


def errors(records, lead, sources):
    """Forecast errors in minutes per source, only where all sources have one."""
    result = {source: [] for source in (*sources, "timetable")}
    for record in records:
        actual = record["actual"]
        truth = actual.get("openboards", actual.get("siri"))
        forecasts = record["forecasts"][str(lead)]
        if any(forecasts[s] is None for s in sources):
            continue
        for source in sources:
            result[source].append((forecasts[source] - truth) / 60)
        result["timetable"].append(-truth / 60)
    return result


def print_errors(title, records, sources):
    print(f"\n{title}")
    print(
        f"{'lead':<8}{'source':<12}{'events':>7}{'mean error':>12}"
        f"{'<= 1 min':>10}{'>= 3 min':>10}{'bias':>8}"
    )
    for lead in LEADS_MIN:
        for source, values in errors(records, lead, sources).items():
            if not values:
                continue
            total = len(values)
            near = sum(abs(v) <= 1 for v in values) / total
            far = sum(abs(v) >= 3 for v in values) / total
            print(
                f"{lead:>2} min  {source:<12}{total:>7}"
                f"{statistics.mean(map(abs, values)):>8.2f} min"
                f"{near:>10.1%}{far:>10.1%}{statistics.mean(values):>+8.2f}"
            )


def print_forecasts(data_dir):
    records = []
    for path in sorted(data_dir.glob("forecasts_*.jsonl.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            records += [json.loads(line) for line in f]
    if not records:
        print("no forecasts yet")
        return
    first = datetime.fromtimestamp(min(r["planned"] for r in records), TZ)
    print(f"{len(records)} arrivals and departures since {first:%d.%m. %H:%M}")
    both = [
        round((a["openboards"] - a["siri"]) / 60)
        for a in (r["actual"] for r in records)
        if len(a) == 2
    ]
    if both:
        counts = dict(sorted(Counter(both).items()))
        print(f"actual times, minutes OpenBoards later than SIRI: {counts}")
    late = [r for r in records if max(r["actual"].values()) >= LATE_S]
    for name, chosen in (("all trains", records), ("3 min late", late)):
        print_errors(f"{name}, arrivals and departures", chosen, SOURCES[:2])
        print_errors(f"{name}, departures known to GTI", chosen, SOURCES)
