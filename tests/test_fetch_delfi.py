import sys
import zipfile
from datetime import date

from conftest import load

fetch_delfi = load("gtfs/fetch_delfi.py", "fetch_delfi")


def run(monkeypatch, tmp_path, *args):
    day = date.today().strftime("%Y%m%d")  # noqa: DTZ011 - as fetch_delfi
    monkeypatch.setenv("DELFI_GTFS_URL", "https://example.org/{date}.zip")
    monkeypatch.setattr(fetch_delfi, "exists", lambda url: day in url)
    downloads = []

    def download(url, target):
        downloads.append(url)
        with zipfile.ZipFile(target, "w") as z:
            z.writestr("agency.txt", "agency_id\n")

    def filter_run(cmd, check):
        part = tmp_path / cmd[-3]
        (part).mkdir(parents=True)
        (part / "routes.txt").write_text("route_id\n")

    monkeypatch.setattr(fetch_delfi, "download", download)
    monkeypatch.setattr(fetch_delfi.subprocess, "run", filter_run)
    monkeypatch.setattr(
        sys, "argv", ["fetch_delfi.py", "--region", "regions/hamburg.json", "--out", str(tmp_path), *args]
    )
    fetch_delfi.main()
    return day, downloads


def test_keep_full_stores_and_prunes(monkeypatch, tmp_path):
    (tmp_path / "delfi_gtfs_20200101.zip").write_bytes(b"")
    (tmp_path / "delfi_gtfs_20200108.zip").write_bytes(b"")
    day, downloads = run(monkeypatch, tmp_path, "--keep-full", "2")
    assert len(downloads) == 1
    assert (tmp_path / f"hamburg_gtfs_{day}.zip").exists()
    assert sorted(p.name for p in tmp_path.glob("delfi_gtfs_*.zip")) == [
        "delfi_gtfs_20200108.zip",
        f"delfi_gtfs_{day}.zip",
    ]


def test_without_keep_full_nothing_full_is_kept(monkeypatch, tmp_path):
    day, _ = run(monkeypatch, tmp_path)
    assert (tmp_path / f"hamburg_gtfs_{day}.zip").exists()
    assert not list(tmp_path.glob("delfi_gtfs_*.zip"))


def test_region_stored_full_missing_downloads_full_only(monkeypatch, tmp_path):
    day = date.today().strftime("%Y%m%d")  # noqa: DTZ011 - as fetch_delfi
    (tmp_path / f"hamburg_gtfs_{day}.zip").write_bytes(b"old")
    _, downloads = run(monkeypatch, tmp_path, "--keep-full", "1")
    assert len(downloads) == 1
    assert (tmp_path / f"hamburg_gtfs_{day}.zip").read_bytes() == b"old"
    assert (tmp_path / f"delfi_gtfs_{day}.zip").exists()
