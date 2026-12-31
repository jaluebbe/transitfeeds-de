"""Place each observed platform (station + platform name) on an OSM track.

Usage:
  python tracks/assign_platforms.py OSM_JSON OBSERVED_JSON OUT_JSON [--railway subway] [--weak-track-ref]

Stations whose equally named platforms share their coordinates (one station under two
IDs) are placed together. Primary rule: tracks running along an OSM platform
(railway=platform) are the candidates, per physical track the platform nearest to the
station; each observed platform gets the candidate its observed tracks run closest to
(one platform per track, best total). If every platform of a station has its own
candidate whose railway:track_ref equals the platform number, those refs decide
(observed tracks can be drawn on the wrong track); otherwise a matching ref only helps.
--weak-track-ref: a matching ref only helps, for regions where track_ref is not the
platform number. The stop point is the platform centre projected onto that track.
Fallback (no OSM platform, or observed tracks far off): the OSM track most observed
tracks run on next to the observed platform coordinate; if that track runs along a
platform of the station, its stop point is the platform centre as well.
"""

import argparse
import collections
import itertools
import json
import math
from pathlib import Path

from geo import OsmExtract, load_observed
from shapely.geometry import LineString, MultiLineString, Point, Polygon
from shapely.ops import linemerge
from shapely.strtree import STRtree

STATION_RADIUS_M = 150.0
ALONG_PLATFORM_M = 7.0
MIN_ALONG_M = 20.0
GTI_WINDOW_M = 120.0
NO_GTI_COST = 50.0
TRACK_REF_BONUS = 1.5
TRACK_REF_RULE_BONUS = 1000.0
FALLBACK_DIST_M = 5.0
ON_TRACK_M = 3.0
NEAR_PLATFORM_M = 30.0
SAME_PLACE_M = 2.0


def lateral(p, line):
    """Distance of p to the infinite line through the nearest segment of line."""
    c = list(line.coords)
    _, a, b = min((LineString([a, b]).distance(p), a, b) for a, b in itertools.pairwise(c))
    dx, dy = b[0] - a[0], b[1] - a[1]
    return abs((p.x - a[0]) * dy - (p.y - a[1]) * dx) / (math.hypot(dx, dy) or 1)


def chains(osm, tracks, railway):
    """Index of the physical track each way belongs to: ways joined end to end
    without a switch or a third way at the joint."""
    use = collections.Counter(n for w in osm.tracks(railway) for n in set(w["nodes"]))
    parent = list(range(len(tracks)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    by_end = collections.defaultdict(list)
    for i, w in enumerate(tracks):
        for n in (w["nodes"][0], w["nodes"][-1]):
            by_end[n].append(i)
    for n, idx in by_end.items():
        switch = osm.nodes[n].get("tags", {}).get("railway") == "switch"
        if len(idx) == 2 and use[n] == 2 and not switch:
            parent[find(idx[0])] = find(idx[1])
    return [find(i) for i in range(len(tracks))]


PLATFORM_MODES = ("subway", "train", "light_rail", "tram")


def serves(tags, railway):
    """False for a platform tagged for other modes only (e.g. a main line platform
    above an underground station)."""
    modes = [m for m in PLATFORM_MODES if tags.get(m) == "yes"]
    return not modes or railway in modes


def station_groups(platforms):
    """Station -> representative; stations whose shared platform names all lie at the
    same place (within SAME_PLACE_M) are one station."""
    stations = sorted(platforms)
    parent = {s: s for s in stations}

    def find(s):
        while parent[s] != s:
            s = parent[s]
        return s

    for a, b in itertools.combinations(stations, 2):
        shared = set(platforms[a]) & set(platforms[b])
        if shared and all(platforms[a][n].distance(platforms[b][n]) <= SAME_PLACE_M for n in shared):
            parent[find(b)] = find(a)
    return {s: find(s) for s in stations}


class Assigner:
    def __init__(self, osm: OsmExtract, observed: dict, railway: str, strong_track_ref: bool = True):
        self.osm, self.proj = osm, osm.proj
        self.strong_track_ref = strong_track_ref
        all_tracks = osm.tracks(railway)
        self.tracks = [w for w in all_tracks if w.get("tags", {}).get("service") in (None, "siding")]
        self.lines = [osm.line(w) for w in self.tracks]
        self.tree = STRtree(self.lines)
        self.chain = chains(osm, self.tracks, railway)
        self.fallback_tracks = [w for w in all_tracks if w.get("tags", {}).get("service") != "yard"]
        self.fallback_lines = [osm.line(w) for w in self.fallback_tracks]
        self.fallback_tree = STRtree(self.fallback_lines)
        self.platform_geoms = []
        for w in osm.ways:
            tags = w.get("tags", {})
            if tags.get("railway") == "platform" and len(w["nodes"]) >= 3 and serves(tags, railway):
                pts = [self.proj.xy(lon, lat) for lon, lat in osm.coords(w)]
                closed = w["nodes"][0] == w["nodes"][-1] and len(pts) >= 4
                self.platform_geoms.append(Polygon(pts) if closed else LineString(pts))
        self.chain_ways = collections.defaultdict(list)
        for i, c in enumerate(self.chain):
            self.chain_ways[c].append(i)
        self._chain_geom = {}
        own = collections.defaultdict(dict)
        for p in observed["platforms"]:
            if p.get("lon") is not None:
                own[p["station_id"]][p["name"]] = Point(self.proj.xy(p["lon"], p["lat"]))
        self.group = station_groups(own)
        self.members = collections.defaultdict(list)
        self.platforms = collections.defaultdict(dict)
        for station, pts in sorted(own.items()):
            g = self.group[station]
            self.members[g].append((station, sorted(pts)))
            for name, pt in pts.items():
                self.platforms[g].setdefault(name, pt)
        self.observed = collections.defaultdict(list)
        for r in observed["segment_tracks"]:
            t = r["track"]
            if len(t) < 6:
                continue
            line = self.proj.line(t[1:-1])
            for station, platform in (
                (r["from_station_id"], r["from_platform"]),
                (r["to_station_id"], r["to_platform"]),
            ):
                if platform:
                    self.observed[(self.group.get(station, station), platform)].append(line)

    def chain_geom(self, c):
        """The physical track as one line (or its pieces)."""
        if c not in self._chain_geom:
            merged = linemerge(MultiLineString([self.lines[i] for i in self.chain_ways[c]]))
            self._chain_geom[c] = list(merged.geoms) if hasattr(merged, "geoms") else [merged]
        return self._chain_geom[c]

    def on_chain(self, c, point):
        """(way index, stop point): point projected onto the physical track c."""
        part = min(self.chain_geom(c), key=lambda g: g.distance(point))
        stop = part.interpolate(part.project(point))
        i = min(self.chain_ways[c], key=lambda j: self.lines[j].distance(stop))
        return i, stop

    def candidates(self, station):
        """Track index -> stop point, for one track per physical track along a platform;
        of several platforms along it (e.g. a main line platform above) the one nearest
        to the station."""
        pts = list(self.platforms[station].values())
        centre = Point(sum(p.x for p in pts) / len(pts), sum(p.y for p in pts) / len(pts))
        best = {}
        for geom in self.platform_geoms:
            dist = geom.distance(centre)
            if dist > STATION_RADIUS_M:
                continue
            zone = geom.buffer(ALONG_PLATFORM_M)
            for i in self.tree.query(zone):
                if self.lines[i].intersection(zone).length < MIN_ALONG_M:
                    continue
                key = self.chain[i]
                if key not in best or dist < best[key][0]:
                    best[key] = (dist, geom)
        out = {}
        for key, (_, geom) in best.items():
            i, stop = self.on_chain(key, geom.centroid)
            out[i] = stop
        return out

    def observed_cost(self, station, platform, i, stop):
        """Median over observed tracks of their mean lateral offset to track i near the stop."""
        vals = []
        for line in self.observed.get((station, platform), []):
            near = [Point(c) for c in line.coords if Point(c).distance(stop) < GTI_WINDOW_M]
            if near:
                vals.append(sum(lateral(q, self.lines[i]) for q in near) / len(near))
        return sorted(vals)[len(vals) // 2] if vals else None

    def by_platforms(self, station):
        names = sorted(self.platforms[station])
        cand = self.candidates(station)
        if not cand:
            return {}
        refs = {i: self.tracks[i].get("tags", {}).get("railway:track_ref") for i in cand}
        matching = {pl: {i for i in cand if refs[i] and refs[i] == pl.replace("Gleis ", "")} for pl in names}
        ruled = self.strong_track_ref and all(matching.values()) and len(set().union(*matching.values())) >= len(names)
        cost, dist = {}, {}
        for pl in names:
            for i, stop in cand.items():
                d = self.observed_cost(station, pl, i, stop)
                bonus = (TRACK_REF_RULE_BONUS if ruled else TRACK_REF_BONUS) if i in matching[pl] else 0.0
                dist[(pl, i)] = d
                cost[(pl, i)] = (NO_GTI_COST if d is None else d) - bonus
        k = min(len(names), len(cand))
        best = None
        for subset in itertools.combinations(names, k):
            for perm in itertools.permutations(cand, k):
                total = sum(cost[(pl, i)] for pl, i in zip(subset, perm))
                if best is None or total < best[0]:
                    best = (total, dict(zip(subset, perm)))
        return {pl: (i, cand[i], dist[(pl, i)], ruled) for pl, i in best[1].items()}

    def votes(self, station, platform):
        """Fallback track index -> number of observed tracks running on it at the platform."""
        pf = self.platforms[station][platform]
        out = collections.Counter()
        for line in self.observed.get((station, platform), []):
            p = line.interpolate(line.project(pf))
            if p.distance(pf) > NEAR_PLATFORM_M:
                continue
            near = [(self.fallback_lines[i].distance(p), i) for i in self.fallback_tree.query(p.buffer(ON_TRACK_M))]
            if near and min(near)[0] <= ON_TRACK_M:
                out[min(near)[1]] += 1
        return out

    def by_votes(self, station):
        """Fallback for all platforms of a station; a platform whose favourite is
        more clearly another platform's takes its second choice."""
        votes = {pl: self.votes(station, pl) for pl in self.platforms[station]}
        out = {}
        for pl, v in votes.items():
            if not v:
                continue
            ranked = v.most_common()
            i, n = ranked[0]
            share = n / sum(v.values())
            stronger = any(
                o != pl and ov and ov.most_common(1)[0][0] == i and ov.most_common(1)[0][1] / sum(ov.values()) > share
                for o, ov in votes.items()
            )
            if stronger and len(ranked) > 1:
                i = ranked[1][0]
            line = self.fallback_lines[i]
            out[pl] = (i, line.interpolate(line.project(self.platforms[station][pl])))
        return out

    def place(self, group):
        """Platform name -> row fields (way, method, stop point) or None."""
        primary = self.by_platforms(group)
        cand_by_chain = {self.chain[i]: (i, stop) for i, stop in self.candidates(group).items()}
        index = {w["id"]: j for j, w in enumerate(self.tracks)}
        fallback, out = None, {}
        for pl in sorted(self.platforms[group]):
            hit = primary.get(pl)
            # observed tracks that do not reach the candidate do not confirm it
            unconfirmed = hit and hit[2] is None and self.observed.get((group, pl))
            if hit and hit[3]:
                i, stop, d, _ = hit
                way, method = self.tracks[i], "track_ref"
            elif hit and not unconfirmed and (hit[2] is None or hit[2] <= FALLBACK_DIST_M):
                i, stop, d, _ = hit
                way, method = self.tracks[i], "platform"
            else:
                fallback = fallback if fallback is not None else self.by_votes(group)
                if pl not in fallback:
                    out[pl] = None
                    continue
                i, stop = fallback[pl]
                way, method, d = self.fallback_tracks[i], "observed", None
                # same stop point rule as the other platforms of the station
                j = index.get(way["id"])
                if j is not None and self.chain[j] in cand_by_chain:
                    k, stop = cand_by_chain[self.chain[j]]
                    way = self.tracks[k]
            lon, lat = self.proj.lonlat(stop.x, stop.y)
            out[pl] = {
                "way": way["id"],
                "method": method,
                "track_ref": way.get("tags", {}).get("railway:track_ref"),
                "observed_offset_m": None if d is None else round(d, 1),
                "lon": round(lon, 7),
                "lat": round(lat, 7),
            }
        return out

    def run(self):
        result = []
        for group in sorted(self.members):
            placed = self.place(group)
            for station, names in self.members[group]:
                for pl in names:
                    result.append({"station_id": station, "platform": pl, "way": None, **(placed.get(pl) or {})})
        return result


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("osm", type=Path)
    ap.add_argument("observed", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--railway", default="subway")
    ap.add_argument("--weak-track-ref", action="store_true")
    a = ap.parse_args(argv)
    result = Assigner(OsmExtract(a.osm), load_observed(a.observed), a.railway, not a.weak_track_ref).run()
    a.out.write_text(json.dumps(result, indent=1), encoding="utf-8")
    placed = collections.Counter(r.get("method") for r in result)
    print(
        f"{placed['platform']} on OSM platforms, {placed['track_ref']} by track_ref, "
        f"{placed['observed']} by observed tracks, {placed[None]} unplaced"
    )


if __name__ == "__main__":
    main()
