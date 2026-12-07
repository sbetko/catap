"""Test doubles shared by the recorder tests."""

from __future__ import annotations

import ctypes
from collections.abc import Sequence

from catap._capture_engine import (
    _TapCaptureEngine,
    _TapCaptureSession,
    _TapStreamFormat,
)
from catap.drift import DriftCompensationQuality


class FakeCaptureEngine(_TapCaptureEngine):
    """Capture engine stub where every step succeeds without calling Core Audio.

    Subclasses ``_TapCaptureEngine`` so the type checker catches signature
    drift in overrides.
    """

    def __init__(
        self,
        stream_format: _TapStreamFormat | None = None,
        *,
        track_count: int = 1,
    ) -> None:
        super().__init__()
        self.stream_format = stream_format or _TapStreamFormat(
            48_000.0,
            2,
            32,
            True,
            bytes_per_frame=8,
            is_signed_integer=False,
        )
        self.track_count = track_count

    def describe_tap_stream(self, tap_id: int) -> _TapStreamFormat:
        del tap_id
        return self.stream_format

    def create_aggregate_for_taps(
        self,
        tap_ids: Sequence[int],
        *,
        input_device_uids: Sequence[str] = (),
        drift_compensation_quality: DriftCompensationQuality | None = None,
        out: ctypes.c_uint32 | None = None,
    ) -> int:
        del tap_ids, input_device_uids, drift_compensation_quality
        if out is not None:
            out.value = 55
        return 55

    def destroy_aggregate_device(self, device_id: int) -> None:
        del device_id

    def describe_aggregate_input_streams(
        self,
        device_id: int,
    ) -> list[_TapStreamFormat]:
        del device_id
        return [self.stream_format] * self.track_count

    def describe_aggregate_sample_rate(self, device_id: int) -> float:
        del device_id
        return self.stream_format.sample_rate

    def attach_io_proc(
        self,
        aggregate_device_id: int,
        callback: object,
        client_data: object | None = None,
    ) -> _TapCaptureSession:
        return _TapCaptureSession(
            aggregate_device_id,
            ctypes.c_void_p(77),
            io_proc_callback=callback,
            client_data=client_data,
        )

    def open_tap_capture(
        self,
        tap_id: int,
        callback: object,
        client_data: object | None = None,
        *,
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> _TapCaptureSession:
        del tap_id, drift_compensation_quality
        return self.attach_io_proc(55, callback, client_data)

    def start(self, session: _TapCaptureSession) -> None:
        session.started = True

    def stop(self, session: _TapCaptureSession) -> None:
        session.started = False

    def close(self, session: _TapCaptureSession) -> None:
        session.started = False
        session.io_proc_destroyed = True
        session.aggregate_device_destroyed = True
