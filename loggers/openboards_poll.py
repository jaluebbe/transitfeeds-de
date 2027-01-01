"""Poll DB OpenBoards for a fixed list of stations, several per request.

Used by train_trips.py. Stations are asked in groups of up to 15. A group is
split when the API had to truncate its answer (50 entries per transport type)
or does not know one of its stations. Boards without a train soon are asked
less often.
"""

import csv
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

GROUP_SIZE = 15
MAX_ENTRIES = 50
SPACING_S = 0.15
LOOK_BACK = timedelta(minutes=5)
KINDS = ("departures", "arrivals")

log = logging.getLogger("openboards_poll")


def load_evas(text):
    """EVA numbers from a comma-separated list or a table with a column eva."""
    if not text.endswith(".csv"):
        return [e.strip() for e in text.split(",") if e.strip()]
    with open(text, encoding="utf-8") as f:
        return list(dict.fromkeys(r["eva"] for r in csv.DictReader(f)))


def interval(board, kind, now):
    """Seconds until the next request, by the time of the next train."""
    times = [
        datetime.fromisoformat(entry["time"]).timestamp() - now
        for entry in board.get(kind) or []
        if entry.get("time")
    ]
    ahead = min((t for t in times if t > -60), default=float("inf"))
    if ahead <= 15 * 60:
        return 60
    return 300 if ahead <= 3600 else 900


class Poller:
    """Calls on_board(kind, board) for every answer."""

    def __init__(
        self, evas, types, client_id, api_key, url, window_min, on_board
    ):
        self.types = types
        self.url = url
        self.window = timedelta(minutes=window_min)
        self.on_board = on_board
        self.session = requests.Session()
        self.session.headers.update(
            {"DB-Client-Id": client_id, "DB-Api-Key": api_key}
        )
        self.calls = 0
        self.truncated = set()
        groups = [
            tuple(evas[i : i + GROUP_SIZE])
            for i in range(0, len(evas), GROUP_SIZE)
        ]
        self.due = {(kind, group): 0.0 for kind in KINDS for group in groups}

    def body(self, group):
        start = datetime.now(timezone.utc) - LOOK_BACK
        end = start + LOOK_BACK + self.window
        return {
            "stopPlaceOrStation": {
                "evaNumbers": list(group),
                "boardConfigurations": ["NONE"],
            },
            "timeWindow": {
                "timeStart": start.isoformat(timespec="seconds"),
                "timeEnd": end.isoformat(timespec="seconds"),
            },
            "transportTypes": self.types,
            "maxEntriesPerTransportType": MAX_ENTRIES,
            "maxViaStops": 1000,
            "languages": ["deu"],
        }

    def split(self, kind, group):
        del self.due[kind, group]
        half = len(group) // 2
        for part in (group[:half], group[half:]):
            self.due[kind, part] = 0.0

    def request(self, kind, group):
        """One request; returns seconds to pause all requests."""
        now = time.time()
        key = kind, group
        self.calls += 1
        try:
            r = self.session.post(
                f"{self.url}/{kind}", json=self.body(group), timeout=10
            )
            if r.status_code == 200:
                board = r.json()
        except (requests.RequestException, ValueError) as exc:
            log.warning("%s %s failed: %s", kind, group[0], exc)
            self.due[key] = now + 60
            return 0
        if r.status_code == 429:
            header = r.headers.get("Retry-After", "")
            wait = int(header) if header.isdigit() else 5
            log.warning("rate limit, waiting %d s", wait)
            return min(max(wait, 1), 300)
        if r.status_code in (400, 404) and len(group) > 1:
            self.split(kind, group)
            return 0
        if r.status_code == 404:
            log.warning("%s: no %s, station dropped", group[0], kind)
            del self.due[key]
            return 0
        if r.status_code != 200:
            log.warning(
                "%s %s: HTTP %s %s",
                kind,
                group[0],
                r.status_code,
                r.text[:200],
            )
            self.due[key] = now + 300
            return 0
        board["scrapeTs"] = datetime.fromtimestamp(now, timezone.utc).isoformat(
            timespec="seconds"
        )
        self.on_board(kind, board)
        if (board.get("meta") or {}).get("truncatedTransportTypes"):
            if len(group) > 1:
                self.split(kind, group)
                return 0
            if key not in self.truncated:
                self.truncated.add(key)
                log.info("%s %s: more trains than listed", group[0], kind)
        self.due[key] = now + interval(board, kind, now)
        return 0

    def run(self, stop: threading.Event):
        log.info("%d groups of stations", len(self.due) // len(KINDS))
        while self.due:
            key = min(self.due, key=self.due.get)
            if stop.wait(max(self.due[key] - time.time(), SPACING_S)):
                return
            try:
                pause = self.request(*key)
            except (KeyError, TypeError, ValueError) as exc:
                log.warning(
                    "%s %s: unexpected answer %r", key[0], key[1][0], exc
                )
                self.due[key] = time.time() + 300
                pause = 0
            if pause and stop.wait(pause):
                return
