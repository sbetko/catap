"""Integer-PCM WAV writer and RF64 promotion tests."""

from __future__ import annotations

import contextlib
import errno
import io
import os
import re
import struct
import subprocess
import threading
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


def _read_all_frames(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wav_file:
        return wav_file.readframes(wav_file.getnframes())


def test_unfinished_file_can_be_read_to_its_end(tmp_path: Path) -> None:
    path = tmp_path / "killed.wav"
    payload = bytes(index % 251 for index in range(4 * 480))

    with path.open("wb", buffering=0) as file:
        writer = _WavWriter(file, nchannels=2, sampwidth=2, framerate=48_000)
        writer.writeframesraw(payload)

        # Nothing has called close(), as when the process is killed.
        assert _read_all_frames(path) == payload


@pytest.mark.parametrize("data_size", [12, 1 << 32], ids=["riff", "rf64"])
def test_short_header_writes_produce_the_same_file(
    monkeypatch: pytest.MonkeyPatch, data_size: int
) -> None:
    expected = _write_counted_file(nchannels=1, sampwidth=2, data_size=data_size)
    write = _PayloadCountingFile.write

    def short_write(file: _PayloadCountingFile, data: bytes | memoryview) -> int:
        return write(file, data[:3] if file.tell() < _HEADER_SIZE else data)

    monkeypatch.setattr(_PayloadCountingFile, "write", short_write)
    actual = _write_counted_file(nchannels=1, sampwidth=2, data_size=data_size)

    assert actual.size == expected.size
    assert actual.kept == expected.kept


@pytest.mark.parametrize("stage", ["audio", "pad"])
def test_write_that_makes_no_progress_fails(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    file = io.BytesIO()
    writer = _WavWriter(file, nchannels=1, sampwidth=1, framerate=48_000)
    write = file.write

    def stall_once(data: bytes | memoryview) -> int:
        if file.tell() >= _HEADER_SIZE:
            monkeypatch.setattr(file, "write", write)
            return 0
        return write(data)

    writer.writeframesraw(b"\x01")
    monkeypatch.setattr(file, "write", stall_once)
    if stage == "audio":
        with pytest.raises(OSError, match="no progress"):
            writer.writeframesraw(b"\x02")
    else:
        with pytest.raises(OSError, match="no progress"):
            writer.close()
    assert writer.frame_count == 1


class _FullDisk(io.FileIO):
    """Unbuffered file on a disk with room for ``capacity`` bytes.

    Like a real full disk, it takes what fits, refuses the rest, and still
    allows writes over bytes already in the file.
    """

    capacity: int

    def write(self, data: Any) -> int:
        room = self.capacity - self.tell()
        if room <= 0:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return super().write(memoryview(data).cast("B")[:room])


@pytest.mark.parametrize("torn_bytes", [0, 1, 2])
def test_full_disk_leaves_every_whole_frame_readable(
    tmp_path: Path, torn_bytes: int
) -> None:
    path = tmp_path / "full.wav"
    # 24-bit mono gives an odd data size, so close() also tries to write a pad
    # byte (which fails with ENOSPC when torn_bytes is 0).
    payload = bytes(range(1, 31))
    whole_frames = 7

    with _FullDisk(path, "wb") as file:
        file.capacity = _HEADER_SIZE + 3 * whole_frames + torn_bytes
        writer = _WavWriter(
            cast(BinaryIO, file), nchannels=1, sampwidth=3, framerate=48_000
        )
        writer.writeframesraw(payload[:3])
        with pytest.raises(OSError, match="No space left on device"):
            writer.writeframesraw(payload[3:])
        assert writer.frame_count == whole_frames
        with contextlib.suppress(OSError):
            writer.close()

    assert _read_all_frames(path) == payload[: 3 * whole_frames]
    data_header = path.read_bytes()[_HEADER_SIZE - 8 : _HEADER_SIZE]
    assert data_header == b"data" + struct.pack("<I", 3 * whole_frames)


@pytest.mark.parametrize("accepted", [0, 19])
def test_failed_ds64_patch_leaves_an_unfinished_riff(
    monkeypatch: pytest.MonkeyPatch, accepted: int
) -> None:
    file = _PayloadCountingFile()
    writer = _WavWriter(
        cast(BinaryIO, file), nchannels=2, sampwidth=2, framerate=48_000
    )
    _write_payload(writer, 1 << 32)
    write = file.write

    def fail_in_ds64(data: bytes | memoryview) -> int:
        if file.tell() == 12 + accepted:
            raise OSError(errno.ENOSPC, "full disk")
        return write(data[:accepted] if file.tell() == 12 else data)

    monkeypatch.setattr(file, "write", fail_in_ds64)
    with pytest.raises(OSError, match="full disk"):
        writer.close()

    # A RIFF reader can skip the incomplete size chunk and read PCM.
    frame = b"\x01\x00\x02\x00"
    with wave.open(io.BytesIO(file.read_kept(0, _HEADER_SIZE) + frame)) as wav:
        assert wav.readframes(1) == frame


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


def test_worker_writes_recording_past_4_gib(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = worker_module._AudioWorker(0, threading.Event())
    worker.start(
        worker_module._WorkerConfig(
            output_path=tmp_path / "recording.wav",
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
    output = worker.output_file
    assert output is not None
    write = output.write

    def skip_payload(data: bytes | memoryview) -> int:
        # Keep the real file and header patches without writing 4 GiB to disk.
        return len(data) if len(data) == len(chunk) else write(data)

    monkeypatch.setattr(output, "write", skip_payload)
    for _ in range(chunk_count):
        assert enqueue_audio(worker, chunk, len(chunk) // 4)

    errors, file = worker.finish()

    data_size = chunk_count * len(chunk)
    assert errors == []
    assert file is not None
    assert file.frame_count == data_size // 4
    assert output.closed
    header = file.partial_path.read_bytes()
    assert header[:4] == b"RF64"
    assert header[12:48] == b"ds64" + struct.pack(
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
