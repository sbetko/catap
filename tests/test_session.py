"""High-level recording session tests."""

from __future__ import annotations

import threading
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

import catap._capture_support as support_module
import catap._recording_support as recording_module
import catap._shield as shield_module
import catap.bindings.process as process_module
import catap.session as session_module
from _fakes import CoreAudioTeardown, CtrlC, FakeCaptureEngine, enqueue_audio
from catap._capture_engine import _TapCaptureSession
from catap._multitrack import MultitrackAudioRecorder
from catap._shield import _LifecycleShield
from catap.audio_buffer import AudioStreamFormat
from catap.bindings._coreaudio import kAudioHardwareBadObjectError
from catap.bindings.device import AudioDeviceStream
from catap.bindings.process import AmbiguousAudioProcessError, AudioProcess
from catap.bindings.tap import AudioTap, AudioTapNotFoundError
from catap.bindings.tap_description import TapDescription, TapMuteBehavior
from catap.drift import DriftCompensationQuality
from catap.recorder import AudioRecorder


class _FakeTapDescription:
    def __init__(
        self,
        processes: list[int],
        *,
        exclusive: bool = False,
        bundle_ids: list[str] | None = None,
    ) -> None:
        self.processes = processes
        self.is_exclusive = exclusive
        self.bundle_ids = [] if bundle_ids is None else list(bundle_ids)
        self.name = ""
        self.is_private = False
        self.mute_behavior = None

    @classmethod
    def stereo_mixdown_of_processes(cls, processes: list[int]) -> _FakeTapDescription:
        return cls(list(processes))

    @classmethod
    def stereo_global_tap_excluding(cls, processes: list[int]) -> _FakeTapDescription:
        return cls(list(processes), exclusive=True)


class _FakeRecorder:
    def __init__(
        self,
        tap_id: int,
        output_path: Path | None,
        on_buffer: object = None,
        *,
        max_pending_buffers: int = 256,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> None:
        self.tap_id = tap_id
        self.output_path = output_path
        self.on_buffer = on_buffer
        self.max_pending_buffers = max_pending_buffers
        self.drift_compensation_quality = drift_compensation_quality
        self.is_recording = False
        self.needs_cleanup = False
        self.captured_only_silence = True
        self.start_calls = 0
        self.stop_calls = 0
        self.frames_recorded = 24_000
        self.sample_time_discontinuities = 2
        self.duration_seconds = 0.5
        self._capture_failed = False
        self.failure_wait_timeouts: list[float | None] = []
        self.stream_format = AudioStreamFormat(
            sample_rate=48_000.0,
            num_channels=2,
            bits_per_sample=32,
            sample_type="float",
            format_id="lpcm",
        )

    def start(self) -> None:
        self.start_calls += 1
        self._capture_failed = False
        self.is_recording = True

    def _start_in_session(self, shield: _LifecycleShield) -> None:
        self.start()

    def stop(self) -> None:
        if not self.is_recording:
            raise RuntimeError("Not recording")

        self.stop_calls += 1
        self.is_recording = False

    @property
    def capture_failed(self) -> bool:
        return self._capture_failed

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        self.failure_wait_timeouts.append(timeout)
        return self._capture_failed


class _StartFailingRecorder(_FakeRecorder):
    def start(self) -> None:
        self.start_calls += 1
        raise OSError("boom")


class _StopFailingRecorder(_FakeRecorder):
    def stop(self) -> None:
        self.stop_calls += 1
        self.is_recording = False
        raise OSError("stop boom")


class _WaitFailingRecorder(_FakeRecorder):
    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        self.failure_wait_timeouts.append(timeout)
        raise RuntimeError("wait boom")


class _RetryingStopRecorder(_FakeRecorder):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.stop_failures_remaining = 1

    def stop(self) -> None:
        self.stop_calls += 1
        if self.stop_failures_remaining:
            self.stop_failures_remaining -= 1
            raise RuntimeError("stop deferred")
        self.is_recording = False


class _ActiveStartFailingRecorder(_FakeRecorder):
    def start(self) -> None:
        self.start_calls += 1
        self.is_recording = True
        raise OSError("start failed while active")


class _PendingCleanupStartRecorder(_FakeRecorder):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.needs_cleanup = False

    def start(self) -> None:
        self.start_calls += 1
        self.needs_cleanup = True
        raise OSError("start cleanup pending")

    def stop(self) -> None:
        self.stop_calls += 1
        self.needs_cleanup = False


class _PendingCleanupStopRecorder(_FakeRecorder):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.needs_cleanup = False
        self.stop_failures_remaining = 1

    def stop(self) -> None:
        self.stop_calls += 1
        self.is_recording = False
        if self.stop_failures_remaining:
            self.stop_failures_remaining -= 1
            self.needs_cleanup = True
            raise RuntimeError("native cleanup deferred")
        self.needs_cleanup = False


class _MissingTapRecorder(_FakeRecorder):
    def start(self) -> None:
        self.start_calls += 1
        raise AudioTapNotFoundError(
            "Audio tap 91 is no longer available. It may have been destroyed."
        )


class _FakeMultitrackRecorder:
    def __init__(
        self,
        tap_ids: list[int],
        output_paths: list[Path | None],
        on_track_buffer: object = None,
        *,
        max_pending_buffers: int = 256,
        input_device_uid: str | None = None,
        input_stream_count: int = 0,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> None:
        self.tap_ids = list(tap_ids)
        self.output_paths = list(output_paths)
        self.on_track_buffer = on_track_buffer
        self.max_pending_buffers = max_pending_buffers
        self.input_device_uid = input_device_uid
        self.input_stream_count = input_stream_count
        self.drift_compensation_quality = drift_compensation_quality
        self.is_recording = False
        self.needs_cleanup = False
        self.captured_only_silence = True
        self.track_captured_only_silence = tuple(
            True for _ in range(input_stream_count + len(tap_ids))
        )
        self.frames_recorded = 48_000
        self.sample_time_discontinuities = 3
        self.duration_seconds = 1.0
        self._capture_failed = False
        self.failure_wait_timeouts: list[float | None] = []
        self.stream_formats: list[AudioStreamFormat] = []
        self.start_calls = 0
        self.stop_calls = 0

    def start(self) -> None:
        self.start_calls += 1
        self._capture_failed = False
        self.is_recording = True

    def _start_in_session(self, shield: _LifecycleShield) -> None:
        self.start()

    def stop(self) -> None:
        if not self.is_recording:
            raise RuntimeError("Not recording")

        self.stop_calls += 1
        self.is_recording = False

    @property
    def capture_failed(self) -> bool:
        return self._capture_failed

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        self.failure_wait_timeouts.append(timeout)
        return self._capture_failed


class _StartFailingMultitrackRecorder(_FakeMultitrackRecorder):
    def start(self) -> None:
        self.start_calls += 1
        raise OSError("multitrack boom")


class _FakeSessionBackend:
    def __init__(
        self,
        *,
        process_lookup: dict[str, AudioProcess] | None = None,
        recorder_cls: type[_FakeRecorder] = _FakeRecorder,
        multitrack_recorder_cls: type[
            _FakeMultitrackRecorder
        ] = _FakeMultitrackRecorder,
        created_tap_ids: list[int] | None = None,
        destroyed_tap_ids: list[int] | None = None,
        destroy_error: OSError | None = None,
    ) -> None:
        self.process_lookup = process_lookup or {}
        self.recorder_cls = recorder_cls
        self.multitrack_recorder_cls = multitrack_recorder_cls
        self.created_tap_ids = created_tap_ids if created_tap_ids is not None else []
        self.destroyed_tap_ids = (
            destroyed_tap_ids if destroyed_tap_ids is not None else []
        )
        self.destroy_error = destroy_error
        self.created_recorders: list[_FakeRecorder] = []
        self.created_multitrack_recorders: list[_FakeMultitrackRecorder] = []
        self.default_input_device: object | None = None
        self.taps_described: list[int] = []
        self.tap_descriptions_set: list[tuple[int, _FakeTapDescription]] = []
        self.process_resolver: Callable[[str], AudioProcess | None] | None = None

    def find_process_by_name(self, name: str) -> AudioProcess | None:
        if self.process_resolver is not None:
            return self.process_resolver(name)
        return self.process_lookup.get(name)

    def find_audio_device(self, query: str) -> object | None:
        return None

    def build_processes_tap_description(
        self,
        processes: tuple[AudioProcess, ...] | list[AudioProcess],
        *,
        mute: object = False,
        mono: bool = False,
        visible: bool = False,
    ) -> _FakeTapDescription:
        tap_description = _FakeTapDescription(
            [process.audio_object_id for process in processes]
        )
        names = ", ".join(process.name for process in processes)
        tap_description.name = f"catap recording {names}"
        tap_description.is_private = not visible
        tap_description.mute_behavior = "muted" if mute else "unmuted"
        return tap_description

    def build_system_tap_description(
        self,
        excluded: tuple[AudioProcess, ...] | list[AudioProcess] = (),
        *,
        mute: object = False,
        mono: bool = False,
        visible: bool = False,
    ) -> _FakeTapDescription:
        tap_description = _FakeTapDescription(
            [process.audio_object_id for process in excluded],
            exclusive=True,
        )
        tap_description.name = "catap global recording"
        tap_description.is_private = not visible
        tap_description.mute_behavior = "muted" if mute else "unmuted"
        return tap_description

    def build_device_tap_description(
        self,
        stream: object,
        *,
        included: tuple[AudioProcess, ...] | list[AudioProcess] = (),
        excluded: tuple[AudioProcess, ...] | list[AudioProcess] = (),
        mute: object = False,
        visible: bool = False,
    ) -> _FakeTapDescription:
        tap_description = _FakeTapDescription(
            [process.audio_object_id for process in included or excluded],
            exclusive=not included,
        )
        tap_description.name = "catap recording device"
        tap_description.is_private = not visible
        return tap_description

    def build_bundle_tap_description(
        self,
        bundle_ids: tuple[str, ...] | list[str],
        *,
        restore: bool = True,
        mute: object = False,
        mono: bool = False,
        visible: bool = False,
    ) -> _FakeTapDescription:
        tap_description = _FakeTapDescription([], bundle_ids=list(bundle_ids))
        tap_description.name = f"catap recording {', '.join(bundle_ids)}"
        tap_description.is_private = not visible
        return tap_description

    def get_tap_description(self, tap_id: int) -> _FakeTapDescription:
        self.taps_described.append(tap_id)
        return _FakeTapDescription([tap_id])

    def set_tap_description(
        self, tap_id: int, description: _FakeTapDescription
    ) -> None:
        self.tap_descriptions_set.append((tap_id, description))

    def create_process_tap(self, description: _FakeTapDescription) -> int:
        self.created_tap_ids.append(
            description.processes[0] if description.processes else 99
        )
        return 77

    def destroy_process_tap(self, tap_id: int) -> None:
        self.destroyed_tap_ids.append(tap_id)
        if self.destroy_error is not None:
            raise self.destroy_error

    def create_recorder(
        self,
        tap_id: int,
        output_path: Path | None,
        on_buffer: object = None,
        *,
        max_pending_buffers: int = 256,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> _FakeRecorder:
        recorder = self.recorder_cls(
            tap_id,
            output_path,
            on_buffer,
            max_pending_buffers=max_pending_buffers,
            drift_compensation_quality=drift_compensation_quality,
        )
        self.created_recorders.append(recorder)
        return recorder

    def find_default_input_device(self) -> object | None:
        return self.default_input_device

    def create_multitrack_recorder(
        self,
        tap_ids: list[int],
        output_paths: list[Path | None],
        on_track_buffer: object = None,
        *,
        max_pending_buffers: int = 256,
        input_device_uid: str | None = None,
        input_stream_count: int = 0,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> _FakeMultitrackRecorder:
        recorder = self.multitrack_recorder_cls(
            tap_ids,
            output_paths,
            on_track_buffer,
            max_pending_buffers=max_pending_buffers,
            input_device_uid=input_device_uid,
            input_stream_count=input_stream_count,
            drift_compensation_quality=drift_compensation_quality,
        )
        self.created_multitrack_recorders.append(recorder)
        return recorder


class _SequentialTapBackend(_FakeSessionBackend):
    """Backend that assigns distinct tap IDs across create calls."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.next_tap_id = 101

    def create_process_tap(self, description: _FakeTapDescription) -> int:
        tap_id = self.next_tap_id
        self.next_tap_id += 1
        self.created_tap_ids.append(tap_id)
        return tap_id


def _install_backend(
    monkeypatch: pytest.MonkeyPatch,
    backend: _FakeSessionBackend,
) -> None:
    monkeypatch.setattr(session_module, "_DEFAULT_SESSION_BACKEND", backend)


def test_record_process_context_manager_manages_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    destroyed_tap_ids: list[int] = []
    backend = _FakeSessionBackend(
        process_lookup={"Music": process},
        destroyed_tap_ids=destroyed_tap_ids,
    )
    _install_backend(monkeypatch, backend)

    session = session_module.record_process(
        "Music",
        output_path="recording.wav",
        mute=True,
    )

    assert session.source_process == process
    assert session.tap_description.name == "catap recording Music"
    assert session.tap_description.processes == [11]
    assert session.tap_description.is_private is True
    assert session.tap_description.mute_behavior == "muted"
    assert backend.created_recorders == []
    assert session.sample_time_discontinuities == 0

    with session as active_session:
        assert active_session.tap_id == 77
        assert active_session.is_recording is True
        assert len(backend.created_recorders) == 1
        recorder = backend.created_recorders[0]
        assert recorder.output_path == Path("recording.wav")
        assert recorder.max_pending_buffers == 256

    assert session.tap_id is None
    assert session.is_recording is False
    assert session.duration_seconds == 0.5
    assert session.sample_time_discontinuities == 2
    assert recorder.start_calls == 1
    assert recorder.stop_calls == 1
    assert destroyed_tap_ids == [77]


def test_recording_session_exposes_stream_format_once_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    backend = _FakeSessionBackend(process_lookup={"Music": process})
    _install_backend(monkeypatch, backend)

    session = session_module.record_process("Music", output_path="recording.wav")

    assert session.stream_format is None

    with session:
        recorder = backend.created_recorders[0]
        assert session.stream_format is recorder.stream_format


def test_recording_session_forwards_sticky_capture_failure_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    backend = _FakeSessionBackend(process_lookup={"Music": process})
    _install_backend(monkeypatch, backend)
    session = session_module.record_process("Music", output_path="recording.wav")

    assert session.capture_failed is False
    with pytest.raises(RuntimeError, match="Recording has not started"):
        session.wait_for_capture_failure(timeout=0)

    session.start()
    recorder = backend.created_recorders[0]
    recorder._capture_failed = True

    assert session.capture_failed is True
    assert session.wait_for_capture_failure(timeout=0.25) is True
    assert recorder.failure_wait_timeouts == [0.25]

    session.stop()
    assert session.capture_failed is True
    with pytest.raises(RuntimeError, match="Not recording"):
        session.wait_for_capture_failure()


def test_record_process_threads_drift_quality_to_recorder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    backend = _FakeSessionBackend(process_lookup={"Music": process})
    _install_backend(monkeypatch, backend)

    session = session_module.record_process(
        "Music",
        output_path="recording.wav",
        drift_compensation_quality=DriftCompensationQuality.HIGH,
    )
    session.start()

    assert session.drift_compensation_quality is DriftCompensationQuality.HIGH
    assert (
        backend.created_recorders[0].drift_compensation_quality
        is DriftCompensationQuality.HIGH
    )

    session.stop()


def test_record_process_raises_for_missing_process_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_backend(monkeypatch, _FakeSessionBackend())

    with pytest.raises(
        session_module.AudioProcessNotFoundError,
        match="No audio process found matching 'Missing'",
    ):
        session_module.record_process("Missing")


def test_record_process_propagates_ambiguous_process_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    backend = _FakeSessionBackend()

    def _raise_ambiguous(name: str) -> AudioProcess | None:
        raise AmbiguousAudioProcessError(name, [process, process])

    backend.process_resolver = _raise_ambiguous
    _install_backend(monkeypatch, backend)

    with pytest.raises(AmbiguousAudioProcessError, match="Multiple audio processes"):
        session_module.record_process("Music")


def test_recording_session_start_cleans_up_tap_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destroyed_tap_ids: list[int] = []
    backend = _FakeSessionBackend(
        recorder_cls=_StartFailingRecorder,
        destroyed_tap_ids=destroyed_tap_ids,
    )
    _install_backend(monkeypatch, backend)

    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(OSError, match="boom"):
        session.start()

    assert session.tap_id is None
    assert len(backend.created_recorders) == 1
    assert backend.created_recorders[0].start_calls == 1
    assert destroyed_tap_ids == [77]


def test_recording_session_start_reports_tap_cleanup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destroyed_tap_ids: list[int] = []
    backend = _FakeSessionBackend(
        recorder_cls=_StartFailingRecorder,
        destroyed_tap_ids=destroyed_tap_ids,
        destroy_error=OSError("destroy boom"),
    )
    _install_backend(monkeypatch, backend)

    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(OSError, match="boom") as exc_info:
        session.start()

    assert session.tap_id == 77
    assert destroyed_tap_ids == [77]
    notes = getattr(exc_info.value, "__notes__", [])
    assert any("Cleanup failure during session startup" in note for note in notes)
    assert any("destroy boom" in note for note in notes)

    backend.destroy_error = None
    session.close()
    assert session.tap_id is None
    assert destroyed_tap_ids == [77, 77]


def test_close_accepts_bad_object_from_tap_destroy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = OSError("tap no longer exists")
    error.status = kAudioHardwareBadObjectError  # ty: ignore[missing-attribute]
    backend = _FakeSessionBackend(destroy_error=error)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )
    session.start()

    session.close()

    assert backend.destroyed_tap_ids == [77]
    assert session.tap_id is None
    assert session.needs_cleanup is False


def test_start_failure_retains_active_recorder_and_tap_for_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(recorder_cls=_ActiveStartFailingRecorder)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(OSError, match="start failed while active"):
        session.start()

    assert session.is_recording is True
    assert session.tap_id == 77
    assert backend.destroyed_tap_ids == []

    session.close()
    assert session.is_recording is False
    assert session.tap_id is None
    assert backend.destroyed_tap_ids == [77]


def test_start_failure_retains_pending_recorder_cleanup_for_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(recorder_cls=_PendingCleanupStartRecorder)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(OSError, match="start cleanup pending"):
        session.start()

    recorder = backend.created_recorders[0]
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is True
    assert session.tap_id == 77
    assert backend.destroyed_tap_ids == []

    session.close()
    assert recorder.stop_calls == 1
    assert recorder.needs_cleanup is False
    assert session.tap_id is None
    assert backend.destroyed_tap_ids == [77]


@pytest.mark.parametrize("multi", [False, True])
def test_status_keeps_the_recorder_it_observed(
    monkeypatch: pytest.MonkeyPatch, multi: bool
) -> None:
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    description = cast(TapDescription, _FakeTapDescription([42]))
    if multi:
        session = session_module.MultitrackRecordingSession([description], ["a.wav"])
        names = ["stream_formats", "track_captured_only_silence"]
    else:
        session = session_module.RecordingSession(description, "a.wav")
        names = ["stream_format"]
    session.start()
    session.close()
    names += [
        "is_recording",
        "needs_cleanup",
        "capture_failed",
        "frames_recorded",
        "captured_only_silence",
        "duration_seconds",
        "sample_time_discontinuities",
    ]

    # A concurrent failed start clears the recorder after the first read.
    for name in names:
        expected = getattr(session, name)
        values = iter([session._recorder])
        with monkeypatch.context() as patch:
            patch.setattr(
                type(session),
                "_recorder",
                property(lambda _, it=values: next(it, None)),
                raising=False,
            )
            assert getattr(session, name) == expected, name
            assert next(values, None) is None


def test_session_forwards_captured_only_silence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    assert session.captured_only_silence is True

    session.start()
    recorder = backend.created_recorders[0]
    assert session.captured_only_silence is True

    recorder.captured_only_silence = False
    assert session.captured_only_silence is False

    session.close()
    assert session.captured_only_silence is False


def test_needs_cleanup_tracks_failed_stop_and_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(recorder_cls=_PendingCleanupStopRecorder)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    assert session.needs_cleanup is False

    session.start()
    assert session.needs_cleanup is False

    with pytest.raises(RuntimeError, match="native cleanup deferred"):
        session.stop()

    assert session.needs_cleanup is True
    assert session.tap_id == 77

    session.close()
    assert session.needs_cleanup is False
    assert session.tap_id is None
    assert backend.destroyed_tap_ids == [77]


def test_needs_cleanup_tracks_failed_tap_destroy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(destroy_error=OSError("destroy boom"))
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    session.start()
    with pytest.raises(OSError, match="destroy boom"):
        session.stop()

    assert session.needs_cleanup is True
    assert session.tap_id == 77

    backend.destroy_error = None
    session.close()
    assert session.needs_cleanup is False
    assert session.tap_id is None


def test_late_close_cannot_wait_for_a_suspended_tap_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    app = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    session = session_module.record_process(app, "take.wav")
    session.start()
    # The exit hook has already saved the take. An update still holds
    # the lock when a late finalizer tries to release the tap.
    backend.created_recorders[0].stop()
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(session_module, "is_finalizing", lambda: True)
        with session._tap_lock:
            closed = pool.submit(session.close)
            with pytest.raises(RuntimeError, match="interpreter finalization"):
                closed.result(timeout=3)
        assert not backend.destroyed_tap_ids
    session.close()
    assert backend.destroyed_tap_ids == [77]


def test_needs_cleanup_is_false_while_recording_holds_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ResourceHoldingRecorder(_FakeRecorder):
        """Mirrors AudioRecorder, whose needs_cleanup is true while running."""

        def start(self) -> None:
            super().start()
            self.needs_cleanup = True

        def stop(self) -> None:
            super().stop()
            self.needs_cleanup = False

    backend = _FakeSessionBackend(recorder_cls=_ResourceHoldingRecorder)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    session.start()
    assert session.is_recording is True
    assert session.needs_cleanup is False

    session.close()
    assert session.needs_cleanup is False


def test_record_system_audio_tracks_excluded_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _FakeSessionBackend(
        process_lookup={"Music": music},
    )
    _install_backend(monkeypatch, backend)

    session = session_module.record_system_audio(
        output_path="system.wav",
        exclude=["Music", zoom],
    )

    assert session.excluded_processes == (music, zoom)
    assert session.tap_description.name == "catap global recording"
    assert session.tap_description.processes == [11, 12]
    assert session.tap_description.is_exclusive is True
    assert session.tap_description.is_private is True
    assert session.tap_description.mute_behavior == "unmuted"


@pytest.mark.parametrize("device", [False, True])
def test_reuse_refuses_a_missing_exclusion_before_creating_the_recorder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, device: bool
) -> None:
    a = AudioProcess(11, 111, "com.example.A", "A", True)
    b = AudioProcess(12, 222, "com.example.B", "B", True)
    live = iter(
        [
            _FakeTapDescription([12, 11], exclusive=True),
            _FakeTapDescription([12], exclusive=True),
        ]
    )
    backend = _SequentialTapBackend()
    _install_backend(monkeypatch, backend)
    monkeypatch.setattr(backend, "get_tap_description", lambda _: next(live))
    path = tmp_path / "mix.wav"
    if device:
        session = session_module.record_device(
            _output_device_stream(), path, exclude=[a, b, a]
        )
    else:
        session = session_module.record_system_audio(path, exclude=[a, b, a])
    session.start()
    session.close()
    path.write_bytes(b"save this")

    with pytest.raises(RuntimeError, match="exclusion"):
        session.start()

    assert backend.destroyed_tap_ids == [101, 102]
    assert len(backend.created_recorders) == 1
    assert session.tap_id is None
    assert not session.needs_cleanup
    assert path.read_bytes() == b"save this"


def test_exclusion_failure_keeps_tap_owned_if_cleanup_needs_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(destroy_error=OSError("busy"))
    _install_backend(monkeypatch, backend)
    # The same process is present, but an inclusive list would capture it.
    requested = cast(TapDescription, _FakeTapDescription([77], exclusive=True))
    session = session_module.RecordingSession(requested, "mix.wav")
    with pytest.raises(RuntimeError, match="exclusion"):
        session.start()
    assert session.tap_id == 77
    assert session.needs_cleanup
    assert not backend.created_recorders
    backend.destroy_error = None
    session.close()
    assert session.tap_id is None
    assert not session.needs_cleanup


def test_unreadable_exclusion_releases_all_new_multitrack_taps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend(_SequentialTapBackend):
        def get_tap_description(self, tap_id: int) -> _FakeTapDescription:
            assert tap_id == 102
            raise OSError("cannot verify this tap")

    backend = Backend()
    _install_backend(monkeypatch, backend)
    one = cast(TapDescription, _FakeTapDescription([11]))
    two = cast(TapDescription, _FakeTapDescription([12], exclusive=True))
    session = session_module.MultitrackRecordingSession(
        [one, two], ["one.wav", "mix.wav"]
    )
    with pytest.raises(OSError, match="cannot verify"):
        session.start()
    assert backend.destroyed_tap_ids == [101, 102]
    assert not backend.created_multitrack_recorders


def test_record_for_starts_and_closes_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    destroyed_tap_ids: list[int] = []
    backend = _FakeSessionBackend(
        process_lookup={"Music": process},
        destroyed_tap_ids=destroyed_tap_ids,
    )
    _install_backend(monkeypatch, backend)

    session = session_module.record_process("Music", output_path="recording.wav")
    returned_session = session.record_for(2.5)

    assert returned_session is session
    assert session.tap_id is None
    assert session.is_recording is False
    assert len(backend.created_recorders) == 1
    fake_recorder = backend.created_recorders[0]
    assert fake_recorder.failure_wait_timeouts == [2.5]
    assert fake_recorder.start_calls == 1
    assert fake_recorder.stop_calls == 1
    assert destroyed_tap_ids == [77]


@pytest.mark.parametrize("multitrack", [False, True])
@pytest.mark.parametrize("restart", ["after-start", "during-wait", "failed-wait"])
def test_record_for_cannot_stop_a_later_take(
    monkeypatch: pytest.MonkeyPatch, multitrack: bool, restart: str
) -> None:
    backend = _SequentialTapBackend()
    _install_backend(monkeypatch, backend)
    desc = cast(TapDescription, _FakeTapDescription([42]))
    session = (
        session_module.MultitrackRecordingSession([desc], ["take.wav"])
        if multitrack
        else session_module.RecordingSession(desc, "take.wav")
    )

    if restart == "after-start":
        # Restart before record_for() can read the session outside the guard.
        run = session._shield.run

        def run_and_restart(*args: Any, **kwargs: Any) -> None:
            monkeypatch.setattr(session._shield, "run", run)
            run(*args, **kwargs)
            session.stop()
            session.start()

        monkeypatch.setattr(session._shield, "run", run_and_restart)

    def wait(recorder: object, timeout: float | None = None) -> bool:
        assert timeout == 3.0
        if restart == "after-start":
            assert recorder is not session._recorder
        else:
            session.stop()
            session.start()
        if restart == "failed-wait":
            raise OSError("wait failed")
        return False

    cls = _FakeMultitrackRecorder if multitrack else _FakeRecorder
    monkeypatch.setattr(cls, "wait_for_capture_failure", wait)
    try:
        if restart == "failed-wait":
            with pytest.raises(OSError, match="wait failed"):
                session.record_for(3.0)
        else:
            session.record_for(3.0)
        assert session.is_recording
        assert backend.destroyed_tap_ids == [101]
    finally:
        session.close()
    assert backend.destroyed_tap_ids == [101, 102]


@pytest.mark.parametrize("multitrack", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_interrupt_before_timer_wait_closes_only_the_accepted_take(
    monkeypatch: pytest.MonkeyPatch, multitrack: bool, restart: bool
) -> None:
    backend = _SequentialTapBackend()
    _install_backend(monkeypatch, backend)
    desc = cast(TapDescription, _FakeTapDescription([42]))
    session = (
        session_module.MultitrackRecordingSession([desc], ["take.wav"])
        if multitrack
        else session_module.RecordingSession(desc, "take.wav")
    )
    run = session._shield.run

    def interrupt_on_return(*args: Any, **kwargs: Any) -> None:
        monkeypatch.setattr(session._shield, "run", run)
        run(*args, **kwargs)
        if restart:
            session.stop()
            session.start()
        raise KeyboardInterrupt

    monkeypatch.setattr(session._shield, "run", interrupt_on_return)
    try:
        with pytest.raises(KeyboardInterrupt):
            session.record_for(1)
        assert session.is_recording is restart
        assert backend.destroyed_tap_ids == [101]
    finally:
        session.close()


def test_interrupt_between_timeout_and_cleanup_still_closes_the_take(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])), "take.wav"
    )
    run = _LifecycleShield.run

    def interrupt_before_launch(*args: object, **kwargs: object) -> None:
        monkeypatch.setattr(_LifecycleShield, "run", run)
        raise KeyboardInterrupt

    def timeout(*args: object) -> bool:
        monkeypatch.setattr(_LifecycleShield, "run", interrupt_before_launch)
        return False

    monkeypatch.setattr(_FakeRecorder, "wait_for_capture_failure", timeout)
    with pytest.raises(KeyboardInterrupt):
        session.record_for(1)
    assert backend.created_recorders[0].stop_calls == 1
    assert backend.destroyed_tap_ids == [77]


@pytest.mark.parametrize("during_start", [False, True])
def test_second_interrupt_does_not_wait_for_timer_cleanup_but_close_does(
    monkeypatch: pytest.MonkeyPatch, ctrl_c: CtrlC, during_start: bool
) -> None:
    release = threading.Event()

    class InterruptedStop(_FakeRecorder):
        def start(self) -> None:
            if during_start:
                ctrl_c.send()
            super().start()

        def stop(self) -> None:
            # Either rolling back a canceled start or closing after the wait.
            if not during_start:
                ctrl_c.send()
            ctrl_c.send()
            assert release.wait(5)
            super().stop()

    backend = _FakeSessionBackend(recorder_cls=InterruptedStop)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])), "take.wav"
    )
    with pytest.raises(KeyboardInterrupt):
        session.record_for(1)
    assert session.is_recording
    resume = threading.Timer(0.05, release.set)
    resume.start()
    try:
        session.close()
    finally:
        release.set()
        resume.join(5)
    assert backend.created_recorders[0].stop_calls == 1
    assert backend.destroyed_tap_ids == [77]


def test_record_for_propagates_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destroyed_tap_ids: list[int] = []
    backend = _FakeSessionBackend(
        recorder_cls=_StartFailingRecorder,
        destroyed_tap_ids=destroyed_tap_ids,
    )
    _install_backend(monkeypatch, backend)

    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(OSError, match="boom"):
        session.record_for(1.5)

    assert session.tap_id is None
    assert len(backend.created_recorders) == 1
    assert backend.created_recorders[0].start_calls == 1
    assert destroyed_tap_ids == [77]


def test_record_for_rejects_non_positive_duration() -> None:
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )
    with pytest.raises(ValueError, match="duration must be greater than 0"):
        session.record_for(0)


@pytest.mark.parametrize("duration", [float("nan"), float("inf"), float("-inf")])
def test_record_for_rejects_non_finite_duration(duration: float) -> None:
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(ValueError, match="duration must be finite"):
        session.record_for(duration)


def test_record_for_preserves_body_exception_when_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(
        recorder_cls=_WaitFailingRecorder,
        destroy_error=OSError("destroy boom"),
    )
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(RuntimeError, match="wait boom") as exc_info:
        session.record_for(1.0)

    assert session.tap_id == 77
    notes = getattr(exc_info.value, "__notes__", [])
    assert any(
        "Cleanup failure while recording for a fixed duration" in note for note in notes
    )
    assert any("destroy boom" in note for note in notes)

    backend.destroy_error = None
    session.close()


def test_recording_session_requires_output_path_or_callback() -> None:
    with pytest.raises(
        ValueError,
        match="output_path must be provided unless on_buffer is set for streaming mode",
    ):
        session_module.RecordingSession(cast(TapDescription, _FakeTapDescription([42])))


def test_record_process_forwards_max_pending_buffers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    backend = _FakeSessionBackend(process_lookup={"Music": process})
    _install_backend(monkeypatch, backend)

    session = session_module.record_process(
        "Music",
        output_path="recording.wav",
        max_pending_buffers=32,
    )

    assert session.max_pending_buffers == 32

    with session:
        assert len(backend.created_recorders) == 1
        assert backend.created_recorders[0].max_pending_buffers == 32


def test_record_process_rejects_non_positive_max_pending_buffers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    _install_backend(
        monkeypatch,
        _FakeSessionBackend(process_lookup={"Music": process}),
    )

    with pytest.raises(
        ValueError,
        match="max_pending_buffers must be greater than 0",
    ):
        session_module.record_process(
            "Music",
            output_path="recording.wav",
            max_pending_buffers=0,
        )


@pytest.mark.parametrize("value", [True, 1.5, "8"])
def test_record_process_rejects_non_integer_max_pending_buffers(
    monkeypatch: pytest.MonkeyPatch,
    value: object,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    _install_backend(
        monkeypatch,
        _FakeSessionBackend(process_lookup={"Music": process}),
    )

    with pytest.raises(TypeError, match="max_pending_buffers must be an integer"):
        session_module.record_process(
            "Music",
            output_path="recording.wav",
            max_pending_buffers=cast(Any, value),
        )


def test_record_tap_context_manager_uses_existing_tap_without_destroying_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destroyed_tap_ids: list[int] = []
    _install_backend(
        monkeypatch,
        _FakeSessionBackend(destroyed_tap_ids=destroyed_tap_ids),
    )

    tap = AudioTap(88, "tap-uid", cast(TapDescription, _FakeTapDescription([88])))
    session = session_module.record_tap(tap, output_path="recording.wav")

    assert session.source_tap is tap
    assert session.tap_description.processes == [88]

    with session as active_session:
        assert active_session.tap_id == 88
        assert active_session.is_recording is True

    assert session.tap_id is None
    assert session.is_recording is False
    assert destroyed_tap_ids == []


def test_record_tap_fetches_description_for_raw_tap_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destroyed_tap_ids: list[int] = []
    backend = _FakeSessionBackend(destroyed_tap_ids=destroyed_tap_ids)
    _install_backend(monkeypatch, backend)

    session = session_module.record_tap(91, output_path="recording.wav")

    assert session.source_tap is None
    assert session.tap_description.processes == [91]
    assert backend.taps_described == [91]

    with session:
        assert session.tap_id == 91

    assert destroyed_tap_ids == []


def test_record_tap_does_not_destroy_existing_tap_when_start_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destroyed_tap_ids: list[int] = []
    backend = _FakeSessionBackend(
        recorder_cls=_StartFailingRecorder,
        destroyed_tap_ids=destroyed_tap_ids,
    )
    _install_backend(monkeypatch, backend)

    session = session_module.record_tap(91, output_path="recording.wav")

    with pytest.raises(OSError, match="boom"):
        session.start()

    assert session.tap_id is None
    assert len(backend.created_recorders) == 1
    assert backend.created_recorders[0].start_calls == 1
    assert destroyed_tap_ids == []


def test_record_tap_propagates_stale_tap_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destroyed_tap_ids: list[int] = []
    backend = _FakeSessionBackend(
        recorder_cls=_MissingTapRecorder,
        destroyed_tap_ids=destroyed_tap_ids,
    )
    _install_backend(monkeypatch, backend)

    session = session_module.record_tap(91, output_path="recording.wav")

    with pytest.raises(AudioTapNotFoundError, match="Audio tap 91 is no longer"):
        session.record_for(1.0)

    assert session.tap_id is None
    assert len(backend.created_recorders) == 1
    assert backend.created_recorders[0].start_calls == 1
    assert destroyed_tap_ids == []


def test_stop_combines_recorder_and_tap_cleanup_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(
        recorder_cls=_StopFailingRecorder,
        destroy_error=OSError("destroy boom"),
    )
    _install_backend(monkeypatch, backend)

    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )
    session.start()

    with pytest.raises(OSError, match="stop boom") as exc_info:
        session.stop()

    assert session.tap_id == 77
    assert backend.destroyed_tap_ids == [77]
    notes = getattr(exc_info.value, "__notes__", [])
    assert "Failed to stop recording session" in notes
    assert any("destroy boom" in note for note in notes)

    backend.destroy_error = None
    session.stop()
    assert session.tap_id is None
    assert backend.destroyed_tap_ids == [77, 77]


def test_close_combines_recorder_and_tap_cleanup_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(
        recorder_cls=_StopFailingRecorder,
        destroy_error=OSError("destroy boom"),
    )
    _install_backend(monkeypatch, backend)

    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )
    session.start()

    with pytest.raises(OSError, match="stop boom") as exc_info:
        session.close()

    assert session.tap_id == 77
    assert backend.destroyed_tap_ids == [77]
    notes = getattr(exc_info.value, "__notes__", [])
    assert "Failed to close recording session" in notes
    assert any("destroy boom" in note for note in notes)

    with pytest.raises(RuntimeError, match="pending tap cleanup"):
        session.start()
    assert len(backend.created_recorders) == 1

    backend.destroy_error = None
    session.close()
    assert session.tap_id is None
    assert backend.destroyed_tap_ids == [77, 77]


def test_stop_failure_while_active_retains_tap_and_retries_on_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(recorder_cls=_RetryingStopRecorder)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )
    session.start()

    with pytest.raises(RuntimeError, match="stop deferred"):
        session.stop()

    recorder = backend.created_recorders[0]
    assert recorder.is_recording is True
    assert recorder.stop_calls == 1
    assert session.tap_id == 77
    assert backend.destroyed_tap_ids == []

    session.close()
    assert recorder.is_recording is False
    assert recorder.stop_calls == 2
    assert session.tap_id is None
    assert backend.destroyed_tap_ids == [77]


def test_stop_failure_retains_pending_cleanup_and_tap_for_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(recorder_cls=_PendingCleanupStopRecorder)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )
    session.start()

    with pytest.raises(RuntimeError, match="native cleanup deferred"):
        session.stop()

    recorder = backend.created_recorders[0]
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is True
    assert recorder.stop_calls == 1
    assert session.tap_id == 77
    assert backend.destroyed_tap_ids == []

    session.close()
    assert recorder.needs_cleanup is False
    assert recorder.stop_calls == 2
    assert session.tap_id is None
    assert backend.destroyed_tap_ids == [77]


def test_stop_interrupt_still_destroys_tap_after_recorder_quiesces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )
    session.start()
    recorder = backend.created_recorders[0]
    interrupt = KeyboardInterrupt("recorder stop interrupted")

    def _interrupt_stop() -> None:
        recorder.stop_calls += 1
        recorder.is_recording = False
        raise interrupt

    monkeypatch.setattr(recorder, "stop", _interrupt_stop)

    with pytest.raises(
        KeyboardInterrupt,
        match="recorder stop interrupted",
    ) as exc_info:
        session.stop()

    assert exc_info.value is interrupt
    assert session.tap_id is None
    assert backend.destroyed_tap_ids == [77]


def test_context_manager_attaches_cleanup_failure_to_body_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend(destroy_error=OSError("destroy boom"))
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(ValueError, match="body boom") as exc_info, session:
        raise ValueError("body boom")

    assert session.tap_id == 77
    notes = getattr(exc_info.value, "__notes__", [])
    assert any(
        "Cleanup failure while exiting recording session" in note for note in notes
    )
    assert any("destroy boom" in note for note in notes)

    backend.destroy_error = None
    session.close()
    assert session.tap_id is None


def test_context_manager_raises_ctrl_c_from_close_although_its_block_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )
    error = ValueError("body boom")
    interrupt = KeyboardInterrupt()

    def _stop_then_ctrl_c() -> None:
        backend.created_recorders[0].is_recording = False
        raise interrupt

    def _block_that_raises() -> None:
        with session:
            recorder = backend.created_recorders[0]
            monkeypatch.setattr(recorder, "stop", _stop_then_ctrl_c)
            raise error

    with pytest.raises(KeyboardInterrupt) as exc_info:
        _block_that_raises()

    assert exc_info.value is interrupt
    assert interrupt.__context__ is error
    assert not hasattr(error, "__notes__")
    assert session.tap_id is None


def test_from_processes_builds_single_tap_for_several_apps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _FakeSessionBackend(process_lookup={"Music": music, "Zoom": zoom})
    _install_backend(monkeypatch, backend)

    session = session_module.RecordingSession.from_processes(
        ["Music", zoom],
        output_path="mix.wav",
    )

    assert session.source_processes == (music, zoom)
    assert session.source_process is music
    assert session.tap_description.processes == [11, 12]
    assert session.tap_description.name == "catap recording Music, Zoom"


def test_record_processes_rejects_empty_list() -> None:
    with pytest.raises(ValueError, match="At least one process is required"):
        session_module.record_processes([])


@pytest.mark.parametrize("bundle_ids", [[], ""], ids=["empty-list", "empty-string"])
def test_from_bundle_ids_rejects_empty_list(bundle_ids: list[str] | str) -> None:
    with pytest.raises(ValueError, match="At least one bundle ID is required"):
        session_module.RecordingSession.from_bundle_ids(bundle_ids)


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            lambda: (
                session_module.record_bundle_ids(
                    "com.apple.Music", output_path="music.wav"
                ).tap_description
            ),
            id="record_bundle_ids",
        ),
        pytest.param(
            lambda: (
                session_module.RecordingSession.from_bundle_ids(
                    "com.apple.Music", output_path="music.wav"
                ).tap_description
            ),
            id="from_bundle_ids",
        ),
        pytest.param(
            lambda: session_module.build_bundle_tap_description("com.apple.Music"),
            id="build_bundle_tap_description",
        ),
    ],
)
def test_bare_string_bundle_id_is_one_id(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[], TapDescription],
) -> None:
    _install_backend(monkeypatch, _FakeSessionBackend())

    tap_description = build()

    assert tap_description.bundle_ids == ["com.apple.Music"]
    assert tap_description.name == "catap recording com.apple.Music"


def _output_device_stream() -> AudioDeviceStream:
    return AudioDeviceStream(
        audio_object_id=71,
        device_uid="BuiltInSpeakerDevice",
        device_name="MacBook Pro Speakers",
        stream_index=0,
        direction="output",
        name="Speaker Stream",
        num_channels=2,
        sample_rate=48_000.0,
        bits_per_channel=32,
        is_float=True,
        format_id=0,
    )


def _install_partial_match_resolver(
    monkeypatch: pytest.MonkeyPatch,
    processes: list[AudioProcess],
) -> _FakeSessionBackend:
    # The production resolver accepts unique partial name matches, so each
    # character of a split name can silently resolve to the same app.
    monkeypatch.setattr(process_module, "list_audio_processes", lambda: processes)
    backend = _FakeSessionBackend()
    backend.process_resolver = process_module.find_process_by_name
    _install_backend(monkeypatch, backend)
    return backend


@pytest.mark.parametrize(
    ("record", "attribute"),
    [
        pytest.param(
            lambda tmp_path: session_module.record_processes(
                "Music", output_path=tmp_path / "mix.wav"
            ),
            "source_processes",
            id="record_processes",
        ),
        pytest.param(
            lambda tmp_path: session_module.record_system_audio(
                tmp_path / "system.wav", exclude="Music"
            ),
            "excluded_processes",
            id="record_system_audio-exclude",
        ),
        pytest.param(
            lambda tmp_path: session_module.record_device(
                _output_device_stream(), tmp_path / "device.wav", include="Music"
            ),
            "source_processes",
            id="record_device-include",
        ),
        pytest.param(
            lambda tmp_path: session_module.record_device(
                _output_device_stream(), tmp_path / "device.wav", exclude="Music"
            ),
            "excluded_processes",
            id="record_device-exclude",
        ),
        pytest.param(
            lambda tmp_path: session_module.record_multitrack(
                "Music", output_dir=tmp_path
            ),
            "source_processes",
            id="record_multitrack",
        ),
    ],
)
def test_bare_string_process_name_is_one_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    record: Callable[[Path], object],
    attribute: str,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    _install_partial_match_resolver(monkeypatch, [music])

    session = record(tmp_path)

    assert getattr(session, attribute) == (music,)


def test_an_explicitly_empty_device_selection_never_means_all_apps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_partial_match_resolver(monkeypatch, [])
    stream = _output_device_stream()
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    for record in (
        session_module.record_device,
        session_module.RecordingSession.from_device,
    ):
        mix = record(stream, "device.wav")
        assert mix.tap_description.is_exclusive
        assert mix.tap_description.processes == []
        for empty in ("", [], ()):
            with pytest.raises(ValueError, match="include"):
                record(stream, "device.wav", include=empty)
        with pytest.raises(ValueError, match="include"):
            record(stream, "device.wav", include=(), exclude=[music])


def test_empty_string_exclude_still_means_no_exclusions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Keep "" behaving as an empty sequence so an empty value excludes nothing.
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    _install_partial_match_resolver(monkeypatch, [music])

    session = session_module.record_system_audio(tmp_path / "mix.wav", exclude="")

    assert session.excluded_processes == ()


def test_set_processes_treats_bare_string_as_one_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    backend = _install_partial_match_resolver(monkeypatch, [music])
    session = session_module.record_process(music, output_path="recording.wav")
    session.start()

    session.set_processes("Music")

    _, description = backend.tap_descriptions_set[0]
    assert description.processes == [11]
    assert session.source_processes == (music,)

    session.close()


def test_set_processes_retargets_live_tap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _FakeSessionBackend(process_lookup={"Music": music, "Zoom": zoom})
    _install_backend(monkeypatch, backend)
    session = session_module.record_process("Music", output_path="recording.wav")
    session.start()

    session.set_processes(["Zoom"])

    assert backend.taps_described == [77]
    assert len(backend.tap_descriptions_set) == 1
    tap_id, description = backend.tap_descriptions_set[0]
    assert tap_id == 77
    assert description.processes == [12]
    assert session.tap_description is description
    assert session.source_processes == (zoom,)
    assert session.source_process is zoom

    session.close()


@pytest.mark.parametrize(
    ("description", "match"),
    [
        (
            _FakeTapDescription([11], exclusive=True),
            "only supports inclusive taps",
        ),
        (
            _FakeTapDescription([], bundle_ids=["com.apple.Music"]),
            "cannot retarget a bundle-ID tap",
        ),
    ],
    ids=["exclusive", "bundle-ids"],
)
def test_set_processes_rejects_targets_with_different_list_semantics(
    monkeypatch: pytest.MonkeyPatch,
    description: _FakeTapDescription,
    match: str,
) -> None:
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _FakeSessionBackend(process_lookup={"Zoom": zoom})
    _install_backend(monkeypatch, backend)
    monkeypatch.setattr(
        backend,
        "get_tap_description",
        lambda tap_id: description,
    )
    session = session_module.RecordingSession(
        cast(TapDescription, description),
        output_path="recording.wav",
    )
    session.start()

    with pytest.raises(ValueError, match=match):
        session.set_processes(["Zoom"])

    assert backend.tap_descriptions_set == []
    assert session.tap_description is description
    session.close()


@pytest.mark.parametrize("device", [False, True])
def test_retarget_removes_the_old_bundle_added_by_core_audio(
    monkeypatch: pytest.MonkeyPatch, device: bool
) -> None:
    old = AudioProcess(11, 111, "com.example.A", "A", True)
    new = AudioProcess(12, 222, "com.example.B", "B", True)
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    monkeypatch.setattr(
        backend,
        "get_tap_description",
        lambda _: _FakeTapDescription([11], bundle_ids=["com.example.A"]),
    )
    if device:
        session = session_module.record_device(
            _output_device_stream(), "demo.wav", include=[old]
        )
    else:
        session = session_module.record_process(old, "demo.wav")
    with session:
        session.set_mute_behavior(False)
        session.set_processes([new])
        _, live = backend.tap_descriptions_set[-1]
        assert live.bundle_ids == []
        assert live.processes == [12]
        assert session.source_processes == (new,)


def test_mute_keeps_exclusions_for_the_next_take(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend(_FakeSessionBackend):
        def get_tap_description(self, tap_id: int) -> _FakeTapDescription:
            if not self.taps_described:
                self.taps_described.append(tap_id)
                return _FakeTapDescription([11, 12], exclusive=True)
            return _FakeTapDescription([12], exclusive=True)

    backend = Backend()
    _install_backend(monkeypatch, backend)
    requested = cast(TapDescription, _FakeTapDescription([11, 12], exclusive=True))
    with session_module.RecordingSession(requested, "demo.wav") as session:
        session.set_mute_behavior(True)
        assert backend.tap_descriptions_set[-1][1].processes == [12]
        assert session.tap_description.processes == [11, 12]
    with pytest.raises(RuntimeError, match="exclusion"):
        session.start()
    assert len(backend.created_recorders) == 1


def test_borrowed_bundle_cannot_be_cleared_by_a_process_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    monkeypatch.setattr(
        backend,
        "get_tap_description",
        lambda _: _FakeTapDescription([11], bundle_ids=["com.example.A"]),
    )
    app = AudioProcess(12, 222, "com.example.B", "B", True)
    with (
        session_module.record_tap(77, "demo.wav") as session,
        pytest.raises(ValueError, match="cannot retarget a bundle-ID tap"),
    ):
        session.set_processes([app])
    assert not backend.tap_descriptions_set


def test_exited_bundle_still_rejects_process_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    monkeypatch.setattr(
        backend, "get_tap_description", lambda _: _FakeTapDescription([])
    )
    app = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    with (
        session_module.record_bundle_ids(
            "com.example.Player", "demo.wav", restore=False
        ) as session,
        pytest.raises(ValueError, match="cannot retarget a bundle-ID tap"),
    ):
        session.set_processes([app])
    assert not backend.tap_descriptions_set


@pytest.mark.parametrize("remaining", [[], ["com.example.B"]])
def test_mute_after_app_exit_preserves_bundle_selection_for_next_take(
    monkeypatch: pytest.MonkeyPatch,
    remaining: list[str],
) -> None:
    requested = ["com.example.A", "com.example.B"]
    playing = [11] if remaining else []
    starts = []

    class Backend(_FakeSessionBackend):
        def create_process_tap(self, description: _FakeTapDescription) -> int:
            starts.append((description.bundle_ids, description.processes))
            return super().create_process_tap(description)

        def get_tap_description(self, tap_id: int) -> _FakeTapDescription:
            return _FakeTapDescription(list(playing), bundle_ids=remaining)

    backend = Backend()
    _install_backend(monkeypatch, backend)
    session = session_module.record_bundle_ids(requested, "demo.wav", restore=False)
    original = session.tap_description
    with session:
        session.set_mute_behavior(True)
        _, live = backend.tap_descriptions_set[0]
        assert live.bundle_ids == remaining
        assert live.processes == playing
        assert live.mute_behavior is TapMuteBehavior.MUTED
        assert session.tap_description.mute_behavior is TapMuteBehavior.MUTED
        assert original.mute_behavior is not TapMuteBehavior.MUTED
    with session:
        assert starts == [(requested, []), (requested, [])]


def test_bundle_mute_uses_latest_targets_when_app_quits_during_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = ["com.example.Player"]
    snapshots = iter(
        [
            _FakeTapDescription([11], bundle_ids=requested),
            _FakeTapDescription([]),
        ]
    )
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    monkeypatch.setattr(backend, "get_tap_description", lambda _: next(snapshots))
    with session_module.record_bundle_ids(
        requested, "demo.wav", restore=False
    ) as session:
        session.set_mute_behavior(True)
        _, live = backend.tap_descriptions_set[0]
        assert live.bundle_ids == live.processes == []
        assert session.tap_description.bundle_ids == requested
        assert session.tap_description.processes == []


def test_borrowed_tap_edits_follow_the_live_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = iter(
        [
            _FakeTapDescription([], bundle_ids=["com.example.Player"]),
            _FakeTapDescription([12]),
        ]
    )
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    monkeypatch.setattr(backend, "get_tap_description", lambda _: next(snapshots))
    app = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    with session_module.record_tap(77, "demo.wav") as session:
        session.set_processes([app])
    assert backend.tap_descriptions_set[0][1].processes == [11]
    assert not backend.created_tap_ids


def test_overlapping_tap_changes_cannot_overwrite_one_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = threading.Event()
    release = threading.Event()

    class _PausedBackend(_FakeSessionBackend):
        def get_tap_description(self, tap_id: int) -> _FakeTapDescription:
            result = super().get_tap_description(tap_id)
            if not reading.is_set():
                reading.set()
                assert release.wait(5)
            return result

    backend = _PausedBackend()
    _install_backend(monkeypatch, backend)
    app = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    with session_module.record_process(app, "take.wav") as session:
        with ThreadPoolExecutor(max_workers=1) as pool:
            update = pool.submit(session.set_mute_behavior, True)
            try:
                assert reading.wait(5)
                with pytest.raises(RuntimeError, match="already"):
                    session.set_processes([app])
            finally:
                release.set()
            update.result(timeout=5)
        session.set_processes([app])
    assert len(backend.tap_descriptions_set) == 2
    assert backend.destroyed_tap_ids == [77]


def test_late_retarget_cannot_keep_a_session_open_or_change_a_new_take(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolving = threading.Event()
    release = threading.Event()
    first = AudioProcess(11, 111, "com.apple.Music", "Music", True)

    def resolve(name: str) -> AudioProcess:
        resolving.set()
        assert release.wait(5)
        return AudioProcess(12, 222, "us.zoom.xos", name, True)

    backend = _FakeSessionBackend()
    backend.process_resolver = resolve
    _install_backend(monkeypatch, backend)
    session = session_module.record_process(first, "take.wav")
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with session:
                change = pool.submit(session.set_processes, "Zoom")
                assert resolving.wait(5)
            assert not session.is_recording
            with session:  # The fake backend reuses the same tap ID.
                release.set()
                with pytest.raises(RuntimeError, match="changed during tap update"):
                    change.result(timeout=5)
                assert session.source_processes == (first,)
        finally:
            release.set()
            session.close()
    assert not backend.tap_descriptions_set


def test_rejected_start_does_not_invalidate_an_ongoing_retarget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    with session_module.record_process(first, "take.wav") as session:

        def resolve(name: str) -> AudioProcess:
            with pytest.raises(RuntimeError, match="Already recording"):
                session.start()
            return zoom

        backend.process_resolver = resolve
        session.set_processes("Zoom")
        assert session.source_processes == (zoom,)


def test_retarget_reads_selectors_on_the_caller_and_cannot_follow_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    caller = threading.current_thread()
    with session_module.record_process(first, "take.wav") as session:

        class Targets(list[AudioProcess]):
            def __iter__(self) -> Iterator[AudioProcess]:
                assert threading.current_thread() is caller
                session.stop()
                session.start()
                yield AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)

        with pytest.raises(RuntimeError, match="changed during tap update"):
            session.set_processes(Targets())
        assert session.source_processes == (first,)
        assert not backend.tap_descriptions_set


def test_interrupt_after_retarget_keeps_session_and_tap_in_sync(
    monkeypatch: pytest.MonkeyPatch, ctrl_c: CtrlC
) -> None:
    class _InterruptingBackend(_FakeSessionBackend):
        def set_tap_description(
            self, tap_id: int, description: _FakeTapDescription
        ) -> None:
            super().set_tap_description(tap_id, description)
            ctrl_c.send()

    backend = _InterruptingBackend()
    _install_backend(monkeypatch, backend)
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    with session_module.record_process(music, "take.wav") as session:
        with pytest.raises(KeyboardInterrupt):
            session.set_processes([zoom])
        assert session.tap_description is backend.tap_descriptions_set[0][1]
        assert session.source_processes == (zoom,)
        assert session.source_process is zoom


def test_set_mute_behavior_updates_live_tap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    backend = _FakeSessionBackend(process_lookup={"Music": music})
    _install_backend(monkeypatch, backend)
    session = session_module.record_process("Music", output_path="recording.wav")
    session.start()

    session.set_mute_behavior(True)

    assert backend.taps_described == [77, 77]
    tap_id, description = backend.tap_descriptions_set[0]
    assert tap_id == 77
    assert description.mute_behavior is TapMuteBehavior.MUTED
    assert session.tap_description.mute_behavior is TapMuteBehavior.MUTED
    assert session.tap_description.processes == [11]

    session.close()


def test_set_processes_and_mute_behavior_require_live_tap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeSessionBackend()
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(RuntimeError, match="no live tap"):
        session.set_processes(["Music"])
    with pytest.raises(RuntimeError, match="no live tap"):
        session.set_mute_behavior(True)

    assert backend.tap_descriptions_set == []


def test_record_multitrack_derives_deduplicated_track_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    other_music = AudioProcess(12, 222, "com.example.music", "Music", True)
    backend = _FakeSessionBackend(process_lookup={"Music": music})
    _install_backend(monkeypatch, backend)

    session = session_module.record_multitrack(
        ["Music", other_music],
        output_dir=tmp_path,
    )

    assert session.output_paths == [
        tmp_path / "Music.wav",
        tmp_path / "Music-2.wav",
    ]
    assert session.track_labels == ("Music", "Music")
    assert session.source_processes == (music, other_music)
    assert session.track_count == 2
    assert session.tap_ids == []
    assert session.is_recording is False


def test_record_multitrack_creates_nested_output_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _FakeSessionBackend(process_lookup={"Music": music, "Zoom": zoom})
    _install_backend(monkeypatch, backend)
    output_dir = tmp_path / "nested" / "session"

    session = session_module.record_multitrack(
        ["Music", "Zoom"],
        output_dir=output_dir,
    )

    assert output_dir.is_dir()
    assert session.output_paths == [
        output_dir / "Music.wav",
        output_dir / "Zoom.wav",
    ]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("track.wav", "track.wav"),
        ("track.wav", "nested/../track.wav"),
        ("Music.wav", "music.WAV"),
        (
            "Caf\N{LATIN SMALL LETTER E WITH ACUTE}.wav",
            "Cafe\N{COMBINING ACUTE ACCENT}.wav",
        ),
    ],
    ids=["identical", "relative-components", "case", "unicode"],
)
def test_multitrack_session_rejects_aliased_output_paths(
    tmp_path: Path,
    first: str,
    second: str,
) -> None:
    descriptions = [
        cast(TapDescription, _FakeTapDescription([11])),
        cast(TapDescription, _FakeTapDescription([12])),
    ]

    with pytest.raises(ValueError, match="refer to the same output file"):
        session_module.MultitrackRecordingSession(
            descriptions,
            [tmp_path / first, tmp_path / second],
        )


def test_multitrack_session_rejects_hard_links_before_creating_taps(
    tmp_path: Path,
) -> None:
    first = tmp_path / "one.wav"
    second = tmp_path / "two.wav"
    first.write_bytes(b"existing recording")
    second.hardlink_to(first)
    tap = cast(TapDescription, _FakeTapDescription([11]))

    with pytest.raises(ValueError, match="refer to the same output file"):
        session_module.MultitrackRecordingSession([tap, tap], [first, second])


def test_multitrack_session_treats_bare_string_track_label_as_one_label(
    tmp_path: Path,
) -> None:
    session = session_module.MultitrackRecordingSession(
        [cast(TapDescription, _FakeTapDescription([11]))],
        [tmp_path / "music.wav"],
        track_labels="Music",
    )

    assert session.track_labels == ("Music",)


@pytest.mark.parametrize("as_type", [str, Path])
def test_multitrack_session_treats_single_output_path_as_one_path(
    tmp_path: Path,
    as_type: Callable[[Path], str | Path],
) -> None:
    session = session_module.MultitrackRecordingSession(
        [cast(TapDescription, _FakeTapDescription([11]))],
        as_type(tmp_path / "music.wav"),
    )

    assert session.output_paths == [tmp_path / "music.wav"]


def test_multitrack_session_counts_single_output_path_as_one_track(
    tmp_path: Path,
) -> None:
    descriptions = [
        cast(TapDescription, _FakeTapDescription([11])),
        cast(TapDescription, _FakeTapDescription([12])),
    ]

    with pytest.raises(ValueError, match=r"Expected 2 output paths .* got 1$"):
        session_module.MultitrackRecordingSession(
            descriptions,
            str(tmp_path / "music.wav"),
        )


def test_empty_paths_cannot_disable_a_file_or_select_the_current_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    _install_backend(
        monkeypatch, _FakeSessionBackend(process_lookup={"Music": process})
    )

    with pytest.raises(ValueError, match="output_path must not be empty"):
        session_module.record_system_audio("", on_buffer=lambda _: None)
    with pytest.raises(ValueError, match="output_dir must not be empty"):
        session_module.record_multitrack(["Music"], "")
    with pytest.raises(ValueError, match=r"output_paths\[0\] must not be empty"):
        session_module.record_multitrack(
            ["Music"], output_paths=[""], on_track_buffer=lambda *_: None
        )
    assert session_module.record_multitrack(["Music"], ".").output_paths == [
        Path("Music.wav")
    ]


def test_multitrack_session_treats_empty_string_as_no_output_paths() -> None:
    with pytest.raises(ValueError, match=r"Expected 1 output paths .* got 0$"):
        session_module.MultitrackRecordingSession(
            [cast(TapDescription, _FakeTapDescription([11]))],
            "",
            on_track_buffer=lambda index, buffer: None,
        )


def test_multitrack_session_creates_taps_on_start_and_destroys_on_stop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SequentialTapBackend(
        process_lookup={"Music": music, "Zoom": zoom},
    )
    _install_backend(monkeypatch, backend)
    session = session_module.record_multitrack(
        ["Music", "Zoom"],
        output_dir=tmp_path,
    )

    session.start()

    assert session.tap_ids == [101, 102]
    assert session.sample_time_discontinuities == 3
    assert session.is_recording is True
    assert len(backend.created_multitrack_recorders) == 1
    recorder = backend.created_multitrack_recorders[0]
    assert recorder.tap_ids == [101, 102]
    assert recorder.output_paths == [
        tmp_path / "Music.wav",
        tmp_path / "Zoom.wav",
    ]
    assert recorder.input_device_uid is None
    assert recorder.start_calls == 1

    session.stop()

    assert session.is_recording is False
    assert session.tap_ids == []
    assert recorder.stop_calls == 1
    assert backend.destroyed_tap_ids == [101, 102]


def test_multitrack_record_for_waits_for_failure_and_closes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    backend = _SequentialTapBackend()
    _install_backend(monkeypatch, backend)
    session = session_module.MultitrackRecordingSession(
        [
            cast(TapDescription, _FakeTapDescription([11])),
            cast(TapDescription, _FakeTapDescription([12])),
        ],
        [tmp_path / "one.wav", tmp_path / "two.wav"],
    )

    assert session.capture_failed is False
    with pytest.raises(RuntimeError, match="Recording has not started"):
        session.wait_for_capture_failure(timeout=0)

    returned_session = session.record_for(1.25)

    assert returned_session is session
    recorder = backend.created_multitrack_recorders[0]
    assert recorder.failure_wait_timeouts == [1.25]
    assert recorder.start_calls == 1
    assert recorder.stop_calls == 1
    assert session.is_recording is False
    assert session.tap_ids == []
    assert backend.destroyed_tap_ids == [101, 102]
    with pytest.raises(RuntimeError, match="Not recording"):
        session.wait_for_capture_failure()


def test_record_multitrack_threads_drift_quality_to_recorder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SequentialTapBackend(
        process_lookup={"Music": music, "Zoom": zoom},
    )
    _install_backend(monkeypatch, backend)

    session = session_module.record_multitrack(
        ["Music", "Zoom"],
        output_dir=tmp_path,
        drift_compensation_quality=DriftCompensationQuality.MAXIMUM,
    )
    session.start()

    assert session.drift_compensation_quality is DriftCompensationQuality.MAXIMUM
    assert (
        backend.created_multitrack_recorders[0].drift_compensation_quality
        is DriftCompensationQuality.MAXIMUM
    )

    session.stop()


def test_multitrack_session_start_failure_destroys_created_taps(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SequentialTapBackend(
        process_lookup={"Music": music, "Zoom": zoom},
        multitrack_recorder_cls=_StartFailingMultitrackRecorder,
    )
    _install_backend(monkeypatch, backend)
    session = session_module.record_multitrack(
        ["Music", "Zoom"],
        output_dir=tmp_path,
    )

    with pytest.raises(OSError, match="multitrack boom"):
        session.start()

    assert backend.created_tap_ids == [101, 102]
    assert backend.destroyed_tap_ids == [101, 102]
    assert session.tap_ids == []
    assert session.is_recording is False
    assert session.needs_cleanup is False


def test_multitrack_start_failure_destroys_taps_created_before_a_failed_tap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _SecondCreateFailsBackend(_SequentialTapBackend):
        def create_process_tap(self, description: _FakeTapDescription) -> int:
            if self.created_tap_ids:
                raise OSError("tap boom")
            return super().create_process_tap(description)

    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SecondCreateFailsBackend(process_lookup={"Music": music, "Zoom": zoom})
    _install_backend(monkeypatch, backend)
    session = session_module.record_multitrack(
        ["Music", "Zoom"],
        output_dir=tmp_path,
    )

    with pytest.raises(OSError, match="tap boom"):
        session.start()

    assert backend.created_tap_ids == [101]
    assert backend.destroyed_tap_ids == [101]
    assert backend.created_multitrack_recorders == []
    assert session.tap_ids == []
    assert session.needs_cleanup is False


def test_multitrack_stop_keeps_undestroyed_taps_for_retried_close(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SequentialTapBackend(
        process_lookup={"Music": music, "Zoom": zoom},
        destroy_error=OSError("destroy boom"),
    )
    _install_backend(monkeypatch, backend)
    session = session_module.record_multitrack(
        ["Music", "Zoom"],
        output_dir=tmp_path,
    )
    session.start()

    with pytest.raises(OSError, match="destroy boom"):
        session.stop()

    assert session.tap_ids == [101, 102]
    assert session.needs_cleanup is True

    backend.destroy_error = None
    session.close()

    assert session.tap_ids == []
    assert session.needs_cleanup is False
    assert backend.destroyed_tap_ids == [101, 102, 101, 102]


def test_multitrack_context_manager_raises_ctrl_c_from_close_although_its_block_raised(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SequentialTapBackend(process_lookup={"Music": music, "Zoom": zoom})
    _install_backend(monkeypatch, backend)
    session = session_module.record_multitrack(["Music", "Zoom"], output_dir=tmp_path)
    error = ValueError("body boom")
    interrupt = KeyboardInterrupt()

    def _stop_then_ctrl_c() -> None:
        backend.created_multitrack_recorders[0].is_recording = False
        raise interrupt

    def _block_that_raises() -> None:
        with session:
            recorder = backend.created_multitrack_recorders[0]
            monkeypatch.setattr(recorder, "stop", _stop_then_ctrl_c)
            raise error

    with pytest.raises(KeyboardInterrupt) as exc_info:
        _block_that_raises()

    assert exc_info.value is interrupt
    assert interrupt.__context__ is error
    assert not hasattr(error, "__notes__")
    assert session.tap_ids == []


def test_multitrack_close_retries_only_taps_that_failed_to_destroy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _SecondDestroyFailsBackend(_SequentialTapBackend):
        tap_is_gone = False

        def destroy_process_tap(self, tap_id: int) -> None:
            self.destroyed_tap_ids.append(tap_id)
            if tap_id == 102:
                error = OSError("destroy boom")
                if self.tap_is_gone:
                    error.status = (  # ty: ignore[missing-attribute]
                        kAudioHardwareBadObjectError
                    )
                raise error

    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SecondDestroyFailsBackend(process_lookup={"Music": music, "Zoom": zoom})
    _install_backend(monkeypatch, backend)
    session = session_module.record_multitrack(
        ["Music", "Zoom"],
        output_dir=tmp_path,
    )
    session.start()

    with pytest.raises(OSError, match="destroy boom"):
        session.close()

    assert session.tap_ids == [102]
    assert session.needs_cleanup is True

    backend.tap_is_gone = True
    session.close()

    assert session.tap_ids == []
    assert session.needs_cleanup is False
    assert backend.destroyed_tap_ids == [101, 102, 102]


def test_record_multitrack_requires_an_output_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _FakeSessionBackend(process_lookup={"Music": music, "Zoom": zoom})
    _install_backend(monkeypatch, backend)

    with pytest.raises(
        ValueError,
        match="Provide output_dir, output_paths, or on_track_buffer",
    ):
        session_module.record_multitrack(["Music", "Zoom"])


def test_record_multitrack_requires_default_input_device_for_microphone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _FakeSessionBackend(process_lookup={"Music": music, "Zoom": zoom})
    _install_backend(monkeypatch, backend)

    with pytest.raises(
        session_module.AudioDeviceNotFoundError,
        match="No default input device",
    ):
        session_module.record_multitrack(
            ["Music", "Zoom"],
            output_dir=tmp_path,
            microphone=True,
        )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("", "track"),
        ("a b/c", "a_b_c"),
        ("🎵 🎶", "track"),
        ("  Music  ", "Music"),
    ],
    ids=["empty", "separators", "emoji-only", "whitespace-padded"],
)
def test_sanitize_track_filename_edge_cases(name: str, expected: str) -> None:
    assert session_module._sanitize_track_filename(name) == expected


def test_derive_track_paths_never_collides_with_suffixed_labels(
    tmp_path: Path,
) -> None:
    paths = session_module._derive_track_paths(tmp_path, ["Music", "Music", "Music-2"])

    assert len(set(paths)) == 3
    assert paths[0] == tmp_path / "Music.wav"
    assert paths[1] == tmp_path / "Music-2.wav"
    assert paths[2] == tmp_path / "Music-2-2.wav"


def test_derive_track_paths_deduplicates_case_insensitively(
    tmp_path: Path,
) -> None:
    paths = session_module._derive_track_paths(tmp_path, ["Music", "music"])

    assert paths == [tmp_path / "Music.wav", tmp_path / "music-2.wav"]


@pytest.mark.parametrize("multitrack", [False, True])
def test_session_refuses_overlapping_calls_during_tap_creation(
    monkeypatch: pytest.MonkeyPatch, multitrack: bool
) -> None:
    creating = threading.Event()
    release = threading.Event()

    class _PausedBackend(_FakeSessionBackend):
        def create_process_tap(self, description: _FakeTapDescription) -> int:
            if not creating.is_set():
                creating.set()
                assert release.wait(5)
            return super().create_process_tap(description)

    backend = _PausedBackend()
    _install_backend(monkeypatch, backend)
    desc = cast(TapDescription, _FakeTapDescription([42]))
    session = (
        session_module.MultitrackRecordingSession([desc], ["take.wav"])
        if multitrack
        else session_module.RecordingSession(desc, "take.wav")
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        starting = pool.submit(session.start)
        try:
            assert creating.wait(5)
            for call in (session.start, session.stop, session.close):
                with pytest.raises(RuntimeError, match="already starting or stopping"):
                    call()
        finally:
            release.set()
        starting.result(timeout=5)

    session.stop()
    assert len(backend.created_tap_ids) == 1
    assert backend.destroyed_tap_ids == [77]
    session.start()
    session.close()
    assert backend.destroyed_tap_ids == [77, 77]


def test_recording_session_start_is_undone_before_raising_ctrl_c(
    monkeypatch: pytest.MonkeyPatch, ctrl_c: CtrlC
) -> None:
    class _InterruptedStartRecorder(_FakeRecorder):
        def start(self) -> None:
            ctrl_c.send()
            super().start()

    backend = _FakeSessionBackend(recorder_cls=_InterruptedStartRecorder)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(KeyboardInterrupt):
        session.start()

    recorder = backend.created_recorders[0]
    assert recorder.stop_calls == 1
    assert session.is_recording is False
    assert backend.destroyed_tap_ids == [77]
    assert session.tap_id is None


def test_second_ctrl_c_during_session_start_still_undoes_it(
    monkeypatch: pytest.MonkeyPatch, ctrl_c: CtrlC
) -> None:
    class _InterruptedStartRecorder(_FakeRecorder):
        def start(self) -> None:
            ctrl_c.send()
            ctrl_c.send()
            super().start()

    backend = _FakeSessionBackend(recorder_cls=_InterruptedStartRecorder)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )

    with pytest.raises(KeyboardInterrupt):
        session.start()
    # close() waits for the start and its undo, which are still running.
    session.close()

    recorder = backend.created_recorders[0]
    assert recorder.stop_calls == 1
    assert backend.destroyed_tap_ids == [77]
    assert session.tap_id is None


def test_multitrack_session_start_is_undone_before_raising_ctrl_c(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctrl_c: CtrlC
) -> None:
    class _InterruptedStartRecorder(_FakeMultitrackRecorder):
        def start(self) -> None:
            ctrl_c.send()
            super().start()

    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SequentialTapBackend(
        process_lookup={"Music": music, "Zoom": zoom},
        multitrack_recorder_cls=_InterruptedStartRecorder,
    )
    _install_backend(monkeypatch, backend)
    session = session_module.record_multitrack(["Music", "Zoom"], output_dir=tmp_path)

    with pytest.raises(KeyboardInterrupt):
        session.start()

    recorder = backend.created_multitrack_recorders[0]
    assert recorder.stop_calls == 1
    assert session.is_recording is False
    assert backend.destroyed_tap_ids == [101, 102]
    assert session.tap_ids == []


class _CtrlCAtDeviceStart(FakeCaptureEngine):
    """Capture engine on which Ctrl-C arrives while the device is starting."""

    def __init__(self, ctrl_c: CtrlC, track_count: int) -> None:
        super().__init__(track_count=track_count)
        self._ctrl_c = ctrl_c
        self.sessions: list[_TapCaptureSession] = []

    def attach_io_proc(
        self,
        aggregate_device_id: int,
        callback: object,
        client_data: object | None = None,
    ) -> _TapCaptureSession:
        session = super().attach_io_proc(aggregate_device_id, callback, client_data)
        self.sessions.append(session)
        return session

    def start(self, session: _TapCaptureSession) -> None:
        self._ctrl_c.send()
        super().start(session)

    @property
    def released(self) -> bool:
        """True when the device this engine opened is stopped and destroyed."""
        (session,) = self.sessions
        return (
            not session.started
            and session.io_proc_destroyed
            and session.aggregate_device_destroyed
        )


class _OwnRecordersBackend:
    """Session backend that builds catap's own recorders on one capture engine."""

    def __init__(self, engine: FakeCaptureEngine) -> None:
        self.engine = engine
        self.live_tap_ids: list[int] = []
        self._next_tap_id = 101

    def create_process_tap(self, description: object) -> int:
        del description
        self.live_tap_ids.append(self._next_tap_id)
        self._next_tap_id += 1
        return self.live_tap_ids[-1]

    def destroy_process_tap(self, tap_id: int) -> None:
        self.live_tap_ids.remove(tap_id)

    def create_recorder(
        self, tap_id: int, output_path: Path | None, **options: Any
    ) -> AudioRecorder:
        recorder = AudioRecorder(tap_id, output_path, **options)
        recorder._core._capture_engine = self.engine
        return recorder

    def create_multitrack_recorder(
        self, tap_ids: list[int], output_paths: list[Path | None], **options: Any
    ) -> MultitrackAudioRecorder:
        recorder = MultitrackAudioRecorder(tap_ids, output_paths, **options)
        recorder._core._capture_engine = self.engine
        return recorder


def _no_property_watch(*args: object) -> None:
    del args
    raise OSError("simulated capture registers no Core Audio listeners")


@pytest.mark.parametrize("multitrack", [False, True])
def test_callback_cannot_claim_session_controls_before_the_owner_closes(
    monkeypatch: pytest.MonkeyPatch, multitrack: bool
) -> None:
    monkeypatch.setattr(support_module, "AudioPropertyWatch", _no_property_watch)
    backend = _OwnRecordersBackend(FakeCaptureEngine())
    desc = cast(TapDescription, _FakeTapDescription([42]))
    refused = threading.Event()

    def callback(*args: object) -> None:
        for control in (session.stop, session.close, session.start):
            with pytest.raises(RuntimeError):
                control()
        refused.set()

    session = (
        session_module.MultitrackRecordingSession(
            [desc], [None], on_track_buffer=callback, _backend=cast(Any, backend)
        )
        if multitrack
        else session_module.RecordingSession(
            desc, None, on_buffer=callback, _backend=cast(Any, backend)
        )
    )
    with session:
        recorder = session._recorder
        assert isinstance(recorder, AudioRecorder | MultitrackAudioRecorder)
        start = session._shield.current
        assert enqueue_audio(recorder._core._workers[0], bytes(8), 1)
        assert refused.wait(5)
        # Even a brief claim could make the owner's __exit__ fail as busy.
        assert session._shield.current is start
    assert not backend.live_tap_ids


@pytest.mark.parametrize("multitrack", [False, True])
@pytest.mark.parametrize("retry", ["exit", "handoff", "inline"])
def test_canceled_start_cannot_publish_a_file_during_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, multitrack: bool, retry: str
) -> None:
    monkeypatch.setattr(support_module, "AudioPropertyWatch", _no_property_watch)
    monkeypatch.setattr(recording_module, "_exit_stop_begun", False)
    monkeypatch.setattr(recording_module, "_EXIT_STOP_RECORDERS", weakref.WeakSet())
    count = 2 if multitrack else 1
    backend = _OwnRecordersBackend(FakeCaptureEngine(track_count=count))
    paths = [tmp_path / f"track-{i}.wav" for i in range(count)]
    for path in paths:
        path.write_bytes(b"earlier recording")
    desc = cast(TapDescription, _FakeTapDescription([42]))
    session = (
        session_module.MultitrackRecordingSession(
            [desc] * count, paths, _backend=cast(Any, backend)
        )
        if multitrack
        else session_module.RecordingSession(
            desc, paths[0], _backend=cast(Any, backend)
        )
    )
    launch = shield_module._start_registered_thread
    attempts = 0

    def interrupt(job: shield_module._Job) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            launch(job)
            if not job.finished:
                assert job.done.acquire(timeout=5)
            assert job.finished
        if attempts <= 2:
            raise KeyboardInterrupt
        # No helper can take over the abandoned undo before exit.
        return False

    def interrupt_cleanup(*args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(shield_module, "_start_registered_thread", interrupt)
        if retry == "handoff":
            patch.setattr(session._shield, "_abandon", interrupt_cleanup)
        if retry == "inline":
            patch.setattr(shield_module, "_settle", interrupt_cleanup)
        with pytest.raises(KeyboardInterrupt):
            session.start()
        assert session.is_recording
        if retry == "inline":
            with pytest.raises(KeyboardInterrupt):
                session.close()
    if retry == "inline":
        session.close()
    else:
        recording_module._stop_live_recorders_at_exit()
    assert [path.read_bytes() for path in paths] == [b"earlier recording"] * count
    assert sorted(tmp_path.iterdir()) == paths
    assert not session.is_recording
    assert not session.needs_cleanup
    assert backend.live_tap_ids == []


def test_ctrl_c_during_session_start_discards_the_capture_its_recorder_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctrl_c: CtrlC
) -> None:
    monkeypatch.setattr(support_module, "AudioPropertyWatch", _no_property_watch)
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"earlier recording")
    engine = _CtrlCAtDeviceStart(ctrl_c, track_count=1)
    backend = _OwnRecordersBackend(engine)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path,
        _backend=cast(Any, backend),
    )

    with pytest.raises(KeyboardInterrupt) as raised:
        session.start()

    assert not hasattr(raised.value, "__notes__")
    assert session.is_recording is False
    assert session.needs_cleanup is False
    assert engine.released
    assert backend.live_tap_ids == []
    # The recorder had started. Its stop() would have saved an empty recording.
    assert output_path.read_bytes() == b"earlier recording"
    assert [path.name for path in tmp_path.iterdir()] == ["recording.wav"]


def test_ctrl_c_during_multitrack_session_start_discards_every_track(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctrl_c: CtrlC
) -> None:
    monkeypatch.setattr(support_module, "AudioPropertyWatch", _no_property_watch)
    output_paths = [tmp_path / "track-0.wav", tmp_path / "track-1.wav"]
    for path in output_paths:
        path.write_bytes(b"earlier recording")
    engine = _CtrlCAtDeviceStart(ctrl_c, track_count=2)
    backend = _OwnRecordersBackend(engine)
    session = session_module.MultitrackRecordingSession(
        [
            cast(TapDescription, _FakeTapDescription([11])),
            cast(TapDescription, _FakeTapDescription([12])),
        ],
        output_paths,
        _backend=cast(Any, backend),
    )

    with pytest.raises(KeyboardInterrupt) as raised:
        session.start()

    assert not hasattr(raised.value, "__notes__")
    assert session.is_recording is False
    assert session.needs_cleanup is False
    assert engine.released
    assert backend.live_tap_ids == []
    # The recorder had started. Its stop() would have saved two empty tracks.
    assert [path.read_bytes() for path in output_paths] == [b"earlier recording"] * 2
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "track-0.wav",
        "track-1.wav",
    ]


def test_session_stop_destroys_its_tap_when_only_the_device_stop_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(support_module, "AudioPropertyWatch", _no_property_watch)
    engine = FakeCaptureEngine(track_count=1)
    core_audio = CoreAudioTeardown(monkeypatch, engine)
    core_audio.stop_status = 10
    backend = _OwnRecordersBackend(engine)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        tmp_path / "recording.wav",
        _backend=cast(Any, backend),
    )
    session.start()

    with pytest.raises(OSError, match="Failed to stop audio device: status 10"):
        session.stop()

    # The recorder released everything it held, so the tap must not outlive
    # stop(): a muted tap keeps its process muted for as long as it exists.
    assert core_audio.calls == ["stop", "stop", "destroy IOProc", "destroy aggregate"]
    assert session.needs_cleanup is False
    assert backend.live_tap_ids == []


@pytest.mark.parametrize("call", ["stop", "close"])
def test_recording_session_finishes_before_raising_ctrl_c(
    monkeypatch: pytest.MonkeyPatch, ctrl_c: CtrlC, call: str
) -> None:
    class _InterruptedStopRecorder(_FakeRecorder):
        def stop(self) -> None:
            ctrl_c.send()
            super().stop()

    backend = _FakeSessionBackend(recorder_cls=_InterruptedStopRecorder)
    _install_backend(monkeypatch, backend)
    session = session_module.RecordingSession(
        cast(TapDescription, _FakeTapDescription([42])),
        output_path="recording.wav",
    )
    session.start()

    with pytest.raises(KeyboardInterrupt):
        getattr(session, call)()

    assert backend.created_recorders[0].stop_calls == 1
    assert backend.destroyed_tap_ids == [77]
    assert session.tap_id is None


@pytest.mark.parametrize("call", ["stop", "close"])
def test_multitrack_session_destroys_its_taps_when_the_last_recorder_stop_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, call: str
) -> None:
    class _UnsavedRecorder(_FakeMultitrackRecorder):
        """Finishes its cleanup and then reports that nothing was saved."""

        def stop(self) -> None:
            super().stop()
            raise OSError("Failed to save the recording: publish denied")

    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SequentialTapBackend(
        process_lookup={"Music": music, "Zoom": zoom},
        multitrack_recorder_cls=_UnsavedRecorder,
    )
    _install_backend(monkeypatch, backend)
    session = session_module.record_multitrack(["Music", "Zoom"], output_dir=tmp_path)
    session.start()

    with pytest.raises(OSError, match="publish denied") as raised:
        getattr(session, call)()

    assert raised.value.__notes__ == ["Failed to stop multitrack recording session"]
    assert session.needs_cleanup is False
    assert backend.destroyed_tap_ids == [101, 102]
    assert session.tap_ids == []


@pytest.mark.parametrize("call", ["stop", "close"])
def test_multitrack_session_finishes_before_raising_ctrl_c(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctrl_c: CtrlC, call: str
) -> None:
    class _InterruptedStopRecorder(_FakeMultitrackRecorder):
        def stop(self) -> None:
            ctrl_c.send()
            super().stop()

    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    backend = _SequentialTapBackend(
        process_lookup={"Music": music, "Zoom": zoom},
        multitrack_recorder_cls=_InterruptedStopRecorder,
    )
    _install_backend(monkeypatch, backend)
    session = session_module.record_multitrack(["Music", "Zoom"], output_dir=tmp_path)
    session.start()

    with pytest.raises(KeyboardInterrupt):
        getattr(session, call)()

    assert backend.created_multitrack_recorders[0].stop_calls == 1
    assert backend.destroyed_tap_ids == [101, 102]
    assert session.tap_ids == []
