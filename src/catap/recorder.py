"""Audio recording from Core Audio taps."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from catap._capture_core import _CaptureCore, _CapturePolicy
from catap._capture_support import (
    UnsupportedTapFormatError as UnsupportedTapFormatError,
)
from catap._recording_support import (
    _DEFAULT_MAX_PENDING_BUFFERS,
    _close_on_exit,
    _validate_max_pending_buffers,
    _validate_recording_target,
)
from catap._shield import _LifecycleShield
from catap.audio_buffer import AudioBuffer, AudioStreamFormat
from catap.drift import (
    DriftCompensationQuality,
    _validate_drift_compensation_quality,
)

_POLICY = _CapturePolicy(
    stop_in_callback_error=(
        "Cannot call AudioRecorder.stop() from an on_buffer callback; signal "
        "the owning thread with threading.Event and call stop() there instead"
    ),
    # Single-track output has only one file to rename, so transactional
    # backup and rollback aren't needed.
    transactional_publish=False,
    # A single-tap aggregate reports the tap's own layout and rate (measured
    # on macOS 27 at 48 and 44.1 kHz for global, mixdown, and device-stream
    # taps), and stop() already re-checks the tap format against start().
    verify_aggregate_layout=False,
)


class AudioRecorder:
    """Record audio from a Core Audio tap.

    This recorder reads the tap through a private aggregate device and can
    write WAV output, call an ``on_buffer`` callback, or do both.

    Usage:
        import time

        from catap import TapDescription, create_process_tap, destroy_process_tap

        tap_desc = TapDescription.stereo_mixdown_of_processes([process_id])
        tap_id = create_process_tap(tap_desc)
        recorder = AudioRecorder(tap_id, "output.wav")
        try:
            with recorder:
                time.sleep(5)
        finally:
            if not recorder.needs_cleanup:
                destroy_process_tap(tap_id)

    The ``with`` block calls ``start()`` on entry and ``close()`` on exit. If
    the block raises and ``close()`` raises an ``Exception``, the block's
    exception propagates with the cleanup error attached as a note, so check
    ``needs_cleanup`` afterwards either way.

    If ``needs_cleanup`` is still true after ``stop()`` or ``close()``, the
    recorder still holds resources it could not safely release (such as a Core
    Audio object or the drain thread). Call ``close()`` again to retry
    cleanup, and destroy the tap only once cleanup succeeds: a tap with
    mute enabled keeps its process muted for as long as the tap exists. The
    higher-level ``RecordingSession`` implements this retry contract
    automatically.
    """

    def __init__(
        self,
        tap_id: int,
        output_path: str | Path | None = None,
        on_buffer: Callable[[AudioBuffer], None] | None = None,
        *,
        max_pending_buffers: int = _DEFAULT_MAX_PENDING_BUFFERS,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> None:
        """Initialize the recorder.

        Args:
            tap_id: AudioObjectID of the tap to record from
            output_path: Path to write the WAV file, or None for streaming mode
            on_buffer: Optional callback invoked with an ``AudioBuffer`` for
                each captured buffer. The bytes are safe to retain.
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
        on_track_buffer: Callable[[int, AudioBuffer], None] | None = None
        if on_buffer is not None:

            def on_track_buffer(track_index: int, buffer: AudioBuffer) -> None:
                del track_index
                on_buffer(buffer)

        self._core = _CaptureCore(
            tap_ids=[tap_id],
            output_paths=[_validate_recording_target(output_path, on_buffer)],
            on_track_buffer=on_track_buffer,
            input_device_uid=None,
            input_stream_count=0,
            drift_compensation_quality=_validate_drift_compensation_quality(
                drift_compensation_quality
            ),
            max_pending_buffers=_validate_max_pending_buffers(max_pending_buffers),
            policy=_POLICY,
        )

    # The settings below are kept in the core, which reads them at each
    # start(), so a value assigned between two recordings applies to the next.

    @property
    def tap_id(self) -> int:
        """AudioObjectID of the tap to record from."""
        return self._core.tap_ids[0]

    @tap_id.setter
    def tap_id(self, tap_id: int) -> None:
        self._core.tap_ids = [tap_id]

    @property
    def output_path(self) -> Path | None:
        """Path of the WAV file to write, or None in streaming mode."""
        return self._core.output_paths[0]

    @output_path.setter
    def output_path(self, output_path: Path | None) -> None:
        self._core.output_paths = [output_path]

    @property
    def drift_compensation_quality(self) -> DriftCompensationQuality | None:
        """Aggregate-device resampling quality. ``None`` is Core Audio's default."""
        return self._core.drift_compensation_quality

    @drift_compensation_quality.setter
    def drift_compensation_quality(
        self, drift_compensation_quality: DriftCompensationQuality | None
    ) -> None:
        self._core.drift_compensation_quality = drift_compensation_quality

    def start(self) -> None:
        """Start recording audio.

        Raises:
            OSError: If recording cannot be started
            RuntimeError: If already recording
        """
        self._core.start()

    def _start_in_session(self, shield: _LifecycleShield) -> None:
        self._core._outer_shield = shield
        self.start()

    def stop(self) -> None:
        """Stop recording and finalize any WAV output.

        Queued audio is still delivered to ``on_buffer`` during shutdown, and
        the in-flight callback is waited on, so a callback that never returns
        blocks this method indefinitely.

        If this method raises while ``needs_cleanup`` is still true, call it
        again to retry the failed cleanup.

        If the capture failed and recorded audio, or if the recording cannot
        be saved to ``output_path``, the partial file is kept beside
        ``output_path`` and the error gives its path.

        Raises:
            OSError: If the capture or Core Audio cleanup failed, or the
                recording cannot be moved to ``output_path``
            RuntimeError: If not recording, or the capture failed
        """
        self._core.stop()

    @property
    def is_recording(self) -> bool:
        """True if currently recording."""
        return self._core.is_recording

    @property
    def needs_cleanup(self) -> bool:
        """True when the recorder still holds resources from a failed cleanup.

        A failed ``start()``, ``stop()``, or ``close()`` can leave behind a
        Core Audio object or the drain thread. Call ``stop()`` or ``close()``
        again to retry. ``start()`` is refused until then.
        False while recording (use ``is_recording`` for capture state).
        """
        return self._core.needs_cleanup

    @property
    def capture_failed(self) -> bool:
        """True once a live or background capture failure was detected.

        The signal is sticky through shutdown and resets when a new recording
        start claims the idle recorder lifecycle. ``stop()`` remains the
        authoritative final validation and detailed error report.
        """
        return self._core.capture_failed

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        """Wait until an asynchronous capture failure is detected.

        A wait begun before the first start observes that capture. Return
        False on timeout or when the capture ends without a failure signal.
        A waiting thread never observes a later recording on this recorder.

        This method only waits for the passive failure signal. It never stops
        or cleans up the recorder. The owning thread must still call
        :meth:`stop`, which reports the detailed failure and where any
        recorded audio was kept.
        """
        return self._core.wait_for_capture_failure(timeout)

    @property
    def captured_only_silence(self) -> bool:
        """True while no nonzero audio sample has been captured.

        macOS delivers zeroed tap audio when the recording process lacks
        System Audio Recording permission, so a completed capture that reports
        only silence while audio was playing usually means the app hosting this
        process was never granted that permission.
        """
        return self._core.captured_only_silence

    @property
    def sample_time_discontinuities(self) -> int:
        """Input sample time jumps of at least one frame, including resets."""
        return self._core.sample_time_discontinuities

    @property
    def frames_recorded(self) -> int:
        """Frames accepted by the WAV writer, or by the callback worker if streaming."""
        return self._core.frames_recorded

    @property
    def duration_seconds(self) -> float:
        """Duration of recorded audio in seconds."""
        return self._core.duration_seconds

    @property
    def stream_format(self) -> AudioStreamFormat | None:
        """Native callback stream format, once start() has read it from the device."""
        formats = self._core.stream_formats
        return formats[0] if formats else None

    @property
    def max_pending_buffers(self) -> int:
        """Buffer limit per queue, including work in progress."""
        return self._core.max_pending_buffers

    def close(self) -> None:
        """Stop if needed and release resources.

        Repeated calls are safe. An overlapping start, stop or close can
        raise RuntimeError.
        """
        self._core.close()

    def __enter__(self) -> AudioRecorder:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: BaseException | None, tb: object) -> None:
        _close_on_exit(self.close, exc, "Cleanup failure while exiting recorder")
