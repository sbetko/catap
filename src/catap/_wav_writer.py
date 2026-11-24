"""Minimal integer-PCM WAV writer that switches to RF64 past 4 GiB."""

from __future__ import annotations

import struct
from typing import BinaryIO

_U32_MAX = 0xFFFFFFFF
_WAVE_FORMAT_PCM = 1
_FMT_SIZE = 16
# Size of the JUNK chunk payload, overwritten in place with ds64 per EBU Tech 3306.
_DS64_SIZE = 28
_HEADER = struct.Struct("<4sI4s4sI28x4sIHHIIHH4sI")
_RIFF_SIZE_OFFSET = 4
_JUNK_OFFSET = 12
_DATA_SIZE_OFFSET = _HEADER.size - 4
# Bytes counted by the RIFF size besides the data payload and its pad byte.
_RIFF_OVERHEAD = _HEADER.size - 8


class _WavWriter:
    """Stream little-endian integer PCM to a seekable binary file.

    Writes a placeholder JUNK chunk in the header. On ``close()``, if the
    file stays under 4 GiB the JUNK chunk is left alone; otherwise it is
    overwritten with a ``ds64`` chunk and the header switches to RF64
    (EBU Tech 3306). Samples are written as-is, and the caller remains
    responsible for closing the underlying file.
    """

    def __init__(
        self,
        file: BinaryIO,
        *,
        nchannels: int,
        sampwidth: int,
        framerate: int,
    ) -> None:
        if nchannels < 1 or not 1 <= sampwidth <= 4 or framerate < 1:
            raise ValueError(
                "Unsupported WAV parameters: "
                f"{nchannels} channel(s), {sampwidth}-byte samples, {framerate} Hz"
            )
        block_align = nchannels * sampwidth
        self._start = file.tell()
        file.write(
            _HEADER.pack(
                b"RIFF",
                _RIFF_OVERHEAD,
                b"WAVE",
                b"JUNK",
                _DS64_SIZE,
                b"fmt ",
                _FMT_SIZE,
                _WAVE_FORMAT_PCM,
                nchannels,
                framerate,
                framerate * block_align,
                block_align,
                sampwidth * 8,
                b"data",
                0,
            )
        )
        self._file: BinaryIO | None = file
        self._block_align = block_align
        self._data_size = 0

    def writeframesraw(self, data: bytes | memoryview) -> None:
        """Append already-encoded PCM frames."""
        file = self._file
        if file is None:
            raise ValueError("WAV writer is closed")
        file.write(data)
        self._data_size += memoryview(data).nbytes

    def close(self) -> None:
        """Pad the data chunk and patch the header sizes; later calls do nothing."""
        file = self._file
        if file is None:
            return
        try:
            data_size = self._data_size
            pad = data_size & 1
            if pad:
                file.write(b"\x00")
            end = file.tell()
            riff_size = _RIFF_OVERHEAD + data_size + pad
            # Promote once the whole file reaches 4 GiB, 8 bytes before the
            # RIFF size field overflows. Apple's readers drop the last frames
            # of a RIFF file that long.
            if riff_size + 8 <= _U32_MAX:
                self._patch(file, _RIFF_SIZE_OFFSET, struct.pack("<I", riff_size))
                self._patch(file, _DATA_SIZE_OFFSET, struct.pack("<I", data_size))
            else:
                self._patch(file, 0, b"RF64" + struct.pack("<I", _U32_MAX))
                self._patch(
                    file,
                    _JUNK_OFFSET,
                    struct.pack(
                        "<4sIQQQI",
                        b"ds64",
                        _DS64_SIZE,
                        riff_size,
                        data_size,
                        data_size // self._block_align,
                        0,
                    ),
                )
                self._patch(file, _DATA_SIZE_OFFSET, struct.pack("<I", _U32_MAX))
            file.seek(end)
            file.flush()
        finally:
            self._file = None

    def _patch(self, file: BinaryIO, offset: int, data: bytes) -> None:
        file.seek(self._start + offset)
        file.write(data)
