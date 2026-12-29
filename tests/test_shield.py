"""Tests for the Ctrl-C shield around recorder lifecycle calls."""

from __future__ import annotations

import _thread
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, ContextVar
from pathlib import Path
from queue import SimpleQueue

import pytest

import catap._shield as shield_module
from _fakes import CtrlC
from catap._recording_support import _LifecycleBusyError
from catap._shield import _Job, _LifecycleShield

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
    # Re-entering a Context produces a RuntimeError directly from a C
    # function, like exhausting the thread limit, without exhausting it.
    context = Context()
    monkeypatch.setattr(_thread, "start_new_thread", context.run)
    workers: list[threading.Thread] = []
    context.run(
        _LifecycleShield().run, lambda: workers.append(threading.current_thread())
    )
    assert workers == [threading.main_thread()]


@pytest.mark.parametrize("stage", ["launch", "wait"])
def test_runtime_error_from_a_signal_handler_during_registration_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    # Only the first launch is interrupted. A RuntimeError from Python
    # should undo a successful start just like KeyboardInterrupt.
    original = _thread.start_new_thread
    steps: list[str] = []

    def interrupt(*args: object) -> None:
        monkeypatch.setattr(_thread, "start_new_thread", original)
        monkeypatch.setattr(shield_module, "SimpleQueue", SimpleQueue)
        raise RuntimeError("signal handler failed")

    if stage == "launch":
        monkeypatch.setattr(_thread, "start_new_thread", interrupt)
    else:

        class _InterruptedQueue(SimpleQueue[BaseException | None]):
            def get(self, block: bool = True, timeout: float | None = None) -> None:
                interrupt()

        monkeypatch.setattr(shield_module, "SimpleQueue", _InterruptedQueue)
    with pytest.raises(RuntimeError, match="signal handler failed"):
        _LifecycleShield().run(
            lambda: steps.append("start"), undo=lambda: steps.append("undo")
        )
    assert steps == ["start", "undo"]


def test_work_runs_on_the_calling_thread_off_the_main_thread() -> None:
    shield = _LifecycleShield()
    workers: list[threading.Thread] = []
    caller = threading.Thread(
        target=lambda: shield.run(lambda: workers.append(threading.current_thread()))
    )

    caller.start()
    caller.join(_TIMEOUT_SECONDS)

    assert workers == [caller]


def test_only_one_caller_can_own_the_lifecycle() -> None:
    shield = _LifecycleShield()
    together = threading.Barrier(8, timeout=_TIMEOUT_SECONDS)

    def compete(_: int) -> bool:
        together.wait()
        # Hold the claim until every other caller has been rejected.
        try:
            shield.run(together.wait)
        except _LifecycleBusyError:
            together.wait()
            return False
        return True

    with ThreadPoolExecutor(max_workers=together.parties) as pool:
        assert sum(pool.map(compete, range(together.parties))) == 1
    shield.run(lambda: None)


def test_first_interrupt_on_entry_to_the_helper_does_not_abandon_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shield = _LifecycleShield()
    launch = shield_module._run_on_helper_thread
    stopped = threading.Event()

    def interrupt_once(*args: object) -> None:
        monkeypatch.setattr(shield_module, "_run_on_helper_thread", launch)
        raise KeyboardInterrupt

    monkeypatch.setattr(shield_module, "_run_on_helper_thread", interrupt_once)
    with pytest.raises(KeyboardInterrupt):
        shield.run(stopped.set)

    assert shield._abandoned is None
    assert stopped.is_set()


@pytest.mark.parametrize("starting", [True, False])
def test_interrupt_while_finishing_previous_call_cancels_only_start(
    ctrl_c: CtrlC, starting: bool
) -> None:
    shield = _LifecycleShield()
    steps: list[str] = []

    def cleanup() -> None:
        ctrl_c.send()
        steps.append("settled")

    shield._abandoned = _Job(cleanup, report=True)
    with pytest.raises(KeyboardInterrupt):
        shield.run(
            lambda: steps.append("new work"),
            undo=(lambda: steps.append("undo")) if starting else None,
        )

    assert steps == (["settled"] if starting else ["settled", "new work"])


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


@pytest.mark.parametrize("interrupts", [1, 2])
def test_ctrl_c_after_the_work_returns_still_runs_undo(
    monkeypatch: pytest.MonkeyPatch, interrupts: int
) -> None:
    # Interrupt just after a successful helper returns, before the caller
    # can act on its result. The second interrupt arrives during rollback.
    shield = _LifecycleShield()
    steps: list[str] = []
    undone = threading.Event()
    launch = shield_module._start_registered_thread

    def interrupt_after_return(job: _Job) -> bool:
        nonlocal interrupts
        started = launch(job)
        if interrupts:
            if not job.finished:
                assert job.done.acquire(timeout=_TIMEOUT_SECONDS)
            interrupts -= 1
            raise KeyboardInterrupt
        return started

    def undo() -> None:
        steps.append("undo")
        undone.set()

    monkeypatch.setattr(
        shield_module, "_start_registered_thread", interrupt_after_return
    )
    with pytest.raises(KeyboardInterrupt):
        shield.run(lambda: steps.append("work"), undo=undo)
    assert interrupts == 0
    assert undone.wait(_TIMEOUT_SECONDS)
    shield.run(lambda: steps.append("next"))
    assert steps == ["work", "undo", "next"]


def test_next_main_call_finishes_cleanup_even_before_its_thread_starts(
    monkeypatch: pytest.MonkeyPatch, ctrl_c: CtrlC
) -> None:
    shield = _LifecycleShield()
    steps: list[str] = []
    delayed = threading.Event()
    release = threading.Event()
    returned = threading.Event()
    run = _Job.run

    def work() -> None:
        steps.append("work")
        ctrl_c.send()

    def undo() -> None:
        steps.append("undo")

    def delay_original(job: _Job) -> None:
        if job._work is undo and not delayed.is_set():
            delayed.set()
            ctrl_c.send()
            assert release.wait(_TIMEOUT_SECONDS)
            try:
                run(job)
            finally:
                returned.set()
        else:
            run(job)

    monkeypatch.setattr(_Job, "run", delay_original)
    try:
        with pytest.raises(KeyboardInterrupt):
            shield.run(work, undo=undo)
        assert delayed.is_set()
        shield.run(lambda: steps.append("next"))
    finally:
        release.set()
        assert returned.wait(_TIMEOUT_SECONDS)
    assert steps == ["work", "undo", "next"]


def test_two_interrupts_release_the_owner_after_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shield = _LifecycleShield()
    done = threading.Event()
    owner = weakref.ref(done)
    attempts = 0

    def interrupt_twice(job: _Job) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise KeyboardInterrupt
        return False

    monkeypatch.setattr(shield_module, "_start_registered_thread", interrupt_twice)
    with pytest.raises(KeyboardInterrupt):
        shield.run(done.set)
    shield.run(lambda: None)
    assert done.is_set()
    del done
    # The first interrupt's traceback must not keep the caller alive.
    assert owner() is None


def test_late_helper_cannot_leave_work_running_without_a_cleanup_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delayed: list[_Job] = []
    steps: list[str] = []

    def interrupt_or_deny(job: _Job) -> bool:
        if len(delayed) < 2:
            delayed.append(job)
            raise KeyboardInterrupt
        return False

    shield = _LifecycleShield()
    monkeypatch.setattr(shield_module, "_start_registered_thread", interrupt_or_deny)
    with pytest.raises(KeyboardInterrupt):
        shield.run(lambda: steps.append("work"), undo=lambda: steps.append("undo"))
    # The helper launched before the interrupt, but hasn't run a single
    # instruction. It must either skip the work or undo it itself.
    for job in delayed:
        job.run()
    assert steps in ([], ["work", "undo"])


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


@pytest.mark.parametrize("wake", [True, False])
def test_second_ctrl_c_is_raised_while_the_work_is_still_running(
    ctrl_c: CtrlC,
    wake: bool,
) -> None:
    release = threading.Event()
    finished = threading.Event()

    def work() -> None:
        ctrl_c.send()
        if wake:
            ctrl_c.send()
        else:
            # Queue a signal without waking the underlying lock wait, as
            # when SIGINT arrives just before the main thread blocks.
            _thread.interrupt_main()
        release.wait(_TIMEOUT_SECONDS)
        finished.set()

    with pytest.raises(KeyboardInterrupt):
        _LifecycleShield().run(work)

    assert not finished.is_set()
    release.set()
    assert finished.wait(_TIMEOUT_SECONDS)


def test_second_ctrl_c_leaves_the_helper_thread_to_undo_the_work(
    ctrl_c: CtrlC, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    undone = threading.Event()
    steps: list[str] = []

    def no_more_threads(job: _Job) -> bool:
        return False

    def work() -> None:
        monkeypatch.setattr(shield_module, "_start_registered_thread", no_more_threads)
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


@pytest.mark.parametrize("interrupt_recovery", [False, True])
def test_next_call_waits_for_one_a_second_ctrl_c_abandoned(
    ctrl_c: CtrlC, interrupt_recovery: bool
) -> None:
    shield = _LifecycleShield()
    if interrupt_recovery:
        shield._abandoned = _Job(ctrl_c.send, report=True)
    next_call_made = threading.Event()
    release = threading.Event()
    steps: list[str] = []

    def abandoned() -> None:
        if not interrupt_recovery:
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


@pytest.mark.parametrize("thread_starts", [False, True])
def test_interrupted_thread_start_runs_the_work_once(
    monkeypatch: pytest.MonkeyPatch, thread_starts: bool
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
            raise KeyboardInterrupt

    monkeypatch.setattr(threading, "Thread", _InterruptedOnce)
    runs: list[str] = []

    with pytest.raises(KeyboardInterrupt):
        _LifecycleShield().run(lambda: runs.append("work"))

    assert runs == ["work"]


class _Unstartable(threading.Thread):
    def start(self) -> None:
        raise RuntimeError("can't create new thread at interpreter shutdown")


def test_finalization_never_waits_for_a_new_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shield_module, "is_finalizing", lambda: True)
    workers: list[threading.Thread] = []

    _LifecycleShield().run(lambda: workers.append(threading.current_thread()))

    assert workers == [threading.main_thread()]


@pytest.mark.parametrize("timer", [False, True])
def test_finalizer_cannot_wait_for_a_frozen_helper(
    monkeypatch: pytest.MonkeyPatch, timer: bool
) -> None:
    monkeypatch.setattr(shield_module, "is_finalizing", lambda: True)
    shield = _LifecycleShield()
    if timer:
        shield.current.interrupted = True
        shield._caller["owner"] = shield.current
    else:
        pending = shield_module._Job(lambda: None, report=True)
        pending._claim["owner"] = object()
        shield._abandoned = pending

    def unexpected_wait(*args: object) -> None:
        pytest.fail("another Python thread cannot run this late")

    monkeypatch.setattr(shield_module.time, "sleep", unexpected_wait)
    monkeypatch.setattr(shield_module._Job, "wait", unexpected_wait)
    with pytest.raises(_LifecycleBusyError):
        shield.run(lambda: pytest.fail("cannot take over the recorder"))
    with pytest.raises(_LifecycleBusyError):
        shield.finish(lambda: pytest.fail("cannot finish another call"))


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
