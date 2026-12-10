"""Shared helpers for AudioRecorder and MultitrackAudioRecorder."""

from __future__ import annotations

import contextlib
import math
import threading
from collections.abc import Callable, Sequence

from catap._capture_engine import _TapCaptureSession, _TapStreamFormat
from catap._native_coreaudio import (
    NativeCoreAudioRecorder,
    NativeCoreAudioRecorderStats,
)
from catap._recording_support import _combine_errors
from catap.bindings._audiotoolbox import kAudioFormatLinearPCM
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


def _packed_bytes_per_frame(num_channels: int, bits_per_sample: int) -> int:
    return num_channels * (bits_per_sample // 8)


def _native_recorder_stat_errors(
    stats: NativeCoreAudioRecorderStats,
    *,
    rejected_unit: str,
    drop_destination: str,
) -> list[RuntimeError]:
    """Turn native recorder counters into capture-failure errors."""
    errors: list[RuntimeError] = []
    if stats.callback_failures:
        errors.append(
            RuntimeError(
                "Native CoreAudio callback rejected "
                f"{stats.callback_failures} {rejected_unit}; last error "
                f"{stats.last_error_name} ({stats.last_error_status})."
            )
        )

    if stats.ring.dropped_chunks:
        message = (
            "Dropped "
            f"{stats.ring.dropped_chunks} native audio buffer(s) "
            f"({stats.ring.dropped_frames} frame(s)) before they reached "
            f"{drop_destination}."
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

    bytes_per_frame = (
        stream_format.bytes_per_frame
        if stream_format.bytes_per_frame is not None
        else _packed_bytes_per_frame(
            stream_format.num_channels,
            stream_format.bits_per_sample,
        )
    )
    expected_bytes_per_frame = _packed_bytes_per_frame(
        stream_format.num_channels,
        stream_format.bits_per_sample,
    )
    if bytes_per_frame != expected_bytes_per_frame:
        raise UnsupportedTapFormatError(
            "Unsupported tap format: expected packed interleaved "
            f"{expected_bytes_per_frame}-byte frames, got {bytes_per_frame}"
        )


class _CompositeDriftWatch:
    """Pairs per-tap format watches and the tap-list watch for one capture."""

    def __init__(
        self,
        tap_ids: int | Sequence[int],
        callback: Callable[[AudioPropertyEvent], None],
    ) -> None:
        if isinstance(tap_ids, int):
            tap_ids = [tap_ids]
        self._watches: list[AudioPropertyWatch] = []
        try:
            for tap_id in tap_ids:
                self._watches.append(
                    AudioPropertyWatch(tap_id, [kAudioTapPropertyFormat], callback)
                )
            self._watches.append(
                AudioPropertyWatch(
                    kAudioObjectSystemObject,
                    [kAudioHardwarePropertyTapList],
                    callback,
                )
            )
        except BaseException:
            with contextlib.suppress(BaseException):
                self.close()
            raise

    def close(self) -> None:
        errors: list[BaseException] = []
        remaining = list(self._watches)
        for watch in list(remaining):
            try:
                watch.close()
            except BaseException as exc:
                errors.append(exc)
            else:
                remaining.remove(watch)
            finally:
                # Retain only children whose close did not complete. Publish
                # progress after every child so an interruption cannot make a
                # later retry revisit already-closed watches.
                self._watches = list(remaining)
        if errors:
            raise _combine_errors("Failed to close capture drift watches", errors)
