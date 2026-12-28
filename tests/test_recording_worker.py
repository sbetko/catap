"""Tests for the queue and writer thread behind each recorder track."""

from __future__ import annotations

import contextlib
import os
import re
import stat
import struct
import threading
import wave
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import catap._recording_worker as worker_module
from _fakes import enqueue_audio
from catap._native_coreaudio import NativeAudioChunk
from catap.audio_buffer import (
    AudioBuffer as PublicAudioBuffer,
    AudioStreamFormat,
    SampleType,
)

_tracked_workers: list[worker_module._AudioWorker] = []


def _make_worker(
    *,
    capture_failure_event: threading.Event | None = None,
) -> worker_module._AudioWorker:
    worker = worker_module._AudioWorker(0, capture_failure_event or threading.Event())
    _tracked_workers.append(worker)
    return worker


def _make_worker_config(
    *,
    output_path: Path | None = None,
    on_buffer: Callable[[PublicAudioBuffer], None] | None = None,
    max_pending_buffers: int = 256,
    sample_rate: float = 44_100.0,
    num_channels: int = 2,
    bits_per_sample: int = 16,
    sample_type: SampleType | None = None,
    output_bits_per_sample: int | None = None,
    convert_float_output: bool = False,
) -> worker_module._WorkerConfig:
    if output_bits_per_sample is None:
        output_bits_per_sample = bits_per_sample
    if sample_type is None:
        sample_type = "float" if convert_float_output else "signed_integer"

    return worker_module._WorkerConfig(
        output_path=output_path,
        on_buffer=on_buffer,
        max_pending_buffers=max_pending_buffers,
        stream_format=AudioStreamFormat(
            sample_rate=sample_rate,
            num_channels=num_channels,
            bits_per_sample=bits_per_sample,
            sample_type=sample_type,
            format_id="lpcm",
        ),
        output_bits_per_sample=output_bits_per_sample,
        convert_float_output=convert_float_output,
    )


@pytest.fixture(autouse=True)
def _stop_leaked_workers() -> Iterator[None]:
    """Stop workers a failed test left running so they cannot outlive it."""
    yield
    while _tracked_workers:
        worker = _tracked_workers.pop()
        with contextlib.suppress(BaseException):
            thread = worker.thread
            if thread is not None and thread.is_alive():
                worker.finish()


def _finish(worker: worker_module._AudioWorker) -> Path:
    """Finish a worker, assert no errors, and return its partial path."""
    errors, file = worker.finish()
    assert errors == []
    assert file is not None
    return file.partial_path


def test_writer_streams_float_audio_to_wav(tmp_path) -> None:
    worker = _make_worker()
    config = _make_worker_config(
        output_path=tmp_path / "recording.wav",
        sample_rate=48_000,
        num_channels=2,
        bits_per_sample=32,
        output_bits_per_sample=16,
        convert_float_output=True,
    )

    worker.start(config)
    data = struct.pack("<4f", 0.5, -0.5, 1.0, -1.0)
    assert enqueue_audio(worker, data, 2) is True
    path = _finish(worker)

    with wave.open(str(path), "rb") as wav_file:
        assert wav_file.getframerate() == 48_000
        assert wav_file.getnchannels() == 2
        assert wav_file.getsampwidth() == 2
        samples = struct.unpack("<4h", wav_file.readframes(2))

    assert samples == (16384, -16384, 32767, -32768)


def test_writer_preserves_int16_audio(tmp_path) -> None:
    worker = _make_worker()
    config = _make_worker_config(
        output_path=tmp_path / "recording.wav",
        sample_rate=44_100,
        num_channels=1,
        bits_per_sample=16,
    )

    worker.start(config)
    data = struct.pack("<3h", 100, -200, 300)
    assert enqueue_audio(worker, data, 3) is True
    path = _finish(worker)

    with wave.open(str(path), "rb") as wav_file:
        assert wav_file.getframerate() == 44_100
        assert wav_file.getnchannels() == 1
        assert wav_file.getsampwidth() == 2
        samples = struct.unpack("<3h", wav_file.readframes(3))

    assert samples == (100, -200, 300)


def test_worker_queues_owned_audio_bytes_for_non_realtime_producers() -> None:
    seen: list[PublicAudioBuffer] = []
    worker = _make_worker()
    config = _make_worker_config(on_buffer=lambda buffer: seen.append(buffer))
    worker.start(config)

    assert enqueue_audio(worker, b"\x01\x02\x03\x04", 2, 123.5) is True

    assert worker.finish() == ([], None)

    assert len(seen) == 1
    assert seen[0].data == b"\x01\x02\x03\x04"
    assert seen[0].frame_count == 2
    assert seen[0].input_sample_time == 123.5


def test_start_worker_raises_cleanly_for_missing_output_directory(tmp_path) -> None:
    output_path = tmp_path / "missing" / "recording.wav"
    worker = _make_worker()
    config = _make_worker_config(output_path=output_path)

    with pytest.raises(FileNotFoundError):
        worker.start(config)

    assert worker.wav_file is None
    assert worker.output_file is None


def test_worker_invokes_callback_off_thread() -> None:
    callback_threads: list[str] = []
    callback_event = threading.Event()

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        callback_threads.append(threading.current_thread().name)
        assert buffer.data == b"\x01\x02"
        assert buffer.frame_count == 1
        assert buffer.byte_count == 2
        assert buffer.duration_seconds == pytest.approx(1 / 44_100)
        assert buffer.format.format_id == "lpcm"
        assert buffer.format.bytes_per_frame == 4
        assert buffer.format.is_signed_integer is True
        assert buffer.format.is_float is False
        assert buffer.input_sample_time is None
        callback_event.set()

    worker = _make_worker()
    config = _make_worker_config(on_buffer=on_buffer)
    worker.start(config)

    assert enqueue_audio(worker, b"\x01\x02", 1) is True
    assert callback_event.wait(timeout=1)

    assert worker.finish() == ([], None)

    assert callback_threads == ["catap-audio-worker"]


def test_worker_exposes_input_sample_time_and_reuses_stream_format() -> None:
    received: list[PublicAudioBuffer] = []
    callback_event = threading.Event()

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        received.append(buffer)
        if len(received) == 2:
            callback_event.set()

    worker = _make_worker()
    config = _make_worker_config(
        on_buffer=on_buffer,
        sample_rate=48_000,
        bits_per_sample=32,
        sample_type="float",
        max_pending_buffers=4,
    )
    worker.start(config)

    for payload in (b"\x01\x02\x03\x04", b"\x05\x06\x07\x08"):
        assert enqueue_audio(worker, payload, 1, 200.5) is True

    assert callback_event.wait(timeout=1)
    assert worker.finish() == ([], None)

    assert [buffer.data for buffer in received] == [
        b"\x01\x02\x03\x04",
        b"\x05\x06\x07\x08",
    ]
    assert all(isinstance(buffer.data, bytes) for buffer in received)
    assert received[0].format is received[1].format
    assert received[0].format.format_id == "lpcm"
    assert received[0].format.is_float is True
    assert received[0].format.bytes_per_frame == 8
    assert received[0].input_sample_time == 200.5


def test_worker_thread_is_daemon() -> None:
    worker = _make_worker()
    config = _make_worker_config(on_buffer=lambda buffer: None)
    worker.start(config)

    assert worker.thread is not None
    assert worker.thread.daemon is True

    assert worker.finish() == ([], None)


@pytest.mark.parametrize(
    ("umask", "expected_mode"),
    [(0o022, 0o644), (0o077, 0o600)],
    ids=["umask-022", "umask-077"],
)
def test_worker_creates_its_file_with_umask_permissions(
    tmp_path, umask: int, expected_mode: int
) -> None:
    # The partial file is renamed into place, so it should respect umask
    # like open() instead of getting mkstemp's 0o600 mode.
    worker = _make_worker()
    previous_umask = os.umask(umask)
    try:
        worker.start(_make_worker_config(output_path=tmp_path / "recording.wav"))
        path = _finish(worker)
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(path.stat().st_mode) == expected_mode


def test_worker_copies_permissions_of_file_it_will_replace(tmp_path) -> None:
    # Overwriting an existing file should preserve its permissions.
    output_path = tmp_path / "recording.wav"
    output_path.touch()
    output_path.chmod(0o640)
    worker = _make_worker()

    worker.start(_make_worker_config(output_path=output_path))
    path = _finish(worker)

    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_worker_start_rejects_directory_output_path(tmp_path) -> None:
    # The partial file can't be renamed over a directory, so without this
    # check the failure wouldn't surface until stop().
    output_path = tmp_path / "recording.wav"
    output_path.mkdir()
    worker = _make_worker()

    with pytest.raises(IsADirectoryError):
        worker.start(_make_worker_config(output_path=output_path))

    assert list(tmp_path.iterdir()) == [output_path]


@pytest.mark.parametrize("both", [False, True], ids=["no-output", "two-outputs"])
def test_worker_requires_one_destination(tmp_path: Path, both: bool) -> None:
    worker = _make_worker()
    config = _make_worker_config(
        output_path=tmp_path / "recording.wav" if both else None,
        on_buffer=(lambda _: None) if both else None,
    )
    with pytest.raises(ValueError, match="exactly one output"):
        worker.start(config)
    assert not worker.needs_cleanup
    assert not list(tmp_path.iterdir())


def test_worker_rejects_double_start(tmp_path) -> None:
    worker = _make_worker()
    config = _make_worker_config(output_path=tmp_path / "recording.wav")
    worker.start(config)

    with pytest.raises(RuntimeError, match="Worker already started"):
        worker.start(config)

    _finish(worker)


def test_finish_reports_dropped_audio_when_worker_queue_overflows() -> None:
    callback_started = threading.Event()
    allow_callback_to_finish = threading.Event()

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        del buffer
        callback_started.set()
        assert allow_callback_to_finish.wait(timeout=1)

    event = threading.Event()
    callbacks = worker_module._WorkerGroup("callback", event)
    callbacks.start_track(
        0, _make_worker_config(on_buffer=on_buffer, max_pending_buffers=1)
    )
    errors: list[BaseException] = []
    try:
        assert callbacks.enqueue([NativeAudioChunk(b"\x00\x01", 1, None)])
        assert callback_started.wait(timeout=1)
        assert not callbacks.enqueue([NativeAudioChunk(b"\x02\x03" * 2, 2, None)])
        assert event.is_set()
    finally:
        allow_callback_to_finish.set()
        callbacks.finish(errors, {})
    [error] = errors
    assert type(error) is RuntimeError
    assert str(error).startswith("Dropped 1 callback buffer(s) (2 frame(s))")


def test_finish_returns_the_file_and_releases_the_worker(tmp_path) -> None:
    output_path = tmp_path / "recording.wav"
    worker = _make_worker()
    config = _make_worker_config(
        output_path=output_path, num_channels=1, bits_per_sample=16
    )
    worker.start(config)
    data = struct.pack("<3h", 100, -200, 300)
    assert enqueue_audio(worker, data, 3) is True
    assert worker.needs_cleanup is True

    errors, file = worker.finish()

    assert errors == []
    assert file is not None
    assert file.final_path == output_path
    assert file.frame_count == 3
    assert re.fullmatch(r"recording\.wav\.[0-9a-f]{8}\.partial", file.partial_path.name)
    assert list(tmp_path.iterdir()) == [file.partial_path]
    with wave.open(str(file.partial_path), "rb") as wav_file:
        assert wav_file.readframes(3) == data
    assert worker.needs_cleanup is False
    assert worker.finish() == ([], None)

    # The worker can run again, and does not reuse the first file.
    worker.start(config)
    assert _finish(worker) != file.partial_path


def test_start_worker_failure_closes_resources_without_join(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _FailingThread:
        def __init__(
            self,
            *,
            target: object,
            args: tuple[object, ...],
            name: str,
            daemon: bool,
        ) -> None:
            del target, args, name
            calls.append("init")
            self.daemon = daemon

        def start(self) -> None:
            calls.append("start")
            raise RuntimeError("thread start failed")

        def join(self) -> None:
            raise AssertionError("join should not be called")

        def is_alive(self) -> bool:
            return False

    monkeypatch.setattr(worker_module.threading, "Thread", _FailingThread)

    worker = _make_worker()
    config = _make_worker_config(output_path=tmp_path / "recording.wav")

    with pytest.raises(RuntimeError, match="thread start failed"):
        worker.start(config)

    assert calls == ["init", "start"]
    assert worker.thread is None
    assert worker.output_file is None
    assert worker.wav_file is None
    assert worker.pcm_converter is None
    assert list(tmp_path.iterdir()) == []


def test_worker_start_does_not_unlink_a_replacement_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _make_worker()
    moved = tmp_path / "moved.wav"

    def fail_after_replacement(*args: object, **kwargs: object) -> None:
        (partial,) = tmp_path.glob("*.partial")
        partial.rename(moved)
        partial.write_bytes(b"unrelated")
        raise OSError("header failed")

    monkeypatch.setattr(worker_module, "_WavWriter", fail_after_replacement)
    with pytest.raises(OSError, match="header failed") as raised:
        worker.start(_make_worker_config(output_path=tmp_path / "recording.wav"))

    assert "Partial file was replaced" in raised.value.__notes__[0]
    (partial,) = tmp_path.glob("*.partial")
    assert partial.read_bytes() == b"unrelated"
    assert moved.read_bytes() == b""
    assert not worker.needs_cleanup


def test_worker_start_preserves_primary_when_unlink_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened_fds: list[int] = []
    real_open = Path.open
    worker = _make_worker()

    def _record_open(path: Path, mode: str, *, buffering: int) -> Any:
        file = real_open(path, mode, buffering=buffering)
        opened_fds.append(file.fileno())
        return file

    def _fail_converter(*formats: object) -> Any:
        del formats
        raise OSError("Failed to create AudioConverter: status -50")

    def _fail_unlink(path: Path, missing_ok: bool = False) -> None:
        del path, missing_ok
        raise PermissionError("startup unlink denied")

    monkeypatch.setattr(Path, "open", _record_open)
    monkeypatch.setattr(worker_module, "PcmAudioConverter", _fail_converter)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", _fail_unlink)
        with pytest.raises(OSError, match="Failed to create Audio") as exc_info:
            worker.start(
                _make_worker_config(
                    output_path=tmp_path / "recording.wav",
                    bits_per_sample=32,
                    output_bits_per_sample=16,
                    convert_float_output=True,
                )
            )

    assert len(opened_fds) == 1
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(opened_fds[0])
    assert any(
        "Cleanup failure while starting worker thread" in note
        and "startup unlink denied" in note
        for note in exc_info.value.__notes__
    )
    assert worker.needs_cleanup is False
    assert len(list(tmp_path.glob("recording.wav.*.partial"))) == 1


def test_worker_keeps_writing_after_system_exit_from_callback(
    tmp_path,
) -> None:
    callback_seen = threading.Event()

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        del buffer
        callback_seen.set()
        raise SystemExit("callback requested exit")

    failure = threading.Event()
    writers = worker_module._WorkerGroup("WAV", failure)
    callbacks = worker_module._WorkerGroup("callback", failure)
    writers.start_track(0, _make_worker_config(output_path=tmp_path / "recording.wav"))
    errors: list[BaseException] = []
    files: dict[int, worker_module._PartialFile] = {}
    try:
        callbacks.start_track(0, _make_worker_config(on_buffer=on_buffer))
        for index in (0, 4):
            group = [NativeAudioChunk(bytes(range(index, index + 4)), 1, None)]
            assert writers.enqueue(group)
            assert callbacks.enqueue(group)
            assert callback_seen.wait(timeout=1)
    finally:
        writers.finish(errors, files)
        callbacks.finish(errors, files)
    [error] = errors
    assert type(error) is RuntimeError
    assert str(error) == "Audio buffer callback failed: callback requested exit"
    assert isinstance(error.__cause__, SystemExit)
    assert files[0].frame_count == 2


def test_worker_records_keyboard_interrupt_from_converter(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _make_worker()
    worker.start(
        _make_worker_config(
            output_path=tmp_path / "recording.wav",
            sample_rate=48_000,
            bits_per_sample=32,
            output_bits_per_sample=16,
            convert_float_output=True,
        )
    )
    converter = worker.pcm_converter
    assert converter is not None

    def _interrupt_conversion(data: object) -> None:
        del data
        raise KeyboardInterrupt("conversion interrupted")

    monkeypatch.setattr(converter, "convert", _interrupt_conversion)
    assert enqueue_audio(worker, struct.pack("<2f", 0.5, -0.5), 1)

    [error], file = worker.finish()

    assert type(error) is OSError
    assert str(error) == "Failed to write WAV data: conversion interrupted"
    assert isinstance(error.__cause__, KeyboardInterrupt)
    assert file is not None
    assert file.frame_count == 0


def test_callback_failure_wakes_owner_and_keeps_its_cause() -> None:
    callback_seen = threading.Event()
    capture_failure = threading.Event()

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        del buffer
        callback_seen.set()
        raise ValueError("boom")

    worker = _make_worker(capture_failure_event=capture_failure)
    config = _make_worker_config(on_buffer=on_buffer)
    worker.start(config)

    assert enqueue_audio(worker, b"\x01\x02", 1) is True
    assert callback_seen.wait(timeout=1)
    assert capture_failure.wait(timeout=1)

    [error], _ = worker.finish()

    assert type(error) is RuntimeError
    assert str(error) == "Audio buffer callback failed: boom"
    assert isinstance(error.__cause__, ValueError)


def test_unexpected_worker_failure_wakes_owner_and_is_retained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture_failure = threading.Event()

    def fail_accepted_frames(num_frames: int) -> None:
        del num_frames
        raise SystemExit("accepted-frame bookkeeping failed")

    worker = _make_worker(capture_failure_event=capture_failure)
    monkeypatch.setattr(worker, "_record_accepted_frames", fail_accepted_frames)
    worker.start(_make_worker_config(on_buffer=lambda buffer: None))

    assert enqueue_audio(worker, b"\x01\x02", 1) is True
    assert capture_failure.wait(timeout=1)

    [error], _ = worker.finish()

    assert type(error) is RuntimeError
    assert str(error).startswith("Worker thread failed: ")
    assert isinstance(error.__cause__, SystemExit)


def test_write_failure_wakes_owner_and_keeps_its_cause(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture_failure = threading.Event()
    worker = _make_worker(capture_failure_event=capture_failure)
    config = _make_worker_config(
        output_path=tmp_path / "recording.wav",
        sample_rate=48_000,
        num_channels=2,
        bits_per_sample=32,
        output_bits_per_sample=16,
        convert_float_output=True,
    )
    worker.start(config)

    assert worker.wav_file is not None

    def _fail_write(_data: object) -> None:
        raise ValueError("disk full")

    monkeypatch.setattr(worker.wav_file, "writeframesraw", _fail_write)

    data = struct.pack("<4f", 0.5, -0.5, 1.0, -1.0)
    assert enqueue_audio(worker, data, 2) is True
    assert capture_failure.wait(timeout=1)

    [error], _ = worker.finish()

    assert type(error) is OSError
    assert str(error) == "Failed to write WAV data: disk full"
    assert isinstance(error.__cause__, ValueError)


def test_file_whose_header_cannot_be_finalized_still_counts_its_frames(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _make_worker()
    config = _make_worker_config(output_path=tmp_path / "recording.wav")
    worker.start(config)

    assert worker.wav_file is not None
    wav_file = worker.wav_file
    assert enqueue_audio(worker, bytes(8), 2) is True

    def _fail_close() -> None:
        raise ValueError("close failed")

    monkeypatch.setattr(wav_file, "close", _fail_close)

    [error], file = worker.finish()

    assert type(error) is OSError
    assert str(error) == "Failed to finalize WAV file: close failed"
    assert isinstance(error.__cause__, ValueError)
    assert file is not None
    assert file.frame_count == 2
