"""Tests for the helpers the recorders share in catap._capture_support."""

from __future__ import annotations

from typing import Any, cast

import pytest

from catap._capture_support import _CompositeDriftWatch


def test_composite_drift_watch_retains_only_children_needing_retry() -> None:
    class _ChildWatch:
        def __init__(self, failure: BaseException | None = None) -> None:
            self.failure = failure
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            if self.failure is not None:
                failure = self.failure
                self.failure = None
                raise failure

    already_closes = _ChildWatch()
    interrupted = _ChildWatch(KeyboardInterrupt("listener close interrupted"))
    later_closes = _ChildWatch()
    composite = object.__new__(_CompositeDriftWatch)
    composite._watches = cast(
        Any,
        [already_closes, interrupted, later_closes],
    )

    with pytest.raises(KeyboardInterrupt, match="listener close interrupted"):
        composite.close()

    assert already_closes.close_calls == 1
    assert interrupted.close_calls == 1
    assert later_closes.close_calls == 1
    assert composite._watches == [interrupted]

    composite.close()

    assert interrupted.close_calls == 2
    assert composite._watches == []
