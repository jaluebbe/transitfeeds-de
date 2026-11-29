"""Split an event log of older logger versions (alerts_events.jsonl, events.jsonl,
siri[_NAME]_events.jsonl) into the daily files the loggers write now:
<name>_YYYYMMDD.jsonl.gz by the UTC day of "ts", appended to existing ones.

Usage: python scripts/split_events.py DATA_DIR/alerts_events.jsonl [...]
Stop the logger first; the source file is renamed to *.split when done.
"""

import gzip
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


def split(path: Path) -> dict[str, int]:
    by_day: dict[str, list[str]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                ts = json.loads(line)["ts"]
                day = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d")
                by_day.setdefault(day, []).append(line.rstrip("\n"))
    for day, lines in sorted(by_day.items()):
        target = path.with_name(f"{path.stem}_{day}.jsonl.gz")
        with gzip.open(target, "at", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    path.rename(path.with_suffix(path.suffix + ".split"))
    return {day: len(lines) for day, lines in by_day.items()}


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        counts = split(Path(arg))
        print(f"{arg}: {sum(counts.values())} lines in {len(counts)} days")
