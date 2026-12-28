"""What a user of AudioRecorder can observe.

These tests call only AudioRecorder's public API. Core Audio is replaced at
two points, both in the ``simulate`` fixture: the capture engine, and the
property watch that reports tap changes. Audio enters the recorder the way it
does in production, through the IOProc the recorder hands to the engine.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import inspect
import os
import re
import resource
import stat
import struct
import threading
import time
import wave
from collections.abc import Callable, Generator, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import catap._capture_support as capture_support_module
from _coreaudio_structs import (
    AudioBuffer as CoreAudioBuffer,
    AudioTimeStamp,
    kAudioTimeStampSampleTimeValid,
)
from _fakes import CtrlC, FakeCaptureEngine
from catap import (
    AudioBuffer,
    AudioRecorder,
    AudioStreamFormat,
    AudioTapNotFoundError,
    DriftCompensationQuality,
    UnsupportedTapFormatError,
)
from catap._capture_engine import _TapCaptureSession, _TapStreamFormat
from catap.events import (
    AudioPropertyEvent,
    kAudioHardwarePropertyTapList,
    kAudioTapPropertyFormat,
)

_TAP_ID = 123

# The signature Core Audio gives an AudioDeviceIOProc.
_IOProc = ctypes.CFUNCTYPE(
    ctypes.c_int32,
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
)


class _AudioBufferList(ctypes.Structure):
    _fields_ = [
        ("mNumberBuffers", ctypes.c_uint32),
        ("mBuffers", CoreAudioBuffer * 1),
    ]


class _PropertyWatch:
    """Stands in for AudioPropertyWatch and registers nothing with Core Audio."""

    def __init__(
        self,
        tap: _SimulatedTap,
        object_id: int,
        selectors: Sequence[int],
        callback: Callable[[AudioPropertyEvent], None],
    ) -> None:
        if tap.watch_error is not None:
            raise tap.watch_error
        self.object_id = object_id
        self.selectors = tuple(selectors)
        self.callback = callback
        self._tap = tap
        tap.watches.append(self)

    def close(self) -> None:
        if self._tap.watch_close_errors:
            raise self._tap.watch_close_errors.pop(0)
        self._tap.watches.remove(self)


class _SimulatedTap(FakeCaptureEngine):
    """Capture engine that simulates the tap, device, and Core Audio callbacks.

    ``before`` maps a step (``"describe"``, ``"streams"``, ``"open"``,
    ``"start"``, ``"stop"``, or ``"close"``) to a hook called before that
    step runs. Tests use it to fail or pause a step, or to act mid-call.
    ``"describe"`` reads the tap format and ``"streams"`` reads the device's
    input streams.
    """

    def __init__(self, stream_format: _TapStreamFormat | None = None) -> None:
        super().__init__(stream_format)
        self.before: dict[str, Callable[[], object]] = {}
        self.sessions: list[_TapCaptureSession] = []
        self.opened: list[tuple[int, DriftCompensationQuality | None]] = []
        self.watches: list[_PropertyWatch] = []
        self.watch_error: BaseException | None = None
        self.watch_close_errors: list[BaseException] = []
        # Aggregate devices created and not yet destroyed, with or without an
        # IOProc attached.
        self._devices_open = 0
        self._io_proc: Callable[..., int] | None = None
        self._client_data: ctypes.c_void_p | None = None

    def _before(self, step: str) -> None:
        hook = self.before.get(step)
        if hook is not None:
            hook()

    def describe_tap_stream(self, tap_id: int) -> _TapStreamFormat:
        self._before("describe")
        return super().describe_tap_stream(tap_id)

    def create_aggregate_for_taps(
        self,
        tap_ids: Sequence[int],
        *,
        input_device_uids: Sequence[str] = (),
        drift_compensation_quality: DriftCompensationQuality | None = None,
    ) -> int:
        # AudioRecorder captures one tap and no input device.
        (tap_id,) = tap_ids
        assert not input_device_uids
        self.opened.append((tap_id, drift_compensation_quality))
        self._devices_open += 1
        return super().create_aggregate_for_taps(
            tap_ids,
            input_device_uids=input_device_uids,
            drift_compensation_quality=drift_compensation_quality,
        )

    def destroy_aggregate_device(self, device_id: int) -> None:
        super().destroy_aggregate_device(device_id)
        self._devices_open -= 1

    def describe_aggregate_input_streams(
        self, device_id: int
    ) -> list[_TapStreamFormat]:
        self._before("streams")
        return super().describe_aggregate_input_streams(device_id)

    def attach_io_proc(
        self,
        aggregate_device_id: int,
        callback: object,
        client_data: object | None = None,
    ) -> _TapCaptureSession:
        self._before("open")
        assert isinstance(callback, ctypes.c_void_p)
        assert isinstance(client_data, ctypes.c_void_p)
        assert callback.value is not None
        self._io_proc = _IOProc(callback.value)
        self._client_data = client_data
        session = super().attach_io_proc(aggregate_device_id, callback, client_data)
        self.sessions.append(session)
        return session

    def start(self, session: _TapCaptureSession) -> None:
        self._before("start")
        super().start(session)

    def stop(self, session: _TapCaptureSession) -> None:
        self._before("stop")
        super().stop(session)

    def close(self, session: _TapCaptureSession) -> None:
        self._before("close")
        super().close(session)
        self._devices_open -= 1

    @property
    def running(self) -> bool:
        """True while the device is started and calling the IOProc."""
        return bool(self.sessions) and self.sessions[-1].started

    @property
    def released(self) -> bool:
        """True when every device and IOProc this engine opened is gone."""
        return self._devices_open == 0 and all(
            not session.started
            and session.io_proc_destroyed
            and session.aggregate_device_destroyed
            for session in self.sessions
        )

    def deliver(
        self,
        data: bytes,
        *,
        sample_time: float | None = None,
        channels: int | None = None,
    ) -> None:
        """Call the recorder's IOProc with one input buffer, as the device does."""
        # The recorder frees the IOProc's client data once the device has
        # stopped, so a call after that would read freed memory.
        assert self.running, "the device calls the IOProc only while it runs"
        assert self._io_proc is not None
        storage = ctypes.create_string_buffer(data, len(data))
        buffer_list = _AudioBufferList()
        buffer_list.mNumberBuffers = 1
        buffer_list.mBuffers[0].mNumberChannels = (
            self.stream_format.num_channels if channels is None else channels
        )
        buffer_list.mBuffers[0].mDataByteSize = len(data)
        buffer_list.mBuffers[0].mData = ctypes.cast(storage, ctypes.c_void_p)
        timestamp = AudioTimeStamp()
        if sample_time is not None:
            timestamp.mSampleTime = sample_time
            timestamp.mFlags = kAudioTimeStampSampleTimeValid
        status = self._io_proc(
            self.sessions[-1].aggregate_device_id,
            None,
            ctypes.addressof(buffer_list),
            ctypes.addressof(timestamp),
            None,
            None,
            self._client_data,
        )
        assert status == 0

    def notify(self, selector: int) -> None:
        """Deliver the property-change notification the recorder listens for."""
        listening = [watch for watch in self.watches if selector in watch.selectors]
        assert listening, "the recorder is not watching this property"
        for watch in listening:
            watch.callback(
                AudioPropertyEvent(object_id=watch.object_id, selector=selector)
            )


class _Simulator:
    """Builds recorders that capture from a simulated tap, one at a time."""

    def __init__(self) -> None:
        self.created: list[tuple[AudioRecorder, _SimulatedTap]] = []

    def __call__(
        self,
        output_path: str | Path | None = None,
        on_buffer: Callable[[AudioBuffer], None] | None = None,
        *,
        stream_format: _TapStreamFormat | None = None,
        **options: Any,
    ) -> tuple[AudioRecorder, _SimulatedTap]:
        recorder = AudioRecorder(_TAP_ID, output_path, on_buffer, **options)
        tap = _SimulatedTap(stream_format)
        recorder._core._capture_engine = tap
        self.created.append((recorder, tap))
        return recorder, tap

    def watch(
        self,
        object_id: int,
        selectors: Sequence[int],
        callback: Callable[[AudioPropertyEvent], None],
    ) -> _PropertyWatch:
        return _PropertyWatch(self.created[-1][1], object_id, selectors, callback)


@pytest.fixture
def simulate(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Simulator]:
    """Return a function that builds a recorder on a simulated tap.

    This fixture and ``_Simulator`` are the only code in this file that
    reaches into catap: they set the ``_capture_engine`` of the recorder's
    ``_core`` and replace ``AudioPropertyWatch`` where
    ``catap._capture_support`` looks it up.
    """
    simulator = _Simulator()
    monkeypatch.setattr(capture_support_module, "AudioPropertyWatch", simulator.watch)

    yield simulator

    # Stop whatever a failed test left running so its threads don't outlive it.
    for recorder, tap in simulator.created:
        tap.before.clear()
        tap.watch_close_errors.clear()
        if recorder.is_recording or recorder.needs_cleanup:
            with contextlib.suppress(BaseException):
                recorder.stop()


_FLOAT32_STEREO = _TapStreamFormat(
    48_000.0,
    2,
    32,
    True,
    bytes_per_frame=8,
    is_signed_integer=False,
)
_AAC = int.from_bytes(b"aac ", "big")
# The last line of the note that reports Core Audio may still call the IOProc.
_RETAINED_NATIVE_STATE = (
    "RuntimeError: Retained native recorder state because cleanup did not "
    "confirm both IOProc destruction and drain quiescence."
)


def _integer_pcm(
    bits_per_sample: int,
    *,
    sample_rate: float = 44_100.0,
    channels: int = 1,
) -> _TapStreamFormat:
    return _TapStreamFormat(
        sample_rate,
        channels,
        bits_per_sample,
        False,
        bytes_per_frame=channels * bits_per_sample // 8,
    )


def _floats(*samples: float) -> bytes:
    return struct.pack(f"<{len(samples)}f", *samples)


def _silence(frames: int) -> bytes:
    """Return ``frames`` frames of silence in the default float32 stereo layout."""
    return bytes(8 * frames)


def _ignore(buffer: AudioBuffer) -> None:
    del buffer


def _raise(error: BaseException) -> Callable[[], None]:
    """Return a ``before`` hook that fails its step with ``error``."""

    def hook() -> None:
        raise error

    return hook


def _exactly(message: str) -> str:
    """Return a ``match`` pattern for an error that says exactly ``message``."""
    # pytest matches against the message with any notes on the lines after it.
    return rf"^{re.escape(message)}(\n|$)"


def _names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def _saved_frames(path: Path) -> int:
    with wave.open(str(path), "rb") as wav_file:
        return wav_file.getnframes()


def _partial_path(output_path: Path) -> Path:
    """Return the partial file for ``output_path``."""
    (path,) = output_path.parent.glob(f"{output_path.name}.*.partial")
    return path


def _wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition was not met in time"
        time.sleep(0.001)


def test_constructor_parameters() -> None:
    parameters = inspect.signature(AudioRecorder).parameters.values()

    assert [(p.name, p.kind, p.default) for p in parameters] == [
        ("tap_id", inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.empty),
        ("output_path", inspect.Parameter.POSITIONAL_OR_KEYWORD, None),
        ("on_buffer", inspect.Parameter.POSITIONAL_OR_KEYWORD, None),
        ("max_pending_buffers", inspect.Parameter.KEYWORD_ONLY, 256),
        ("drift_compensation_quality", inspect.Parameter.KEYWORD_ONLY, None),
    ]


def test_public_names() -> None:
    recorder = AudioRecorder(_TAP_ID, on_buffer=_ignore)

    assert [name for name in dir(recorder) if not name.startswith("_")] == [
        "capture_failed",
        "captured_only_silence",
        "close",
        "drift_compensation_quality",
        "duration_seconds",
        "frames_recorded",
        "is_recording",
        "max_pending_buffers",
        "needs_cleanup",
        "output_path",
        "sample_time_discontinuities",
        "start",
        "stop",
        "stream_format",
        "tap_id",
        "wait_for_capture_failure",
    ]


def test_constructor_requires_output_path_or_on_buffer() -> None:
    with pytest.raises(
        ValueError,
        match=_exactly(
            "output_path must be provided unless on_buffer is set for streaming mode"
        ),
    ):
        AudioRecorder(_TAP_ID, None)


def test_empty_path_cannot_silently_disable_the_file() -> None:
    with pytest.raises(ValueError, match="output_path must not be empty"):
        AudioRecorder(_TAP_ID, "")
    with pytest.raises(ValueError, match="output_path must not be empty"):
        AudioRecorder(_TAP_ID, "", _ignore)


def test_output_path_is_kept_as_a_path() -> None:
    from_string = AudioRecorder(_TAP_ID, "recording.wav").output_path
    assert isinstance(from_string, Path)
    assert from_string == Path("recording.wav")
    assert AudioRecorder(_TAP_ID, Path("/music/take.wav")).output_path == Path(
        "/music/take.wav"
    )
    assert AudioRecorder(_TAP_ID, None, _ignore).output_path is None


@pytest.mark.parametrize("value", [0, -1])
def test_constructor_rejects_max_pending_buffers_below_one(value: int) -> None:
    with pytest.raises(
        ValueError, match=_exactly("max_pending_buffers must be greater than 0")
    ):
        AudioRecorder(_TAP_ID, "recording.wav", max_pending_buffers=value)


@pytest.mark.parametrize("value", [True, 1.5, "8", None])
def test_constructor_rejects_non_integer_max_pending_buffers(value: Any) -> None:
    with pytest.raises(
        TypeError, match=_exactly("max_pending_buffers must be an integer")
    ):
        AudioRecorder(_TAP_ID, "recording.wav", max_pending_buffers=value)


@pytest.mark.parametrize("value", [int(DriftCompensationQuality.MEDIUM), "medium"])
def test_constructor_rejects_drift_compensation_quality_that_is_not_the_enum(
    value: Any,
) -> None:
    with pytest.raises(
        TypeError,
        match=_exactly(
            "drift_compensation_quality must be a DriftCompensationQuality "
            "value or None"
        ),
    ):
        AudioRecorder(_TAP_ID, "recording.wav", drift_compensation_quality=value)


def test_constructor_arguments_are_readable_afterwards() -> None:
    recorder = AudioRecorder(
        _TAP_ID,
        "recording.wav",
        max_pending_buffers=8,
        drift_compensation_quality=DriftCompensationQuality.HIGH,
    )

    assert recorder.tap_id == _TAP_ID
    assert recorder.max_pending_buffers == 8
    assert recorder.drift_compensation_quality is DriftCompensationQuality.HIGH


def test_new_recorder_is_idle() -> None:
    recorder = AudioRecorder(_TAP_ID, "recording.wav")

    assert recorder.max_pending_buffers == 256
    assert recorder.drift_compensation_quality is None
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert recorder.capture_failed is False
    assert recorder.wait_for_capture_failure(timeout=0) is False
    assert recorder.captured_only_silence is True
    assert recorder.frames_recorded == 0
    assert recorder.duration_seconds == 0.0
    assert recorder.stream_format is None


def test_constructing_a_recorder_writes_nothing(tmp_path: Path) -> None:
    AudioRecorder(_TAP_ID, tmp_path / "missing" / "recording.wav")

    assert _names(tmp_path) == []


def test_start_and_stop_change_is_recording(simulate: _Simulator) -> None:
    recorder, tap = simulate(on_buffer=_ignore)

    recorder.start()

    assert recorder.is_recording is True
    assert recorder.needs_cleanup is False
    assert tap.running

    recorder.stop()

    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert tap.watches == []


@pytest.mark.parametrize(
    ("tap_format", "expected"),
    [
        (
            _FLOAT32_STEREO,
            AudioStreamFormat(
                sample_rate=48_000.0,
                num_channels=2,
                bits_per_sample=32,
                sample_type="float",
                format_id="lpcm",
            ),
        ),
        (
            _integer_pcm(24),
            AudioStreamFormat(
                sample_rate=44_100.0,
                num_channels=1,
                bits_per_sample=24,
                sample_type="signed_integer",
                format_id="lpcm",
            ),
        ),
    ],
    ids=["float32", "int24"],
)
def test_stream_format_describes_the_tap_once_recording_starts(
    simulate: _Simulator,
    tap_format: _TapStreamFormat,
    expected: AudioStreamFormat,
) -> None:
    recorder, _ = simulate(on_buffer=_ignore, stream_format=tap_format)
    assert recorder.stream_format is None

    recorder.start()
    assert recorder.stream_format == expected

    recorder.stop()
    assert recorder.stream_format == expected


def test_start_raises_while_already_recording(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))

    with pytest.raises(RuntimeError, match=_exactly("Already recording")):
        recorder.start()

    assert recorder.is_recording is True
    recorder.stop()
    assert _saved_frames(output_path) == 2


def test_stop_raises_when_nothing_is_recording(simulate: _Simulator) -> None:
    recorder, _ = simulate(on_buffer=_ignore)

    with pytest.raises(RuntimeError, match=_exactly("Not recording")):
        recorder.stop()

    recorder.start()
    recorder.stop()
    with pytest.raises(RuntimeError, match=_exactly("Not recording")):
        recorder.stop()


def test_recorder_records_again_after_stop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_floats(0.5, 0.5, 0.5, 0.5, 0.5, 0.5))
    recorder.stop()
    assert recorder.frames_recorded == 3
    assert recorder.captured_only_silence is False

    recorder.start()

    assert recorder.frames_recorded == 0
    assert recorder.captured_only_silence is True
    tap.deliver(_silence(1))
    recorder.stop()
    assert recorder.frames_recorded == 1
    assert _saved_frames(output_path) == 1
    assert tap.released


@pytest.mark.parametrize("quality", [None, DriftCompensationQuality.MEDIUM])
def test_start_captures_its_tap_with_the_drift_compensation_quality(
    simulate: _Simulator,
    quality: DriftCompensationQuality | None,
) -> None:
    recorder, tap = simulate(on_buffer=_ignore, drift_compensation_quality=quality)

    recorder.start()
    recorder.stop()

    assert tap.opened == [(_TAP_ID, quality)]


def test_output_path_set_between_recordings_receives_the_next_one(
    simulate: _Simulator, tmp_path: Path
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    recorder, tap = simulate(first)
    recorder.start()
    tap.deliver(_silence(2))
    recorder.stop()

    recorder.output_path = second
    recorder.start()
    tap.deliver(_silence(3))
    recorder.stop()

    assert recorder.output_path == second
    # The first take was not overwritten.
    assert _saved_frames(first) == 2
    assert _saved_frames(second) == 3
    assert _names(tmp_path) == ["first.wav", "second.wav"]


def test_tap_id_set_between_recordings_is_captured_by_the_next_one(
    simulate: _Simulator,
) -> None:
    recorder, tap = simulate(on_buffer=_ignore)
    recorder.start()
    recorder.stop()

    recorder.tap_id = 456
    recorder.start()
    watched = {watch.object_id for watch in tap.watches}
    recorder.stop()

    assert recorder.tap_id == 456
    assert tap.opened == [(_TAP_ID, None), (456, None)]
    assert 456 in watched
    assert _TAP_ID not in watched


def test_drift_compensation_quality_set_between_recordings_applies_to_the_next_one(
    simulate: _Simulator,
) -> None:
    recorder, tap = simulate(on_buffer=_ignore)
    recorder.start()
    recorder.stop()

    recorder.drift_compensation_quality = DriftCompensationQuality.HIGH
    recorder.start()
    recorder.stop()

    assert recorder.drift_compensation_quality is DriftCompensationQuality.HIGH
    assert tap.opened == [(_TAP_ID, None), (_TAP_ID, DriftCompensationQuality.HIGH)]


def test_start_raises_audio_tap_not_found_error_for_a_tap_that_is_gone(
    simulate: _Simulator, tmp_path: Path
) -> None:
    missing = AudioTapNotFoundError("Audio tap 123 is no longer available.")
    recorder, tap = simulate(tmp_path / "recording.wav")
    tap.before["describe"] = _raise(missing)

    with pytest.raises(AudioTapNotFoundError) as raised:
        recorder.start()

    assert raised.value is missing
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert _names(tmp_path) == []


_UNSUPPORTED_TAP_FORMATS = {
    "not-linear-pcm": (
        replace(_FLOAT32_STEREO, format_id=_AAC),
        "Unsupported tap format: only linear PCM streams are currently "
        f"supported, got format id {_AAC}",
    ),
    "nan-sample-rate": (
        replace(_FLOAT32_STEREO, sample_rate=float("nan")),
        "Unsupported tap sample rate: nan",
    ),
    "infinite-sample-rate": (
        replace(_FLOAT32_STEREO, sample_rate=float("inf")),
        "Unsupported tap sample rate: inf",
    ),
    "zero-sample-rate": (
        replace(_FLOAT32_STEREO, sample_rate=0.0),
        "Unsupported tap sample rate: 0.0",
    ),
    "no-channels": (
        replace(_FLOAT32_STEREO, num_channels=0),
        "Unsupported tap channel count: 0",
    ),
    "partial-byte-depth": (
        replace(_FLOAT32_STEREO, bits_per_sample=12),
        "Unsupported tap bit depth: 12",
    ),
    "big-endian": (
        replace(_FLOAT32_STEREO, is_big_endian=True),
        "Unsupported tap byte order: big-endian PCM is not currently supported",
    ),
    "not-packed": (
        replace(_FLOAT32_STEREO, is_packed=False),
        "Unsupported tap format: non-packed PCM is not currently supported",
    ),
    "float64": (
        replace(_FLOAT32_STEREO, bits_per_sample=64, bytes_per_frame=16),
        "Unsupported floating-point tap format: only packed float32 is "
        "currently supported",
    ),
    "unsigned-integer": (
        replace(_integer_pcm(16), is_signed_integer=False),
        "Unsupported integer tap format: only signed integer PCM is "
        "currently supported",
    ),
    "int8": (
        _integer_pcm(8),
        "Unsupported integer tap bit depth: only 16-, 24-, and 32-bit "
        "signed integer PCM is currently supported, got 8-bit",
    ),
    "not-interleaved": (
        replace(_FLOAT32_STEREO, is_interleaved=False),
        "Unsupported tap layout: non-interleaved audio buffers are not "
        "currently supported",
    ),
    "padded-frames": (
        replace(_integer_pcm(24, channels=2), bytes_per_frame=8),
        "Unsupported tap format: expected packed interleaved 6-byte frames, got 8",
    ),
}


@pytest.mark.parametrize(
    ("tap_format", "message"),
    _UNSUPPORTED_TAP_FORMATS.values(),
    ids=_UNSUPPORTED_TAP_FORMATS.keys(),
)
def test_start_rejects_a_tap_format_it_cannot_record(
    simulate: _Simulator,
    tmp_path: Path,
    tap_format: _TapStreamFormat,
    message: str,
) -> None:
    recorder, tap = simulate(tmp_path / "recording.wav", stream_format=tap_format)

    with pytest.raises(UnsupportedTapFormatError, match=_exactly(message)) as raised:
        recorder.start()

    assert isinstance(raised.value, ValueError)
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert recorder.stream_format is None
    assert tap.released
    assert _names(tmp_path) == []


def test_start_rejects_an_unsupported_tap_format_in_streaming_mode(
    simulate: _Simulator,
) -> None:
    recorder, _ = simulate(
        on_buffer=_ignore,
        stream_format=replace(_FLOAT32_STEREO, is_big_endian=True),
    )

    with pytest.raises(UnsupportedTapFormatError):
        recorder.start()

    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False


@pytest.mark.parametrize("step", ["describe", "open", "start"])
@pytest.mark.parametrize("error_type", [OSError, ValueError])
def test_start_that_fails_leaves_the_recorder_idle(
    simulate: _Simulator,
    tmp_path: Path,
    step: str,
    error_type: type[Exception],
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"earlier recording")
    error = error_type("failed")
    recorder, tap = simulate(output_path)
    tap.before[step] = _raise(error)

    with pytest.raises(error_type) as raised:
        recorder.start()

    assert raised.value is error
    assert not hasattr(error, "__notes__")
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert tap.watches == []
    assert output_path.read_bytes() == b"earlier recording"
    assert _names(tmp_path) == ["recording.wav"]
    with pytest.raises(RuntimeError, match=_exactly("Not recording")):
        recorder.stop()

    # The next start() records as usual.
    del tap.before[step]
    recorder.start()
    tap.deliver(_silence(2))
    recorder.stop()
    assert _saved_frames(output_path) == 2


def test_start_fails_when_the_output_directory_is_missing(
    simulate: _Simulator, tmp_path: Path
) -> None:
    recorder, tap = simulate(tmp_path / "missing" / "recording.wav")

    with pytest.raises(FileNotFoundError):
        recorder.start()

    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _names(tmp_path) == []


def test_start_refuses_an_output_path_that_is_a_directory(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.mkdir()
    recorder, tap = simulate(output_path)

    with pytest.raises(IsADirectoryError):
        recorder.start()

    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _names(tmp_path) == ["recording.wav"]
    assert _names(output_path) == []


def test_start_raises_oserror_for_an_output_path_that_is_a_symlink_loop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.symlink_to(output_path)
    recorder, tap = simulate(output_path)

    with pytest.raises(OSError, match="Too many levels of symbolic links") as raised:
        recorder.start()

    assert raised.value.errno == errno.ELOOP
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _names(tmp_path) == ["recording.wav"]
    assert output_path.is_symlink()


def test_frames_recorded_and_duration_seconds_count_captured_audio(
    simulate: _Simulator,
) -> None:
    recorder, tap = simulate(on_buffer=_ignore)
    recorder.start()

    tap.deliver(_silence(2))
    _wait_until(lambda: recorder.frames_recorded == 2)
    assert recorder.duration_seconds == 2 / 48_000

    tap.deliver(_silence(3))
    recorder.stop()

    assert recorder.frames_recorded == 5
    assert recorder.duration_seconds == 5 / 48_000


def test_sample_time_discontinuities_count_jumps_without_filling_gaps(
    simulate: _Simulator,
) -> None:
    received: list[AudioBuffer] = []
    recorder, tap = simulate(on_buffer=received.append)
    assert recorder.sample_time_discontinuities == 0
    recorder.start()
    # A clock reset, a missing timestamp and a small fractional correction.
    # Only the reset is a jump of at least one frame between adjacent clocks.
    times = [100.5, 102.5, 0.0, None, 900.0, 902.25, 904.25]
    for timestamp in times:
        tap.deliver(_silence(2), sample_time=timestamp)
    _wait_until(lambda: recorder.frames_recorded == 2 * len(times))
    assert recorder.sample_time_discontinuities == 1
    assert not recorder.capture_failed
    recorder.stop()

    assert recorder.sample_time_discontinuities == 1
    assert [buf.input_sample_time for buf in received] == times
    recorder.start()
    tap.deliver(_silence(3), sample_time=10_000.0)
    tap.deliver(_silence(1), sample_time=10_003.0)
    recorder.stop()
    assert recorder.sample_time_discontinuities == 0


def test_captured_only_silence_turns_false_at_the_first_nonzero_sample(
    simulate: _Simulator,
) -> None:
    recorder, tap = simulate(on_buffer=_ignore)
    recorder.start()

    tap.deliver(_silence(4))
    _wait_until(lambda: recorder.frames_recorded == 4)
    assert recorder.captured_only_silence is True

    tap.deliver(_silence(3) + _floats(0.0, 0.25))
    recorder.stop()

    assert recorder.captured_only_silence is False


def test_on_buffer_receives_each_buffer_the_device_delivers(
    simulate: _Simulator,
) -> None:
    received: list[AudioBuffer] = []
    recorder, tap = simulate(on_buffer=received.append)
    first = _floats(0.5, -0.5, 1.0, -1.0)
    second = _floats(0.25, -0.25)

    recorder.start()
    tap.deliver(first, sample_time=1_024.0)
    tap.deliver(second)
    recorder.stop()

    assert [buffer.data for buffer in received] == [first, second]
    assert [type(buffer.data) for buffer in received] == [bytes, bytes]
    assert [buffer.frame_count for buffer in received] == [2, 1]
    assert [buffer.byte_count for buffer in received] == [16, 8]
    assert [buffer.input_sample_time for buffer in received] == [1_024.0, None]
    assert received[0].duration_seconds == 2 / 48_000
    assert [buffer.format for buffer in received] == [recorder.stream_format] * 2


def test_on_buffer_runs_on_one_background_thread(simulate: _Simulator) -> None:
    threads: list[threading.Thread] = []
    recorder, tap = simulate(
        on_buffer=lambda buffer: threads.append(threading.current_thread())
    )

    recorder.start()
    tap.deliver(_silence(1))
    tap.deliver(_silence(1))
    recorder.stop()

    assert len(threads) == 2
    assert threads[0] is threads[1]
    assert threads[0] is not threading.main_thread()
    assert threads[0].daemon is True
    assert not threads[0].is_alive()


def test_streaming_mode_writes_no_file(
    simulate: _Simulator,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    received: list[AudioBuffer] = []
    recorder, tap = simulate(on_buffer=received.append)

    recorder.start()
    tap.deliver(_silence(2))
    recorder.stop()

    assert len(received) == 1
    assert _names(tmp_path) == []


def test_file_and_on_buffer_both_get_the_audio(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    received: list[AudioBuffer] = []
    recorder, tap = simulate(output_path, received.append)
    audio = _floats(0.5, -0.5)

    recorder.start()
    tap.deliver(audio)
    recorder.stop()

    # on_buffer gets the tap's float samples, not the 16-bit ones in the file.
    assert [buffer.data for buffer in received] == [audio]
    with wave.open(str(output_path), "rb") as wav_file:
        assert wav_file.readframes(1) == struct.pack("<2h", 16384, -16384)


def test_stop_waits_for_on_buffer_and_delivers_what_is_queued(
    simulate: _Simulator,
) -> None:
    in_callback = threading.Event()
    release = threading.Event()
    received: list[int] = []

    def on_buffer(buffer: AudioBuffer) -> None:
        received.append(buffer.frame_count)
        in_callback.set()
        release.wait(timeout=5)

    recorder, tap = simulate(on_buffer=on_buffer)
    recorder.start()
    for frames in (1, 2, 3):
        tap.deliver(_silence(frames))
    assert in_callback.wait(timeout=5)

    stopping = threading.Thread(target=recorder.stop)
    stopping.start()
    _wait_until(lambda: not recorder.is_recording)
    stopping.join(timeout=0.05)
    assert stopping.is_alive()
    assert received == [1]

    release.set()
    stopping.join(timeout=5)
    assert not stopping.is_alive()
    assert received == [1, 2, 3]


@pytest.mark.parametrize("error_type", [ValueError, SystemExit])
def test_on_buffer_that_raises_fails_the_capture(
    simulate: _Simulator,
    tmp_path: Path,
    error_type: type[BaseException],
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"earlier recording")
    error = error_type("boom")
    calls = 0

    def on_buffer(buffer: AudioBuffer) -> None:
        nonlocal calls
        del buffer
        calls += 1
        raise error

    recorder, tap = simulate(output_path, on_buffer)
    recorder.start()
    kept_path = _partial_path(output_path)
    tap.deliver(_silence(2))

    assert recorder.wait_for_capture_failure(timeout=5) is True
    assert recorder.capture_failed is True
    assert recorder.is_recording is True

    tap.deliver(_silence(2))
    with pytest.raises(RuntimeError) as raised:
        recorder.stop()

    assert str(raised.value) == (
        "Audio buffer callback failed: boom. "
        f"The recorded audio was kept in {kept_path}"
    )
    assert raised.value.__cause__ is error
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    # on_buffer is not called again once it has raised.
    assert calls == 1
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert recorder.capture_failed is True
    assert tap.released
    assert output_path.read_bytes() == b"earlier recording"
    # The file has the audio from before and after on_buffer raised.
    assert _saved_frames(kept_path) == 4
    assert _names(tmp_path) == ["recording.wav", kept_path.name]


def test_on_buffer_that_falls_behind_fails_the_capture(
    simulate: _Simulator, tmp_path: Path
) -> None:
    in_callback = threading.Event()
    release = threading.Event()
    received: list[int] = []

    def on_buffer(buffer: AudioBuffer) -> None:
        received.append(buffer.frame_count)
        in_callback.set()
        assert release.wait(timeout=5)

    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"previous take")
    recorder, tap = simulate(output_path, on_buffer, max_pending_buffers=2)
    recorder.start()
    kept_path = _partial_path(output_path)
    tap.deliver(_silence(2))
    try:
        assert in_callback.wait(timeout=5)
        tap.deliver(_silence(1))
        # The writer has released its first slot. The callback still holds
        # both of its slots, one in progress and one pending.
        _wait_until(lambda: recorder.frames_recorded == 3)
        tap.deliver(_silence(3))
        assert recorder.wait_for_capture_failure(timeout=5)
        _wait_until(lambda: recorder.frames_recorded == 6)
        assert recorder.is_recording
        assert received == [2]
    finally:
        release.set()

    with pytest.raises(RuntimeError) as raised:
        recorder.stop()

    assert str(raised.value) == (
        "Dropped 1 callback buffer(s) (3 frame(s)) because the callback queue "
        "was full. "
        f"The recorded audio was kept in {kept_path}"
    )
    assert "Failed to stop recording cleanly" in raised.value.__notes__
    assert recorder.needs_cleanup is False
    assert received == [2, 1]
    assert _saved_frames(kept_path) == 6
    assert output_path.read_bytes() == b"previous take"
    assert recorder.capture_failed
    assert recorder.frames_recorded == 6

    # The same recorder can start again with a different output configuration.
    recorder.output_path = None
    recorder.start()
    tap.deliver(_silence(4))
    recorder.stop()
    assert not recorder.capture_failed
    assert recorder.frames_recorded == 4
    assert received == [2, 1, 4]
    assert _names(tmp_path) == ["recording.wav", kept_path.name]


def test_slow_writer_does_not_drop_callbacks(
    simulate: _Simulator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = threading.Event()
    release = threading.Event()
    received: list[AudioBuffer] = []
    path = tmp_path / "recording.wav"
    recorder, tap = simulate(path, received.append, max_pending_buffers=2)
    recorder.start()
    writer = recorder._core._writers.workers[0].wav_file
    assert writer is not None
    write = writer.writeframesraw

    def slow_write(data: bytes | memoryview) -> None:
        held.set()
        assert release.wait(5)
        write(data)

    monkeypatch.setattr(writer, "writeframesraw", slow_write)
    try:
        tap.deliver(_silence(1))
        assert held.wait(5)
        tap.deliver(_silence(2))
        _wait_until(lambda: len(received) == 2)
        tap.deliver(_silence(3))
        assert recorder.wait_for_capture_failure(timeout=5)
        _wait_until(lambda: len(received) == 3)
    finally:
        release.set()

    with pytest.raises(RuntimeError, match=r"Dropped 1 WAV buffer.*3 frame"):
        recorder.stop()

    assert [buf.frame_count for buf in received] == [1, 2, 3]
    assert _saved_frames(_partial_path(path)) == recorder.frames_recorded == 3
    assert not recorder.needs_cleanup


@pytest.mark.parametrize("late_failure", [False, True])
def test_stop_finalizes_the_wav_before_waiting_for_a_blocked_callback(
    simulate: _Simulator, tmp_path: Path, late_failure: bool
) -> None:
    held = threading.Event()
    release = threading.Event()
    errors: list[RuntimeError] = []

    def callback(buffer: AudioBuffer) -> None:
        held.set()
        assert release.wait(5)
        if late_failure:
            raise ValueError("late callback failure")

    def stop() -> None:
        try:
            recorder.stop()
        except RuntimeError as exc:
            errors.append(exc)

    path = tmp_path / "recording.wav"
    recorder, tap = simulate(path, callback)
    recorder.start()
    tap.deliver(_silence(4))
    assert held.wait(5)
    stopping = threading.Thread(target=stop)
    stopping.start()
    try:
        _wait_until(lambda: not recorder._core._writers.workers[0].needs_cleanup)
        assert _saved_frames(_partial_path(path)) == 4
        assert not path.exists()
        assert stopping.is_alive()
    finally:
        release.set()
        stopping.join(5)

    assert not stopping.is_alive()
    assert not recorder.needs_cleanup
    assert recorder.capture_failed is late_failure
    if late_failure:
        [error] = errors
        assert "late callback failure" in str(error)
        assert str(_partial_path(path)) in str(error)
        assert _saved_frames(_partial_path(path)) == 4
        assert not path.exists()
    else:
        assert not errors
        assert _saved_frames(path) == 4


def test_stop_and_start_are_refused_inside_on_buffer(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    refusals: list[str] = []
    recorder: AudioRecorder

    def on_buffer(buffer: AudioBuffer) -> None:
        del buffer
        for call in (recorder.stop, recorder.start):
            try:
                call()
            except RuntimeError as exc:
                refusals.append(str(exc))

    recorder, tap = simulate(output_path, on_buffer)
    recorder.start()
    tap.deliver(_silence(2))
    _wait_until(lambda: len(refusals) == 2)

    assert refusals == [
        "Cannot call AudioRecorder.stop() from an on_buffer callback; signal "
        "the owning thread with threading.Event and call stop() there instead",
        "Already recording",
    ]
    assert recorder.is_recording is True
    assert recorder.capture_failed is False
    recorder.stop()
    assert _saved_frames(output_path) == 2


@pytest.mark.parametrize(
    ("tap_format", "audio", "sample_width", "saved"),
    [
        (
            _FLOAT32_STEREO,
            _floats(0.5, -0.5, 1.0, -1.0),
            2,
            struct.pack("<4h", 16384, -16384, 32767, -32768),
        ),
        (
            _integer_pcm(16),
            struct.pack("<3h", 100, -200, 300),
            2,
            struct.pack("<3h", 100, -200, 300),
        ),
        (
            _integer_pcm(24),
            bytes.fromhex("010203 fffefd"),
            3,
            bytes.fromhex("010203 fffefd"),
        ),
        (
            _integer_pcm(32, channels=2),
            struct.pack("<4i", 1, -2, 3, -4),
            4,
            struct.pack("<4i", 1, -2, 3, -4),
        ),
    ],
    ids=["float32-as-int16", "int16", "int24", "int32"],
)
def test_stop_saves_a_wav_file(
    simulate: _Simulator,
    tmp_path: Path,
    tap_format: _TapStreamFormat,
    audio: bytes,
    sample_width: int,
    saved: bytes,
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path, stream_format=tap_format)

    recorder.start()
    tap.deliver(audio)
    recorder.stop()

    with wave.open(str(output_path), "rb") as wav_file:
        assert wav_file.getframerate() == int(tap_format.sample_rate)
        assert wav_file.getnchannels() == tap_format.num_channels
        assert wav_file.getsampwidth() == sample_width
        assert wav_file.readframes(wav_file.getnframes()) == saved
    assert _names(tmp_path) == ["recording.wav"]


def test_recording_has_the_sample_rate_of_the_aggregate_device(
    simulate: _Simulator, tmp_path: Path
) -> None:
    rates: list[float] = []
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(
        output_path, lambda buffer: rates.append(buffer.format.sample_rate)
    )
    # The tap reports 48 kHz, but its frames arrive on the aggregate's clock.
    tap.aggregate_sample_rate = 44_100.0

    recorder.start()
    tap.deliver(_silence(441))
    recorder.stop()

    stream_format = recorder.stream_format
    assert stream_format is not None
    assert stream_format.sample_rate == 44_100.0
    assert rates == [44_100.0]
    assert recorder.duration_seconds == pytest.approx(0.01)
    with wave.open(str(output_path), "rb") as wav_file:
        assert wav_file.getframerate() == 44_100


def test_recording_without_audio_saves_an_empty_wav_file(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, _ = simulate(output_path)

    recorder.start()
    recorder.stop()

    with wave.open(str(output_path), "rb") as wav_file:
        assert wav_file.getframerate() == 48_000
        assert wav_file.getnchannels() == 2
        assert wav_file.getnframes() == 0


@pytest.mark.parametrize(
    ("umask", "expected_mode"),
    [(0o022, 0o644), (0o077, 0o600)],
    ids=["umask-022", "umask-077"],
)
def test_new_file_gets_its_permissions_from_the_umask(
    simulate: _Simulator,
    tmp_path: Path,
    umask: int,
    expected_mode: int,
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, _ = simulate(output_path)
    previous_umask = os.umask(umask)
    try:
        recorder.start()
        recorder.stop()
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(output_path.stat().st_mode) == expected_mode


def test_replaced_file_keeps_its_permissions(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"earlier recording")
    output_path.chmod(0o640)
    recorder, _ = simulate(output_path)

    recorder.start()
    recorder.stop()

    assert stat.S_IMODE(output_path.stat().st_mode) == 0o640
    assert _saved_frames(output_path) == 0


def test_new_file_appears_only_when_stop_saves(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)

    recorder.start()
    tap.deliver(_silence(2))
    _wait_until(lambda: recorder.frames_recorded == 2)
    assert not output_path.exists()

    recorder.stop()
    assert _saved_frames(output_path) == 2


def test_existing_file_is_replaced_only_when_stop_saves(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"earlier recording")
    recorder, tap = simulate(output_path)

    recorder.start()
    tap.deliver(_silence(2))
    _wait_until(lambda: recorder.frames_recorded == 2)
    assert output_path.read_bytes() == b"earlier recording"

    recorder.stop()
    assert _saved_frames(output_path) == 2
    assert _names(tmp_path) == ["recording.wav"]


def test_relative_output_path_is_resolved_when_recording_starts(
    simulate: _Simulator,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_directory = tmp_path / "start"
    later_directory = tmp_path / "later"
    start_directory.mkdir()
    later_directory.mkdir()
    monkeypatch.chdir(start_directory)
    recorder, _ = simulate("recording.wav")

    recorder.start()
    monkeypatch.chdir(later_directory)
    recorder.stop()

    assert recorder.output_path == Path("recording.wav")
    assert _names(start_directory) == ["recording.wav"]
    assert _names(later_directory) == []


def test_stop_that_cannot_save_the_file_keeps_the_audio_and_names_its_file(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    # A file can't be renamed over a directory, so stop() fails to save.
    output_path.mkdir()

    with pytest.raises(OSError, match=r"^Failed to save the recording to ") as raised:
        recorder.stop()

    (kept_path,) = (path for path in tmp_path.iterdir() if path != output_path)
    cause = raised.value.__cause__
    assert isinstance(cause, IsADirectoryError)
    assert str(raised.value) == (
        f"Failed to save the recording to {output_path}: {cause}. "
        f"The recorded audio was kept in {kept_path}"
    )
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    # Note: capture_failed is true even though capture succeeded and the audio
    # was kept.
    assert recorder.capture_failed is True
    assert tap.released
    assert _saved_frames(kept_path) == 2
    assert _names(output_path) == []

    # The kept file is the user's from here on. The next recording does not
    # delete or reuse it.
    output_path.rmdir()
    recorder.start()
    tap.deliver(_silence(3))
    recorder.stop()

    assert _saved_frames(output_path) == 3
    assert _saved_frames(kept_path) == 2
    assert _names(tmp_path) == ["recording.wav", kept_path.name]


def test_stop_does_not_take_an_older_file_for_a_recording_whose_partial_file_is_gone(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"older recording")
    older_inode = output_path.stat().st_ino
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    partial_path = _partial_path(output_path)
    partial_path.unlink()

    with pytest.raises(OSError, match=r"^Failed to save the recording to ") as raised:
        recorder.stop()

    cause = raised.value.__cause__
    assert isinstance(cause, FileNotFoundError)
    assert cause.filename == str(partial_path)
    assert str(raised.value) == (
        f"Failed to save the recording to {output_path}: {cause}"
    )
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert output_path.read_bytes() == b"older recording"
    assert output_path.stat().st_ino == older_inode
    assert _names(tmp_path) == ["recording.wav"]


@pytest.mark.parametrize("symlink", [False, True], ids=["file", "symlink-to-recording"])
def test_stop_refuses_to_save_a_replacement_at_the_partial_path(
    simulate: _Simulator, tmp_path: Path, symlink: bool
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"older recording")
    recorder, tap = simulate(output_path)
    recorder.start()
    partial = _partial_path(output_path)
    moved = partial.rename(tmp_path / "moved.wav")
    if symlink:
        partial.symlink_to(moved)
    else:
        partial.write_bytes(b"unrelated")
    tap.deliver(_silence(2))

    with pytest.raises(OSError, match="Partial file was replaced") as raised:
        recorder.stop()

    assert str(partial) in str(raised.value)
    assert "kept in" not in str(raised.value)
    assert recorder.capture_failed
    assert not recorder.needs_cleanup
    assert tap.released
    assert output_path.read_bytes() == b"older recording"
    assert _saved_frames(moved) == 2
    if symlink:
        assert partial.readlink() == moved
    else:
        assert partial.read_bytes() == b"unrelated"


@pytest.mark.parametrize("frames", [0, 2])
def test_failed_capture_neither_deletes_nor_reports_a_replacement_as_kept(
    simulate: _Simulator, tmp_path: Path, frames: int
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    partial = _partial_path(output_path)
    moved = partial.rename(tmp_path / "moved.wav")
    partial.write_bytes(b"unrelated")
    if frames:
        tap.deliver(_silence(frames))
    tap.before["stop"] = _raise(OSError("device stop failed"))

    with pytest.raises(OSError, match="device stop failed") as raised:
        recorder.stop()

    assert "kept in" not in str(raised.value)
    assert partial.read_bytes() == b"unrelated"
    assert _saved_frames(moved) == frames
    assert not output_path.exists()
    assert not recorder.needs_cleanup


def test_stop_saves_the_buffer_the_device_delivers_while_it_stops(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    # AudioDeviceStop returns only after the IOProc call in progress has
    # finished, so its buffer arrives while stop() is already running.
    tap.before["stop"] = lambda: tap.deliver(_silence(3))

    recorder.stop()

    assert recorder.frames_recorded == 5
    assert _saved_frames(output_path) == 5


def test_healthy_capture_reports_no_failure(simulate: _Simulator) -> None:
    recorder, tap = simulate(on_buffer=_ignore)

    recorder.start()
    tap.deliver(_silence(2))

    assert recorder.wait_for_capture_failure(timeout=0.05) is False
    assert recorder.capture_failed is False
    recorder.stop()
    assert recorder.capture_failed is False


def test_buffer_the_ioproc_rejects_fails_the_capture(
    simulate: _Simulator, tmp_path: Path
) -> None:
    recorder, tap = simulate(tmp_path / "recording.wav")
    recorder.start()

    tap.deliver(_silence(2), channels=1)

    assert recorder.wait_for_capture_failure(timeout=5) is True
    assert recorder.is_recording is True
    with pytest.raises(RuntimeError) as raised:
        recorder.stop()

    assert str(raised.value) == (
        "Native Core Audio callback rejected 1 audio buffer(s); last error "
        "UNSUPPORTED_AUDIO_LAYOUT (-3)."
    )
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _names(tmp_path) == []


def test_buffer_longer_than_16384_frames_fails_the_capture(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    kept_path = _partial_path(output_path)

    tap.deliver(_silence(16_384))
    tap.deliver(_silence(16_385))

    assert recorder.wait_for_capture_failure(timeout=5) is True
    with pytest.raises(RuntimeError) as raised:
        recorder.stop()

    assert str(raised.value) == (
        "Dropped 1 native audio buffer(s) (16385 frame(s)) before they reached "
        "the worker thread. 1 buffer(s) exceeded the native ring slot "
        f"capacity. The recorded audio was kept in {kept_path}"
    )
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.frames_recorded == 16_384
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_path) == 16_384
    assert _names(tmp_path) == [kept_path.name]


def test_capture_failed_stays_set_until_the_next_start(simulate: _Simulator) -> None:
    def on_buffer(buffer: AudioBuffer) -> None:
        del buffer
        raise ValueError("boom")

    recorder, tap = simulate(on_buffer=on_buffer)
    recorder.start()
    tap.deliver(_silence(1))
    assert recorder.wait_for_capture_failure(timeout=5) is True

    with pytest.raises(RuntimeError, match=_exactly("Already recording")):
        recorder.start()
    assert recorder.capture_failed is True
    with pytest.raises(RuntimeError):
        recorder.stop()
    assert recorder.capture_failed is True
    assert recorder.wait_for_capture_failure(timeout=0) is True

    recorder.start()

    assert recorder.capture_failed is False
    assert recorder.wait_for_capture_failure(timeout=0) is False
    recorder.stop()


def test_capture_failed_after_a_start_that_fails(simulate: _Simulator) -> None:
    recorder, tap = simulate(on_buffer=_ignore)

    # There was no capture to fail, however far start() got.
    for step in ("open", "start"):
        tap.before = {step: _raise(OSError(f"{step} failed"))}
        with pytest.raises(OSError, match=f"{step} failed"):
            recorder.start()
        assert recorder.capture_failed is False


def test_tap_that_disappears_is_reported_by_stop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    missing = AudioTapNotFoundError("Audio tap 123 is no longer available.")
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    kept_path = _partial_path(output_path)
    tap.deliver(_silence(2))
    tap.before["describe"] = _raise(missing)

    with pytest.raises(
        OSError,
        match=_exactly(
            "Tap 123 disappeared during capture: "
            "Audio tap 123 is no longer available. "
            f"The recorded audio was kept in {kept_path}"
        ),
    ) as raised:
        recorder.stop()

    assert type(raised.value) is OSError
    assert raised.value.__cause__ is missing
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.capture_failed is True
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(kept_path) == 2
    assert _names(tmp_path) == [kept_path.name]


def test_tap_that_disappears_wakes_the_owner_before_stop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    recorder, tap = simulate(tmp_path / "recording.wav")
    recorder.start()
    tap.before["describe"] = _raise(
        AudioTapNotFoundError("Audio tap 123 is no longer available.")
    )

    tap.notify(kAudioHardwarePropertyTapList)

    assert recorder.wait_for_capture_failure(timeout=0) is True
    assert recorder.is_recording is True
    # Note: stop() raises RuntimeError here and OSError when no notification
    # arrived first (see the test above).
    with pytest.raises(RuntimeError) as raised:
        recorder.stop()
    # No audio arrived, so there is no file to keep.
    assert str(raised.value) == "Tap 123 disappeared during capture"
    assert raised.value.__notes__[0] == "Failed to stop recording cleanly"
    assert _names(tmp_path) == []


def test_tap_format_that_changes_is_reported_by_stop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    kept_path = _partial_path(output_path)
    tap.deliver(_silence(2))
    tap.stream_format = replace(_FLOAT32_STEREO, sample_rate=44_100.0)

    with pytest.raises(RuntimeError) as raised:
        recorder.stop()

    assert str(raised.value) == (
        "Tap 123 stream format changed during capture (48000 Hz to 44100 Hz). "
        f"The recorded audio was kept in {kept_path}"
    )
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.capture_failed is True
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_path) == 2
    assert _names(tmp_path) == [kept_path.name]


def test_tap_format_that_changes_wakes_the_owner_before_stop(
    simulate: _Simulator,
) -> None:
    recorder, tap = simulate(on_buffer=_ignore)
    recorder.start()
    tap.stream_format = replace(_FLOAT32_STEREO, sample_rate=44_100.0)

    tap.notify(kAudioTapPropertyFormat)

    assert recorder.wait_for_capture_failure(timeout=0) is True
    assert recorder.is_recording is True
    with pytest.raises(RuntimeError, match=r"^Tap 123 stream format changed during"):
        recorder.stop()


@pytest.mark.parametrize(
    "selector", [kAudioTapPropertyFormat, kAudioHardwarePropertyTapList]
)
def test_tap_notification_without_a_format_change_is_not_a_failure(
    simulate: _Simulator,
    tmp_path: Path,
    selector: int,
) -> None:
    # Retargeting a tap, or another tap coming or going, triggers these
    # notifications while this tap keeps its format.
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))

    tap.notify(selector)

    assert recorder.capture_failed is False
    recorder.stop()
    assert _saved_frames(output_path) == 2


def test_tap_notification_whose_format_read_fails_is_left_to_stop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.before["describe"] = _raise(OSError("property read failed"))

    tap.notify(kAudioTapPropertyFormat)

    assert recorder.capture_failed is False
    del tap.before["describe"]
    recorder.stop()
    assert _saved_frames(output_path) == 0


def test_stop_keeps_the_audio_when_it_cannot_read_the_tap_format(
    simulate: _Simulator, tmp_path: Path
) -> None:
    failure = OSError("property read failed")
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    kept_path = _partial_path(output_path)
    tap.deliver(_silence(2))
    tap.before["describe"] = _raise(failure)

    with pytest.raises(
        OSError,
        match=_exactly(
            "Could not verify tap 123 stream format at stop: property read failed. "
            f"The recorded audio was kept in {kept_path}"
        ),
    ) as raised:
        recorder.stop()

    assert raised.value.__cause__ is failure
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_path) == 2
    assert _names(tmp_path) == [kept_path.name]


def test_stop_reads_the_tap_format_after_the_device_has_stopped(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    running_at_each_read: list[bool] = []
    tap.before["describe"] = lambda: running_at_each_read.append(tap.running)

    recorder.stop()

    assert running_at_each_read == [False]
    assert output_path.exists()


def test_stop_saves_the_recording_when_the_device_streams_cannot_be_read(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    # stop() checks the tap format directly and doesn't read device streams.
    tap.before["streams"] = _raise(OSError("property read failed"))

    recorder.stop()

    assert recorder.capture_failed is False
    assert _saved_frames(output_path) == 2


def test_recording_works_when_tap_notifications_cannot_be_registered(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    tap.watch_error = OSError("listener registration failed")

    recorder.start()
    tap.deliver(_silence(2))
    recorder.stop()

    assert _saved_frames(output_path) == 2


def test_stop_that_cannot_remove_a_tap_listener_is_finished_by_the_next_stop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    failure = OSError("listener removal failed")
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    kept_path = _partial_path(output_path)
    tap.deliver(_silence(2))
    tap.watch_close_errors.append(failure)

    with pytest.raises(OSError, match="listener removal failed") as raised:
        recorder.stop()

    assert raised.value is failure
    assert "Failed to stop recording cleanly" in failure.__notes__
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is True
    assert _names(tmp_path) == [kept_path.name]

    recorder.stop()

    assert recorder.needs_cleanup is False
    assert tap.watches == []
    assert _names(tmp_path) == [kept_path.name]
    assert _saved_frames(kept_path) == 2


def test_stop_keeps_the_audio_when_the_device_does_not_stop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    failure = OSError("device stop failed")
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    kept_path = _partial_path(output_path)
    tap.deliver(_silence(2))
    tap.before["stop"] = _raise(failure)

    with pytest.raises(OSError, match="device stop failed") as raised:
        recorder.stop()

    assert raised.value is failure
    assert str(failure) == (
        f"device stop failed. The recorded audio was kept in {kept_path}"
    )
    assert failure.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert recorder.capture_failed is True
    assert tap.released
    assert _saved_frames(kept_path) == 2
    assert _names(tmp_path) == [kept_path.name]


def test_start_that_fails_shows_nothing_of_the_previous_recording(
    simulate: _Simulator, tmp_path: Path
) -> None:
    recorder, tap = simulate(tmp_path / "recording.wav")
    recorder.start()
    tap.deliver(_floats(0.5, 0.5))
    recorder.stop()
    assert recorder.frames_recorded == 1
    assert recorder.stream_format is not None
    tap.before["describe"] = _raise(OSError("describe failed"))

    with pytest.raises(OSError, match="describe failed"):
        recorder.start()

    assert recorder.frames_recorded == 0
    assert recorder.duration_seconds == 0.0
    assert recorder.captured_only_silence is True
    assert recorder.stream_format is None


@contextlib.contextmanager
def _limit_file_size(limit: int) -> Generator[None]:
    # Like a full disk, this cuts one write short and refuses the next.
    # Python ignores the SIGXFSZ that comes with it.
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limits[1]))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)


def test_start_fails_if_the_wav_header_does_not_fit(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"earlier recording")
    recorder, tap = simulate(output_path)

    # Leave room for only 75 of the 80 header bytes.
    with pytest.raises(OSError, match=os.strerror(errno.EFBIG)), _limit_file_size(75):
        recorder.start()

    assert tap.released
    assert not recorder.needs_cleanup
    assert output_path.read_bytes() == b"earlier recording"
    assert _names(tmp_path) == ["recording.wav"]


def test_stop_keeps_the_partial_file_if_the_data_size_write_falls_short(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"earlier recording")
    recorder, tap = simulate(output_path, stream_format=_integer_pcm(16))
    recorder.start()
    partial = _partial_path(output_path)
    header_size = partial.stat().st_size
    payload = b"\x01\x00\x02\x00"
    tap.deliver(payload)
    _wait_until(lambda: partial.stat().st_size == header_size + len(payload))

    # Refuse the last byte of the data size when stop() patches the header.
    with (
        pytest.raises(OSError, match="Failed to finalize WAV file") as raised,
        _limit_file_size(header_size - 1),
    ):
        recorder.stop()

    assert str(raised.value).endswith(f"The recorded audio was kept in {partial}")
    assert recorder.capture_failed
    assert not recorder.needs_cleanup
    assert output_path.read_bytes() == b"earlier recording"
    assert partial.read_bytes()[header_size:] == payload


def test_full_disk_keeps_the_audio_written_before_it_filled(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    kept_path = _partial_path(output_path)
    # Run out of space partway through a frame of the second buffer.
    header_size = kept_path.stat().st_size
    with _limit_file_size(header_size + 4 * 20_000 + 2):
        tap.deliver(_silence(16_000))
        tap.deliver(_silence(16_000))
        assert recorder.wait_for_capture_failure(timeout=5) is True
        with pytest.raises(OSError, match=r"^Failed to write WAV data: ") as raised:
            recorder.stop()

    assert str(raised.value).endswith(f". The recorded audio was kept in {kept_path}")
    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.__notes__ == ["Failed to stop recording cleanly"]
    assert _saved_frames(kept_path) == 20_000
    assert _names(tmp_path) == [kept_path.name]


def test_cleanup_after_a_failed_capture_leaves_its_file_alone(
    simulate: _Simulator, tmp_path: Path
) -> None:
    def on_buffer(buffer: AudioBuffer) -> None:
        del buffer
        raise ValueError("boom")

    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path, on_buffer)
    recorder.start()
    kept_path = _partial_path(output_path)
    tap.deliver(_silence(2))
    assert recorder.wait_for_capture_failure(timeout=5) is True
    tap.before["close"] = _raise(OSError("close failed"))

    with pytest.raises(RuntimeError, match="callback failed: boom") as raised:
        recorder.stop()

    assert str(raised.value).endswith(f"The recorded audio was kept in {kept_path}")
    assert "close failed" in raised.value.__notes__[1]
    assert recorder.needs_cleanup is True

    # The first stop() reported what on_buffer raised. This one has only the
    # capture to close.
    tap.before.clear()
    recorder.stop()

    assert recorder.needs_cleanup is False
    assert _saved_frames(kept_path) == 2
    assert _names(tmp_path) == [kept_path.name]


def test_stop_that_cannot_close_the_capture_saves_the_file_and_can_be_retried(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    failure = OSError("close failed")
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    tap.before["close"] = _raise(failure)

    with pytest.raises(OSError, match="close failed") as raised:
        recorder.stop()

    assert raised.value is failure
    summary, retained = failure.__notes__
    assert summary == "Failed to stop recording cleanly"
    assert retained.startswith("Additional cleanup failure:\n")
    assert retained.endswith(_RETAINED_NATIVE_STATE)
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is True
    assert recorder.capture_failed is False
    assert _saved_frames(output_path) == 2
    with pytest.raises(RuntimeError) as restart:
        recorder.start()
    assert str(restart.value) == (
        "Recorder has pending cleanup; call stop() before restarting"
    )

    del tap.before["close"]
    recorder.stop()

    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def test_retried_stop_finishes_after_the_tap_is_gone(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    tap.before["close"] = _raise(OSError("close failed"))
    with pytest.raises(OSError, match="close failed"):
        recorder.stop()
    assert recorder.needs_cleanup is True

    # The recorder does not own the tap, so it can be destroyed between the
    # two calls. The capture ended with the first one.
    tap.before = {
        "describe": _raise(
            AudioTapNotFoundError("Audio tap 123 is no longer available.")
        )
    }
    recorder.stop()

    assert recorder.needs_cleanup is False
    assert recorder.capture_failed is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def test_start_whose_cleanup_fails_is_finished_by_stop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    failure = OSError("device start failed")
    recorder, tap = simulate(tmp_path / "recording.wav")
    tap.before["start"] = _raise(failure)
    tap.before["close"] = _raise(OSError("close failed"))

    with pytest.raises(OSError, match="device start failed") as raised:
        recorder.start()

    assert raised.value is failure
    close_failed, retained = failure.__notes__
    assert close_failed.startswith("Cleanup failure during recorder startup:\n")
    assert close_failed.endswith("OSError: close failed")
    assert retained.startswith("Cleanup failure during recorder startup:\n")
    assert retained.endswith(_RETAINED_NATIVE_STATE)
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is True
    with pytest.raises(RuntimeError) as restart:
        recorder.start()
    assert str(restart.value) == (
        "Recorder has pending cleanup; call stop() before restarting"
    )

    tap.before.clear()
    recorder.stop()

    assert recorder.needs_cleanup is False
    assert tap.released
    assert _names(tmp_path) == []


def test_stop_finishes_a_failed_start_after_the_tap_is_gone(
    simulate: _Simulator, tmp_path: Path
) -> None:
    recorder, tap = simulate(tmp_path / "recording.wav")
    tap.before["start"] = _raise(OSError("device start failed"))
    tap.before["close"] = _raise(OSError("close failed"))
    with pytest.raises(OSError, match="device start failed"):
        recorder.start()
    assert recorder.needs_cleanup is True

    # No capture ran, so a tap destroyed since then is not a capture failure.
    tap.before = {
        "describe": _raise(
            AudioTapNotFoundError("Audio tap 123 is no longer available.")
        )
    }
    recorder.stop()

    assert recorder.needs_cleanup is False
    assert tap.released
    assert _names(tmp_path) == []


def test_close_stops_the_recording_and_saves_it(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))

    recorder.close()

    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def test_close_does_nothing_when_there_is_nothing_to_stop(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)

    recorder.close()

    assert tap.opened == []
    assert _names(tmp_path) == []

    recorder.start()
    tap.deliver(_silence(2))
    recorder.close()
    recorder.close()

    assert _saved_frames(output_path) == 2
    # close() does not retire the recorder. The next start() records as usual.
    recorder.start()
    tap.deliver(_silence(3))
    recorder.stop()
    assert _saved_frames(output_path) == 3


def test_close_raises_what_stop_would_raise_and_can_be_retried(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    failure = OSError("close failed")
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    tap.before["close"] = _raise(failure)

    with pytest.raises(OSError, match="close failed") as raised:
        recorder.close()

    assert raised.value is failure
    assert failure.__notes__[0] == "Failed to stop recording cleanly"
    assert recorder.needs_cleanup is True
    assert _saved_frames(output_path) == 2

    del tap.before["close"]
    recorder.close()

    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def test_close_is_refused_inside_on_buffer(simulate: _Simulator) -> None:
    refusals: list[str] = []
    recorder: AudioRecorder

    def on_buffer(buffer: AudioBuffer) -> None:
        del buffer
        try:
            recorder.close()
        except RuntimeError as exc:
            refusals.append(str(exc))

    recorder, tap = simulate(on_buffer=on_buffer)
    recorder.start()
    tap.deliver(_silence(2))
    _wait_until(lambda: len(refusals) == 1)

    # Note: the message names stop() even though on_buffer called close().
    assert refusals == [
        "Cannot call AudioRecorder.stop() from an on_buffer callback; signal "
        "the owning thread with threading.Event and call stop() there instead"
    ]
    assert recorder.is_recording is True
    assert recorder.capture_failed is False
    recorder.close()


def test_with_statement_records_for_as_long_as_its_block_runs(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)

    with recorder as entered:
        assert entered is recorder
        assert recorder.is_recording is True
        tap.deliver(_silence(2))

    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def _record_in_a_block_that_raises(
    recorder: AudioRecorder, tap: _SimulatedTap, error: BaseException
) -> None:
    with recorder:
        tap.deliver(_silence(2))
        raise error


@pytest.mark.parametrize("error_type", [ValueError, KeyboardInterrupt])
def test_with_statement_saves_the_recording_when_its_block_raises(
    simulate: _Simulator,
    tmp_path: Path,
    error_type: type[BaseException],
) -> None:
    output_path = tmp_path / "recording.wav"
    error = error_type("block failed")
    recorder, tap = simulate(output_path)

    with pytest.raises(error_type) as raised:
        _record_in_a_block_that_raises(recorder, tap, error)

    assert raised.value is error
    assert not hasattr(error, "__notes__")
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def test_with_statement_raises_the_error_from_its_block_when_close_also_fails(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    error = ValueError("block failed")
    recorder, tap = simulate(output_path)
    tap.before["close"] = _raise(OSError("close failed"))

    with pytest.raises(ValueError, match="block failed") as raised:
        _record_in_a_block_that_raises(recorder, tap, error)

    assert raised.value is error
    (note,) = error.__notes__
    assert note.startswith("Cleanup failure while exiting recorder:\n")
    assert "OSError: close failed\nFailed to stop recording cleanly" in note
    assert recorder.needs_cleanup is True

    del tap.before["close"]
    recorder.close()

    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def test_with_statement_raises_the_error_from_close_when_its_block_succeeds(
    simulate: _Simulator, tmp_path: Path
) -> None:
    failure = OSError("device stop failed")
    recorder, tap = simulate(tmp_path / "recording.wav")

    with pytest.raises(OSError, match="device stop failed") as raised, recorder:
        tap.before["stop"] = _raise(failure)

    assert raised.value is failure
    assert failure.__notes__ == ["Failed to stop recording cleanly"]
    assert recorder.needs_cleanup is False
    assert _names(tmp_path) == []


def test_with_statement_does_not_run_its_block_when_start_fails(
    simulate: _Simulator, tmp_path: Path
) -> None:
    failure = OSError("device start failed")
    recorder, tap = simulate(tmp_path / "recording.wav")
    tap.before["start"] = _raise(failure)
    block_ran = False

    with pytest.raises(OSError, match="device start failed") as raised, recorder:
        block_ran = True

    assert raised.value is failure
    assert block_ran is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _names(tmp_path) == []


def test_start_and_stop_work_off_the_main_thread(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    errors: list[BaseException] = []

    def record() -> None:
        try:
            recorder.start()
            tap.deliver(_silence(2))
            recorder.stop()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=record)
    thread.start()
    thread.join(timeout=5)

    assert errors == []
    assert _saved_frames(output_path) == 2


def test_wait_for_capture_failure_wakes_a_thread_that_is_waiting(
    simulate: _Simulator,
) -> None:
    def on_buffer(buffer: AudioBuffer) -> None:
        del buffer
        raise ValueError("boom")

    recorder, tap = simulate(on_buffer=on_buffer)
    recorder.start()
    results: list[bool] = []
    waiter = threading.Thread(
        target=lambda: results.append(recorder.wait_for_capture_failure())
    )
    waiter.start()
    waiter.join(timeout=0.05)
    assert waiter.is_alive()

    tap.deliver(_silence(1))
    waiter.join(timeout=5)

    assert results == [True]
    # Waiting doesn't stop the recorder.
    assert recorder.is_recording is True
    with pytest.raises(RuntimeError):
        recorder.stop()


def test_frames_recorded_never_decreases_while_another_thread_reads_it(
    simulate: _Simulator,
) -> None:
    recorder, tap = simulate(on_buffer=_ignore)
    recorder.start()

    def deliver_buffers() -> None:
        for _ in range(200):
            tap.deliver(_silence(1))

    device = threading.Thread(target=deliver_buffers)
    device.start()
    observed: list[int] = []
    while device.is_alive():
        observed.append(recorder.frames_recorded)
    device.join()
    recorder.stop()
    observed.append(recorder.frames_recorded)

    assert observed == sorted(observed)
    assert observed[-1] == 200


def test_stop_is_refused_while_another_thread_is_stopping(
    simulate: _Simulator, tmp_path: Path
) -> None:
    output_path = tmp_path / "recording.wav"
    in_callback = threading.Event()
    release = threading.Event()

    def on_buffer(buffer: AudioBuffer) -> None:
        del buffer
        in_callback.set()
        release.wait(timeout=5)

    recorder, tap = simulate(output_path, on_buffer)
    recorder.start()
    tap.deliver(_silence(2))
    assert in_callback.wait(timeout=5)
    stopping = threading.Thread(target=recorder.stop)
    stopping.start()
    # stop() clears is_recording as it begins, then waits for on_buffer.
    _wait_until(lambda: not recorder.is_recording)

    with pytest.raises(RuntimeError) as second_stop:
        recorder.stop()
    # Note: needs_cleanup is already true while the other stop() is running,
    # so start() reports pending cleanup instead of a stop in progress.
    with pytest.raises(RuntimeError) as start:
        recorder.start()

    assert str(second_stop.value) == "Recorder is already starting or stopping"
    assert str(start.value) == (
        "Recorder has pending cleanup; call stop() before restarting"
    )
    release.set()
    stopping.join(timeout=5)
    assert recorder.needs_cleanup is False
    assert _saved_frames(output_path) == 2


def test_start_and_stop_are_refused_while_another_thread_is_starting(
    simulate: _Simulator,
) -> None:
    entered = threading.Event()
    release = threading.Event()

    def hold() -> None:
        entered.set()
        release.wait(timeout=5)

    recorder, tap = simulate(on_buffer=_ignore)
    tap.before["start"] = hold
    starting = threading.Thread(target=recorder.start)
    starting.start()
    assert entered.wait(timeout=5)

    with pytest.raises(RuntimeError) as start:
        recorder.start()
    with pytest.raises(RuntimeError) as stop:
        recorder.stop()

    assert str(start.value) == "Recorder is already starting or stopping"
    assert str(stop.value) == "Recorder is already starting or stopping"
    release.set()
    starting.join(timeout=5)
    assert recorder.is_recording is True
    recorder.stop()


def test_start_is_refused_while_another_thread_is_opening_the_capture(
    simulate: _Simulator,
) -> None:
    entered = threading.Event()
    release = threading.Event()

    def hold() -> None:
        entered.set()
        release.wait(timeout=5)

    recorder, tap = simulate(on_buffer=_ignore)
    tap.before["open"] = hold
    starting = threading.Thread(target=recorder.start)
    starting.start()
    assert entered.wait(timeout=5)

    # Note: needs_cleanup is already true this early in the other start(),
    # so a second start() reports pending cleanup instead of a start in
    # progress.
    assert recorder.needs_cleanup is True
    with pytest.raises(RuntimeError) as start:
        recorder.start()

    assert str(start.value) == (
        "Recorder has pending cleanup; call stop() before restarting"
    )
    release.set()
    starting.join(timeout=5)
    assert recorder.is_recording is True
    recorder.stop()


def test_ctrl_c_during_start_undoes_the_start_before_it_is_raised(
    simulate: _Simulator,
    tmp_path: Path,
    ctrl_c: CtrlC,
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"earlier recording")
    recorder, tap = simulate(output_path)
    tap.before["start"] = ctrl_c.send

    with pytest.raises(KeyboardInterrupt) as raised:
        recorder.start()

    assert not hasattr(raised.value, "__notes__")
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert tap.watches == []
    assert output_path.read_bytes() == b"earlier recording"
    assert _names(tmp_path) == ["recording.wav"]

    # The next recording is saved as usual.
    del tap.before["start"]
    recorder.start()
    tap.deliver(_silence(2))
    recorder.stop()
    assert _saved_frames(output_path) == 2


def test_second_ctrl_c_during_start_is_raised_while_the_start_is_still_undone(
    simulate: _Simulator,
    tmp_path: Path,
    ctrl_c: CtrlC,
) -> None:
    recorder, tap = simulate(tmp_path / "recording.wav")

    def press_twice() -> None:
        ctrl_c.send()
        ctrl_c.send()

    tap.before["start"] = press_twice

    with pytest.raises(KeyboardInterrupt):
        recorder.start()

    # The next call waits for the start and its undo, which are still running.
    with pytest.raises(RuntimeError, match=_exactly("Not recording")):
        recorder.stop()
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _names(tmp_path) == []


def test_ctrl_c_during_stop_saves_the_recording_before_it_is_raised(
    simulate: _Simulator,
    tmp_path: Path,
    ctrl_c: CtrlC,
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    tap.before["stop"] = ctrl_c.send

    with pytest.raises(KeyboardInterrupt) as raised:
        recorder.stop()

    assert not hasattr(raised.value, "__notes__")
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def test_ctrl_c_during_close_saves_the_recording_before_it_is_raised(
    simulate: _Simulator,
    tmp_path: Path,
    ctrl_c: CtrlC,
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    tap.before["stop"] = ctrl_c.send

    with pytest.raises(KeyboardInterrupt) as raised:
        recorder.close()

    assert not hasattr(raised.value, "__notes__")
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def test_with_statement_raises_ctrl_c_from_close_although_its_block_raised(
    simulate: _Simulator,
    tmp_path: Path,
    ctrl_c: CtrlC,
) -> None:
    output_path = tmp_path / "recording.wav"
    error = ValueError("block failed")
    recorder, tap = simulate(output_path)
    tap.before["stop"] = ctrl_c.send

    with pytest.raises(KeyboardInterrupt) as raised:
        _record_in_a_block_that_raises(recorder, tap, error)

    assert raised.value.__context__ is error
    assert not hasattr(error, "__notes__")
    assert recorder.needs_cleanup is False
    assert tap.released
    assert _saved_frames(output_path) == 2


def test_second_ctrl_c_during_stop_is_raised_while_stop_is_still_running(
    simulate: _Simulator,
    tmp_path: Path,
    ctrl_c: CtrlC,
) -> None:
    output_path = tmp_path / "recording.wav"
    in_callback = threading.Event()
    release = threading.Event()

    def on_buffer(buffer: AudioBuffer) -> None:
        del buffer
        in_callback.set()
        release.wait(timeout=5)

    def press_twice() -> None:
        # stop() clears is_recording as it begins, then waits for on_buffer,
        # so both Ctrl-Cs arrive while it is blocked.
        _wait_until(lambda: not recorder.is_recording)
        ctrl_c.send()
        ctrl_c.send()

    recorder, tap = simulate(output_path, on_buffer)
    recorder.start()
    tap.deliver(_silence(2))
    assert in_callback.wait(timeout=5)
    presses = threading.Thread(target=press_twice)
    presses.start()

    with pytest.raises(KeyboardInterrupt):
        recorder.stop()

    presses.join(timeout=5)
    assert not output_path.exists()
    release.set()
    # The next call waits for the stop that is still running.
    with pytest.raises(RuntimeError, match=_exactly("Not recording")):
        recorder.stop()
    assert recorder.needs_cleanup is False
    assert _saved_frames(output_path) == 2


def test_other_signal_handler_exceptions_are_held_like_ctrl_c(
    simulate: _Simulator,
    tmp_path: Path,
    ctrl_c: CtrlC,
) -> None:
    output_path = tmp_path / "recording.wav"
    recorder, tap = simulate(output_path)
    recorder.start()
    tap.deliver(_silence(2))
    ctrl_c.exception = SystemExit
    tap.before["stop"] = ctrl_c.send

    with pytest.raises(SystemExit):
        recorder.stop()

    assert recorder.needs_cleanup is False
    assert _saved_frames(output_path) == 2


def test_ctrl_c_reports_a_stop_that_also_failed(
    simulate: _Simulator,
    tmp_path: Path,
    ctrl_c: CtrlC,
) -> None:
    recorder, tap = simulate(tmp_path / "recording.wav")
    recorder.start()

    def press_and_fail() -> None:
        ctrl_c.send()
        raise OSError("device stop failed")

    tap.before["stop"] = press_and_fail

    with pytest.raises(KeyboardInterrupt) as raised:
        recorder.stop()

    (note,) = raised.value.__notes__
    assert note.startswith("The interrupted call also failed:\n")
    assert "OSError: device stop failed" in note
    assert recorder.needs_cleanup is False
    assert _names(tmp_path) == []


def test_ctrl_c_reports_a_start_it_could_not_undo(
    simulate: _Simulator,
    tmp_path: Path,
    ctrl_c: CtrlC,
) -> None:
    recorder, tap = simulate(tmp_path / "recording.wav")
    tap.before["start"] = ctrl_c.send
    tap.before["stop"] = _raise(OSError("device stop failed"))

    with pytest.raises(KeyboardInterrupt) as raised:
        recorder.start()

    (note,) = raised.value.__notes__
    assert note.startswith("Failed to undo the interrupted call:\n")
    assert "OSError: device stop failed" in note
    assert recorder.is_recording is False
    assert recorder.needs_cleanup is False
    assert _names(tmp_path) == []
