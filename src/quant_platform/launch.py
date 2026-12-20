# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Start the local workspace processes together; Ctrl+C stops them together."""

import argparse
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path


def _signal_group(process: subprocess.Popen[bytes], sig: signal.Signals) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, sig)


def run_processes(commands: list[tuple[list[str], dict[str, str] | None]]) -> int:
    """Fail together and clean up child process groups, including npm descendants."""
    if not commands:
        raise ValueError("At least one workspace process is required")
    processes: list[subprocess.Popen[bytes]] = []
    try:
        for command, env in commands:
            processes.append(subprocess.Popen(command, env=env, start_new_session=True))
        while True:
            for process in processes:
                code = process.poll()
                if code is not None:
                    print("A workspace process exited; stopping the workspace.", file=sys.stderr)
                    return code if code > 0 else 1
            time.sleep(0.25)
    except KeyboardInterrupt:
        return 0
    finally:
        for process in processes:
            _signal_group(process, signal.SIGINT)
        deadline = time.monotonic() + 5
        for process in processes:
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=max(0, deadline - time.monotonic()))
        for process in processes:
            _signal_group(process, signal.SIGKILL)
            process.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-worker", action="store_true", help="Start without background jobs")
    parser.add_argument("--built", action="store_true", help="Serve prebuilt frontend without Node")
    args = parser.parse_args()
    if args.built and not Path("frontend/dist/index.html").is_file():
        parser.exit(1, "Run npm --prefix frontend run build first.\n")
    if not args.built and not Path("frontend/node_modules/.bin/vite").is_file():
        parser.exit(1, "Run npm --prefix frontend ci from the project root first.\n")
    # The frontend does not need provider credentials. Keep its inherited
    # environment small; it still runs as the same local OS user.
    frontend_env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "XDG_CONFIG_HOME")
        if key in os.environ
    }
    commands: list[tuple[list[str], dict[str, str] | None]] = [
        (
            [
                sys.executable,
                "-m",
                "uvicorn",
                "quant_platform.api:app",
                "--host",
                "127.0.0.1",
                "--port",
                "5173" if args.built else "8000",
            ],
            {**os.environ, "QUANT_SERVE_FRONTEND": "1" if args.built else "0"},
        ),
    ]
    if not args.built:
        commands.append((["npm", "--prefix", "frontend", "run", "dev"], frontend_env))
    if not args.no_worker:
        commands.append(([sys.executable, "-m", "quant_platform.worker"], None))
    print("Workspace: http://127.0.0.1:5173 (Ctrl+C stops all processes)", flush=True)
    try:
        code = run_processes(commands)
    except OSError:
        parser.exit(1, "Could not start a workspace process; check Node and dependencies.\n")
    else:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
