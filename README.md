# transitfeeds-de

Tools for German public transport open data: download and reduce the nationwide
DELFI GTFS timetable to a region, log real-time feeds from the Mobilithek (GTFS-RT,
SIRI ET, service alerts) and DB APIs (OpenBoards), and map DB station numbers (EVA)
to the stop IDs (DHID) used by DELFI and GTFS.

It serves map projects like [HVVMap](https://github.com/jaluebbe/HVVMap); the
Hamburg settings live in `regions/hamburg.json` and `docker-compose.example.yml`,
other regions need their own.

## Layout

| Path | Purpose |
|---|---|
| `gtfs/fetch_delfi.py` | Download the newest DELFI GTFS feed (daily cron) and reduce it with `filter_gtfs.py` |
| `gtfs/filter_gtfs.py` | Reduce a GTFS feed to the agencies and lines of a region (streaming, the full feed is ~4 GB) |
| `regions/*.json` | Region settings: agencies, line names, stop prefix |
| `loggers/delfi_logger.py` | GTFS-RT trip updates of selected routes; latest snapshot in `latest.json` |
| `loggers/siri_logger.py` | SIRI ET journeys filtered by operator, line, category or nearby stops; latest update in `siri[_NAME]_latest.json` |
| `loggers/realtime_stops.py` | realtime per stop (line, station, planned departure) from the latest DELFI and SIRI snapshots |
| `loggers/train_trips.py` | live state of all trains in Germany in memory, lookup by train number or line |
| `loggers/openboards_poll.py` | OpenBoards requests for a list of stations, used by `train_trips.py` |
| `loggers/forecast_log.py` | accuracy of the delay forecasts of OpenBoards, SIRI and GTI, used by `train_trips.py` |
| `loggers/train_web.py` | map and lookups for users, served from Redis without requests of its own |
| `loggers/train_cache.py`, `train_view.py` | current state in Redis and its presentation, used by `train_trips.py` and `train_web.py` |
| `loggers/train_map.py`, `train_map.html` | estimated positions of the running trains and the map page |
| `loggers/stop_places.py` | names and coordinates of stops from the nationwide timetable, used by `train_trips.py` |
| `loggers/alerts_logger.py` | GTFS-RT service alerts as new/changed/gone events |
| `loggers/openboards_logger.py` | DB OpenBoards departures of a few stations (raw responses) |
| `stations/openstation_netex.py` | Download DB OpenStation NeTEx (all stations) as `stations.csv` |
| `stations/filter_stations.py` | Reduce it to the stations of a filtered GTFS, one row per EVA number |
| `numbers/train_numbers.py` | Train numbers of one day from the timetable, by line, station and departure |
| `scripts/daily.sh` | Daily run of the above |
| `scripts/archive.sh` | Repack the logs of finished days as zstd |
| `scripts/split_events.py` | Split an event log of older versions into daily files |
| `tracks/build.sh` | Track geometry per platform pair from OSM (pfaedle), see below |

## Setup

Copy `.env.example` to `.env` and fill in the feed addresses and keys. The
Mobilithek subscriptions need the client certificate as `certs/client.crt` and
`certs/client.key`. Subscription IDs and keys are personal and not part of the
repository.

```
docker compose -f docker-compose.example.yml up -d --build
```

Daily, from cron (`scripts/daily.sh`): fetch the newest timetable, refresh the
station table and `route_ids.txt`, write the train numbers of today and tomorrow
(S-Bahn, AKN and regional trains; U-Bahn numbers come from GTI or SIRI):

```
17 6 * * * cd /path/to/transitfeeds-de && DATA=/path/to/data STATIONS_CSV=/path/to/openstation/stations.csv STATION_PREFIX=de:02000 ROUTE_IDS_COPY=/path/to/data/delfi/route_ids.txt ON_NEW_ROUTES="docker compose -f /path/to/docker-compose.yml restart delfi-logger" scripts/daily.sh >> /path/to/data/daily.log 2>&1
```

With `KEEP_FULL=2` the job also keeps the two newest complete DELFI feeds
(`delfi_gtfs_YYYYMMDD.zip`, about 650 MB each) in `$DATA/gtfs`, to cut out other
regions or lines without a second download and to match real-time trip IDs of
the previous week. `DELFI_GTFS_URL` goes into `.env` in the repository directory. The station
table comes from OpenStation, occasionally (57 of the 7,500 requests per day):

```
python stations/openstation_netex.py /path/to/openstation
```

The train numbers of a day come from the newest timetable that runs services
on it: around a timetable change the newest export may start only later (the
DELFI exports up to 07.12.2026 ended on 12.12., the next one arrived on 13.12.).

Output: `gtfs/<region>_gtfs_YYYYMMDD.zip`, `gtfs/current/` (stop and route IDs
of the newest timetable), `gtfs/stations_<region>.csv` and
`numbers/train_numbers_YYYYMMDD.json` below `DATA`.

Each key `LINE|de:<AGS>:<station>|YYYY-MM-DDTHH:MM` (planned local departure)
holds `[number, next station]` pairs: trains of one line leaving a station in
the same minute (opposite directions, coupled trains) share a key and differ in
the next station. `--stations` merges stations the timetable names by EVA number
(`de:02000:8000147`) into their DHID (`de:02000:49950`). Checked on 23.11.2026
against OpenBoards: 3511 departures found with the right number, 10 with another
one, 57 not found.

Logs of finished days (UTC) shrink 20-40x when repacked as one zstd stream with
a long window: the loggers append each snapshot as its own gzip member, so the
near-identical snapshots of a day are compressed apart (29.11.2026: SIRI SPNV
19.3 MB -> 0.9 MB, OpenBoards 9.0 MB -> 0.3 MB). `scripts/archive.sh` does that
for `<prefix>_YYYYMMDD.jsonl.gz` before today (snapshots and the event logs) and removes a `.gz` only once both
files decompress to the same bytes. Needs the `zstd` tool; read back with
`zstd -dc --long=27`, in Python with `zstandard` and `max_window_size=2**27`.

```
47 6 * * * cd /path/to/transitfeeds-de && scripts/archive.sh /path/to/data/delfi /path/to/data/siri /path/to/data/openboards >> /path/to/data/archive.log 2>&1
```

For live use, the DELFI and SIRI loggers also keep the latest snapshot in
`latest.json` and `siri[_NAME]_latest.json`, in the same format as a line of the
daily log. They replace these files in one step (write to `.tmp`, then rename),
so readers never see half a file; `ts` (feed time) and `fetched` (poll time) tell
how old the state is. Both poll with `If-None-Match` and `If-Modified-Since`.

`loggers/realtime_stops.py` turns these files into one `realtime_stops.json`
every 30 s, keyed like the train numbers (`LINE|de:<AGS>:<number>|YYYY-MM-DDTHH:MM`,
planned local departure), with delay, cancellation and platform per source:

```json
{"generated": 1798809000,
 "sources": {"delfi": {"ts": 1798808950, "fetched": 1798808990, "entries": 812}},
 "stops": {"U1|de:02000:10950|2027-01-01T13:05": {"delfi": {"delay": 60, "cancelled": 0, "platform": null}}}}
```

DELFI trip updates often carry only delays, so it needs the filtered timetable
(`--gtfs`, e.g. `data/gtfs/hamburg_gtfs_*.zip`: the newest match is used); a delay holds for the
following stops until the next update. SIRI stops named by EVA number need the
station table (`--stations`). Only departures from 2 h ago to 3 h ahead at
stations of the timetable or station table are written. Each source stays
separate: whether a cancellation holds is for the reader to decide.

## Live lookup of trains

`loggers/train_trips.py` keeps the trains running in Germany in memory:
long-distance trains from the [OpenBoards MQTT broker](https://bahnvorhersage.de/open-data/open-boards/)
of bahnvorhersage.de (station boards joined into trips), regional trains and
S-Bahn from the nationwide SIRI ET feed.

```
docker compose exec train-trips python train_trips.py 1072      # by number
docker compose exec train-trips python train_trips.py RE7       # running trains of a line
docker compose exec train-trips python train_trips.py stats
docker compose exec train-trips python train_trips.py coverage
docker compose exec train-trips python train_trips.py compare
docker compose exec train-trips python train_trips.py forecasts
```

With `OPENBOARDS_STATIONS` the regional trains at the stations of a region also
come from DB OpenBoards, which is more up to date than SIRI. One request covers
up to 15 stations; groups with too many trains are split, and stations without a
train soon are asked every 5 or 15 minutes instead of every minute. `compare`
shows how many trains are in both sources and how far their expected arrivals
differ.

`forecasts` tells which source is closer to the actual time 5, 10 and 20 minutes
ahead, for the same arrivals and departures, next to the plain timetable. The
actual time is the one DB reports (`REAL` in OpenBoards, recorded calls in SIRI).
With `GTI_ARCHIVE` the departures HVVMap has archived from GTI are included; the
file is only read, no GTI requests are made. The records are kept for
`COVERAGE_DAYS`.

`train_web.py` is a separate process for users. `train_trips.py` writes the current
state to Redis (`REDIS_HOST`), the map data every 10 seconds and the trips when they
change; `train_web.py` only reads it. So the number of users does not matter to the
data sources or the collector. All keys expire, Redis needs no persistence.

With `STATION_COORDS` (a table with `eva`, `lat`, `lon`) for the collector, the web
server shows a map of all running trains at `/`. Positions are estimated: on the straight line between
two stops, by the time passed. A train without real-time data at a stop keeps the
delay of the stop before. Trains from OpenBoards show the reason for a
delay, disruptions, missing equipment and notes; permanent attributes such as
bicycle transport are left out. `MAP_STYLE` sets another background map. Stops of
private operators missing in the DB tables are looked up in the nationwide DELFI
timetable (`DELFI_GTFS`); `train_trips.py unknown` lists the rest. The example
publishes the port on localhost only; reach it with an SSH tunnel:
`ssh -L 8085:127.0.0.1:8085 user@server`, then http://localhost:8085/.

The same as JSON: `/trains?number=1072`, `/trains?line=RE7`. Diagnosis (`/stats`,
`/compare`, `/unknown`) is only available on port 8080 of the collector.
Trips are dropped `KEEP_HOURS` after their last stop and not archived. On disk
there is only the state of the long-distance trips (a few MB, overwritten) and
one short line per finished long-distance trip with its expected and seen stops,
kept for `COVERAGE_DAYS`. `coverage` sums these up; trains missing from the
broker altogether do not show there. A train without real-time data is shown as
such, not as on time. Access to the broker is granted by its operator; the terms
of the DB web boards apply (no commercial use without permission by DB).

## Tracks per platform pair

`tracks/build.sh` draws a track for each pair of platforms trains were seen
running between, along the OSM tracks, with pfaedle (Docker). Input is a JSON
file of observed pairs (`OBSERVED`):

```json
{"segment_tracks": [{"from_station_id": "Master:84903", "from_platform": "Gleis 2",
                     "to_station_id": "Master:84902", "to_platform": "Gleis 1", "track": [[lon, lat], ...]}],
 "platforms": [{"station_id": "Master:84903", "name": "Gleis 2", "lon": 9.97, "lat": 53.57, "last_seen_at": "..."}],
 "segments": [{"from_station_id": "Master:84903", "to_station_id": "Master:84902", "lines": ["U3"]}]}
```

Steps, each a script under `tracks/` (needs `shapely` and `requests`,
`pip install -r tracks/requirements.txt`):

1. `fetch_osm.py`: tracks of the region (`tracks.bbox`, `tracks.railway` in the
   region file) and the platforms along them from Overpass, trying several servers.
2. `assign_platforms.py`: puts each observed platform on an OSM track. Stations
   whose equally named platforms share their coordinates (one station under two
   IDs) are placed together. Tracks along an OSM platform (`railway=platform`,
   not one tagged for other modes only) are the candidates, per track the
   platform nearest to the station; the observed tracks decide which platform is
   on which, a matching `railway:track_ref` helps. If every platform of a station
   has its own candidate whose `railway:track_ref` is the platform number, the
   refs decide (observed tracks may be drawn on the wrong track);
   `tracks.weak_track_ref` in the region file turns this off where `track_ref`
   is not the platform number. The stop point is the
   platform centre on that track. Without an OSM platform, the track most
   observed tracks run on is taken; if it runs along a platform of the station,
   the stop point is the platform centre as well.
3. `pfaedle_input.py`: one GTFS trip per pair, stops on their tracks, and the OSM
   tracks without station names and stop tags, so pfaedle snaps each stop to the
   track under it. `tracks.extra_pairs` adds pairs never observed (special routes,
   e.g. the Moorkamp curve Schlump Gl. 2 -> Christuskirche); an optional
   `extra_pairs` list in the observed file does the same.
4. pfaedle, with snapping limited to 3 m (the default 100 m picks neighbouring tracks).
5. `export.py`: checks each shape (end more than 2.5 m from the stop, reversal,
   detour, nothing drawn), reports observed pairs with an unplaced platform and
   platforms of a station placed more than 40 m further apart than observed,
   and writes the result. A result with more issues than
   the previous file is not written unless `FORCE=1`.
   With `tracks.route_check` in the region file, `route.py` also routes each pair
   on the OSM tracks (no reversal between two stops; start or end may move to
   another track within 20 m at a penalty). A pfaedle shape that is missing or
   reverses is replaced by the routed path (`source: "router"`). `notes` lists
   replaced shapes, routed paths that start or end on another track than the
   placed platform (`platform_track`) and pfaedle shapes more than 30 m off the
   routed path (`router_differs`); notes do not count as issues.
   `platform_offset` notes a platform whose observed point lies more than 10 m
   across from its OSM track, or more than 3 m while another track is at least
   1.5 m closer: probably placed on the wrong track.

```
OBSERVED=/path/to/observed.json WORK=/path/to/tracks_work tracks/build.sh
```

Output `tracks.json`: `osm_base`, `generated_at`, `attribution`, `platforms`
(station, platform, stop point, OSM way), `tracks` (one per platform pair:
stations, platforms, `lines`, `special`, `length_m`, `source`, `coordinates` as
`[lon, lat]`), `issues` and `notes`. The geometry is OpenStreetMap data (ODbL): maps
using it must credit "© OpenStreetMap contributors".

### Ways of trains nationwide

`tracks/rail_network.py` finds the way between two stops on the railway lines of
OpenStreetMap, for maps of trains whose platform is not known or does not matter.
It is independent of the platform tracks above and needs only `osmium`
(`pip install osmium`) and an extract such as `germany-latest.osm.pbf` from
Geofabrik:

```
python tracks/rail_network.py build germany-latest.osm.pbf network.sqlite
python loggers/train_trips.py pairs > pairs.json    # pairs of stops of the running service
python tracks/rail_network.py route network.sqlite pairs.json routes.sqlite
```

The fastest way is taken, by `maxspeed` and the top speed of the kind of train,
without reversing and with `railway:preferred_direction` where tagged. Pairs in
`routes.sqlite` are not routed again. Both commands report sizes and times, `route`
also pairs without a way, with a long detour or a reversal. The real way of a
diverted train is not known.

## Findings

- DELFI GTFS-RT trip IDs match the static DELFI export of the same week.
- For DB rail lines (S-Bahn, RE, RB) the static `trip_short_name` is the train
  number, zero-padded (`011546` = RE7 11546), the same number SIRI and OpenBoards
  report. For AKN the static number loses the leading 2 of six-digit numbers
  (`068157` for 268157); `train_number_prefix_fix` in the region file restores
  it (checked against SIRI on 23.11.2026: 290 of 309 trips, none different).
- Hamburg U-Bahn trips carry the Hochbahn train number in SIRI as `sbskop.NNNNNN`;
  replacement or swapped trains run with +7000 (hour + 70).
- Some stations have two EVA numbers (main line and S-Bahn, e.g. Hamburg Hbf
  8002549/8098549); OpenStation lists both.
- SIRI ET feeds change about every 5 minutes, the DELFI GTFS-RT feed about every minute.
- DELFI GTFS-RT keeps finished trips for some minutes and then marks their
  remaining stops SKIPPED. The DELFI logger ignores skips seen more than 120 s
  after a trip's last known departure.
- On a platform change SIRI ET lists the stop twice: cancelled at the old
  platform, new at the other one (sometimes with arrival or departure only).
  The SIRI logger counts such a stop as served when another platform of the
  station has a common aimed time.

## Attribution

Timetable and real-time data: DELFI e.V. (via Mobilithek). Station data and
departures: Deutsche Bahn (DB API Marketplace). Track geometry: © OpenStreetMap
contributors (ODbL). Check the licence of each data
set before publishing derived data.

## License

MIT, see `LICENSE`.
