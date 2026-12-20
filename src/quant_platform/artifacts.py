# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Local research outputs; publish complete files without overwriting."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def write_private(path: Path, content: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Same-directory temporary file + atomic, exclusive publication on Linux.
    # Backups and readers see either a complete immutable artifact or no artifact.
    with NamedTemporaryFile(dir=path.parent, prefix=".partial-", delete=False) as file:
        temporary = Path(file.name)
    try:
        temporary.write_text(content, encoding="utf-8")
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
