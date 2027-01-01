from conftest import load

XML = """<?xml version="1.0"?>
<Siri xmlns="http://www.siri.org.uk/siri"><ServiceDelivery>
<ResponseTimestamp>2026-11-23T10:00:00Z</ResponseTimestamp>
<EstimatedTimetableDelivery><EstimatedJourneyVersionFrame>
{journeys}
</EstimatedJourneyVersionFrame></EstimatedTimetableDelivery></ServiceDelivery></Siri>"""

JOURNEY = """<EstimatedVehicleJourney>
<LineRef>{line}</LineRef><DirectionRef>1</DirectionRef>
<FramedVehicleJourneyRef><DataFrameRef>2026-11-23</DataFrameRef>
<DatedVehicleJourneyRef>{id}</DatedVehicleJourneyRef></FramedVehicleJourneyRef>
<PublishedLineName>{line}</PublishedLineName><OperatorRef>{op}</OperatorRef>
<ProductCategoryRef>{cat}</ProductCategoryRef>
<EstimatedCalls>{calls}</EstimatedCalls>
</EstimatedVehicleJourney>"""

CALL = """<EstimatedCall><StopPointRef>{stop}</StopPointRef>
<AimedDepartureTime>2026-11-23T10:05:00Z</AimedDepartureTime>
<ExpectedDepartureTime>2026-11-23T10:06:30Z</ExpectedDepartureTime></EstimatedCall>"""


def journey(id, line, op, cat, stops):
    calls = "".join(CALL.format(stop=s) for s in stops)
    return JOURNEY.format(id=id, line=line, op=op, cat=cat, calls=calls)


def feed():
    return XML.format(journeys="".join([
        journey("21277-0S-8001007-1000", "S1", "0S", "S", ["8098549", "8002553"]),
        journey("11546-800201-1", "RE7", "800201", "RE", ["8002549", "8000199"]),
        journey("3292-8007D5-1", "RE7", "8007D5", "RE", ["8000013"]),
        journey("4711-X-1", "RE1", "X", "RE", ["8000001"]),
    ])).encode()  # fmt: skip


def ids(env, monkeypatch):
    siri = load("loggers/siri_logger.py", "siri_logger", monkeypatch, env)
    ts, journeys = siri.parse(feed())
    assert ts == 1795428000
    return sorted(j["id"].split("-")[0] for j in journeys)


def test_operator_filter(monkeypatch):
    assert ids({"SIRI_OPERATORS": "0S"}, monkeypatch) == ["21277"]


def test_near_categories_need_a_stop_of_the_operator_or_near_stops(monkeypatch):
    env = {"SIRI_OPERATORS": "0S", "SIRI_NEAR_CATEGORIES": "RE", "SIRI_NEAR_STOPS": "8002549"}
    assert ids(env, monkeypatch) == ["11546", "21277"]


def test_line_names(monkeypatch):
    assert ids({"SIRI_OPERATORS": "", "SIRI_LINES": "RE1"}, monkeypatch) == ["4711"]


def test_call_fields(monkeypatch):
    siri = load("loggers/siri_logger.py", "siri_logger", monkeypatch, {"SIRI_OPERATORS": "0S"})
    _, (j,) = siri.parse(feed())
    assert j["calls"][0] == ["8098549", 0, None, None, 1795428300, 1795428390, None, 0]
    assert j["line"] == "S1" and j["cat"] == "S"


def test_events_go_to_a_daily_file_only_when_there_are_any(monkeypatch, tmp_path):
    import gzip
    import json

    siri = load("loggers/siri_logger.py", "siri_logger", monkeypatch, {"DATA_DIR": str(tmp_path)})
    regular = {"id": "1", "date": "2026-11-23", "line": "S1", "dir": "x", "cancel": 0,
               "extra": 0, "calls": [["a", 1, 0, 0, 0, 0, "1", 0]]}  # fmt: skip
    extra = {**regular, "id": "2", "extra": 1}
    seen = {}

    siri.write_events(1795910400, [regular], seen)
    assert not list(tmp_path.iterdir())

    siri.write_events(1795910400, [regular, extra], seen)
    siri.write_events(1795910460, [extra], seen)  # unchanged: not repeated
    path = tmp_path / "siri_events_20261129.jsonl.gz"
    lines = gzip.open(path, "rt").read().splitlines()
    assert [json.loads(line)["id"] for line in lines] == ["2"]


def test_a_platform_change_is_no_cancelled_stop(monkeypatch, tmp_path):
    import gzip
    import json

    siri = load("loggers/siri_logger.py", "siri_logger", monkeypatch, {"DATA_DIR": str(tmp_path)})
    # [stop, recorded, aimed_arr, actual_arr, aimed_dep, actual_dep, platform, cancelled]
    calls = [
        ["de:02000:10950:1:1", 0, 100, None, 160, None, "1", 1],
        ["de:02000:10950:1:2", 0, None, None, 160, None, "2", 0],  # departure only
        ["de:02000:10951:1:1", 0, 400, None, 460, None, "1", 1],
    ]
    journey = {"id": "1", "date": "2026-11-29", "line": "S3", "dir": "x", "cancel": 0,
               "extra": 0, "calls": calls}  # fmt: skip

    siri.write_events(1795910400, [journey], {})

    line = json.loads(gzip.open(tmp_path / "siri_events_20261129.jsonl.gz", "rt").read())
    assert line["cancelled_stops"] == ["de:02000:10951:1:1"]


def test_latest_json_per_feed_name(monkeypatch, tmp_path):
    import json

    siri = load("loggers/siri_logger.py", "siri_logger", monkeypatch, {"DATA_DIR": str(tmp_path), "SIRI_NAME": "vbn"})
    journeys = [{"id": "1", "line": "U1", "calls": []}]
    siri.write_snapshot(1795910400, journeys)
    siri.write_snapshot(1795910520, journeys)
    latest = json.loads((tmp_path / "siri_vbn_latest.json").read_text())
    assert latest["ts"] == 1795910520 and latest["journeys"] == journeys
    assert not list(tmp_path.glob("*.tmp"))


def test_conditional_poll_sends_etag(monkeypatch):
    siri = load("loggers/siri_logger.py", "siri_logger", monkeypatch, {"SIRI_URL": "https://example.invalid/siri"})
    sent = []

    class R:
        def __init__(self, status, headers=None):
            self.status_code, self.headers, self.content = status, headers or {}, b"<x/>"

        def raise_for_status(self):
            pass

    def get(url, cert, headers, timeout):
        sent.append(headers)
        return R(304) if headers else R(200, {"ETag": '"e1"', "Last-Modified": "Mon"})

    monkeypatch.setattr(siri.requests, "get", get)
    state = {"modified": None, "etag": None}
    assert siri.fetch(None, state) == b"<x/>"
    assert siri.fetch(None, state) is None
    assert sent == [{}, {"If-None-Match": '"e1"', "If-Modified-Since": "Mon"}]
