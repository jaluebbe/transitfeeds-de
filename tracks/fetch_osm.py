"""Download the OSM tracks of a region (and the platforms along them) from Overpass.

Usage:
  python tracks/fetch_osm.py OUT_JSON [--region regions/hamburg.json]

Region file: {"tracks": {"bbox": [south, west, north, east], "railway": "subway"}}.
Tries the Overpass servers in turn (OVERPASS_URL first, if set) and retries busy ones.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

import requests

SERVERS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
RETRY_STATUS = {429, 502, 503, 504}
TRIES_PER_SERVER = 3
USER_AGENT = "transitfeeds-de (https://github.com/jaluebbe/transitfeeds-de)"
PLATFORM_DISTANCE_M = 30


def query(bbox, railway):
    box = ",".join(str(v) for v in bbox)
    return (
        "[out:json][timeout:300];"
        f'way["railway"="{railway}"]({box})->.t;'
        f'way["railway"="platform"](around.t:{PLATFORM_DISTANCE_M})->.p;'
        "(.t;.p;);(._;>;);out body;"
    )


def fetch(q, servers, session=None, sleep=time.sleep):
    session = session or requests.Session()
    last = None
    for url in servers:
        for attempt in range(TRIES_PER_SERVER):
            try:
                r = session.post(url, data={"data": q}, headers={"User-Agent": USER_AGENT}, timeout=360)
            except requests.RequestException as e:
                last = f"{url}: {e}"
                break
            if r.status_code == 200:
                return r.json()
            last = f"{url}: HTTP {r.status_code}"
            if r.status_code not in RETRY_STATUS:
                break
            sleep(10 * (attempt + 1))
        print(f"giving up on {last}", file=sys.stderr)
    raise RuntimeError(f"no Overpass server answered ({last})")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("out", type=Path)
    ap.add_argument("--region", type=Path, default=Path("regions/hamburg.json"))
    a = ap.parse_args(argv)
    cfg = json.loads(a.region.read_text(encoding="utf-8"))["tracks"]
    servers = ([os.environ["OVERPASS_URL"]] if os.environ.get("OVERPASS_URL") else []) + SERVERS
    data = fetch(query(cfg["bbox"], cfg.get("railway", "subway")), servers)
    ways = sum(1 for e in data["elements"] if e["type"] == "way")
    if not ways:
        raise RuntimeError("Overpass returned no ways")
    a.out.write_text(json.dumps(data), encoding="utf-8")
    print(f"{ways} ways, OSM base {data.get('osm3s', {}).get('timestamp_osm_base')}")


if __name__ == "__main__":
    main()
