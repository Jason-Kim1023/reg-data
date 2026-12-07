"""Pidfile ensure: one background worker, safe to call again."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from regintel.config import repo_root
from regintel.runtime.supervise import (
    clear_pidfile,
    default_log,
    default_pidfile,
    ensure_worker,
    pid_is_worker,
    read_pid,
    worker_command,
    write_pidfile,
)


def _sleeper() -> list[str]:
    # The extra arguments are how pid_is_worker recognizes the process.
    return [sys.executable, "-c", "import time; time.sleep(60)", "regintel", "worker"]


def _stop(pid: int) -> None:
    try:
        os.kill(pid, 15)
    except OSError:
        return
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    os.kill(pid, 9)


def test_ensure_launches_the_package_main():
    command = worker_command(Path("/tmp/regintel-worker.pid"), worker_id="box")
    assert command[1:4] == ["-m", "regintel", "worker"]
    completed = subprocess.run(
        [sys.executable, "-m", "regintel.cli", "tools"],
        cwd=repo_root(),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert '"command": "schema"' in completed.stdout


def test_default_paths_are_persistent_workspace_files(monkeypatch):
    monkeypatch.delenv("REGINTEL_STATE_DIR", raising=False)
    monkeypatch.delenv("REGINTEL_WORKER_PIDFILE", raising=False)
    monkeypatch.delenv("REGINTEL_WORKER_LOG", raising=False)
    pidfile = default_pidfile()
    log_path = default_log()
    root = Path("/workspace") if Path("/workspace").is_dir() else repo_root()
    assert pidfile == root / "regintel" / "worker.pid"
    assert log_path == root / "regintel" / "worker.log"
    forbidden = {"dist", "build", "out", "target", ".cache"}
    assert forbidden.isdisjoint(pidfile.parts)
    assert forbidden.isdisjoint(log_path.parts)


def test_ensure_starts_once_and_replaces_a_dead_pid(tmp_path: Path):
    pidfile = tmp_path / "worker.pid"
    log_path = tmp_path / "worker.log"
    first = ensure_worker(pidfile=pidfile, log_path=log_path, command=_sleeper())
    try:
        assert first["status"] == "started"
        assert pid_is_worker(first["pid"])
        second = ensure_worker(pidfile=pidfile, log_path=log_path, command=_sleeper())
        assert second == {"status": "running", "pid": first["pid"]}
        _stop(first["pid"])
        assert read_pid(pidfile) == first["pid"]
        assert pid_is_worker(first["pid"]) is False
        third = ensure_worker(pidfile=pidfile, log_path=log_path, command=_sleeper())
        assert third["status"] == "started"
        assert third["pid"] != first["pid"]
        assert pid_is_worker(third["pid"])
    finally:
        current = read_pid(pidfile)
        if current is not None:
            _stop(current)


def test_unrelated_live_pid_is_not_treated_as_the_worker(tmp_path: Path):
    pidfile = tmp_path / "worker.pid"
    write_pidfile(pidfile, os.getpid())
    assert pid_is_worker(os.getpid()) is False
    started = ensure_worker(pidfile=pidfile, log_path=tmp_path / "worker.log", command=_sleeper())
    try:
        assert started["status"] == "started"
        assert started["pid"] != os.getpid()
    finally:
        _stop(started["pid"])


def test_sigterm_removes_the_pidfile(tmp_path: Path):
    pidfile = tmp_path / "worker.pid"
    code = (
        "import time\n"
        "from pathlib import Path\n"
        "from regintel.runtime.supervise import adopt_pidfile\n"
        f"adopt_pidfile(Path({str(pidfile)!r}))\n"
        "time.sleep(30)\n"
    )
    process = subprocess.Popen([sys.executable, "-c", code])
    try:
        for _ in range(50):
            if read_pid(pidfile) == process.pid:
                break
            time.sleep(0.05)
        assert read_pid(pidfile) == process.pid
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    assert read_pid(pidfile) is None


def test_clear_pidfile_keeps_a_replacement(tmp_path: Path):
    pidfile = tmp_path / "worker.pid"
    write_pidfile(pidfile, 111)
    clear_pidfile(pidfile, 222)
    assert read_pid(pidfile) == 111
    clear_pidfile(pidfile, 111)
    assert read_pid(pidfile) is None


def test_garbage_pidfile_starts_a_worker(tmp_path: Path):
    pidfile = tmp_path / "worker.pid"
    pidfile.write_text("not-a-pid\n", encoding="utf-8")
    started = ensure_worker(pidfile=pidfile, log_path=tmp_path / "worker.log", command=_sleeper())
    try:
        assert started["status"] == "started"
        assert read_pid(pidfile) == started["pid"]
    finally:
        _stop(started["pid"])


@pytest.mark.parametrize("name", ["dist", "build", "out", "target", ".cache"])
def test_state_dir_override_is_honored(monkeypatch, tmp_path: Path, name: str):
    chosen = tmp_path / "state"
    monkeypatch.setenv("REGINTEL_STATE_DIR", str(chosen))
    monkeypatch.delenv("REGINTEL_WORKER_PIDFILE", raising=False)
    assert default_pidfile() == chosen / "worker.pid"
    assert name not in default_pidfile().parts
