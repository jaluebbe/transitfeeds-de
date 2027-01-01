"""Names and coordinates of stops the station tables do not know, from the
nationwide DELFI timetable.

Used by train_trips.py. The stops.txt of the newest feed is only read when
there are new unknown stops, and only the stops asked for are kept. Results
are saved to DATA_DIR/stop_places.json.
"""

import csv
import io
import json
import logging
import os
import zipfile

from realtime_stops import newest_zip

log = logging.getLogger("stop_places")


def station(ref):
    return ":".join(ref.split(":")[:3])


def scan(feed, wanted):
    """{station: [name, lon, lat]} of the wanted DHIDs or EVA numbers."""
    found = {}
    exact = set()
    with zipfile.ZipFile(feed) as z, z.open("stops.txt") as raw:
        for row in csv.DictReader(io.TextIOWrapper(raw, "utf-8-sig")):
            stop_id = row["stop_id"]
            place = station(stop_id)
            for key in (place, place.rsplit(":", 1)[-1]):
                # The station itself wins over its platforms.
                if key not in wanted or key in exact:
                    continue
                if key in found and stop_id != place:
                    continue
                if not row["stop_lat"] or not row["stop_lon"]:
                    continue
                found[key] = [
                    row["stop_name"],
                    round(float(row["stop_lon"]), 5),
                    round(float(row["stop_lat"]), 5),
                ]
                if stop_id == place:
                    exact.add(key)
    return found


class StopPlaces:
    def __init__(self, feed, data_dir):
        self.feed = feed
        self.file = data_dir / "stop_places.json"
        self.places = {}
        self.searched = set()
        self.source = None
        if self.file.exists():
            try:
                self.places = json.loads(self.file.read_text("utf-8"))
            except ValueError as exc:
                log.warning("cannot read %s: %s", self.file, exc)

    def update(self, wanted):
        """Look up stations; searches the feed for each of them once."""
        source = newest_zip(self.feed)
        if source != self.source:
            self.source = source
            self.searched = set()
        new = wanted - self.places.keys() - self.searched
        if not source or not new:
            return
        found = scan(source, new)
        self.searched |= new
        log.info("%d of %d unknown stops found", len(found), len(new))
        if found:
            self.places.update(found)
            tmp = self.file.with_name(self.file.name + ".tmp")
            tmp.write_text(
                json.dumps(self.places, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(tmp, self.file)
