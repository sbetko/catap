"""The public multitrack recorder."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from catap._capture_core import (
    _CaptureCore,
    _CapturePolicy,
    _validate_distinct_output_paths,
)
from catap._native_coreaudio import CATAP_MAX_BUFFERS
from catap._recording_support import (
    _DEFAULT_MAX_PENDING_BUFFERS,
    _close_on_exit,
    _validate_max_pending_buffers,
)
from catap.audio_buffer import AudioBuffer, AudioStreamFormat
from catap.bindings.tap_description import _as_sequence
from catap.drift import (
    DriftCompensationQuality,
    _validate_drift_compensation_quality,
)

_POLICY = _CapturePolicy(
    stop_in_callback_error=(
        "Cannot call stop() from an on_track_buffer callback; signal the "
        "owning thread with threading.Event and call stop() there instead"
    ),
    transactional_publish=True,
    verify_aggregate_layout=True,
)


class MultitrackAudioRecorder:
    """Record several Core Audio taps (plus an optional input device) as
    sample-synchronized tracks.

    This recorder reads all tracks through a single private aggregate device
    so they share a clock. It can write a WAV file per track, pass buffers to
    an ``on_track_buffer`` callback, or both. If capture fails on any track,
    recorded audio stays in partial files.
    """

    def __init__(
        self,
        tap_ids: Sequence[int],
        output_paths: str | Path | Sequence[str | Path | None],
        *,
        on_track_buffer: Callable[[int, AudioBuffer], None] | None = None,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        input_device_uid: str | None = None,
        input_stream_count: int = 0,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> None:
        """Initialize the recorder.

        Args:
            tap_ids: AudioObjectIDs of the taps to record
            output_paths: One WAV path (or None) per track, in track order:
                the input device's streams first when present, then taps. A
                single string or path sets the output for a one-track capture
            on_track_buffer: Optional callback receiving
                ``(track_index, AudioBuffer)`` for every captured buffer.
                Each track has its own worker thread, so callbacks for
                different tracks can run concurrently; callers sharing state
                must synchronize it. If one invocation raises, the capture
                fails and no further callbacks begin, though invocations
                already in flight can finish. Required for any track whose
                output path is None
            max_pending_buffers: Limit per WAV or callback queue, including the
                buffer in progress. If a queue fills, that group is skipped for
                all WAVs or all callbacks, and ``stop()`` reports the failure.
            input_device_uid: Optional hardware input device (for example a
                microphone) captured as extra tracks alongside the taps
            input_stream_count: Number of input streams the input device
                contributes; required when ``input_device_uid`` is set
            drift_compensation_quality: Optional aggregate-device resampling
                quality applied to every tap. ``None`` preserves Core Audio's
                default.
        """
        if not tap_ids:
            raise ValueError("At least one tap is required")
        if (input_device_uid is None) != (input_stream_count == 0):
            raise ValueError(
                "input_device_uid and input_stream_count must be provided together"
            )
        if input_stream_count < 0:
            raise ValueError("input_stream_count must not be negative")

        track_count = input_stream_count + len(tap_ids)
        if track_count > CATAP_MAX_BUFFERS:
            raise ValueError(
                f"Multitrack capture supports up to {CATAP_MAX_BUFFERS} "
                f"tracks, got {track_count}"
            )
        if isinstance(output_paths, Path):
            output_paths = [output_paths]
        else:
            output_paths = _as_sequence(output_paths)
        if len(output_paths) != track_count:
            raise ValueError(
                f"Expected {track_count} output paths (input streams first, "
                f"then taps), got {len(output_paths)}"
            )

        normalized_paths = [Path(path) if path else None for path in output_paths]
        _validate_distinct_output_paths(normalized_paths)
        if on_track_buffer is None:
            missing = [
                index for index, path in enumerate(normalized_paths) if path is None
            ]
            if missing:
                raise ValueError(
                    "Every track needs an output path unless on_track_buffer "
                    f"is set; track(s) {missing} have neither"
                )

        self._core = _CaptureCore(
            tap_ids=list(tap_ids),
            output_paths=normalized_paths,
            on_track_buffer=on_track_buffer,
            input_device_uid=input_device_uid,
            input_stream_count=input_stream_count,
            drift_compensation_quality=_validate_drift_compensation_quality(
                drift_compensation_quality
            ),
            max_pending_buffers=_validate_max_pending_buffers(max_pending_buffers),
            policy=_POLICY,
        )

    # Stored on _core and read on each start() so changes between
    # recordings apply to the next (track_count stays fixed after __init__).

    @property
    def tap_ids(self) -> list[int]:
        """AudioObjectIDs of the taps to record."""
        return self._core.tap_ids

    @tap_ids.setter
    def tap_ids(self, tap_ids: list[int]) -> None:
        self._core.tap_ids = tap_ids

    @property
    def output_paths(self) -> list[Path | None]:
        """One WAV path (or None) per track, in track order."""
        return self._core.output_paths

    @output_paths.setter
    def output_paths(self, output_paths: list[Path | None]) -> None:
        self._core.output_paths = output_paths

    @property
    def input_device_uid(self) -> str | None:
        """UID of the hardware input device recorded alongside the taps."""
        return self._core.input_device_uid

    @input_device_uid.setter
    def input_device_uid(self, input_device_uid: str | None) -> None:
        self._core.input_device_uid = input_device_uid

    @property
    def input_stream_count(self) -> int:
        """Number of input streams the input device contributes."""
        return self._core.input_stream_count

    @input_stream_count.setter
    def input_stream_count(self, input_stream_count: int) -> None:
        self._core.input_stream_count = input_stream_count

    @property
    def drift_compensation_quality(self) -> DriftCompensationQuality | None:
        """Aggregate-device resampling quality applied to every tap."""
        return self._core.drift_compensation_quality

    @drift_compensation_quality.setter
    def drift_compensation_quality(
        self, drift_compensation_quality: DriftCompensationQuality | None
    ) -> None:
        self._core.drift_compensation_quality = drift_compensation_quality

    @property
    def track_count(self) -> int:
        """Number of tracks this recorder captures."""
        return self._core.track_count

    def start(self) -> None:
        """Start the multitrack capture.

        Raises:
            OSError: If Core Audio objects cannot be created or started
            RuntimeError: If already recording or cleanup is pending
            ValueError: If two output paths resolve to the same file
            UnsupportedTapFormatError: If any track's stream format is not
                a supported PCM layout
        """
        self._core.start()

    def _undo_start(self) -> None:
        """Stop a capture after an interrupted start(), discarding output."""
        self._core.undo_start()

    def stop(self) -> None:
        """Stop the capture, finalizing every track's output together.

        Any capture failure (a dropped buffer group, a change to the aggregate
        clock rate or PCM layout, a native callback rejection, or a worker
        thread error) fails every track.
        Each track's recorded audio is kept in a partial file beside its output
        path, and the error lists those paths. A track with no recorded audio
        leaves no file.

        If closing the capture session (destroying the IOProc or aggregate
        device) fails after the capture ends, the tracks are still saved.
        This method raises with ``needs_cleanup`` still true; call it again
        to retry cleanup.

        If saving fails, the recorder tries to return each recording to its
        partial path and restore previous outputs. The error distinguishes
        identified recordings, backups and unverified paths. Keep the files
        in place and retry if ``needs_cleanup`` is true. Even a completed
        rollback raises the original error with updated locations.

        If the tracks were saved and only backup cleanup failed, retrying
        removes verified backups and leaves the saved recordings in place.

        Raises:
            OSError: If the capture or Core Audio cleanup failed, or a track
                cannot be moved to its output path
            RuntimeError: If not recording, or the capture failed
        """
        self._core.stop()

    @property
    def is_recording(self) -> bool:
        """True if currently recording."""
        return self._core.is_recording

    @property
    def needs_cleanup(self) -> bool:
        """True when a failed cleanup still owns retryable resources."""
        return self._core.needs_cleanup

    @property
    def capture_failed(self) -> bool:
        """True once a live or background capture failure was detected."""
        return self._core.capture_failed

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        """Wait for failure without stopping or cleaning up any capture state."""
        return self._core.wait_for_capture_failure(timeout)

    @property
    def sample_time_discontinuities(self) -> int:
        """Sample time jumps of at least one frame on the shared input clock."""
        return self._core.sample_time_discontinuities

    @property
    def frames_recorded(self) -> int:
        """Frames accepted by the first WAV writer, or first callback if streaming."""
        return self._core.frames_recorded

    @property
    def duration_seconds(self) -> float:
        """Duration of recorded audio in seconds."""
        return self._core.duration_seconds

    @property
    def stream_formats(self) -> list[AudioStreamFormat]:
        """Per-track stream formats, once the capture has started."""
        return self._core.stream_formats

    @property
    def captured_only_silence(self) -> bool:
        """True while no track has produced a nonzero audio sample."""
        return self._core.captured_only_silence

    @property
    def track_captured_only_silence(self) -> tuple[bool, ...]:
        """Per-track silence flags, in track order.

        A silent tap track alongside a live microphone track usually means
        System Audio Recording permission is missing while Microphone
        permission is granted.
        """
        return self._core.track_captured_only_silence

    @property
    def max_pending_buffers(self) -> int:
        """Buffer limit per WAV or callback queue, including work in progress."""
        return self._core.max_pending_buffers

    def close(self) -> None:
        """Stop if needed and release resources. Idempotent."""
        self._core.close()

    def __enter__(self) -> MultitrackAudioRecorder:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: BaseException | None, tb: object) -> None:
        _close_on_exit(self.close, exc, "Cleanup failure while exiting recorder")
