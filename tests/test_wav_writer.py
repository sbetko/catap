"""Integer-PCM WAV writer and RF64 promotion tests."""

from __future__ import annotations

import os
import re
import struct
import subprocess
import wave
from pathlib import Path
from typing import Any, BinaryIO, cast

import pytest

import catap._recording_worker as worker_module
from _fakes import enqueue_audio
from catap._wav_writer import _WavWriter
from catap.audio_buffer import AudioStreamFormat

_AFINFO = "/usr/bin/afinfo"
_HEADER_SIZE = 80
_U32_MAX = 0xFFFFFFFF
# The largest data length whose padded file stays under 4 GiB.
_LARGEST_PLAIN_DATA_SIZE = _U32_MAX - _HEADER_SIZE - 1


class _PayloadCountingFile:
    """In-memory seekable file that stores only the header (and an optional tail).

    Writes inside the header or at/past ``tail_start`` are stored in memory;
    everything in between just advances the file offset. This lets tests
    push >4 GiB through ``_WavWriter`` without allocating or writing to disk.
    """

    def __init__(self, *, tail_start: int | None = None) -> None:
        self.tail_start = tail_start
        self.kept: dict[int, int] = {}
        self.position = 0
        self.size = 0
        self.closed = False

    def write(self, data: bytes | memoryview) -> int:
        view = memoryview(data).cast("B")
        start = self.position
        end = start + view.nbytes
        positions = list(range(start, min(end, _HEADER_SIZE)))
        if self.tail_start is not None:
            positions.extend(range(max(start, self.tail_start), end))
        for position in positions:
            self.kept[position] = view[position - start]
        self.position = end
        self.size = max(self.size, end)
        return view.nbytes

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        assert whence == os.SEEK_SET
        self.position = offset
        return offset

    def tell(self) -> int:
        return self.position

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def read_kept(self, start: int, stop: int) -> bytes:
        return bytes(self.kept[position] for position in range(start, stop))


def _fmt_chunk(*, nchannels: int, sampwidth: int, framerate: int) -> bytes:
    block_align = nchannels * sampwidth
    return b"fmt " + struct.pack(
        "<IHHIIHH",
        16,
        1,
        nchannels,
        framerate,
        framerate * block_align,
        block_align,
        sampwidth * 8,
    )


def _write_payload(writer: _WavWriter, size: int) -> None:
    chunk = memoryview(bytes(1 << 24))
    while size:
        part = chunk[: min(size, len(chunk))]
        writer.writeframesraw(part)
        size -= len(part)


def _write_counted_file(
    *,
    nchannels: int,
    sampwidth: int,
    data_size: int,
) -> _PayloadCountingFile:
    file = _PayloadCountingFile(tail_start=_HEADER_SIZE + data_size)
    writer = _WavWriter(
        cast(BinaryIO, file),
        nchannels=nchannels,
        sampwidth=sampwidth,
        framerate=48_000,
    )
    _write_payload(writer, data_size)
    writer.close()
    return file


@pytest.mark.parametrize(
    ("nchannels", "sampwidth", "framerate"),
    [(2, 2, 48_000), (1, 3, 44_100), (6, 4, 96_000)],
)
def test_small_file_round_trips_through_stdlib_wave(
    tmp_path: Path,
    nchannels: int,
    sampwidth: int,
    framerate: int,
) -> None:
    path = tmp_path / "small.wav"
    payload = bytes(index % 251 for index in range(5 * nchannels * sampwidth))
    split = 2 * nchannels * sampwidth

    with path.open("wb") as file:
        writer = _WavWriter(
            file,
            nchannels=nchannels,
            sampwidth=sampwidth,
            framerate=framerate,
        )
        writer.writeframesraw(payload[:split])
        writer.writeframesraw(memoryview(payload)[split:])
        writer.close()

    with wave.open(str(path), "rb") as wav_file:
        assert wav_file.getnchannels() == nchannels
        assert wav_file.getsampwidth() == sampwidth
        assert wav_file.getframerate() == framerate
        assert wav_file.getnframes() == 5
        assert wav_file.readframes(5) == payload


def test_small_file_header_is_byte_exact(tmp_path: Path) -> None:
    path = tmp_path / "small.wav"
    payload = struct.pack("<6h", 1, -1, 2, -2, 3, -3)

    with path.open("wb") as file:
        writer = _WavWriter(file, nchannels=2, sampwidth=2, framerate=48_000)
        writer.writeframesraw(payload)
        writer.close()

    assert path.read_bytes() == (
        b"RIFF"
        + struct.pack("<I", 72 + len(payload))
        + b"WAVE"
        + b"JUNK"
        + struct.pack("<I", 28)
        + bytes(28)
        + _fmt_chunk(nchannels=2, sampwidth=2, framerate=48_000)
        + b"data"
        + struct.pack("<I", len(payload))
        + payload
    )


def test_odd_data_length_gets_pad_byte(tmp_path: Path) -> None:
    path = tmp_path / "odd.wav"
    payload = b"\x01\x02\x03"

    with path.open("wb") as file:
        writer = _WavWriter(file, nchannels=1, sampwidth=3, framerate=44_100)
        writer.writeframesraw(payload)
        writer.close()

    assert path.read_bytes() == (
        b"RIFF"
        + struct.pack("<I", 72 + len(payload) + 1)
        + b"WAVE"
        + b"JUNK"
        + struct.pack("<I", 28)
        + bytes(28)
        + _fmt_chunk(nchannels=1, sampwidth=3, framerate=44_100)
        + b"data"
        + struct.pack("<I", len(payload))
        + payload
        + b"\x00"
    )


def test_second_close_does_nothing(tmp_path: Path) -> None:
    path = tmp_path / "closed.wav"

    with path.open("wb") as file:
        writer = _WavWriter(file, nchannels=1, sampwidth=2, framerate=48_000)
        writer.writeframesraw(b"\x01\x00")
        writer.close()
        closed_size = file.tell()
        writer.close()

        assert file.tell() == closed_size


def test_recording_past_4_gib_is_written_as_rf64() -> None:
    # 6 h 12 m 50 s of 48 kHz stereo 16-bit audio, just past the WAV limit.
    data_size = 192_000 * (6 * 3600 + 12 * 60 + 50)

    file = _write_counted_file(nchannels=2, sampwidth=2, data_size=data_size)

    assert file.size == _HEADER_SIZE + data_size
    assert file.read_kept(0, 12) == b"RF64" + struct.pack("<I", _U32_MAX) + b"WAVE"
    assert file.read_kept(12, 48) == b"ds64" + struct.pack(
        "<IQQQI",
        28,
        72 + data_size,
        data_size,
        data_size // 4,
        0,
    )
    assert file.read_kept(48, 72) == _fmt_chunk(
        nchannels=2, sampwidth=2, framerate=48_000
    )
    assert file.read_kept(72, 80) == b"data" + struct.pack("<I", _U32_MAX)


def test_largest_plain_payload_stays_riff() -> None:
    data_size = _LARGEST_PLAIN_DATA_SIZE

    file = _write_counted_file(nchannels=1, sampwidth=2, data_size=data_size)

    assert file.size == _HEADER_SIZE + data_size
    assert file.read_kept(0, 12) == b"RIFF" + struct.pack("<I", 0xFFFFFFF6) + b"WAVE"
    assert file.read_kept(12, 48) == b"JUNK" + struct.pack("<I", 28) + bytes(28)
    assert file.read_kept(72, 80) == b"data" + struct.pack("<I", data_size)


def test_smallest_rf64_payload_is_promoted_and_padded() -> None:
    data_size = _LARGEST_PLAIN_DATA_SIZE + 1

    file = _write_counted_file(nchannels=1, sampwidth=1, data_size=data_size)

    assert file.size == 1 << 32
    assert file.read_kept(_HEADER_SIZE + data_size, file.size) == b"\x00"
    assert file.read_kept(0, 12) == b"RF64" + struct.pack("<I", _U32_MAX) + b"WAVE"
    assert file.read_kept(12, 48) == b"ds64" + struct.pack(
        "<IQQQI",
        28,
        72 + data_size + 1,
        data_size,
        data_size,
        0,
    )
    assert file.read_kept(72, 80) == b"data" + struct.pack("<I", _U32_MAX)


def test_worker_publishes_recording_past_4_gib(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = tmp_path / "recording.wav"
    counting_file = _PayloadCountingFile()

    def _counting_fdopen(fd: int, mode: str) -> Any:
        assert mode == "wb"
        os.close(fd)
        return counting_file

    monkeypatch.setattr(worker_module.os, "fdopen", _counting_fdopen)
    worker = worker_module._AudioWorker(
        record_accepted_frames=lambda num_frames: None,
        record_dropped_frames=lambda num_frames: None,
        consume_dropped_stats=lambda: (0, 0),
    )
    worker.start(
        worker_module._WorkerConfig(
            output_path=output_path,
            on_buffer=None,
            max_pending_buffers=256,
            stream_format=AudioStreamFormat(
                sample_rate=48_000.0,
                num_channels=2,
                bits_per_sample=16,
                sample_type="signed_integer",
                format_id="lpcm",
            ),
            output_bits_per_sample=16,
            convert_float_output=False,
        )
    )
    chunk = bytes(1 << 25)
    chunk_count = 128
    for _ in range(chunk_count):
        assert enqueue_audio(worker, chunk, len(chunk) // 4)

    worker.stop()

    data_size = chunk_count * len(chunk)
    assert output_path.exists()
    assert list(tmp_path.glob(".recording.wav.*.tmp")) == []
    assert counting_file.closed
    assert counting_file.read_kept(0, 4) == b"RF64"
    assert counting_file.read_kept(12, 48) == b"ds64" + struct.pack(
        "<IQQQI",
        28,
        72 + data_size,
        data_size,
        data_size // 4,
        0,
    )


@pytest.mark.skipif(not Path(_AFINFO).exists(), reason="afinfo is unavailable")
def test_afinfo_accepts_small_file(tmp_path: Path) -> None:
    path = tmp_path / "small.wav"
    with path.open("wb") as file:
        writer = _WavWriter(file, nchannels=2, sampwidth=2, framerate=48_000)
        writer.writeframesraw(bytes(4 * 480))
        writer.close()

    result = subprocess.run(
        [_AFINFO, str(path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "File type ID:   WAVE" in result.stdout
    assert re.search(r"Data format:\s+2 ch,\s+48000 Hz, Int16", result.stdout)
    assert "audio bytes: 1920" in result.stdout
    assert "audio data file offset: 80" in result.stdout
