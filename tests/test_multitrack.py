"""Multitrack recorder construction and pre-start behavior tests."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import gc
import os
import threading
import time
import wave
import weakref
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import catap._capture_core as core_module
import catap._capture_engine as capture_module
import catap.cli as cli
import catap.events as events_module
from _fakes import CtrlC, FakeCaptureEngine, enqueue_audio
from catap._capture_core import _anchor_output_paths
from catap._multitrack import MultitrackAudioRecorder
from catap._native_coreaudio import (
    NativeAudioChunk,
    NativeAudioRingStats,
    NativeCoreAudioError,
    NativeCoreAudioRecorder,
    NativeCoreAudioRecorderStats,
)
from catap.bindings._coreaudio import (
    _property_address,
    _status_error,
    kAudioHardwareUnknownPropertyError,
    kAudioObjectPropertyScopeGlobal,
)
from catap.bindings.device import kAudioDevicePropertyNominalSampleRate
from catap.bindings.tap import AudioTapNotFoundError, kAudioTapPropertyFormat
from catap.drift import DriftCompensationQuality


def _paths(tmp_path: Path, count: int) -> list[Path]:
    return [tmp_path / f"track-{index}.wav" for index in range(count)]


def _stream_format(sample_rate: float = 48_000.0) -> capture_module._TapStreamFormat:
    return capture_module._TapStreamFormat(
        sample_rate,
        1,
        16,
        False,
        bytes_per_frame=2,
        is_signed_integer=True,
    )


def _start_test_workers(recorder: MultitrackAudioRecorder) -> None:
    recorder._core._apply_stream_formats(
        [_stream_format()] * recorder.track_count, 48_000.0
    )
    output_paths = _anchor_output_paths(recorder.output_paths)
    recorder._core._start_workers(output_paths)
    recorder._core._is_recording = True
    recorder._core._start_call = recorder._core._shield.current
    recorder._core._start_call.accepted = True
    recorder._core._lifecycle_state = "recording"


class _UntouchedEngine:
    """Capture engine for a start() that must fail before reaching Core Audio."""


def _no_drift_watch(*args: object) -> None:
    del args
    raise OSError("simulated capture registers no Core Audio listeners")


def _simulated_recorder(
    monkeypatch: pytest.MonkeyPatch,
    output_paths: list[Path],
) -> MultitrackAudioRecorder:
    """Return a recorder whose real start() and stop() run on a simulated engine."""
    monkeypatch.setattr(core_module, "_CompositeDriftWatch", _no_drift_watch)
    recorder = MultitrackAudioRecorder(
        list(range(11, 11 + len(output_paths))),
        output_paths,
    )
    recorder._core._capture_engine = FakeCaptureEngine(
        _stream_format(),
        track_count=len(output_paths),
    )
    return recorder


class _ChunkRecorder:
    def __init__(self, chunks: list[NativeAudioChunk]) -> None:
        self._chunks = chunks

    def read(self) -> NativeAudioChunk | None:
        return self._chunks.pop(0) if self._chunks else None


def test_rejects_empty_tap_ids() -> None:
    with pytest.raises(ValueError, match="At least one tap is required"):
        MultitrackAudioRecorder([], [])


def test_rejects_output_path_count_mismatch(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Expected 2 output paths"):
        MultitrackAudioRecorder([11, 12], _paths(tmp_path, 1))


@pytest.mark.parametrize("as_type", [str, Path])
def test_single_output_path_is_one_path(
    tmp_path: Path,
    as_type: Callable[[Path], str | Path],
) -> None:
    recorder = MultitrackAudioRecorder([11], as_type(tmp_path / "track.wav"))

    assert recorder.output_paths == [tmp_path / "track.wav"]


def test_single_output_path_counts_as_one_track(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"Expected 2 output paths .* got 1$"):
        MultitrackAudioRecorder([11, 12], str(tmp_path / "track.wav"))


def test_empty_string_as_output_paths_is_no_paths() -> None:
    with pytest.raises(ValueError, match=r"Expected 1 output paths .* got 0$"):
        MultitrackAudioRecorder([11], "", on_track_buffer=lambda index, buffer: None)


def test_empty_path_cannot_silently_disable_one_track() -> None:
    with pytest.raises(ValueError, match=r"output_paths\[1\] must not be empty"):
        MultitrackAudioRecorder(
            [11, 12], ["mix.wav", ""], on_track_buffer=lambda *_: None
        )


def test_rejects_input_device_without_stream_count(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be provided together"):
        MultitrackAudioRecorder(
            [11],
            _paths(tmp_path, 1),
            input_device_uid="BuiltInMicDevice",
        )


def test_rejects_stream_count_without_input_device(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be provided together"):
        MultitrackAudioRecorder(
            [11],
            _paths(tmp_path, 2),
            input_stream_count=1,
        )


def test_rejects_more_than_native_buffer_limit(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="up to 16 tracks, got 17"):
        MultitrackAudioRecorder(list(range(1, 18)), _paths(tmp_path, 17))


def test_rejects_tracks_without_any_output_target(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"track\(s\) \[1, 2\] have neither"):
        MultitrackAudioRecorder(
            [11, 12, 13],
            [tmp_path / "one.wav", None, None],
        )


def test_rejects_non_positive_max_pending_buffers(tmp_path: Path) -> None:
    with pytest.raises(
        ValueError,
        match="max_pending_buffers must be greater than 0",
    ):
        MultitrackAudioRecorder(
            [11],
            _paths(tmp_path, 1),
            max_pending_buffers=0,
        )


def test_allows_callback_only_tracks() -> None:
    recorder = MultitrackAudioRecorder(
        [11, 12],
        [None, None],
        on_track_buffer=lambda track_index, buffer: None,
    )

    assert recorder.output_paths == [None, None]
    assert recorder.track_count == 2


def test_track_count_includes_input_device_streams(tmp_path: Path) -> None:
    recorder = MultitrackAudioRecorder(
        [11],
        _paths(tmp_path, 3),
        input_device_uid="BuiltInMicDevice",
        input_stream_count=2,
    )

    assert recorder.track_count == 3
    assert recorder.track_captured_only_silence == (True, True, True)


def test_pre_start_properties_report_idle_state(tmp_path: Path) -> None:
    recorder = MultitrackAudioRecorder([11, 12], _paths(tmp_path, 2))

    assert recorder.track_count == 2
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert recorder.frames_recorded == 0
    assert recorder.duration_seconds == 0.0
    assert recorder.stream_formats == []
    assert recorder.captured_only_silence is True
    assert recorder.track_captured_only_silence == (True, True)
    assert recorder.max_pending_buffers == 256
    assert recorder.capture_failed is False
    assert recorder.wait_for_capture_failure(timeout=0) is False


class _RequestLog(FakeCaptureEngine):
    """Capture engine that records what each start() and stop() asked for."""

    def __init__(self) -> None:
        super().__init__(_stream_format(), track_count=2)
        self.tap_reads: list[int] = []
        self.aggregate_taps: list[list[int]] = []
        self.input_devices: list[tuple[str, ...]] = []
        self.qualities: list[DriftCompensationQuality | None] = []

    def describe_tap_stream(self, tap_id: int) -> capture_module._TapStreamFormat:
        self.tap_reads.append(tap_id)
        return super().describe_tap_stream(tap_id)

    def create_aggregate_for_taps(
        self,
        tap_ids: Sequence[int],
        *,
        input_device_uids: Sequence[str] = (),
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> int:
        self.aggregate_taps.append(list(tap_ids))
        self.input_devices.append(tuple(input_device_uids))
        self.qualities.append(drift_compensation_quality)
        return super().create_aggregate_for_taps(
            tap_ids,
            input_device_uids=input_device_uids,
            drift_compensation_quality=drift_compensation_quality,
        )


@pytest.mark.parametrize("in_place", [False, True], ids=["reassigned", "in place"])
def test_output_paths_changed_between_recordings_receive_the_next_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, in_place: bool
) -> None:
    first = _paths(tmp_path, 2)
    retake = [tmp_path / "retake-0.wav", tmp_path / "retake-1.wav"]
    recorder = _simulated_recorder(monkeypatch, first)
    recorder.start()
    recorder.stop()
    first_take = [path.stat().st_ino for path in first]

    if in_place:
        recorder.output_paths[:] = retake
    else:
        recorder.output_paths = list(retake)
    recorder.start()
    recorder.stop()

    assert recorder.output_paths == retake
    assert all(path.exists() for path in retake)
    # Saving over the first take would have replaced its files.
    assert [path.stat().st_ino for path in first] == first_take


@pytest.mark.parametrize("remove", [False, True])
def test_changing_paths_cannot_leave_a_track_without_an_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, remove: bool
) -> None:
    recorder = _simulated_recorder(monkeypatch, _paths(tmp_path, 2))
    if remove:
        recorder.output_paths.pop()
    else:
        recorder.output_paths[0] = None
    with pytest.raises(ValueError, match="output path"):
        recorder.start()
    assert not recorder.needs_cleanup
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("in_place", [False, True], ids=["reassigned", "in place"])
def test_tap_ids_changed_between_recordings_are_captured_by_the_next_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, in_place: bool
) -> None:
    recorder = _simulated_recorder(monkeypatch, _paths(tmp_path, 2))
    engine = _RequestLog()
    recorder._core._capture_engine = engine
    recorder.start()
    recorder.stop()

    if in_place:
        recorder.tap_ids[:] = [21, 22]
    else:
        recorder.tap_ids = [21, 22]
    engine.tap_reads.clear()
    recorder.start()
    recorder.stop()

    assert recorder.tap_ids == [21, 22]
    assert engine.aggregate_taps == [[11, 12], [21, 22]]
    # start() reads each tap's format and stop() reads it again.
    assert engine.tap_reads == [21, 22, 21, 22]


def test_input_device_changed_between_recordings_is_captured_by_the_next_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(core_module, "_CompositeDriftWatch", _no_drift_watch)
    recorder = MultitrackAudioRecorder(
        [11],
        _paths(tmp_path, 2),
        input_device_uid="first-microphone",
        input_stream_count=1,
    )
    engine = _RequestLog()
    recorder._core._capture_engine = engine
    recorder.start()
    recorder.stop()

    recorder.input_device_uid = "second-microphone"
    recorder.start()
    recorder.stop()

    assert recorder.input_device_uid == "second-microphone"
    assert engine.input_devices == [("first-microphone",), ("second-microphone",)]


def test_drift_quality_changed_between_recordings_applies_to_the_next_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recorder = _simulated_recorder(monkeypatch, _paths(tmp_path, 2))
    engine = _RequestLog()
    recorder._core._capture_engine = engine
    recorder.start()
    recorder.stop()

    recorder.drift_compensation_quality = DriftCompensationQuality.HIGH
    recorder.start()
    recorder.stop()

    assert recorder.drift_compensation_quality is DriftCompensationQuality.HIGH
    assert engine.qualities == [None, DriftCompensationQuality.HIGH]


def test_start_threads_drift_quality_to_aggregate_engine(tmp_path: Path) -> None:
    class _QualityCaptureEngine(FakeCaptureEngine):
        quality: DriftCompensationQuality | None = None

        def create_aggregate_for_taps(
            self,
            tap_ids: Sequence[int],
            *,
            input_device_uids: Sequence[str] = (),
            drift_compensation_quality: DriftCompensationQuality | None = None,
        ) -> int:
            del tap_ids, input_device_uids
            self.quality = drift_compensation_quality
            raise OSError("stop after observing quality")

    engine = _QualityCaptureEngine()
    recorder = MultitrackAudioRecorder(
        [11, 12],
        _paths(tmp_path, 2),
        drift_compensation_quality=DriftCompensationQuality.MAXIMUM,
    )
    recorder._core._capture_engine = engine
    recorder._core._capture_failure_event.set()

    with pytest.raises(OSError, match="stop after observing quality"):
        recorder.start()

    assert engine.quality is DriftCompensationQuality.MAXIMUM
    assert recorder.capture_failed is False


@pytest.mark.parametrize(
    ("failing_step", "error_message"),
    [
        ("describe_aggregate_input_streams", "stream query failed"),
        ("stream_format", "big-endian"),
        ("native_recorder", "allocation failed"),
        ("attach_io_proc", "Failed to create IOProc"),
    ],
)
def test_failed_start_destroys_the_aggregate_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing_step: str,
    error_message: str,
) -> None:
    class _FailingEngine(FakeCaptureEngine):
        def __init__(self) -> None:
            super().__init__(_stream_format(), track_count=2)
            self.destroy_calls: list[int] = []
            self.attach_attempts = 0

        def destroy_aggregate_device(self, device_id: int) -> None:
            self.destroy_calls.append(device_id)

        def describe_aggregate_input_streams(
            self,
            device_id: int,
        ) -> list[capture_module._TapStreamFormat]:
            if failing_step == "describe_aggregate_input_streams":
                raise OSError("stream query failed")
            formats = super().describe_aggregate_input_streams(device_id)
            if failing_step == "stream_format":
                formats[1] = capture_module._TapStreamFormat(
                    48_000.0,
                    1,
                    16,
                    False,
                    bytes_per_frame=2,
                    is_big_endian=True,
                )
            return formats

        def attach_io_proc(
            self,
            aggregate_device_id: int,
            callback: object,
            client_data: object | None = None,
        ) -> capture_module._TapCaptureSession:
            self.attach_attempts += 1
            if failing_step == "attach_io_proc":
                raise OSError("Failed to create IOProc: status 1")
            return super().attach_io_proc(aggregate_device_id, callback, client_data)

    def fail_native_recorder(**kwargs: object) -> None:
        del kwargs
        raise NativeCoreAudioError(-1, "allocation failed")

    if failing_step == "native_recorder":
        monkeypatch.setattr(
            core_module,
            "NativeCoreAudioRecorder",
            fail_native_recorder,
        )
    engine = _FailingEngine()
    recorder = MultitrackAudioRecorder([11, 12], _paths(tmp_path, 2))
    recorder._core._capture_engine = engine

    with pytest.raises((OSError, ValueError, RuntimeError), match=error_message):
        recorder.start()

    assert engine.destroy_calls == [55]
    assert engine.attach_attempts == (1 if failing_step == "attach_io_proc" else 0)
    assert recorder._core._lifecycle_state == "idle"
    assert recorder.needs_cleanup is False
    assert list(tmp_path.iterdir()) == []


def test_failed_start_leaves_an_aggregate_it_cannot_destroy_to_stop(
    tmp_path: Path,
) -> None:
    class _StubbornAggregateEngine(FakeCaptureEngine):
        def __init__(self) -> None:
            super().__init__(_stream_format(), track_count=2)
            self.destroy_calls: list[int] = []
            self.destroy_error: OSError | None = OSError("aggregate destroy failed")

        def describe_aggregate_input_streams(
            self,
            device_id: int,
        ) -> list[capture_module._TapStreamFormat]:
            raise OSError("stream query failed")

        def destroy_aggregate_device(self, device_id: int) -> None:
            self.destroy_calls.append(device_id)
            if self.destroy_error is not None:
                raise self.destroy_error

    engine = _StubbornAggregateEngine()
    recorder = MultitrackAudioRecorder([11, 12], _paths(tmp_path, 2))
    recorder._core._capture_engine = engine

    with pytest.raises(OSError, match="stream query failed") as raised:
        recorder.start()

    assert engine.destroy_calls == [55]
    [note] = raised.value.__notes__
    assert note.startswith("Cleanup failure during recorder startup:\n")
    assert note.endswith("OSError: aggregate destroy failed")
    assert recorder.needs_cleanup is True

    engine.destroy_error = None
    recorder.stop()

    assert engine.destroy_calls == [55, 55]
    assert recorder.needs_cleanup is False


def test_start_rolls_back_when_the_drain_thread_cannot_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _ThreadingWithoutNewThreads:
        """Stands in for the threading module where the drain thread is made."""

        class Thread(threading.Thread):
            def start(self) -> None:
                raise RuntimeError("can't start new thread")

        def __getattr__(self, name: str) -> object:
            return getattr(threading, name)

    class _ClosedSessionsEngine(FakeCaptureEngine):
        def __init__(self) -> None:
            super().__init__(_stream_format(), track_count=2)
            self.closed_sessions: list[capture_module._TapCaptureSession] = []

        def close(self, session: capture_module._TapCaptureSession) -> None:
            super().close(session)
            self.closed_sessions.append(session)

    native_close_calls: list[NativeCoreAudioRecorder] = []

    class _NativeRecorder(NativeCoreAudioRecorder):
        def close(self) -> None:
            native_close_calls.append(self)
            super().close()

    abandoned: list[object] = []
    monkeypatch.setattr(core_module, "_ABANDONED_NATIVE_CAPTURES", abandoned)
    monkeypatch.setattr(core_module, "NativeCoreAudioRecorder", _NativeRecorder)
    output_paths = _paths(tmp_path, 2)
    recorder = _simulated_recorder(monkeypatch, output_paths)
    engine = _ClosedSessionsEngine()
    recorder._core._capture_engine = engine

    with monkeypatch.context() as patch:
        patch.setattr(core_module, "threading", _ThreadingWithoutNewThreads())
        with pytest.raises(RuntimeError, match="can't start new thread") as raised:
            recorder.start()

    assert not hasattr(raised.value, "__notes__")
    assert recorder._core._lifecycle_state == "idle"
    assert recorder.needs_cleanup is False
    [session] = engine.closed_sessions
    assert session.io_proc_destroyed
    assert session.aggregate_device_destroyed
    assert len(native_close_calls) == 1
    assert abandoned == []
    assert all(worker.thread is None for worker in recorder._core._workers)
    assert list(tmp_path.iterdir()) == []

    # The recorder can start again without a stop() in between.
    recorder.start()
    recorder.stop()
    assert all(path.exists() for path in output_paths)


@pytest.mark.parametrize(
    "paths",
    [
        ("same.wav", "same.wav"),
        ("Track.wav", "track.wav"),
        ("caf\u00e9.wav", "cafe\u0301.wav"),
        # Equal only when the names are decomposed before case folding.
        ("\u0391\u0345\u0301.wav", "\u0391\u0301\u0345.wav"),
        # Equal only when the names are case folded before they are compared.
        ("\u015b.wav", "\u017f\u0301.wav"),
    ],
)
def test_rejects_aliased_output_paths(
    tmp_path: Path,
    paths: tuple[str, str],
) -> None:
    with pytest.raises(ValueError, match="same output file"):
        MultitrackAudioRecorder(
            [11, 12],
            [tmp_path / paths[0], tmp_path / paths[1]],
        )


def test_tilde_in_an_output_path_is_not_expanded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = [Path("~/track.wav"), tmp_path / "track.wav"]

    recorder = MultitrackAudioRecorder([11, 12], paths)

    assert recorder.output_paths == paths


def test_rejects_existing_hardlinked_output_paths(tmp_path: Path) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"existing")
    second.hardlink_to(first)

    with pytest.raises(ValueError, match="same output file"):
        MultitrackAudioRecorder([11, 12], [first, second])


def test_drain_rejects_unequal_frame_group() -> None:
    recorder = MultitrackAudioRecorder(
        [11, 12],
        [None, None],
        on_track_buffer=lambda track_index, buffer: None,
    )
    recorder._core._apply_stream_formats([_stream_format(), _stream_format()], 48_000.0)
    native = _ChunkRecorder(
        [
            NativeAudioChunk(b"\x01\x00\x02\x00", 2, 10.0, 0),
            NativeAudioChunk(b"\x03\x00", 1, 10.0, 1),
        ]
    )

    with pytest.raises(RuntimeError, match="unequal frame counts"):
        recorder._core._drain_native_group(
            cast(Any, native),
            threading.Event(),
        )


def test_callback_failure_disables_future_callbacks_for_every_track() -> None:
    callback_tracks: list[int] = []

    def on_track_buffer(track_index: int, buffer: object) -> None:
        del buffer
        callback_tracks.append(track_index)
        if track_index == 0:
            raise RuntimeError("callback failed")

    recorder = MultitrackAudioRecorder(
        [11, 12],
        [None, None],
        on_track_buffer=on_track_buffer,
    )
    recorder._core._apply_stream_formats([_stream_format(), _stream_format()], 48_000.0)
    first_callback = recorder._core._make_worker_config(0, None).on_buffer
    second_callback = recorder._core._make_worker_config(1, None).on_buffer
    assert first_callback is not None
    assert second_callback is not None

    with pytest.raises(RuntimeError, match="callback failed"):
        first_callback(cast(Any, object()))
    second_callback(cast(Any, object()))

    assert callback_tracks == [0]


def test_worker_queue_admits_or_drops_whole_group() -> None:
    slow_callback_started = threading.Event()
    release_slow_callback = threading.Event()
    fast_callback_seen = threading.Event()
    seen: list[tuple[int, bytes]] = []

    def on_track_buffer(track_index: int, buffer: object) -> None:
        audio_buffer = cast(Any, buffer)
        seen.append((track_index, audio_buffer.data))
        if track_index == 1:
            slow_callback_started.set()
            assert release_slow_callback.wait(timeout=2)
        else:
            fast_callback_seen.set()

    recorder = MultitrackAudioRecorder(
        [11, 12],
        [None, None],
        on_track_buffer=on_track_buffer,
        max_pending_buffers=1,
    )
    _start_test_workers(recorder)

    first_group = _ChunkRecorder(
        [
            NativeAudioChunk(b"\x01\x00", 1, 10.0, 0),
            NativeAudioChunk(b"\x02\x00", 1, 10.0, 1),
        ]
    )
    # This group arrives one frame late. The clock jump is visible even
    # when the callback queue cannot accept the group.
    second_group = _ChunkRecorder(
        [
            NativeAudioChunk(b"\x03\x00", 1, 12.0, 0),
            NativeAudioChunk(b"\x04\x00", 1, 12.0, 1),
        ]
    )

    try:
        assert recorder._core._drain_native_group(
            cast(Any, first_group), threading.Event()
        )
        assert slow_callback_started.wait(timeout=1)
        assert fast_callback_seen.wait(timeout=1)

        # Confirm the fast track has returned its reservation while the slow
        # track still owns its only slot.
        fast = recorder._core._workers[0]
        deadline = time.monotonic() + 1
        while not fast.try_reserve_audio_slot():
            if time.monotonic() >= deadline:
                pytest.fail("fast track did not return its worker reservation")
            threading.Event().wait(0.001)
        fast.cancel_reserved_audio_slot()

        assert recorder._core._drain_native_group(
            cast(Any, second_group), threading.Event()
        )
        assert recorder.capture_failed is True
        # The first track's reservation must be returned when the last
        # track cannot take the group. Otherwise the next group also fails.
        assert fast.try_reserve_audio_slot()
        fast.cancel_reserved_audio_slot()
    finally:
        release_slow_callback.set()
        worker_errors: list[BaseException] = []
        recorder._core._finish_workers(worker_errors)

    [error] = worker_errors
    assert "Dropped 1 callback buffer group(s) (1 frame(s) per track)" in str(error)
    assert recorder.sample_time_discontinuities == 1
    assert sorted(seen) == [(0, b"\x01\x00"), (1, b"\x02\x00")]
    assert [w.accepted_frames for w in recorder._core._workers] == [1, 1]


def _last_group() -> list[NativeAudioChunk]:
    return [
        NativeAudioChunk(b"\x01\x00", 1, 10.0, 0),
        NativeAudioChunk(b"\x02\x00", 1, 10.0, 1),
    ]


class _RingRecorder(_ChunkRecorder):
    def __init__(self) -> None:
        super().__init__([])
        self.closed = False

    @property
    def queued(self) -> list[NativeAudioChunk]:
        return self._chunks

    def stats(self) -> NativeCoreAudioRecorderStats:
        return NativeCoreAudioRecorderStats(
            captured_chunks=0,
            captured_frames=0,
            callback_failures=0,
            last_error_status=0,
            last_error_name="OK",
            ring=NativeAudioRingStats(
                slot_count=0,
                slot_capacity=0,
                queued_chunks=0,
                dropped_chunks=0,
                dropped_frames=0,
                oversized_chunks=0,
            ),
        )

    def close(self) -> None:
        self.closed = True


def test_drain_delivers_group_landing_after_empty_read() -> None:
    seen: list[tuple[int, bytes]] = []
    recorder = MultitrackAudioRecorder(
        [11, 12],
        [None, None],
        on_track_buffer=lambda track_index, buffer: seen.append(
            (track_index, cast(Any, buffer).data)
        ),
    )
    _start_test_workers(recorder)
    stop_event = threading.Event()

    class _LateCallbackRecorder(_RingRecorder):
        fired = False

        def read(self) -> NativeAudioChunk | None:
            chunk = super().read()
            if chunk is None and not self.fired:
                # The final callback and the stop signal both land between
                # this empty read and the drain loop's stop check.
                self.fired = True
                self.queued.extend(_last_group())
                stop_event.set()
            return chunk

        def stats(self) -> NativeCoreAudioRecorderStats:
            raise AssertionError("no failure poll is due once stop is set")

    native = _LateCallbackRecorder()
    done_event = threading.Event()
    try:
        recorder._core._drain_loop(
            cast(Any, native),
            stop_event,
            threading.Event(),
            done_event,
        )
    finally:
        worker_errors: list[BaseException] = []
        recorder._core._finish_workers(worker_errors)

    assert done_event.is_set()
    assert recorder._core._drain_failures == []
    assert native.queued == []
    assert worker_errors == []
    assert sorted(seen) == [(0, b"\x01\x00"), (1, b"\x02\x00")]


def test_drain_abort_skips_final_drain_after_stop() -> None:
    class _UnexpectedReadRecorder:
        def read(self) -> NativeAudioChunk | None:
            raise AssertionError("native ring should not be read after abort")

    recorder = MultitrackAudioRecorder(
        [11, 12],
        [None, None],
        on_track_buffer=lambda track_index, buffer: None,
    )
    stop_event = threading.Event()
    abort_event = threading.Event()
    done_event = threading.Event()
    stop_event.set()
    abort_event.set()

    recorder._core._drain_loop(
        cast(Any, _UnexpectedReadRecorder()),
        stop_event,
        abort_event,
        done_event,
    )

    assert done_event.is_set()
    assert recorder._core._drain_failures == []
    assert recorder.capture_failed is False


def test_stop_signals_drain_only_after_device_stop() -> None:
    seen: list[tuple[int, bytes]] = []
    recorder = MultitrackAudioRecorder(
        [11, 12],
        [None, None],
        on_track_buffer=lambda track_index, buffer: seen.append(
            (track_index, cast(Any, buffer).data)
        ),
    )
    native = _RingRecorder()

    class _DeviceStopEngine(FakeCaptureEngine):
        drain_signalled_before_device_stop: bool | None = None

        def stop(self, session: capture_module._TapCaptureSession) -> None:
            stop_event = recorder._core._drain_stop_event
            self.drain_signalled_before_device_stop = (
                stop_event is None or stop_event.is_set()
            )
            # AudioDeviceStop doesn't return until the in-flight IOProc
            # callback has written its buffer group to the ring.
            native.queued.extend(_last_group())
            super().stop(session)

    engine = _DeviceStopEngine()
    recorder._core._capture_engine = engine
    _start_test_workers(recorder)
    recorder._core._capture_session = capture_module._TapCaptureSession(
        55,
        ctypes.c_void_p(77),
        started=True,
    )
    recorder._core._native_recorder = cast(Any, native)
    recorder._core._start_drain(cast(Any, native))

    recorder.stop()

    assert engine.drain_signalled_before_device_stop is False
    assert native.queued == []
    assert native.closed is True
    assert sorted(seen) == [(0, b"\x01\x00"), (1, b"\x02\x00")]
    assert recorder.needs_cleanup is False


def test_successful_publication_commits_every_track_and_removes_backups(
    tmp_path: Path,
) -> None:
    output_paths = _paths(tmp_path, 2)
    for path in output_paths:
        path.write_bytes(b"preexisting")

    recorder = MultitrackAudioRecorder([11, 12], output_paths)
    _start_test_workers(recorder)
    for worker, data in zip(
        recorder._core._workers,
        (b"\x01\x00", b"\x02\x00"),
        strict=True,
    ):
        assert enqueue_audio(worker, data, 1)

    recorder.stop()

    captured_data: list[bytes] = []
    for path in output_paths:
        with wave.open(str(path), "rb") as wav_file:
            assert wav_file.getnframes() == 1
            captured_data.append(wav_file.readframes(1))
    assert captured_data == [b"\x01\x00", b"\x02\x00"]
    assert list(tmp_path.glob("*.catap-backup")) == []
    assert recorder.needs_cleanup is False


def _relative_track_directories(tmp_path: Path) -> tuple[Path, Path, list[Path]]:
    start_directory = tmp_path / "start"
    later_directory = tmp_path / "later"
    start_directory.mkdir()
    later_directory.mkdir()
    relative_paths = [Path("track-0.wav"), Path("track-1.wav")]
    for path in relative_paths:
        (later_directory / path).write_bytes(b"unrelated " + path.name.encode())
    return start_directory, later_directory, relative_paths


def test_relative_output_paths_are_anchored_when_recording_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_directory, later_directory, relative_paths = _relative_track_directories(
        tmp_path
    )
    later_contents = {path: path.read_bytes() for path in later_directory.iterdir()}
    monkeypatch.chdir(start_directory)
    recorder = MultitrackAudioRecorder([11, 12], relative_paths)
    _start_test_workers(recorder)
    for worker, data in zip(
        recorder._core._workers,
        (b"\x01\x00", b"\x02\x00"),
        strict=True,
    ):
        assert enqueue_audio(worker, data, 1)

    monkeypatch.chdir(later_directory)
    recorder.stop()

    assert recorder.output_paths == relative_paths
    captured_data: list[bytes] = []
    for path in relative_paths:
        with wave.open(str(start_directory / path), "rb") as wav_file:
            captured_data.append(wav_file.readframes(1))
    assert captured_data == [b"\x01\x00", b"\x02\x00"]
    assert {
        path: path.read_bytes() for path in later_directory.iterdir()
    } == later_contents


class _MicrophoneClockedEngine(FakeCaptureEngine):
    """Mic and tap can report different rates on one aggregate clock."""

    def __init__(self) -> None:
        super().__init__(_stream_format(), track_count=2)
        self.aggregate_sample_rate = 48_000.0
        self.mic_format = _stream_format()
        self.listeners: dict[tuple[int, int], Callable[..., int]] = {}
        self.unsupported_selector: int | None = None
        self.tap_read = threading.Event()

    def describe_tap_stream(self, tap_id: int) -> capture_module._TapStreamFormat:
        current = super().describe_tap_stream(tap_id)
        self.tap_read.set()
        return current

    def describe_aggregate_input_streams(
        self, device_id: int
    ) -> list[capture_module._TapStreamFormat]:
        return [self.mic_format, self.stream_format]

    def notify(self, object_id: int, selector: int) -> None:
        proc = self.listeners[object_id, selector]
        assert proc(object_id, 1, ctypes.byref(_property_address(selector)), None) == 0


_MicCapture = tuple[MultitrackAudioRecorder, _MicrophoneClockedEngine]


@pytest.fixture
def mic_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[_MicCapture]:
    engine = _MicrophoneClockedEngine()

    # Keep the real property dispatchers and replace only registration with HAL.
    def add(obj: int, prop: int, proc: Callable[..., int], *args: int) -> None:
        assert args == (kAudioObjectPropertyScopeGlobal, 0)
        if prop == engine.unsupported_selector:
            raise _status_error("unsupported", kAudioHardwareUnknownPropertyError)
        engine.listeners[obj, prop] = proc

    def remove(obj: int, prop: int, proc: Callable[..., int], *args: int) -> None:
        assert engine.listeners.pop((obj, prop)) is proc

    monkeypatch.setattr(events_module, "_add_property_listener", add)
    monkeypatch.setattr(events_module, "_remove_property_listener", remove)
    recorder = MultitrackAudioRecorder(
        [11], _paths(tmp_path, 2), input_device_uid="mic", input_stream_count=1
    )
    recorder._core._capture_engine = engine
    yield recorder, engine
    if recorder.is_recording or recorder.needs_cleanup:
        with contextlib.suppress(RuntimeError, OSError):
            recorder.stop()
    assert not engine.listeners


def test_tracks_use_the_aggregate_sample_rate(
    tmp_path: Path, mic_capture: _MicCapture
) -> None:
    # A 44.1 kHz microphone clocks the aggregate; the tap's stream still
    # reports its own 48 kHz, but its frames arrive at 44.1 kHz.
    recorder, engine = mic_capture
    output_paths = _paths(tmp_path, 2)
    engine.mic_format = _stream_format(44_100.0)
    engine.aggregate_sample_rate = 44_100.0

    recorder.start()
    for worker in recorder._core._workers:
        assert enqueue_audio(worker, b"\x01\x00" * 441, 441)
    recorder.stop()

    assert [f.sample_rate for f in recorder.stream_formats] == [44_100.0, 44_100.0]
    assert recorder.duration_seconds == pytest.approx(0.01)
    for path in output_paths:
        with wave.open(str(path), "rb") as wav_file:
            assert wav_file.getframerate() == 44_100
            assert wav_file.getnframes() == 441


@pytest.mark.parametrize(
    ("object_id", "selector"),
    [
        pytest.param(55, kAudioDevicePropertyNominalSampleRate, id="aggregate"),
        pytest.param(100, capture_module.kAudioStreamPropertyVirtualFormat, id="mic"),
    ],
)
def test_transient_mic_rate_change_wakes_owner_and_keeps_both_tracks(
    tmp_path: Path, mic_capture: _MicCapture, object_id: int, selector: int
) -> None:
    recorder, engine = mic_capture
    outputs = _paths(tmp_path, 2)
    for path in outputs:
        path.write_bytes(b"previous recording")
    recorder.start()
    _give_each_track_one_frame(recorder)
    engine.mic_format = _stream_format(44_100.0)
    engine.aggregate_sample_rate = 44_100.0
    engine.notify(object_id, selector)

    assert recorder.wait_for_capture_failure(timeout=5)
    assert recorder.is_recording
    engine.mic_format = _stream_format()
    engine.aggregate_sample_rate = 48_000.0
    engine.notify(object_id, selector)

    with pytest.raises(RuntimeError) as raised:
        recorder.stop()
    kept = _partial_paths(outputs)
    assert str(raised.value) == (
        "Aggregate sample rate changed during capture (48000 Hz to 44100 Hz). "
        f"{_kept_in(kept)}"
    )
    assert recorder.capture_failed
    assert not recorder.needs_cleanup
    assert all(path.read_bytes() == b"previous recording" for path in outputs)
    assert _saved_frames(kept) == [b"\x01\x00", b"\x02\x00"]


@pytest.mark.parametrize("restored", [False, True], ids=["persistent", "transient"])
def test_tap_only_rate_change_saves_at_the_unchanged_aggregate_rate(
    tmp_path: Path, mic_capture: _MicCapture, restored: bool
) -> None:
    recorder, engine = mic_capture
    recorder.start()
    _give_each_track_one_frame(recorder)
    # Both the tap and its aggregate stream advertise 44.1 kHz. The mic
    # continues to clock both tracks at 48 kHz, even on a rate notification.
    engine.tap_read.clear()
    engine.stream_format = _stream_format(44_100.0)
    engine.notify(11, kAudioTapPropertyFormat)
    engine.notify(101, capture_module.kAudioStreamPropertyVirtualFormat)
    engine.notify(55, kAudioDevicePropertyNominalSampleRate)
    assert engine.tap_read.wait(timeout=5)
    assert not recorder.capture_failed
    if restored:
        engine.stream_format = _stream_format()
        engine.notify(11, kAudioTapPropertyFormat)
    _give_each_track_one_frame(recorder)
    recorder.stop()  # Drains the notifications and checks the final formats.

    assert not recorder.capture_failed
    outputs = _paths(tmp_path, 2)
    assert sorted(tmp_path.iterdir()) == outputs
    assert _saved_frames(outputs) == [b"\x01\x00" * 2, b"\x02\x00" * 2]
    for path in outputs:
        with wave.open(str(path), "rb") as wav_file:
            assert wav_file.getframerate() == 48_000


@pytest.mark.parametrize("stream", [0, 1], ids=["mic-rate", "tap-layout"])
def test_virtual_format_change_alone_wakes_owner(
    mic_capture: _MicCapture, stream: int
) -> None:
    recorder, engine = mic_capture
    recorder.start()
    if stream == 0:
        engine.mic_format = _stream_format(44_100.0)
    else:
        # A rate change cannot mask a change to how the same bytes decode.
        engine.stream_format = replace(_stream_format(44_100.0), is_big_endian=True)
    engine.notify(100 + stream, capture_module.kAudioStreamPropertyVirtualFormat)
    assert recorder.wait_for_capture_failure(timeout=5)
    engine.mic_format = engine.stream_format = _stream_format()
    with pytest.raises(
        RuntimeError, match=f"Aggregate input stream {stream} format changed"
    ):
        recorder.stop()


def test_unavailable_clock_listener_leaves_stream_listeners_active(
    mic_capture: _MicCapture,
) -> None:
    recorder, engine = mic_capture
    engine.unsupported_selector = kAudioDevicePropertyNominalSampleRate
    recorder.start()
    assert (11, kAudioTapPropertyFormat) in engine.listeners
    engine.aggregate_sample_rate = 44_100.0
    engine.notify(100, capture_module.kAudioStreamPropertyVirtualFormat)
    assert recorder.wait_for_capture_failure(timeout=5)
    with pytest.raises(RuntimeError, match="Aggregate sample rate changed"):
        recorder.stop()


def test_rate_change_before_listener_registration_fails_start_cleanly(
    mic_capture: _MicCapture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder, engine = mic_capture
    rates = iter([48_000.0, 44_100.0])
    monkeypatch.setattr(
        engine, "describe_aggregate_sample_rate", lambda device: next(rates)
    )
    with pytest.raises(RuntimeError, match="Aggregate sample rate changed"):
        recorder.start()
    assert not recorder.capture_failed
    assert not recorder.needs_cleanup
    assert not engine.listeners
    assert not list(tmp_path.iterdir())


def test_stop_detects_a_rate_change_without_a_notification(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outputs = _paths(tmp_path, 2)
    recorder, engine = _start_with_one_frame_per_track(monkeypatch, outputs)
    engine.aggregate_sample_rate = 44_100.0
    with pytest.raises(RuntimeError, match="Aggregate sample rate changed"):
        recorder.stop()
    assert _saved_frames(_partial_paths(outputs)) == [b"\x01\x00", b"\x02\x00"]


def test_notification_during_failed_start_leaves_no_capture_failure(
    mic_capture: _MicCapture, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder, engine = mic_capture

    def fail_start(session: capture_module._TapCaptureSession) -> None:
        engine.aggregate_sample_rate = 44_100.0
        engine.notify(55, kAudioDevicePropertyNominalSampleRate)
        assert recorder.wait_for_capture_failure(timeout=5)
        raise OSError("device start failed")

    monkeypatch.setattr(engine, "start", fail_start)
    with pytest.raises(OSError, match="device start failed"):
        recorder.start()
    assert not recorder.capture_failed
    assert not recorder.needs_cleanup


def test_tracks_share_one_anchor_when_directory_changes_between_workers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_directory, later_directory, relative_paths = _relative_track_directories(
        tmp_path
    )
    later_contents = {path: path.read_bytes() for path in later_directory.iterdir()}
    monkeypatch.chdir(start_directory)
    recorder = _simulated_recorder(monkeypatch, relative_paths)
    start = core_module._AudioWorker.start

    def start_then_change_directory(
        worker: core_module._AudioWorker, config: Any
    ) -> None:
        start(worker, config)
        if worker.track_index == 0:
            monkeypatch.chdir(later_directory)

    monkeypatch.setattr(core_module._AudioWorker, "start", start_then_change_directory)

    recorder.start()
    recorder.stop()

    assert sorted(path.name for path in start_directory.iterdir()) == [
        "track-0.wav",
        "track-1.wav",
    ]
    assert {
        path: path.read_bytes() for path in later_directory.iterdir()
    } == later_contents


def test_start_rejects_paths_that_coincide_from_the_start_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_directory, later_directory, _ = _relative_track_directories(tmp_path)
    monkeypatch.chdir(start_directory)
    recorder = MultitrackAudioRecorder(
        [11, 12],
        [Path("track-1.wav"), later_directory / "track-1.wav"],
    )
    recorder._core._capture_engine = cast(Any, _UntouchedEngine())
    monkeypatch.chdir(later_directory)

    with pytest.raises(ValueError, match="tracks 0 and 1 refer to the same"):
        recorder.start()

    assert recorder._core._lifecycle_state == "idle"
    assert recorder.needs_cleanup is False
    assert (later_directory / "track-1.wav").read_bytes() == b"unrelated track-1.wav"


def test_absolute_paths_record_from_a_deleted_working_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_paths = _paths(tmp_path, 2)
    deleted_directory = tmp_path / "deleted"
    deleted_directory.mkdir()
    recorder = _simulated_recorder(monkeypatch, output_paths)
    monkeypatch.chdir(deleted_directory)
    deleted_directory.rmdir()

    recorder.start()
    recorder.stop()
    monkeypatch.chdir(tmp_path)

    assert all(path.exists() for path in output_paths)


def test_start_interrupted_right_after_its_claim_returns_to_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupt() -> None:
        raise KeyboardInterrupt

    recorder = MultitrackAudioRecorder([11, 12], _paths(tmp_path, 2))
    recorder._core._capture_engine = cast(Any, _UntouchedEngine())
    monkeypatch.setattr(recorder._core._capture_failure_event, "for_start", interrupt)

    with pytest.raises(KeyboardInterrupt):
        recorder.start()

    assert recorder._core._lifecycle_state == "idle"
    assert recorder.needs_cleanup is False


def test_rollback_restores_output_files_after_chdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_directory, later_directory, relative_paths = _relative_track_directories(
        tmp_path
    )
    for path in relative_paths:
        (start_directory / path).write_bytes(b"original " + path.name.encode())
    start_contents = {path: path.read_bytes() for path in start_directory.iterdir()}
    later_files = {
        path: (path.read_bytes(), path.stat().st_ino)
        for path in later_directory.iterdir()
    }
    monkeypatch.chdir(start_directory)
    recorder = MultitrackAudioRecorder([11, 12], relative_paths)
    _start_test_workers(recorder)
    for worker, data in zip(
        recorder._core._workers,
        (b"\x01\x00", b"\x02\x00"),
        strict=True,
    ):
        assert enqueue_audio(worker, data, 1)

    kept_paths = _partial_paths([start_directory / path for path in relative_paths])
    _around_rename(
        monkeypatch, kept_paths[1], before=_raise(OSError("second publish failed"))
    )
    monkeypatch.chdir(later_directory)

    with pytest.raises(OSError, match="second publish failed"):
        recorder.stop()

    assert {path: path.read_bytes() for path in start_contents} == start_contents
    assert sorted(start_directory.iterdir()) == sorted([*start_contents, *kept_paths])
    assert {
        path: (path.read_bytes(), path.stat().st_ino)
        for path in later_directory.iterdir()
    } == later_files
    assert recorder.needs_cleanup is False


def test_rollback_retries_backup_restore_and_preserves_originals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_paths = _paths(tmp_path, 2)
    original_contents = [b"original-one", b"original-two"]
    for path, content in zip(output_paths, original_contents, strict=True):
        path.write_bytes(content)

    recorder = MultitrackAudioRecorder([11, 12], output_paths)
    _start_test_workers(recorder)
    for worker, data in zip(
        recorder._core._workers,
        (b"\x01\x00", b"\x02\x00"),
        strict=True,
    ):
        assert enqueue_audio(worker, data, 1)

    kept_paths = _partial_paths(output_paths)
    _around_rename(
        monkeypatch, kept_paths[1], before=_raise(OSError("second publish failed"))
    )
    real_restore = core_module._move_exclusive
    restore_attempts = 0

    def fail_first_restore(
        source: Path, target: Path, identity: os.stat_result
    ) -> None:
        nonlocal restore_attempts
        if source.name.endswith(".catap-backup"):
            restore_attempts += 1
            if restore_attempts == 1:
                raise OSError("backup restore failed")
        real_restore(source, target, identity)

    monkeypatch.setattr(core_module, "_move_exclusive", fail_first_restore)

    with pytest.raises(OSError, match="second publish failed") as raised:
        recorder.stop()

    (backup,) = tmp_path.glob("*.catap-backup")
    assert str(raised.value) == (
        "Failed to save the recording: second publish failed. "
        "Recovery pending for track 0: backup restore failed. "
        f"Original backup for track 0 ({output_paths[0]}) at {backup}. "
        f"{_kept_in(kept_paths)}"
    )
    assert recorder.needs_cleanup
    assert output_paths[0].exists() is False
    assert output_paths[1].read_bytes() == original_contents[1]
    assert backup.read_bytes() == original_contents[0]
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]

    # A new file can appear before the user retries stop().
    output_paths[0].write_bytes(b"new file")
    with pytest.raises(OSError, match="second publish failed") as conflict:
        recorder.stop()

    assert "FileExistsError" in conflict.value.__notes__[1]
    assert "Unverified file at output path" in str(conflict.value)
    assert recorder.needs_cleanup
    assert output_paths[0].read_bytes() == b"new file"
    assert backup.read_bytes() == original_contents[0]
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    output_paths[0].unlink()

    # The retry finishes the rollback and reports the unsaved recording again.
    with pytest.raises(OSError, match="second publish failed") as retried:
        recorder.stop()

    assert str(retried.value) == (
        f"Failed to save the recording: second publish failed. {_kept_in(kept_paths)}"
    )
    assert retried.value.__notes__ == ["Failed to stop recording cleanly"]
    assert [path.read_bytes() for path in output_paths] == original_contents
    # An occupied output was detected before calling the restore operation.
    assert restore_attempts == 2
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == sorted([*kept_paths, *output_paths])


def test_commit_retries_backup_unlink_without_rolling_back_published_wavs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_paths = _paths(tmp_path, 2)
    for path in output_paths:
        path.write_bytes(b"preexisting")

    recorder = MultitrackAudioRecorder([11, 12], output_paths)
    _start_test_workers(recorder)
    for worker, data in zip(
        recorder._core._workers,
        (b"\x01\x00", b"\x02\x00"),
        strict=True,
    ):
        assert enqueue_audio(worker, data, 1)

    real_unlink = Path.unlink
    backup_unlink_attempts = 0

    def fail_first_backup_unlink(
        path: Path,
        missing_ok: bool = False,
    ) -> None:
        nonlocal backup_unlink_attempts
        if path.name.endswith(".catap-backup"):
            backup_unlink_attempts += 1
            if backup_unlink_attempts == 1:
                raise OSError("backup unlink failed")
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_first_backup_unlink)

    with pytest.raises(OSError, match="backup unlink failed"):
        recorder.stop()

    assert recorder.needs_cleanup
    first_stop_contents = [path.read_bytes() for path in output_paths]
    assert all(content.startswith(b"RIFF") for content in first_stop_contents)

    recorder.stop()

    assert [path.read_bytes() for path in output_paths] == first_stop_contents
    assert list(tmp_path.glob("*.catap-backup")) == []
    assert backup_unlink_attempts >= 2
    assert recorder.needs_cleanup is False


@pytest.mark.parametrize("operation", ["commit", "discard", "restore"])
@pytest.mark.parametrize("replacement", ["file", "symlink-to-backup", "stale-stat"])
def test_retry_never_removes_or_restores_a_replacement_backup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
    replacement: str,
) -> None:
    outputs = _paths(tmp_path, 2)
    outputs[0].write_bytes(b"previous take")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    partials = _partial_paths(outputs)
    restore = core_module._move_exclusive
    unlink = Path.unlink

    def fail_restore(source: Path, target: Path, identity: os.stat_result) -> None:
        if source.name.endswith(".catap-backup"):
            raise PermissionError("backup busy")
        restore(source, target, identity)

    def fail_unlink(path: Path, missing_ok: bool = False) -> None:
        if path.name.endswith(".catap-backup"):
            raise PermissionError("backup busy")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        if operation != "commit":
            fail_at = partials[1] if operation == "restore" else partials[0]
            _around_rename(patch, fail_at, before=_raise(OSError("publish denied")))
        patch.setattr(core_module, "_move_exclusive", fail_restore)
        patch.setattr(Path, "unlink", fail_unlink)
        with pytest.raises(OSError, match=r"backup busy|publish denied") as first:
            recorder.stop()

    assert recorder.needs_cleanup
    (backup,) = tmp_path.glob("*.catap-backup")
    original = backup.rename(tmp_path / "moved-backup")
    if replacement == "symlink-to-backup":
        backup.symlink_to(original)
    else:
        # Size and modification time alone cannot identify our backup.
        backup.write_bytes(b"X" * original.stat().st_size)
        stamp = original.stat().st_mtime_ns
        os.utime(backup, ns=(stamp, stamp))

    lstat = Path.lstat

    def stale_lookup(path: Path) -> os.stat_result:
        return lstat(original if path == backup else path)

    with monkeypatch.context() as patch:
        if replacement == "stale-stat":
            patch.setattr(Path, "lstat", stale_lookup)
        with pytest.raises(OSError, match="Unverified backup") as retry:
            recorder.stop()

    assert recorder.needs_cleanup
    assert original.read_bytes() == b"previous take"
    if replacement == "symlink-to-backup":
        assert backup.readlink() == original
    else:
        assert backup.read_bytes() == b"X" * original.stat().st_size
    if operation == "restore":
        assert not outputs[0].exists()
    elif operation == "discard":
        assert outputs[0].read_bytes() == b"previous take"
    tracks = outputs if operation == "commit" else partials
    assert _saved_frames(tracks) == [b"\x01\x00", b"\x02\x00"]
    assert str(backup) in str(first.value)
    assert "unverified" in str(retry.value).lower()
    assert str(backup) in str(retry.value)

    backup.unlink()
    original.rename(backup)
    if operation == "commit":
        recorder.stop()
    else:
        with pytest.raises(OSError, match="publish denied") as finished:
            recorder.stop()
        assert str(backup) not in str(finished.value)
        assert outputs[0].read_bytes() == b"previous take"
    assert not recorder.needs_cleanup
    assert not backup.exists()
    assert _saved_frames(tracks) == [b"\x01\x00", b"\x02\x00"]


def test_commit_does_not_delete_a_backup_modified_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outputs = _paths(tmp_path, 2)
    outputs[0].write_bytes(b"previous take")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)

    def change_backup() -> None:
        (backup,) = tmp_path.glob("*.catap-backup")
        before = backup.stat()
        backup.write_bytes(b"unrelated")
        assert os.path.samestat(before, backup.stat())

    _around_rename(monkeypatch, _partial_paths(outputs)[0], after=change_backup)
    with pytest.raises(OSError, match="Unverified backup path") as raised:
        recorder.stop()
    (backup,) = tmp_path.glob("*.catap-backup")
    assert "Tracks saved" in str(raised.value)
    assert str(backup) in str(raised.value)
    assert recorder.needs_cleanup
    assert backup.read_bytes() == b"unrelated"
    backup.rename(tmp_path / "rescued")
    recorder.stop()
    assert not recorder.needs_cleanup
    assert _saved_frames(outputs) == [b"\x01\x00", b"\x02\x00"]


@pytest.mark.parametrize("has_audio", [True, False])
def test_cli_broken_pipe_does_not_publish_an_unfinished_take(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    has_audio: bool,
) -> None:
    outputs = _paths(tmp_path, 2)
    outputs[0].write_bytes(b"previous take")
    original = _file_identity(outputs[0])
    recorder, _ = _two_track_recorder(monkeypatch, outputs)

    def fail() -> None:
        if has_audio:
            _give_each_track_one_frame(recorder)
        raise BrokenPipeError("pipe closed")

    result = cli._run_capture(
        recorder, 0, on_started=fail, on_stopped=lambda: pytest.fail("unexpected save")
    )
    error = capsys.readouterr().err
    assert result == 1
    assert "pipe closed" in error
    assert "Traceback" not in error
    assert not recorder.is_recording
    assert not recorder.needs_cleanup
    assert recorder.capture_failed
    assert _file_identity(outputs[0]) == original
    assert not outputs[1].exists()
    if has_audio:
        kept = _partial_paths(outputs)
        assert _kept_in(kept) in error
        assert _saved_frames(kept) == [b"\x01\x00", b"\x02\x00"]
    else:
        assert list(tmp_path.iterdir()) == [outputs[0]]

    recorder.start()
    _give_each_track_one_frame(recorder)
    recorder.stop()
    assert _saved_frames(outputs) == [b"\x01\x00", b"\x02\x00"]
    assert not recorder.capture_failed


@pytest.mark.parametrize("rollback", [False, True], ids=["commit", "rollback"])
@pytest.mark.parametrize("still_blocked", [False, True], ids=["resolved", "pending"])
def test_cli_reports_locations_after_its_cleanup_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    rollback: bool,
    still_blocked: bool,
) -> None:
    outputs = _paths(tmp_path, 2)
    outputs[0].write_bytes(b"previous take")
    recorder, _ = _two_track_recorder(monkeypatch, outputs)
    restore = core_module._move_exclusive
    unlink = Path.unlink
    attempts = 0

    def interrupt(path: Path) -> None:
        nonlocal attempts
        if not path.name.endswith(".catap-backup"):
            return
        attempts += 1
        if attempts == 1:
            raise PermissionError("backup busy")
        if still_blocked and attempts == 2:
            raise TimeoutError("backup unavailable on retry")

    def restore_backup(source: Path, target: Path, identity: os.stat_result) -> None:
        interrupt(source)
        restore(source, target, identity)

    def unlink_backup(path: Path, missing_ok: bool = False) -> None:
        interrupt(path)
        unlink(path, missing_ok=missing_ok)

    def on_started() -> None:
        _give_each_track_one_frame(recorder)
        if rollback:
            _around_rename(
                monkeypatch,
                _partial_paths(outputs)[1],
                before=_raise(OSError("publish denied")),
            )

    monkeypatch.setattr(core_module, "_move_exclusive", restore_backup)
    monkeypatch.setattr(Path, "unlink", unlink_backup)
    result = cli._run_capture(
        recorder,
        0,
        on_started=on_started,
        on_stopped=lambda: pytest.fail("save failed"),
    )
    error = capsys.readouterr().err
    assert result == 1
    assert attempts == 2
    assert "backup busy" not in error
    if still_blocked:
        assert recorder.needs_cleanup
        (backup,) = tmp_path.glob("*.catap-backup")
        assert "backup unavailable on retry" in error
        assert str(backup) in error
        assert backup.read_bytes() == b"previous take"
        if rollback:
            with pytest.raises(OSError, match="publish denied"):
                recorder.stop()
        else:
            recorder.stop()
    else:
        assert ".catap-backup" not in error
    assert not recorder.needs_cleanup
    assert not list(tmp_path.glob("*.catap-backup"))
    if rollback:
        assert "publish denied" in error
        assert _kept_in(_partial_paths(outputs)) in error
        assert outputs[0].read_bytes() == b"previous take"
    else:
        assert "Tracks saved" in error
        if not still_blocked:
            assert "cleanup succeeded on retry" in error
        assert _saved_frames(outputs) == [b"\x01\x00", b"\x02\x00"]


def test_backup_copy_cannot_write_through_a_reused_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outputs = _paths(tmp_path, 2)
    outputs[0].write_bytes(b"previous take")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    partials = _partial_paths(outputs)
    mkstemp = core_module.tempfile.mkstemp
    moved = tmp_path / "moved-backup"

    def substitute(**kwargs: Any) -> tuple[int, str]:
        fd, name = mkstemp(**kwargs)
        backup = Path(name)
        backup.rename(moved)
        backup.write_bytes(b"unrelated")
        return fd, name

    monkeypatch.setattr(core_module.tempfile, "mkstemp", substitute)
    with pytest.raises(OSError, match="backup"):
        recorder.stop()

    (backup,) = tmp_path.glob("*.catap-backup")
    assert backup.read_bytes() == b"unrelated"
    assert outputs[0].read_bytes() == b"previous take"
    assert _saved_frames(partials) == [b"\x01\x00", b"\x02\x00"]
    assert recorder.needs_cleanup
    backup.unlink()
    with pytest.raises(OSError, match="backup"):
        recorder.stop()
    assert not recorder.needs_cleanup


def test_stop_retries_bare_aggregate_cleanup_without_losing_id() -> None:
    class _RetryingAggregateEngine(FakeCaptureEngine):
        def __init__(self) -> None:
            super().__init__()
            self.destroy_calls: list[int] = []

        def destroy_aggregate_device(self, device_id: int) -> None:
            self.destroy_calls.append(device_id)
            if len(self.destroy_calls) == 1:
                raise OSError("aggregate cleanup failed")

    engine = _RetryingAggregateEngine()
    recorder = MultitrackAudioRecorder(
        [11],
        [None],
        on_track_buffer=lambda track_index, buffer: None,
    )
    recorder._core._capture_engine = engine
    recorder._core._aggregate_device_id = 55
    recorder._core._lifecycle_state = "cleanup_failed"

    with pytest.raises(OSError, match="aggregate cleanup failed"):
        recorder.stop()

    assert recorder._core._aggregate_device_id == 55
    assert recorder.needs_cleanup

    recorder.stop()

    assert engine.destroy_calls == [55, 55]
    assert recorder._core._aggregate_device_id is None
    assert recorder.needs_cleanup is False


def test_stop_retries_drift_watch_close() -> None:
    class _RetryingWatch:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            if self.close_calls == 1:
                raise OSError("listener removal failed")

    watch = _RetryingWatch()
    recorder = MultitrackAudioRecorder(
        [11],
        [None],
        on_track_buffer=lambda track_index, buffer: None,
    )
    recorder._core._drift_watch = cast(Any, watch)
    recorder._core._lifecycle_state = "cleanup_failed"

    with pytest.raises(OSError, match="listener removal failed"):
        recorder.stop()

    assert recorder._core._drift_watch is watch
    assert recorder.needs_cleanup

    recorder.stop()

    assert watch.close_calls == 2
    assert recorder._core._drift_watch is None
    assert recorder.needs_cleanup is False


class _VanishingTapEngine(FakeCaptureEngine):
    """Capture engine whose close() can fail and whose taps can disappear."""

    def __init__(self) -> None:
        super().__init__(_stream_format(), track_count=2)
        self.close_error: OSError | None = None
        self.taps_gone = False

    def describe_tap_stream(self, tap_id: int) -> capture_module._TapStreamFormat:
        if self.taps_gone:
            raise AudioTapNotFoundError(f"Audio tap {tap_id} is no longer available.")
        return super().describe_tap_stream(tap_id)

    def close(self, session: capture_module._TapCaptureSession) -> None:
        if self.close_error is not None:
            raise self.close_error
        super().close(session)


def test_stop_reports_a_tap_that_disappeared_during_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recorder = _simulated_recorder(monkeypatch, _paths(tmp_path, 2))
    engine = _VanishingTapEngine()
    recorder._core._capture_engine = engine
    recorder.start()
    engine.taps_gone = True

    with pytest.raises(OSError, match=r"^Tap 11 disappeared during capture"):
        recorder.stop()

    assert recorder.capture_failed is True
    assert recorder.needs_cleanup is False
    assert list(tmp_path.iterdir()) == []


def test_retried_stop_finishes_after_the_taps_are_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(core_module, "_ABANDONED_NATIVE_CAPTURES", [])
    recorder = _simulated_recorder(monkeypatch, _paths(tmp_path, 2))
    engine = _VanishingTapEngine()
    recorder._core._capture_engine = engine
    recorder.start()
    engine.close_error = OSError("close failed")
    with pytest.raises(OSError, match="close failed"):
        recorder.stop()
    assert recorder.needs_cleanup is True

    # The recorder does not own the taps, so they can be destroyed between
    # the two calls. The capture ended with the first one.
    engine.close_error = None
    engine.taps_gone = True
    recorder.stop()

    assert recorder.needs_cleanup is False
    assert recorder._core._lifecycle_state == "idle"


def test_stop_finishes_a_failed_start_after_the_taps_are_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail_start(session: capture_module._TapCaptureSession) -> None:
        del session
        raise OSError("device start failed")

    monkeypatch.setattr(core_module, "_ABANDONED_NATIVE_CAPTURES", [])
    recorder = _simulated_recorder(monkeypatch, _paths(tmp_path, 2))
    engine = _VanishingTapEngine()
    monkeypatch.setattr(engine, "start", fail_start)
    recorder._core._capture_engine = engine
    engine.close_error = OSError("close failed")
    with pytest.raises(OSError, match="device start failed"):
        recorder.start()
    assert recorder.needs_cleanup is True

    # No capture ran, so taps destroyed since then are not a capture failure.
    engine.close_error = None
    engine.taps_gone = True
    recorder.stop()

    assert recorder.needs_cleanup is False
    assert list(tmp_path.iterdir()) == []


def _two_track_recorder(
    monkeypatch: pytest.MonkeyPatch, output_paths: list[Path]
) -> tuple[MultitrackAudioRecorder, _VanishingTapEngine]:
    """Return a simulated two-track recorder that has not been started."""
    monkeypatch.setattr(core_module, "_ABANDONED_NATIVE_CAPTURES", [])
    recorder = _simulated_recorder(monkeypatch, output_paths)
    engine = _VanishingTapEngine()
    recorder._core._capture_engine = engine
    return recorder, engine


def _give_each_track_one_frame(recorder: MultitrackAudioRecorder) -> None:
    for index, worker in enumerate(recorder._core._workers):
        assert enqueue_audio(worker, bytes([index + 1, 0]), 1)


def _start_with_one_frame_per_track(
    monkeypatch: pytest.MonkeyPatch, output_paths: list[Path]
) -> tuple[MultitrackAudioRecorder, _VanishingTapEngine]:
    """Start a simulated two-track capture and give each track one frame."""
    recorder, engine = _two_track_recorder(monkeypatch, output_paths)
    recorder.start()
    _give_each_track_one_frame(recorder)
    return recorder, engine


def _saved_frames(output_paths: list[Path]) -> list[bytes]:
    frames: list[bytes] = []
    for path in output_paths:
        with wave.open(str(path), "rb") as wav_file:
            frames.append(wav_file.readframes(wav_file.getnframes()))
    return frames


def _file_identity(path: Path) -> tuple[int, int, bytes]:
    """Return what changes if a file is replaced or rewritten."""
    path_stat = path.stat()
    return path_stat.st_ino, path_stat.st_mtime_ns, path.read_bytes()


def test_a_stopped_recorder_is_collected_once_the_program_drops_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recorder = _simulated_recorder(monkeypatch, _paths(tmp_path, 1))
    recorder.start()
    recorder.stop()
    core = weakref.ref(recorder._core)

    del recorder
    gc.collect()

    # The registry of recorders to stop at exit holds it only weakly.
    assert core() is None


def test_stop_that_cannot_close_the_capture_saves_every_track(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, engine = _start_with_one_frame_per_track(monkeypatch, output_paths)
    failure = OSError("close failed")
    engine.close_error = failure

    with pytest.raises(OSError, match="close failed") as raised:
        recorder.stop()

    assert raised.value is failure
    assert failure.__notes__[0] == "Failed to stop recording cleanly"
    # The IOProc may still run, so the native recorder had to be kept alive.
    assert any("Retained native recorder state" in note for note in failure.__notes__)
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is True
    assert recorder.capture_failed is False
    assert _saved_frames(output_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == output_paths


@pytest.mark.parametrize("finish", ["stop", "close"])
def test_cleanup_after_a_failed_capture_close_leaves_the_saved_tracks_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, finish: str
) -> None:
    def fail_layout_read(device_id: int) -> list[capture_module._TapStreamFormat]:
        del device_id
        raise OSError("aggregate is gone")

    output_paths = _paths(tmp_path, 2)
    recorder, engine = _start_with_one_frame_per_track(monkeypatch, output_paths)
    engine.close_error = OSError("close failed")
    with pytest.raises(OSError, match="close failed"):
        recorder.stop()
    saved = [_file_identity(path) for path in output_paths]

    # The capture ended with the first call, and the aggregate may no longer
    # answer by the second.
    engine.close_error = None
    monkeypatch.setattr(engine, "describe_aggregate_input_streams", fail_layout_read)
    getattr(recorder, finish)()

    assert recorder.needs_cleanup is False
    assert recorder.capture_failed is False
    assert [_file_identity(path) for path in output_paths] == saved
    assert sorted(tmp_path.iterdir()) == output_paths


def _partial_paths(output_paths: list[Path]) -> list[Path]:
    """Return each track's partial file."""
    partial_paths: list[Path] = []
    for path in output_paths:
        (partial_path,) = path.parent.glob(f"{path.name}.*.partial")
        partial_paths.append(partial_path)
    return partial_paths


def _kept_in(partial_paths: list[Path]) -> str:
    """Return the sentence that tells the user where each track's audio is."""
    files = ", ".join(
        f"{path} (track {index})" for index, path in enumerate(partial_paths)
    )
    return f"The recorded audio was kept in {files}"


def _around_rename(
    monkeypatch: pytest.MonkeyPatch,
    renamed: Path,
    *,
    before: Callable[[], object] = lambda: None,
    after: Callable[[], object] = lambda: None,
) -> None:
    """Call hooks around the rename of one track's partial file."""
    real_publish = core_module._OutputPublishEntry.publish

    def publish(entry: core_module._OutputPublishEntry) -> None:
        if entry.file.partial_path != renamed:
            return real_publish(entry)
        before()
        real_publish(entry)
        after()

    monkeypatch.setattr(core_module._OutputPublishEntry, "publish", publish)


def _raise(error: BaseException) -> Callable[[], None]:
    def hook() -> None:
        raise error

    return hook


@pytest.mark.parametrize(
    "earlier", [None, b"earlier recording"], ids=["new-files", "replaced-files"]
)
def test_stop_that_cannot_save_one_track_keeps_every_track_and_names_its_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, earlier: bytes | None
) -> None:
    output_paths = _paths(tmp_path, 2)
    if earlier is not None:
        for path in output_paths:
            path.write_bytes(earlier)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)

    # The first track is already in place when the second cannot be moved.
    with monkeypatch.context() as patch:
        _around_rename(
            patch, kept_paths[1], before=_raise(PermissionError("publish denied"))
        )
        with pytest.raises(OSError, match="publish denied") as raised:
            recorder.stop()

    assert str(raised.value) == (
        f"Failed to save the recording: publish denied. {_kept_in(kept_paths)}"
    )
    assert isinstance(raised.value.__cause__, PermissionError)
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.needs_cleanup is False
    assert recorder.capture_failed is True
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    if earlier is None:
        assert sorted(tmp_path.iterdir()) == sorted(kept_paths)
    else:
        assert [path.read_bytes() for path in output_paths] == [earlier, earlier]
        assert sorted(tmp_path.iterdir()) == sorted([*kept_paths, *output_paths])

    # The kept files are the user's from here on. The next recording does not
    # delete or reuse them.
    recorder.start()
    recorder.stop()

    assert _saved_frames(output_paths) == [b"", b""]
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]


def test_stop_that_cannot_back_up_an_output_file_keeps_every_track(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail_copy(source: int, target: int, state: None, flags: int) -> int:
        ctypes.set_errno(errno.ENOSPC)
        return -1

    output_paths = _paths(tmp_path, 2)
    for path in output_paths:
        path.write_bytes(b"earlier recording")
    earlier = [_file_identity(path) for path in output_paths]
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    monkeypatch.setattr(core_module, "_fcopyfile", fail_copy)

    with pytest.raises(OSError, match="Failed to save the recording") as raised:
        recorder.stop()

    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.__cause__.errno == errno.ENOSPC
    assert str(raised.value).endswith(_kept_in(kept_paths))
    assert recorder.needs_cleanup is False
    assert [_file_identity(path) for path in output_paths] == earlier
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == sorted([*kept_paths, *output_paths])


def test_stop_keeps_every_track_when_an_output_file_appears_while_it_saves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    _around_rename(
        monkeypatch,
        kept_paths[0],
        after=lambda: output_paths[1].write_bytes(b"written by someone else"),
    )

    with pytest.raises(OSError, match=r"^Failed to save the recording: ") as raised:
        recorder.stop()

    assert isinstance(raised.value.__cause__, RuntimeError)
    assert str(raised.value) == (
        "Failed to save the recording: A file appeared at the output path "
        f"while saving: {output_paths[1]}. "
        f"{_kept_in(kept_paths)}"
    )
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert not output_paths[0].exists()
    assert output_paths[1].read_bytes() == b"written by someone else"


def test_stop_keeps_every_track_when_an_output_file_changes_while_it_saves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    for path in output_paths:
        path.write_bytes(b"earlier recording")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    _around_rename(
        monkeypatch,
        kept_paths[0],
        after=lambda: output_paths[1].write_bytes(b"rewritten by someone else"),
    )

    with pytest.raises(OSError, match=r"^Failed to save the recording: ") as raised:
        recorder.stop()

    assert isinstance(raised.value.__cause__, RuntimeError)
    assert str(raised.value) == (
        "Failed to save the recording: Output file changed while saving: "
        f"{output_paths[1]}. {_kept_in(kept_paths)}"
    )
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert output_paths[0].read_bytes() == b"earlier recording"
    assert output_paths[1].read_bytes() == b"rewritten by someone else"


def test_stop_keeps_every_track_when_an_output_path_is_not_a_regular_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    output_paths[1].mkdir()

    with pytest.raises(OSError, match=r"^Failed to save the recording: ") as raised:
        recorder.stop()

    assert isinstance(raised.value.__cause__, OSError)
    assert str(raised.value) == (
        "Failed to save the recording: Output path is not a regular file: "
        f"{output_paths[1]}. {_kept_in(kept_paths)}"
    )
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert not output_paths[0].exists()
    assert output_paths[1].is_dir()


def test_a_track_that_cannot_be_moved_back_is_named_where_it_is_until_a_retry_moves_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    _around_rename(
        monkeypatch, kept_paths[1], before=_raise(PermissionError("publish denied"))
    )
    real_restore = core_module._move_exclusive
    moves_back = 0

    def fail_first_move_back(
        source: Path, target: Path, identity: os.stat_result
    ) -> None:
        nonlocal moves_back
        if target == kept_paths[0]:
            moves_back += 1
            if moves_back == 1:
                raise PermissionError("move back failed")
        real_restore(source, target, identity)

    monkeypatch.setattr(core_module, "_move_exclusive", fail_first_move_back)

    with pytest.raises(OSError, match="publish denied") as raised:
        recorder.stop()

    # The first track is still at its output path.
    assert str(raised.value) == (
        "Failed to save the recording: publish denied. "
        "Recovery pending for track 0: move back failed. The recorded audio was "
        f"kept in {output_paths[0]} (track 0), {kept_paths[1]} (track 1)"
    )
    assert "move back failed" in raised.value.__notes__[1]
    assert recorder.needs_cleanup is True
    assert sorted(tmp_path.iterdir()) == sorted([output_paths[0], kept_paths[1]])

    # The retry moves it back and says where it is now.
    with pytest.raises(OSError, match="publish denied") as retried:
        recorder.stop()

    assert str(retried.value) == (
        f"Failed to save the recording: publish denied. {_kept_in(kept_paths)}"
    )
    assert retried.value.__cause__ is raised.value.__cause__
    assert retried.value.__notes__ == ["Failed to stop recording cleanly"]
    assert moves_back == 2
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == sorted(kept_paths)
    with pytest.raises(RuntimeError, match="Not recording"):
        recorder.stop()


def _disable_exclusive_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    def unsupported(source: bytes, target: bytes, flags: int) -> int:
        ctypes.set_errno(errno.ENOTSUP)
        return -1

    monkeypatch.setattr(core_module, "_renamex_np", unsupported)


@pytest.mark.parametrize("exclusive_rename", [True, False], ids=["native", "fallback"])
def test_publication_cannot_overwrite_a_file_created_after_the_vacancy_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exclusive_rename: bool
) -> None:
    if not exclusive_rename:
        _disable_exclusive_rename(monkeypatch)

    outputs = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    partials = _partial_paths(outputs)
    _around_rename(
        monkeypatch,
        partials[1],
        before=lambda: outputs[1].write_bytes(b"someone else's file"),
    )
    with pytest.raises(OSError, match="Failed to save the recording") as raised:
        recorder.stop()

    assert isinstance(raised.value.__cause__, FileExistsError)
    assert not recorder.needs_cleanup
    assert not outputs[0].exists()
    assert outputs[1].read_bytes() == b"someone else's file"
    assert _saved_frames(partials) == [b"\x01\x00", b"\x02\x00"]


@pytest.mark.parametrize("exclusive_rename", [True, False], ids=["native", "fallback"])
def test_rollback_does_not_overwrite_a_reused_partial_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exclusive_rename: bool
) -> None:
    if not exclusive_rename:
        _disable_exclusive_rename(monkeypatch)

    outputs = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    first, second = _partial_paths(outputs)

    def fail_after_first_name_is_reused() -> None:
        first.symlink_to(tmp_path / "does-not-exist")
        raise PermissionError("publish denied")

    _around_rename(monkeypatch, second, before=fail_after_first_name_is_reused)
    with pytest.raises(OSError, match="publish denied") as raised:
        recorder.stop()

    assert str(raised.value).endswith(_kept_in([outputs[0], second]))
    assert "Recovery pending for track 0" in str(raised.value)
    assert str(first) in str(raised.value)
    assert "FileExistsError" in raised.value.__notes__[1]
    assert first.is_symlink()
    assert _saved_frames([outputs[0], second]) == [b"\x01\x00", b"\x02\x00"]
    assert recorder.needs_cleanup

    first.unlink()
    with pytest.raises(OSError, match="publish denied") as retried:
        recorder.stop()

    assert str(retried.value).endswith(_kept_in([first, second]))
    assert _saved_frames([first, second]) == [b"\x01\x00", b"\x02\x00"]
    assert not recorder.needs_cleanup


@pytest.mark.parametrize("interrupted", ["publish", "move-back", "restore"])
def test_cleanup_handles_a_link_that_succeeded_before_unlink_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interrupted: str
) -> None:
    _disable_exclusive_rename(monkeypatch)
    outputs = _paths(tmp_path, 2)
    if interrupted != "publish":
        outputs[0].write_bytes(b"previous take")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    partials = _partial_paths(outputs)
    _around_rename(monkeypatch, partials[1], before=_raise(OSError("publish denied")))
    unlink = Path.unlink

    def interrupt(path: Path, missing_ok: bool = False) -> None:
        if (
            (interrupted == "publish" and path == partials[0])
            or (interrupted == "move-back" and path == outputs[0])
            or (interrupted == "restore" and path.name.endswith(".catap-backup"))
        ):
            raise PermissionError("unlink denied")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupt)
        with pytest.raises(OSError, match="unlink denied"):
            recorder.stop()

    if interrupted == "publish":
        assert not outputs[0].exists()
    else:
        assert recorder.needs_cleanup
        assert outputs[0].stat().st_nlink == 2
        with pytest.raises(OSError, match="publish denied"):
            recorder.stop()
        assert outputs[0].read_bytes() == b"previous take"
        assert outputs[0].stat().st_nlink == 1
    assert not recorder.needs_cleanup
    assert not list(tmp_path.glob("*.catap-backup"))
    assert _saved_frames(partials) == [b"\x01\x00", b"\x02\x00"]


def test_rollback_stays_pending_if_neither_exclusive_move_is_supported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outputs = _paths(tmp_path, 2)
    outputs[0].write_bytes(b"previous take")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    partials = _partial_paths(outputs)
    _around_rename(monkeypatch, partials[1], before=_raise(OSError("publish denied")))

    def unsupported(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOTSUP, "links unavailable")

    with monkeypatch.context() as patch:
        _disable_exclusive_rename(patch)
        patch.setattr(os, "link", unsupported)
        with pytest.raises(OSError, match="links unavailable") as raised:
            recorder.stop()

    (backup,) = tmp_path.glob("*.catap-backup")
    assert str(backup) in str(raised.value)
    assert recorder.needs_cleanup
    assert backup.read_bytes() == b"previous take"
    assert _saved_frames([outputs[0], partials[1]]) == [b"\x01\x00", b"\x02\x00"]
    with pytest.raises(OSError, match="publish denied"):
        recorder.stop()
    assert not recorder.needs_cleanup
    assert outputs[0].read_bytes() == b"previous take"
    assert _saved_frames(partials) == [b"\x01\x00", b"\x02\x00"]


def test_stop_finishes_its_rollback_when_a_published_track_has_been_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)

    def fail_after_someone_removes_the_first_track() -> None:
        output_paths[0].unlink()
        raise PermissionError("publish denied")

    _around_rename(
        monkeypatch, kept_paths[1], before=fail_after_someone_removes_the_first_track
    )

    with pytest.raises(OSError, match="publish denied") as raised:
        recorder.stop()

    assert str(raised.value) == (
        "Failed to save the recording: publish denied. "
        f"The recorded audio was kept in {kept_paths[1]} (track 1)"
    )
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    # There is nothing to move back, so nothing is left for a retry.
    assert recorder.needs_cleanup is False
    assert list(tmp_path.iterdir()) == [kept_paths[1]]


@pytest.mark.parametrize("missing", [0, 1])
def test_stop_does_not_take_an_older_file_for_a_track_whose_partial_file_is_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing: int
) -> None:
    output_paths = _paths(tmp_path, 2)
    for path in output_paths:
        path.write_bytes(b"older recording")
    older = _file_identity(output_paths[missing])
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    partial_paths = _partial_paths(output_paths)
    partial_paths[missing].unlink()
    kept = 1 - missing

    with pytest.raises(OSError, match=r"^Failed to save the recording: ") as raised:
        recorder.stop()

    cause = raised.value.__cause__
    assert isinstance(cause, FileNotFoundError)
    assert cause.filename == str(partial_paths[missing])
    assert str(raised.value) == (
        f"Failed to save the recording: {cause}. "
        f"The recorded audio was kept in {partial_paths[kept]} (track {kept})"
    )
    assert recorder.needs_cleanup is False
    # Nothing replaced, moved, or restored the file at the lost track's
    # output path.
    assert _file_identity(output_paths[missing]) == older
    assert output_paths[kept].read_bytes() == b"older recording"
    assert _saved_frames([partial_paths[kept]]) == [bytes([kept + 1, 0])]
    assert sorted(tmp_path.iterdir()) == sorted([partial_paths[kept], *output_paths])


@pytest.mark.parametrize("missing", [0, 1])
def test_stop_saves_no_track_when_one_partial_file_is_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing: int
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    partial_paths = _partial_paths(output_paths)
    partial_paths[missing].unlink()
    kept = 1 - missing

    with pytest.raises(OSError, match=r"^Failed to save the recording: ") as raised:
        recorder.stop()

    assert isinstance(raised.value.__cause__, FileNotFoundError)
    assert str(raised.value).endswith(
        f"The recorded audio was kept in {partial_paths[kept]} (track {kept})"
    )
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.needs_cleanup is False
    assert list(tmp_path.iterdir()) == [partial_paths[kept]]


def test_stop_checks_each_partial_file_just_before_saving_its_track(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outputs = _paths(tmp_path, 2)
    for path in outputs:
        path.write_bytes(b"older recording")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    first, second = _partial_paths(outputs)
    moved = tmp_path / "moved.wav"

    def replace_second_track() -> None:
        second.rename(moved)
        second.write_bytes(b"unrelated")

    _around_rename(monkeypatch, first, after=replace_second_track)
    with pytest.raises(OSError, match="Partial file was replaced") as raised:
        recorder.stop()

    assert str(raised.value).endswith(
        f"The recorded audio was kept in {first} (track 0)"
    )
    assert [path.read_bytes() for path in outputs] == [b"older recording"] * 2
    assert second.read_bytes() == b"unrelated"
    assert _saved_frames([first, moved]) == [b"\x01\x00", b"\x02\x00"]
    assert recorder.capture_failed
    assert not recorder.needs_cleanup


def test_stop_leaves_a_file_that_appears_where_a_lost_track_was_to_go(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    kept_paths[1].unlink()
    _around_rename(
        monkeypatch,
        kept_paths[0],
        after=lambda: output_paths[1].write_bytes(b"written by someone else"),
    )

    with pytest.raises(OSError, match="appeared at the output path") as raised:
        recorder.stop()

    # The second track's rename was never called, so the file at its
    # output path is not that track.
    assert str(raised.value).endswith(
        f"The recorded audio was kept in {kept_paths[0]} (track 0)"
    )
    assert recorder.needs_cleanup is False
    assert output_paths[1].read_bytes() == b"written by someone else"
    assert sorted(tmp_path.iterdir()) == sorted([kept_paths[0], output_paths[1]])


def test_stop_keeps_a_partial_file_when_another_file_lands_at_its_output_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)

    def fail_as_someone_writes_the_output_file() -> None:
        output_paths[0].write_bytes(b"written by someone else")
        raise PermissionError("publish denied")

    with monkeypatch.context() as patch:
        _around_rename(
            patch, kept_paths[0], before=fail_as_someone_writes_the_output_file
        )
        with pytest.raises(OSError, match="publish denied") as raised:
            recorder.stop()

    # The first track's partial file is still there, so the file at its
    # output path is not that track and must not be moved over it.
    assert str(raised.value) == (
        f"Failed to save the recording: publish denied. {_kept_in(kept_paths)}"
    )
    assert recorder.needs_cleanup is False
    assert output_paths[0].read_bytes() == b"written by someone else"
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == sorted([*kept_paths, output_paths[0]])


def test_stop_never_moves_a_different_file_of_the_same_size_after_a_failed_rename(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outputs = _paths(tmp_path, 2)
    outputs[0].write_bytes(b"older recording")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    first, second = _partial_paths(outputs)
    moved = tmp_path / "moved.wav"

    def lose_the_first_track() -> None:
        first.rename(moved)
        outputs[0].write_bytes(moved.read_bytes()[:-2] + b"\x03\x00")
        raise TimeoutError("no reply from the file server")

    _around_rename(monkeypatch, first, before=lose_the_first_track)
    with pytest.raises(OSError, match="no reply from the file server") as raised:
        recorder.stop()

    assert str(raised.value).endswith(
        f"The recorded audio was kept in {second} (track 1)"
    )
    assert not first.exists()
    assert _saved_frames([outputs[0], moved, second]) == [
        b"\x03\x00",
        b"\x01\x00",
        b"\x02\x00",
    ]
    assert recorder.needs_cleanup
    (backup,) = tmp_path.glob("*.catap-backup")
    assert backup.read_bytes() == b"older recording"
    assert f"Original backup for track 0 ({outputs[0]}) at {backup}" in str(
        raised.value
    )
    assert f"Unverified recording paths for track 0: {first}, {outputs[0]}" in str(
        raised.value
    )

    outputs[0].unlink()
    with pytest.raises(OSError, match="no reply from the file server"):
        recorder.stop()

    assert outputs[0].read_bytes() == b"older recording"
    assert not recorder.needs_cleanup


@pytest.mark.parametrize("move_aside", [False, True], ids=["left-in-place", "rescued"])
@pytest.mark.parametrize("stale_original", [False, True], ids=["timeout", "stale-stat"])
def test_retry_after_a_lost_rename_reply_preserves_the_original(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    move_aside: bool,
    stale_original: bool,
) -> None:
    outputs = _paths(tmp_path, 2)
    output = outputs[0]
    output.write_bytes(b"only original copy")
    original = output.lstat()
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    first, second = _partial_paths(outputs)
    lstat = Path.lstat

    def unavailable(path: Path) -> os.stat_result:
        if path == output:
            if stale_original:
                return original
            raise TimeoutError("output temporarily unavailable")
        return lstat(path)

    with monkeypatch.context() as patch:

        def lose_reply() -> None:
            patch.setattr(Path, "lstat", unavailable)
            raise TimeoutError("no rename reply")

        _around_rename(patch, first, after=lose_reply)
        with pytest.raises(OSError, match="no rename reply") as first_error:
            recorder.stop()

    (backup,) = tmp_path.glob("*.catap-backup")
    assert backup.read_bytes() == b"only original copy"
    assert recorder.needs_cleanup
    assert _saved_frames([output, second]) == [b"\x01\x00", b"\x02\x00"]
    if move_aside:
        first = output.rename(tmp_path / "rescued.wav")

    with pytest.raises(OSError, match="no rename reply") as retry:
        recorder.stop()

    assert output.read_bytes() == b"only original copy"
    assert not recorder.needs_cleanup
    assert not backup.exists()
    assert _saved_frames([first, second]) == [b"\x01\x00", b"\x02\x00"]
    assert str(backup) in str(first_error.value)
    assert str(output) in str(first_error.value)
    assert "unverified" in str(first_error.value).lower()
    assert retry.value.__cause__ is first_error.value.__cause__
    assert str(backup) not in str(retry.value)


def test_rollback_requires_evidence_when_both_output_and_backup_disappear(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outputs = _paths(tmp_path, 2)
    output = outputs[0]
    output.write_bytes(b"original")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    first, second = _partial_paths(outputs)
    rescued = tmp_path / "rescued.wav"
    hidden = tmp_path / "unavailable"
    backups: list[Path] = []

    def lose_both_paths() -> None:
        (backup,) = tmp_path.glob("*.catap-backup")
        backups.append(backup)
        output.rename(rescued)
        backup.rename(hidden)
        raise TimeoutError("no rename reply")

    _around_rename(monkeypatch, first, after=lose_both_paths)
    with pytest.raises(OSError, match="no rename reply") as raised:
        recorder.stop()

    assert recorder.needs_cleanup
    (backup,) = backups
    assert str(backup) in str(raised.value)
    assert "unverified" in str(raised.value).lower()

    # Seeing a different file at the output does not prove restoration.
    output.write_bytes(b"someone else's file")
    with pytest.raises(OSError, match="no rename reply"):
        recorder.stop()
    assert recorder.needs_cleanup
    assert output.read_bytes() == b"someone else's file"
    output.unlink()
    hidden.rename(backup)
    with pytest.raises(OSError, match="no rename reply"):
        recorder.stop()
    assert output.read_bytes() == b"original"
    assert _saved_frames([rescued, second]) == [b"\x01\x00", b"\x02\x00"]
    assert not recorder.needs_cleanup


@pytest.mark.parametrize("exclusive_rename", [True, False], ids=["native", "fallback"])
@pytest.mark.parametrize("prior", [True, False], ids=["replaced-output", "new-output"])
@pytest.mark.parametrize("failed", [0, 1], ids=["same-track", "later-track"])
def test_rollback_never_restores_over_a_wav_hidden_by_a_stale_lookup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exclusive_rename: bool,
    prior: bool,
    failed: int,
) -> None:
    if not exclusive_rename:
        _disable_exclusive_rename(monkeypatch)
    outputs = _paths(tmp_path, 2)
    output = outputs[0]
    if prior:
        output.write_bytes(b"original")
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    partials = _partial_paths(outputs)
    lstat = Path.lstat

    def missing(path: Path) -> os.stat_result:
        if path == output:
            raise FileNotFoundError
        return lstat(path)

    with monkeypatch.context() as patch:

        def lose_reply() -> None:
            patch.setattr(Path, "lstat", missing)
            raise TimeoutError("no rename reply")

        _around_rename(patch, partials[failed], after=lose_reply)
        for _ in range(2):
            with pytest.raises(OSError, match="no rename reply") as pending:
                recorder.stop()
            assert recorder.needs_cleanup
            assert "Unverified recording paths for track 0" in str(pending.value)
            assert str(output) in str(pending.value)
            assert str(partials[0]) in str(pending.value)

    if prior:
        (backup,) = tmp_path.glob("*.catap-backup")
        assert backup.read_bytes() == b"original"
    assert _saved_frames([output, partials[1]]) == [b"\x01\x00", b"\x02\x00"]
    with pytest.raises(OSError, match="no rename reply") as finished:
        recorder.stop()
    assert not recorder.needs_cleanup
    assert str(finished.value).endswith(_kept_in(partials))
    if prior:
        assert output.read_bytes() == b"original"
    else:
        assert not output.exists()
    assert _saved_frames(partials) == [b"\x01\x00", b"\x02\x00"]


def test_retry_recognizes_a_backup_restore_that_succeeded_but_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outputs = _paths(tmp_path, 2)
    outputs[0].write_bytes(b"original")
    outputs[0].chmod(0o640)
    previous = outputs[0].stat()
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, outputs)
    partials = _partial_paths(outputs)
    _around_rename(monkeypatch, partials[1], before=_raise(OSError("publish denied")))
    restore = core_module._move_exclusive

    def lose_reply(source: Path, target: Path, identity: os.stat_result) -> None:
        restore(source, target, identity)
        if source.name.endswith(".catap-backup"):
            raise TimeoutError("restore reply lost")

    monkeypatch.setattr(core_module, "_move_exclusive", lose_reply)
    with pytest.raises(OSError, match="publish denied"):
        recorder.stop()
    assert recorder.needs_cleanup
    assert outputs[0].read_bytes() == b"original"

    with pytest.raises(OSError, match="publish denied"):
        recorder.stop()
    assert not recorder.needs_cleanup
    assert outputs[0].read_bytes() == b"original"
    assert outputs[0].stat().st_mode == previous.st_mode
    assert outputs[0].stat().st_mtime_ns == previous.st_mtime_ns
    assert _saved_frames(partials) == [b"\x01\x00", b"\x02\x00"]


@pytest.mark.parametrize(
    "older", [b"older recording", None], ids=["over-an-older-file", "at-an-empty-path"]
)
@pytest.mark.parametrize("stale", [False, True], ids=["readable", "stale-handle"])
def test_stop_handles_a_changed_inode_when_a_rename_took_effect_but_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, older: bytes | None, stale: bool
) -> None:
    output_paths = _paths(tmp_path, 2)
    replaced = [] if older is None else output_paths
    if older is not None:
        for path in output_paths:
            path.write_bytes(older)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    read = os.read
    stale_read = False

    def read_stale_source(fd: int, count: int) -> bytes:
        nonlocal stale_read
        if os.fstat(fd).st_nlink == 0:
            stale_read = True
            raise OSError(errno.ESTALE, "stale read handle")
        return read(fd, count)

    def lose_the_reply_for_the_first_track() -> None:
        # Put a copy at the output path so it doesn't have the inode number
        # the partial file was created with. On FAT32 and exFAT that number
        # changes once the file holds data.
        copy = tmp_path / "copy"
        copy.write_bytes(kept_paths[0].read_bytes())
        kept_paths[0].unlink()
        copy.replace(output_paths[0])
        raise TimeoutError("no reply from the file server")

    # The first track is at its output path, but its rename raised.
    with monkeypatch.context() as patch:
        if stale:
            patch.setattr(os, "read", read_stale_source)
        _around_rename(patch, kept_paths[0], before=lose_the_reply_for_the_first_track)
        with pytest.raises(OSError, match="no reply from the file server") as raised:
            recorder.stop()

    if stale:
        assert stale_read
        assert recorder.needs_cleanup
        with pytest.raises(OSError, match="no reply from the file server") as retried:
            recorder.stop()
        assert recorder.needs_cleanup
        for error in (raised, retried):
            message = str(error.value)
            assert "Unverified recording paths for track 0" in message
            assert str(output_paths[0]) in message
            assert str(kept_paths[0]) in message
            assert message.endswith(
                f"The recorded audio was kept in {kept_paths[1]} (track 1)"
            )
            if older is not None:
                (backup,) = tmp_path.glob("*.catap-backup")
                assert str(backup) in message
                assert backup.read_bytes() == older
        # The user independently identifies and saves the unverified take.
        kept_paths[0] = output_paths[0].rename(tmp_path / "rescued.wav")
        with pytest.raises(OSError, match="no reply from the file server"):
            recorder.stop()
    else:
        assert str(raised.value) == (
            "Failed to save the recording: no reply from the file server. "
            f"{_kept_in(kept_paths)}"
        )
    assert recorder.needs_cleanup is False
    assert [path.read_bytes() for path in replaced] == [older] * len(replaced)
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == sorted([*kept_paths, *replaced])


def test_start_that_fails_shows_nothing_of_the_previous_recording(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail_describe(tap_id: int) -> capture_module._TapStreamFormat:
        del tap_id
        raise OSError("describe failed")

    recorder, engine = _start_with_one_frame_per_track(monkeypatch, _paths(tmp_path, 2))
    recorder.stop()
    assert recorder.frames_recorded == 1
    assert len(recorder.stream_formats) == 2
    monkeypatch.setattr(engine, "describe_tap_stream", fail_describe)

    with pytest.raises(OSError, match="describe failed"):
        recorder.start()

    assert recorder.frames_recorded == 0
    assert recorder.duration_seconds == 0.0
    assert recorder.stream_formats == []


def test_stop_keeps_every_track_when_the_device_does_not_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail_stop(session: capture_module._TapCaptureSession) -> None:
        del session
        raise OSError("device stop failed")

    output_paths = _paths(tmp_path, 2)
    recorder, engine = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    monkeypatch.setattr(engine, "stop", fail_stop)

    with pytest.raises(OSError, match="device stop failed") as raised:
        recorder.stop()

    assert str(raised.value).endswith(f". {_kept_in(kept_paths)}")
    assert recorder.capture_failed is True
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == kept_paths


def test_stop_keeps_every_track_when_the_aggregate_layout_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, engine = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    # Only the aggregate stream shows that its format changed. With no
    # hardware clock, a tap's rate still matters.
    monkeypatch.setattr(
        engine,
        "describe_aggregate_input_streams",
        lambda device_id: [_stream_format(), _stream_format(44_100.0)],
    )

    with pytest.raises(
        RuntimeError,
        match=r"^Aggregate input stream 1 format changed during capture "
        r"\(48000 Hz to 44100 Hz\)\. The recorded",
    ) as raised:
        recorder.stop()

    assert str(raised.value).endswith(f". {_kept_in(kept_paths)}")
    assert recorder.capture_failed is True
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == kept_paths


def test_stop_keeps_every_track_when_it_cannot_read_the_aggregate_layout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail_layout_read(device_id: int) -> list[capture_module._TapStreamFormat]:
        del device_id
        raise OSError("stream query failed")

    output_paths = _paths(tmp_path, 2)
    recorder, engine = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    monkeypatch.setattr(engine, "describe_aggregate_input_streams", fail_layout_read)

    with pytest.raises(
        OSError,
        match=r"^Could not verify the aggregate stream layout at stop: "
        r"stream query failed\. ",
    ) as raised:
        recorder.stop()

    assert str(raised.value).endswith(f". {_kept_in(kept_paths)}")
    assert recorder.capture_failed is True
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == kept_paths


def test_stop_keeps_every_track_when_their_frame_totals_differ(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _start_with_one_frame_per_track(monkeypatch, output_paths)
    kept_paths = _partial_paths(output_paths)
    # Buffers are admitted as whole groups, so only a bug makes the totals differ.
    recorder._core._workers[1]._record_accepted_frames(1)

    with pytest.raises(
        RuntimeError,
        match=r"^Worker threads accepted unequal frame totals \(1, 2\)\. ",
    ) as raised:
        recorder.stop()

    assert str(raised.value).endswith(f". {_kept_in(kept_paths)}")
    assert recorder.capture_failed is True
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == kept_paths


def test_stop_deletes_the_file_of_a_track_that_wrote_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _two_track_recorder(monkeypatch, output_paths)
    recorder.start()
    wav_file = recorder._core._workers[1].wav_file
    assert wav_file is not None
    monkeypatch.setattr(
        wav_file, "writeframesraw", lambda data: _raise(OSError("disk full"))()
    )
    _give_each_track_one_frame(recorder)
    kept_path = _partial_paths(output_paths)[0]

    with pytest.raises(OSError, match="disk full") as raised:
        recorder.stop()

    assert str(raised.value) == (
        "Failed to write WAV data: disk full. "
        f"The recorded audio was kept in {kept_path} (track 0)"
    )
    assert recorder.needs_cleanup is False
    assert _saved_frames([kept_path]) == [b"\x01\x00"]
    assert list(tmp_path.iterdir()) == [kept_path]


def test_native_recorder_is_retained_when_io_proc_is_not_destroyed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeNativeRecorder:
        def __init__(self) -> None:
            self.abandon_calls = 0

        def abandon(self) -> None:
            self.abandon_calls += 1

        def close(self) -> None:
            raise AssertionError("unsafe native recorder must not be freed")

    capture_session = capture_module._TapCaptureSession(
        55,
        ctypes.c_void_p(77),
    )
    native_recorder = _FakeNativeRecorder()
    recorder = MultitrackAudioRecorder(
        [11],
        [None],
        on_track_buffer=lambda track_index, buffer: None,
    )
    recorder._core._capture_session = capture_session
    recorder._core._native_recorder = cast(Any, native_recorder)
    retained: list[object] = []
    monkeypatch.setattr(core_module, "_ABANDONED_NATIVE_CAPTURES", retained)

    errors = recorder._core._release_native_recorder(drain_quiesced=True)

    assert len(errors) == 1
    assert "Retained native recorder state" in str(errors[0])
    assert recorder._core._native_recorder is None
    assert retained == [(capture_session, native_recorder)]
    assert native_recorder.abandon_calls == 1


class _InterruptedStartEngine(FakeCaptureEngine):
    """Capture engine that sends Ctrl-C while starting the device."""

    def __init__(self, ctrl_c: CtrlC, presses: int = 1) -> None:
        super().__init__(_stream_format(), track_count=2)
        self._ctrl_c = ctrl_c
        self.presses = presses

    def start(self, session: capture_module._TapCaptureSession) -> None:
        for _ in range(self.presses):
            self._ctrl_c.send()
        self.presses = 0
        super().start(session)


def test_start_is_undone_before_raising_ctrl_c(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctrl_c: CtrlC
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder = _simulated_recorder(monkeypatch, output_paths)
    recorder._core._capture_engine = _InterruptedStartEngine(ctrl_c)

    with pytest.raises(KeyboardInterrupt) as raised:
        recorder.start()

    assert not hasattr(raised.value, "__notes__")
    assert recorder.is_recording is False
    assert recorder._core._lifecycle_state == "idle"
    assert recorder.needs_cleanup is False
    assert list(tmp_path.iterdir()) == []

    # The next recording is saved as usual.
    recorder.start()
    recorder.stop()
    assert all(path.exists() for path in output_paths)


def test_close_waits_for_a_start_that_a_second_ctrl_c_abandoned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctrl_c: CtrlC
) -> None:
    recorder = _simulated_recorder(monkeypatch, _paths(tmp_path, 2))
    recorder._core._capture_engine = _InterruptedStartEngine(ctrl_c, presses=2)

    with pytest.raises(KeyboardInterrupt):
        recorder.start()
    recorder.close()

    assert recorder._core._lifecycle_state == "idle"
    assert recorder.needs_cleanup is False
    assert list(tmp_path.iterdir()) == []


def test_stop_publishes_every_track_before_raising_ctrl_c(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctrl_c: CtrlC
) -> None:
    class _InterruptedStopEngine(FakeCaptureEngine):
        def stop(self, session: capture_module._TapCaptureSession) -> None:
            ctrl_c.send()
            super().stop(session)

    output_paths = _paths(tmp_path, 2)
    recorder = _simulated_recorder(monkeypatch, output_paths)
    recorder._core._capture_engine = _InterruptedStopEngine(
        _stream_format(), track_count=2
    )
    recorder.start()

    with pytest.raises(KeyboardInterrupt):
        recorder.stop()

    assert all(path.exists() for path in output_paths)
    assert recorder._core._lifecycle_state == "idle"
    assert recorder.needs_cleanup is False


def test_with_statement_records_for_as_long_as_its_block_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    recorder, _ = _two_track_recorder(monkeypatch, output_paths)

    with recorder as entered:
        assert entered is recorder
        assert recorder.is_recording is True
        _give_each_track_one_frame(recorder)

    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert _saved_frames(output_paths) == [b"\x01\x00", b"\x02\x00"]
    assert sorted(tmp_path.iterdir()) == output_paths


def _record_in_a_block_that_raises(
    recorder: MultitrackAudioRecorder, error: BaseException
) -> None:
    with recorder:
        _give_each_track_one_frame(recorder)
        raise error


@pytest.mark.parametrize("error_type", [ValueError, KeyboardInterrupt])
def test_with_statement_saves_every_track_when_its_block_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error_type: type[BaseException],
) -> None:
    output_paths = _paths(tmp_path, 2)
    error = error_type("block failed")
    recorder, _ = _two_track_recorder(monkeypatch, output_paths)

    with pytest.raises(error_type) as raised:
        _record_in_a_block_that_raises(recorder, error)

    assert raised.value is error
    assert not hasattr(error, "__notes__")
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert _saved_frames(output_paths) == [b"\x01\x00", b"\x02\x00"]


def test_with_statement_raises_the_error_from_its_block_when_close_also_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_paths = _paths(tmp_path, 2)
    error = ValueError("block failed")
    recorder, engine = _two_track_recorder(monkeypatch, output_paths)
    engine.close_error = OSError("close failed")

    with pytest.raises(ValueError, match="block failed") as raised:
        _record_in_a_block_that_raises(recorder, error)

    assert raised.value is error
    (note,) = error.__notes__
    assert note.startswith("Cleanup failure while exiting recorder:\n")
    assert "OSError: close failed\nFailed to stop recording cleanly" in note
    assert recorder.needs_cleanup is True

    engine.close_error = None
    recorder.close()

    assert recorder.needs_cleanup is False
    assert _saved_frames(output_paths) == [b"\x01\x00", b"\x02\x00"]


def test_with_statement_raises_ctrl_c_from_close_although_its_block_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctrl_c: CtrlC
) -> None:
    output_paths = _paths(tmp_path, 2)
    error = ValueError("block failed")
    recorder, engine = _two_track_recorder(monkeypatch, output_paths)
    stop_device = engine.stop

    def stop_device_after_ctrl_c(session: capture_module._TapCaptureSession) -> None:
        ctrl_c.send()
        stop_device(session)

    monkeypatch.setattr(engine, "stop", stop_device_after_ctrl_c)

    with pytest.raises(KeyboardInterrupt) as raised:
        _record_in_a_block_that_raises(recorder, error)

    assert raised.value.__context__ is error
    assert not hasattr(error, "__notes__")
    assert recorder.needs_cleanup is False
    assert _saved_frames(output_paths) == [b"\x01\x00", b"\x02\x00"]


def test_with_statement_raises_the_error_from_close_when_its_block_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    failure = OSError("device stop failed")

    def fail_stop(session: capture_module._TapCaptureSession) -> None:
        del session
        raise failure

    recorder, engine = _two_track_recorder(monkeypatch, _paths(tmp_path, 2))

    with pytest.raises(OSError, match="device stop failed") as raised, recorder:
        monkeypatch.setattr(engine, "stop", fail_stop)

    assert raised.value is failure
    assert failure.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.needs_cleanup is False
    assert list(tmp_path.iterdir()) == []


def test_with_statement_does_not_run_its_block_when_start_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    failure = OSError("device start failed")

    def fail_start(session: capture_module._TapCaptureSession) -> None:
        del session
        raise failure

    recorder, engine = _two_track_recorder(monkeypatch, _paths(tmp_path, 2))
    monkeypatch.setattr(engine, "start", fail_start)
    block_ran = False

    with pytest.raises(OSError, match="device start failed") as raised, recorder:
        block_ran = True

    assert raised.value is failure
    assert block_ran is False
    assert recorder.needs_cleanup is False
    assert list(tmp_path.iterdir()) == []
