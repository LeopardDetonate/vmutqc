#!/usr/bin/env python3
"""Read-only laptop footprint and offline backup integrity check; no secrets or deletion."""

import argparse
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from quant_platform.backups import DATABASES, backup_names


def size(root: Path) -> int:
    return sum(
        path.stat().st_size
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink() and path.resolve() == path.absolute()
    )


def check_backup(path: Path) -> bool:
    valid = True
    checked = 0
    for name in DATABASES:
        database = path / name
        if not database.is_file() or database.is_symlink():
            continue
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            ok = conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        checked += 1
        print(f"{name}: {'ok' if ok else 'FAILED'}")
        valid = valid and ok
    if not checked:
        print("No databases in this backup; restore integrity not established")
    return valid and checked > 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-latest-backup", action="store_true")
    args = parser.parse_args()
    print(f"CPU logical cores: {os.cpu_count()}")
    disk = shutil.disk_usage(Path.cwd())
    print(f"Disk free: {disk.free / 2**30:.2f} GiB of {disk.total / 2**30:.2f} GiB")
    for folder in ("data", "data/backups", "artifacts", ".venv", "frontend/node_modules"):
        print(f"{folder}: {size(Path(folder)) / 2**20:.1f} MiB")
    names = backup_names(Path("data"))
    print(f"Local backups: {len(names)}; latest: {names[0] if names else 'none'}")
    if args.check_latest_backup:
        if not names:
            raise SystemExit("No backup to inspect")
        if not check_backup(Path("data/backups") / names[0]):
            raise SystemExit("Backup integrity check failed")


if __name__ == "__main__":
    main()
