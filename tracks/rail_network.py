"""Ways of trains between two stops on the railway lines of OpenStreetMap.

  rail_network.py build germany-latest.osm.pbf network.sqlite
  rail_network.py route network.sqlite pairs.json routes.sqlite

build keeps the tracks (rail, light_rail, narrow_gauge) and joins them to edges
between switches. route looks for the fastest way for each pair of stops and kind
of train (train_trips.py pairs) and stores its line; pairs already stored are
skipped. Trains do not reverse between two stops, except where there is no other
way. It is not known which track was used, so the line may be on a parallel one.

Both commands print sizes and times. Needs osmium for build (pip install osmium).
The result is OpenStreetMap data (ODbL): credit "© OpenStreetMap contributors".
"""

import argparse
import array
import heapq
import itertools
import json
import math
import resource
import sqlite3
import time
from collections import Counter, defaultdict

RAILWAYS = ("rail", "light_rail", "narrow_gauge")
SIDE_TRACKS = ("yard", "spur", "siding", "crossover")
# Top speed in km/h: nothing is gained from tracks for faster trains.
TOP_SPEED = {"long": 300, "regional": 160, "city": 140}
MAIN_SPEED = 100
SIDE_SPEED = 40
WRONG_WAY = 1.5
MAX_TURN = 60
STATION_M = 400
# Distance between the stop and the track counts like this many seconds per metre.
SNAP_S_PER_M = 0.5
MAX_DETOUR_S = 4 * 3600
SIMPLIFY_M = 8
CELL = 0.01
KY = 110540.0


def memory_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


def metres(a, b):
    kx = 111320 * math.cos(math.radians((a[1] + b[1]) / 2))
    return math.hypot((a[0] - b[0]) * kx, (a[1] - b[1]) * KY)


def bearing(a, b):
    kx = math.cos(math.radians(a[1]))
    return math.degrees(math.atan2((b[0] - a[0]) * kx, b[1] - a[1]))


def turn(a, b):
    return abs((a - b + 180) % 360 - 180)


def pack(points):
    return array.array(
        "i", [round(v * 1e6) for point in points for v in point]
    ).tobytes()


def unpack(blob):
    values = array.array("i")
    values.frombytes(blob)
    return [(x / 1e6, y / 1e6) for x, y in zip(values[::2], values[1::2])]


def speed(tags):
    try:
        limit = int(tags.get("maxspeed", "").split(";")[0].split()[0])
    except (ValueError, IndexError):
        limit = 0
    side = tags.get("service") in SIDE_TRACKS
    return min(limit or 999, SIDE_SPEED if side else limit or MAIN_SPEED)


def read_osm(path):
    """Ways [(nodes, speed, direction)], positions {node: (lon, lat)}, crossings."""
    import osmium

    ways = []
    wanted = osmium.FileProcessor(path, osmium.osm.WAY).with_filter(
        osmium.filter.KeyFilter("railway")
    )
    for way in wanted:
        tags = dict(way.tags)
        if tags["railway"] not in RAILWAYS or len(way.nodes) < 2:
            continue
        preferred = {"forward": 1, "backward": -1}
        direction = preferred.get(tags.get("railway:preferred_direction"), 0)
        ways.append(([n.ref for n in way.nodes], speed(tags), direction))
    needed = {n for nodes, _, _ in ways for n in nodes}
    positions, crossings = {}, set()
    nodes = osmium.FileProcessor(path, osmium.osm.NODE).with_filter(
        osmium.filter.IdFilter(needed)
    )
    for node in nodes:
        positions[node.id] = (node.lon, node.lat)
        if node.tags.get("railway") == "railway_crossing":
            crossings.add(node.id)
    return ways, positions, crossings


def join_edges(ways, positions):
    """Edges [(from, to, speed, direction, points)] between switches and track ends."""
    uses = Counter()
    for nodes, _, _ in ways:
        uses.update(nodes[1:-1])
        uses.update(nodes[1:-1])
        uses.update((nodes[0], nodes[-1]))
    pieces = []
    for nodes, limit, direction in ways:
        nodes = [n for n in nodes if n in positions]
        start = 0
        for i in range(1, len(nodes)):
            if i == len(nodes) - 1 or uses[nodes[i]] != 2:
                pieces.append((nodes[start : i + 1], limit, direction))
                start = i
    ends = defaultdict(list)
    for index, (nodes, _, _) in enumerate(pieces):
        ends[nodes[0]].append(index)
        ends[nodes[-1]].append(index)
    done = set()
    edges = []

    def extend(nodes, index):
        """Follow equal pieces beyond the last node."""
        _, limit, direction = pieces[index]
        while len(ends[nodes[-1]]) == 2 and nodes[0] != nodes[-1]:
            other = next((i for i in ends[nodes[-1]] if i not in done), None)
            if other is None:
                break
            more, more_limit, more_direction = pieces[other]
            if more[0] != nodes[-1]:
                more, more_direction = more[::-1], -more_direction
            if (more_limit, more_direction) != (limit, direction):
                break
            done.add(other)
            nodes = nodes + more[1:]
        return nodes

    for index, (nodes, limit, direction) in enumerate(pieces):
        if index in done:
            continue
        done.add(index)
        nodes = extend(nodes, index)
        pieces[index] = (nodes[::-1], limit, -direction)
        nodes = extend(nodes[::-1], index)
        points = [positions[n] for n in nodes]
        edges.append((nodes[0], nodes[-1], limit, -direction, points))
    return edges


def build(source, target):
    started = time.time()
    ways, positions, crossings = read_osm(source)
    print(
        f"read: {len(ways)} ways, {len(positions)} nodes,"
        f" {time.time() - started:.0f} s, {memory_mb()} MB"
    )
    edges = join_edges(ways, positions)
    with sqlite3.connect(target) as db:
        db.executescript("""
            DROP TABLE IF EXISTS edges; DROP TABLE IF EXISTS crossings;
            CREATE TABLE edges (a INTEGER, b INTEGER, speed INTEGER,
                direction INTEGER, points BLOB);
            CREATE TABLE crossings (node INTEGER);
            """)
        db.executemany(
            "INSERT INTO edges VALUES (?,?,?,?,?)",
            ((a, b, v, d, pack(p)) for a, b, v, d, p in edges),
        )
        db.executemany(
            "INSERT INTO crossings VALUES (?)", ((n,) for n in crossings)
        )
    length = sum(
        metres(p, q) for *_, pts in edges for p, q in zip(pts, pts[1:])
    )
    print(
        f"network: {len(edges)} edges, {length / 1000:.0f} km of track,"
        f" {time.time() - started:.0f} s, {memory_mb()} MB"
    )


def cell(lon, lat):
    return int(lon // CELL), int(lat // CELL)


class Network:
    def __init__(self, path):
        self.edges = []
        self.at = defaultdict(list)
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            self.crossings = {
                n for (n,) in db.execute("SELECT * FROM crossings")
            }
            for a, b, limit, direction, blob in db.execute(
                "SELECT * FROM edges"
            ):
                points = unpack(blob)
                length = sum(metres(p, q) for p, q in zip(points, points[1:]))
                index = len(self.edges)
                self.edges.append((a, b, limit, direction, points, length))
                self.at[a].append((index, True))
                self.at[b].append((index, False))
        self.cells = {}

    def index_near(self, places):
        """Remember the parts of the edges near the places."""
        wanted = set()
        for lon, lat in places:
            x, y = cell(lon, lat)
            wanted |= {(x + i, y + j) for i in (-1, 0, 1) for j in (-1, 0, 1)}
        self.cells = defaultdict(set)
        for index, (*_, points, _) in enumerate(self.edges):
            for i, (p, q) in enumerate(zip(points, points[1:])):
                steps = int(max(abs(p[0] - q[0]), abs(p[1] - q[1])) / CELL) + 1
                for k in range(steps + 1):
                    share = k / steps
                    c = cell(
                        p[0] + (q[0] - p[0]) * share,
                        p[1] + (q[1] - p[1]) * share,
                    )
                    if c in wanted:
                        self.cells[c].add((index, i))

    def tracks_at(self, place):
        """{edge: (distance, metres along the edge, point, part)} near a stop."""
        x, y = cell(*place)
        kx = 111320 * math.cos(math.radians(place[1]))
        found = {}
        for c in ((x + i, y + j) for i in (-1, 0, 1) for j in (-1, 0, 1)):
            for index, i in self.cells.get(c, ()):
                points = self.edges[index][4]
                p, q = points[i], points[i + 1]
                px, py = (p[0] - place[0]) * kx, (p[1] - place[1]) * KY
                dx, dy = (q[0] - p[0]) * kx, (q[1] - p[1]) * KY
                size = dx * dx + dy * dy
                share = (
                    min(1, max(0, -(px * dx + py * dy) / size)) if size else 0
                )
                distance = math.hypot(px + dx * share, py + dy * share)
                if (
                    distance <= STATION_M
                    and distance < found.get(index, (1e9,))[0]
                ):
                    point = (
                        p[0] + (q[0] - p[0]) * share,
                        p[1] + (q[1] - p[1]) * share,
                    )
                    found[index] = (distance, share, point, i)
        result = {}
        for index, (distance, _, point, i) in found.items():
            points = self.edges[index][4]
            along = sum(
                metres(p, q) for p, q in zip(points[:i], points[1 : i + 1])
            )
            result[index] = (
                distance,
                along + metres(points[i], point),
                point,
                i,
            )
        return result

    def seconds(self, index, forward, length, top):
        """Time for a part of an edge."""
        _, _, limit, direction, *_ = self.edges[index]
        factor = WRONG_WAY if direction == (-1 if forward else 1) else 1
        return length / (min(limit, top) / 3.6) * factor

    def leaving(self, index, forward):
        """Bearing at the end of an edge."""
        points = self.edges[index][4]
        return (
            bearing(points[-2], points[-1])
            if forward
            else bearing(points[1], points[0])
        )

    def entering(self, index, forward):
        points = self.edges[index][4]
        return (
            bearing(points[0], points[1])
            if forward
            else bearing(points[-1], points[-2])
        )

    def following(self, index, forward, reverse):
        a, b, *_ = self.edges[index]
        node = b if forward else a
        direction = self.leaving(index, forward)
        options = []
        for other, other_forward in self.at[node]:
            if other == index and other_forward != forward:
                if reverse:
                    options.append((180, other, other_forward))
                continue
            angle = turn(direction, self.entering(other, other_forward))
            if angle <= MAX_TURN or reverse:
                options.append((angle, other, other_forward))
        if node in self.crossings and options:
            options = [min(options)]
        return options

    def route(self, start, goal, kind, reverse=False):
        """(points, metres, seconds) of the fastest way, None if there is none."""
        top = TOP_SPEED[kind]
        goals = self.tracks_at(goal)
        best = {}
        previous = {}
        queue = []
        number = itertools.count()
        limit = MAX_DETOUR_S

        def estimate(point):
            return metres(point, goal) / (top / 3.6)

        def push(cost, state, before):
            if cost < best.get(state, math.inf) and cost < limit:
                best[state] = cost
                previous[state] = before
                index, forward = state[:2]
                end = self.edges[index][4][-1 if forward else 0]
                heapq.heappush(
                    queue, (cost + estimate(end), next(number), cost, state)
                )

        def finish(cost, state, entered):
            """Arrive on the edge of the state, entered at some metres along it."""
            index, forward = state[:2]
            if index not in goals:
                return
            distance, along, *_ = goals[index]
            length = self.edges[index][5]
            covered = along if forward else length - along
            if covered >= entered:
                total = (
                    cost
                    + self.seconds(index, forward, covered - entered, top)
                    + distance * SNAP_S_PER_M
                )
                final = ("goal", index, forward)
                if total < best.get(final, math.inf):
                    best[final] = total
                    previous[final] = state
                    heapq.heappush(queue, (total, next(number), total, final))

        starts = self.tracks_at(start)
        for index, (distance, along, *_) in starts.items():
            length = self.edges[index][5]
            for forward in (True, False):
                covered = along if forward else length - along
                cost = distance * SNAP_S_PER_M
                finish(cost, (index, forward, "start"), covered)
                rest = self.seconds(index, forward, length - covered, top)
                push(cost + rest, (index, forward, "start"), None)
        while queue:
            *_, cost, state = heapq.heappop(queue)
            if state[0] == "goal":
                return self.trace(previous, state, starts, goals, cost)
            if cost > best[state]:
                continue
            index, forward = state[:2]
            for angle, other, other_forward in self.following(
                index, forward, reverse
            ):
                penalty = 300 if angle > MAX_TURN else 0
                following = (other, other_forward)
                finish(cost + penalty, state_of(other, other_forward, state), 0)
                length = self.edges[other][5]
                duration = self.seconds(other, other_forward, length, top)
                push(cost + penalty + duration, following, state)
        return None

    def trace(self, previous, final, starts, goals, cost):
        _, last, last_forward = final
        states = []
        state = previous[final]
        if state[2:3] == ("via",):
            states.append((last, last_forward))
            state = state[3]
        while state:
            states.append(state)
            state = previous[state]
        states.reverse()
        points = []
        for number, state in enumerate(states):
            index, forward = state[:2]
            part = self.edges[index][4]
            first, end = 0, len(part)
            head, tail = [], []
            if number == 0:
                _, _, point, i = starts[index]
                head = [point]
                first, end = (i + 1, end) if forward else (first, i + 1)
            if number == len(states) - 1:
                _, _, point, i = goals[index]
                tail = [point]
                first, end = (
                    (first, min(end, i + 1))
                    if forward
                    else (
                        max(first, i + 1),
                        end,
                    )
                )
            body = part[first:end]
            points += head + (body if forward else body[::-1]) + tail
        points = [
            p for i, p in enumerate(points) if not i or p != points[i - 1]
        ]
        length = sum(metres(p, q) for p, q in zip(points, points[1:]))
        return points, length, cost


def state_of(index, forward, before):
    """State for an arrival on the edge after `before`."""
    return index, forward, "via", before


def simplify(points, tolerance=SIMPLIFY_M):
    """Douglas-Peucker."""
    if len(points) < 3:
        return points
    kx = 111320 * math.cos(math.radians(points[0][1]))
    flat = [(x * kx, y * KY) for x, y in points]
    keep = {0, len(points) - 1}
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        (x0, y0), (x1, y1) = flat[a], flat[b]
        dx, dy = x1 - x0, y1 - y0
        size = dx * dx + dy * dy
        far, at = 0, None
        for i in range(a + 1, b):
            x, y = flat[i][0] - x0, flat[i][1] - y0
            share = min(1, max(0, (x * dx + y * dy) / size)) if size else 0
            distance = math.hypot(x - dx * share, y - dy * share)
            if distance > far:
                far, at = distance, i
        if far > tolerance:
            keep.add(at)
            stack += [(a, at), (at, b)]
    return [points[i] for i in sorted(keep)]


def percentile(values, share):
    values = sorted(values)
    return values[int((len(values) - 1) * share)] if values else 0


def route(network_path, pairs_path, target, max_pairs=None):
    started = time.time()
    network = Network(network_path)
    with open(pairs_path, encoding="utf-8") as file:
        pairs = json.load(file)["pairs"]
    db = sqlite3.connect(target)
    db.execute("""CREATE TABLE IF NOT EXISTS routes (a TEXT, b TEXT, kind TEXT,
            metres INTEGER, seconds INTEGER, quality TEXT, points BLOB,
            PRIMARY KEY (a, b, kind))""")
    known = set(db.execute("SELECT a, b, kind FROM routes"))
    pairs = [p for p in pairs if (p["from"], p["to"], p["kind"]) not in known]
    pairs = pairs[:max_pairs]
    network.index_near({tuple(p[k]) for p in pairs for k in ("start", "end")})
    print(
        f"loaded: {len(network.edges)} edges, {len(pairs)} new pairs,"
        f" {time.time() - started:.0f} s, {memory_mb()} MB"
    )
    times = defaultdict(list)
    results = defaultdict(Counter)
    doubtful = []
    size = 0
    started = time.time()
    for number, pair in enumerate(pairs):
        kind, start, end = (
            pair["kind"],
            tuple(pair["start"]),
            tuple(pair["end"]),
        )
        before = time.time()
        found = network.route(start, end, kind)
        quality = "ok"
        if not found:
            found = network.route(start, end, kind, reverse=True)
            quality = "reversed"
        times[kind].append(time.time() - before)
        straight = metres(start, end)
        if not found:
            quality, points, length, seconds = "none", [], 0, 0
        else:
            points, length, seconds = found
            if length > 2 * straight + 2000:
                quality = "detour"
        points = simplify(points)
        blob = pack(points)
        size += len(blob)
        results[kind][quality] += 1
        if quality != "ok":
            doubtful.append(
                (quality, length / max(straight, 1), straight, pair)
            )
        db.execute(
            "INSERT INTO routes VALUES (?,?,?,?,?,?,?)",
            (
                pair["from"],
                pair["to"],
                kind,
                round(length),
                round(seconds),
                quality,
                blob,
            ),
        )
        if number % 1000 == 999:
            db.commit()
            print(
                f"  {number + 1} pairs, {time.time() - started:.0f} s",
                flush=True,
            )
    db.commit()
    print(
        f"routed: {len(pairs)} pairs in {time.time() - started:.0f} s,"
        f" {size / 1e6:.1f} MB of lines, {memory_mb()} MB"
    )
    for kind, values in times.items():
        share = {
            q: f"{n} ({n / len(values):.1%})" for q, n in results[kind].items()
        }
        print(
            f"{kind:<9} {len(values):>6} pairs, median {percentile(values, 0.5) * 1000:.0f} ms,"
            f" 95 % {percentile(values, 0.95) * 1000:.0f} ms, max {max(values) * 1000:.0f} ms, {share}"
        )
    for quality in ("none", "detour", "reversed"):
        found = [d for d in doubtful if d[0] == quality]
        found.sort(key=lambda d: -d[3].get("count", 0))
        print(f"\n{quality}: {len(found)}")
        for _, ratio, straight, pair in found[:12]:
            print(
                f"  {pair['kind']:<9} {pair['from_name']} -> {pair['to_name']},"
                f" {straight / 1000:.1f} km, way {ratio:.1f} x, {pair.get('example', '')}"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("build")
    command.add_argument("osm")
    command.add_argument("network")
    command = commands.add_parser("route")
    command.add_argument("network")
    command.add_argument("pairs")
    command.add_argument("routes")
    command.add_argument("--max-pairs", type=int)
    args = parser.parse_args()
    if args.command == "build":
        build(args.osm, args.network)
    else:
        route(args.network, args.pairs, args.routes, args.max_pairs)


if __name__ == "__main__":
    main()
