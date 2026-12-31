"""Format checks, drift watches, and retained native state for ``_CaptureCore``."""

from __future__ import annotations

import contextlib
import math
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace

from catap._capture_engine import (
    _TapCaptureSession,
    _TapStreamFormat,
    kAudioStreamPropertyVirtualFormat,
)
from catap._native_coreaudio import (
    NativeCoreAudioRecorder,
    NativeCoreAudioRecorderStats,
)
from catap._recording_support import _combine_errors
from catap.bindings._audiotoolbox import kAudioFormatLinearPCM
from catap.bindings.device import kAudioDevicePropertyNominalSampleRate
from catap.events import (
    AudioPropertyEvent,
    AudioPropertyWatch,
    kAudioHardwarePropertyTapList,
    kAudioObjectSystemObject,
    kAudioTapPropertyFormat,
)

_NATIVE_SLOT_FRAME_CAPACITY = 16_384

# Core Audio retains the IOProc and its client-data pointer until a matching
# AudioDeviceDestroyIOProcID succeeds. If teardown cannot confirm that boundary,
# retain both owners for process lifetime rather than letting ctypes free memory
# that Core Audio may still access.
_ABANDONED_NATIVE_CAPTURES: list[
    tuple[_TapCaptureSession, NativeCoreAudioRecorder]
] = []
_ABANDONED_NATIVE_CAPTURES_LOCK = threading.Lock()


class UnsupportedTapFormatError(ValueError):
    """Raised when a tap exposes an audio layout catap cannot safely record."""

    # Keep the public module name for tracebacks and pickling.
    __module__ = "catap.recorder"


def _packed_bytes_per_frame(stream_format: _TapStreamFormat) -> int:
    return stream_format.num_channels * (stream_format.bits_per_sample // 8)


def _native_recorder_stat_errors(
    stats: NativeCoreAudioRecorderStats,
    tracks: int,
    *,
    running: bool,
) -> list[RuntimeError]:
    """Turn native recorder counters into capture-failure errors."""
    errors: list[RuntimeError] = []
    unit = "audio buffer(s)" if tracks == 1 else "audio buffer group(s)"
    if stats.notification_error:
        errors.append(
            RuntimeError(
                "Native audio reader notification failed "
                f"(Mach error {stats.notification_error})."
            )
        )
    if stats.callback_failures:
        errors.append(
            RuntimeError(
                "Native Core Audio callback rejected "
                f"{stats.callback_failures} {unit}; last error "
                f"{stats.last_error_name} ({stats.last_error_status})."
            )
        )

    chunks, frames = stats.ring.dropped_chunks, stats.ring.dropped_frames
    if chunks:
        # A native drop skips a whole group but counts each buffer in it.
        # If stopping failed, the IOProc can still be updating the counters.
        if tracks > 1 and (running or chunks % tracks or frames % tracks):
            message = (
                "Native drop counters could not be split by track "
                f"({chunks} buffer(s), {frames} frame(s) across {tracks} tracks)."
            )
        else:
            scope = "" if tracks == 1 else " per track"
            consumer = "worker thread" if tracks == 1 else "worker threads"
            message = (
                f"Dropped {chunks // tracks} native {unit} "
                f"({frames // tracks} frame(s){scope}) before they reached "
                f"the {consumer}."
            )
        if stats.ring.oversized_chunks:
            message += (
                " "
                f"{stats.ring.oversized_chunks} buffer(s) exceeded the "
                "native ring slot capacity."
            )
        errors.append(RuntimeError(message))

    return errors


def _validate_tap_stream_format(stream_format: _TapStreamFormat) -> None:
    """Reject stream formats that would otherwise produce corrupt output."""
    if stream_format.format_id != kAudioFormatLinearPCM:
        raise UnsupportedTapFormatError(
            "Unsupported tap format: only linear PCM streams are currently "
            f"supported, got format id {stream_format.format_id}"
        )
    if not math.isfinite(stream_format.sample_rate) or stream_format.sample_rate <= 0:
        raise UnsupportedTapFormatError(
            f"Unsupported tap sample rate: {stream_format.sample_rate!r}"
        )
    if stream_format.num_channels <= 0:
        raise UnsupportedTapFormatError(
            f"Unsupported tap channel count: {stream_format.num_channels}"
        )
    if stream_format.bits_per_sample <= 0 or stream_format.bits_per_sample % 8:
        raise UnsupportedTapFormatError(
            f"Unsupported tap bit depth: {stream_format.bits_per_sample}"
        )
    if stream_format.is_big_endian:
        raise UnsupportedTapFormatError(
            "Unsupported tap byte order: big-endian PCM is not currently supported"
        )
    if not stream_format.is_packed:
        raise UnsupportedTapFormatError(
            "Unsupported tap format: non-packed PCM is not currently supported"
        )
    if stream_format.is_float and stream_format.bits_per_sample != 32:
        raise UnsupportedTapFormatError(
            "Unsupported floating-point tap format: only packed float32 is "
            "currently supported"
        )
    if not stream_format.is_float and not stream_format.is_signed_integer:
        raise UnsupportedTapFormatError(
            "Unsupported integer tap format: only signed integer PCM is "
            "currently supported"
        )
    if not stream_format.is_float and stream_format.bits_per_sample not in {
        16,
        24,
        32,
    }:
        raise UnsupportedTapFormatError(
            "Unsupported integer tap bit depth: only 16-, 24-, and 32-bit "
            "signed integer PCM is currently supported, got "
            f"{stream_format.bits_per_sample}-bit"
        )
    if not stream_format.is_interleaved:
        raise UnsupportedTapFormatError(
            "Unsupported tap layout: non-interleaved audio buffers are not "
            "currently supported"
        )

    expected_bytes_per_frame = _packed_bytes_per_frame(stream_format)
    bytes_per_frame = (
        stream_format.bytes_per_frame
        if stream_format.bytes_per_frame is not None
        else expected_bytes_per_frame
    )
    if bytes_per_frame != expected_bytes_per_frame:
        raise UnsupportedTapFormatError(
            "Unsupported tap format: expected packed interleaved "
            f"{expected_bytes_per_frame}-byte frames, got {bytes_per_frame}"
        )


def _stream_format_change(
    stream: str,
    expected: _TapStreamFormat,
    current: _TapStreamFormat,
    *,
    resampled: bool,
) -> str | None:
    """Compare every PCM field, allowing a resampled tap its own valid rate."""
    if current == expected:
        return None
    message = f"{stream} format changed during capture"
    if replace(current, sample_rate=expected.sample_rate) == expected:
        rate = current.sample_rate
        if resampled and math.isfinite(rate) and rate > 0:
            return None
        return f"{message} ({expected.sample_rate:g} Hz to {rate:g} Hz)"
    if current.num_channels != expected.num_channels:
        return f"{message} ({expected.num_channels} to {current.num_channels} channels)"
    return message


class _CompositeDriftWatch:
    """Own the tap and aggregate property watches for one capture."""

    def __init__(
        self,
        tap_ids: Sequence[int],
        callback: Callable[[AudioPropertyEvent], None],
        aggregate_id: int | None = None,
        stream_ids: Sequence[int] = (),
    ) -> None:
        properties = [(tap_id, kAudioTapPropertyFormat) for tap_id in tap_ids]
        properties.append((kAudioObjectSystemObject, kAudioHardwarePropertyTapList))
        if aggregate_id is not None:
            properties.append((aggregate_id, kAudioDevicePropertyNominalSampleRate))
            properties.extend(
                (stream_id, kAudioStreamPropertyVirtualFormat)
                for stream_id in stream_ids
            )
        self._watches: list[AudioPropertyWatch] = []
        try:
            for object_id, selector in properties:
                # An unsupported listener must not disable the others. stop()
                # checks the properties again even if registration failed.
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    self._watches.append(
                        AudioPropertyWatch(object_id, [selector], callback)
                    )
        except BaseException:
            with contextlib.suppress(BaseException):
                self.close()
            raise

    def close(self) -> None:
        """Close all watches, keeping any that fail so close() can retry them."""
        errors: list[BaseException] = []
        remaining: list[AudioPropertyWatch] = []
        for watch in self._watches:
            try:
                watch.close()
            except BaseException as exc:
                errors.append(exc)
                remaining.append(watch)
        self._watches = remaining
        if errors:
            raise _combine_errors("Failed to close capture drift watches", errors)
