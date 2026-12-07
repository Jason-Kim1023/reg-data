"""Private Xvfb for a headed Playwright session.

The worker starts this display itself. It does not attach to a desktop session
and it does not call an external automation service.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def private_xvfb() -> Iterator[str]:
    """Start Xvfb on a free display and point this process at it for the block."""
    if shutil.which("Xvfb") is None:
        raise RuntimeError(
            "Headed Playwright needs Xvfb on PATH. The worker starts that display. "
            "It does not attach to a desktop session."
        )
    number = next(
        (candidate for candidate in range(99, 120) if not Path(f"/tmp/.X11-unix/X{candidate}").exists()),
        None,
    )
    if number is None:
        raise RuntimeError("no free X display for Xvfb")
    process = subprocess.Popen(
        ["Xvfb", f":{number}", "-screen", "0", "1280x1024x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    previous = os.environ.get("DISPLAY")
    os.environ["DISPLAY"] = f":{number}"
    try:
        socket = Path(f"/tmp/.X11-unix/X{number}")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if socket.exists():
                break
            if process.poll() is not None:
                raise RuntimeError("Xvfb exited before the display was ready")
            time.sleep(0.05)
        else:
            raise RuntimeError("Xvfb did not open a display")
        yield f":{number}"
    finally:
        if previous is None:
            os.environ.pop("DISPLAY", None)
        else:
            os.environ["DISPLAY"] = previous
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
