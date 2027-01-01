import csv
import json
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

from conftest import load

TZ = ZoneInfo("Europe/Berlin")


def epoch(hhmm, day="2027-01-04"):
    return int(datetime.fromisoformat(f"{day}T{hhmm}").replace(tzinfo=TZ).timestamp())


def gtfs_zip(path):
    tables = {
        "routes.txt": [["route_id", "route_short_name"], ["r1", "U1"], ["r2", "RE7"]],
        "trips.txt": [["trip_id", "route_id"], ["t1", "r1"], ["t2", "r2"]],
        "stop_times.txt": [
            ["trip_id", "stop_sequence", "stop_id", "arrival_time", "departure_time"],
            ["t1", "1", "de:02000:1:1:1", "10:00:00", "10:00:00"],
            ["t1", "2", "de:02000:2:1:1", "10:02:00", "10:02:00"],
            ["t1", "3", "de:02000:3:1:1", "10:04:00", "10:04:00"],
            ["t1", "4", "de:02000:4:1:1", "10:06:00", "10:06:00"],
            ["t2", "1", "de:02000:1:2:2", "10:10:00", "10:10:00"],
        ],
    }
    with zipfile.ZipFile(path, "w") as z:
        for name, rows in tables.items():
            z.writestr(name, "\n".join(",".join(r) for r in rows) + "\n")
    return path


def test_delfi_delays_hold_until_the_next_update(monkeypatch, tmp_path):
    rt = load("loggers/realtime_stops.py", "realtime_stops", monkeypatch, {})
    tt = rt.Timetable(gtfs_zip(tmp_path / "hamburg_gtfs_20270101.zip"))
    trips = [
        # delay 120 s from stop 2; stop 3 skipped; stop 4 moved to another platform
        {"id": "t1", "route": "r1", "date": "20270104", "rel": 0, "stops": [
            [2, "de:02000:2:1:1", None, None, 120, 0],
            [3, "de:02000:3:1:1", None, None, None, 1],
            [4, "de:02000:4:1:1", None, None, None, 1],
            [4, "de:02000:4:2:2", None, None, 180, 0],
        ]},
        {"id": "t2", "route": "r2", "date": "20270104", "rel": 3, "stops": []},
        {"id": "added", "route": "de:hvv:U1:", "date": "20270104", "rel": 1,
         "stops": [[1, "de:02000:9:1:1", None, epoch("11:01"), 60, 0]]},
    ]  # fmt: skip
    got = {k: e for k, _, e in rt.delfi_entries(trips, tt)}
    assert got == {
        "U1|de:02000:2|2027-01-04T10:02": {"delay": 120, "cancelled": 0, "platform": None},
        "U1|de:02000:3|2027-01-04T10:04": {"delay": 120, "cancelled": 1, "platform": None},
        "U1|de:02000:4|2027-01-04T10:06": {"delay": 180, "cancelled": 0, "platform": None},
        "RE7|de:02000:1|2027-01-04T10:10": {"delay": None, "cancelled": 1, "platform": None},
        "U1|de:02000:9|2027-01-04T11:00": {"delay": 60, "cancelled": 0, "platform": None},
    }


def test_build_writes_sources_separately_and_only_known_stations(monkeypatch, tmp_path):
    rt = load("loggers/realtime_stops.py", "realtime_stops", monkeypatch, {})
    gtfs_zip(tmp_path / "hamburg_gtfs_20270101.zip")
    stations = tmp_path / "stations.csv"
    with open(stations, "w", newline="") as f:
        csv.writer(f).writerows([["eva", "dhid", "name", "ril", "eva_all"], ["8000001", "de:02000:2", "B", "", ""]])
    delfi = {"ts": 1, "fetched": 2, "trips": [
        {"id": "t1", "route": "r1", "date": "20270104", "rel": 0, "stops": [[2, "de:02000:2:1:1", None, None, 60, 0]]}]}
    siri = {"ts": 3, "fetched": 4, "journeys": [
        {"line": "U1", "cancel": 0, "calls": [
            ["8000001", 0, None, None, epoch("10:02"), epoch("10:03"), "2", 0],
            ["de:16072:5:1:1", 0, None, None, epoch("10:05"), epoch("10:05"), "1", 0],
            ["de:02000:3:1:1", 0, None, None, epoch("10:04"), None, "1", 0],
        ]}]}  # fmt: skip
    out = tmp_path / "out" / "realtime_stops.json"
    (tmp_path / "delfi.json").write_text(json.dumps(delfi))
    (tmp_path / "siri.json").write_text(json.dumps(siri))
    monkeypatch.setattr(rt.time, "time", lambda: epoch("09:30"))
    rt.main(["--delfi", str(tmp_path / "delfi.json"), "--siri", f"siri_vbn={tmp_path / 'siri.json'}",
             "--gtfs", str(tmp_path), "--stations", str(stations), "--out", str(out), "--once"])  # fmt: skip
    result = json.loads(out.read_text())
    assert result["stops"] == {
        "U1|de:02000:2|2027-01-04T10:02": {
            "delfi": {"delay": 60, "cancelled": 0, "platform": None},
            "siri_vbn": {"delay": 60, "cancelled": 0, "platform": "2"},
        },
        "U1|de:02000:3|2027-01-04T10:04": {"delfi": {"delay": 60, "cancelled": 0, "platform": None}},
        "U1|de:02000:4|2027-01-04T10:06": {"delfi": {"delay": 60, "cancelled": 0, "platform": None}},
    }
    assert result["sources"]["siri_vbn"] == {"ts": 3, "fetched": 4, "entries": 1}
    assert result["generated"] == epoch("09:30")
    assert not list(out.parent.glob("*.tmp"))


def test_window_drops_old_departures(monkeypatch, tmp_path):
    rt = load("loggers/realtime_stops.py", "realtime_stops", monkeypatch, {})
    call = ["de:02000:2:1:1", 1, None, None, epoch("06:00"), epoch("06:01"), "1", 0]
    siri = {"journeys": [{"line": "S1", "calls": [call]}]}
    assert rt.build(None, [("siri", siri)], None, {}, epoch("10:00"))["stops"] == {}


def test_newest_timetable_skips_complete_feeds(monkeypatch, tmp_path):
    rt = load("loggers/realtime_stops.py", "realtime_stops", monkeypatch, {})
    for name in ("hamburg_gtfs_20261221.zip", "hamburg_gtfs_20261228.zip", "delfi_gtfs_20261229.zip"):
        (tmp_path / name).write_bytes(b"")
    assert rt.newest_zip(tmp_path).name == "hamburg_gtfs_20261228.zip"
    assert rt.newest_zip(tmp_path / "hamburg_gtfs_*.zip").name == "hamburg_gtfs_20261228.zip"
    assert rt.newest_zip(tmp_path / "bremen_gtfs_*.zip") is None


def test_trip_without_service_date_is_skipped(monkeypatch, tmp_path):
    rt = load("loggers/realtime_stops.py", "realtime_stops", monkeypatch, {})
    tt = rt.Timetable(gtfs_zip(tmp_path / "hamburg_gtfs_20270101.zip"))
    no_date = {"id": "t1", "route": "r1", "date": "", "rel": 0, "stops": [[2, "de:02000:2:1:1", None, None, 60, 0]]}
    assert list(rt.delfi_entries([no_date], tt)) == []
