"""Shortest track path between two placed platforms on the OSM network, as a check for pfaedle.

A train cannot reverse between two stops: at every node the path may turn by at most
MAX_TURN_DEG degrees. Running against railway:preferred_direction is allowed at extra cost.
A path may also start or end on another track within ALT_RADIUS_M of the placed platform,
at ALT_PENALTY_M extra: then the platform is probably placed on the wrong track.
"""

import collections
import heapq
import itertools
import math

MAX_TURN_DEG = 50.0
MERGE_M = 1.0
AGAINST_FACTOR = 0.5
SNAP_M = 50.0
ALT_RADIUS_M = 20.0
ALT_PENALTY_M = 100.0
SKIP_SERVICE = {"yard", "spur"}


class Network:
    def __init__(self, osm, railway: str):
        self.proj = osm.proj
        self.xy = {n: self.proj.xy(e["lon"], e["lat"]) for n, e in osm.nodes.items()}
        ways = {}
        for w in osm.tracks(railway):
            t = w.get("tags", {})
            if t.get("service") not in SKIP_SERVICE:
                ways[w["id"]] = ([n for n in w["nodes"] if n in self.xy], t.get("railway:preferred_direction"))
        # nodes joined by very short edges are merged: their angle is noise
        self.parent = {}
        for ns, _ in ways.values():
            for a, b in itertools.pairwise(ns):
                if self.dist(a, b) < MERGE_M:
                    ra, rb = self.find(a), self.find(b)
                    if ra != rb:
                        self.parent[rb] = ra
        self.adj = collections.defaultdict(dict)
        self.segs = collections.defaultdict(set)  # way id -> {(a, b, preferred_direction)}
        for wid, (ns, pd) in ways.items():
            ns = [self.find(n) for n in ns]
            for a, b in itertools.pairwise(ns):
                if a != b:
                    self.link(a, b, pd, wid)
        self.next_id = -1

    def find(self, n):
        while n in self.parent:
            n = self.parent[n]
        return n

    def dist(self, a, b):
        return math.dist(self.xy[a], self.xy[b])

    def link(self, a, b, pd, wid):
        length = self.dist(a, b)
        self.adj[a][b] = (length, pd == "backward")
        self.adj[b][a] = (length, pd == "forward")
        self.segs[wid].add((a, b, pd))

    def insert(self, wid, lon, lat):
        """Node on way wid nearest (lon, lat), splitting a segment if needed; None if not near."""
        p = self.proj.xy(lon, lat)
        best = None
        for a, b, pd in self.segs.get(wid, ()):
            (x1, y1), (x2, y2) = self.xy[a], self.xy[b]
            dx, dy = x2 - x1, y2 - y1
            t = max(0.0, min(1.0, ((p[0] - x1) * dx + (p[1] - y1) * dy) / ((dx * dx + dy * dy) or 1.0)))
            q = (x1 + t * dx, y1 + t * dy)
            d = math.dist(q, p)
            if best is None or d < best[0]:
                best = (d, a, b, pd, t, q)
        if best is None or best[0] > SNAP_M:
            return None
        _, a, b, pd, t, q = best
        seg_len = self.dist(a, b)
        if seg_len * t < MERGE_M:
            return a
        if seg_len * (1 - t) < MERGE_M:
            return b
        n = self.next_id
        self.next_id -= 1
        self.xy[n] = q
        del self.adj[a][b], self.adj[b][a]
        self.segs[wid].discard((a, b, pd))
        self.link(a, n, pd, wid)
        self.link(n, b, pd, wid)
        return n

    def near_ways(self, lon, lat, radius):
        """way id -> distance for ways within radius of (lon, lat)."""
        p = self.proj.xy(lon, lat)
        out = {}
        for wid, segs in self.segs.items():
            for a, b, _ in segs:
                (x1, y1), (x2, y2) = self.xy[a], self.xy[b]
                dx, dy = x2 - x1, y2 - y1
                t = max(0.0, min(1.0, ((p[0] - x1) * dx + (p[1] - y1) * dy) / ((dx * dx + dy * dy) or 1.0)))
                d = math.dist((x1 + t * dx, y1 + t * dy), p)
                if d <= radius and d < out.get(wid, math.inf):
                    out[wid] = d
        return out

    def turn(self, u, v, w):
        (x1, y1), (x2, y2), (x3, y3) = self.xy[u], self.xy[v], self.xy[w]
        a1, a2 = math.atan2(y2 - y1, x2 - x1), math.atan2(y3 - y2, x3 - x2)
        return abs((math.degrees(a2 - a1) + 180) % 360 - 180)

    def route(self, sources, targets, limit_m):
        """Cheapest path without reversal from a source to a target node, or None.
        sources, targets: {node: extra cost}. Returns ([node, ...], length_m)."""
        pq = [
            (pen + length * (1 + AGAINST_FACTOR * ag), length, s, v, None)
            for s, pen in sources.items()
            for v, (length, ag) in self.adj[s].items()
        ]
        heapq.heapify(pq)
        done, prev, found = set(), {}, None
        while pq:
            cost, length, u, v, p = heapq.heappop(pq)
            if cost > limit_m or (found and cost >= found[0]):
                break
            if (u, v) in done:
                continue
            done.add((u, v))
            prev[(u, v)] = p
            if v in targets and (found is None or cost + targets[v] < found[0]):
                found = (cost + targets[v], (u, v), length)
            for w, (l2, ag) in self.adj[v].items():
                if w != u and (v, w) not in done and self.turn(u, v, w) <= MAX_TURN_DEG:
                    heapq.heappush(pq, (cost + l2 * (1 + AGAINST_FACTOR * ag), length + l2, v, w, (u, v)))
        if not found:
            return None
        edge, nodes = found[1], [found[1][1]]
        while edge:
            nodes.append(edge[0])
            edge = prev[edge]
        return nodes[::-1], found[2]


class Router:
    """Paths between the platforms of an assignment."""

    def __init__(self, osm, assign, railway: str, limit_factor=3.0, limit_extra_m=3000.0):
        self.net = Network(osm, railway)
        self.limit = (limit_factor, limit_extra_m)
        self.ends, self.points = {}, {}
        placed = [r for r in assign if r.get("way")]
        for r in placed:
            n = self.net.insert(r["way"], r["lon"], r["lat"])
            if n is not None:
                key = (r["station_id"], r["platform"])
                self.points[key] = self.net.proj.xy(r["lon"], r["lat"])
                self.ends[key] = {n: 0.0}
        for r in placed:
            cand = self.ends.get((r["station_id"], r["platform"]))
            if cand is None:
                continue
            for wid in self.net.near_ways(r["lon"], r["lat"], ALT_RADIUS_M):
                if wid != r["way"]:
                    m = self.net.insert(wid, r["lon"], r["lat"])
                    if m is not None and m not in cand:
                        cand[m] = ALT_PENALTY_M

    def path(self, a, b):
        """(coords [(lon, lat), ...], moved ends ["start", "end"]) from platform a to b, or None."""
        if a not in self.ends or b not in self.ends:
            return None
        straight = math.dist(self.points[a], self.points[b])
        res = self.net.route(self.ends[a], self.ends[b], self.limit[0] * straight + self.limit[1])
        if not res or len(res[0]) < 2:
            return None
        nodes = res[0]
        moved = [e for e, n, k in (("start", nodes[0], a), ("end", nodes[-1], b)) if self.ends[k][n] > 0]
        return [self.net.proj.lonlat(*self.net.xy[n]) for n in nodes], moved
