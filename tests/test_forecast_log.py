import json
import sqlite3
from datetime import datetime

import pytest
from test_train_trips import (  # noqa: F401
    NOW,
    B,
    C,
    add,
    entry,
    module,
    siri_journey,
    trips,
)


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / "gti_live.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE departures (operating_day TEXT, line_name TEXT, "
        "dep_time TEXT, delay_s INTEGER, cancelled INTEGER, raw TEXT, "
        "last_seen_at TEXT)"
    )
    yield path, conn
    conn.close()


def iso(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat()


def add_gti(conn, planned, delay, seen=NOW, stop="de:1:3:1"):
    raw = json.dumps({"station": {"globalId": stop}})
    conn.execute(
        "INSERT INTO departures VALUES (?, 'RE15', ?, ?, 0, ?, ?)",
        ("2027-01-01", iso(planned), delay, raw, iso(seen)),
    )
    conn.commit()


def regional(side, planned, delay, time_type="PREVIEW"):
    result = entry(
        C, planned, delay, [B], time_type=time_type, type="REGIONAL_TRAIN"
    )
    result["transport"]["line"] = {"name": "RE15"}
    result["journeyInfo"].update(
        headerJourneyNumber=90294,
        headerAdministrationId="W3",
        origin={"evaNumber": "8000263"},
    )
    return side, result


@pytest.fixture
def forecasts(module, trips, tmp_path, archive):  # noqa: F811
    trips.eva_dhid[C] = "de:1:3"
    return module.forecast_log.ForecastLog(trips, tmp_path, archive[0])


def test_forecasts_are_compared_with_the_actual_time(
    forecasts, trips, archive, tmp_path, capsys, module  # noqa: F811
):
    planned = NOW + 21 * 60
    add(trips, *regional("departures", 21, 2))
    trips.add_siri(NOW, [siri_journey()])
    add_gti(archive[1], planned, 0)
    assert forecasts.sample(NOW) == []
    assert (forecasts.gti_rows, forecasts.gti_matched) == (1, 1)

    add(trips, *regional("departures", 21, 6), ts=15)
    forecasts.sample(NOW + 15 * 60)
    add(trips, *regional("departures", 21, 6, "REAL"), ts=28)
    forecasts.sample(NOW + 28 * 60)
    (record,) = forecasts.sample(NOW + 45 * 60)

    assert record["actual"] == {"openboards": 360}
    assert record["forecasts"][5]["openboards"] == 360
    assert record["forecasts"][20] == {
        "openboards": 120,
        "siri": None,
        "gti": 0,
    }
    assert not forecasts.events

    forecasts.write([record], NOW, 14)
    module.forecast_log.print_forecasts(tmp_path)
    assert "1 arrivals and departures" in capsys.readouterr().out


def test_siri_arrival_is_noted(forecasts, trips):  # noqa: F811
    add(trips, *regional("arrivals", 20, 5))
    trips.add_siri(NOW, [siri_journey()])
    forecasts.sample(NOW)
    (event,) = forecasts.events.values()
    assert event["history"]["siri"] == [(NOW, 180)]
    assert event["history"]["gti"] == []


def test_old_and_ambiguous_gti_rows_are_ignored(module, archive):  # noqa: F811
    path, conn = archive
    add_gti(conn, NOW + 600, 60, seen=NOW - 3600)
    add_gti(conn, NOW + 900, 60)
    add_gti(conn, NOW + 900, 120)
    add_gti(conn, NOW + 1200, 60)
    found = module.forecast_log.read_gti(path, NOW)
    assert found == {("RE15", "de:1:3:1", NOW + 1200): 60}


def test_trains_without_actual_time_are_dropped(forecasts, trips):  # noqa: F811
    add(trips, *regional("departures", 21, 2))
    forecasts.sample(NOW)
    assert forecasts.sample(NOW + 3600) == []
    assert not forecasts.events
