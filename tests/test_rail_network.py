import json
import sqlite3

import pytest
from conftest import load

osmium = pytest.importorskip("osmium")

LAT = 52.0


@pytest.fixture(scope="module")
def module():
    return load("tracks/rail_network.py", "rail_network")


def osm(path, nodes, ways):
    """nodes {id: (x, y, tags)} in units of 0.001 degrees, ways [(ids, tags)]."""

    def xml(tags):
        return "".join(f'<tag k="{k}" v="{v}"/>' for k, v in tags.items())

    parts = ['<osm version="0.6">']
    for i, (x, y, *tags) in nodes.items():
        place = f'lat="{LAT + y / 1000:.6f}" lon="{8 + x / 1000:.6f}"'
        inner = xml(tags[0] if tags else {})
        parts.append(f'<node id="{i}" version="1" {place}>{inner}</node>')
    for i, (refs, tags) in enumerate(ways, 1):
        inner = "".join(f'<nd ref="{r}"/>' for r in refs)
        inner += xml({"railway": "rail", **tags})
        parts.append(f'<way id="{i}" version="1">{inner}</way>')
    path.write_text("".join(parts) + "</osm>")
    return path


def place(x, y):
    return 8 + x / 1000, LAT + y / 1000


@pytest.fixture
def network(module, tmp_path):
    def network(nodes, ways, *places):
        source = osm(tmp_path / "x.osm", nodes, ways)
        module.build(str(source), str(tmp_path / "n.sqlite"))
        result = module.Network(tmp_path / "n.sqlite")
        result.index_near(places)
        return result

    return network


def shape(points):
    return [(round((x - 8) * 1000), round((y - LAT) * 1000)) for x, y in points]


def test_edges_between_switches(network):
    nodes = {1: (0, 0), 2: (50, 0), 3: (100, 0), 4: (150, 0), 5: (150, 10)}
    ways = [
        ([1, 2], {}),
        ([2, 3], {}),
        ([3, 4], {}),
        ([3, 5], {}),
        ([4, 5], {"railway": "tram"}),
    ]
    result = network(nodes, ways)
    assert sorted(len(e[4]) for e in result.edges) == [2, 2, 3]


def test_way_through_a_curve(network):
    nodes = {1: (0, 0), 2: (50, 0), 3: (100, 30), 4: (150, 30)}
    start, goal = place(20, 1), place(130, 29)
    points, metres, _ = network(nodes, [([1, 2, 3, 4], {})], start, goal).route(
        start, goal, "regional"
    )
    assert shape(points) == [(20, 0), (50, 0), (100, 30), (130, 30)]
    assert 8500 < metres < 9500
    points, *_ = network(nodes, [([1, 2, 3, 4], {})], start, goal).route(
        goal, start, "regional"
    )
    assert shape(points) == [(130, 30), (100, 30), (50, 0), (20, 0)]


def test_both_stops_on_one_edge(network):
    nodes = {1: (0, 0), 2: (200, 0)}
    start, goal = place(50, 0), place(150, 0)
    points, *_ = network(nodes, [([1, 2], {})], start, goal).route(
        goal, start, "city"
    )
    assert shape(points) == [(150, 0), (50, 0)]


def test_no_reversal_unless_there_is_no_other_way(network):
    # The branch to 4 leaves towards the west, the train comes from the west.
    nodes = {1: (0, 0), 2: (100, 0), 3: (200, 0), 4: (0, 30)}
    ways = [([1, 2], {}), ([2, 3], {}), ([2, 4], {})]
    start, goal = place(10, 0), place(10, 27)
    result = network(nodes, ways, start, goal)
    assert result.route(start, goal, "regional") is None
    points, *_ = result.route(start, goal, "regional", reverse=True)
    assert (100, 0) in shape(points)


def test_fast_line_for_fast_trains_only(network):
    nodes = {1: (0, 0), 2: (20, 0), 3: (150, 15), 4: (280, 0), 5: (300, 0)}
    ways = [
        ([1, 2], {}),
        ([2, 4], {"maxspeed": "160"}),
        ([2, 3, 4], {"maxspeed": "300"}),
        ([4, 5], {}),
    ]
    start, goal = place(5, 0), place(295, 0)
    result = network(nodes, ways, start, goal)
    assert (150, 15) in shape(result.route(start, goal, "long")[0])
    assert (150, 15) not in shape(result.route(start, goal, "regional")[0])


def test_preferred_direction_of_double_track(network):
    nodes = {
        1: (0, 0),
        2: (20, 0),
        3: (30, 0.5),
        4: (270, 0.5),
        5: (280, 0),
        6: (300, 0),
    }
    ways = [
        ([1, 2], {}),
        ([2, 5], {"railway:preferred_direction": "forward"}),
        ([2, 3, 4, 5], {"railway:preferred_direction": "backward"}),
        ([5, 6], {}),
    ]
    west, east = place(5, 0), place(295, 0)
    result = network(nodes, ways, west, east)
    there, *_ = result.route(west, east, "regional")
    back, *_ = result.route(east, west, "regional")
    assert len(there) == 4 and len(back) == 6


def test_crossing_is_not_a_switch(network):
    def ways(tag):
        nodes = {
            1: (0, 0),
            2: (100, 0, tag),
            3: (200, 0),
            4: (0, 10),
            5: (200, -10),
        }
        return nodes, [([1, 2, 3], {}), ([4, 2, 5], {})]

    start, goal = place(5, 0), place(195, -9.5)
    switch = network(*ways({"railway": "switch"}), start, goal)
    assert switch.route(start, goal, "regional")
    crossing = network(*ways({"railway": "railway_crossing"}), start, goal)
    assert crossing.route(start, goal, "regional") is None


def test_route_file(module, tmp_path, capsys):
    source = osm(tmp_path / "x.osm", {1: (0, 0), 2: (100, 0)}, [([1, 2], {})])
    pair = {
        "from": "A",
        "to": "B",
        "kind": "regional",
        "start": place(10, 0),
        "end": place(90, 0),
        "from_name": "A",
        "to_name": "B",
    }
    far = {**pair, "to": "C", "end": place(90, 400)}
    (tmp_path / "pairs.json").write_text(json.dumps({"pairs": [pair, far]}))
    module.build(str(source), str(tmp_path / "n.sqlite"))
    for _ in range(2):
        module.route(
            tmp_path / "n.sqlite",
            tmp_path / "pairs.json",
            tmp_path / "r.sqlite",
        )
    rows = sqlite3.connect(tmp_path / "r.sqlite").execute(
        "SELECT b, quality, points FROM routes ORDER BY b"
    )
    first, second = rows
    assert first[:2] == ("B", "ok")
    assert shape(module.unpack(first[2])) == [(10, 0), (90, 0)]
    assert second[1] == "none"
    assert "0 new pairs" in capsys.readouterr().out


def test_simplify(module):
    line = [place(x, 0.01 if x % 2 else 0) for x in range(50)] + [place(50, 20)]
    assert len(module.simplify(line)) == 3
