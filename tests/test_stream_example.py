"""Exercise the standalone streaming example without an audio device."""

import runpy
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import catap

_EXAMPLE = Path(__file__).parents[1] / "examples" / "stream_pcm.py"


@pytest.mark.parametrize("overflow", [False, True])
def test_stream_preserves_order_through_stop_or_reports_overflow(
    monkeypatch: pytest.MonkeyPatch, overflow: bool
) -> None:
    fmt = catap.AudioStreamFormat(
        sample_rate=48_000,
        num_channels=1,
        bits_per_sample=16,
        sample_type="signed_integer",
        format_id="lpcm",
    )
    sent = [
        catap.AudioBuffer(data=bytes([i, 0]), frame_count=1, format=fmt)
        for i in range(33)
    ]
    processed: list[catap.AudioBuffer] = []

    @contextmanager
    def record(
        app: str, *, on_buffer: Callable[[catap.AudioBuffer], None]
    ) -> Generator[SimpleNamespace, None, None]:
        assert app == "Player"
        for buffer in sent[:32]:
            on_buffer(buffer)
        if overflow:
            on_buffer(sent[-1])  # All 32 slots are still in use.
        yield SimpleNamespace(capture_failed=False)
        assert processed == sent[:1]
        on_buffer(sent[-1])  # A free slot for a final delivery during stop.

    stream = runpy.run_path(str(_EXAMPLE))["stream"]
    monkeypatch.setitem(stream.__globals__, "record_process", record)
    # Start, process a buffer, then expire the five-second deadline.
    clock = iter([0.0, 1.0, 5.0])
    monkeypatch.setitem(stream.__globals__, "monotonic", lambda: next(clock))
    if overflow:
        with pytest.raises(RuntimeError, match="processing fell behind"):
            stream("Player", processed.append)
    else:
        stream("Player", processed.append)
        assert processed == sent
