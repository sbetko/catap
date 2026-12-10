"""Fixtures shared by the tests."""

from __future__ import annotations

import signal
from collections.abc import Iterator

import pytest

from _fakes import CtrlC


@pytest.fixture
def ctrl_c() -> Iterator[CtrlC]:
    """Install a SIGINT handler that a test can fire at the main thread."""
    handler = CtrlC()
    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield handler
    finally:
        signal.signal(signal.SIGINT, previous)
