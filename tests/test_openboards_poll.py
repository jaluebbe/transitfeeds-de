from datetime import datetime, timedelta, timezone

import pytest
from conftest import load

NOW = datetime(2027, 1, 1, 20, 0, tzinfo=timezone.utc).timestamp()


class Answer:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.text = ""
        self.json = lambda: body


@pytest.fixture
def module(monkeypatch):
    return load("loggers/openboards_poll.py", "openboards_poll")


@pytest.fixture
def poller(module, monkeypatch):
    boards = []
    evas = [str(8000001 + i) for i in range(20)]
    result = module.Poller(
        evas,
        ["REGIONAL_TRAIN"],
        "id",
        "key",
        "http://test",
        120,
        lambda *args: boards.append(args),
    )
    result.boards = boards
    result.answer = Answer(body={"departures": []})
    result.sent = []

    def post(url, json, timeout):
        result.sent.append((url, json))
        return result.answer

    monkeypatch.setattr(result.session, "post", post)
    monkeypatch.setattr(module.time, "time", lambda: NOW)
    return result


def groups(poller, kind="departures"):
    return [g for k, g in poller.due if k == kind]


def board(minutes, **extra):
    at = datetime.fromtimestamp(NOW, timezone.utc) + timedelta(minutes=minutes)
    return {"departures": [{"time": at.isoformat()}], **extra}


def test_stations_are_asked_in_groups_of_15(poller):
    assert [len(g) for g in groups(poller)] == [15, 5]
    poller.request("departures", groups(poller)[0])
    url, body = poller.sent[0]
    assert url == "http://test/departures"
    assert len(body["stopPlaceOrStation"]["evaNumbers"]) == 15
    assert body["stopPlaceOrStation"]["boardConfigurations"] == ["NONE"]
    assert poller.boards[0][1]["scrapeTs"].endswith("+00:00")


def test_truncated_answer_splits_the_group(poller):
    poller.answer = Answer(
        body=board(5, meta={"truncatedTransportTypes": ["REGIONAL_TRAIN"]})
    )
    poller.request("departures", groups(poller)[0])
    assert [len(g) for g in groups(poller)] == [5, 7, 8]
    assert [len(g) for g in groups(poller, "arrivals")] == [15, 5]
    assert len(poller.boards) == 1


def test_unknown_station_is_isolated_and_dropped(poller):
    poller.due = {("departures", ("1", "2")): 0.0}
    poller.answer = Answer(404)
    poller.request("departures", ("1", "2"))
    assert groups(poller) == [("1",), ("2",)]
    poller.request("departures", ("1",))
    assert groups(poller) == [("2",)]


@pytest.mark.parametrize(
    "minutes, seconds", [(5, 60), (-3, 900), (40, 300), (90, 900)]
)
def test_interval_follows_the_next_train(poller, minutes, seconds):
    poller.answer = Answer(body=board(minutes))
    key = ("departures", groups(poller)[1])
    poller.request(*key)
    assert poller.due[key] == NOW + seconds


def test_rate_limit_pauses_all_requests(poller):
    poller.answer = Answer(429, headers={"Retry-After": "7"})
    assert poller.request("departures", groups(poller)[0]) == 7


def test_station_table(module, tmp_path):
    path = tmp_path / "stations.csv"
    path.write_text("eva,dhid\n8002549,a\n8098549,a\n8002549,b\n")
    assert module.load_evas(str(path)) == ["8002549", "8098549"]
    assert module.load_evas("1, 2") == ["1", "2"]
