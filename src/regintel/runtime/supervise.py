"""Pidfile convenience for the test box.

Production liveness is systemd (`deploy/regintel-worker.service`, Restart=always).
`--ensure` is safe to call from a keep-alive on the current test box and is not
part of the VM design. The box can sleep and be replaced; this helper only
restarts a dead pid. Onboard state stays in Postgres and the object store.

The first deploy is a Linux box that sleeps and is sometimes replaced. Only
`/workspace` survives a new image, so the pidfile and log live there. Postgres
and the object store hold the onboard. `--ensure` is safe to call on a timer:
it starts a worker when the pidfile is missing, the pid is dead, or the pid
was reused by something else.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from regintel.config import repo_root

STATE_DIRNAME = "regintel"


def state_dir() -> Path:
    """Persistent directory. Never a build, dist, out, target, or cache path."""
    override = os.environ.get("REGINTEL_STATE_DIR")
    if override:
        return Path(override)
    workspace = Path("/workspace")
    if workspace.is_dir():
        return workspace / STATE_DIRNAME
    return repo_root() / STATE_DIRNAME


def default_pidfile() -> Path:
    override = os.environ.get("REGINTEL_WORKER_PIDFILE")
    if override:
        return Path(override)
    return state_dir() / "worker.pid"


def default_log() -> Path:
    override = os.environ.get("REGINTEL_WORKER_LOG")
    if override:
        return Path(override)
    return state_dir() / "worker.log"


def read_pid(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        pid = int(raw)
    except ValueError:
        return None
    if pid <= 0:
        return None
    return pid


def _argv(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
    except OSError:
        return None
    return [part.decode("utf-8", "replace") for part in raw if part]


def pid_is_worker(pid: int) -> bool:
    """True when `pid` is alive and its argv is `regintel worker`.

    Matches `python -m regintel.cli worker` and a test double that passes
    `regintel` and `worker` as their own arguments. A path that merely
    contains those words is not a match.
    """
    # A process that has forked but not exec'd yet has an empty cmdline. Under
    # load that window is long enough for a single read to say the pid is not
    # the worker. Wait only while the process is alive and the cmdline is empty.
    deadline = time.monotonic() + 2.0
    while True:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        tokens = _argv(pid)
        if tokens is None:
            return False
        if tokens:
            if "worker" not in tokens:
                return False
            return any(Path(token).name in {"regintel", "regintel.cli"} for token in tokens)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def write_pidfile(path: Path, pid: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(f"{pid}\n", encoding="utf-8")
    temporary.replace(path)


def clear_pidfile(path: Path, pid: int) -> None:
    """Remove the pidfile only when it still names this process."""
    if read_pid(path) == pid:
        path.unlink(missing_ok=True)


def adopt_pidfile(path: Path) -> None:
    """Record the current process and drop the file when it exits.

    SIGTERM and SIGINT skip atexit, so the handler removes the pidfile before
    the default action stops the process. A stale file would make `--ensure`
    treat a dead worker as live until the pid was reused.
    """
    import atexit
    import signal

    write_pidfile(path, os.getpid())
    atexit.register(clear_pidfile, path, os.getpid())

    def _handle(signum, _frame) -> None:
        clear_pidfile(path, os.getpid())
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)


def worker_command(pidfile: Path, worker_id: str | None = None) -> list[str]:
    # `python -m regintel` loads src/regintel/__main__.py. `python -m regintel.cli`
    # also works (cli/__main__.py). The package has no other launcher.
    command = [sys.executable, "-m", "regintel", "worker", "--pidfile", str(pidfile)]
    if worker_id:
        command.extend(["--id", worker_id])
    return command


def _lock(path: Path):
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def ensure_worker(
    *,
    pidfile: Path | None = None,
    log_path: Path | None = None,
    command: list[str] | None = None,
    worker_id: str | None = None,
) -> dict:
    """Start the worker in its own session when the pidfile is not a live worker.

    Returns `{"status": "running"|"started", "pid": int}`. A second call while
    the first process is alive does not start another one.
    """
    pidfile = pidfile or default_pidfile()
    log_path = log_path or default_log()
    command = command or worker_command(pidfile, worker_id)
    lock_handle = _lock(pidfile.with_suffix(".lock"))
    try:
        current = read_pid(pidfile)
        if current is not None and pid_is_worker(current):
            return {"status": "running", "pid": current}
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = log_path.open("ab", buffering=0)
        try:
            process = subprocess.Popen(
                command,
                cwd=str(repo_root()),
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            log_handle.close()
        write_pidfile(pidfile, process.pid)
        return {"status": "started", "pid": process.pid}
    finally:
        lock_handle.close()


def ensure_report(**kwargs) -> str:
    return json.dumps(ensure_worker(**kwargs))
