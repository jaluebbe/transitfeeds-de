"""Map of the trains and lookups, served from the Redis filled by train_trips.py.

Makes no requests of its own and needs no credentials, so the number of users
does not matter to the data sources.

HTTP: / is the map, /trains?number=1072, /trains?line=RE7[&all=1] (running trains
only without all=1), /train?id=, /positions, /stations; times in epoch seconds.
Answers 503 if the collector or Redis is down.

Environment:
  REDIS_HOST, REDIS_DB   default 127.0.0.1, 0
  MAP_STYLE              MapLibre style of the background map (default OpenFreeMap Positron)
  PORT                   default 8080
"""

import gzip
import json
import logging
import os
import signal
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import redis

import train_cache
from train_view import detail

REDIS_HOST = os.environ.get("REDIS_HOST", "127.0.0.1")
MAP_STYLE = os.environ.get(
    "MAP_STYLE", "https://tiles.openfreemap.org/styles/positron"
)
PORT = int(os.environ.get("PORT", "8080"))

log = logging.getLogger("train_web")


def find(client, args, now):
    if args.get("number"):
        prefix, value = train_cache.NUMBER, args["number"]
    else:
        prefix, value = train_cache.LINE, args["line"]
    trains = [
        detail(r, now) for r in train_cache.find(client, prefix, value, now)
    ]
    if prefix == train_cache.LINE and args.get("all") != "1":
        trains = [t for t in trains if t["status"] == "running"]
    return sorted(trains, key=lambda t: t["start"])


def make_handler(client):
    page = Path(__file__).with_name("train_map.html").read_text("utf-8")
    page = gzip.compress(page.replace("__MAP_STYLE__", MAP_STYLE).encode())

    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def do_GET(self):
            try:
                self.answer()
            except redis.RedisError as exc:
                log.warning("cannot read from Redis: %s", exc)
                self.reply(503, {"error": "no data"})

        do_HEAD = do_GET

        def answer(self):
            url = urllib.parse.urlsplit(self.path)
            args = dict(urllib.parse.parse_qsl(url.query))
            now = int(time.time())
            if url.path == "/":
                self.send(200, page, "text/html")
            elif url.path == "/positions":
                self.send_stored(train_cache.POSITIONS)
            elif url.path == "/stations":
                self.send_stored(train_cache.STATIONS)
            elif url.path == "/train" and args.get("id"):
                found = train_cache.read_trips(client, [args["id"]])
                if found:
                    self.reply(200, detail(found[0], now))
                else:
                    self.reply(404, {"error": "unknown train"})
            elif url.path == "/trains" and (
                args.get("number") or args.get("line")
            ):
                self.reply(200, {"trains": find(client, args, now)})
            else:
                self.reply(404, {"error": "use /trains?number= or ?line="})

        def send_stored(self, key):
            body = client.get(key)
            if body:
                self.send(200, body, "application/json")
            else:
                self.reply(503, {"error": "no data"})

        def reply(self, status, content):
            body = json.dumps(content, ensure_ascii=False).encode()
            self.send(status, gzip.compress(body, 5), "application/json")

        def send(self, status, body, content_type):
            """Send a gzip body, unpacked for clients without gzip."""
            packed = "gzip" in self.headers.get("Accept-Encoding", "")
            if not packed:
                body = gzip.decompress(body)
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Vary", "Accept-Encoding")
            if packed:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    client = train_cache.connect(REDIS_HOST)
    server = ThreadingHTTPServer(("", PORT), make_handler(client))
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(
            number,
            lambda *_: threading.Thread(target=server.shutdown).start(),
        )
    server.serve_forever()


if __name__ == "__main__":
    main()
