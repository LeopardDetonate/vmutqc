# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""The local launcher tears down its sibling processes on exit or startup failure."""

import sys
from pathlib import Path

import pytest

from quant_platform.launch import run_processes


def test_launcher_propagates_process_failure() -> None:
    assert run_processes([([sys.executable, "-c", "raise SystemExit(7)"], None)]) == 7


def test_launcher_rejects_unavailable_command(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        run_processes(
            [
                ([sys.executable, "-c", "import time; time.sleep(30)"], None),
                ([str(tmp_path / "missing-command")], None),
            ]
        )
