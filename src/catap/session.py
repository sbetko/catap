"""High-level recording session API."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from sys import is_finalizing
from typing import Self

from catap._recording_support import (
    _DEFAULT_MAX_PENDING_BUFFERS,
    _add_secondary_failure,
    _caseless_key,
    _close_on_exit,
    _combine_errors,
    _normalize_track_output_paths,
    _validate_max_pending_buffers,
    _validate_recording_target,
)
from catap._session_backend import (
    _DEFAULT_SESSION_BACKEND,
    _MultitrackRecorderLike,
    _normalize_mute_behavior,
    _RecorderLike,
    _SessionBackend,
)
from catap._shield import _Call, _LifecycleShield
from catap.audio_buffer import AudioBuffer, AudioStreamFormat
from catap.bindings._coreaudio import kAudioHardwareBadObjectError
from catap.bindings.device import AudioDevice, AudioDeviceStream
from catap.bindings.process import (
    AmbiguousAudioProcessError,
    AudioProcess,
)
from catap.bindings.tap import AudioTap
from catap.bindings.tap_description import (
    TapDescription,
    TapMuteBehavior,
    _as_sequence,
)
from catap.drift import (
    DriftCompensationQuality,
    _validate_drift_compensation_quality,
)


class AudioProcessNotFoundError(LookupError):
    """Raised when a named audio process cannot be found."""


class AudioDeviceNotFoundError(LookupError):
    """Raised when a named audio device cannot be found."""


class _AllDeviceApps(tuple[()]):
    """An omitted filter must be distinct from an explicitly empty tuple."""

    def __repr__(self) -> str:
        return "<all apps>"


_ALL_DEVICE_APPS = _AllDeviceApps()


def _resolve_process(
    process: str | AudioProcess,
    backend: _SessionBackend,
) -> AudioProcess:
    """Resolve a process name into an AudioProcess."""
    if isinstance(process, AudioProcess):
        return process

    resolved = backend.find_process_by_name(process)
    if resolved is None:
        raise AudioProcessNotFoundError(f"No audio process found matching '{process}'")

    return resolved


def _resolve_processes(
    processes: str | Sequence[str | AudioProcess],
    backend: _SessionBackend,
) -> list[AudioProcess]:
    """Resolve a list of process specifiers into AudioProcess objects."""
    return [_resolve_process(process, backend) for process in _as_sequence(processes)]


def _resolve_device_stream(
    device: str | AudioDevice | AudioDeviceStream,
    stream: int | None,
    backend: _SessionBackend,
) -> AudioDeviceStream:
    """Resolve a device specifier into one output device stream."""
    if isinstance(device, AudioDeviceStream):
        if stream is not None and stream != device.stream_index:
            raise ValueError(
                f"stream={stream} conflicts with the provided stream's index "
                f"{device.stream_index}"
            )
        if device.direction != "output":
            raise ValueError(
                "Device taps require an output stream; got "
                f"{device.direction!r} stream {device.stream_index} on "
                f"{device.device_name or device.device_uid!r}"
            )
        return device

    if isinstance(device, AudioDevice):
        resolved_device = device
    else:
        found = backend.find_audio_device(device)
        if found is None:
            raise AudioDeviceNotFoundError(f"No audio device found matching '{device}'")
        resolved_device = found

    output_streams = resolved_device.output_streams
    if not output_streams:
        raise ValueError(
            f"Audio device {resolved_device.name!r} has no output streams to tap"
        )
    stream_index = 0 if stream is None else stream
    for output_stream in output_streams:
        if output_stream.stream_index == stream_index:
            return output_stream
    raise ValueError(
        f"Audio device {resolved_device.name!r} has no output stream "
        f"{stream_index}; available: "
        f"{[output_stream.stream_index for output_stream in output_streams]}"
    )


def _verify_exclusions(
    backend: _SessionBackend,
    tap_id: int,
    requested: TapDescription,
) -> None:
    # Core Audio can create a tap successfully while silently dropping
    # process IDs that have expired. Check before the recorder sees audio.
    if requested.is_exclusive and (expected := requested.processes):
        live = backend.get_tap_description(tap_id)
        if not live.is_exclusive or not set(expected).issubset(live.processes):
            raise RuntimeError(
                "Core Audio did not apply every exclusion. "
                "Check the running apps and create a new recording session."
            )


def _recorder_requires_cleanup(
    recorder: _RecorderLike | _MultitrackRecorderLike | None,
) -> bool:
    """Return whether a recorder is active or owns retryable cleanup state."""
    return recorder is not None and (recorder.is_recording or recorder.needs_cleanup)


def build_process_tap_description(
    process: AudioProcess,
    *,
    mute: bool | TapMuteBehavior = False,
    mono: bool = False,
    visible: bool = False,
) -> TapDescription:
    """Build the mixdown tap description for one process."""
    return _DEFAULT_SESSION_BACKEND.build_processes_tap_description(
        [process],
        mute=mute,
        mono=mono,
        visible=visible,
    )


def build_processes_tap_description(
    processes: Sequence[AudioProcess],
    *,
    mute: bool | TapMuteBehavior = False,
    mono: bool = False,
    visible: bool = False,
) -> TapDescription:
    """Build one mixdown tap description covering several processes."""
    return _DEFAULT_SESSION_BACKEND.build_processes_tap_description(
        processes,
        mute=mute,
        mono=mono,
        visible=visible,
    )


def build_system_tap_description(
    excluded: Sequence[AudioProcess] = (),
    *,
    mute: bool | TapMuteBehavior = False,
    mono: bool = False,
    visible: bool = False,
) -> TapDescription:
    """Build the global tap description for process output."""
    return _DEFAULT_SESSION_BACKEND.build_system_tap_description(
        excluded,
        mute=mute,
        mono=mono,
        visible=visible,
    )


def build_device_tap_description(
    stream: AudioDeviceStream,
    *,
    included: Sequence[AudioProcess] = (),
    excluded: Sequence[AudioProcess] = (),
    mute: bool | TapMuteBehavior = False,
    visible: bool = False,
) -> TapDescription:
    """Build a tap description for one output device stream."""
    return _DEFAULT_SESSION_BACKEND.build_device_tap_description(
        stream,
        included=included,
        excluded=excluded,
        mute=mute,
        visible=visible,
    )


def build_bundle_tap_description(
    bundle_ids: str | Sequence[str],
    *,
    restore: bool = True,
    mute: bool | TapMuteBehavior = False,
    mono: bool = False,
    visible: bool = False,
) -> TapDescription:
    """Build a bundle-ID tap description (macOS 26 and later)."""
    return _DEFAULT_SESSION_BACKEND.build_bundle_tap_description(
        _as_sequence(bundle_ids),
        restore=restore,
        mute=mute,
        mono=mono,
        visible=visible,
    )


class RecordingSession:
    """
    Recording session that owns tap and recorder cleanup.

    This is the higher-level API for common capture flows. It wraps the
    lower-level tap creation and AudioRecorder startup/shutdown steps so users
    can focus on what to record rather than which Core Audio objects need to be
    cleaned up.
    """

    def __init__(
        self,
        tap_description: TapDescription,
        output_path: str | Path | None = None,
        on_buffer: Callable[[AudioBuffer], None] | None = None,
        *,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        drift_compensation_quality: DriftCompensationQuality | None = None,
        _backend: _SessionBackend | None = None,
    ) -> None:
        """
        Create a recording session.

        Args:
            tap_description: Tap description to create when recording starts
            output_path: Path to write a WAV file, or None for streaming mode
            on_buffer: Optional callback invoked with an ``AudioBuffer`` for
                each captured buffer. The buffer's data is safe to retain.
                Runs on a dedicated thread, independently of WAV writes.
            max_pending_buffers: Limit per queue, including the buffer in
                progress. The WAV writer and callback have independent
                queues. If either fills, new buffers for that output are
                dropped and ``stop()`` reports the failure.
            drift_compensation_quality: Optional aggregate-device resampling
                quality. ``None`` preserves Core Audio's default.
        Raises:
            ValueError: If neither ``output_path`` nor ``on_buffer`` is provided
        """
        self.tap_description = tap_description
        self.output_path = _validate_recording_target(output_path, on_buffer)
        self._on_buffer = on_buffer
        self._max_pending_buffers = _validate_max_pending_buffers(max_pending_buffers)
        self.drift_compensation_quality = _validate_drift_compensation_quality(
            drift_compensation_quality
        )
        self._backend = _DEFAULT_SESSION_BACKEND if _backend is None else _backend

        self.source_process: AudioProcess | None = None
        self.source_processes: tuple[AudioProcess, ...] = ()
        self.source_tap: AudioTap | None = None
        self.source_device_stream: AudioDeviceStream | None = None
        self.excluded_processes: tuple[AudioProcess, ...] = ()

        self._existing_tap_id: int | None = None
        self._owns_tap = True
        self._tap_id: int | None = None
        self._recorder: _RecorderLike | None = None
        self._shield = _LifecycleShield("Session is already starting or stopping")
        self._tap_changes = _LifecycleShield("The tap is already being updated")
        self._tap_lock = threading.Lock()
        self._tap_owner = object()

    @classmethod
    def from_process(
        cls,
        process: str | AudioProcess,
        output_path: str | Path | None = None,
        *,
        mute: bool | TapMuteBehavior = False,
        mono: bool = False,
        visible: bool = False,
        on_buffer: Callable[[AudioBuffer], None] | None = None,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> Self:
        """
        Create a session for recording one app's audio.

        Args:
            process: App name or AudioProcess to record
            output_path: Path to write a WAV file, or None for streaming mode
            mute: Mute app playback while still capturing audio. Pass a
                ``TapMuteBehavior`` for the full behavior set, including
                ``MUTED_WHEN_TAPPED``.
            mono: Mix the capture down to mono instead of stereo
            visible: Make the tap visible to other audio clients instead of
                private to this process
            on_buffer: Optional streaming callback. See ``RecordingSession`` for
                buffer format and threading details.
            max_pending_buffers: Limit per worker queue. See
                ``RecordingSession`` for details.
            drift_compensation_quality: Optional aggregate-device resampling
                quality. ``None`` preserves Core Audio's default.

        Raises:
            AudioProcessNotFoundError: If the named app cannot be found
        """
        session = cls.from_processes(
            [process],
            output_path=output_path,
            mute=mute,
            mono=mono,
            visible=visible,
            on_buffer=on_buffer,
            max_pending_buffers=max_pending_buffers,
            drift_compensation_quality=drift_compensation_quality,
        )
        return session

    @classmethod
    def from_processes(
        cls,
        processes: str | Sequence[str | AudioProcess],
        output_path: str | Path | None = None,
        *,
        mute: bool | TapMuteBehavior = False,
        mono: bool = False,
        visible: bool = False,
        on_buffer: Callable[[AudioBuffer], None] | None = None,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> Self:
        """
        Create a session recording several apps through one tap.

        The tapped apps are mixed into a single stereo (or mono) capture.
        Pass a single string to record one app. See ``from_process`` for
        the option set.

        Raises:
            AudioProcessNotFoundError: If a named app cannot be found
            ValueError: If ``processes`` is empty
        """
        if not processes:
            raise ValueError("At least one process is required")

        backend = _DEFAULT_SESSION_BACKEND
        resolved_processes = _resolve_processes(processes, backend)
        tap_description = backend.build_processes_tap_description(
            resolved_processes,
            mute=mute,
            mono=mono,
            visible=visible,
        )

        session = cls(
            tap_description,
            output_path=output_path,
            on_buffer=on_buffer,
            max_pending_buffers=max_pending_buffers,
            drift_compensation_quality=drift_compensation_quality,
            _backend=backend,
        )
        session.source_processes = tuple(resolved_processes)
        session.source_process = resolved_processes[0]
        return session

    @classmethod
    def from_system_audio(
        cls,
        output_path: str | Path | None = None,
        *,
        exclude: str | Sequence[str | AudioProcess] = (),
        mute: bool | TapMuteBehavior = False,
        mono: bool = False,
        visible: bool = False,
        on_buffer: Callable[[AudioBuffer], None] | None = None,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> Self:
        """
        Create a session for recording a global process-output mix.

        Args:
            output_path: Path to write a WAV file, or None for streaming mode
            exclude: App or apps to exclude from the global tap
            mute: Mute behavior for the tapped audio. ``True`` silences every
                tapped process while recording, so the system plays no audio
                aloud until the tap is destroyed.
            mono: Mix the capture down to mono instead of stereo
            visible: Make the tap visible to other audio clients instead of
                private to this process
            on_buffer: Optional streaming callback. See ``RecordingSession`` for
                buffer format and threading details.
            max_pending_buffers: Limit per worker queue. See
                ``RecordingSession`` for details.

        Raises:
            AudioProcessNotFoundError: If an excluded app name cannot be found
        """
        backend = _DEFAULT_SESSION_BACKEND
        excluded_processes = _resolve_processes(exclude, backend)
        tap_description = backend.build_system_tap_description(
            excluded_processes,
            mute=mute,
            mono=mono,
            visible=visible,
        )

        session = cls(
            tap_description,
            output_path=output_path,
            on_buffer=on_buffer,
            max_pending_buffers=max_pending_buffers,
            drift_compensation_quality=drift_compensation_quality,
            _backend=backend,
        )
        session.excluded_processes = tuple(excluded_processes)
        return session

    @classmethod
    def from_device(
        cls,
        device: str | AudioDevice | AudioDeviceStream,
        output_path: str | Path | None = None,
        *,
        stream: int | None = None,
        include: str | Sequence[str | AudioProcess] = _ALL_DEVICE_APPS,
        exclude: str | Sequence[str | AudioProcess] = (),
        mute: bool | TapMuteBehavior = False,
        visible: bool = False,
        on_buffer: Callable[[AudioBuffer], None] | None = None,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> Self:
        """
        Create a session recording audio routed to one output device stream.

        The tap format follows the device stream instead of a stereo mixdown.

        Args:
            device: Device name, UID, ``AudioDevice``, or ``AudioDeviceStream``
            output_path: Path to write a WAV file, or None for streaming mode
            stream: Output stream index on the device (default: first output
                stream; ignored when ``device`` is already a stream)
            include: One or more apps to record. Omit to select the device mix.
            exclude: App or apps to exclude on the device (mutually exclusive
                with ``include``)
            mute: Mute behavior for the tapped audio
            visible: Make the tap visible to other audio clients
            on_buffer: Optional streaming callback. See ``RecordingSession``
                for buffer format and threading details.
            max_pending_buffers: Limit per worker queue

        Raises:
            AudioDeviceNotFoundError: If a named device cannot be found
            AudioProcessNotFoundError: If a named app cannot be found
            ValueError: If ``include`` is empty, both filters are given, or
                the requested stream does not exist
        """
        backend = _DEFAULT_SESSION_BACKEND
        device_stream = _resolve_device_stream(device, stream, backend)
        included_processes = _resolve_processes(include, backend)
        if not included_processes and include is not _ALL_DEVICE_APPS:
            raise ValueError("include must select at least one app")
        excluded_processes = _resolve_processes(exclude, backend)
        tap_description = backend.build_device_tap_description(
            device_stream,
            included=included_processes,
            excluded=excluded_processes,
            mute=mute,
            visible=visible,
        )

        session = cls(
            tap_description,
            output_path=output_path,
            on_buffer=on_buffer,
            max_pending_buffers=max_pending_buffers,
            drift_compensation_quality=drift_compensation_quality,
            _backend=backend,
        )
        session.source_device_stream = device_stream
        session.source_processes = tuple(included_processes)
        session.excluded_processes = tuple(excluded_processes)
        return session

    @classmethod
    def from_bundle_ids(
        cls,
        bundle_ids: str | Sequence[str],
        output_path: str | Path | None = None,
        *,
        restore: bool = True,
        mute: bool | TapMuteBehavior = False,
        mono: bool = False,
        visible: bool = False,
        on_buffer: Callable[[AudioBuffer], None] | None = None,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> Self:
        """
        Create a session recording apps by bundle ID (macOS 26+).

        With the default ``restore=True``, apps can start or restart during
        capture. With ``restore=False``, start the apps playing first. A tap
        can keep delivering silence after the app exits.

        Args:
            bundle_ids: One or more bundle IDs to tap (for example,
                ``"com.apple.Music"``)
            output_path: Path to write a WAV file, or None for streaming mode
            restore: Follow apps that start or restart during capture
            mute: Mute behavior for the tapped audio
            mono: Mix the capture down to mono instead of stereo
            visible: Make the tap visible to other audio clients
            on_buffer: Optional streaming callback. See ``RecordingSession``
                for buffer format and threading details.
            max_pending_buffers: Limit per worker queue

        Raises:
            RuntimeError: On macOS versions before 26, which lack bundle-ID
                tap support
            ValueError: If ``bundle_ids`` is empty
        """
        if not bundle_ids:
            raise ValueError("At least one bundle ID is required")

        backend = _DEFAULT_SESSION_BACKEND
        tap_description = backend.build_bundle_tap_description(
            _as_sequence(bundle_ids),
            restore=restore,
            mute=mute,
            mono=mono,
            visible=visible,
        )

        return cls(
            tap_description,
            output_path=output_path,
            on_buffer=on_buffer,
            max_pending_buffers=max_pending_buffers,
            drift_compensation_quality=drift_compensation_quality,
            _backend=backend,
        )

    @classmethod
    def from_tap(
        cls,
        tap: int | AudioTap,
        output_path: str | Path | None = None,
        *,
        on_buffer: Callable[[AudioBuffer], None] | None = None,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> Self:
        """Create a session that records from an existing tap."""
        backend = _DEFAULT_SESSION_BACKEND
        source_tap = tap if isinstance(tap, AudioTap) else None
        tap_id = tap.audio_object_id if isinstance(tap, AudioTap) else tap
        tap_description = (
            source_tap.description
            if source_tap
            else backend.get_tap_description(tap_id)
        )

        session = cls(
            tap_description,
            output_path=output_path,
            on_buffer=on_buffer,
            max_pending_buffers=max_pending_buffers,
            drift_compensation_quality=drift_compensation_quality,
            _backend=backend,
        )
        session._existing_tap_id = tap_id
        session._owns_tap = False
        session.source_tap = source_tap
        return session

    @property
    def tap_id(self) -> int | None:
        """Current Core Audio tap ID, including one awaiting cleanup."""
        return self._tap_id

    @property
    def is_recording(self) -> bool:
        """True while audio capture is active."""
        recorder = self._recorder
        return recorder is not None and recorder.is_recording

    @property
    def needs_cleanup(self) -> bool:
        """True when a failed stop or close still owns retryable resources.

        Call ``close()`` again to retry cleanup. The tap survives until
        cleanup succeeds, so a tap created with ``mute=True`` keeps its
        process muted until a retry completes.
        """
        recorder = self._recorder
        if recorder is not None and recorder.is_recording:
            return False
        return self._tap_id is not None or (
            recorder is not None and recorder.needs_cleanup
        )

    @property
    def capture_failed(self) -> bool:
        """True once a live or background capture failure was detected."""
        recorder = self._recorder
        return recorder is not None and recorder.capture_failed

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        """Wait for a passive failure signal from the active recorder.

        Return False on timeout or clean end of this capture.

        The wait never stops the session. The owning thread must still call
        :meth:`stop` or :meth:`close` to release Core Audio objects and report
        the failure, including where any recorded audio was kept.
        """
        recorder = self._recorder
        if recorder is None:
            raise RuntimeError("Recording has not started")
        if not recorder.is_recording:
            raise RuntimeError("Not recording")
        return recorder.wait_for_capture_failure(timeout)

    @property
    def sample_time_discontinuities(self) -> int:
        """Input sample time jumps of at least one frame, including resets."""
        recorder = self._recorder
        return recorder.sample_time_discontinuities if recorder is not None else 0

    @property
    def frames_recorded(self) -> int:
        """Frames accepted by the WAV writer, or by the callback worker if streaming."""
        recorder = self._recorder
        return recorder.frames_recorded if recorder is not None else 0

    @property
    def captured_only_silence(self) -> bool:
        """True while the current or most recent capture holds only zeros.

        An all-zero capture while audio was playing usually means macOS never
        granted System Audio Recording permission to the app hosting this
        process, so Core Audio delivered zeroed buffers.
        """
        recorder = self._recorder
        return recorder.captured_only_silence if recorder is not None else True

    @property
    def duration_seconds(self) -> float:
        """Recorded duration in seconds."""
        recorder = self._recorder
        return recorder.duration_seconds if recorder is not None else 0.0

    @property
    def stream_format(self) -> AudioStreamFormat | None:
        """Native callback stream format, once known."""
        recorder = self._recorder
        return recorder.stream_format if recorder is not None else None

    @property
    def max_pending_buffers(self) -> int:
        """Buffer limit per queue, including work in progress."""
        return self._max_pending_buffers

    def start(self) -> None:
        """
        Start recording.

        Raises:
            OSError: If the tap or recorder cannot be started
            RuntimeError: If already recording or an exclusion is missing
        """
        self._shield.run(self._start, undo=self._stop)

    def _start(self) -> None:
        if self.is_recording:
            raise RuntimeError("Already recording")
        if self._tap_id is not None:
            raise RuntimeError(
                "Session has pending tap cleanup; call close() before restarting"
            )

        requested = self.tap_description
        try:
            if self._existing_tap_id is not None:
                tap_id = self._existing_tap_id
            else:
                tap_id = self._backend.create_process_tap(requested)
            # Core Audio can reuse an ID. Publish a fresh identity first.
            self._tap_owner = object()
            self._tap_id = tap_id
            if self._owns_tap:
                _verify_exclusions(self._backend, tap_id, requested)
            recorder = self._backend.create_recorder(
                tap_id,
                self.output_path,
                on_buffer=self._on_buffer,
                max_pending_buffers=self._max_pending_buffers,
                drift_compensation_quality=self.drift_compensation_quality,
            )
            self._recorder = recorder
            recorder._start_in_session(self._shield)
        except BaseException as exc:
            if not _recorder_requires_cleanup(self._recorder):
                cleanup_error = self._destroy_tap()
                if cleanup_error is not None:
                    _add_secondary_failure(
                        exc,
                        "Cleanup failure during session startup",
                        cleanup_error,
                    )
                self._recorder = None
            raise

    def _mark_incomplete(self) -> None:
        """The CLI failed before it could complete this take."""
        self._shield.current.incomplete = True

    def stop(self) -> None:
        """
        Stop recording and destroy the tap.

        If the capture or save failed, any recorded audio is kept in a partial
        file beside the output path and the error gives its path.

        Raises:
            RuntimeError: If not recording, or the capture failed
            OSError: If the capture, saving, or cleanup failed
        """
        self._shield.run(self._stop)

    def _stop(self) -> None:
        if not _recorder_requires_cleanup(self._recorder) and self._tap_id is None:
            raise RuntimeError("Not recording")
        self._shutdown("stop")

    def close(self) -> None:
        """
        Close the session and release any active resources.

        Repeated calls are safe. An overlapping start, stop or close can
        raise RuntimeError.
        """
        self._shield.run(self._shutdown)

    def _shutdown(self, action: str = "close") -> None:
        recorder = self._recorder
        errors: list[BaseException] = []

        if _recorder_requires_cleanup(recorder):
            assert recorder is not None
            try:
                recorder.stop()
            except BaseException as exc:
                errors.append(exc)
            if _recorder_requires_cleanup(recorder) and not errors:
                errors.append(RuntimeError("Recorder cleanup remained pending"))

        if not _recorder_requires_cleanup(recorder):
            destroy_error = self._destroy_tap()
            if destroy_error is not None:
                errors.append(destroy_error)

        if errors:
            raise _combine_errors(f"Failed to {action} recording session", errors)

    def record_for(self, duration: float) -> Self:
        """
        Record for a fixed amount of time.

        Args:
            duration: Recording duration in seconds

        Returns:
            This session instance

        Raises:
            ValueError: If duration is not finite and positive
        """
        _record_for(self, duration)
        return self

    def _change_tap(
        self,
        owner: object,
        update: Callable[[TapDescription], tuple[AudioProcess, ...] | None],
    ) -> None:
        """Apply an edit to the same live tap, even if an ID gets reused."""

        def live_tap() -> int:
            if self._tap_id is None:
                raise RuntimeError(
                    "Session has no live tap to modify; call start() first"
                )
            if owner is not self._tap_owner:
                raise RuntimeError("Session changed during tap update")
            return self._tap_id

        def apply() -> None:
            with self._tap_lock:
                description = self._backend.get_tap_description(live_tap())
            # Allow teardown while looking up processes.
            sources = update(description)
            with self._tap_lock:
                tap_id = live_tap()
                live = description
                if self._owns_tap and sources is None:
                    # A mute change must not save Core Audio's transient
                    # process or bundle list as the next take's selection.
                    requested = self.tap_description
                    description.is_exclusive = requested.is_exclusive
                    description.processes = requested.processes
                    if description.bundle_ids or requested.bundle_ids:
                        description.bundle_ids = requested.bundle_ids
                    live = self._backend.get_tap_description(tap_id)
                    live.mute_behavior = description.mute_behavior
                self._backend.set_tap_description(tap_id, live)
                self.tap_description = description
                if sources is not None:
                    self.source_processes = sources
                    self.source_process = sources[0] if sources else None

        self._tap_changes.run(apply)

    def set_processes(self, processes: str | Sequence[str | AudioProcess]) -> None:
        """Retarget the live tap at a different set of processes.

        The tap keeps flowing while it is retargeted, so the capture
        continues seamlessly with the new process set. Accepts a single app
        name or a sequence. This operation is limited to inclusive process-list
        taps: on an exclusive tap the process list means exclusions, while
        bundle-ID taps use a separate target list. For an existing tap
        opened via ``from_tap``, the live description determines which edits
        are allowed. Requires System Audio Recording permission.

        Raises:
            RuntimeError: If the tap is unavailable, busy or changed during the update
            ValueError: If the session uses an exclusion list or bundle IDs
            AudioProcessNotFoundError: If a named app cannot be found
            PermissionError: If Core Audio refuses the modification
        """

        # Read user-supplied sequences on the calling thread.
        owner = self._tap_owner
        targets = tuple(_as_sequence(processes))

        def retarget(description: TapDescription) -> tuple[AudioProcess, ...]:
            requested = self.tap_description if self._owns_tap else description
            if requested.bundle_ids:
                raise ValueError(
                    "set_processes() cannot retarget a bundle-ID tap; create a "
                    "new bundle-ID session instead"
                )
            if requested.is_exclusive or description.is_exclusive:
                raise ValueError(
                    "set_processes() only supports inclusive taps; this tap's "
                    "process list represents exclusions"
                )

            resolved = _resolve_processes(targets, self._backend)
            # Core Audio can add bundle IDs even to a process-list tap.
            # Leaving them in place would keep the previous apps selected.
            if description.bundle_ids:
                description.bundle_ids = []
            description.processes = [process.audio_object_id for process in resolved]
            return tuple(resolved)

        self._change_tap(owner, retarget)

    def set_mute_behavior(self, mute: bool | TapMuteBehavior) -> None:
        """Change the live tap's mute behavior mid-capture.

        Raises:
            RuntimeError: If the tap is unavailable, busy or changed during the update
            PermissionError: If Core Audio refuses the modification
        """

        def change(description: TapDescription) -> None:
            description.mute_behavior = _normalize_mute_behavior(mute)

        self._change_tap(self._tap_owner, change)

    def _destroy_tap(self) -> OSError | RuntimeError | None:
        """Destroy the active tap, if any, and return any cleanup error."""
        # Only the finalizing thread can still run Python and release locks.
        if is_finalizing() and self._tap_lock.locked():
            return RuntimeError("Tap update suspended during interpreter finalization")
        with self._tap_lock:
            if self._tap_id is not None and self._owns_tap:
                try:
                    self._backend.destroy_process_tap(self._tap_id)
                except OSError as exc:
                    if getattr(exc, "status", None) != kAudioHardwareBadObjectError:
                        return exc
            self._tap_id = None
            return None

    def __enter__(self) -> Self:
        """Start recording when entering a context manager."""
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object | None,
    ) -> bool:
        """Close the session as the ``with`` block ends."""
        _close_on_exit(
            self.close, exc, "Cleanup failure while exiting recording session"
        )
        return False


def _sanitize_track_filename(name: str) -> str:
    """Turn a process or device name into a safe WAV filename stem."""
    cleaned = "".join(
        char if char.isalnum() or char in "-_" else "_" for char in name.strip()
    ).strip("_")
    return cleaned or "track"


def _derive_track_paths(
    output_dir: str | Path,
    labels: Sequence[str],
) -> list[Path]:
    """Build unique per-track WAV paths inside an output directory."""
    directory = Path(output_dir)
    paths: list[Path] = []
    used_stems: set[str] = set()
    for label in labels:
        stem = _sanitize_track_filename(label)
        # Suffix until unique so a deduped name can never collide with a
        # distinct label whose sanitized stem already carries that suffix
        # (for example "Music", "Music", "Music-2").
        candidate = stem
        counter = 2
        while _caseless_key(candidate) in used_stems:
            candidate = f"{stem}-{counter}"
            counter += 1
        used_stems.add(_caseless_key(candidate))
        paths.append(directory / f"{candidate}.wav")
    return paths


class MultitrackRecordingSession:
    """Record separate tracks on one aggregate device clock.

    Each source has its own tap. Optional input-device tracks come first,
    followed by the taps in aggregate stream order. Sources can have
    different delays even when their sample times match.

    If any track fails (a dropped buffer group, a vanished tap, or a format
    change), no track is saved. Each track's recorded audio is kept in a
    partial file, and ``stop()`` raises an error listing those paths.
    """

    def __init__(
        self,
        tap_descriptions: Sequence[TapDescription],
        output_paths: str | Path | Sequence[str | Path | None],
        *,
        track_labels: str | Sequence[str] | None = None,
        on_track_buffer: Callable[[int, AudioBuffer], None] | None = None,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        input_device_uid: str | None = None,
        input_stream_count: int = 0,
        drift_compensation_quality: DriftCompensationQuality | None = None,
        _backend: _SessionBackend | None = None,
    ) -> None:
        """Create a multitrack session from prepared tap descriptions.

        ``output_paths`` covers every track in track order: the input
        device's streams first (when ``input_device_uid`` is set), then one
        entry per tap description. ``track_labels`` follows the same order. A
        single string is one label, and a single string or path is one output
        path.
        """
        if not tap_descriptions:
            raise ValueError("At least one tap description is required")
        if track_labels is not None:
            track_labels = _as_sequence(track_labels)
        expected_tracks = input_stream_count + len(tap_descriptions)
        self.output_paths = _normalize_track_output_paths(
            output_paths, expected_tracks, on_track_buffer
        )
        if track_labels is not None and len(track_labels) != expected_tracks:
            raise ValueError(
                f"Expected {expected_tracks} track labels, got {len(track_labels)}"
            )

        self.tap_descriptions = list(tap_descriptions)
        self.track_labels: tuple[str, ...] = (
            tuple(track_labels)
            if track_labels is not None
            else tuple(f"track {index}" for index in range(expected_tracks))
        )
        self._on_track_buffer = on_track_buffer
        self._max_pending_buffers = _validate_max_pending_buffers(max_pending_buffers)
        self._input_device_uid = input_device_uid
        self._input_stream_count = input_stream_count
        self.drift_compensation_quality = _validate_drift_compensation_quality(
            drift_compensation_quality
        )
        self._backend = _DEFAULT_SESSION_BACKEND if _backend is None else _backend

        self._tap_ids: list[int] = []
        self._recorder: _MultitrackRecorderLike | None = None
        self._shield = _LifecycleShield("Session is already starting or stopping")
        self.source_processes: tuple[AudioProcess, ...] = ()
        self.input_device: AudioDevice | None = None

    @classmethod
    def from_processes(
        cls,
        processes: str | Sequence[str | AudioProcess],
        output_dir: str | Path | None = None,
        *,
        output_paths: str | Path | Sequence[str | Path | None] | None = None,
        microphone: bool | str | AudioDevice = False,
        mute: bool | TapMuteBehavior = False,
        mono: bool = False,
        on_track_buffer: Callable[[int, AudioBuffer], None] | None = None,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> MultitrackRecordingSession:
        """Create a session recording one track per app.

        Args:
            processes: One or more app names or AudioProcess objects;
                each becomes its own tap and track
            output_dir: Directory to write one WAV per track, named after
                each source (pass this or ``output_paths``)
            output_paths: Explicit per-track paths in track order
                (microphone streams first when enabled, then apps). A single
                string or path sets the output for a one-track capture
            microphone: Also record an input device as extra track(s):
                ``True`` for the default input device, or a device name,
                UID, or ``AudioDevice``. Requires Microphone permission.
            mute: Mute behavior applied to every tapped app
            mono: Mix each app's track down to mono instead of stereo
            on_track_buffer: Optional callback receiving
                ``(track_index, AudioBuffer)`` per captured buffer
            max_pending_buffers: Buffer limit per WAV or callback queue
            drift_compensation_quality: Optional aggregate-device resampling
                quality applied to every tap. ``None`` preserves Core Audio's
                default.

        Raises:
            AudioProcessNotFoundError: If a named app cannot be found
            AudioDeviceNotFoundError: If the microphone device cannot be
                found
            ValueError: If no output target is provided
        """
        if not processes:
            raise ValueError("At least one process is required")

        backend = _DEFAULT_SESSION_BACKEND
        resolved = _resolve_processes(processes, backend)

        input_device: AudioDevice | None = None
        if microphone:
            if isinstance(microphone, AudioDevice):
                input_device = microphone
            elif microphone is True:
                input_device = backend.find_default_input_device()
                if input_device is None:
                    raise AudioDeviceNotFoundError(
                        "No default input device is available for the microphone track"
                    )
            else:
                input_device = backend.find_audio_device(microphone)
                if input_device is None:
                    raise AudioDeviceNotFoundError(
                        f"No audio device found matching '{microphone}'"
                    )
            if not input_device.input_streams:
                raise ValueError(
                    f"Audio device {input_device.name!r} has no input streams to record"
                )

        input_stream_count = len(input_device.input_streams) if input_device else 0
        labels = [
            (
                input_device.name  # ty: ignore[missing-union-attribute]
                if input_stream_count == 1
                else f"{input_device.name} {index}"  # ty: ignore[missing-union-attribute]
            )
            for index in range(input_stream_count)
        ] + [process.name for process in resolved]

        track_count = input_stream_count + len(resolved)
        output_directory: Path | None = None
        if output_paths is not None:
            resolved_paths: str | Path | Sequence[str | Path | None] = output_paths
        elif output_dir is not None:
            if output_dir == "":
                raise ValueError("output_dir must not be empty")
            output_directory = Path(output_dir)
            resolved_paths = _derive_track_paths(output_directory, labels)
        elif on_track_buffer is not None:
            resolved_paths = [None] * track_count
        else:
            raise ValueError("Provide output_dir, output_paths, or on_track_buffer")

        tap_descriptions = [
            backend.build_processes_tap_description(
                [process],
                mute=mute,
                mono=mono,
            )
            for process in resolved
        ]

        session = cls(
            tap_descriptions,
            resolved_paths,
            track_labels=labels,
            on_track_buffer=on_track_buffer,
            max_pending_buffers=max_pending_buffers,
            input_device_uid=input_device.uid if input_device else None,
            input_stream_count=input_stream_count,
            drift_compensation_quality=drift_compensation_quality,
            _backend=backend,
        )
        session.source_processes = tuple(resolved)
        session.input_device = input_device
        if output_directory is not None:
            output_directory.mkdir(parents=True, exist_ok=True)
        return session

    @property
    def tap_ids(self) -> list[int]:
        """Live Core Audio tap IDs, including any awaiting cleanup."""
        return list(self._tap_ids)

    @property
    def track_count(self) -> int:
        """Number of tracks this session records."""
        return self._input_stream_count + len(self.tap_descriptions)

    @property
    def is_recording(self) -> bool:
        """True while audio capture is active."""
        recorder = self._recorder
        return recorder is not None and recorder.is_recording

    @property
    def needs_cleanup(self) -> bool:
        """True when a failed stop or close still owns retryable resources."""
        recorder = self._recorder
        if recorder is not None and recorder.is_recording:
            return False
        return bool(self._tap_ids) or (recorder is not None and recorder.needs_cleanup)

    @property
    def capture_failed(self) -> bool:
        """True once a live or background capture failure was detected."""
        recorder = self._recorder
        return recorder is not None and recorder.capture_failed

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        """Wait for failure without stopping or cleaning up the session.

        Return False on timeout or clean end of this capture.
        """
        recorder = self._recorder
        if recorder is None:
            raise RuntimeError("Recording has not started")
        if not recorder.is_recording:
            raise RuntimeError("Not recording")
        return recorder.wait_for_capture_failure(timeout)

    @property
    def sample_time_discontinuities(self) -> int:
        """Sample time jumps of at least one frame on the shared input clock."""
        recorder = self._recorder
        return recorder.sample_time_discontinuities if recorder is not None else 0

    @property
    def frames_recorded(self) -> int:
        """Frames accepted by the first WAV writer, or first callback if streaming."""
        recorder = self._recorder
        return recorder.frames_recorded if recorder is not None else 0

    @property
    def duration_seconds(self) -> float:
        """Recorded duration in seconds."""
        recorder = self._recorder
        return recorder.duration_seconds if recorder is not None else 0.0

    @property
    def stream_formats(self) -> list[AudioStreamFormat]:
        """Per-track stream formats, once known."""
        recorder = self._recorder
        return recorder.stream_formats if recorder is not None else []

    @property
    def captured_only_silence(self) -> bool:
        """True while every track holds only zeros."""
        recorder = self._recorder
        return recorder.captured_only_silence if recorder is not None else True

    @property
    def track_captured_only_silence(self) -> tuple[bool, ...]:
        """Per-track silence flags, in track order."""
        recorder = self._recorder
        return (
            recorder.track_captured_only_silence
            if recorder is not None
            else tuple(True for _ in range(self.track_count))
        )

    @property
    def max_pending_buffers(self) -> int:
        """Buffer limit per WAV or callback queue, including work in progress."""
        return self._max_pending_buffers

    def start(self) -> None:
        """Create every tap and start the multitrack capture.

        Raises:
            OSError: If the taps or recorder cannot be started
            RuntimeError: If already recording, cleanup is pending or an
                exclusion is missing
        """
        self._shield.run(self._start, undo=self._stop)

    def _start(self) -> None:
        if self.is_recording:
            raise RuntimeError("Already recording")
        if self._tap_ids:
            raise RuntimeError(
                "Session has pending tap cleanup; call close() before restarting"
            )

        # Record each tap ID as it is created so earlier taps are destroyed if a
        # later one fails.
        tap_ids: list[int] = []
        try:
            for tap_description in self.tap_descriptions:
                tap_id = self._backend.create_process_tap(tap_description)
                tap_ids.append(tap_id)
                _verify_exclusions(self._backend, tap_id, tap_description)
            self._tap_ids = tap_ids

            recorder = self._backend.create_multitrack_recorder(
                self._tap_ids,
                self.output_paths,
                on_track_buffer=self._on_track_buffer,
                max_pending_buffers=self._max_pending_buffers,
                input_device_uid=self._input_device_uid,
                input_stream_count=self._input_stream_count,
                drift_compensation_quality=self.drift_compensation_quality,
            )
            self._recorder = recorder
            recorder._start_in_session(self._shield)
        except BaseException as exc:
            self._tap_ids = tap_ids
            if not _recorder_requires_cleanup(self._recorder):
                for destroy_error in self._destroy_taps():
                    _add_secondary_failure(
                        exc,
                        "Cleanup failure during multitrack session startup",
                        destroy_error,
                    )
                self._recorder = None
            raise

    def _mark_incomplete(self) -> None:
        """The CLI failed before it could complete this take."""
        self._shield.current.incomplete = True

    def stop(self) -> None:
        """Stop recording and destroy every tap.

        A failed capture leaves recorded audio in partial files. A failed
        save triggers rollback. Keep the recordings and any backups in place.
        If ``needs_cleanup`` is true, retry on this session after restoring
        access. A completed rollback still raises the original save error
        with updated locations. If only backup deletion failed, the tracks
        are already saved.

        Raises:
            RuntimeError: If not recording, or the capture failed
            OSError: If the capture, saving, or cleanup failed
        """
        self._shield.run(self._stop)

    def _stop(self) -> None:
        recorder = self._recorder
        recorder_requires_cleanup = _recorder_requires_cleanup(recorder)
        if not recorder_requires_cleanup and not self._tap_ids:
            raise RuntimeError("Not recording")
        self._shutdown()

    def close(self) -> None:
        """Close the session and release any active resources.

        Repeated calls are safe. An overlapping start, stop or close can
        raise RuntimeError.
        """
        self._shield.run(self._shutdown)

    def _shutdown(self) -> None:
        recorder = self._recorder
        errors: list[BaseException] = []

        if _recorder_requires_cleanup(recorder):
            assert recorder is not None
            try:
                recorder.stop()
            except BaseException as exc:
                errors.append(exc)
            if _recorder_requires_cleanup(recorder) and not errors:
                errors.append(RuntimeError("Recorder cleanup remained pending"))

        if not _recorder_requires_cleanup(recorder):
            errors.extend(self._destroy_taps())

        if errors:
            raise _combine_errors("Failed to stop multitrack recording session", errors)

    def _destroy_taps(self) -> list[BaseException]:
        """Destroy live taps, keeping any that fail for a retried close."""
        errors: list[BaseException] = []
        remaining: list[int] = []
        for tap_id in self._tap_ids:
            try:
                self._backend.destroy_process_tap(tap_id)
            except OSError as exc:
                if getattr(exc, "status", None) != kAudioHardwareBadObjectError:
                    errors.append(exc)
                    remaining.append(tap_id)
        self._tap_ids = remaining
        return errors

    def record_for(self, duration: float) -> MultitrackRecordingSession:
        """Record for a fixed amount of time.

        Raises:
            ValueError: If duration is not finite and positive
        """
        _record_for(self, duration)
        return self

    def __enter__(self) -> MultitrackRecordingSession:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object | None,
    ) -> bool:
        _close_on_exit(
            self.close, exc, "Cleanup failure while exiting multitrack session"
        )
        return False


def _record_for(
    session: RecordingSession | MultitrackRecordingSession, duration: float
) -> None:
    """Wait on the recorder created by this call and close only that take."""
    if not math.isfinite(duration):
        raise ValueError("duration must be finite")
    if duration <= 0:
        raise ValueError("duration must be greater than 0")

    recorder: _RecorderLike | _MultitrackRecorderLike | None = None
    start_call: _Call | None = None
    closer = _LifecycleShield()
    cleanup = _Call()
    closing = False

    def start() -> None:
        nonlocal recorder, start_call
        session._start()
        recorder = session._recorder
        start_call = session._shield.current

    def close() -> None:
        # Another thread can stop the session and start a new recording
        # during the wait. Check identity inside the same guard as shutdown.
        if session._recorder is recorder:
            session._shutdown()

    def finish() -> None:
        nonlocal closing
        closing = True
        session._shield.finish(close, cleanup)

    try:
        session._shield.run(start, undo=session._stop)
        assert recorder is not None
        recorder.wait_for_capture_failure(duration)
        closer.run(finish)
    except BaseException as exc:
        # A signal can arrive as the start call returns. Until this exact
        # start is accepted, its shield is responsible for rollback.
        if start_call is None or not start_call.accepted:
            raise
        # Never retry a stop that ran or is still running after a second Ctrl-C.
        if closing or closer._abandoned is not None:
            raise
        try:
            closer.run(finish)
        except BaseException as cleanup_exc:
            _add_secondary_failure(
                exc,
                "Cleanup failure while recording for a fixed duration",
                cleanup_exc,
            )
        raise
    finally:
        # If two interrupts returned control to the main thread, its next
        # call can wait for this timer's helper without claiming the session.
        cleanup.interrupted = closer._abandoned is not None


def record_process(
    process: str | AudioProcess,
    output_path: str | Path | None = None,
    *,
    mute: bool | TapMuteBehavior = False,
    mono: bool = False,
    visible: bool = False,
    on_buffer: Callable[[AudioBuffer], None] | None = None,
    max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
    drift_compensation_quality: DriftCompensationQuality | None = None,
) -> RecordingSession:
    """
    Create a session for recording one app's audio.

    The session owns tap creation, recorder startup, shutdown, and tap cleanup.
    Pass ``max_pending_buffers`` to set the buffer limit for each queue.
    """
    return RecordingSession.from_process(
        process,
        output_path=output_path,
        mute=mute,
        mono=mono,
        visible=visible,
        on_buffer=on_buffer,
        max_pending_buffers=max_pending_buffers,
        drift_compensation_quality=drift_compensation_quality,
    )


def record_processes(
    processes: str | Sequence[str | AudioProcess],
    output_path: str | Path | None = None,
    *,
    mute: bool | TapMuteBehavior = False,
    mono: bool = False,
    visible: bool = False,
    on_buffer: Callable[[AudioBuffer], None] | None = None,
    max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
    drift_compensation_quality: DriftCompensationQuality | None = None,
) -> RecordingSession:
    """
    Create a session recording several apps mixed through one tap.

    See ``record_process`` for the option set.
    """
    return RecordingSession.from_processes(
        processes,
        output_path=output_path,
        mute=mute,
        mono=mono,
        visible=visible,
        on_buffer=on_buffer,
        max_pending_buffers=max_pending_buffers,
        drift_compensation_quality=drift_compensation_quality,
    )


def record_system_audio(
    output_path: str | Path | None = None,
    *,
    exclude: str | Sequence[str | AudioProcess] = (),
    mute: bool | TapMuteBehavior = False,
    mono: bool = False,
    visible: bool = False,
    on_buffer: Callable[[AudioBuffer], None] | None = None,
    max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
    drift_compensation_quality: DriftCompensationQuality | None = None,
) -> RecordingSession:
    """
    Create a session for recording a global process-output mix.

    The session owns tap creation, recorder startup, shutdown, and tap cleanup.
    Pass ``max_pending_buffers`` to set the buffer limit for each queue.
    """
    return RecordingSession.from_system_audio(
        output_path=output_path,
        exclude=exclude,
        mute=mute,
        mono=mono,
        visible=visible,
        on_buffer=on_buffer,
        max_pending_buffers=max_pending_buffers,
        drift_compensation_quality=drift_compensation_quality,
    )


def record_device(
    device: str | AudioDevice | AudioDeviceStream,
    output_path: str | Path | None = None,
    *,
    stream: int | None = None,
    include: str | Sequence[str | AudioProcess] = _ALL_DEVICE_APPS,
    exclude: str | Sequence[str | AudioProcess] = (),
    mute: bool | TapMuteBehavior = False,
    visible: bool = False,
    on_buffer: Callable[[AudioBuffer], None] | None = None,
    max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
    drift_compensation_quality: DriftCompensationQuality | None = None,
) -> RecordingSession:
    """
    Create a session recording audio routed to one output device stream.

    See ``RecordingSession.from_device`` for details.
    """
    return RecordingSession.from_device(
        device,
        output_path=output_path,
        stream=stream,
        include=include,
        exclude=exclude,
        mute=mute,
        visible=visible,
        on_buffer=on_buffer,
        max_pending_buffers=max_pending_buffers,
        drift_compensation_quality=drift_compensation_quality,
    )


def record_multitrack(
    processes: str | Sequence[str | AudioProcess],
    output_dir: str | Path | None = None,
    *,
    output_paths: str | Path | Sequence[str | Path | None] | None = None,
    microphone: bool | str | AudioDevice = False,
    mute: bool | TapMuteBehavior = False,
    mono: bool = False,
    on_track_buffer: Callable[[int, AudioBuffer], None] | None = None,
    max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
    drift_compensation_quality: DriftCompensationQuality | None = None,
) -> MultitrackRecordingSession:
    """
    Create a session recording apps on separate tracks with a shared clock.

    Optionally records an input device (microphone) alongside the apps.
    See ``MultitrackRecordingSession.from_processes`` for details.
    """
    return MultitrackRecordingSession.from_processes(
        processes,
        output_dir=output_dir,
        output_paths=output_paths,
        microphone=microphone,
        mute=mute,
        mono=mono,
        on_track_buffer=on_track_buffer,
        max_pending_buffers=max_pending_buffers,
        drift_compensation_quality=drift_compensation_quality,
    )


def record_bundle_ids(
    bundle_ids: str | Sequence[str],
    output_path: str | Path | None = None,
    *,
    restore: bool = True,
    mute: bool | TapMuteBehavior = False,
    mono: bool = False,
    visible: bool = False,
    on_buffer: Callable[[AudioBuffer], None] | None = None,
    max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
    drift_compensation_quality: DriftCompensationQuality | None = None,
) -> RecordingSession:
    """
    Create a session recording apps by bundle ID (macOS 26+).

    See ``RecordingSession.from_bundle_ids`` for details.
    """
    return RecordingSession.from_bundle_ids(
        bundle_ids,
        output_path=output_path,
        restore=restore,
        mute=mute,
        mono=mono,
        visible=visible,
        on_buffer=on_buffer,
        max_pending_buffers=max_pending_buffers,
        drift_compensation_quality=drift_compensation_quality,
    )


def record_tap(
    tap: int | AudioTap,
    output_path: str | Path | None = None,
    *,
    on_buffer: Callable[[AudioBuffer], None] | None = None,
    max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
    drift_compensation_quality: DriftCompensationQuality | None = None,
) -> RecordingSession:
    """
    Create a session for recording from an existing visible tap.

    The tap was created elsewhere, so the session will not destroy it when
    recording stops. If the tap's owner destroys it mid-capture, ``stop()``
    raises an error and keeps any recorded audio in a partial file.
    """
    return RecordingSession.from_tap(
        tap,
        output_path=output_path,
        on_buffer=on_buffer,
        max_pending_buffers=max_pending_buffers,
        drift_compensation_quality=drift_compensation_quality,
    )


__all__ = [
    "AmbiguousAudioProcessError",
    "AudioDeviceNotFoundError",
    "AudioProcessNotFoundError",
    "MultitrackRecordingSession",
    "RecordingSession",
    "record_bundle_ids",
    "record_device",
    "record_multitrack",
    "record_process",
    "record_processes",
    "record_system_audio",
    "record_tap",
]
