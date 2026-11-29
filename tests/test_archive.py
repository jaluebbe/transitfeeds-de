import gzip
import shutil
import subprocess
from datetime import datetime, timezone

import pytest

from conftest import ROOT

pytestmark = pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")


def _log(path, lines):
    for line in lines:  # one gzip member per append, like the loggers
        with gzip.open(path, "at", encoding="utf-8") as f:
            f.write(line + "\n")


def test_finished_days_are_repacked_and_today_is_kept(tmp_path):
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    lines = [f'{{"ts":{i},"journeys":[]}}' for i in range(50)]
    _log(tmp_path / "siri_20261128.jsonl.gz", lines)
    _log(tmp_path / f"siri_{today}.jsonl.gz", lines[:2])

    run = subprocess.run(
        [ROOT / "scripts/archive.sh", tmp_path], capture_output=True, text=True
    )

    assert run.returncode == 0, run.stderr
    assert not (tmp_path / "siri_20261128.jsonl.gz").exists()
    unpacked = subprocess.run(
        ["zstd", "-dc", "--long=27", tmp_path / "siri_20261128.jsonl.zst"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert unpacked.splitlines() == lines
    assert (tmp_path / f"siri_{today}.jsonl.gz").exists()


def test_existing_archive_is_not_overwritten(tmp_path):
    _log(tmp_path / "trips_20261127.jsonl.gz", ['{"ts":1}'])
    (tmp_path / "trips_20261127.jsonl.zst").write_bytes(b"old")

    run = subprocess.run([ROOT / "scripts/archive.sh", tmp_path], capture_output=True)

    assert run.returncode == 1
    assert (tmp_path / "trips_20261127.jsonl.gz").exists()
    assert (tmp_path / "trips_20261127.jsonl.zst").read_bytes() == b"old"
