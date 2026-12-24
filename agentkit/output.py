"""Run a command list with shell=False, capping output WHILE reading, with a timeout and a
process-tree kill. Never raises. Formatting (head + tail, spill file, redaction) lives in
format_output so the order is explicit: capture -> redact the whole capture -> save -> cut.

Memory is bounded by max_bytes: output beyond it is never kept, and the process tree is killed.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass

CHUNK = 65536
POLL_S = 0.05
KILL_WAIT_S = 5
READER_GRACE_S = 2


@dataclass
class Captured:
    exit_code: int | None  # None if it never started or was killed before reporting
    timed_out: bool
    overflowed: bool
    data: bytes             # at most max_bytes
    total_bytes: int        # bytes seen (may exceed len(data))
    stream_left_open: bool  # a (grand)child kept the pipe open after we stopped waiting
    error: str = ""         # launch failure, as a short message (exception TYPE only)


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
            subprocess.run([taskkill, "/T", "/F", "/PID", str(proc.pid)], shell=False,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=KILL_WAIT_S)
        else:
            os.killpg(proc.pid, signal.SIGKILL)  # the child leads its own session
    except Exception:  # noqa: BLE001 - fall through to the direct kill
        pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


def capture(argv: list[str], cwd: str, env: dict[str, str], timeout_s: float,
            max_bytes: int) -> Captured:
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, shell=False, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kwargs)
    except Exception as e:  # noqa: BLE001
        return Captured(None, False, False, b"", 0, False, error=f"could not start ({type(e).__name__})")

    buf = bytearray()
    lock = threading.Lock()
    state = {"total": 0}
    overflow = threading.Event()

    def reader() -> None:
        stream = proc.stdout
        assert stream is not None
        try:
            while True:
                chunk = stream.read1(CHUNK)
                if not chunk:
                    return
                with lock:
                    state["total"] += len(chunk)
                    room = max_bytes - len(buf)
                    if room > 0:
                        buf.extend(chunk[:room])
                    if state["total"] > max_bytes:
                        overflow.set()
                        return  # stop reading: nothing beyond the cap is ever held
        except Exception:  # noqa: BLE001 - pipe closed under us after a kill
            return

    t = threading.Thread(target=reader, name="capture-reader", daemon=True)
    t.start()
    deadline = time.monotonic() + timeout_s
    timed_out = False
    while True:
        if overflow.wait(POLL_S):
            _kill_tree(proc)
            break
        if not t.is_alive() and proc.poll() is not None:
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _kill_tree(proc)
            break

    try:
        exit_code = proc.wait(timeout=KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        exit_code = None
    t.join(READER_GRACE_S)
    try:
        if proc.stdout is not None and not t.is_alive():
            proc.stdout.close()
    except Exception:  # noqa: BLE001
        pass
    with lock:
        data, total = bytes(buf), state["total"]
    if timed_out or overflow.is_set():
        exit_code = None
    return Captured(exit_code, timed_out, overflow.is_set(), data, total, t.is_alive())
