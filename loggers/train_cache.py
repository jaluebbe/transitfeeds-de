"""Current state of the trains in Redis, between train_trips.py and train_web.py.

  trains:positions      answer for the map, gzip, expires soon without the collector
  trains:stations       stops as GeoJSON, gzip
  trains:trip:<ID>      one trip (train_view.record), zlib
  trains:number:<number>, trains:line:<line>   IDs of trips, scored by expiry

All keys expire. Redis needs no persistence: if it was emptied, everything is
written again.
"""

import gzip
import json
import logging
import os
import time
import zlib

import redis

INTERVAL_S = 10
STATIONS_INTERVAL_S = 60
POSITIONS_TTL_S = 120
STATIONS_TTL_S = 900
POSITIONS = "trains:positions"
STATIONS = "trains:stations"
TRIP = "trains:trip:"
NUMBER = "trains:number:"
LINE = "trains:line:"
MARKER = "trains:filled"

log = logging.getLogger("train_cache")


def connect(host):
    return redis.Redis(
        host=host,
        db=int(os.environ.get("REDIS_DB", "0")),
        socket_timeout=5,
        socket_connect_timeout=5,
    )


def packed(content):
    text = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    return gzip.compress(text.encode(), 5)


class Publisher:
    def __init__(self, trips, client, keep_s):
        self.trips = trips
        self.client = client
        self.keep_s = keep_s
        self.published = {}
        self.stations_due = 0

    def run(self, stop):
        while not stop.wait(INTERVAL_S):
            try:
                self.publish(int(time.time()))
            except redis.RedisError as exc:
                log.warning("cannot write to Redis: %s", exc)

    def publish(self, now):
        if not self.client.exists(MARKER):
            self.published.clear()
            self.stations_due = 0
        for batch in self.trips.changed(self.published):
            self.write_trips(batch, now)
        self.client.set(MARKER, 1, ex=86400)
        positions = packed(self.trips.positions(now))
        self.client.set(POSITIONS, positions, ex=POSITIONS_TTL_S)
        if now >= self.stations_due:
            stations = packed(self.trips.stations())
            self.client.set(STATIONS, stations, ex=STATIONS_TTL_S)
            self.stations_due = now + STATIONS_INTERVAL_S

    def write_trips(self, batch, now):
        pipe = self.client.pipeline(transaction=False)
        for key, _, number, line, last, text in batch:
            expires = int(max(last + self.keep_s, now + 60))
            pipe.set(TRIP + key, zlib.compress(text.encode(), 1), exat=expires)
            for prefix, value in ((NUMBER, number), (LINE, line)):
                if value:
                    index = prefix + value.lower()
                    pipe.zadd(index, {key: expires})
                    pipe.zremrangebyscore(index, 0, now)
                    pipe.expire(index, 86400)
        pipe.execute()
        for key, version, *_ in batch:
            self.published[key] = version


def read_trips(client, keys):
    if not keys:
        return []
    values = client.mget([TRIP + k for k in keys])
    return [json.loads(zlib.decompress(v)) for v in values if v]


def find(client, prefix, value, now):
    """Records of the trips with a number or line."""
    keys = client.zrangebyscore(prefix + value.lower(), now, "+inf")
    return read_trips(client, [k.decode() for k in keys])
