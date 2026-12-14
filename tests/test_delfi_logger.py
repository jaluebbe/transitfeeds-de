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
