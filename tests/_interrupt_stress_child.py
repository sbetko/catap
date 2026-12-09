"""Child process helper for test_interrupt_stress.py.

Usage: python _interrupt_stress_child.py KIND CALL TRIALS DIR

Records real captures with KIND ``single`` (``record_system_audio``) or
``multitrack`` (``record_multitrack`` on the two audio processes with the
lowest PIDs). In each of TRIALS trials, one SIGINT is sent at a random delay
after CALL (``start`` or ``stop``) begins, and the session is then recovered
through the public API: ``stop()`` if it is still recording, then ``close()``
while ``needs_cleanup`` is true. Every destination starts with placeholder
content, so each output ends up ``new`` (replaced by a recording), ``earlier``
(untouched), or ``missing``. Prints one JSON object describing the trials.
"""

from __future__ import annotations

import faulthandler
import json
import os
import random
import signal
import statistics
import sys
import threading
import time
from pathlib import Path
from types import CodeType, FrameType
from typing import Any

from catap import (
    AudioProcess,
    list_audio_devices,
    list_audio_processes,
    list_audio_taps,
    record_multitrack,
    record_system_audio,
)

_EARLIER_CONTENT = b"earlier content"
_CALIBRATION_CALLS = 5
_RECORD_SECONDS = 0.05
_CLOSE_ATTEMPTS = 3
_SETTLE_SECONDS = 1.0
_TRIAL_TIMEOUT_SECONDS = 30.0


class _SigintGate:
    """SIGINT handler that raises KeyboardInterrupt only inside one call.

    A signal that arrives before the call is entered or after it returns is
    dropped, so it cannot interrupt the recovery and the trial is not counted.
    """

    def __init__(self) -> None:
        self.target: CodeType | None = None
        self.landed = False

    def __call__(self, signum: int, frame: FrameType | None) -> None:
        while frame is not None and frame.f_code is not self.target:
            frame = frame.f_back
        if frame is not None:
            self.landed = True
            raise KeyboardInterrupt


def _core_audio_objects() -> set[str]:
    """Taps and devices visible to this process, including its private ones."""
    return {f"tap {tap.name} {tap.uid}" for tap in list_audio_taps()} | {
        f"device {device.name} {device.uid}" for device in list_audio_devices()
    }


def _leaked_objects(before: set[str]) -> list[str]:
    """Taps and devices that appeared since ``before`` and still exist.

    The tap list can still show a tap for a few milliseconds after
    AudioHardwareDestroyProcessTap returns, so a leftover counts only if it
    is still listed after ``_SETTLE_SECONDS``.
    """
    deadline = time.monotonic() + _SETTLE_SECONDS
    leaked = _core_audio_objects() - before
    while leaked and time.monotonic() < deadline:
        time.sleep(0.01)
        leaked = _core_audio_objects() - before
    return sorted(leaked)


def _output_state(path: Path) -> str:
    if not path.exists():
        return "missing"
    return "earlier" if path.read_bytes() == _EARLIER_CONTENT else "new"


def _trial(
    gate: _SigintGate,
    kind: str,
    call: str,
    directory: Path,
    processes: list[AudioProcess],
    delay: float | None,
) -> dict[str, Any]:
    """Run one capture, interrupting ``call`` after ``delay`` unless it is None."""
    # A hung trial dumps every thread's stack and exits, so the parent's
    # failure message shows where it hung.
    faulthandler.dump_traceback_later(_TRIAL_TIMEOUT_SECONDS, exit=True)
    threads_before = set(threading.enumerate())
    objects_before = _core_audio_objects()
    directory.mkdir(parents=True)
    outputs = [
        directory / f"track-{index}.wav"
        for index in range(2 if kind == "multitrack" else 1)
    ]
    for path in outputs:
        path.write_bytes(_EARLIER_CONTENT)
    session = (
        record_multitrack(processes, output_paths=outputs)
        if kind == "multitrack"
        else record_system_audio(outputs[0])
    )
    if call == "stop":
        session.start()
        time.sleep(_RECORD_SECONDS)

    raised: list[str] = []
    timer = None
    if delay is not None:
        timer = threading.Timer(delay, os.kill, (os.getpid(), signal.SIGINT))
        timer.start()
    gate.target, gate.landed = getattr(type(session), call).__code__, False
    started = time.perf_counter()
    try:
        getattr(session, call)()
    except BaseException as exc:
        raised.append(type(exc).__name__)
    finally:
        gate.target = None
    duration = time.perf_counter() - started
    if timer is not None:
        timer.join()

    recording_after_call = session.is_recording
    if recording_after_call:
        try:
            session.stop()
        except BaseException as exc:
            raised.append(type(exc).__name__)
    close_calls = 0
    while session.needs_cleanup and close_calls < _CLOSE_ATTEMPTS:
        close_calls += 1
        try:
            session.close()
        except BaseException as exc:
            raised.append(type(exc).__name__)

    leaked_objects = _leaked_objects(objects_before)
    return {
        "landed": gate.landed,
        "duration": duration,
        "raised": raised,
        "recording_after_call": recording_after_call,
        "close_calls": close_calls,
        "needs_cleanup": session.needs_cleanup,
        "recording": session.is_recording,
        "threads": sorted(
            thread.name for thread in set(threading.enumerate()) - threads_before
        ),
        "leaked_objects": leaked_objects,
        "outputs": [_output_state(path) for path in outputs],
        "staging": sorted(
            path.name for path in directory.iterdir() if path.name.startswith(".")
        ),
    }


def main(kind: str, call: str, trials: int, base: Path) -> None:
    gate = _SigintGate()
    signal.signal(signal.SIGINT, gate)
    # The lowest PIDs belong to system daemons that keep running for the whole
    # test, so every trial can tap the same two processes.
    processes = sorted(list_audio_processes(), key=lambda process: process.pid)[:2]

    def run(name: str, delay: float | None) -> dict[str, Any]:
        return _trial(gate, kind, call, base / name, processes, delay)

    # Using 2x the median duration lets signals reach the end of
    # slower-than-usual calls (where stop() publishes) without letting a single
    # slow calibration call skew the window.
    window = 2 * statistics.median(
        run(f"calibration-{index}", None)["duration"]
        for index in range(_CALIBRATION_CALLS)
    )
    results = [run(str(index), random.uniform(0, window)) for index in range(trials)]
    # catap's exit hook retries any cleanup a failed trial left behind, and
    # that retry is not part of a trial.
    faulthandler.cancel_dump_traceback_later()
    json.dump({"window": window, "trials": results}, sys.stdout)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]), Path(sys.argv[4]))
