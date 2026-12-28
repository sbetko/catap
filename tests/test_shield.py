"""Tests for the Ctrl-C shield around recorder lifecycle calls."""

from __future__ import annotations

import _thread
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import cast

import pytest

from _fakes import CtrlC
from catap._shield import _LifecycleShield

_TIMEOUT_SECONDS = 5.0


def _raise(error: BaseException) -> None:
    raise error


def test_work_runs_on_a_helper_thread_when_called_on_the_main_thread() -> None:
    workers: list[threading.Thread] = []

    _LifecycleShield().run(lambda: workers.append(threading.current_thread()))

    assert workers[0] is not threading.main_thread()
    assert workers[0].name == "catap-lifecycle"


@pytest.mark.skipif(
    sys.implementation.name != "cpython", reason="Uses CPython's thread registry"
)
@pytest.mark.parametrize("window", ["acquired", "registered"])
def test_interrupt_during_helper_registration_leaves_no_threads(window: str) -> None:
    # A leaked registry lock can also hang interpreter shutdown.
    subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("_shield_start_child.py")),
            window,
        ],
        check=True,
        timeout=_TIMEOUT_SECONDS,
    )


def test_helper_inherits_the_same_context_as_an_ordinary_thread() -> None:
    value = ContextVar("value", default="unset")
    token = value.set("caller")
    seen: list[str] = []
    try:
        thread = threading.Thread(target=lambda: seen.append(value.get()))
        thread.start()
        thread.join(_TIMEOUT_SECONDS)
        _LifecycleShield().run(lambda: seen.append(value.get()))
    finally:
        value.reset(token)
    assert len(seen) == 2
    assert seen[0] == seen[1]


def test_unavailable_starter_thread_runs_the_work_inline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(*args: object) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(_thread, "start_new_thread", unavailable)
    workers: list[threading.Thread] = []
    _LifecycleShield().run(lambda: workers.append(threading.current_thread()))
    assert workers == [threading.main_thread()]


def test_work_runs_on_the_calling_thread_off_the_main_thread() -> None:
    shield = _LifecycleShield()
    workers: list[threading.Thread] = []
    caller = threading.Thread(
        target=lambda: shield.run(lambda: workers.append(threading.current_thread()))
    )

    caller.start()
    caller.join(_TIMEOUT_SECONDS)

    assert workers == [caller]


def test_work_exception_is_raised_to_the_caller() -> None:
    with pytest.raises(ValueError, match="boom"):
        _LifecycleShield().run(lambda: _raise(ValueError("boom")))


def test_ctrl_c_is_raised_after_the_work_finishes(ctrl_c: CtrlC) -> None:
    steps: list[str] = []

    def work() -> None:
        ctrl_c.send()
        steps.append("finished")

    with pytest.raises(KeyboardInterrupt):
        _LifecycleShield().run(work)

    assert steps == ["finished"]


def test_other_signal_handler_exceptions_are_held_like_ctrl_c(ctrl_c: CtrlC) -> None:
    ctrl_c.exception = SystemExit
    steps: list[str] = []

    def work() -> None:
        ctrl_c.send()
        steps.append("work")

    with pytest.raises(SystemExit):
        _LifecycleShield().run(work, undo=lambda: steps.append("undo"))

    assert steps == ["work", "undo"]


def test_ctrl_c_runs_undo_after_the_work_succeeds(ctrl_c: CtrlC) -> None:
    steps: list[str] = []

    def work() -> None:
        ctrl_c.send()
        steps.append("work")

    with pytest.raises(KeyboardInterrupt):
        _LifecycleShield().run(work, undo=lambda: steps.append("undo"))

    assert steps == ["work", "undo"]


class _GateThatGetsCtrlCOnRelease:
    """Stands in for the shield's gate to send Ctrl-C right after ``work`` finishes."""

    def __init__(self, ctrl_c: CtrlC) -> None:
        self._ctrl_c = ctrl_c
        self._lock = threading.Lock()
        self._armed = True

    def __enter__(self) -> None:
        self._lock.acquire()

    def __exit__(self, *exc_info: object) -> None:
        if self._armed:
            self._armed = False
            self._ctrl_c.send()
        self._lock.release()


def test_ctrl_c_after_the_work_returns_still_runs_undo(ctrl_c: CtrlC) -> None:
    shield = _LifecycleShield()
    shield._gate = cast(threading.Lock, _GateThatGetsCtrlCOnRelease(ctrl_c))
    steps: list[str] = []

    with pytest.raises(KeyboardInterrupt):
        shield.run(lambda: steps.append("work"), undo=lambda: steps.append("undo"))

    assert steps == ["work", "undo"]


def test_undo_does_not_run_without_ctrl_c() -> None:
    steps: list[str] = []

    _LifecycleShield().run(
        lambda: steps.append("work"), undo=lambda: steps.append("undo")
    )

    assert steps == ["work"]


def test_ctrl_c_notes_a_work_failure_and_skips_undo(ctrl_c: CtrlC) -> None:
    steps: list[str] = []

    def work() -> None:
        ctrl_c.send()
        raise ValueError("boom")

    with pytest.raises(KeyboardInterrupt) as raised:
        _LifecycleShield().run(work, undo=lambda: steps.append("undo"))

    assert steps == []
    assert "ValueError: boom" in "\n".join(raised.value.__notes__)


def test_ctrl_c_notes_an_undo_failure(ctrl_c: CtrlC) -> None:
    with pytest.raises(KeyboardInterrupt) as raised:
        _LifecycleShield().run(ctrl_c.send, undo=lambda: _raise(ValueError("boom")))

    assert "ValueError: boom" in "\n".join(raised.value.__notes__)


def test_second_ctrl_c_is_raised_while_the_work_is_still_running(
    ctrl_c: CtrlC,
) -> None:
    release = threading.Event()
    finished = threading.Event()

    def work() -> None:
        ctrl_c.send()
        ctrl_c.send()
        release.wait(_TIMEOUT_SECONDS)
        finished.set()

    with pytest.raises(KeyboardInterrupt):
        _LifecycleShield().run(work)

    assert not finished.is_set()
    release.set()
    assert finished.wait(_TIMEOUT_SECONDS)


def test_second_ctrl_c_leaves_the_helper_thread_to_undo_the_work(
    ctrl_c: CtrlC,
) -> None:
    release = threading.Event()
    undone = threading.Event()
    steps: list[str] = []

    def work() -> None:
        ctrl_c.send()
        ctrl_c.send()
        release.wait(_TIMEOUT_SECONDS)
        steps.append("work")

    def undo() -> None:
        steps.append("undo")
        undone.set()

    with pytest.raises(KeyboardInterrupt):
        _LifecycleShield().run(work, undo=undo)

    assert steps == []
    release.set()
    assert undone.wait(_TIMEOUT_SECONDS)
    assert steps == ["work", "undo"]


def test_abandoned_call_reports_its_error_as_an_uncaught_thread_exception(
    monkeypatch: pytest.MonkeyPatch, ctrl_c: CtrlC
) -> None:
    reported: list[BaseException | None] = []
    hook_ran = threading.Event()

    def excepthook(args: threading.ExceptHookArgs) -> None:
        reported.append(args.exc_value)
        hook_ran.set()

    monkeypatch.setattr(threading, "excepthook", excepthook)

    def work() -> None:
        ctrl_c.send()
        ctrl_c.send()
        raise ValueError("boom")

    with pytest.raises(KeyboardInterrupt):
        _LifecycleShield().run(work)

    assert hook_ran.wait(_TIMEOUT_SECONDS)
    assert isinstance(reported[0], ValueError)


def test_ctrl_c_during_undo_is_raised_while_undo_is_still_running(
    ctrl_c: CtrlC,
) -> None:
    release = threading.Event()
    finished = threading.Event()

    def undo() -> None:
        ctrl_c.send()
        release.wait(_TIMEOUT_SECONDS)
        finished.set()

    with pytest.raises(KeyboardInterrupt):
        _LifecycleShield().run(ctrl_c.send, undo=undo)

    assert not finished.is_set()
    release.set()
    assert finished.wait(_TIMEOUT_SECONDS)


def test_next_call_waits_for_one_a_second_ctrl_c_abandoned(ctrl_c: CtrlC) -> None:
    shield = _LifecycleShield()
    next_call_made = threading.Event()
    release = threading.Event()
    steps: list[str] = []

    def abandoned() -> None:
        ctrl_c.send()
        ctrl_c.send()
        release.wait(_TIMEOUT_SECONDS)
        steps.append("abandoned call finished")

    def release_after_the_next_call() -> None:
        next_call_made.wait(_TIMEOUT_SECONDS)
        time.sleep(0.05)
        steps.append("released")
        release.set()

    with pytest.raises(KeyboardInterrupt):
        shield.run(abandoned)
    releaser = threading.Thread(target=release_after_the_next_call)
    releaser.start()
    next_call_made.set()
    shield.run(lambda: steps.append("next call ran"))
    releaser.join(_TIMEOUT_SECONDS)

    assert steps == ["released", "abandoned call finished", "next call ran"]


def _interrupt() -> None:
    raise KeyboardInterrupt


def _interrupt_as_lock_error() -> None:
    """Fail the way Thread.start() does when Ctrl-C lands in its Event.wait()."""
    try:
        raise KeyboardInterrupt
    finally:
        raise RuntimeError("release unlocked lock")


@pytest.mark.parametrize(
    ("thread_starts", "interrupt"),
    [(False, _interrupt), (True, _interrupt), (True, _interrupt_as_lock_error)],
    ids=["before-the-thread-starts", "after-it-starts", "as-a-lock-error"],
)
def test_ctrl_c_inside_thread_start_runs_the_work_once(
    monkeypatch: pytest.MonkeyPatch,
    thread_starts: bool,
    interrupt: Callable[[], None],
) -> None:
    interrupted = False

    class _InterruptedOnce(threading.Thread):
        def start(self) -> None:
            nonlocal interrupted
            if interrupted:
                super().start()
                return
            interrupted = True
            if thread_starts:
                super().start()
            interrupt()

    monkeypatch.setattr(threading, "Thread", _InterruptedOnce)
    runs: list[str] = []

    with pytest.raises(KeyboardInterrupt):
        _LifecycleShield().run(lambda: runs.append("work"))

    assert runs == ["work"]


class _Unstartable(threading.Thread):
    def start(self) -> None:
        raise RuntimeError("can't create new thread at interpreter shutdown")


def test_work_runs_on_the_main_thread_when_no_thread_can_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(threading, "Thread", _Unstartable)
    workers: list[threading.Thread] = []

    _LifecycleShield().run(lambda: workers.append(threading.current_thread()))

    assert workers == [threading.main_thread()]


def test_failed_thread_start_is_not_mistaken_for_an_exception_being_handled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(threading, "Thread", _Unstartable)
    runs: list[str] = []

    # In practice the outer exception is usually KeyboardInterrupt (for
    # example ``except KeyboardInterrupt: session.stop()``), but raising
    # ValueError keeps a regression from aborting the pytest run.
    try:
        raise ValueError("being handled")
    except ValueError:
        _LifecycleShield().run(lambda: runs.append("work"))

    assert runs == ["work"]


def test_error_raised_without_a_thread_is_not_chained_to_the_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(threading, "Thread", _Unstartable)

    with pytest.raises(ValueError, match="boom") as raised:
        _LifecycleShield().run(lambda: _raise(ValueError("boom")))

    assert raised.value.__context__ is None
