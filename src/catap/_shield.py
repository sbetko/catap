"""Prevent Ctrl-C from interrupting start(), stop(), or close() mid-call.

Python raises KeyboardInterrupt only on the main thread, where it can land at
almost any point. If a lifecycle call runs directly on the main thread, an
interrupt between Core Audio calls can leave a tap, aggregate device, or
partial file behind. ``_LifecycleShield`` runs the call on a helper thread
while the main thread waits, so Ctrl-C can only interrupt the wait.

Other exceptions raised by signal handlers, such as SystemExit from a SIGTERM
handler, are handled the same way.
"""

from __future__ import annotations

import _thread
import sys
import threading
from collections.abc import Callable
from contextvars import copy_context
from queue import SimpleQueue

from catap._recording_support import _HELPER_THREAD_NAME, _add_secondary_failure


class _Job:
    """Single-run state for a shielded call and its optional undo."""

    def __init__(
        self,
        work: Callable[[], object],
        undo: Callable[[], object] | None,
        gate: threading.Lock,
    ) -> None:
        self._work = work
        self._undo = undo
        self._gate = gate
        self._claim = threading.Lock()
        # Main-thread flags: interrupted on first Ctrl-C, abandoned on second.
        self.interrupted = False
        self.abandoned = False
        self.undone = False
        self.finished = False
        # Held until run() finishes, so the main thread can block on it.
        self.done = threading.Lock()
        self.done.acquire()
        self.error: BaseException | None = None

    def run(self) -> None:
        # If Ctrl-C interrupts Thread.start(), the main thread cannot tell
        # whether the thread started, so it starts another. Whichever thread
        # acquires _claim first runs the job, and the other exits immediately.
        if not self._claim.acquire(blocking=False):
            return
        try:
            # A call abandoned after a second Ctrl-C may still hold the gate.
            with self._gate:
                self._work()
                # Run undo here so it still runs if a second Ctrl-C made the main
                # thread stop waiting.
                if self.interrupted and self._undo is not None:
                    self.undone = True
                    self._undo()
        except BaseException as exc:
            self.error = exc
        finally:
            self.finished = True
            self.done.release()
        # The main thread stopped waiting and will not inspect self.error, so
        # re-raise it here to surface through threading.excepthook.
        if self.abandoned and self.error is not None:
            raise self.error


def _start_on_cpython_314(thread: threading.Thread) -> None:
    """Keep Thread.start() out of the reach of Python signal handlers.

    On CPython 3.14 an interrupt can leak the thread registry lock just as
    Thread.start() acquires it (python/cpython#148874). The helper then
    waits forever for the main thread, which is waiting for the helper.
    Only registration needs the extra thread. The helper remains a normal
    Thread so the exit hook can join it and threading.excepthook still runs.
    """
    result: SimpleQueue[BaseException | None] = SimpleQueue()
    # A raw thread starts with an empty context, even on free-threaded builds
    # where Thread.start() normally copies the caller's context.
    context = copy_context()

    def start() -> None:
        try:
            context.run(thread.start)
        except BaseException as exc:
            result.put(exc)
        else:
            result.put(None)

    _thread.start_new_thread(start, ())
    error = result.get()
    if error is not None:
        try:
            raise error
        finally:
            del error  # Break the reference cycle through this frame.


def _start_helper_thread(job: _Job) -> None:
    """Start a helper thread for ``job``, or run inline if a thread cannot start."""
    # A daemon thread, so a call stuck behind a callback that never returns
    # can't keep the interpreter from exiting.
    thread = threading.Thread(target=job.run, name=_HELPER_THREAD_NAME, daemon=True)
    handled = sys.exception()
    try:
        if sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 14):
            _start_on_cpython_314(thread)
        else:
            thread.start()
        return
    except RuntimeError as exc:
        # Thread.start() waits on an Event. Ctrl-C during Condition.wait() can
        # unwind before the lock is re-acquired, turning the interrupt into
        # RuntimeError("release unlocked lock") with the interrupt in
        # __context__. Ignore __context__ if it is an outer exception the
        # caller was already handling.
        interrupt = exc.__context__
        if interrupt is not None and interrupt is not handled:
            raise interrupt from None
    # No thread could start: either the process is at its thread limit, or
    # Python 3.12.0-3.12.2 is exiting (when the exit hook's fallback calls
    # stop() on the main thread). Running the job here leaves it open to
    # Ctrl-C, as noted in the README.
    job.run()


def _run_on_helper_thread(
    job: _Job, interrupt: BaseException | None
) -> BaseException | None:
    """Run ``job`` on a helper thread and wait until it finishes.

    If ``interrupt`` is already set, any new exception interrupting the wait
    propagates immediately while the helper thread finishes ``job`` in the
    background. Otherwise, the first interrupting exception is captured and
    returned, and only a second one propagates immediately.
    """
    started = False
    try:
        while True:
            try:
                if not started:
                    _start_helper_thread(job)
                    started = True
                # Ctrl-C can arrive right as acquire() returns, after done has been
                # consumed. Check job.finished so retrying does not deadlock on a
                # second acquire().
                while not job.finished:
                    job.done.acquire()
                return interrupt
            except BaseException as exc:
                job.interrupted = True
                if interrupt is not None:
                    raise
                interrupt = exc
    except BaseException:
        job.abandoned = True
        raise
    finally:
        # Break the reference cycle between interrupt's traceback and this frame.
        del interrupt


class _LifecycleShield:
    """Runs an object's lifecycle calls on a helper thread, shielded from Ctrl-C."""

    def __init__(self) -> None:
        # Held by the helper thread while it works. A call made after a second
        # Ctrl-C abandoned an earlier one waits here for it to finish.
        self._gate = threading.Lock()

    def run(
        self,
        work: Callable[[], object],
        *,
        undo: Callable[[], object] | None = None,
    ) -> None:
        """Run ``work`` to completion, then raise any Ctrl-C that arrived.

        On the main thread, ``work`` runs on a helper thread. The first Ctrl-C
        is deferred until ``work`` finishes. If ``work`` succeeded and ``undo``
        is given, ``undo`` runs before the interrupt is raised. A second Ctrl-C
        propagates immediately while the helper thread finishes ``work`` (and
        ``undo``, if any) in the background.

        Off the main thread, ``work`` runs directly on the calling thread since
        only the main thread receives KeyboardInterrupt.
        """
        if threading.current_thread() is not threading.main_thread():
            work()
            return

        job = _Job(work, undo, self._gate)
        interrupt = _run_on_helper_thread(job, None)
        # CPython checks for pending signals on function calls, backward jumps,
        # and C calls. Keep the no-interrupt return path free of those so Ctrl-C
        # cannot fire between ``work`` finishing and returning to the caller.
        #
        # ``error``'s traceback references ``job`` through ``job.run``'s frame,
        # so clear ``job.error`` to break the cycle.
        error = job.error
        job.error = None
        undone = job.undone
        try:
            if interrupt is None:
                if error is not None:
                    raise error
                return

            if undo is not None and error is None and not undone:
                # Ctrl-C arrived after the helper thread checked job.interrupted.
                undo_job = _Job(undo, None, self._gate)
                _run_on_helper_thread(undo_job, interrupt)
                error = undo_job.error
                undo_job.error = None
                undone = True
            if error is not None:
                _add_secondary_failure(
                    interrupt,
                    "Failed to undo the interrupted call"
                    if undone
                    else "The interrupted call also failed",
                    error,
                )
            raise interrupt
        finally:
            # Break reference cycles between the raised traceback and this frame.
            del error, interrupt
