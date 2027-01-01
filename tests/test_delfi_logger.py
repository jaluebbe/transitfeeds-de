import gzip
import json

import pytest

from conftest import load

pytest.importorskip("google.transit.gtfs_realtime_pb2")


def _trip(stops):
    return {"id": "t1", "route": "r", "rel": 0, "date": "20261130", "start": "10:00:00",
            "dir": 0, "stops": stops}  # fmt: skip


def test_skips_after_the_trips_end_are_no_events(monkeypatch, tmp_path):
    delfi = load("loggers/delfi_logger.py", "delfi_logger", monkeypatch, {"DATA_DIR": str(tmp_path)})
    # [seq, stop, arr_delay, dep_time, dep_delay, rel]; last departure 1796036400
    ended = _trip([[1, "a", 0, 1796036280, 0, 0], [2, "b", 0, 1796036400, 0, 0], [3, "c", None, None, None, 1]])

    delfi.write_events(1796036400 + 300, [ended], {})
    assert not list(tmp_path.iterdir())

    delfi.write_events(1796036400 + 60, [ended], {})
    lines = gzip.open(tmp_path / "events_20261130.jsonl.gz", "rt").read().splitlines()
    assert json.loads(lines[0])["skipped"] == [[3, "c"]]


def test_a_stop_moved_to_another_platform_is_no_skip(monkeypatch, tmp_path):
    delfi = load("loggers/delfi_logger.py", "delfi_logger", monkeypatch, {"DATA_DIR": str(tmp_path)})
    moved = _trip([
        [1, "de:02000:70950:1:1", 0, 1796036280, 0, 0],
        [2, "de:02000:70953:1:1", None, None, None, 1],
        [2, "de:02000:70953:2:2", 0, 1796036400, 0, 0],
        [3, "de:02000:70954:1:1", None, None, None, 1],
    ])  # fmt: skip

    delfi.write_events(1796036300, [moved], {})

    lines = gzip.open(tmp_path / "events_20261130.jsonl.gz", "rt").read().splitlines()
    assert json.loads(lines[0])["skipped"] == [[3, "de:02000:70954:1:1"]]


def test_stop_prefixes_keep_trips_of_other_routes(monkeypatch, tmp_path):
    env = {"DATA_DIR": str(tmp_path), "ROUTE_PREFIXES": "de:hvv:U", "STOP_PREFIXES": "de:06412"}
    delfi = load("loggers/delfi_logger.py", "delfi_logger", monkeypatch, env)
    from google.transit import gtfs_realtime_pb2

    feed = gtfs_realtime_pb2.FeedMessage()
    for i, (route, stops) in enumerate(
        [("de:hvv:U1:_1", ["de:02000:63900:1:1"]), ("x:ICE", ["de:03404:1:1", "de:06412:7010:1"]), ("x:RE", ["de:03404:2"])]
    ):
        tu = feed.entity.add(id=str(i)).trip_update
        tu.trip.route_id = route
        for n, stop in enumerate(stops):
            tu.stop_time_update.add(stop_sequence=n, stop_id=stop)
    assert [t["route"] for t in delfi.extract(feed, set())] == ["de:hvv:U1:_1", "x:ICE"]


class _Response:
    def __init__(self, status, content=b"", headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_latest_json_and_conditional_polls(monkeypatch, tmp_path):
    env = {"DATA_DIR": str(tmp_path), "DELFI_URL": "https://example.invalid/feed", "ROUTE_PREFIXES": "de:hvv:U"}
    delfi = load("loggers/delfi_logger.py", "delfi_logger", monkeypatch, env)
    from google.transit import gtfs_realtime_pb2

    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = 1796036400
    tu = feed.entity.add(id="1").trip_update
    tu.trip.route_id = "de:hvv:U1:_1"
    tu.stop_time_update.add(stop_sequence=1, stop_id="de:02000:63900:1:1")
    sent = []

    def get(url, cert, headers, timeout):
        sent.append(headers)
        if headers.get("If-None-Match") == '"v1"':
            return _Response(304)
        return _Response(200, feed.SerializeToString(), {"ETag": '"v1"', "Last-Modified": "Mon"})

    monkeypatch.setattr(delfi.requests, "get", get)
    state = {"last_ts": None, "seen": {}, "route_ids": set()}
    delfi.run_once(None, state)
    latest = json.loads((tmp_path / "latest.json").read_text())
    assert latest["ts"] == 1796036400 and latest["trips"][0]["route"] == "de:hvv:U1:_1"
    assert not list(tmp_path.glob("*.tmp"))

    delfi.run_once(None, state)
    assert sent == [{}, {"If-None-Match": '"v1"', "If-Modified-Since": "Mon"}]
    assert len(gzip.open(tmp_path / "trips_20261130.jsonl.gz", "rt").read().splitlines()) == 1
