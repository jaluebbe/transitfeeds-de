import json
import sys
import zipfile
from pathlib import Path

import pytest
from conftest import ROOT, load

pytest.importorskip("shapely")
sys.path.insert(0, str(ROOT / "tracks"))
geo = load("tracks/geo.py", "geo")
assign_platforms = load("tracks/assign_platforms.py", "assign_platforms")
pfaedle_input = load("tracks/pfaedle_input.py", "pfaedle_input")
export = load("tracks/export.py", "export")
fetch_osm = load("tracks/fetch_osm.py", "fetch_osm")

LAT, LON = 53.6, 10.0
DLAT = 1 / 110540  # one metre north
DLON = 1 / (111320 * 0.5934)  # one metre east at 53.6°


def pt(x, y):
    """lon, lat of a point x metres east and y metres north of the origin."""
    return (LON + x * DLON, LAT + y * DLAT)


def osm_fixture(tmp_path, refs=("1", "2")):
    """Two east-west tracks 4 m apart (south y=0, north y=4) with an island platform between."""
    elements, nid = [], [0]

    def node(x, y, tags=None):
        nid[0] += 1
        lon, lat = pt(x, y)
        elements.append({"type": "node", "id": nid[0], "lon": lon, "lat": lat, **({"tags": tags} if tags else {})})
        return nid[0]

    south = [node(x, 0) for x in range(-300, 301, 50)]
    north = [node(x, 4) for x in range(-300, 301, 50)]
    node(0, 2, {"railway": "stop", "name": "Teststation"})
    ring = [node(-60, 1), node(60, 1), node(60, 3), node(-60, 3)]
    elements += [
        {"type": "way", "id": 100, "nodes": south, "tags": {"railway": "subway", "railway:track_ref": refs[0]}},
        {"type": "way", "id": 200, "nodes": north, "tags": {"railway": "subway", "railway:track_ref": refs[1]}},
        {"type": "way", "id": 300, "nodes": ring + ring[:1], "tags": {"railway": "platform"}},
    ]
    path = tmp_path / "osm.json"
    path.write_text(json.dumps({"osm3s": {"timestamp_osm_base": "2026-12-25T20:02:09Z"}, "elements": elements}))
    return path


def observed_fixture(tmp_path):
    """Gleis 1 trains run on the south track, Gleis 2 trains on the north track."""

    def track(y, reverse=False):
        xs = range(-250, 251, 10)
        return [list(pt(x, y)) for x in (reversed(xs) if reverse else xs)]

    data = {
        "segment_tracks": [
            {
                "from_station_id": "A",
                "from_platform": "Gleis 1",
                "to_station_id": "B",
                "to_platform": "Gleis 1",
                "track": json.dumps(track(0.3)),
            },
            {
                "from_station_id": "B",
                "from_platform": "Gleis 2",
                "to_station_id": "A",
                "to_platform": "2",
                "track": json.dumps(track(3.8, True)),
            },
        ],
        "platforms": [
            {
                "station_id": "A",
                "name": "Gleis 1",
                "lon": pt(0, 1)[0],
                "lat": pt(0, 1)[1],
                "last_seen_at": "2026-12-01",
            },
            {"station_id": "A", "name": "2", "lon": pt(0, 9)[0], "lat": pt(0, 9)[1], "last_seen_at": "2026-12-01"},
            {
                "station_id": "A",
                "name": "Gleis 2",
                "lon": pt(0, 3)[0],
                "lat": pt(0, 3)[1],
                "last_seen_at": "2026-12-20",
            },
        ],
        "segments": [
            {"from_station_id": "A", "to_station_id": "B", "lines": ["U1"]},
            {"from_station_id": "B", "to_station_id": "A", "lines": []},
        ],
    }
    path = tmp_path / "observed.json"
    path.write_text(json.dumps(data))
    return path


def test_platform_names_unified(tmp_path):
    data = geo.load_observed(observed_fixture(tmp_path))
    assert data["segment_tracks"][1]["to_platform"] == "Gleis 2"
    platforms = {(p["station_id"], p["name"]): p for p in data["platforms"]}
    assert set(platforms) == {("A", "Gleis 1"), ("A", "Gleis 2")}
    assert platforms[("A", "Gleis 2")]["last_seen_at"] == "2026-12-20"
    assert isinstance(data["segment_tracks"][0]["track"], list)


def test_turn_angles():
    assert geo.turn_angles([(0, 0), (10, 0), (20, 0)]) == [0.0]
    assert geo.turn_angles([(0, 0), (10, 0), (0, 0)]) == [180.0]
    assert geo.turn_angles([(0, 0), (0.1, 0), (10, 0)]) == []


@pytest.mark.parametrize(
    "refs, strong, method",
    [(("1", "2"), True, "track_ref"), (("2", "1"), False, "platform"), ((None, None), True, "platform")],
)
def test_platforms_follow_observed_tracks(tmp_path, refs, strong, method):
    osm = geo.OsmExtract(osm_fixture(tmp_path, refs))
    result = assign_platforms.Assigner(osm, geo.load_observed(observed_fixture(tmp_path)), "subway", strong).run()
    by_name = {r["platform"]: r for r in result}
    # with --weak-track-ref, observed tracks outweigh a contradicting track_ref
    assert by_name["Gleis 1"]["way"] == 100 and by_name["Gleis 2"]["way"] == 200
    assert {r["method"] for r in result} == {method}
    # stop point: platform centre projected onto the track
    assert by_name["Gleis 1"]["lat"] == pytest.approx(LAT, abs=0.2 * DLAT)
    assert by_name["Gleis 2"]["lat"] == pytest.approx(LAT + 4 * DLAT, abs=0.2 * DLAT)
    assert by_name["Gleis 1"]["lon"] == pytest.approx(LON, abs=0.5 * DLON)


def test_track_refs_of_all_platforms_decide(tmp_path):
    osm = geo.OsmExtract(osm_fixture(tmp_path, ("2", "1")))
    result = assign_platforms.Assigner(osm, geo.load_observed(observed_fixture(tmp_path)), "subway").run()
    by_name = {r["platform"]: r for r in result}
    assert by_name["Gleis 1"]["way"] == 200 and by_name["Gleis 2"]["way"] == 100
    assert {r["method"] for r in result} == {"track_ref"}


def test_fallback_without_osm_platform(tmp_path):
    path = osm_fixture(tmp_path)
    data = json.loads(path.read_text())
    data["elements"] = [e for e in data["elements"] if e.get("tags", {}).get("railway") != "platform"]
    path.write_text(json.dumps(data))
    result = assign_platforms.Assigner(
        geo.OsmExtract(path), geo.load_observed(observed_fixture(tmp_path)), "subway"
    ).run()
    by_name = {r["platform"]: r for r in result}
    assert by_name["Gleis 1"]["way"] == 100 and by_name["Gleis 1"]["method"] == "observed"
    assert by_name["Gleis 2"]["way"] == 200


def test_pfaedle_input(tmp_path):
    osm_path, obs_path = osm_fixture(tmp_path), observed_fixture(tmp_path)
    assign = tmp_path / "assign.json"
    assign_platforms.main([str(osm_path), str(obs_path), str(assign)])
    region = tmp_path / "region.json"
    region.write_text(
        json.dumps(
            {
                "tracks": {
                    "railway": "subway",
                    "extra_pairs": [["A", "Gleis 1", "A", "Gleis 2"], ["A", "Gleis 1", "X", "Gleis 1"]],
                }
            }
        )
    )
    out = tmp_path / "out"
    pfaedle_input.main([str(osm_path), str(obs_path), str(assign), str(out), "--region", str(region)])
    with zipfile.ZipFile(out / "pairs_gtfs.zip") as z:
        trips = z.read("trips.txt").decode().splitlines()[1:]
        stop_times = z.read("stop_times.txt").decode().splitlines()[1:]
        stops = z.read("stops.txt").decode()
    # the B side is not placed (no platforms), the unknown extra pair is skipped
    assert trips == ["R,S,A_1__A_2"]
    assert len(stop_times) == 2
    assert "A_1,A_1," in stops
    osm_xml = (out / "tracks.osm").read_text()
    assert 'k="railway" v="subway"' in osm_xml
    assert "Teststation" not in osm_xml and 'v="stop"' not in osm_xml and 'v="platform"' not in osm_xml


def write_pfaedle_out(path, shapes):
    path.mkdir()
    rows = ["shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence"]
    trips = ["route_id,service_id,trip_id,shape_id"]
    for i, (trip, coords) in enumerate(shapes.items()):
        trips.append(f"R,S,{trip},s{i}")
        rows += [f"s{i},{lat},{lon},{n}" for n, (lon, lat) in enumerate(coords)]
    (path / "shapes.txt").write_text("\n".join(rows) + "\n")
    (path / "trips.txt").write_text("\n".join(trips) + "\n")


def export_fixture(tmp_path, shapes):
    osm_path = osm_fixture(tmp_path)
    obs_path = tmp_path / "observed.json"
    obs_path.write_text(
        json.dumps(
            {
                "segment_tracks": [
                    {
                        "from_station_id": "A",
                        "from_platform": "Gleis 1",
                        "to_station_id": "B",
                        "to_platform": "Gleis 1",
                        "track": "[]",
                    },
                    {
                        "from_station_id": "B",
                        "from_platform": "Gleis 1",
                        "to_station_id": "A",
                        "to_platform": "Gleis 1",
                        "track": "[]",
                    },
                ],
                "platforms": [],
                "segments": [
                    {"from_station_id": "A", "to_station_id": "B", "lines": ["U1"]},
                    {"from_station_id": "B", "to_station_id": "A", "lines": []},
                ],
            }
        )
    )
    assign = [
        {
            "station_id": "A",
            "platform": "Gleis 1",
            "way": 100,
            "track_ref": "1",
            "lon": pt(0, 0)[0],
            "lat": pt(0, 0)[1],
        },
        {
            "station_id": "B",
            "platform": "Gleis 1",
            "way": 100,
            "track_ref": "1",
            "lon": pt(200, 0)[0],
            "lat": pt(200, 0)[1],
        },
        {"station_id": "C", "platform": "Gleis 1", "way": None},
    ]
    assign_path = tmp_path / "assign.json"
    assign_path.write_text(json.dumps(assign))
    write_pfaedle_out(tmp_path / "res", shapes)
    return [str(tmp_path / "res"), str(osm_path), str(obs_path), str(assign_path)]


def test_export_checks(tmp_path):
    good = [pt(x, 0) for x in range(0, 201, 20)]
    args = export_fixture(tmp_path, {"A_1__B_1": good})
    out = tmp_path / "tracks.json"
    assert export.main(args + [str(out)]) == 0
    result = json.loads(out.read_text())
    assert result["osm_base"] == "2026-12-25T20:02:09Z"
    track = result["tracks"][0]
    assert track["lines"] == ["U1"] and track["special"] is False and track["length_m"] == 200
    assert result["issues"] == [{"trip": "B_1__A_1", "kind": "missing"}]
    assert [p["station_id"] for p in result["platforms"]] == ["A", "B"]


def test_export_flags_reversal_and_offset(tmp_path):
    shapes = {
        "A_1__B_1": [pt(0, 0), pt(100, 0), pt(50, 0), pt(200, 0)],
        "B_1__A_1": [pt(200, 0), pt(10, 0)],
    }
    out = tmp_path / "tracks.json"
    export.main(export_fixture(tmp_path, shapes) + [str(out)])
    kinds = {(i["trip"], i["kind"]) for i in json.loads(out.read_text())["issues"]}
    assert kinds == {("A_1__B_1", "reversal"), ("B_1__A_1", "end_offset")}


def test_export_keeps_previous_when_worse(tmp_path):
    args = export_fixture(tmp_path, {})
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps({"issues": []}))
    out = tmp_path / "tracks.json"
    assert export.main(args + [str(out), "--previous", str(previous)]) == 2
    assert not out.exists()
    assert export.main(args + [str(out), "--previous", str(previous), "--force"]) == 0


def test_overpass_query():
    q = fetch_osm.query([53.5, 9.9, 53.7, 10.3], "subway")
    assert 'way["railway"="subway"](53.5,9.9,53.7,10.3)->.t;' in q
    assert 'way["railway"="platform"](around.t:30)' in q


class FakeResponse:
    def __init__(self, status, data=None):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, answers):
        self.answers, self.urls = list(answers), []

    def post(self, url, **kw):
        self.urls.append(url)
        return self.answers.pop(0)


def test_overpass_retries_and_falls_back():
    ok = FakeResponse(200, {"elements": [{"type": "way"}]})
    session = FakeSession([FakeResponse(502), FakeResponse(400), ok])
    data = fetch_osm.fetch("q", ["a", "b"], session=session, sleep=lambda s: None)
    assert data == ok.json()
    assert session.urls == ["a", "a", "b"]


def test_overpass_gives_up():
    session = FakeSession([FakeResponse(504)] * 3)
    with pytest.raises(RuntimeError):
        fetch_osm.fetch("q", ["a"], session=session, sleep=lambda s: None)


def test_track_split_at_platform(tmp_path):
    """The stop lies at the platform centre even if the track is split into two ways there."""
    path = osm_fixture(tmp_path)
    data = json.loads(path.read_text())
    south = next(e for e in data["elements"] if e.get("id") == 100)
    split = south["nodes"].index(south["nodes"][5])  # node at x=-50
    data["elements"].append({"type": "way", "id": 101, "nodes": south["nodes"][split:], "tags": dict(south["tags"])})
    south["nodes"] = south["nodes"][: split + 1]
    path.write_text(json.dumps(data))
    result = assign_platforms.Assigner(
        geo.OsmExtract(path), geo.load_observed(observed_fixture(tmp_path)), "subway"
    ).run()
    gl1 = next(r for r in result if r["platform"] == "Gleis 1")
    assert gl1["way"] == 101
    assert gl1["lon"] == pytest.approx(LON, abs=0.5 * DLON)


def test_platform_of_other_mode_ignored(tmp_path):
    path = osm_fixture(tmp_path)
    data = json.loads(path.read_text())
    next(e for e in data["elements"] if e.get("id") == 300)["tags"]["train"] = "yes"
    path.write_text(json.dumps(data))
    result = assign_platforms.Assigner(
        geo.OsmExtract(path), geo.load_observed(observed_fixture(tmp_path)), "subway"
    ).run()
    assert {r["method"] for r in result} == {"observed"}


def test_one_station_under_two_ids(tmp_path):
    """Platforms of station B equal those of A; only A has observed tracks for Gleis 2."""
    obs_path = observed_fixture(tmp_path)
    data = json.loads(obs_path.read_text())
    data["platforms"] += [
        {"station_id": "B", "name": "Gleis 1", "lon": pt(0, 1)[0], "lat": pt(0, 1)[1]},
        {"station_id": "B", "name": "Gleis 2", "lon": pt(0, 3)[0], "lat": pt(0, 3)[1]},
    ]
    obs_path.write_text(json.dumps(data))
    osm = geo.OsmExtract(osm_fixture(tmp_path))
    result = assign_platforms.Assigner(osm, geo.load_observed(obs_path), "subway").run()
    by_key = {(r["station_id"], r["platform"]): r for r in result}
    for pl, way in (("Gleis 1", 100), ("Gleis 2", 200)):
        assert by_key[("A", pl)]["way"] == by_key[("B", pl)]["way"] == way
        assert by_key[("A", pl)]["lat"] == by_key[("B", pl)]["lat"]


def test_export_reports_unplaced_and_spread(tmp_path):
    args = export_fixture(tmp_path, {"A_1__B_1": [pt(x, 0) for x in range(0, 201, 20)]})
    obs = json.loads(Path(args[2]).read_text())
    obs["segment_tracks"].append(
        {
            "from_station_id": "B",
            "from_platform": "Gleis 1",
            "to_station_id": "C",
            "to_platform": "Gleis 1",
            "track": "[]",
        }
    )
    obs["platforms"] = [
        {"station_id": "A", "name": "Gleis 1", "lon": pt(0, 0)[0], "lat": pt(0, 0)[1]},
        {"station_id": "A", "name": "Gleis 2", "lon": pt(0, 4)[0], "lat": pt(0, 4)[1]},
    ]
    Path(args[2]).write_text(json.dumps(obs))
    assign = json.loads(Path(args[3]).read_text())
    assign.append(
        {
            "station_id": "A",
            "platform": "Gleis 2",
            "way": 200,
            "track_ref": "2",
            "lon": pt(60, 4)[0],
            "lat": pt(60, 4)[1],
        }
    )
    Path(args[3]).write_text(json.dumps(assign))
    out = tmp_path / "tracks.json"
    export.main(args + [str(out)])
    kinds = {i["kind"]: i for i in json.loads(out.read_text())["issues"]}
    assert kinds["unplaced"]["trip"] == "B_1__C_1"
    assert kinds["platform_spread"]["trip"] == "A Gleis 1/Gleis 2" and kinds["platform_spread"]["value"] == 56


def test_extra_pairs_in_observed_file():
    row = {"from_station_id": "A", "from_platform": "Gleis 1", "to_station_id": "B", "to_platform": "Gleis 1"}
    observed = {"segment_tracks": [row], "extra_pairs": [["A", "Gleis 1", "B", "Gleis 3"]]}
    assert pfaedle_input.platform_pairs(observed, []) == [
        ("A", "Gleis 1", "B", "Gleis 1"),
        ("A", "Gleis 1", "B", "Gleis 3"),
    ]


route = load("tracks/route.py", "route")


def crossover_osm(tmp_path):
    """Two parallel tracks 4 m apart, joined by a crossover from south x=100 to north x=140."""
    elements, nid = [], [0]

    def node(x, y):
        nid[0] += 1
        lon, lat = pt(x, y)
        elements.append({"type": "node", "id": nid[0], "lon": lon, "lat": lat})
        return nid[0]

    south = [node(x, 0) for x in range(0, 301, 20)]
    north = [node(x, 4) for x in range(0, 301, 20)]
    elements += [
        {"type": "way", "id": 100, "nodes": south, "tags": {"railway": "subway"}},
        {"type": "way", "id": 200, "nodes": north, "tags": {"railway": "subway"}},
        {"type": "way", "id": 300, "nodes": [south[5], north[7]], "tags": {"railway": "subway"}},
    ]
    path = tmp_path / "osm.json"
    path.write_text(json.dumps({"elements": elements}))
    return geo.OsmExtract(path)


def placed(station, way, x, y):
    lon, lat = pt(x, y)
    return {"station_id": station, "platform": "Gleis 1", "way": way, "lon": lon, "lat": lat}


def test_route_follows_crossover_without_reversal(tmp_path, monkeypatch):
    monkeypatch.setattr(route, "ALT_RADIUS_M", 0.0)
    osm = crossover_osm(tmp_path)
    ends = [placed("A", 100, 10, 0), placed("B", 200, 290, 4), placed("C", 200, 10, 4), placed("D", 100, 290, 0)]
    r = route.Router(osm, ends, "subway")
    coords, moved = r.path(("A", "Gleis 1"), ("B", "Gleis 1"))
    assert moved == [] and 280 < osm.proj.line(coords).length < 285
    assert r.path(("B", "Gleis 1"), ("A", "Gleis 1")) is not None
    # north x=10 to south x=290 would reverse at the crossover
    assert r.path(("C", "Gleis 1"), ("D", "Gleis 1")) is None


def test_route_moves_end_to_nearby_track(tmp_path):
    osm = crossover_osm(tmp_path)
    r = route.Router(osm, [placed("C", 200, 10, 4), placed("D", 100, 290, 0)], "subway")
    coords, moved = r.path(("C", "Gleis 1"), ("D", "Gleis 1"))
    assert moved in (["start"], ["end"])
    assert 280 < osm.proj.line(coords).length < 290


def test_export_replaces_reversing_shape(tmp_path):
    shapes = {
        "A_1__B_1": [pt(0, 0), pt(100, 0), pt(50, 0), pt(200, 0)],
        "B_1__A_1": [pt(200, 0), pt(0, 0)],
    }
    args = export_fixture(tmp_path, shapes)
    region = tmp_path / "region.json"
    region.write_text(json.dumps({"tracks": {"railway": "subway", "route_check": True}}))
    out = tmp_path / "tracks.json"
    assert export.main(args + [str(out), "--region", str(region)]) == 0
    result = json.loads(out.read_text())
    tracks = {(t["from_station_id"], t["to_station_id"]): t for t in result["tracks"]}
    assert tracks[("A", "B")]["source"] == "router" and tracks[("A", "B")]["length_m"] == 200
    assert tracks[("B", "A")]["source"] == "pfaedle"
    assert result["issues"] == []
    assert result["notes"] == [{"trip": "A_1__B_1", "kind": "replaced", "value": "reversal"}]


def test_export_notes_platform_on_other_track(tmp_path):
    args = export_fixture(tmp_path, {"A_1__B_1": [pt(x, 0) for x in range(0, 201, 20)]})
    obs = json.loads(Path(args[2]).read_text())
    obs["platforms"] = [
        {"station_id": "A", "name": "Gleis 1", "lon": pt(30, 4)[0], "lat": pt(30, 4)[1]},
        {"station_id": "B", "name": "Gleis 1", "lon": pt(230, 0.5)[0], "lat": pt(230, 0.5)[1]},
    ]
    Path(args[2]).write_text(json.dumps(obs))
    out = tmp_path / "tracks.json"
    export.main(args + [str(out)])
    assert json.loads(out.read_text())["notes"] == [{"trip": "A Gleis 1", "kind": "platform_offset", "value": 4.0}]
