#!/bin/sh
# Repack the logs of finished days (<prefix>_YYYYMMDD.jsonl.gz, UTC day) as
# .jsonl.zst. Each logger append is its own gzip member, so consecutive
# snapshots are compressed alone; zstd with a long window shrinks a day by 20-40x.
# The .gz is removed only after both decompress to the same bytes.
#
# Usage: scripts/archive.sh DIR [DIR ...]
# Read back: zstd -dc --long=27 FILE.jsonl.zst
set -eu

[ $# -gt 0 ] || { echo "usage: $0 DIR [DIR ...]" >&2; exit 2; }
command -v zstd >/dev/null || { echo "zstd is not installed" >&2; exit 1; }

today=$(date -u +%Y%m%d)
status=0

for dir in "$@"; do
    for gz in "$dir"/*_[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9].jsonl.gz; do
        [ -f "$gz" ] || continue
        day=${gz%.jsonl.gz}
        day=${day##*_}
        [ "$day" -lt "$today" ] || continue
        zst=${gz%.gz}.zst
        tmp=$zst.tmp
        if [ -e "$zst" ]; then
            echo "$zst: exists, $gz kept" >&2
            status=1
            continue
        fi
        if ! gzip -dc "$gz" | zstd -q -19 --long=27 -T0 -o "$tmp" -f; then
            echo "$gz: packing failed" >&2
            rm -f "$tmp"
            status=1
            continue
        fi
        if [ "$(gzip -dc "$gz" | sha256sum)" = "$(zstd -dc --long=27 "$tmp" | sha256sum)" ]; then
            mv "$tmp" "$zst"
            touch -r "$gz" "$zst"
            echo "$gz: $(du -k "$gz" | cut -f1) KB -> $(du -k "$zst" | cut -f1) KB"
            rm "$gz"
        else
            echo "$gz: check failed, kept" >&2
            rm -f "$tmp"
            status=1
        fi
    done
done
exit $status
