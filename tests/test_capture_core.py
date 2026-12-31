"""Tests of ``_CaptureCore`` on a native recorder and an engine the test controls.

They cover the failures the recorder contract tests cannot cause: a drain
thread that fails or hangs, native recorder state that has to outlive the
capture, and a ``stop()`` or ``start()`` that leaves cleanup for a later call.
"""

from __future__ import annotations

import contextlib
import ctypes
import subprocess
import sys
import threading
import time
import wave
from _thread import LockType
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest

import catap._capture_core as core_module
from _fakes import CoreAudioTeardown, CtrlC, FakeCaptureEngine, enqueue_audio
from catap._capture_core import _CaptureCore, _CapturePolicy
from catap._capture_engine import _TapCaptureSession, _TapStreamFormat
from catap._capture_support import _NATIVE_SLOT_FRAME_CAPACITY
from catap._multitrack import _POLICY as _MULTITRACK_POLICY
from catap._native_coreaudio import (
    NativeAudioChunk,
    NativeAudioRingStats,
    NativeCoreAudioRecorderStats,
)
from catap.audio_buffer import AudioBuffer
from catap.bindings._coreaudio import kAudioObjectSystemObject
from catap.bindings.device import kAudioDevicePropertyNominalSampleRate
from catap.bindings.tap import AudioTapNotFoundError
from catap.events import (
    AudioPropertyEvent,
    kAudioHardwarePropertyTapList,
    kAudioTapPropertyFormat,
)
from catap.recorder import _POLICY as _RECORDER_POLICY

_MONO = _TapStreamFormat(
    48_000.0, 1, 16, False, bytes_per_frame=2, is_signed_integer=True
)
_STEREO = _TapStreamFormat(
    48_000.0, 2, 16, False, bytes_per_frame=4, is_signed_integer=True
)
_STOP_SUMMARY = "Failed to stop recording cleanly"
_RETAINED = (
    "Retained native recorder state because cleanup did not confirm both "
    "IOProc destruction and drain quiescence."
)
# Each recorder's policy, with the tracks that recorder gives the core.
_BOTH_RECORDERS = pytest.mark.parametrize(
    ("policy", "formats"),
    [
        pytest.param(_RECORDER_POLICY, [_MONO], id="AudioRecorder"),
        pytest.param(_MULTITRACK_POLICY, [_MONO, _MONO], id="MultitrackAudioRecorder"),
    ],
)


class _FakeNativeRecorder:
    """Native recorder whose ring, counters, and lifetime the test controls."""

    def __init__(self, **config: object) -> None:
        self.config = config
        self.io_proc_pointer = ctypes.c_void_p(456)
        self.handle = ctypes.c_void_p(789)
        self.read_error: BaseException | None = None
        # Clear it to make the drain thread hang in its next read.
        self.reads_allowed = threading.Event()
        self.reads_allowed.set()
        self.wait_cancelled = threading.Event()
        self.callback_failures = 0
        self.dropped_chunks = 0
        self.notification_error = 0
        self.closed = False
        self.abandoned = False
        self._lock = threading.Lock()
        self._queued: list[NativeAudioChunk] = []

    def deliver(
        self,
        tracks: Sequence[bytes],
        frame_count: int = 1,
        *,
        sample_time: float | None = None,
    ) -> None:
        """Queue one buffer per track, matching a single IOProc callback."""
        group = [
            NativeAudioChunk(data, frame_count, sample_time, index)
            for index, data in enumerate(tracks)
        ]
        with self._lock:
            self._queued.extend(group)

    @property
    def capture_failed(self) -> bool:
        return bool(
            self.callback_failures or self.dropped_chunks or self.notification_error
        )

    def cancel_wait(self) -> None:
        self.wait_cancelled.set()

    def read(self) -> NativeAudioChunk | None:
        self.reads_allowed.wait()
        if self.read_error is not None:
            raise self.read_error
        with self._lock:
            if self._queued:
                return self._queued.pop(0)
        self.wait_cancelled.wait(0.001)
        return None

    def stats(self) -> NativeCoreAudioRecorderStats:
        with self._lock:
            queued = len(self._queued)
        return NativeCoreAudioRecorderStats(
            captured_chunks=0,
            captured_frames=0,
            callback_failures=self.callback_failures,
            notification_error=self.notification_error,
            last_error_status=-3 if self.callback_failures else 0,
            last_error_name="UNSUPPORTED_AUDIO_LAYOUT"
            if self.callback_failures
            else "OK",
            ring=NativeAudioRingStats(
                slot_count=0,
                slot_capacity=0,
                queued_chunks=queued,
                dropped_chunks=self.dropped_chunks,
                dropped_frames=32 * self.dropped_chunks,
                oversized_chunks=0,
            ),
        )

    def close(self) -> None:
        self.closed = True

    def abandon(self) -> None:
        self.abandoned = True


class _FakeDriftWatch:
    def __init__(self, callback: Callable[[AudioPropertyEvent], None]) -> None:
        self.callback = callback
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Engine(FakeCaptureEngine):
    """Capture engine whose taps and ``close()`` the test can break."""

    def __init__(self, formats: Sequence[_TapStreamFormat]) -> None:
        super().__init__(formats[0], track_count=len(formats))
        self.formats = list(formats)
        self.tap_reads: list[int] = []
        self.changed_taps: dict[int, _TapStreamFormat] = {}
        self.missing_taps: set[int] = set()
        self.attached: list[tuple[object, object | None]] = []
        self.sessions: list[_TapCaptureSession] = []
        self.close_error: OSError | None = None
        self.failed_close_destroys_io_proc = False

    def describe_tap_stream(self, tap_id: int) -> _TapStreamFormat:
        self.tap_reads.append(tap_id)
        if tap_id in self.missing_taps:
            raise AudioTapNotFoundError(f"Audio tap {tap_id} is no longer available.")
        return self.changed_taps.get(tap_id, self.stream_format)

    def describe_aggregate_input_streams(
        self, device_id: int
    ) -> list[_TapStreamFormat]:
        del device_id
        return list(self.formats)

    def attach_io_proc(
        self,
        aggregate_device_id: int,
        callback: object,
        client_data: object | None = None,
    ) -> _TapCaptureSession:
        self.attached.append((callback, client_data))
        session = super().attach_io_proc(aggregate_device_id, callback, client_data)
        self.sessions.append(session)
        return session

    def close(self, session: _TapCaptureSession) -> None:
        if self.close_error is not None:
            session.started = False
            session.io_proc_destroyed = self.failed_close_destroys_io_proc
            raise self.close_error
        super().close(session)


class _Rig:
    """A core on a simulated engine, with the fakes it was built on."""

    def __init__(self, core: _CaptureCore, engine: _Engine) -> None:
        self.core = core
        self.engine = engine
        self.natives: list[_FakeNativeRecorder] = []
        self.watches: list[_FakeDriftWatch] = []
        # Stands in for the process-lifetime list of native state that Core
        # Audio may still call into.
        self.retained: list[object] = []

    @property
    def native(self) -> _FakeNativeRecorder:
        return self.natives[-1]


_Build = Callable[..., _Rig]


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_Build]:
    """Return a function that builds one core per test, two mono tracks by default."""
    rigs: list[_Rig] = []

    def build_rig(
        formats: Sequence[_TapStreamFormat] = (_MONO, _MONO),
        *,
        on_track_buffer: Callable[[int, AudioBuffer], None] | None = None,
        max_pending_buffers: int = 4,
        policy: _CapturePolicy = _MULTITRACK_POLICY,
    ) -> _Rig:
        core = _CaptureCore(
            tap_ids=list(range(11, 11 + len(formats))),
            output_paths=[
                tmp_path / f"track-{index}.wav" for index in range(len(formats))
            ],
            on_track_buffer=on_track_buffer,
            max_pending_buffers=max_pending_buffers,
            input_device_uid=None,
            input_stream_count=0,
            drift_compensation_quality=None,
            policy=policy,
        )
        engine = _Engine(formats)
        core._capture_engine = engine
        rig = _Rig(core, engine)

        def make_native_recorder(**config: object) -> _FakeNativeRecorder:
            rig.natives.append(_FakeNativeRecorder(**config))
            return rig.native

        def make_drift_watch(
            tap_ids: Sequence[int],
            callback: Callable[[AudioPropertyEvent], None],
            aggregate_id: int | None,
            stream_ids: Sequence[int],
        ) -> _FakeDriftWatch:
            del tap_ids, aggregate_id, stream_ids
            rig.watches.append(_FakeDriftWatch(callback))
            return rig.watches[-1]

        monkeypatch.setattr(
            core_module, "NativeCoreAudioRecorder", make_native_recorder
        )
        monkeypatch.setattr(core_module, "_CompositeDriftWatch", make_drift_watch)
        monkeypatch.setattr(core_module, "_ABANDONED_NATIVE_CAPTURES", rig.retained)
        rigs.append(rig)
        return rig

    yield build_rig
    # Stop what a failed test left running so it cannot outlive the test.
    for rig in rigs:
        rig.engine.close_error = None
        for native in rig.natives:
            native.reads_allowed.set()
        with contextlib.suppress(BaseException):
            rig.core.close()
        assert rig.core not in core_module._NATIVE_OWNERS


class _ImpatientJoin:
    """Wraps the drain thread so that ``stop()`` gives up on it at once."""

    def __init__(self, thread: threading.Thread) -> None:
        self._thread = thread
        self.ident = thread.ident

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def join(self, timeout: float | None = None) -> None:
        del timeout
        self._thread.join(0.01)


def _raise(error: BaseException) -> Callable[..., NoReturn]:
    def fail(*args: object, **kwargs: object) -> NoReturn:
        del args, kwargs
        raise error

    return fail


def _wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition was not met in time"
        time.sleep(0.001)


def _names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


@pytest.mark.parametrize("first_failed", [False, True])
@pytest.mark.parametrize("before_start", [False, True])
def test_delayed_waiter_cannot_read_the_next_capture_failure(
    build: _Build,
    monkeypatch: pytest.MonkeyPatch,
    first_failed: bool,
    before_start: bool,
) -> None:
    rig = build()
    if not before_start:
        rig.core.start()
    waiting = threading.Event()
    notified = threading.Event()
    resume = threading.Event()
    result: list[bool] = []

    wait = core_module._wait_interruptibly

    def delayed(wake: LockType, timeout: float | None) -> None:
        waiting.set()
        wait(wake, timeout)
        notified.set()
        assert resume.wait(5)

    def read() -> None:
        result.append(rig.core.wait_for_capture_failure())

    task = threading.Thread(target=read, daemon=True)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(core_module, "_wait_interruptibly", delayed)
            task.start()
            assert waiting.wait(5)

        if before_start:
            rig.core.start()
        if first_failed:
            rig.native.callback_failures = 1
            with pytest.raises(RuntimeError, match="rejected"):
                rig.core.stop()
        else:
            rig.core.stop()
        assert notified.wait(5)
        rig.core.start()
        assert not rig.core.wait_for_capture_failure(0)
        if not first_failed:
            rig.native.callback_failures = 1
            assert rig.core.wait_for_capture_failure(5)
    finally:
        resume.set()
        task.join(5)

    assert result == [first_failed]
    if first_failed:
        rig.core.stop()
    else:
        with pytest.raises(RuntimeError, match="rejected"):
            rig.core.stop()


@pytest.mark.parametrize("timeout", [None, 60.0])
def test_failure_wait_rechecks_for_a_pending_interrupt(
    build: _Build, monkeypatch: pytest.MonkeyPatch, timeout: float | None
) -> None:
    core = build().core
    waits = 0

    class Wake:
        def acquire(self, timeout: float = -1) -> bool:
            nonlocal waits
            if timeout == -1:
                return True  # Initial acquisition before registration.
            assert 0 < timeout <= 0.25
            waits += 1
            if waits > 1:
                raise KeyboardInterrupt
            return False

    monkeypatch.setattr(core_module, "allocate_lock", Wake)
    with pytest.raises(KeyboardInterrupt):
        core.wait_for_capture_failure(timeout)
    assert waits == 2
    assert not core._capture_failure_event._waiters


def test_interrupt_checks_keep_the_original_timeout(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = build().core
    times = iter([10.0, 10.375])
    waits: list[float | None] = []

    class Wake:
        def acquire(self, timeout: float = -1) -> bool:
            if timeout == -1:
                return True
            waits.append(timeout)
            return False

    monkeypatch.setattr(core_module, "allocate_lock", Wake)
    monkeypatch.setattr(core_module, "time", SimpleNamespace(monotonic=times.__next__))
    assert not core.wait_for_capture_failure(0.5)
    assert waits == [0.25, 0.125]


def test_capture_failure_wakes_every_waiter() -> None:
    failure = core_module._CaptureFailure()
    results: list[bool] = []

    def read() -> None:
        results.append(failure.wait(None))

    readers = [threading.Thread(target=read, daemon=True) for _ in range(3)]
    for reader in readers:
        reader.start()
    try:
        _wait_until(lambda: len(failure._waiters) == len(readers))
    finally:
        failure.set()
    for reader in readers:
        reader.join(5)
    assert results == [True] * len(readers)
    assert not failure._waiters


def test_failure_wait_expires_when_a_signal_handler_runs_past_the_deadline() -> None:
    # CPython 3.11 and 3.12 can retry a timed queue read with a negative
    # timeout. Keep the alarm and a possible indefinite wait in a child.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import signal
import time

from catap._capture_core import _CaptureFailure

handled = False

def slow_handler(signum, frame):
    global handled
    time.sleep(0.4)
    handled = True

failure = _CaptureFailure()
signal.signal(signal.SIGALRM, slow_handler)
signal.setitimer(signal.ITIMER_REAL, 0.02)
assert not failure.wait(0.25)
assert handled
assert not failure._waiters
""",
        ],
        check=True,
        timeout=10,
    )


def test_failure_poll_skips_registration_and_timeouts_unregister(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build()
    assert not rig.core.wait_for_capture_failure(0)
    rig.core.start()
    with monkeypatch.context() as patch:
        patch.setattr(core_module, "allocate_lock", _raise(AssertionError()))
        assert not rig.core.wait_for_capture_failure(0)
    for _ in range(20):
        assert not rig.core.wait_for_capture_failure(0.00001)
    assert not rig.core._capture_failure_event._waiters
    rig.core.stop()
    assert not rig.core.wait_for_capture_failure()


def test_duration_during_a_failed_restart(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build()
    rig.core.start()
    rig.core.stop()
    monkeypatch.setattr(rig.engine, "describe_tap_stream", _raise(OSError("gone")))

    def restart(_: _CaptureCore) -> int:
        # The next take clears the format while the reader gets the frame count.
        with pytest.raises(OSError, match="gone"):
            rig.core.start()
        return 1

    monkeypatch.setattr(_CaptureCore, "frames_recorded", property(restart))
    assert rig.core.duration_seconds == 0.0


def test_sample_time_jumps_are_counted_once_per_group_and_keep_both_wavs(
    build: _Build, tmp_path: Path
) -> None:
    rig = build()
    rig.core.start()
    # Observed on a 48 kHz mic-clocked aggregate as a tap changed rate.
    # The second timestamp is 4,072 frames past the expected start.
    for i, start in enumerate((78_604, 83_188, 83_700, 0)):
        rig.native.deliver(
            [bytes([i, t]) * 512 for t in range(2)], 512, sample_time=start
        )
    rig.core.stop()

    assert rig.core.sample_time_discontinuities == 2
    assert rig.core.frames_recorded == 4 * 512
    assert not rig.core.capture_failed
    for track in range(2):
        with wave.open(str(tmp_path / f"track-{track}.wav"), "rb") as wav:
            assert wav.getnframes() == 4 * 512
            for i in range(4):
                assert wav.readframes(512) == bytes([i, track]) * 512


@pytest.mark.parametrize("stream_first_track", [False, True])
def test_slow_callback_cannot_drop_wav_groups(
    build: _Build, tmp_path: Path, stream_first_track: bool
) -> None:
    held = threading.Event()
    release = threading.Event()
    seen: list[list[bytes]] = [[], []]

    def callback(track: int, buffer: AudioBuffer) -> None:
        seen[track].append(buffer.data)
        if track == 0:
            held.set()
            assert release.wait(5)

    rig = build(on_track_buffer=callback, max_pending_buffers=2)
    if stream_first_track:
        rig.core.output_paths[0] = None
    rig.core.start()
    try:
        rig.native.deliver([b"01", b"11"])
        assert held.wait(5)
        rig.native.deliver([b"02", b"12"])
        _wait_until(
            lambda: all(
                worker.wav_file.frame_count == 2
                for worker in rig.core._workers
                if worker.wav_file is not None
            )
        )
        _wait_until(lambda: len(seen[1]) == 2)
        rig.native.deliver([b"03", b"13"])
        assert rig.core.wait_for_capture_failure(timeout=5)
        _wait_until(lambda: rig.core.frames_recorded == 3)
    finally:
        release.set()

    with pytest.raises(RuntimeError, match="Dropped 1 callback buffer group") as error:
        rig.core.stop()

    assert seen == [[b"01", b"02"], [b"11", b"12"]]
    assert rig.core.frames_recorded == 3
    assert not rig.core.needs_cleanup
    assert "unequal frame totals" not in str(error.value.__notes__)
    tracks = (1,) if stream_first_track else (0, 1)
    assert len(list(tmp_path.iterdir())) == len(tracks)
    for track in tracks:
        [path] = tmp_path.glob(f"track-{track}.wav.*.partial")
        assert str(path) in str(error.value)
        with wave.open(str(path), "rb") as wav:
            assert wav.getnframes() == 3
            assert wav.readframes(3) == f"{track}1{track}2{track}3".encode()


def test_callback_enqueue_failure_keeps_wavs_and_leaves_slots_free(
    build: _Build, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = build(on_track_buffer=lambda *_: None, max_pending_buffers=1)
    rig.core.start()
    first, second = rig.core._callbacks.workers
    failure = MemoryError("queue allocation failed")
    assert first._state is not None
    queue = SimpleNamespace(get=first._state.work_queue.get, put=_raise(failure))
    with monkeypatch.context() as patch:
        patch.setattr(first._state, "work_queue", queue)
        rig.native.deliver([b"01", b"11"])
        assert rig.core.wait_for_capture_failure(timeout=5)
    assert first.has_room()
    assert second.has_room()

    with pytest.raises(RuntimeError, match="queue allocation failed") as error:
        rig.core.stop()
    assert error.value.__cause__ is failure
    assert not rig.core.needs_cleanup
    for track in range(2):
        [path] = tmp_path.glob(f"track-{track}.wav.*.partial")
        with wave.open(str(path), "rb") as wav:
            assert wav.readframes(1) == f"{track}1".encode()


def test_callback_thread_start_failure_cleans_up_the_writers(
    build: _Build, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = build(on_track_buffer=lambda *_: None)
    start = core_module._AudioWorker.start
    threads: list[threading.Thread] = []

    def start_until_last_callback(
        worker: core_module._AudioWorker, config: core_module._WorkerConfig
    ) -> None:
        if worker.track_index == 1 and config.on_buffer is not None:
            raise RuntimeError("second callback thread failed to start")
        start(worker, config)
        assert worker.thread is not None
        threads.append(worker.thread)

    with monkeypatch.context() as patch:
        patch.setattr(core_module._AudioWorker, "start", start_until_last_callback)
        with pytest.raises(RuntimeError, match="second callback thread failed"):
            rig.core.start()

    assert len(threads) == 3
    assert all(not t.is_alive() for t in threads)
    assert not rig.core.needs_cleanup
    assert not rig.core.capture_failed
    assert _names(tmp_path) == []

    rig.core.start()
    rig.core.stop()
    assert _names(tmp_path) == ["track-0.wav", "track-1.wav"]


def test_interrupted_callback_join_preserves_finalized_wavs_for_retry(
    build: _Build, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = build(on_track_buffer=lambda *_: None)
    rig.core.start()
    rig.native.deliver([b"01", b"11"])
    with monkeypatch.context() as patch:
        patch.setattr(
            rig.core._callbacks.workers[0], "finish", _raise(KeyboardInterrupt())
        )
        with pytest.raises(KeyboardInterrupt):
            rig.core.stop()

    assert rig.core.needs_cleanup
    assert len(list(tmp_path.glob("*.partial"))) == 2
    rig.core.stop()
    assert not rig.core.needs_cleanup
    assert _names(tmp_path) == ["track-0.wav", "track-1.wav"]
    for i in range(2):
        with wave.open(str(tmp_path / f"track-{i}.wav"), "rb") as wav:
            assert wav.readframes(1) == f"{i}1".encode()


def test_late_close_cannot_join_frozen_audio_threads(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The exit hook was interrupted before it claimed the recording.
    core = build().core
    core.start()
    with monkeypatch.context() as patch:
        patch.setattr("catap._shield.is_finalizing", lambda: True)
        patch.setattr(core_module, "is_finalizing", lambda: True)
        with pytest.raises(RuntimeError, match="interpreter finalization"):
            core.close()
    assert core.is_recording
    core.close()


@_BOTH_RECORDERS
def test_stop_reports_a_drain_that_failed(
    build: _Build,
    tmp_path: Path,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    rig.core.start()
    # SystemExit, because the drain thread must report whatever ends it.
    failure = SystemExit("native read exited")
    rig.native.read_error = failure

    assert rig.core.wait_for_capture_failure(timeout=5) is True
    assert rig.core.is_recording is True
    with pytest.raises(RuntimeError) as raised:
        rig.core.stop()

    assert str(raised.value) == "Drain thread failed: native read exited"
    assert raised.value.__cause__ is failure
    assert raised.value.__notes__ == [_STOP_SUMMARY]
    assert rig.core.needs_cleanup is False
    assert rig.native.closed
    assert _names(tmp_path) == []


@_BOTH_RECORDERS
def test_stop_gives_up_on_a_drain_thread_that_does_not_stop(
    build: _Build,
    tmp_path: Path,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    rig.core.start()
    drain_thread = rig.core._drain_thread
    assert drain_thread is not None
    rig.native.reads_allowed.clear()
    rig.core._drain_thread = cast(Any, _ImpatientJoin(drain_thread))

    with pytest.raises(RuntimeError) as raised:
        rig.core.stop()

    assert str(raised.value) == "Drain thread did not stop"
    assert rig.core.is_recording is False
    assert rig.core.capture_failed is True
    assert rig.core.needs_cleanup is True
    assert rig.core._lifecycle_state == "cleanup_failed"
    # The thread can still read the native ring, so the ring is never freed.
    assert rig.native.abandoned
    assert not rig.native.closed
    assert _names(tmp_path) == []

    rig.native.reads_allowed.set()
    drain_thread.join(timeout=5)
    rig.core.stop()

    assert rig.core.needs_cleanup is False
    assert rig.core._lifecycle_state == "idle"
    assert _names(tmp_path) == []


@_BOTH_RECORDERS
def test_stop_keeps_native_state_alive_when_the_io_proc_is_not_destroyed(
    build: _Build,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    rig.core.start()
    rig.engine.close_error = OSError("IOProc cleanup failed")

    with pytest.raises(OSError, match="IOProc cleanup failed") as raised:
        rig.core.stop()

    [session] = rig.engine.sessions
    assert raised.value.__notes__[0] == _STOP_SUMMARY
    assert any(_RETAINED in note for note in raised.value.__notes__)
    assert rig.native.abandoned
    assert not rig.native.closed
    assert rig.retained == [(session, rig.native)]
    assert rig.core not in core_module._NATIVE_OWNERS
    assert rig.core.needs_cleanup is True
    assert rig.core._lifecycle_state == "cleanup_failed"

    rig.engine.close_error = None
    rig.core.stop()

    assert rig.core.needs_cleanup is False
    assert rig.retained == [(session, rig.native)]


@_BOTH_RECORDERS
def test_stop_frees_native_state_once_the_io_proc_is_destroyed(
    build: _Build,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    rig.core.start()
    rig.engine.close_error = OSError("aggregate destroy failed")
    rig.engine.failed_close_destroys_io_proc = True

    with pytest.raises(OSError, match="aggregate destroy failed") as raised:
        rig.core.stop()

    assert raised.value.__notes__ == [_STOP_SUMMARY]
    assert rig.native.closed
    assert not rig.native.abandoned
    assert rig.retained == []
    # The aggregate is still there for the next stop() to destroy.
    assert rig.core.needs_cleanup is True

    rig.engine.close_error = None
    rig.core.stop()

    assert rig.core.needs_cleanup is False


@_BOTH_RECORDERS
def test_stop_leaves_nothing_to_clean_up_when_only_the_device_stop_failed(
    build: _Build,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    core_audio = CoreAudioTeardown(monkeypatch, rig.engine)
    core_audio.stop_status = 10
    rig.core.start()

    with pytest.raises(
        OSError, match="Failed to stop audio device: status 10"
    ) as raised:
        rig.core.stop()

    # close() tried the stop again, destroyed the IOProc and the aggregate,
    # and then raised for the stop.
    assert core_audio.calls == ["stop", "stop", "destroy IOProc", "destroy aggregate"]
    summary, close_failure = raised.value.__notes__
    assert summary == _STOP_SUMMARY
    assert close_failure.endswith("Failed to close tap capture session")
    assert rig.native.closed
    assert rig.retained == []
    assert rig.core.needs_cleanup is False
    assert rig.core._lifecycle_state == "idle"
    assert _names(tmp_path) == []

    core_audio.stop_status = 0
    rig.core.start()
    rig.core.stop()

    assert _names(tmp_path) == [f"track-{index}.wav" for index in range(len(formats))]


@_BOTH_RECORDERS
def test_stop_keeps_a_capture_session_that_lost_its_aggregate_but_not_its_io_proc(
    build: _Build,
    monkeypatch: pytest.MonkeyPatch,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    core_audio = CoreAudioTeardown(monkeypatch, rig.engine)
    core_audio.destroy_io_proc_status = 20
    rig.core.start()

    with pytest.raises(OSError, match="Failed to destroy IOProc: status 20"):
        rig.core.stop()

    [session] = rig.engine.sessions
    assert core_audio.calls == ["stop", "destroy IOProc", "destroy aggregate"]
    assert session.aggregate_device_destroyed
    # Core Audio may still call the IOProc, which reads the native state.
    assert rig.native.abandoned
    assert rig.retained == [(session, rig.native)]
    assert rig.core not in core_module._NATIVE_OWNERS
    assert rig.core.needs_cleanup is True

    core_audio.destroy_io_proc_status = 0
    rig.core.stop()

    assert core_audio.calls[3:] == ["destroy IOProc"]
    assert rig.core.needs_cleanup is False


def test_failed_start_keeps_native_state_alive_when_the_io_proc_is_not_destroyed(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build()
    monkeypatch.setattr(rig.engine, "start", _raise(OSError("device start failed")))
    rig.engine.close_error = OSError("IOProc cleanup failed")

    with pytest.raises(OSError, match="device start failed") as raised:
        rig.core.start()

    [session] = rig.engine.sessions
    first_note, second_note = raised.value.__notes__
    assert first_note.startswith("Cleanup failure during recorder startup:\n")
    assert first_note.endswith("OSError: IOProc cleanup failed")
    assert _RETAINED in second_note
    assert rig.native.abandoned
    assert not rig.native.closed
    assert rig.retained == [(session, rig.native)]
    assert rig.core not in core_module._NATIVE_OWNERS
    assert rig.core.needs_cleanup is True
    assert rig.core._lifecycle_state == "cleanup_failed"

    rig.engine.close_error = None
    rig.core.stop()

    assert rig.core.needs_cleanup is False


@pytest.mark.parametrize(
    ("formats", "config"),
    [
        (
            [_STEREO],
            {
                "slot_count": 4,
                "slot_capacity": 4 * _NATIVE_SLOT_FRAME_CAPACITY,
                "expected_channel_count": [2],
                "bytes_per_frame": [4],
            },
        ),
        (
            [_MONO, _STEREO],
            {
                # One slot per track for each of the four pending buffers,
                # each big enough for the widest track.
                "slot_count": 8,
                "slot_capacity": 4 * _NATIVE_SLOT_FRAME_CAPACITY,
                "expected_channel_count": [1, 2],
                "bytes_per_frame": [2, 4],
            },
        ),
    ],
)
def test_native_recorder_is_sized_for_its_tracks_and_attached_as_the_io_proc(
    build: _Build,
    formats: list[_TapStreamFormat],
    config: dict[str, object],
) -> None:
    rig = build(formats, max_pending_buffers=4)
    # A different aggregate rate must not change the native ring dimensions.
    rig.engine.aggregate_sample_rate = 44_100.0

    rig.core.start()

    assert rig.native.config == config
    assert rig.engine.attached == [(rig.native.io_proc_pointer, rig.native.handle)]
    rig.core.stop()
    assert rig.native.closed
    assert not rig.native.abandoned


_ONE_TRACK_REJECTED = (
    "Native Core Audio callback rejected 2 audio buffer(s); last error "
    "UNSUPPORTED_AUDIO_LAYOUT (-3)."
)
_ONE_TRACK_DROPPED = (
    "Dropped 2 native audio buffer(s) (64 frame(s)) before they reached "
    "the worker thread."
)


@pytest.mark.parametrize(
    ("policy", "formats", "counter", "message"),
    [
        pytest.param(
            _RECORDER_POLICY,
            [_MONO],
            "callback_failures",
            _ONE_TRACK_REJECTED,
            id="AudioRecorder, rejected",
        ),
        pytest.param(
            _RECORDER_POLICY,
            [_MONO],
            "dropped_chunks",
            _ONE_TRACK_DROPPED,
            id="AudioRecorder, dropped",
        ),
        pytest.param(
            _MULTITRACK_POLICY,
            [_MONO],
            "callback_failures",
            _ONE_TRACK_REJECTED,
            id="one track, rejected",
        ),
        pytest.param(
            _MULTITRACK_POLICY,
            [_MONO],
            "dropped_chunks",
            _ONE_TRACK_DROPPED,
            id="one track, dropped",
        ),
        pytest.param(
            _MULTITRACK_POLICY,
            [_MONO, _MONO],
            "callback_failures",
            "Native Core Audio callback rejected 2 audio buffer group(s); last "
            "error UNSUPPORTED_AUDIO_LAYOUT (-3).",
            id="two tracks, rejected",
        ),
        pytest.param(
            _MULTITRACK_POLICY,
            [_MONO, _MONO],
            "dropped_chunks",
            "Dropped 1 native audio buffer group(s) (32 frame(s) per track) "
            "before they reached the worker threads.",
            id="two tracks, dropped",
        ),
        pytest.param(
            _MULTITRACK_POLICY,
            [_MONO, _MONO, _MONO],
            "dropped_chunks",
            "Native drop counters could not be split by track "
            "(2 buffer(s), 64 frame(s) across 3 tracks).",
            id="incomplete native counts",
        ),
    ],
)
def test_native_recorder_counters_fail_the_capture_and_are_reported_by_stop(
    build: _Build,
    tmp_path: Path,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
    counter: str,
    message: str,
) -> None:
    rig = build(formats, policy=policy)
    rig.core.start()

    setattr(rig.native, counter, 2)

    assert rig.core.wait_for_capture_failure(timeout=5) is True
    assert rig.core.is_recording is True
    with pytest.raises(RuntimeError) as raised:
        rig.core.stop()
    assert str(raised.value) == message
    assert raised.value.__notes__ == [_STOP_SUMMARY]
    assert rig.core.needs_cleanup is False
    assert _names(tmp_path) == []


def test_notification_failure_preserves_good_audio_and_all_loss_diagnostics(
    build: _Build, tmp_path: Path
) -> None:
    rig = build([_MONO], policy=_RECORDER_POLICY)
    target = tmp_path / "track-0.wav"
    target.write_bytes(b"earlier take")
    rig.core.start()
    rig.native.notification_error = 53
    assert rig.core.wait_for_capture_failure(timeout=5)
    rig.native.deliver([b"\x01\x00"])
    rig.native.callback_failures = 2
    rig.native.dropped_chunks = 2

    with pytest.raises(
        RuntimeError, match=r"notification failed \(Mach error 53\)"
    ) as exc:
        rig.core.stop()

    notes = "".join(exc.value.__notes__)
    assert _ONE_TRACK_REJECTED in notes
    assert _ONE_TRACK_DROPPED in notes
    assert target.read_bytes() == b"earlier take"
    (partial,) = tmp_path.glob("track-0.wav.*.partial")
    with wave.open(str(partial), "rb") as wav:
        assert wav.readframes(2) == b"\x01\x00"
    assert not rig.core.needs_cleanup


def test_semaphore_cleanup_error_does_not_discard_a_finished_take(
    build: _Build, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = build([_MONO], policy=_RECORDER_POLICY)
    rig.core.start()
    rig.native.deliver([b"\x01\x00"])
    monkeypatch.setattr(rig.native, "close", _raise(RuntimeError("destroy failed")))

    with pytest.raises(RuntimeError, match="destroy failed"):
        rig.core.stop()

    assert not rig.core.capture_failed
    assert not rig.core.needs_cleanup
    assert rig.core not in core_module._NATIVE_OWNERS
    with wave.open(str(tmp_path / "track-0.wav"), "rb") as wav:
        assert wav.readframes(2) == b"\x01\x00"


def test_device_stop_failure_leaves_native_counts_as_totals(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build([_MONO, _MONO], policy=_MULTITRACK_POLICY)
    rig.core.start()
    rig.native.dropped_chunks = 2
    monkeypatch.setattr(rig.engine, "stop", _raise(OSError("device still active")))

    with pytest.raises(OSError, match="device still active") as raised:
        rig.core.stop()
    notes = "".join(raised.value.__notes__)
    assert "2 buffer(s), 64 frame(s) across 2 tracks" in notes
    assert "per track" not in notes


@_BOTH_RECORDERS
@pytest.mark.parametrize("stop_fails", [False, True])
def test_stop_drains_a_full_ring_or_a_tail_the_device_keeps_refilling(
    build: _Build,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
    stop_fails: bool,
) -> None:
    rig = build(formats, policy=policy, max_pending_buffers=8 if stop_fails else 2)
    waiting = threading.Event()
    read = _FakeNativeRecorder.read
    replacements = 3 if stop_fails else 0

    def refill(native: _FakeNativeRecorder) -> NativeAudioChunk | None:
        nonlocal replacements
        if not waiting.is_set():
            # The first empty read returns just after the device stop attempt.
            stop = rig.core._drain_stop_event
            assert stop is not None
            waiting.set()
            assert stop.wait(5)
            return None
        chunk = read(native)
        if chunk and chunk.buffer_index == len(formats) - 1 and replacements:
            native.deliver([b"\x03\x00"] * len(formats))
            replacements -= 1
        return chunk

    monkeypatch.setattr(_FakeNativeRecorder, "read", refill)
    if stop_fails:
        monkeypatch.setattr(rig.engine, "stop", _raise(OSError("device still active")))
    rig.core.start()
    assert waiting.wait(5)
    rig.native.deliver([b"\x01\x00"] * len(formats))
    rig.native.deliver([b"\x02\x00"] * len(formats))

    if stop_fails:
        with pytest.raises(OSError, match="device still active"):
            rig.core.stop()
    else:
        rig.core.stop()

    assert rig.native.closed
    for index in range(len(formats)):
        path = tmp_path / f"track-{index}.wav"
        if stop_fails:
            (path,) = tmp_path.glob(f"{path.name}.*.partial")
        with wave.open(str(path), "rb") as wav:
            assert wav.readframes(8) == b"\x01\x00\x02\x00"


@_BOTH_RECORDERS
@pytest.mark.parametrize("counter", ["callback_failures", "dropped_chunks"])
def test_busy_drain_reports_loss_before_the_ring_empties_and_keeps_the_tail(
    build: _Build,
    monkeypatch: pytest.MonkeyPatch,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
    counter: str,
) -> None:
    core = build(formats, policy=policy).core
    core._apply_stream_formats(formats, 48_000.0)
    stop = threading.Event()
    notified: list[bool] = []
    received: list[float | None] = []

    def collect(group: Sequence[NativeAudioChunk]) -> None:
        received.append(group[0].input_sample_time)

    monkeypatch.setattr(core, "_enqueue_native_group", collect)

    class BusyRing(_FakeNativeRecorder):
        def read(self) -> NativeAudioChunk | None:
            chunk = super().read()
            if chunk is not None and chunk.buffer_index == 0:
                if chunk.input_sample_time == 1:
                    notified.append(core.capture_failed)
                    setattr(self, counter, len(formats))
                if chunk.input_sample_time == 2:
                    notified.append(core.capture_failed)
                    stop.set()
            return chunk

    native = BusyRing()
    for i in range(6):
        native.deliver([b"\x01\x00"] * len(formats), sample_time=float(i))
    core._drain_loop(cast(Any, native), stop, threading.Event(), threading.Event())

    assert core._drain_failures == []
    assert notified == [False, True]
    assert received == list(range(6))


def test_drain_that_is_aborted_ends_without_reading_the_native_ring(
    build: _Build,
) -> None:
    rig = build([_MONO], policy=_RECORDER_POLICY)
    native = _FakeNativeRecorder()
    native.read_error = AssertionError("the native ring was read after the abort")
    stop = threading.Event()
    abort = threading.Event()
    abort.set()
    done = threading.Event()
    drain = threading.Thread(
        target=rig.core._drain_loop, args=(native, stop, abort, done)
    )

    drain.start()
    drain.join(timeout=5)
    ended_on_abort = not drain.is_alive()
    # Let a drain that ignored the abort end too.
    stop.set()
    drain.join(timeout=5)

    assert ended_on_abort
    assert done.is_set()
    assert rig.core._drain_failures == []
    assert rig.core.capture_failed is False


def test_stop_wakes_a_reader_before_joining_the_drain(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build([_STEREO])
    entered = threading.Event()

    def wait_for_stop(native: _FakeNativeRecorder) -> None:
        entered.set()
        assert native.wait_cancelled.wait(5)

    monkeypatch.setattr(_FakeNativeRecorder, "read", wait_for_stop)
    rig.core.start()
    try:
        assert entered.wait(5)
    finally:
        rig.core.stop()
    assert rig.native.wait_cancelled.is_set()


def test_stop_joins_and_closes_even_if_waking_the_reader_raises(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build([_STEREO])
    rig.core.start()
    drain = rig.core._drain_thread
    assert drain is not None
    monkeypatch.setattr(rig.native, "cancel_wait", _raise(RuntimeError("wake failed")))
    with pytest.raises(RuntimeError, match="wake failed"):
        rig.core.stop()
    assert not drain.is_alive()
    assert rig.native.closed
    assert not rig.core.needs_cleanup


def test_drain_thread_has_the_name_that_thread_dumps_show(build: _Build) -> None:
    rig = build()
    rig.core.start()

    drain_thread = rig.core._drain_thread

    assert drain_thread is not None
    assert drain_thread.name == "catap-native-audio-drain"
    rig.core.stop()


@_BOTH_RECORDERS
def test_callback_can_poll_but_cannot_wait_for_its_own_shutdown(
    build: _Build, policy: _CapturePolicy, formats: list[_TapStreamFormat]
) -> None:
    polls: dict[int, bool] = {}
    refusals: dict[int, str] = {}

    def receive(index: int, buffer: AudioBuffer) -> None:
        del buffer
        polls[index] = rig.core.wait_for_capture_failure(0)
        try:
            rig.core.wait_for_capture_failure()
        except RuntimeError as exc:
            refusals[index] = str(exc)

    rig = build(formats, policy=policy, on_track_buffer=receive)
    rig.core.start()
    failure = rig.core._capture_failure_event
    rig.native.deliver([b"\x01\x00"] * len(formats))
    try:
        _wait_until(lambda: len(refusals) == len(formats) or bool(failure._waiters))
        assert not failure._waiters
        assert polls == dict.fromkeys(range(len(formats)), False)
        assert all("capture_failed" in message for message in refusals.values())
    finally:
        if len(refusals) != len(formats):
            failure.set()  # Release any stuck callback before teardown.
    rig.core.stop()
    assert not rig.core.capture_failed


def test_stop_is_refused_inside_on_track_buffer(build: _Build) -> None:
    refusals: dict[int, str] = {}

    def on_track_buffer(track_index: int, buffer: AudioBuffer) -> None:
        del buffer
        try:
            rig.core.stop()
        except RuntimeError as exc:
            refusals[track_index] = str(exc)

    rig = build(on_track_buffer=on_track_buffer)
    rig.core.start()

    rig.native.deliver([b"\x01\x00", b"\x02\x00"])
    _wait_until(lambda: len(refusals) == 2)

    refusal = (
        "Cannot call stop() from an on_track_buffer callback; signal the owning "
        "thread with threading.Event and call stop() there instead"
    )
    assert refusals == {0: refusal, 1: refusal}
    assert rig.core.is_recording is True
    rig.core.stop()
    assert rig.core.needs_cleanup is False


@_BOTH_RECORDERS
def test_stop_that_raises_unexpectedly_can_be_retried(
    build: _Build,
    monkeypatch: pytest.MonkeyPatch,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    rig.core.start()

    with monkeypatch.context() as patch:
        patch.setattr(rig.core, "_stop_drain", _raise(RuntimeError("unexpected")))
        with pytest.raises(RuntimeError, match="unexpected"):
            rig.core.stop()

    assert rig.core.is_recording is False
    assert rig.core.needs_cleanup is True
    assert rig.core._lifecycle_state == "cleanup_failed"

    rig.core.stop()

    assert rig.core.needs_cleanup is False
    assert rig.core._lifecycle_state == "idle"


@_BOTH_RECORDERS
def test_failed_start_reports_a_file_it_cannot_delete(
    build: _Build,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    monkeypatch.setattr(rig.engine, "start", _raise(OSError("device start failed")))

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", _raise(PermissionError("unlink denied")))
        with pytest.raises(OSError, match="device start failed") as raised:
            rig.core.start()

    [note] = raised.value.__notes__
    assert "Failed to delete unused partial file: unlink denied" in note
    # Failing to delete an empty partial file does not leave cleanup pending.
    assert rig.core.needs_cleanup is False
    assert rig.core._lifecycle_state == "idle"
    assert len(_names(tmp_path)) == len(formats)


@_BOTH_RECORDERS
@pytest.mark.parametrize("tap_vanished", [False, True])
@pytest.mark.parametrize(
    "interrupted",
    [
        "_stop_drain",
        "_close_capture_session",
        "_finish_workers",
        "finish",
        "_frame_total_errors",
    ],
)
def test_stop_that_was_cut_short_is_finished_by_the_next_stop(
    build: _Build,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    interrupted: str,
    tap_vanished: bool,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    saved = [f"track-{index}.wav" for index in range(len(formats))]
    rig = build(formats, policy=policy)
    rig.core.start()
    for worker in rig.core._workers:
        assert enqueue_audio(worker, b"\x01\x00", 1)
    if tap_vanished:
        rig.engine.missing_taps.add(11)

    # Ctrl-C can only land inside stop() when no helper thread could start.
    owner = next(
        candidate
        for candidate in (rig.core, rig.core._workers[-1])
        if hasattr(candidate, interrupted)
    )
    with monkeypatch.context() as patch:
        patch.setattr(owner, interrupted, _raise(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            rig.core.stop()
    assert rig.core.needs_cleanup is True

    if tap_vanished:
        with pytest.raises(
            OSError, match=r"^Tap 11 disappeared during capture: "
        ) as raised:
            rig.core.stop()
        kept = list(tmp_path.iterdir())
        assert len(kept) == len(formats)
        assert all(path.suffix == ".partial" for path in kept)
        assert all(str(path) in str(raised.value) for path in kept)
        for path in kept:
            path.unlink()
    else:
        rig.core.stop()
        assert _names(tmp_path) == saved
    assert rig.core.needs_cleanup is False

    # The next recording is saved as usual.
    rig.engine.missing_taps.clear()
    rig.core.start()
    rig.core.stop()

    assert _names(tmp_path) == saved


def test_error_of_a_stop_that_was_cut_short_is_raised_by_the_next_stop(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build([_MONO], policy=_RECORDER_POLICY, on_track_buffer=lambda *_: None)
    rig.core.output_paths = [None]
    rig.core.start()
    rig.engine.missing_taps.add(11)

    # Every resource is released and there is no file, so only _capture_errors
    # keeps needs_cleanup True.
    with monkeypatch.context() as patch:
        patch.setattr(rig.core, "_frame_total_errors", _raise(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            rig.core.stop()
    assert rig.core.needs_cleanup is True

    with pytest.raises(OSError, match=r"^Tap 11 disappeared during capture"):
        rig.core.stop()
    assert rig.core.needs_cleanup is False


@_BOTH_RECORDERS
def test_failed_start_whose_cleanup_was_cut_short_leaves_no_files(
    build: _Build,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    with monkeypatch.context() as patch:
        patch.setattr(rig.engine, "start", _raise(OSError("start failed")))
        patch.setattr(core_module._AudioWorker, "finish", _raise(KeyboardInterrupt()))
        with pytest.raises(OSError, match="start failed"):
            rig.core.start()
    assert rig.core.needs_cleanup is True

    rig.core.stop()

    assert rig.core.needs_cleanup is False
    assert _names(tmp_path) == []


def test_stop_checks_the_taps_that_were_recorded(build: _Build, tmp_path: Path) -> None:
    rig = build()
    rig.core.start()
    # Callers may already set the taps of the next recording.
    rig.core.tap_ids = [99]
    rig.engine.tap_reads.clear()

    rig.core.stop()

    assert rig.engine.tap_reads == [11, 12]
    assert rig.core.needs_cleanup is False
    assert _names(tmp_path) == ["track-0.wav", "track-1.wav"]


def test_vanished_tap_is_not_also_reported_as_an_aggregate_change(
    build: _Build,
) -> None:
    rig = build()
    rig.core.start()
    rig.engine.missing_taps.add(11)
    rig.engine.formats.pop()

    with pytest.raises(OSError, match=r"^Tap 11 disappeared during capture") as raised:
        rig.core.stop()

    assert raised.value.__notes__ == [_STOP_SUMMARY]


def test_stop_reports_an_empty_file_that_it_cannot_delete(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build([_MONO], policy=_RECORDER_POLICY)
    rig.core.start()
    rig.engine.missing_taps.add(11)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", _raise(PermissionError("unlink denied")))
        with pytest.raises(OSError, match=r"^Tap 11 disappeared") as raised:
            rig.core.stop()

    assert "Failed to delete unused partial file: unlink denied" in "".join(
        raised.value.__notes__
    )
    assert "kept in" not in str(raised.value)
    assert rig.core.needs_cleanup is False


@_BOTH_RECORDERS
def test_undone_start_leaves_no_files_even_if_its_cleanup_is_retried(
    build: _Build,
    ctrl_c: CtrlC,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    policy: _CapturePolicy,
    formats: list[_TapStreamFormat],
) -> None:
    rig = build(formats, policy=policy)
    start = rig.engine.start

    def interrupt_start(session: _TapCaptureSession) -> None:
        start(session)
        for worker in rig.core._workers:
            assert enqueue_audio(worker, b"\x01\x00", 1)
        ctrl_c.send()

    with monkeypatch.context() as patch:
        patch.setattr(rig.engine, "start", interrupt_start)
        patch.setattr(rig.core, "_stop_drain", _raise(RuntimeError("unexpected")))
        with pytest.raises(KeyboardInterrupt) as raised:
            rig.core.start()
    assert "unexpected" in "".join(raised.value.__notes__)
    assert rig.core.needs_cleanup is True

    rig.core.stop()

    assert rig.core.needs_cleanup is False
    assert rig.core.capture_failed is False
    assert _names(tmp_path) == []

    # The next recording is saved as usual.
    rig.core.start()
    rig.core.stop()

    assert _names(tmp_path) == [f"track-{index}.wav" for index in range(len(formats))]


@pytest.mark.parametrize("position", [0, 513, 1023])
def test_each_track_is_silent_until_it_delivers_a_nonzero_sample(
    build: _Build, position: int
) -> None:
    rig = build()
    rig.core.start()
    assert rig.core.track_captured_only_silence == (True, True)

    signal = bytearray(1024)
    signal[position] = 1
    rig.native.deliver([bytes(1024), bytes(signal)], frame_count=512)
    _wait_until(lambda: rig.core.track_captured_only_silence == (True, False))

    assert rig.core.captured_only_silence is False
    rig.core.stop()
    assert rig.core.track_captured_only_silence == (True, False)

    # The next recording starts silent again.
    rig.core.start()
    assert rig.core.track_captured_only_silence == (True, True)
    assert rig.core.captured_only_silence is True
    rig.core.stop()


def test_aggregate_change_stops_admitting_groups_until_the_next_recording(
    build: _Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build()
    rig.core.start()
    rig.native.deliver([b"\x01\x00", b"\x02\x00"])
    _wait_until(lambda: rig.core.frames_recorded == 1)

    # The drain may already be inside read() when the dispatcher wakes
    # the owner. The next group belongs to the changed clock.
    reading = threading.Event()
    resume = threading.Event()
    read = rig.native.read

    def paused_read() -> NativeAudioChunk | None:
        reading.set()
        assert resume.wait(timeout=5)
        return read()

    monkeypatch.setattr(rig.native, "read", paused_read)
    try:
        assert reading.wait(timeout=5)
        rig.engine.aggregate_sample_rate = 44_100.0
        rig.watches[0].callback(
            AudioPropertyEvent(
                object_id=55, selector=kAudioDevicePropertyNominalSampleRate
            )
        )
        assert rig.core.capture_failed
        rig.native.deliver([b"\x03\x00", b"\x04\x00"])
    finally:
        resume.set()
    rig.engine.aggregate_sample_rate = 48_000.0
    with pytest.raises(RuntimeError, match="Aggregate sample rate changed"):
        rig.core.stop()
    assert rig.core.frames_recorded == 1

    rig.core.start()
    assert not rig.core.capture_failed
    rig.native.deliver([b"\x05\x00", b"\x06\x00"])
    rig.core.stop()
    assert rig.core.frames_recorded == 1


def test_format_event_rechecks_only_the_tap_it_names(
    build: _Build, tmp_path: Path
) -> None:
    rig = build()
    rig.core.start()
    [watch] = rig.watches
    rig.engine.changed_taps[12] = replace(_MONO, sample_rate=44_100.0)
    rig.engine.tap_reads.clear()

    watch.callback(AudioPropertyEvent(object_id=12, selector=kAudioTapPropertyFormat))

    assert rig.engine.tap_reads == [12]
    assert rig.core.capture_failed is True
    assert rig.core.is_recording is True
    with pytest.raises(
        RuntimeError,
        match=r"^Tap 12 stream format changed during capture "
        r"\(48000 Hz to 44100 Hz\)\n",
    ):
        rig.core.stop()
    assert watch.closed
    assert rig.core.needs_cleanup is False
    assert _names(tmp_path) == []


def test_tap_list_event_finds_the_tap_that_disappeared(
    build: _Build, tmp_path: Path
) -> None:
    rig = build()
    rig.core.start()
    [watch] = rig.watches
    rig.engine.missing_taps.add(12)
    rig.engine.tap_reads.clear()

    watch.callback(
        AudioPropertyEvent(
            object_id=kAudioObjectSystemObject,
            selector=kAudioHardwarePropertyTapList,
        )
    )

    assert rig.engine.tap_reads == [11, 12]
    assert rig.core.capture_failed is True
    assert rig.core.is_recording is True
    with pytest.raises(RuntimeError) as raised:
        rig.core.stop()
    assert str(raised.value) == "Tap 12 disappeared during capture"
    assert rig.core.needs_cleanup is False
    assert _names(tmp_path) == []
