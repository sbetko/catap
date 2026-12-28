"""Shared helpers for recorder, worker, and session internals."""

from __future__ import annotations

import atexit
import contextlib
import os
import sys
import threading
import time
import traceback
import unicodedata
import weakref
from collections.abc import Callable, Generator, Sequence
from pathlib import Path
from typing import Protocol, TypeAlias, TypeVar

from catap.audio_buffer import AudioBuffer

_RecordingFailure: TypeAlias = OSError | RuntimeError
_ErrorT = TypeVar("_ErrorT", bound=BaseException)

_DEFAULT_MAX_PENDING_BUFFERS = 256
_NATIVE_DRAIN_IDLE_INTERVAL_SECONDS = 0.001
_NATIVE_FAILURE_POLL_INTERVAL_SECONDS = 0.1


def _run_native_drain_loop(
    stop_event: threading.Event,
    abort_event: threading.Event,
    done_event: threading.Event,
    *,
    drain: Callable[[], bool],
    poll_failure: Callable[[], None],
    record_failure: Callable[[RuntimeError], None],
) -> None:
    """Drain audio from the native ring to the workers until stopped or aborted.

    ``drain`` reads until the ring is empty or ``abort_event`` is set and
    returns whether it read anything. On a clean stop, callers set ``stop_event``
    only after stopping the audio device, so one final ``drain()`` pass catches
    any last buffer written before the IOProc stopped. ``abort_event`` skips that
    final pass.
    """
    next_failure_poll = 0.0
    try:
        while True:
            drained = drain()
            if abort_event.is_set():
                return
            if stop_event.is_set():
                drain()
                return
            now = time.monotonic()
            if now >= next_failure_poll:
                poll_failure()
                next_failure_poll = now + _NATIVE_FAILURE_POLL_INTERVAL_SECONDS
            if not drained:
                stop_event.wait(_NATIVE_DRAIN_IDLE_INTERVAL_SECONDS)
    except BaseException as exc:
        failure = _translate_exception(
            RuntimeError,
            f"Drain thread failed: {exc}",
            exc,
        )
        assert isinstance(failure, RuntimeError)
        record_failure(failure)
    finally:
        done_event.set()


# Shared with _shield.py so the exit hook can find and join helper threads.
_HELPER_THREAD_NAME = "catap-lifecycle"
# Total time the interpreter-exit hook waits for live recorders to stop.
_EXIT_STOP_TIMEOUT_SECONDS = 30.0
_EXIT_STOP_RETRY_INTERVAL_SECONDS = 0.01


class _LifecycleBusyError(RuntimeError):
    """start() or stop() was called while another one is still running."""


class _NotRecordingError(RuntimeError):
    """stop() was called with nothing recording and nothing left to clean up."""


class _PublicationError(OSError):
    """A multitrack save failed. Retrying cleanup can change the recovery paths."""


class _BackupCleanupError(_PublicationError):
    """All tracks were saved, but a previous output's backup needs cleanup."""


class _ExitStoppable(Protocol):
    _lifecycle_state: str

    @property
    def needs_cleanup(self) -> bool: ...

    def stop(self) -> None: ...


def _is_live(recorder: _ExitStoppable) -> bool:
    """True from the moment start() claims ``recorder`` until it is idle again."""
    return recorder._lifecycle_state != "idle" or recorder.needs_cleanup


# Every capture that has been started. The references are weak so that the
# registry does not keep an idle recorder alive after the program drops it.
_EXIT_STOP_RECORDERS: weakref.WeakSet[_ExitStoppable] = weakref.WeakSet()
_EXIT_STOP_LOCK = threading.Lock()
_exit_stop_begun = False


@contextlib.contextmanager
def _exit_stop_registered(recorder: _ExitStoppable) -> Generator[None]:
    """Register ``recorder`` with the interpreter-exit hook.

    Callers transition out of ``"idle"`` inside this context manager while
    holding ``_EXIT_STOP_LOCK``. That serializes startup against the exit
    hook's snapshot, so a starting recorder is either caught by the hook or
    rejected because shutdown has already begun.
    """
    with _EXIT_STOP_LOCK:
        if _exit_stop_begun:
            raise RuntimeError(
                "Cannot start recording while the interpreter is exiting"
            )
        _EXIT_STOP_RECORDERS.add(recorder)
        yield


def _stop_recorder_at_exit(recorder: _ExitStoppable) -> None:
    """Stop ``recorder`` and print any error rather than raising.

    In the unthreaded fallback, an uncaught exception on the main thread
    would skip stopping the remaining recorders.
    """
    while True:
        try:
            recorder.stop()
        except _LifecycleBusyError:
            # A start() or stop() is still running on another thread. Let it
            # finish, then stop whatever it left live.
            time.sleep(_EXIT_STOP_RETRY_INTERVAL_SECONDS)
            continue
        except _NotRecordingError:
            pass  # It left nothing live.
        except Exception:
            traceback.print_exc()
        return


def _stop_live_recorders_at_exit() -> None:
    """Stop and finalize any recordings still running at interpreter exit.

    Each ``stop()`` runs in its own daemon thread under a shared deadline so
    a stuck callback can't hang shutdown. Python 3.12.0-3.12.2 forbids
    spawning threads during shutdown, so we fall back to stopping them
    sequentially on the current thread (without a timeout).
    """
    global _exit_stop_begun
    with _EXIT_STOP_LOCK:
        _exit_stop_begun = True
        recorders = [
            recorder for recorder in _EXIT_STOP_RECORDERS if _is_live(recorder)
        ]

    threads: list[threading.Thread] = []
    unthreaded: list[_ExitStoppable] = []
    for recorder in recorders:
        thread = threading.Thread(
            target=_stop_recorder_at_exit,
            args=(recorder,),
            name="catap-exit-stop",
            daemon=True,
        )
        try:
            thread.start()
        except RuntimeError:
            unthreaded.append(recorder)
        else:
            threads.append(thread)

    deadline = time.monotonic() + _EXIT_STOP_TIMEOUT_SECONDS
    for recorder in unthreaded:
        _stop_recorder_at_exit(recorder)
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    # Wait for helper threads abandoned by a second Ctrl-C so they can finish
    # cleanup and print any error after the recorder is already idle.
    for thread in threading.enumerate():
        # Skip unstarted threads (for example after Ctrl-C in Thread.start()),
        # because join() raises RuntimeError on them.
        if thread.name == _HELPER_THREAD_NAME and thread.is_alive():
            thread.join(max(0.0, deadline - time.monotonic()))

    unfinished = sum(thread.is_alive() for thread in threads)
    if unfinished:
        noun = "recording was" if unfinished == 1 else "recordings were"
        print(
            f"catap: {unfinished} {noun} still stopping at exit and may not "
            "have been saved. Look for a .partial file beside the output path.",
            file=sys.stderr,
        )


atexit.register(_stop_live_recorders_at_exit)
# Core Audio doesn't survive fork(), so a forked child can't start new
# recordings or stop inherited ones. Unregister the exit hook in the child
# and leave inherited recorders to the parent.
os.register_at_fork(
    after_in_child=lambda: atexit.unregister(_stop_live_recorders_at_exit)
)


def _caseless_key(text: str) -> str:
    """Return a key that matches for names APFS treats as the same filename.

    APFS ignores the Unicode normalization form of a name and, on the default
    case-insensitive volume, its case. The key is Unicode canonical caseless
    matching: NFD, case fold, NFD.
    """
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())


def _output_path_key(path: Path) -> str:
    """Return a key that matches for output paths pointing to the same output file.

    ``resolve(strict=False)`` collapses relative components and existing
    symlinked parents. Paths differing only in case always produce the same
    key, even on case-sensitive volumes, because catap does not check volume
    case sensitivity.
    """
    return _caseless_key(str(path.resolve(strict=False)))


def _normalize_track_output_paths(
    output_paths: str | Path | Sequence[str | Path | None],
    track_count: int,
    on_track_buffer: Callable[[int, AudioBuffer], None] | None,
) -> list[Path | None]:
    """Require a destination or callback on every track."""
    if isinstance(output_paths, (str, Path)):
        output_paths = [output_paths] if output_paths else []
    if len(output_paths) != track_count:
        raise ValueError(
            f"Expected {track_count} output paths (input streams first, "
            f"then taps), got {len(output_paths)}"
        )

    paths: list[Path | None] = []
    for index, path in enumerate(output_paths):
        if path == "":
            raise ValueError(f"output_paths[{index}] must not be empty")
        paths.append(Path(path) if path is not None else None)

    _validate_distinct_output_paths(paths)
    if on_track_buffer is None and None in paths:
        missing = [index for index, path in enumerate(paths) if path is None]
        raise ValueError(
            "Every track needs an output path unless on_track_buffer is set; "
            f"track(s) {missing} have neither"
        )
    return paths


def _validate_distinct_output_paths(paths: Sequence[Path | None]) -> None:
    """Check both names and hard links when building or restarting a capture."""
    # With no other path to collide with, let setup report any open error.
    if sum(path is not None for path in paths) < 2:
        return
    names: dict[str, int] = {}
    files: dict[tuple[int, int], int] = {}
    for index, path in enumerate(paths):
        if path is None:
            continue
        try:
            key = _output_path_key(path)
        except (OSError, RuntimeError) as exc:
            raise ValueError(
                f"Could not resolve output path for track {index}: {path}: {exc}"
            ) from exc
        previous = names.setdefault(key, index)
        if previous == index:
            # Same identity check as Path.samefile(), with one stat per path.
            with contextlib.suppress(OSError):
                info = path.stat()
                previous = files.setdefault((info.st_dev, info.st_ino), index)
        if previous != index:
            raise ValueError(
                "Output paths for tracks "
                f"{previous} and {index} refer to the same output file: "
                f"{paths[previous]} and {path}"
            )


def _validate_recording_target(
    output_path: str | Path | None,
    on_buffer: Callable[[AudioBuffer], None] | None,
) -> Path | None:
    """Normalize the recording target and reject target-less captures."""
    if output_path == "":
        raise ValueError("output_path must not be empty. Use None to stream only.")
    if output_path is None and on_buffer is None:
        raise ValueError(
            "output_path must be provided unless on_buffer is set for streaming mode"
        )
    return Path(output_path) if output_path is not None else None


def _validate_max_pending_buffers(value: int) -> int:
    """Validate and normalize the recorder queue bound."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError("max_pending_buffers must be an integer")
    if value <= 0:
        raise ValueError("max_pending_buffers must be greater than 0")
    return value


def _add_secondary_failure(
    primary: BaseException, summary: str, secondary: BaseException
) -> None:
    """Attach a secondary failure's traceback to ``primary`` as a note."""
    primary.add_note(
        f"{summary}:\n{''.join(traceback.format_exception(secondary)).rstrip()}"
    )


def _close_on_exit(
    close: Callable[[], None], block_exc: BaseException | None, summary: str
) -> None:
    """Call ``close`` as a ``with`` block ends.

    If the block raised, its exception takes precedence over an error from
    ``close``, which is added to it as a note under ``summary``. Ctrl-C and
    ``SystemExit`` from ``close`` are raised either way.
    """
    try:
        close()
    except Exception as cleanup_exc:
        if block_exc is None:
            raise
        _add_secondary_failure(block_exc, summary, cleanup_exc)


def _combine_errors(
    summary: str,
    errors: Sequence[_ErrorT],
) -> _ErrorT:
    """Annotate the primary error with summary and secondary tracebacks."""
    primary = errors[0]
    primary.add_note(summary)

    for error in errors[1:]:
        primary.add_note(
            "Additional cleanup failure:\n"
            f"{''.join(traceback.format_exception(error)).rstrip()}"
        )

    return primary


def _translate_exception(
    error_type: type[OSError] | type[RuntimeError],
    message: str,
    cause: BaseException,
) -> _RecordingFailure:
    """Create an exception with an explicit cause chain."""
    try:
        raise error_type(message) from cause
    except error_type as wrapped:
        return wrapped
