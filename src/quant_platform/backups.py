"""Private local snapshots; never overwrite or delete prior backups."""

import fcntl
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from quant_platform.data.alfred import DATABASE as ALFRED_DATABASE
from quant_platform.data.eodhd_archive import ARCHIVE_DATABASE

DATABASES = (
    "market.sqlite",
    "registry.sqlite",
    "manual-portfolios.sqlite",
    "simulated-portfolios.sqlite",
    "operations.sqlite",
    "fx.sqlite",
    "information.sqlite",
    "sources.sqlite",
    "economic.sqlite",
    ARCHIVE_DATABASE,
    ALFRED_DATABASE,
)


def backup_names(data_dir: Path) -> list[str]:
    return sorted(
        (
            p.name
            for p in (data_dir / "backups").glob("backup-*")
            if p.is_dir() and not p.is_symlink()
        ),
        reverse=True,
    )


def _copy_artifacts(data_dir: Path, artifacts_dir: Path, stage: Path) -> None:
    # Allowlist immutable archive/frozen-input formats; never copy credentials,
    # lock files, reports, temporary files or arbitrary project content.
    raw = data_dir / "raw"
    for path in raw.glob("*/*/*"):
        if path.name == "symbol.txt" or re.fullmatch(
            r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z\.[a-z0-9]+", path.name
        ):
            _copy_file(path, raw, stage / "raw")
    statements = data_dir / "statements"
    for path in statements.glob("statement-*.json"):
        _copy_file(path, statements, stage / "statements")
    for path in [
        *artifacts_dir.glob("experiment-*.json"),
        *artifacts_dir.glob("run-*.json"),
        *(
            path
            for path in (artifacts_dir / "paper-previews").glob("*.json")
            if re.fullmatch(r"[0-9a-f]{64}\.json", path.name)
        ),
        *(artifacts_dir / "experiments").glob("*.json"),
        *(
            path
            for path in (artifacts_dir / "financial-snapshots").glob("*.json")
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", path.name)
        ),
    ]:
        _copy_file(path, artifacts_dir, stage / "artifacts")


def _copy_file(path: Path, root: Path, target: Path) -> None:
    if path.is_file() and path.resolve() == path.absolute():
        destination = target / path.relative_to(root)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        destination.chmod(0o600)


def backup_local(
    data_dir: Path, artifacts_dir: Path, *, minimum_interval: timedelta | None = None
) -> str | None:
    """Publish only complete snapshots. Consistency is per database, not global."""
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = data_dir / "backups"
    root.mkdir(mode=0o700, exist_ok=True)
    with (root / ".lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = datetime.now(UTC)
        names = backup_names(data_dir)
        if minimum_interval is not None and names:
            latest = root / names[0]
            age = now - datetime.fromtimestamp(latest.stat().st_mtime, UTC)
            if age < minimum_interval:
                return None
        sources = [data_dir / name for name in DATABASES if (data_dir / name).is_file()]
        name = f"backup-{now:%Y%m%dT%H%M%S.%fZ}-{uuid4().hex[:8]}"
        with TemporaryDirectory(dir=root, prefix=".partial-") as temporary:
            stage = Path(temporary) / name
            stage.mkdir(mode=0o700)
            for source in sources:
                with (
                    closing(
                        sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
                    ) as src,
                    closing(sqlite3.connect(stage / source.name)) as dst,
                ):
                    src.backup(dst)
                    if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise ValueError("Backup integrity check failed")
                (stage / source.name).chmod(0o600)
            _copy_artifacts(data_dir, artifacts_dir, stage)
            if not any(stage.iterdir()):
                return None
            stage.rename(root / name)
        return name
