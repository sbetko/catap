"""Child process helper for test_exit_hook.py.

Usage: python _exit_hook_child.py KIND SCENARIO DIR FRAMES [threads]

Starts recorders on simulated capture engines, feeds FRAMES frames to each
through the real native IOProc, and exits without calling stop() so only
catap's atexit hook can save the recordings.

KIND is ``single``, ``multitrack``, or ``twins`` (two instances of an
unhashable subclass whose ``__eq__`` always returns True). SCENARIO is:

- ``end``: exit normally.
- ``raise``: exit with an uncaught exception.
- ``fail``: change the tap format so stop() fails and discards the output.
- ``hang``: block forever in the first recorder's buffer callback.
- ``stopping``: exit while another thread is inside stop().
- ``starting``: exit while another thread is inside start() (no frames fed).
- ``late-start``: start a second recorder from another thread during exit.
- ``fork``: fork a child that exits while the parent is still recording.

Because Python 3.12.0-3.12.2 forbids spawning threads during shutdown, this
script simulates that restriction by default unless ``threads`` is passed.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import catap._multitrack as multitrack_module
import catap._recording_support as support_module
import catap.recorder as recorder_module
from catap._capture_engine import _TapCaptureSession, _TapStreamFormat
from catap._multitrack import MultitrackAudioRecorder
from catap._native_coreaudio import load_native_coreaudio
from catap.audio_buffer import AudioBuffer
from catap.bindings._audiotoolbox import AudioBuffer as CoreAudioBuffer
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


class _SimulatedCaptureEngine:
    """Capture engine that hands the native IOProc to this script."""

    failed_capture_session = None

    def __init__(self, track_count: int, *, slow_start: bool = False) -> None:
        self.track_count = track_count
        self.slow_start = slow_start
        self.tap_stream_format = _STREAM_FORMAT
        self.client_data: object | None = None

    def describe_tap_stream(self, tap_id: int) -> _TapStreamFormat:
        del tap_id
        if self.slow_start:
            _start_entered.set()
            time.sleep(1.0)
        return self.tap_stream_format

    def open_tap_capture(
        self,
        tap_id: int,
        callback: object,
        client_data: object | None = None,
    ) -> _TapCaptureSession:
        del tap_id
        return self.attach_io_proc(55, callback, client_data)

    def create_aggregate_for_taps(
        self,
        tap_ids: object,
        *,
        input_device_uids: object = (),
        out: ctypes.c_uint32 | None = None,
    ) -> int:
        del tap_ids, input_device_uids
        if out is not None:
            out.value = 55
        return 55

    def describe_aggregate_input_streams(
        self,
        device_id: int,
    ) -> list[_TapStreamFormat]:
        del device_id
        return [_STREAM_FORMAT] * self.track_count

    def describe_aggregate_sample_rate(self, device_id: int) -> float:
        del device_id
        return _STREAM_FORMAT.sample_rate

    def attach_io_proc(
        self,
        aggregate_device_id: int,
        callback: object,
        client_data: object | None = None,
    ) -> _TapCaptureSession:
        self.client_data = client_data
        return _TapCaptureSession(
            aggregate_device_id,
            ctypes.c_void_p(77),
            io_proc_callback=callback,
            client_data=client_data,
        )

    def acknowledge_capture_session(self, session: _TapCaptureSession) -> None:
        del session

    def start(self, session: _TapCaptureSession) -> None:
        session.started = True

    def stop(self, session: _TapCaptureSession) -> None:
        session.started = False

    def close(self, session: _TapCaptureSession) -> None:
        session.started = False
        session.io_proc_destroyed = True
        session.aggregate_device_destroyed = True

    def destroy_aggregate_device(self, device_id: int) -> None:
        del device_id


def _no_drift_watch(*args: object) -> None:
    del args
    raise OSError("simulated capture registers no Core Audio listeners")


def _feed(engine: _SimulatedCaptureEngine, frame_count: int) -> None:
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
            None,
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


class _EqualToEverything(AudioRecorder):
    """Unhashable recorder subclass whose ``__eq__`` always returns True."""

    def __eq__(self, other: object) -> bool:
        return True


def main(kind: str, scenario: str, output_dir: Path, frame_count: int) -> None:
    cast(Any, recorder_module)._CompositeDriftWatch = _no_drift_watch
    cast(Any, multitrack_module)._CompositeDriftWatch = _no_drift_watch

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
    elif kind == "twins":
        recorders = [
            _EqualToEverything(123, output_dir / "twin-0.wav", on_buffer),
            _EqualToEverything(123, output_dir / "twin-1.wav"),
        ]
    else:
        recorders = [AudioRecorder(123, output_dir / "recording.wav", on_buffer)]

    if scenario == "starting":
        # Another thread is still inside start() when the script ends.
        slow_engine = _SimulatedCaptureEngine(1, slow_start=True)
        recorders[0]._capture_engine = cast(Any, slow_engine)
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
        recorder._capture_engine = cast(Any, engine)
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

    if scenario == "raise":
        raise RuntimeError("script failed before calling stop()")
    if scenario == "fail":
        engines[0].tap_stream_format = _TapStreamFormat(
            44_100.0,
            _CHANNELS,
            16,
            False,
            bytes_per_frame=_BYTES_PER_FRAME,
            is_signed_integer=True,
        )
    if scenario == "late-start":
        late = AudioRecorder(124, output_dir / "late.wav")
        late._capture_engine = cast(Any, _SimulatedCaptureEngine(1))

        def start_during_exit() -> None:
            while recorders[0]._lifecycle_state != "stopping":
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
        while recorders[0]._lifecycle_state != "stopping":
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
