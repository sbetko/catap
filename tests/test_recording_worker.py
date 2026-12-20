"""Tests for the queue and writer thread behind each recorder track."""

from __future__ import annotations

import contextlib
import os
import stat
import struct
import threading
import wave
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import catap._recording_worker as worker_module
from catap.audio_buffer import (
    AudioBuffer as PublicAudioBuffer,
    AudioStreamFormat,
    SampleType,
)

_tracked_workers: list[worker_module._AudioWorker] = []


def _make_worker(
    *,
    record_accepted_frames: Callable[[int], None] | None = None,
    record_dropped_frames: Callable[[int], None] | None = None,
    consume_dropped_stats: Callable[[], tuple[int, int]] | None = None,
    capture_failure_event: threading.Event | None = None,
) -> worker_module._AudioWorker:
    worker = worker_module._AudioWorker(
        record_accepted_frames=(
            (lambda num_frames: None)
            if record_accepted_frames is None
            else record_accepted_frames
        ),
        record_dropped_frames=(
            (lambda num_frames: None)
            if record_dropped_frames is None
            else record_dropped_frames
        ),
        consume_dropped_stats=(
            (lambda: (0, 0)) if consume_dropped_stats is None else consume_dropped_stats
        ),
        capture_failure_event=capture_failure_event,
    )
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
                worker.stop(publish=False)


def test_writer_streams_float_audio_to_wav(tmp_path) -> None:
    output_path = tmp_path / "recording.wav"
    worker = _make_worker()
    config = _make_worker_config(
        output_path=output_path,
        sample_rate=48_000,
        num_channels=2,
        bits_per_sample=32,
        output_bits_per_sample=16,
        convert_float_output=True,
    )

    worker.start(config)
    data = struct.pack("<4f", 0.5, -0.5, 1.0, -1.0)
    assert worker.enqueue_audio_bytes(data, 2) is True
    worker.stop()

    with wave.open(str(output_path), "rb") as wav_file:
        assert wav_file.getframerate() == 48_000
        assert wav_file.getnchannels() == 2
        assert wav_file.getsampwidth() == 2
        samples = struct.unpack("<4h", wav_file.readframes(2))

    assert samples == (16384, -16384, 32767, -32768)


def test_writer_preserves_int16_audio(tmp_path) -> None:
    output_path = tmp_path / "recording.wav"
    worker = _make_worker()
    config = _make_worker_config(
        output_path=output_path,
        sample_rate=44_100,
        num_channels=1,
        bits_per_sample=16,
    )

    worker.start(config)
    data = struct.pack("<3h", 100, -200, 300)
    assert worker.enqueue_audio_bytes(data, 3) is True
    worker.stop()

    with wave.open(str(output_path), "rb") as wav_file:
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

    assert worker.enqueue_audio_bytes(b"\x01\x02\x03\x04", 2, 123.5) is True

    worker.stop()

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

    assert worker.enqueue_audio_bytes(b"\x01\x02", 1) is True
    assert callback_event.wait(timeout=1)

    worker.stop()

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
        assert worker.enqueue_audio_bytes(payload, 1, 200.5) is True

    assert callback_event.wait(timeout=1)
    worker.stop()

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

    worker.stop()


@pytest.mark.parametrize(
    ("umask", "expected_mode"),
    [(0o022, 0o644), (0o077, 0o600)],
    ids=["umask-022", "umask-077"],
)
def test_worker_publishes_new_file_with_umask_permissions(
    tmp_path, umask: int, expected_mode: int
) -> None:
    # The staging file is renamed into place, so it should respect umask
    # like open() instead of getting mkstemp's 0o600 mode.
    output_path = tmp_path / "recording.wav"
    worker = _make_worker()
    previous_umask = os.umask(umask)
    try:
        worker.start(_make_worker_config(output_path=output_path))
        worker.stop()
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(output_path.stat().st_mode) == expected_mode


def test_worker_keeps_permissions_of_file_it_replaces(tmp_path) -> None:
    # Overwriting an existing file should preserve its permissions.
    output_path = tmp_path / "recording.wav"
    output_path.touch()
    output_path.chmod(0o640)
    worker = _make_worker()

    worker.start(_make_worker_config(output_path=output_path))
    worker.stop()

    assert stat.S_IMODE(output_path.stat().st_mode) == 0o640


def test_worker_start_rejects_directory_destination(tmp_path) -> None:
    # The staging file can't be renamed over a directory, so without this
    # check the failure wouldn't surface until stop().
    output_path = tmp_path / "recording.wav"
    output_path.mkdir()
    worker = _make_worker()

    with pytest.raises(IsADirectoryError):
        worker.start(_make_worker_config(output_path=output_path))

    assert list(tmp_path.iterdir()) == [output_path]


def test_worker_rejects_double_start(tmp_path) -> None:
    worker = _make_worker()
    config = _make_worker_config(output_path=tmp_path / "recording.wav")
    worker.start(config)

    with pytest.raises(RuntimeError, match="Audio worker already started"):
        worker.start(config)

    worker.stop()


def test_worker_rejects_stop_from_callback_without_poisoning_state() -> None:
    callback_finished = threading.Event()
    stop_errors: list[RuntimeError] = []
    worker = _make_worker()

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        del buffer
        try:
            worker.stop()
        except RuntimeError as exc:
            stop_errors.append(exc)
        finally:
            callback_finished.set()

    config = _make_worker_config(on_buffer=on_buffer)
    worker.start(config)

    assert worker.enqueue_audio_bytes(b"\x00\x01", 1)
    assert callback_finished.wait(timeout=1)
    assert len(stop_errors) == 1
    assert "signal the owning thread" in str(stop_errors[0])
    assert worker.thread is not None
    assert worker.thread.is_alive()

    worker.stop()
    worker.start(config)
    worker.stop()


def test_worker_cleanup_rejection_cannot_publish_on_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = tmp_path / "recording.wav"
    worker = _make_worker()
    worker.start(_make_worker_config(output_path=output_path))
    assert worker.enqueue_audio_bytes(b"\x00\x01", 1)
    real_discard = worker._discard_temporary_output
    monkeypatch.setattr(
        worker,
        "_discard_temporary_output",
        lambda state: OSError("temporary unlink failed"),
    )

    with pytest.raises(OSError, match="temporary unlink failed"):
        worker.stop(publish=False)

    assert worker.capture_is_invalid
    assert worker.needs_cleanup
    assert not output_path.exists()

    monkeypatch.setattr(worker, "_discard_temporary_output", real_discard)
    worker.stop()

    assert not output_path.exists()
    assert worker.needs_cleanup is False


def test_worker_drop_rejection_cannot_publish_on_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = tmp_path / "recording.wav"
    dropped_stats = [(1, 2), (0, 0)]
    worker = _make_worker(consume_dropped_stats=lambda: dropped_stats.pop(0))
    worker.start(_make_worker_config(output_path=output_path))
    assert worker.enqueue_audio_bytes(b"\x00\x01", 1)
    real_discard = worker._discard_temporary_output
    monkeypatch.setattr(
        worker,
        "_discard_temporary_output",
        lambda state: OSError("temporary unlink failed"),
    )

    with pytest.raises(RuntimeError, match="Dropped 1 audio buffer"):
        worker.stop()

    assert worker.capture_is_invalid
    assert worker.needs_cleanup
    assert not output_path.exists()

    monkeypatch.setattr(worker, "_discard_temporary_output", real_discard)
    worker.stop()

    assert not output_path.exists()
    assert worker.needs_cleanup is False


def test_stop_reports_dropped_audio_when_worker_queue_overflows() -> None:
    callback_started = threading.Event()
    allow_callback_to_finish = threading.Event()
    capture_failure = threading.Event()
    dropped_frames: list[int] = []

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        del buffer
        callback_started.set()
        assert allow_callback_to_finish.wait(timeout=1)

    worker = _make_worker(
        record_dropped_frames=dropped_frames.append,
        consume_dropped_stats=lambda: (len(dropped_frames), sum(dropped_frames)),
        capture_failure_event=capture_failure,
    )
    config = _make_worker_config(on_buffer=on_buffer, max_pending_buffers=1)
    worker.start(config)

    assert worker.enqueue_audio_bytes(b"\x00\x01", 1)
    assert callback_started.wait(timeout=1)
    assert not worker.enqueue_audio_bytes(b"\x02\x03", 2)
    assert capture_failure.is_set()

    allow_callback_to_finish.set()

    with pytest.raises(RuntimeError, match="Dropped 1 audio buffer") as exc_info:
        worker.stop()

    assert "2 frame(s)" in str(exc_info.value)
    assert config.max_pending_buffers == 1


def test_drain_then_publish_writes_wav(tmp_path) -> None:
    output_path = tmp_path / "recording.wav"
    worker = _make_worker()
    worker.start(
        _make_worker_config(
            output_path=output_path,
            sample_rate=44_100,
            num_channels=1,
            bits_per_sample=16,
        )
    )
    data = struct.pack("<3h", 100, -200, 300)
    assert worker.enqueue_audio_bytes(data, 3) is True

    assert worker.drain_and_collect() == []
    assert worker.thread is None
    assert worker.needs_cleanup is True

    worker.publish_staged_output()
    worker.complete_published_output()

    assert worker.needs_cleanup is False
    assert list(tmp_path.glob(".recording.wav.*.tmp")) == []
    with wave.open(str(output_path), "rb") as wav_file:
        samples = struct.unpack("<3h", wav_file.readframes(3))
    assert samples == (100, -200, 300)


def test_discard_output_removes_the_temporary_file(tmp_path) -> None:
    output_path = tmp_path / "recording.wav"
    worker = _make_worker()
    worker.start(_make_worker_config(output_path=output_path))
    assert worker.enqueue_audio_bytes(b"\x00\x01\x02\x03", 1) is True

    assert worker.drain_and_collect() == []
    worker.discard_output()

    assert worker.needs_cleanup is False
    assert not output_path.exists()
    assert list(tmp_path.glob(".recording.wav.*.tmp")) == []


def test_output_that_could_not_be_discarded_cannot_be_published(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_unlink(path: Path) -> None:
        del path
        raise PermissionError("unlink denied")

    worker = _make_worker()
    worker.start(_make_worker_config(output_path=tmp_path / "recording.wav"))
    assert worker.drain_and_collect() == []

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_unlink_path", _fail_unlink)
        with pytest.raises(OSError, match="unlink denied") as exc_info:
            worker.discard_output()

    assert str(exc_info.value) == "Failed to discard temporary WAV file: unlink denied"
    assert exc_info.value.__notes__ == ["Failed to finalize audio worker"]
    assert worker.needs_cleanup is True
    with pytest.raises(RuntimeError, match="Cannot publish audio worker output"):
        worker.publish_staged_output()

    worker.discard_output()

    assert worker.needs_cleanup is False
    assert list(tmp_path.iterdir()) == []


def test_drain_and_collect_reports_dropped_buffers(tmp_path) -> None:
    worker = _make_worker(consume_dropped_stats=lambda: (2, 5))
    worker.start(_make_worker_config(output_path=tmp_path / "recording.wav"))

    errors = worker.drain_and_collect()

    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    assert "Dropped 2 audio buffer(s)" in str(errors[0])
    assert "5 frame(s)" in str(errors[0])

    worker.discard_output()
    assert worker.needs_cleanup is False
    assert list(tmp_path.glob(".recording.wav.*.tmp")) == []


def test_discard_output_is_refused_before_the_worker_is_drained(tmp_path) -> None:
    worker = _make_worker()
    worker.start(_make_worker_config(output_path=tmp_path / "recording.wav"))

    with pytest.raises(RuntimeError, match="must be drained before discarding"):
        worker.discard_output()

    assert worker.needs_cleanup is True
    assert worker.drain_and_collect() == []
    worker.discard_output()
    assert worker.needs_cleanup is False


def test_keep_staged_output_releases_the_worker_and_leaves_its_file(tmp_path) -> None:
    output_path = tmp_path / "recording.wav"
    worker = _make_worker()
    worker.start(
        _make_worker_config(output_path=output_path, num_channels=1, bits_per_sample=16)
    )
    data = struct.pack("<3h", 100, -200, 300)
    assert worker.enqueue_audio_bytes(data, 3) is True
    staged_path = worker.staged_output_path
    assert staged_path is not None

    with pytest.raises(RuntimeError, match="must be drained before keeping"):
        worker.keep_staged_output()

    assert worker.drain_and_collect() == []
    worker.keep_staged_output()

    assert worker.needs_cleanup is False
    assert worker.staged_output_path is None
    assert list(tmp_path.iterdir()) == [staged_path]
    with wave.open(str(staged_path), "rb") as wav_file:
        assert wav_file.readframes(3) == data


@pytest.mark.parametrize(
    "older", [None, b"older recording"], ids=["no-file", "older-file"]
)
def test_publish_staged_output_raises_when_the_staged_file_is_gone(
    tmp_path, older: bytes | None
) -> None:
    output_path = tmp_path / "recording.wav"
    if older is not None:
        output_path.write_bytes(older)
    worker = _make_worker()
    worker.start(_make_worker_config(output_path=output_path))
    assert worker.drain_and_collect() == []
    staged_path = worker.staged_output_path
    assert staged_path is not None
    staged_path.unlink()

    with pytest.raises(FileNotFoundError) as exc_info:
        worker.publish_staged_output()

    assert exc_info.value.filename == str(staged_path)
    worker.keep_staged_output()
    assert worker.needs_cleanup is False
    assert [path.read_bytes() for path in tmp_path.iterdir()] == (
        [] if older is None else [older]
    )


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
    assert list(tmp_path.glob(".recording.wav.*.tmp")) == []


def test_worker_start_preserves_primary_when_temp_unlink_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened_fds: list[int] = []
    real_fdopen = os.fdopen
    worker = _make_worker()

    def _record_fdopen(fd: int, mode: str) -> Any:
        opened_fds.append(fd)
        return real_fdopen(fd, mode)

    def _fail_converter(*formats: object) -> Any:
        del formats
        raise OSError("Failed to create AudioConverter: status -50")

    def _fail_unlink(path: Path) -> None:
        del path
        raise PermissionError("startup unlink denied")

    monkeypatch.setattr(worker_module.os, "fdopen", _record_fdopen)
    monkeypatch.setattr(worker_module, "PcmAudioConverter", _fail_converter)
    monkeypatch.setattr(worker, "_unlink_path", _fail_unlink)

    with pytest.raises(OSError, match="Failed to create AudioConverter") as exc_info:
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
        "Cleanup failure while starting audio worker" in note
        and "startup unlink denied" in note
        for note in exc_info.value.__notes__
    )

    temporary_files = list(tmp_path.glob(".recording.wav.*.tmp"))
    assert len(temporary_files) == 1
    temporary_files[0].unlink()


def test_worker_records_system_exit_from_callback_and_discards_output(
    tmp_path,
) -> None:
    callback_seen = threading.Event()
    output_path = tmp_path / "recording.wav"

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        del buffer
        callback_seen.set()
        raise SystemExit("callback requested exit")

    worker = _make_worker()
    worker.start(_make_worker_config(output_path=output_path, on_buffer=on_buffer))

    assert worker.enqueue_audio_bytes(b"\x00\x01\x02\x03", 1)
    assert callback_seen.wait(timeout=1)

    with pytest.raises(
        RuntimeError,
        match="Audio buffer callback failed: callback requested exit",
    ) as exc_info:
        worker.stop()

    assert isinstance(exc_info.value.__cause__, SystemExit)
    assert not output_path.exists()
    assert list(tmp_path.glob(".recording.wav.*.tmp")) == []


def test_worker_records_keyboard_interrupt_from_converter_and_discards_output(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = tmp_path / "recording.wav"
    worker = _make_worker()
    worker.start(
        _make_worker_config(
            output_path=output_path,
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
    assert worker.enqueue_audio_bytes(struct.pack("<2f", 0.5, -0.5), 1)

    with pytest.raises(
        OSError,
        match="Failed to write WAV data: conversion interrupted",
    ) as exc_info:
        worker.stop()

    assert isinstance(exc_info.value.__cause__, KeyboardInterrupt)
    assert not output_path.exists()
    assert list(tmp_path.glob(".recording.wav.*.tmp")) == []


def test_stop_preserves_callback_failure_cause() -> None:
    callback_seen = threading.Event()
    capture_failure = threading.Event()

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        del buffer
        callback_seen.set()
        raise ValueError("boom")

    worker = _make_worker(capture_failure_event=capture_failure)
    config = _make_worker_config(on_buffer=on_buffer)
    worker.start(config)

    assert worker.enqueue_audio_bytes(b"\x01\x02", 1) is True
    assert callback_seen.wait(timeout=1)
    assert capture_failure.wait(timeout=1)

    with pytest.raises(
        RuntimeError,
        match="Audio buffer callback failed: boom",
    ) as exc_info:
        worker.stop()

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert any(
        "Failed to finalize audio worker" in note for note in exc_info.value.__notes__
    )


def test_unexpected_worker_failure_wakes_owner_and_is_retained() -> None:
    capture_failure = threading.Event()

    def fail_accepted_frames(num_frames: int) -> None:
        del num_frames
        raise SystemExit("accepted-frame bookkeeping failed")

    worker = _make_worker(
        record_accepted_frames=fail_accepted_frames,
        capture_failure_event=capture_failure,
    )
    worker.start(_make_worker_config(on_buffer=lambda buffer: None))

    assert worker.enqueue_audio_bytes(b"\x01\x02", 1) is True
    assert capture_failure.wait(timeout=1)

    with pytest.raises(RuntimeError, match="Audio worker failed") as exc_info:
        worker.stop()

    assert isinstance(exc_info.value.__cause__, SystemExit)


def test_stop_preserves_write_failure_cause(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = tmp_path / "recording.wav"
    capture_failure = threading.Event()
    worker = _make_worker(capture_failure_event=capture_failure)
    config = _make_worker_config(
        output_path=output_path,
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
    assert worker.enqueue_audio_bytes(data, 2) is True
    assert capture_failure.wait(timeout=1)

    with pytest.raises(
        OSError,
        match="Failed to write WAV data: disk full",
    ) as exc_info:
        worker.stop()

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert any(
        "Failed to finalize audio worker" in note for note in exc_info.value.__notes__
    )
    assert not output_path.exists()
    assert list(tmp_path.glob(".recording.wav.*.tmp")) == []


def test_publish_failure_keeps_the_staged_file_and_the_existing_output(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"existing audio")
    worker = _make_worker()
    worker.start(
        _make_worker_config(output_path=output_path, num_channels=1, bits_per_sample=16)
    )
    data = struct.pack("<3h", 100, -200, 300)
    assert worker.enqueue_audio_bytes(data, 3) is True

    def _fail_replace(source: Path, destination: Path) -> Path:
        del source, destination
        raise PermissionError("publish denied")

    monkeypatch.setattr(Path, "replace", _fail_replace)

    with pytest.raises(OSError, match="publish denied") as exc_info:
        worker.stop()

    (staged_path,) = tmp_path.glob(".recording.wav.*.tmp")
    assert str(exc_info.value) == (
        f"Failed to save the recording to {output_path}: publish denied. "
        f"The recorded audio was kept in {staged_path}"
    )
    assert isinstance(exc_info.value.__cause__, PermissionError)
    assert worker.needs_cleanup is False
    assert output_path.read_bytes() == b"existing audio"
    with wave.open(str(staged_path), "rb") as wav_file:
        assert wav_file.readframes(3) == data


def test_publish_failure_does_not_claim_a_staged_file_that_is_gone(tmp_path) -> None:
    output_path = tmp_path / "recording.wav"
    output_path.write_bytes(b"existing audio")
    worker = _make_worker()
    worker.start(_make_worker_config(output_path=output_path))
    (staged_path,) = tmp_path.glob(".recording.wav.*.tmp")
    staged_path.unlink()

    with pytest.raises(OSError, match=r"^Failed to save the recording to ") as exc_info:
        worker.stop()

    cause = exc_info.value.__cause__
    assert isinstance(cause, FileNotFoundError)
    assert cause.filename == str(staged_path)
    assert str(exc_info.value) == (
        f"Failed to save the recording to {output_path}: {cause}"
    )
    assert worker.needs_cleanup is False
    assert output_path.read_bytes() == b"existing audio"
    assert list(tmp_path.iterdir()) == [output_path]


def test_temp_discard_failure_does_not_mask_callback_failure(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_seen = threading.Event()

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        del buffer
        callback_seen.set()
        raise ValueError("callback boom")

    worker = _make_worker()
    worker.start(
        _make_worker_config(
            output_path=tmp_path / "recording.wav",
            on_buffer=on_buffer,
        )
    )

    def _fail_unlink(path: Path) -> None:
        del path
        raise PermissionError("unlink denied")

    monkeypatch.setattr(worker, "_unlink_path", _fail_unlink)
    assert worker.enqueue_audio_bytes(b"\x00\x01\x02\x03", 1)
    assert callback_seen.wait(timeout=1)

    with pytest.raises(
        RuntimeError,
        match="Audio buffer callback failed: callback boom",
    ) as exc_info:
        worker.stop()

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert any(
        "Failed to discard temporary WAV file: unlink denied" in note
        for note in exc_info.value.__notes__
    )

    temporary_files = list(tmp_path.glob(".recording.wav.*.tmp"))
    assert len(temporary_files) == 1
    temporary_files[0].unlink()


def test_retried_stop_raises_nothing_once_it_has_discarded_the_temporary_file(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_seen = threading.Event()

    def on_buffer(buffer: PublicAudioBuffer) -> None:
        del buffer
        callback_seen.set()
        raise ValueError("callback boom")

    def _fail_unlink(path: Path) -> None:
        del path
        raise PermissionError("unlink denied")

    worker = _make_worker()
    worker.start(
        _make_worker_config(output_path=tmp_path / "recording.wav", on_buffer=on_buffer)
    )
    assert worker.enqueue_audio_bytes(b"\x00\x01\x02\x03", 1)
    assert callback_seen.wait(timeout=1)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_unlink_path", _fail_unlink)
        with pytest.raises(RuntimeError, match="callback boom") as exc_info:
            worker.stop()
    notes = list(exc_info.value.__notes__)
    assert worker.needs_cleanup is True

    # The first stop() reported the callback's failure. This one has only the
    # temporary file to delete.
    worker.stop()

    assert worker.needs_cleanup is False
    assert exc_info.value.__notes__ == notes
    assert list(tmp_path.iterdir()) == []


def test_stop_preserves_finalize_failure_cause(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _make_worker()
    config = _make_worker_config(output_path=tmp_path / "recording.wav")
    worker.start(config)

    assert worker.wav_file is not None
    wav_file = worker.wav_file

    def _fail_close() -> None:
        raise ValueError("close failed")

    monkeypatch.setattr(wav_file, "close", _fail_close)

    with pytest.raises(
        OSError,
        match="Failed to finalize WAV file: close failed",
    ) as exc_info:
        worker.stop()

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert any(
        "Failed to finalize audio worker" in note for note in exc_info.value.__notes__
    )
