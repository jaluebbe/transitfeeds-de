import gzip
import json
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from conftest import load

redis = pytest.importorskip("redis")

from test_train_trips import (  # noqa: E402, F401
    NOW,
    B,
    C,
    add,
    add_regular,
    entry,
    module,
    placed,
    siri_journey,
    trips,
)

KEEP_S = 10800


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server():
    if not shutil.which("redis-server"):
        pytest.skip("no redis-server")
    port = free_port()
    process = subprocess.Popen(
        [
            "redis-server",
            "--port",
            str(port),
            "--save",
            "",
            "--bind",
            "127.0.0.1",
        ],
        stdout=subprocess.DEVNULL,
    )
    client = redis.Redis(port=port)
    for _ in range(50):
        try:
            client.ping()
            break
        except redis.ConnectionError:
            time.sleep(0.1)
    yield client
    process.terminate()
    process.wait()


@pytest.fixture
def client(server):
    server.flushall()
    return server


@pytest.fixture
def publisher(module, placed, client, monkeypatch):
    # The trips of the tests lie at NOW, the keys have to outlive the test.
    monkeypatch.setattr(module, "last_time", lambda trip: time.time())
    return module.train_cache.Publisher(placed, client, KEEP_S)


@pytest.fixture
def get(module, client, monkeypatch):
    web = load("loggers/train_web.py", "train_web", monkeypatch, {})
    monkeypatch.setattr(web, "time", SimpleNamespace(time=lambda: NOW))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(client))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def get(path, **headers):
        url = f"http://127.0.0.1:{httpd.server_port}{path}"
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    yield get
    httpd.shutdown()
    httpd.server_close()


def test_map_data_and_details(placed, publisher, get):
    add_regular(placed)
    placed.names.update({B: "B", C: "C"})
    publisher.publish(NOW)
    status, body = get("/positions")
    (train,) = json.loads(body)["trains"]
    assert status == 200 and train["label"] == "ICE 1072"
    status, body = get("/positions", **{"Accept-Encoding": "gzip"})
    assert json.loads(gzip.decompress(body))["trains"] == [train]
    detail = json.loads(get(f"/train?id={train['id']}")[1])
    assert detail["status"] == "running" and detail["delay"] == 7 * 60
    assert detail["stops"][0]["position"] == [8.0, 52.0]
    assert "revision" not in detail
    stations = json.loads(get("/stations")[1])["features"]
    assert {f["properties"]["name"] for f in stations} == {"B", "C"}
    assert b"<title>" in get("/")[1]


def test_lookup_by_number_and_line(placed, publisher, get):
    add_regular(placed)
    placed.add_siri(NOW, [siri_journey()])
    publisher.publish(NOW)
    (train,) = json.loads(get("/trains?number=1072")[1])["trains"]
    assert train["label"] == "ICE 1072"
    line = siri_journey()["line"].lower()
    (train,) = json.loads(get(f"/trains?line={line}&all=1")[1])["trains"]
    assert train["source"] == "siri"
    assert json.loads(get("/trains?number=1")[1]) == {"trains": []}


def test_only_changed_trips_are_written(placed, publisher, client, get):
    written = []
    write = publisher.write_trips
    publisher.write_trips = lambda batch, now: (
        written.extend(key for key, *_ in batch),
        write(batch, now),
    )
    add_regular(placed)
    placed.add_siri(NOW, [siri_journey()])
    publisher.publish(NOW)
    assert len(written) == 2
    publisher.publish(NOW)
    assert len(written) == 2
    add(placed, "arrivals", entry(C, 20, 9, [B]), ts=1)
    publisher.publish(NOW)
    assert len(written) == 3
    detail = json.loads(get(f"/train?id={written[-1]}")[1])
    assert detail["stops"][-1]["arr"] == NOW + 29 * 60

    client.flushall()
    publisher.publish(NOW)
    assert len(written) == 5


def test_everything_expires(placed, publisher, client):
    add_regular(placed)
    placed.names.update({B: "B", C: "C"})
    publisher.publish(NOW)
    ttl = {key.decode(): client.ttl(key) for key in client.keys()}
    assert all(t > 0 for t in ttl.values())
    assert ttl["trains:positions"] <= 120
    assert 0 < next(t for k, t in ttl.items() if ":trip:" in k) <= KEEP_S


def test_missing_data_is_reported(get, client):
    assert get("/positions")[0] == 503
    assert get("/train?id=x")[0] == 404
    assert get("/stats")[0] == 404
