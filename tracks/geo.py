"""Shared helpers for the track build: OSM extract access and a local metric projection."""

import json
import math
from pathlib import Path

from shapely.geometry import LineString


class Projection:
    """Equirectangular projection around a reference latitude, in metres."""

    def __init__(self, lat0: float):
        self.kx = 111320 * math.cos(math.radians(lat0))
        self.ky = 110540

    def xy(self, lon, lat):
        return (float(lon) * self.kx, float(lat) * self.ky)

    def lonlat(self, x, y):
        return (x / self.kx, y / self.ky)

    def line(self, coords):
        return LineString([self.xy(lon, lat) for lon, lat in coords])


class OsmExtract:
    """Overpass JSON (out body with nodes) of tracks and platforms."""

    def __init__(self, path: Path):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.osm_base = data.get("osm3s", {}).get("timestamp_osm_base")
        self.elements = data["elements"]
        self.nodes = {e["id"]: e for e in self.elements if e["type"] == "node"}
        self.ways = [e for e in self.elements if e["type"] == "way"]
        lats = [n["lat"] for n in self.nodes.values()]
        self.proj = Projection(sum(lats) / len(lats) if lats else 0.0)

    def tracks(self, railway: str):
        return [w for w in self.ways if w.get("tags", {}).get("railway") == railway]

    def coords(self, way):
        return [(self.nodes[n]["lon"], self.nodes[n]["lat"]) for n in way["nodes"]]

    def line(self, way):
        return self.proj.line(self.coords(way))


def platform_name(name: str) -> str:
    """GTI names a platform "Gleis 1", at a few stations also just "1"."""
    return f"Gleis {name}" if name and name.isdigit() else name


def load_observed(path: Path):
    """Observed platform pairs: {"segment_tracks": [...], "platforms": [...], "segments": [...]},
    platform names unified, one platform entry per name (the most recently seen)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for r in data["segment_tracks"]:
        if isinstance(r.get("track"), str):
            r["track"] = json.loads(r["track"])
        r["from_platform"], r["to_platform"] = platform_name(r["from_platform"]), platform_name(r["to_platform"])
    platforms = {}
    for p in sorted(data["platforms"], key=lambda p: p.get("last_seen_at") or ""):
        p["name"] = platform_name(p["name"])
        platforms[(p["station_id"], p["name"])] = p
    data["platforms"] = list(platforms.values())
    return data


def stop_id(station: str, platform: str) -> str:
    return f"{station}_{platform.replace('Gleis ', '')}"


def turn_angles(points):
    """Direction changes in degrees between consecutive segments of at least 0.5 m."""
    out = []
    for a, b, c in zip(points, points[1:], points[2:]):
        v1, v2 = (b[0] - a[0], b[1] - a[1]), (c[0] - b[0], c[1] - b[1])
        n1, n2 = math.hypot(*v1), math.hypot(*v2)
        if n1 < 0.5 or n2 < 0.5:
            continue
        cos = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
        out.append(math.degrees(math.acos(cos)))
    return out
