"""Child process helper for test_exit_hook.py.

Usage: python _exit_hook_child.py KIND SCENARIO DIR FRAMES [threads]

Starts recorders on simulated capture engines, feeds FRAMES frames to each
through the real native IOProc, and exits without calling stop() so only
catap's atexit hook can save the recordings.

KIND is ``single``, ``multitrack``, or ``pair`` (two single recorders).
SCENARIO is:

- ``end``: exit normally.
- ``late-close``: leave a generator to close the recorder after exit handlers.
- ``raise``: exit with an uncaught exception.
- ``dropped``: drop every reference to the recorders, then exit.
- ``failed-drain``: do the same after the drain thread exits on a bad timestamp.
- ``fail``: change the tap format so stop() fails and keeps the audio.
- ``abandoned``: like ``fail``, but calls stop(), abandons it with two
  Ctrl-Cs, and delays ``threading.excepthook``.
- ``hang``: block forever in the first recorder's buffer callback.
- ``stopping``: exit while another thread is inside stop().
- ``interrupt``: send a single Ctrl-C during the exit hook's stop().
- ``starting``: exit while another thread is inside start() (no frames fed).
- ``late-start``: start a second recorder from another thread during exit.
- ``fork``: fork a child that exits while the parent is still recording.

Because Python 3.12.0-3.12.2 forbids spawning threads during shutdown, this
script simulates that restriction by default unless ``threads`` is passed.
"""

from __future__ import annotations

import ctypes
import gc
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import catap._capture_core as core_module
import catap._recording_support as support_module
from _coreaudio_structs import (
    AudioBuffer as CoreAudioBuffer,
    AudioTimeStamp,
    kAudioTimeStampSampleTimeValid,
)
from _fakes import FakeCaptureEngine
from catap._capture_engine import _TapCaptureSession, _TapStreamFormat
from catap._multitrack import MultitrackAudioRecorder
from catap._native_coreaudio import load_native_coreaudio
from catap.audio_buffer import AudioBuffer
from catap.recorder import AudioRecorder

_MULTITRACK_TRACK_COUNT = 2
_CHANNELS = 2
_BYTES_PER_FRAME = 4
_FRAMES_PER_CALLBACK = 512
_STREAM_FORMAT = _TapStreamFormat(
    48_000.0,
    _CHANNELS,
    16,
    False,
    bytes_per_frame=_BYTES_PER_FRAME,
    is_signed_integer=True,
)


_start_entered = threading.Event()


class _SimulatedCaptureEngine(FakeCaptureEngine):
    """Capture engine that hands the native IOProc to this script."""

    def __init__(self, track_count: int, *, slow_start: bool = False) -> None:
        super().__init__(_STREAM_FORMAT, track_count=track_count)
        self.slow_start = slow_start
        self.client_data: object | None = None

    def describe_tap_stream(self, tap_id: int) -> _TapStreamFormat:
        if self.slow_start:
            _start_entered.set()
            time.sleep(1.0)
        return super().describe_tap_stream(tap_id)

    def attach_io_proc(
        self,
        aggregate_device_id: int,
        callback: object,
        client_data: object | None = None,
    ) -> _TapCaptureSession:
        self.client_data = client_data
        return super().attach_io_proc(aggregate_device_id, callback, client_data)


def _no_drift_watch(*args: object) -> None:
    del args
    raise OSError("simulated capture registers no Core Audio listeners")


def _feed(
    engine: _SimulatedCaptureEngine,
    frame_count: int,
    timestamp: AudioTimeStamp | None = None,
) -> None:
    """Deliver ``frame_count`` frames the way Core Audio calls the IOProc."""

    class _AudioBufferList(ctypes.Structure):
        _fields_ = [
            ("mNumberBuffers", ctypes.c_uint32),
            ("mBuffers", CoreAudioBuffer * engine.track_count),
        ]

    io_proc = load_native_coreaudio().cdll.catap_recorder_io_proc
    remaining = frame_count
    while remaining:
        frames = min(remaining, _FRAMES_PER_CALLBACK)
        data = (ctypes.c_char * (frames * _BYTES_PER_FRAME)).from_buffer_copy(
            b"\x01\x00" * (frames * _CHANNELS)
        )
        buffer_list = _AudioBufferList()
        buffer_list.mNumberBuffers = engine.track_count
        for index in range(engine.track_count):
            buffer_list.mBuffers[index].mNumberChannels = _CHANNELS
            buffer_list.mBuffers[index].mDataByteSize = len(data)
            buffer_list.mBuffers[index].mData = ctypes.cast(data, ctypes.c_void_p)
        status = io_proc(
            0,
            None,
            ctypes.byref(buffer_list),
            ctypes.byref(timestamp) if timestamp is not None else None,
            None,
            None,
            engine.client_data,
        )
        if status != 0:
            raise RuntimeError(f"native IOProc returned {status}")
        remaining -= frames


_callback_entered = threading.Event()


def _never_return(buffer: AudioBuffer) -> None:
    del buffer
    _callback_entered.set()
    threading.Event().wait()


def _slow_once(buffer: AudioBuffer) -> None:
    del buffer
    if not _callback_entered.is_set():
        _callback_entered.set()
        time.sleep(1.0)


def _abandon_stop(
    recorder: AudioRecorder | MultitrackAudioRecorder, engine: _SimulatedCaptureEngine
) -> None:
    """Send SIGINT twice while stop() runs so the second abandons it."""
    abandoned = threading.Event()
    finish_stop = engine.stop
    print_error = threading.excepthook

    def stop(session: _TapCaptureSession) -> None:
        while not abandoned.wait(0.05):
            os.kill(os.getpid(), signal.SIGINT)
        finish_stop(session)

    def print_error_slowly(args: Any) -> None:
        time.sleep(0.5)
        print_error(args)

    engine.stop = stop
    threading.excepthook = print_error_slowly
    presses = 0

    def press(signum: int, frame: object) -> None:
        nonlocal presses
        del signum, frame
        presses += 1
        if presses <= 2:
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, press)
    try:
        recorder.stop()
    except KeyboardInterrupt:
        abandoned.set()


def main(kind: str, scenario: str, output_dir: Path, frame_count: int) -> None:
    cast(Any, core_module)._CompositeDriftWatch = _no_drift_watch

    on_buffer: Callable[[AudioBuffer], None] | None = None
    if scenario in {"hang", "fork"}:
        support_module._EXIT_STOP_TIMEOUT_SECONDS = 0.5
    if scenario == "hang":
        on_buffer = _never_return
    elif scenario in {"stopping", "late-start"}:
        on_buffer = _slow_once

    recorders: list[AudioRecorder | MultitrackAudioRecorder]
    if kind == "multitrack":
        recorders = [
            MultitrackAudioRecorder(
                list(range(11, 11 + _MULTITRACK_TRACK_COUNT)),
                [
                    output_dir / f"track-{index}.wav"
                    for index in range(_MULTITRACK_TRACK_COUNT)
                ],
            )
        ]
    elif kind == "pair":
        recorders = [
            AudioRecorder(123, output_dir / "recording-0.wav", on_buffer),
            AudioRecorder(124, output_dir / "recording-1.wav"),
        ]
    else:
        recorders = [AudioRecorder(123, output_dir / "recording.wav", on_buffer)]

    if scenario == "starting":
        # Another thread is still inside start() when the script ends.
        slow_engine = _SimulatedCaptureEngine(1, slow_start=True)
        recorders[0]._core._capture_engine = slow_engine
        threading.Thread(target=recorders[0].start, daemon=True).start()
        if not _start_entered.wait(10.0):
            raise RuntimeError("start() never reached the capture engine")
        return

    engines: list[_SimulatedCaptureEngine] = []
    for recorder in recorders:
        engine = _SimulatedCaptureEngine(
            recorder.track_count if isinstance(recorder, MultitrackAudioRecorder) else 1
        )
        engines.append(engine)
        recorder._core._capture_engine = engine
        recorder.start()
        _feed(engine, frame_count)

    # A recorder whose callback is still running has not finished its frames.
    waiting_on_callback = scenario in {"hang", "stopping", "late-start"}
    finishing = recorders[1:] if waiting_on_callback else recorders
    deadline = time.monotonic() + 10.0
    while not (
        (_callback_entered.is_set() or not waiting_on_callback)
        and all(recorder.frames_recorded == frame_count for recorder in finishing)
    ):
        if time.monotonic() >= deadline:
            raise RuntimeError("the recorder worker never received the frames")
        time.sleep(0.001)

    if scenario == "late-close":
        # Keep the bound methods alive while module globals are cleared.
        close, write, finalizing = recorders[0].close, os.write, sys.is_finalizing

        def holding_recorder() -> Iterator[None]:
            try:
                yield
            finally:
                close()
                if finalizing():
                    write(1, b"closed during finalization\n")

        holder = holding_recorder()
        next(holder)
        # Unloading a module closes the generator during finalization.
        # A reference in __main__ can outlive catap itself on 3.13t.
        module = ModuleType("_catap_late_close")
        vars(module)["holder"] = holder
        sys.modules[module.__name__] = module
    if scenario == "raise":
        raise RuntimeError("script failed before calling stop()")
    if scenario == "failed-drain":
        _feed(
            engines[0],
            1,
            AudioTimeStamp(
                mSampleTime=float("nan"), mFlags=kAudioTimeStampSampleTimeValid
            ),
        )
        # Neither the drain nor a helper finishing start() should still
        # hold the owner when we drop the application's references.
        drain = recorders[0]._core._drain_thread
        assert drain is not None
        for thread in threading.enumerate():
            if thread is drain or thread.name == support_module._HELPER_THREAD_NAME:
                thread.join(5.0)
                assert not thread.is_alive()
        assert recorders[0].capture_failed
    if scenario in {"dropped", "failed-drain"}:
        # From here on only catap itself can still reach the recorders.
        del recorder, finishing
        recorders.clear()
        gc.collect()
    if scenario in {"fail", "abandoned"}:
        engines[0].stream_format = _TapStreamFormat(
            44_100.0,
            _CHANNELS,
            16,
            False,
            bytes_per_frame=_BYTES_PER_FRAME,
            is_signed_integer=True,
        )
    if scenario == "abandoned":
        _abandon_stop(recorders[0], engines[0])
    if scenario == "interrupt":
        finish_stop = engines[0].stop

        def interrupt(session: _TapCaptureSession) -> None:
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.1)  # Still finishing when the main thread gets Ctrl-C.
            finish_stop(session)

        engines[0].stop = interrupt
    if scenario == "late-start":
        late = AudioRecorder(124, output_dir / "late.wav")
        late._core._capture_engine = _SimulatedCaptureEngine(1)

        def start_during_exit() -> None:
            while recorders[0]._core._lifecycle_state != "stopping":
                time.sleep(0.001)
            try:
                late.start()
            except RuntimeError as exc:
                print(f"late start refused: {exc}", file=sys.stderr, flush=True)

        threading.Thread(target=start_during_exit, daemon=True).start()
    # The forked child exits immediately without waiting.
    if scenario == "fork" and os.fork():
        os.wait()
    if scenario == "stopping":
        # Another thread is still inside stop() when the script ends.
        threading.Thread(target=recorders[0].stop, daemon=True).start()
        while recorders[0]._core._lifecycle_state != "stopping":
            time.sleep(0.001)


def _refuse_new_thread(thread: threading.Thread) -> None:
    del thread
    raise RuntimeError("can't create new thread at interpreter shutdown")


if __name__ == "__main__":
    try:
        main(sys.argv[1], sys.argv[2], Path(sys.argv[3]), int(sys.argv[4]))
    finally:
        if sys.argv[5:] != ["threads"]:
            cast(Any, threading.Thread).start = _refuse_new_thread
