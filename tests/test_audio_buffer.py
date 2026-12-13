"""Tests for the helpers in catap.audio_buffer."""

from __future__ import annotations

from catap.audio_buffer import _format_id_to_fourcc


def test_format_id_to_fourcc_decodes_core_audio_format_ids() -> None:
    assert _format_id_to_fourcc(int.from_bytes(b"lpcm", "big")) == "lpcm"
    assert _format_id_to_fourcc(int.from_bytes(b"alac", "big")) == "alac"
