"""Archive the GALDREN database and uploads and verify the resulting snapshot."""

from __future__ import annotations

import argparse
import os
import shutil
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from galdren.backup import backup_database


def snapshot(data: Path, destination: Path, retention_days: int) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=destination) as folder:
        temporary = Path(folder)
        backup_database(data / "orders.db", temporary / "orders.sqlite3")
        uploads = data / "uploads"
        with tarfile.open(temporary / "uploads.tar.gz", "w:gz") as archive:
            archive.add(uploads, arcname="uploads")
        with tarfile.open(temporary / "uploads.tar.gz", "r:gz") as archive:
            for member in archive:
                if member.isfile():
                    with archive.extractfile(member) as content:
                        while content.read(1024 * 1024):
                            pass
                elif not member.isdir():
                    raise ValueError("Unexpected entry in uploads archive")
        published = destination / ("snapshot-" + stamp)
        if published.exists():
            raise FileExistsError(published)
        temporary.rename(published)
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    for entry in destination.glob("snapshot-*"):
        try:
            created = datetime.strptime(entry.name, "snapshot-%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if entry.is_dir() and not entry.is_symlink() and created < cutoff:
            shutil.rmtree(entry)
    return published


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--retention-days", type=int, default=14, choices=range(1, 366), metavar="1-365")
    args = parser.parse_args()
    os.umask(0o077)
    print(snapshot(args.data.resolve(), args.destination.resolve(), args.retention_days))
