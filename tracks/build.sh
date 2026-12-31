#!/usr/bin/env bash
# Build the platform-pair tracks: OSM extract, platform placement, pfaedle, checks.
#
# Settings (environment):
#   OBSERVED       observed platform pairs (JSON, e.g. from ubahnkarte tools/export_tracks_input.py), required
#   WORK           working directory (default ./tracks_work)
#   OUT            result file (default $WORK/tracks.json; an existing one counts as previous result)
#   REGION         region file (default regions/hamburg.json)
#   OSM_JSON       use this extract instead of downloading one (optional)
#   PFAEDLE_IMAGE  pfaedle Docker image (default ghcr.io/ad-freiburg/pfaedle)
#   FORCE          1: write the result even if it has more issues than the previous one
set -euo pipefail
cd "$(dirname "$0")/.."

: "${OBSERVED:?OBSERVED must be set}"
WORK=${WORK:-tracks_work}
OUT=${OUT:-$WORK/tracks.json}
REGION=${REGION:-regions/hamburg.json}
PFAEDLE_IMAGE=${PFAEDLE_IMAGE:-ghcr.io/ad-freiburg/pfaedle}
mkdir -p "$WORK"
WORK=$(cd "$WORK" && pwd)

if [ -n "${OSM_JSON:-}" ]; then
    cp "$OSM_JSON" "$WORK/osm.json"
else
    python3 tracks/fetch_osm.py "$WORK/osm.json" --region "$REGION"
fi
assign_args=(--railway "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("tracks", {}).get("railway", "subway"))' "$REGION")")
if python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("tracks", {}).get("weak_track_ref") else 1)' "$REGION"; then
    assign_args+=(--weak-track-ref)
fi
python3 tracks/assign_platforms.py "$WORK/osm.json" "$OBSERVED" "$WORK/assign.json" "${assign_args[@]}"
python3 tracks/pfaedle_input.py "$WORK/osm.json" "$OBSERVED" "$WORK/assign.json" "$WORK" --region "$REGION"

# Stops must snap to the track under them, not to a neighbouring one (pfaedle allows 100 m by default).
rm -rf "$WORK/pfaedle_out"
docker run --rm -v "$WORK:/data" -w /data "$PFAEDLE_IMAGE" \
    -D -m subway -x /data/tracks.osm -i /data/pairs_gtfs.zip -o /data/pfaedle_out \
    -P $'[tram, subway]\nosm_max_snap_distance: 3\nosm_max_station_cand_distance: 3\nrouting_station_move_penalty_fac: 1'

args=()
[ -f "$OUT" ] && args+=(--previous "$OUT")
[ "${FORCE:-0}" = 1 ] && args+=(--force)
python3 tracks/export.py "$WORK/pfaedle_out" "$WORK/osm.json" "$OBSERVED" "$WORK/assign.json" "$OUT.new" \
    --region "$REGION" ${args[@]+"${args[@]}"}
mv "$OUT.new" "$OUT"
echo "written: $OUT"
