"""AudioToolbox helper behavior tests."""

from __future__ import annotations

import ctypes
import struct

import pytest

from catap.bindings._audiotoolbox import (
    PcmAudioConverter,
    make_linear_pcm_asbd,
)


def test_audio_converter_rounds_to_core_audio_pcm_contract() -> None:
    source_format = make_linear_pcm_asbd(48_000, 2, 32, is_float=True)
    destination_format = make_linear_pcm_asbd(48_000, 2, 16, is_float=False)
    data = struct.pack("<4f", 0.5, -0.5, 1.0, -1.0)

    with PcmAudioConverter(source_format, destination_format) as converter:
        assert struct.unpack("<4h", converter.convert(data)) == (
            16384,
            -16384,
            32767,
            -32768,
        )
        # Reusing a larger output buffer must not append the previous tail.
        assert struct.unpack("<2h", converter.convert(data[:8])) == (16384, -16384)
        assert not converter.convert(b"")


@pytest.mark.parametrize("reported", [4, 12])
def test_audio_converter_checks_the_reported_pcm_size(
    monkeypatch: pytest.MonkeyPatch, reported: int
) -> None:
    def wrong_size(
        _converter: object, _n: int, _data: bytes, size: ctypes.c_uint32, _out: object
    ) -> int:
        size.value = reported
        return 0

    monkeypatch.setattr(
        "catap.bindings._audiotoolbox._AudioConverterConvertBuffer", wrong_size
    )
    source = make_linear_pcm_asbd(48_000, 2, 32, is_float=True)
    dest = make_linear_pcm_asbd(48_000, 2, 16, is_float=False)
    with (
        PcmAudioConverter(source, dest) as converter,
        pytest.raises(OSError, match=f"wrote {reported} of 8 bytes"),
    ):
        converter.convert(bytes(16))
