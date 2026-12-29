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
import threading
import time
import traceback
from collections.abc import Callable
from contextvars import copy_context
from functools import partial
from queue import SimpleQueue
from sys import is_finalizing

from catap._recording_support import (
    _HELPER_THREAD_NAME,
    _add_secondary_failure,
    _LifecycleBusyError,
)


class _Job:
    """One operation that any number of helpers can offer to run."""

    def __init__(
        self,
        work: Callable[[], object],
        *,
        report: bool = False,
    ) -> None:
        self._work: Callable[[], object] | None = work
        self._report = report
        self._claim: dict[str, object] = {}
        self.finished = False
        self.done = threading.Lock()
        self.done.acquire()
        self.error: BaseException | None = None
        self.after: _Job | None = None

    def run(self, *, inline: bool = False) -> None:
        # Ctrl-C can interrupt Thread.start() before or after launch.
        # Only the first helper to claim the job may run it.
        owner = object()
        try:
            if self._claim.setdefault("owner", owner) is not owner:
                return
            assert self._work is not None
            self._work()
        except BaseException as exc:
            if not self._claim or self._claim["owner"] is not owner:
                raise
            if not self._report:
                self.error = exc
            elif inline and isinstance(exc, Exception):
                # Cleanup on an exit worker must not skip its own stop
                # when it takes over a different call that failed.
                traceback.print_exception(exc)
            else:
                raise  # Let threading.excepthook report abandoned work.
        finally:
            # Even the inline fallback can be interrupted as it claims
            # the job. Never leave later callers waiting on a lost owner.
            if self._claim and self._claim["owner"] is owner:
                self._work = None
                self.finished = True
                self.done.release()
        if self.after is not None:
            self.after.run()

    def wait(self) -> None:
        # An interrupt can land just as acquire() consumes the release.
        # Never acquire it twice after the helper finishes.
        while not self.finished:
            # SIGINT just before the lock blocks can leave a Python signal
            # pending indefinitely. Give it a chance to interrupt a stuck stop.
            self.done.acquire(timeout=0.01)

    def finish(self) -> None:
        """Take over an interrupted launch or wait for the original helper."""
        self.run()
        self.wait()
        if self.error is not None:
            error = self.error
            self.error = None
            raise error


def _settle(work: _Job, undo: _Job | None) -> None:
    """After two interrupts, finish the work and undo only a successful start."""
    if undo is not None and work._claim.setdefault("owner", None) is None:
        # No helper started the recording. Prevent a late arrival from
        # claiming it after we have moved on to a different take.
        work._work = None
        return
    work.finish()
    if undo is not None:
        undo.finish()


def _start_registered_thread(job: _Job) -> bool:
    """Keep helper registration and its weakref callbacks off the main thread.

    An interrupt between registration and launch can leave an unstarted
    thread holding the job and its owner forever. CPython 3.14 can also
    leak the registry lock (python/cpython#148874), deadlocking the helper.
    A weakref callback that drops a finished Thread can also swallow a
    signal exception. Create and release the Thread on the starter. Keep
    it joinable for the exit hook and threading.excepthook.
    """
    result: SimpleQueue[BaseException | None] = SimpleQueue()
    # A raw thread starts with an empty context, even on free-threaded builds
    # where Thread.start() normally copies the caller's context.
    context = copy_context()

    def start() -> None:
        try:
            # A permanently blocked callback must not prevent process exit.
            thread = threading.Thread(
                target=job.run, name=_HELPER_THREAD_NAME, daemon=True
            )
            context.run(thread.start)
        except BaseException as exc:
            result.put(exc)
        else:
            result.put(None)

    try:
        _thread.start_new_thread(start, ())
    except RuntimeError as exc:
        # Only a failure from the C launcher itself permits an inline
        # fallback. A Python signal handler leaves its own traceback.
        if exc.__traceback__ is not None and exc.__traceback__.tb_next is not None:
            raise
        return False

    # A signal can also raise RuntimeError while we wait for registration.
    # It belongs to the caller, unlike an error sent back by the starter.
    error = result.get()
    if error is None:
        return True
    try:
        if isinstance(error, RuntimeError):
            if error.__context__ is None:
                return False
            raise error.__context__ from None
        raise error
    finally:
        del error  # Break the reference cycle through this frame.


def _start_helper_thread(job: _Job, *, fallback: bool = True) -> None:
    """Start a helper. Never run abandoned cleanup inline on a second Ctrl-C."""
    # No thread could start: either the process is at its thread limit, or
    # Python 3.12.0-3.12.2 is exiting (when the exit hook's fallback calls
    # stop() on the main thread). Running the job here leaves it open to
    # Ctrl-C, as noted in the README.
    if not _start_registered_thread(job) and fallback:
        job.run(inline=True)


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
                job.wait()
                return interrupt
            except BaseException as exc:
                if interrupt is not None:
                    raise
                interrupt = exc
    finally:
        # Break the reference cycle between interrupt's traceback and this frame.
        del interrupt


class _Call:
    """Whether the caller accepted the result of this specific operation."""

    accepted = False
    interrupted = False
    incomplete = False


class _LifecycleShield:
    """Runs an object's lifecycle calls on a helper thread, shielded from Ctrl-C."""

    def __init__(self, busy: str = "Recorder is already starting or stopping") -> None:
        self._busy = busy
        self._caller: dict[str, _Call] = {}
        self.worker_rejections: dict[threading.Thread, str] = {}
        self.current = _Call()
        self._abandoned: _Job | None = None

    def _abandon(self, work: _Job, undo: _Job | None) -> None:
        """Give a running helper first chance to finish interrupted cleanup."""
        cleanup = self._abandoned
        assert cleanup is not None
        for job in (work, undo):
            if job is not None:
                # Include a launched helper that hasn't claimed its job
                # yet. We might not be able to start a cleanup thread.
                job.after = cleanup
                if job._claim and not job.finished:
                    return
        # Both interrupts may precede a helper's first instruction or
        # follow its last. Any late helper competes for the same job.
        _start_helper_thread(cleanup, fallback=False)

    def finish(self, work: Callable[[], object], call: _Call | None = None) -> None:
        """Wait for the current call before required timer or exit cleanup.

        Only the owner or an exit worker can wait here. A public call
        from a callback still has to fail fast to avoid a self-join.
        """

        self.run(work, finish_pending=call or _Call())

    def run(
        self,
        work: Callable[[], object],
        *,
        undo: Callable[[], object] | None = None,
        finish_pending: _Call | None = None,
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
        thread = threading.current_thread()
        # A callback must not claim even the session's outer guard. Otherwise
        # its rejected call can prevent the owner from closing the recording.
        if (message := self.worker_rejections.get(thread)) is not None:
            raise RuntimeError("Already recording" if undo is not None else message)
        main = thread is threading.main_thread()
        if is_finalizing():
            # Existing helpers can no longer run. CPython 3.11 can even
            # accept a new thread without ever running its target.
            pending = self._abandoned
            if self._caller or (pending is not None and not pending.finished):
                raise _LifecycleBusyError(self._busy)
            main = False
        claim = self._caller
        owner = finish_pending or _Call()
        try:
            # Do not wait behind stop(), which can itself be joining the
            # caller. A single setdefault on a literal key claims the call
            # without acquiring a Python lock on the interruptible thread.
            while (active := claim.setdefault("owner", owner)) is not owner:
                # An interrupted timer can still be closing the session on
                # behalf of this main thread. Let its next call wait for that
                # cleanup, just as it would after an interrupted stop().
                if finish_pending is None and not (main and active.interrupted):
                    raise _LifecycleBusyError(self._busy)
                time.sleep(0.01)
                claim = self._caller

            previous = self._abandoned
            interrupt = None
            if previous is not None and not previous.finished:
                if main:
                    interrupt = _run_on_helper_thread(previous, None)
                elif finish_pending is not None:
                    previous.run(inline=True)
                    previous.wait()
                elif not previous._claim:
                    # Retry a failed launch without risking a self-join.
                    _start_helper_thread(previous, fallback=False)
                if not previous.finished:
                    raise _LifecycleBusyError(self._busy)
            self._abandoned = None
            # A late helper from the previous call still belongs to that
            # call until cleanup has finished.
            self.current = owner
            if not main:
                work()
                owner.accepted = True
                return

            job = _Job(work)
            rollback = _Job(undo) if undo is not None else None
            # Register the recovery action before launch. Even if another
            # signal interrupts the handoff, the next call or exit can
            # still finish the interrupted operation before moving on.
            self._abandoned = _Job(partial(_settle, job, rollback), report=True)
            try:
                interrupt = _run_on_helper_thread(job, interrupt)
                result = job
                if interrupt is not None:
                    if job.error is None and rollback is not None:
                        _run_on_helper_thread(rollback, interrupt)
                        result = rollback
                    if result.error is not None:
                        _add_secondary_failure(
                            interrupt,
                            "Failed to undo the interrupted call"
                            if result is rollback
                            else "The interrupted call also failed",
                            result.error,
                        )
            except BaseException:
                self._abandon(job, rollback)
                raise

            # Avoid calls on the normal return path where another interrupt
            # could arrive. Clear references held by exception tracebacks.
            self._abandoned = None
            error = result.error
            result.error = None
            try:
                if interrupt is not None:
                    raise interrupt
                if error is not None:
                    raise error
                owner.accepted = True
            finally:
                del error, interrupt
        finally:
            if claim and claim["owner"] is owner:
                self._caller = {}
