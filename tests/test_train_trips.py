import sys
import zipfile
from datetime import datetime, timedelta

import pytest
from conftest import ROOT, load

pytest.importorskip("paho.mqtt")
pytest.importorskip("brotli")

T0 = datetime.fromisoformat("2027-01-01T20:00:00+01:00")
NOW = int(T0.timestamp())
A, B, C, D = "8000001", "8000002", "8000003", "8000004"


@pytest.fixture
def module(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "loggers"))
    for name in (
        "siri_logger",
        "openboards_poll",
        "forecast_log",
        "train_cache",
        "train_map",
        "train_view",
        "stop_places",
        "realtime_stops",
    ):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return load(
        "loggers/train_trips.py",
        "train_trips",
        monkeypatch,
        {"DATA_DIR": str(tmp_path)},
    )


@pytest.fixture
def trips(module):
    result = module.Trips()
    result.since = NOW - 7200
    return result


def at(minutes):
    return (T0 + timedelta(minutes=minutes)).isoformat()


def entry(eva, planned, delay=0, via=(), time_type="PREVIEW", **extra):
    info = {
        "headerJourneyNumber": 1072,
        "headerAdministrationId": "80",
        "origin": {"evaNumber": A},
        "destination": {"evaNumber": extra.pop("destination", D)},
        "scheduledStartTime": at(-60),
        "journeyCancelled": extra.pop("journeyCancelled", False),
    }
    return {
        "evaNumber": eva,
        "journeyId": "20270101-x",
        "journeyInfo": info,
        "timeSchedule": at(planned),
        "time": at(planned + delay),
        "timeType": time_type,
        "platform": {"name": "3"},
        "transport": {
            "type": extra.pop("type", "HIGH_SPEED_TRAIN"),
            "category": "ICE",
            "via": [
                v if isinstance(v, dict) else {"evaNumber": v} for v in via
            ],
        },
        **extra,
    }


def add(trips, kind, *entries, ts=0):
    trips.add_board(kind, {"scrapeTs": at(ts), kind: list(entries)})


def add_regular(trips):
    add(trips, "departures", entry(A, -60, 0, [B, C], "REAL"))
    add(trips, "arrivals", entry(B, -10, 5, [], "REAL"))
    add(trips, "departures", entry(B, -8, 5, [C], "REAL"))
    add(trips, "arrivals", entry(C, 20, 7, [B]))
    add(trips, "departures", entry(C, 22, 7, []))


def test_boards_become_one_trip(trips):
    add_regular(trips)
    (train,) = trips.find(number="1072", now=NOW)
    assert [s["eva"] for s in train["stops"]] == [A, B, C]
    assert train["status"] == "running" and not train["at_stop"]
    assert (train["last_stop"], train["next_stop"]) == (B, C)
    assert train["delay"] == 7 * 60
    assert [s["eva"] for s in train["stops_without_data"]] == [D]


def test_arrivals_list_previous_stops_nearest_first(trips):
    add(trips, "arrivals", entry(D, 40, 0, [C, B]))
    (trip,) = trips.openboards.values()
    assert [eva for eva, _ in trip["route"]] == [A, B, C, D]


def test_train_at_a_stop(trips):
    add_regular(trips)
    (train,) = trips.find(number="1072", now=NOW - 4 * 60)
    assert train["at_stop"] and train["last_stop"] == B
    assert train["delay"] == 5 * 60


def test_older_board_does_not_replace_newer_times(trips):
    add(trips, "departures", entry(B, 10, 9), ts=0)
    add(trips, "departures", entry(B, 10, 2), ts=-3)
    (train,) = trips.find(number="1072", now=NOW)
    assert train["delay"] == 9 * 60


def test_schedule_is_no_realtime(trips):
    add(trips, "departures", entry(B, 10, 0, time_type="SCHEDULE"))
    (train,) = trips.find(number="1072", now=NOW)
    assert train["delay"] is None


def test_cancelled_stop_is_skipped(trips):
    add_regular(trips)
    add(trips, "arrivals", entry(C, 20, cancelled=True), ts=1)
    add(trips, "departures", entry(C, 22, cancelled=True), ts=1)
    add(trips, "arrivals", entry(D, 40, 3, [C, B]), ts=1)
    (train,) = trips.find(number="1072", now=NOW)
    assert train["next_stop"] == D
    assert [s["cancelled"] for s in train["stops"]] == [
        False,
        False,
        True,
        False,
    ]


def test_early_terminus_keeps_its_arrival(trips):
    add_regular(trips)
    add(trips, "departures", entry(C, 22, cancelled=True), ts=1)
    (train,) = trips.find(number="1072", now=NOW)
    assert train["next_stop"] == C and not train["stops"][-1]["cancelled"]


def test_train_under_way_without_known_previous_stop(trips, module, capsys):
    add(trips, "arrivals", entry(C, 20, 7, [B]))
    (train,) = trips.find(number="1072", now=NOW)
    assert train["status"] == "running"
    assert (train["last_stop"], train["next_stop"]) == (None, C)
    module.print_train(train, True)
    assert "? -> 8000003" in capsys.readouterr().out


def test_late_start_is_not_under_way(trips):
    add(trips, "departures", entry(A, -60, 70, [B, C]))
    (train,) = trips.find(number="1072", now=NOW)
    assert train["status"] == "planned"


def test_trip_leaving_germany(trips):
    add(trips, "departures", entry(A, -60, 0, [B], destination="8103000"))
    add(trips, "departures", entry(B, -8, 0, [], destination="8103000"))
    (train,) = trips.find(number="1072", now=NOW)
    assert train["status"] == "beyond"


def test_finished_trip_is_counted_once_and_then_dropped(module, trips):
    add_regular(trips)
    (record,) = trips.expire(NOW + 3600)
    assert (record["expected"], record["seen"]) == (4, 3)
    assert record["missing"] == [D]
    assert trips.expire(NOW + 3700) == []
    assert trips.find(number="1072", now=NOW + 3700)
    trips.expire(NOW + 3600 + module.KEEP_S)
    assert not trips.openboards


def test_trip_started_before_the_service_is_not_counted(trips):
    trips.since = NOW
    add_regular(trips)
    assert trips.expire(NOW + 3600) == []


def test_state_survives_a_restart(module, trips, tmp_path):
    add_regular(trips)
    trips.save(tmp_path / "state.json")
    other = module.Trips()
    other.restore(tmp_path / "state.json")
    assert other.find(number="1072", now=NOW) == trips.find(
        number="1072", now=NOW
    )


def siri_journey(**extra):
    calls = [
        ["de:03454:8910:91:2", 1, None, None, NOW - 600, NOW - 300, "2", 0],
        [C, 0, NOW + 1200, NOW + 1380, NOW + 1260, None, "1", 0],
        # Added stop of a diversion, listed last
        [B, 0, NOW + 600, NOW + 780, NOW + 660, None, "1", 0],
    ]
    return {
        "id": "90294-W3-8000263-190500_x35__x33_ADD_x33__x35_DB",
        "date": "2027-01-01",
        "line": "RE15",
        "cat": "WFB",
        "op": "W3#!ADD!#DB",
        "cancel": 0,
        "calls": calls,
        **extra,
    }


def test_siri_journey(trips):
    trips.dhid_eva["de:03454:8910"] = "8003701"
    trips.add_siri(NOW, [siri_journey()])
    (train,) = trips.find(line="re15", now=NOW)
    assert train["number"] == "90294" and train["operator"] == "W3"
    assert train["origin"] == "8000263"
    assert [s["eva"] for s in train["stops"]] == ["8003701", B, C]
    assert train["next_stop"] == B and train["delay"] == 180


def test_line_query_shows_running_trains_only(trips):
    trips.add_siri(NOW, [siri_journey()])
    assert trips.find(line="RE15", now=NOW - 3600) == []
    assert trips.find(line="RE15", everything=True, now=NOW - 3600)


def test_trams_and_buses_are_skipped(module):
    assert not module.is_train({"OperatorRef": "webUET#!ADD!#DB"})
    assert not module.is_train({"ProductCategoryRef": "Bus"})
    assert module.is_train({"OperatorRef": "0S", "ProductCategoryRef": "S"})


def test_regional_trains_do_not_count_for_coverage(trips):
    add(trips, "arrivals", entry(D, -40, 0, [B, C], type="REGIONAL_TRAIN"))
    assert trips.expire(NOW) == []


def test_compare_openboards_with_siri(trips):
    regional = entry(C, 20, 5, [B], type="REGIONAL_TRAIN")
    regional["journeyInfo"].update(
        headerJourneyNumber=90294,
        headerAdministrationId="W3",
        origin={"evaNumber": "8000263"},
    )
    add(trips, "arrivals", regional)
    trips.add_siri(NOW, [siri_journey()])
    result = trips.compare(NOW)
    assert result["trains_in_both"] == 1
    assert result["minutes_openboards_later"] == {2: 1}


@pytest.fixture
def placed(trips):
    trips.coordinates = {
        A: (8.0, 52.0),
        B: (9.0, 52.0),
        C: (10.0, 53.0),
        D: (11.0, 53.0),
        "8003701": (7.3, 52.5),
    }
    trips.dhid_eva["de:03454:8910"] = "8003701"
    return trips


def shown(trips, key):
    view = trips.views()[key]
    data = sys.modules["train_view"].record(
        view, trips.names, trips.coordinates
    )
    return sys.modules["train_view"].detail(data, NOW)


def test_position_between_two_stops(placed):
    add_regular(placed)
    result = placed.positions(NOW)
    (train,) = result["trains"]
    assert train["label"] == "ICE 1072" and train["group"] == "long"
    assert train["section"] == [9.0, 52.0, 10.0, 53.0]
    assert train["departure"] == NOW - 3 * 60
    assert train["arrival"] == NOW + 27 * 60
    assert train["delay"] == 7 * 60
    detail = shown(placed, train["id"])
    assert detail["stops"][0]["position"] == (8.0, 52.0)


def test_train_without_previous_stop_has_no_position(placed):
    add(placed, "arrivals", entry(C, 20, 7, [B]))
    result = placed.positions(NOW)
    assert result["trains"] == [] and result["without_position"] == 1


def test_train_of_both_sources_is_shown_once_with_newer_times(placed):
    regional = entry(C, 20, 6, [B], type="REGIONAL_TRAIN")
    regional["transport"]["line"] = {"name": "RE15"}
    regional["journeyInfo"].update(
        headerJourneyNumber=90294,
        headerAdministrationId="W3",
        origin={"evaNumber": "8000263"},
    )
    add(placed, "arrivals", regional)
    placed.add_siri(NOW, [siri_journey()])
    (train,) = placed.positions(NOW)["trains"]
    assert train["label"] == "RE15" and train["group"] == "regional"
    stops = shown(placed, train["id"])["stops"]
    assert [s["eva"] for s in stops] == ["8003701", B, C]
    assert stops[2]["arr"] - stops[2]["arr_planned"] == 360


def test_delay_is_carried_to_stops_without_realtime(module):
    stop = module.new_stop
    first, second = stop(A), stop(B)
    first.update(dep_planned=100, dep=700)
    second.update(arr_planned=400)
    assert module.train_map.timeline([first, second]) == [
        (A, 700, 700, 600),
        (B, 1000, 1000, 600),
    ]


def test_names_and_eva_numbers_from_the_coordinates_table(trips, tmp_path):
    path = tmp_path / "coords.csv"
    path.write_text("eva,lat,lon,name\n8400058,52.4,4.9,Amsterdam\n")
    trips.names["8000001"] = "A"
    trips.load_coordinates(path)
    assert trips.names == {"8400058": "Amsterdam", "8000001": "A"}
    assert trips.eva("de:02000:8000001:1") == "8000001"


def test_unknown_stops_are_listed(trips):
    add_regular(trips)
    trips.names[A] = "A"
    trips.coordinates = {A: (8, 52), B: (9, 52)}
    unknown = trips.unknown_stops()
    assert set(unknown) == {B, C}
    assert unknown[B]["position"] and not unknown[C]["position"]
    assert unknown[C]["example"] == "openboards ICE 1072"


def test_unknown_stops_are_looked_up_in_the_timetable(
    module, trips, tmp_path, monkeypatch
):
    with zipfile.ZipFile(tmp_path / "delfi_gtfs_20261228.zip", "w") as z:
        z.writestr(
            "stops.txt",
            "stop_id,stop_name,stop_lat,stop_lon\n"
            "de:03454:8910:1:1,Platform,1,2\n"
            "de:03454:8910,Station,52.5,7.3\n"
            f"de:1:{B}:2,B,52,9\n"
            "de:9:9,Other,1,1\n",
        )
    trips.add_siri(NOW, [siri_journey()])
    trips.names[C] = "Known"
    places = module.stop_places.StopPlaces(
        tmp_path / "delfi_gtfs_*.zip", tmp_path
    )
    trips.complete_stops(places)
    ref = "de:03454:8910:91:2"
    assert trips.names[ref] == "Station"
    assert trips.coordinates[ref] == (7.3, 52.5)
    assert trips.names[B] == "B" and trips.names[C] == "Known"

    scans = []
    monkeypatch.setattr(module.stop_places, "scan", lambda *a: scans.append(a))
    trips.complete_stops(places)
    assert scans == []
    again = module.stop_places.StopPlaces(places.feed, tmp_path)
    assert again.places == places.places


def test_stations_with_their_number_of_trains(placed):
    add_regular(placed)
    placed.add_siri(NOW, [siri_journey()])
    placed.names.update({B: "B", C: "C"})
    features = placed.stations()["features"]
    found = {f["properties"]["name"]: f["properties"] for f in features}
    assert found["B"]["trains"] == 2 and "A" not in found
    assert found["B"]["long"] == 1


def test_destination_of_a_train(placed, module):
    add_regular(placed)
    placed.names[D] = "Münster(Westf)Hbf"
    placed.names[C] = "Hamburg Hbf (S-Bahn)"
    (train,) = placed.positions(NOW)["trains"]
    assert train["destination"] == "Münster Hbf"

    add(placed, "arrivals", entry(D, 40, cancelled=True), ts=1)
    (train,) = placed.positions(NOW)["trains"]
    assert train["destination"] == "Hamburg Hbf"


def test_messages_of_the_stops_ahead(placed):
    messages = {
        "risCauseCodes": [
            {"messageID": 1, "descriptions": [{"text": "Baum"}]},
            {"messageID": 2, "descriptions": [{"text": "Tiere"}]},
        ],
        "disruptions": [
            {
                "messageID": 3,
                "descriptions": [
                    {"textShort": "Kurz", "text": "Lang<br>&amp; breit"}
                ],
            }
        ],
        "attributes": [{"messageID": 4, "descriptions": [{"text": "Fahrrad"}]}],
        "risQualityDeviations": [
            {"messageID": 5, "descriptions": [{"text": "WC fehlt"}]}
        ],
    }

    def board(kind, *entries, ts=0):
        placed.add_board(
            kind,
            {"scrapeTs": at(ts), kind: list(entries), "messages": messages},
        )

    board("departures", entry(B, -10, 7, [C], messages=[1, 4]))
    board("arrivals", entry(C, 20, 7, [B], messages=[2, 4, 5, 3, 9]))
    (train,) = placed.positions(NOW)["trains"]
    assert train["reasons"] == ["Tiere"]
    detail = shown(placed, train["id"])
    assert detail["reasons"] == ["Tiere"]
    assert detail["notices"] == [
        {"kind": "disruption", "text": "Kurz", "long": "Lang & breit"},
        {"kind": "equipment", "text": "WC fehlt"},
    ]
    assert "messages" not in detail["stops"][0]

    board("arrivals", entry(C, 20, 7, [B]), ts=1)
    (train,) = placed.positions(NOW)["trains"]
    assert train["reasons"] == []


def test_messages_of_a_train_in_both_sources(placed):
    regional = entry(C, 20, 6, [B], type="REGIONAL_TRAIN", messages=[1])
    regional["transport"]["line"] = {"name": "RE15"}
    regional["journeyInfo"].update(
        headerJourneyNumber=90294,
        headerAdministrationId="W3",
        origin={"evaNumber": "8000263"},
    )
    cause = {"messageID": 1, "descriptions": [{"text": "Baum"}]}
    placed.add_board(
        "arrivals",
        {
            "scrapeTs": at(0),
            "arrivals": [regional],
            "messages": {"risCauseCodes": [cause]},
        },
    )
    placed.add_siri(NOW, [siri_journey()])
    (train,) = placed.positions(NOW)["trains"]
    assert train["reasons"] == ["Baum"]


def test_outdated_times_are_estimated(module):
    def stop(eva, arr, arr_delay, dep, dep_delay, ts, real=False):
        result = module.new_stop(eva)
        for side, planned, delay in (
            ("arr", arr, arr_delay),
            ("dep", dep, dep_delay),
        ):
            if planned is not None:
                result[f"{side}_planned"] = planned * 60
                result[side] = (planned + delay) * 60
                result[f"{side}_ts"] = ts
                result[f"{side}_real"] = real
        return result

    def delays(stops):
        return [
            (s[side] - s[f"{side}_planned"]) // 60
            for s in module.settled(stops)
            for side in ("arr", "dep")
            if s[side]
        ]

    a = stop(A, None, 0, 10, 210, 100)
    b = stop(B, 24, 86, 27, 86, 50)
    c = stop(C, 105, 179, 107, 179, 99)
    result = module.settled([a, b, c])
    assert delays([a, b, c]) == [210, 210, 210, 179, 179]
    assert result[1]["arr_estimated"] and "arr_estimated" not in b
    assert "arr_estimated" not in result[2]

    # The delay went down: the older, larger one in between is wrong.
    a = stop(A, None, 0, 10, 40, 100)
    b = stop(B, 24, 200, 27, 200, 50)
    c = stop(C, 105, 35, 107, 35, 99)
    assert delays([a, b, c]) == [40, 40, 40, 35, 35]

    # Actual times outrank newer forecasts.
    a = stop(A, None, 0, 10, 60, 100)
    b = stop(B, 24, 5, None, 0, 50, real=True)
    assert delays([a, b]) == [5, 5]

    fine = [stop(A, None, 0, 10, 9, 1), stop(B, 24, 4, 30, 0, 2)]
    assert module.settled(fine) is fine


def test_early_train_waits_for_its_departure(module):
    first, second, third = (module.new_stop(eva) for eva in (A, B, C))
    first.update(dep_planned=1000, dep=1000)
    second.update(arr_planned=5000, arr=3900, dep_planned=7000)
    third.update(arr_planned=9000)
    assert module.train_map.timeline([first, second, third]) == [
        (A, 1000, 1000, 0),
        (B, 3900, 7000, -1100),
        (C, 9000, 9000, 0),
    ]


def test_stop_with_a_wrong_date_gives_no_position(module):
    first, second = module.new_stop(A), module.new_stop(B)
    first.update(dep_planned=1000)
    second.update(arr_planned=2000)
    coordinates = {A: (8.0, 52.0), B: (9.0, 52.0)}
    locate = module.train_map.locate
    assert locate([first, second], coordinates, 1500)["next"] == B
    second.update(arr_planned=2000 + 86400)
    assert locate([first, second], coordinates, 1500) is None
