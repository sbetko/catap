"""Internal Core Audio capture-session management."""

from __future__ import annotations

import ctypes
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from Foundation import NSArray, NSDictionary, NSNumber  # ty: ignore[missing-module-member]

from catap._recording_support import _combine_errors
from catap.bindings._audiotoolbox import (
    AudioStreamBasicDescription,
    kAudioFormatFlagIsBigEndian,
    kAudioFormatFlagIsFloat,
    kAudioFormatFlagIsNonInterleaved,
    kAudioFormatFlagIsPacked,
    kAudioFormatFlagIsSignedInteger,
    kAudioFormatLinearPCM,
)
from catap.bindings._coreaudio import (
    _CoreAudio,
    _status_error,
    get_property_bytes,
    get_property_cfstring,
    get_property_object_ids,
    get_property_struct,
    kAudioHardwareBadObjectError,
    kAudioObjectPropertyElementMain,
    kAudioObjectPropertyScopeGlobal,
    kAudioObjectPropertyScopeInput,
)
from catap.bindings.device import (
    kAudioDevicePropertyNominalSampleRate,
    kAudioDevicePropertyStreams,
)
from catap.bindings.tap import (
    _raise_if_missing_tap,
    kAudioTapPropertyFormat,
    kAudioTapPropertyUID,
)
from catap.drift import (
    DriftCompensationQuality,
    _validate_drift_compensation_quality,
)

kAudioStreamPropertyVirtualFormat = int.from_bytes(b"sfmt", "big")

_AudioHardwareCreateAggregateDevice = _CoreAudio.AudioHardwareCreateAggregateDevice
_AudioHardwareCreateAggregateDevice.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint32),
]
_AudioHardwareCreateAggregateDevice.restype = ctypes.c_int32

_AudioHardwareDestroyAggregateDevice = _CoreAudio.AudioHardwareDestroyAggregateDevice
_AudioHardwareDestroyAggregateDevice.argtypes = [ctypes.c_uint32]
_AudioHardwareDestroyAggregateDevice.restype = ctypes.c_int32

_AudioDeviceCreateIOProcID = _CoreAudio.AudioDeviceCreateIOProcID
_AudioDeviceCreateIOProcID.argtypes = [
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
]
_AudioDeviceCreateIOProcID.restype = ctypes.c_int32

_AudioDeviceDestroyIOProcID = _CoreAudio.AudioDeviceDestroyIOProcID
_AudioDeviceDestroyIOProcID.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
_AudioDeviceDestroyIOProcID.restype = ctypes.c_int32

_AudioDeviceStart = _CoreAudio.AudioDeviceStart
_AudioDeviceStart.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
_AudioDeviceStart.restype = ctypes.c_int32

_AudioDeviceStop = _CoreAudio.AudioDeviceStop
_AudioDeviceStop.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
_AudioDeviceStop.restype = ctypes.c_int32


def _get_tap_uid(tap_id: int) -> str:
    """Return the UID string for a tap."""
    uid = get_property_cfstring(
        tap_id,
        kAudioTapPropertyUID,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain,
    )
    if uid is None:
        raise OSError(f"Tap {tap_id} reported an empty UID")
    return uid


def _get_tap_format(tap_id: int) -> AudioStreamBasicDescription:
    """Return the audio format for a tap."""
    result = get_property_struct(
        tap_id,
        kAudioTapPropertyFormat,
        AudioStreamBasicDescription,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain,
    )
    assert isinstance(result, AudioStreamBasicDescription)
    return result


def _create_aggregate_device(
    tap_uids: Sequence[str],
    name: str,
    *,
    input_device_uids: Sequence[str] = (),
    drift_compensation_quality: DriftCompensationQuality | None = None,
) -> int:
    """Create a private aggregate device over taps and optional input devices.

    Hardware input subdevices come before taps in the aggregate's input
    stream order, which is also the IOProc's buffer order. When an input
    device is present it becomes the aggregate's master clock and each tap
    is drift-compensated against it.
    """
    quality = _validate_drift_compensation_quality(drift_compensation_quality)
    agg_uid = f"io.github.catap.aggregate.{uuid.uuid4()}"

    tap_entries: list[Any] = []
    for tap_uid in tap_uids:
        tap_entry: dict[str, Any] = {
            "uid": tap_uid,
            "drift": NSNumber.numberWithBool_(True),
        }
        if quality is not None:
            tap_entry["drift quality"] = NSNumber.numberWithUnsignedInt_(int(quality))
        tap_entries.append(NSDictionary.dictionaryWithDictionary_(tap_entry))

    tap_list = NSArray.arrayWithArray_(tap_entries)

    description_entries: dict[str, Any] = {
        "name": name,
        "uid": agg_uid,
        "private": NSNumber.numberWithBool_(True),
        "taps": tap_list,
        "tapautostart": NSNumber.numberWithBool_(False),
    }
    if input_device_uids:
        description_entries["subdevices"] = NSArray.arrayWithArray_(
            [
                NSDictionary.dictionaryWithDictionary_({"uid": device_uid})
                for device_uid in input_device_uids
            ]
        )
        description_entries["master"] = input_device_uids[0]

    description = NSDictionary.dictionaryWithDictionary_(description_entries)

    cf_dict_ptr = description.__c_void_p__()
    device_id = ctypes.c_uint32(0)
    status = _AudioHardwareCreateAggregateDevice(cf_dict_ptr, ctypes.byref(device_id))
    if status != 0:
        raise OSError(f"Failed to create aggregate device: status {status}")

    return device_id.value


def _destroy_aggregate_device(device_id: int) -> None:
    """Destroy an aggregate device."""
    status = _AudioHardwareDestroyAggregateDevice(device_id)
    # Treat an already-destroyed aggregate as success.
    if status == kAudioHardwareBadObjectError:
        return
    if status != 0:
        raise _status_error(
            f"Failed to destroy aggregate device: status {status}",
            status,
        )


def _destroy_io_proc(device_id: int, io_proc_id: ctypes.c_void_p) -> None:
    """Destroy a Core Audio IOProc."""
    status = _AudioDeviceDestroyIOProcID(device_id, io_proc_id)
    # Treat an already-destroyed IOProc (or aggregate) as success.
    if status == kAudioHardwareBadObjectError:
        return
    if status != 0:
        raise _status_error(
            f"Failed to destroy IOProc: status {status}",
            status,
        )


def _stop_audio_device(device_id: int, io_proc_id: ctypes.c_void_p) -> None:
    """Stop a Core Audio device IOProc."""
    status = _AudioDeviceStop(device_id, io_proc_id)
    if status != 0:
        raise OSError(f"Failed to stop audio device: status {status}")


@dataclass(slots=True)
class _TapStreamFormat:
    """Tap stream metadata used to configure the worker pipeline."""

    sample_rate: float
    num_channels: int
    bits_per_sample: int
    is_float: bool
    bytes_per_frame: int | None = None
    is_interleaved: bool = True
    format_id: int = kAudioFormatLinearPCM
    is_big_endian: bool = False
    is_packed: bool = True
    is_signed_integer: bool = True


@dataclass(slots=True)
class _TapCaptureSession:
    """Live Core Audio objects needed for one active recorder session."""

    aggregate_device_id: int
    io_proc_id: ctypes.c_void_p
    io_proc_callback: object | None = None
    client_data: object | None = None
    started: bool = False
    io_proc_destroyed: bool = False
    aggregate_device_destroyed: bool = False


def _stream_format_from_asbd(
    asbd: AudioStreamBasicDescription,
) -> _TapStreamFormat:
    """Build tap stream metadata from a Core Audio stream description."""
    return _TapStreamFormat(
        sample_rate=asbd.mSampleRate,
        num_channels=asbd.mChannelsPerFrame,
        bits_per_sample=asbd.mBitsPerChannel,
        is_float=bool(asbd.mFormatFlags & kAudioFormatFlagIsFloat),
        bytes_per_frame=asbd.mBytesPerFrame,
        is_interleaved=not bool(asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved),
        format_id=asbd.mFormatID,
        is_big_endian=bool(asbd.mFormatFlags & kAudioFormatFlagIsBigEndian),
        is_packed=bool(asbd.mFormatFlags & kAudioFormatFlagIsPacked),
        is_signed_integer=bool(asbd.mFormatFlags & kAudioFormatFlagIsSignedInteger),
    )


class _TapCaptureEngine:
    """Owns the Core Audio object lifetimes behind a tap capture session."""

    def describe_tap_stream(
        self,
        tap_id: int,
    ) -> _TapStreamFormat:
        """Return the tap format reported by Core Audio."""
        try:
            asbd = _get_tap_format(tap_id)
        except OSError as exc:
            _raise_if_missing_tap(tap_id, exc)
            raise OSError(
                f"Failed to read audio format for tap {tap_id}: {exc}"
            ) from exc

        return _stream_format_from_asbd(asbd)

    def resolve_tap_uid(self, tap_id: int) -> str:
        """Return a tap's UID, translating stale-tap errors."""
        try:
            return _get_tap_uid(tap_id)
        except OSError as exc:
            _raise_if_missing_tap(tap_id, exc)
            raise

    def create_aggregate_for_taps(
        self,
        tap_ids: Sequence[int],
        *,
        input_device_uids: Sequence[str] = (),
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> int:
        """Create the private aggregate device for a capture of these taps."""
        tap_uids = [self.resolve_tap_uid(tap_id) for tap_id in tap_ids]
        return _create_aggregate_device(
            tap_uids,
            "catap Recording Device",
            input_device_uids=input_device_uids,
            drift_compensation_quality=drift_compensation_quality,
        )

    def destroy_aggregate_device(self, device_id: int) -> None:
        """Destroy an aggregate device created by this engine."""
        _destroy_aggregate_device(device_id)

    def aggregate_input_stream_ids(self, device_id: int) -> list[int]:
        """Return the aggregate's input stream objects in IOProc buffer order."""
        return get_property_object_ids(
            device_id,
            kAudioDevicePropertyStreams,
            scope=kAudioObjectPropertyScopeInput,
        )

    def describe_aggregate_input_streams(
        self,
        device_id: int,
    ) -> list[_TapStreamFormat]:
        """Describe an aggregate's input streams in IOProc buffer order.

        The virtual format of each input stream is exactly the layout the
        IOProc receives for the matching buffer of the input
        AudioBufferList.
        """
        formats: list[_TapStreamFormat] = []
        for stream_id in self.aggregate_input_stream_ids(device_id):
            asbd = get_property_struct(
                stream_id,
                kAudioStreamPropertyVirtualFormat,
                AudioStreamBasicDescription,
            )
            assert isinstance(asbd, AudioStreamBasicDescription)
            formats.append(_stream_format_from_asbd(asbd))
        return formats

    def describe_aggregate_sample_rate(self, device_id: int) -> float:
        """Return the rate at which an aggregate delivers frames to its IOProc.

        Every input stream of an aggregate runs on the aggregate's clock, and
        drift-compensated taps are resampled onto it. A tap stream's virtual
        format can still report the tap's own rate: with a 44.1 kHz
        microphone as the clock, a 48 kHz tap's stream reports 48 kHz while
        its frames arrive at 44.1 kHz. Use this rate, not each stream's, to
        timestamp every track.
        """
        data = get_property_bytes(device_id, kAudioDevicePropertyNominalSampleRate)
        rate = ctypes.c_double.from_buffer_copy(data).value
        if not math.isfinite(rate) or rate <= 0:
            raise OSError(f"Aggregate device reported sample rate {rate}")
        return rate

    def attach_io_proc(
        self,
        aggregate_device_id: int,
        callback: object,
        client_data: object | None = None,
    ) -> _TapCaptureSession:
        """Register an IOProc on an aggregate device the caller already owns.

        On success, the returned session takes ownership of both the IOProc
        and the aggregate device. On failure, the caller still owns the
        aggregate and must destroy it.
        """
        # Built before Core Audio registers the IOProc, so that no allocation
        # can fail while this method holds the only copy of the IOProc's ID.
        session = _TapCaptureSession(
            aggregate_device_id=aggregate_device_id,
            io_proc_id=ctypes.c_void_p(),
            io_proc_callback=callback,
            client_data=client_data,
        )
        status = _AudioDeviceCreateIOProcID(
            aggregate_device_id,
            callback,
            client_data,
            ctypes.byref(session.io_proc_id),
        )
        if status != 0:
            raise OSError(f"Failed to create IOProc: status {status}")
        return session

    def start(self, session: _TapCaptureSession) -> None:
        """Start the device associated with an open capture session."""
        status = _AudioDeviceStart(session.aggregate_device_id, session.io_proc_id)
        if status != 0:
            raise OSError(f"Failed to start audio device: status {status}")
        session.started = True

    def stop(self, session: _TapCaptureSession) -> None:
        """Stop a running capture session."""
        if not session.started:
            return
        _stop_audio_device(session.aggregate_device_id, session.io_proc_id)
        session.started = False

    def close(self, session: _TapCaptureSession) -> None:
        """Destroy the IOProc and aggregate device for a capture session."""
        cleanup_errors: list[BaseException] = []

        try:
            self.stop(session)
        except BaseException as exc:
            cleanup_errors.append(exc)

        if not session.io_proc_destroyed:
            try:
                _destroy_io_proc(session.aggregate_device_id, session.io_proc_id)
            except BaseException as exc:
                cleanup_errors.append(exc)
            else:
                session.io_proc_destroyed = True
                session.started = False

        if not session.aggregate_device_destroyed:
            try:
                _destroy_aggregate_device(session.aggregate_device_id)
            except BaseException as exc:
                cleanup_errors.append(exc)
            else:
                session.aggregate_device_destroyed = True

        if cleanup_errors:
            raise _combine_errors(
                "Failed to close tap capture session",
                cleanup_errors,
            )
