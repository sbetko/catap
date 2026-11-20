"""Shared helpers for recorder, worker, and session internals."""

from __future__ import annotations

import threading
import time
import traceback
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TypeAlias, TypeVar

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
            f"Native recorder drain failed: {exc}",
            exc,
        )
        assert isinstance(failure, RuntimeError)
        record_failure(failure)
    finally:
        done_event.set()


def _validate_recording_target(
    output_path: str | Path | None,
    on_buffer: Callable[[AudioBuffer], None] | None,
) -> Path | None:
    """Normalize the recording target and reject target-less captures."""
    normalized_output_path = Path(output_path) if output_path else None
    if normalized_output_path is None and on_buffer is None:
        raise ValueError(
            "output_path must be provided unless on_buffer is set for streaming mode"
        )
    return normalized_output_path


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
