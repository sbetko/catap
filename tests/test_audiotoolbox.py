"""AudioToolbox helper behavior tests."""

from __future__ import annotations

import ctypes
import struct

from catap.bindings._audiotoolbox import (
    PcmAudioConverter,
    make_linear_pcm_asbd,
)


def test_audio_converter_rounds_to_core_audio_pcm_contract() -> None:
    source_format = make_linear_pcm_asbd(48_000, 2, 32, is_float=True)
    destination_format = make_linear_pcm_asbd(48_000, 2, 16, is_float=False)
    data = struct.pack("<4f", 0.5, -0.5, 1.0, -1.0)
    buffer = (ctypes.c_char * len(data)).from_buffer_copy(data)

    with PcmAudioConverter(source_format, destination_format) as converter:
        output_size = converter.convert(buffer, len(data))
        assert output_size == 8
        expected = converter.output_bytes()
        assert struct.unpack("<4h", expected) == (16384, -16384, 32767, -32768)

        # The recorder hands over immutable bytes with embedded zeros.
        for source in (data, bytearray(data), memoryview(data)):
            assert converter.convert(source) == 8
            assert converter.output_bytes() == expected
        assert converter.convert(data, 8) == 4
        assert converter.output_bytes() == expected[:4]
