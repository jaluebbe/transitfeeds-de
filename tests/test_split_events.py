import gzip

from conftest import load


def test_events_are_split_by_utc_day(monkeypatch, tmp_path):
    split = load("scripts/split_events.py", "split_events", monkeypatch)
    src = tmp_path / "alerts_events.jsonl"
    src.write_text('{"ts":1795823999,"id":"a"}\n{"ts":1795824000,"id":"b"}\n')

    assert split.split(src) == {"20261127": 1, "20261128": 1}

    assert not src.exists()
    day = gzip.open(tmp_path / "alerts_events_20261128.jsonl.gz", "rt").read()
    assert day == '{"ts":1795824000,"id":"b"}\n'
