"""Test doubles shared by the recorder tests."""

from __future__ import annotations

import ctypes
import signal
import threading
import time
from collections.abc import Sequence
from functools import partial
from types import FrameType

import pytest

import catap._capture_engine as capture_engine
from catap._capture_engine import (
    _TapCaptureEngine,
    _TapCaptureSession,
    _TapStreamFormat,
)
from catap._native_coreaudio import NativeAudioChunk
from catap._recording_worker import _AudioWorker
from catap._shield import _LifecycleShield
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
        # The aggregate device's sample rate, when a test needs it to
        # differ from the tap's.
        self.aggregate_sample_rate: float | None = None

    def describe_tap_stream(self, tap_id: int) -> _TapStreamFormat:
        del tap_id
        return self.stream_format

    def create_aggregate_for_taps(
        self,
        tap_ids: Sequence[int],
        *,
        input_device_uids: Sequence[str] = (),
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> int:
        del tap_ids, input_device_uids, drift_compensation_quality
        return 55

    def destroy_aggregate_device(self, device_id: int) -> None:
        del device_id

    def aggregate_input_stream_ids(self, device_id: int) -> list[int]:
        del device_id
        return list(range(100, 100 + self.track_count))

    def describe_aggregate_input_streams(
        self,
        device_id: int,
    ) -> list[_TapStreamFormat]:
        del device_id
        return [self.stream_format] * self.track_count

    def describe_aggregate_sample_rate(self, device_id: int) -> float:
        del device_id
        if self.aggregate_sample_rate is not None:
            return self.aggregate_sample_rate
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

    def start(self, session: _TapCaptureSession) -> None:
        session.started = True

    def stop(self, session: _TapCaptureSession) -> None:
        session.started = False

    def close(self, session: _TapCaptureSession) -> None:
        session.started = False
        session.io_proc_destroyed = True
        session.aggregate_device_destroyed = True


def enqueue_audio(
    worker: _AudioWorker,
    data: bytes,
    num_frames: int,
    input_sample_time: float | None = None,
) -> bool:
    """Feed ``worker`` a buffer the way ``_CaptureCore`` does for a track.

    Returns False when the worker's queue was full and the buffer was dropped.
    """
    if not worker.try_reserve_audio_slot():
        return False
    worker.enqueue_reserved(
        NativeAudioChunk(data, num_frames, input_sample_time, worker.track_index)
    )
    return True


class CoreAudioTeardown:
    """Makes a fake engine stop and close with ``_TapCaptureEngine``'s own code.

    That code then calls this object in place of Core Audio: stopping the
    device returns ``stop_status``, destroying the IOProc returns
    ``destroy_io_proc_status``, destroying the aggregate succeeds, and
    ``calls`` lists the calls in order. Use it for a teardown that fails
    partway, which ``FakeCaptureEngine`` cannot do.
    """

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, engine: FakeCaptureEngine
    ) -> None:
        self.stop_status = 0
        self.destroy_io_proc_status = 0
        self.calls: list[str] = []
        monkeypatch.setattr(capture_engine, "_AudioDeviceStop", self._stop_device)
        monkeypatch.setattr(
            capture_engine, "_AudioDeviceDestroyIOProcID", self._destroy_io_proc
        )
        monkeypatch.setattr(
            capture_engine,
            "_AudioHardwareDestroyAggregateDevice",
            self._destroy_aggregate_device,
        )
        monkeypatch.setattr(engine, "stop", partial(_TapCaptureEngine.stop, engine))
        monkeypatch.setattr(engine, "close", partial(_TapCaptureEngine.close, engine))

    def _stop_device(self, device_id: int, io_proc_id: object) -> int:
        del device_id, io_proc_id
        self.calls.append("stop")
        return self.stop_status

    def _destroy_io_proc(self, device_id: int, io_proc_id: object) -> int:
        del device_id, io_proc_id
        self.calls.append("destroy IOProc")
        return self.destroy_io_proc_status

    def _destroy_aggregate_device(self, device_id: int) -> int:
        del device_id
        self.calls.append("destroy aggregate")
        return 0


class CtrlC:
    """Sends SIGINT to the main thread while it is inside the shield.

    Install it as the SIGINT handler (see the ``ctrl_c`` fixture). It raises
    ``exception`` only under ``_LifecycleShield.run``, because a
    KeyboardInterrupt raised anywhere else would end the pytest session.
    """

    def __init__(self) -> None:
        self.raised = 0
        self.exception: type[BaseException] = KeyboardInterrupt

    def __call__(self, signum: int, frame: FrameType | None) -> None:
        del signum
        while frame is not None and frame.f_code is not _LifecycleShield.run.__code__:
            frame = frame.f_back
        if frame is not None:
            self.raised += 1
            raise self.exception

    def send(self, timeout: float = 5.0) -> None:
        """Send SIGINT to the main thread and wait until the handler raises."""
        raised = self.raised
        main_thread = threading.main_thread().ident
        assert main_thread is not None
        deadline = time.monotonic() + timeout
        while self.raised == raised:
            assert time.monotonic() < deadline, "the main thread ignored SIGINT"
            # A signal that arrives just before the main thread blocks in
            # Lock.acquire() doesn't wake it, so send another after a while.
            signal.pthread_kill(main_thread, signal.SIGINT)
            resend = time.monotonic() + 0.05
            while self.raised == raised and time.monotonic() < resend:
                time.sleep(0.001)
        # Give the main thread a moment to unwind if the exception escaped the
        # shield, before this worker continues.
        time.sleep(0.02)
