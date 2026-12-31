"""Capture one or more tracks through a shared aggregate device.

A single aggregate device combines the taps (and optionally a hardware
input device) so every track shares a clock. The native IOProc queues
each callback's buffers as an atomic group tagged with a buffer index,
and the drain thread offers each group independently to WAV writers and
callback workers.

Track order matches the aggregate's input stream order: the input device's
streams first (when present), then taps in ``tap_ids`` order.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import math
import os
import stat
import tempfile
import threading
import time
from _thread import LockType, allocate_lock
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from sys import is_finalizing
from typing import Literal

from catap._capture_engine import (
    _TapCaptureEngine,
    _TapCaptureSession,
    _TapStreamFormat,
)
from catap._capture_support import (
    _ABANDONED_NATIVE_CAPTURES,
    _ABANDONED_NATIVE_CAPTURES_LOCK,
    _NATIVE_SLOT_FRAME_CAPACITY,
    _CompositeDriftWatch,
    _native_recorder_stat_errors,
    _packed_bytes_per_frame,
    _stream_format_change,
    _validate_tap_stream_format,
)
from catap._native_coreaudio import (
    NativeAudioChunk,
    NativeCoreAudioRecorder,
)
from catap._recording_support import (
    _add_secondary_failure,
    _BackupCleanupError,
    _combine_errors,
    _exit_stop_registered,
    _LifecycleBusyError,
    _NotRecordingError,
    _PublicationError,
    _translate_exception,
    _validate_distinct_output_paths,
)
from catap._recording_worker import (
    _AudioWorker,
    _PartialFile,
    _WorkerConfig,
    _WorkerGroup,
)
from catap._shield import _Call, _LifecycleShield
from catap.audio_buffer import AudioBuffer, AudioStreamFormat, _format_id_to_fourcc
from catap.bindings.tap import AudioTapNotFoundError
from catap.drift import DriftCompensationQuality
from catap.events import AudioPropertyEvent, kAudioObjectSystemObject

# A live IOProc outlasts its drain thread if a read fails. Property
# listeners are optional, and the exit registry holds only weak references.
# Keep the owner reachable until native teardown or safe abandonment.
_NATIVE_OWNERS: set[_CaptureCore] = set()
_NATIVE_OWNERS_LOCK = threading.Lock()

# Darwin's renamex_np checks the destination and moves in one operation.
_RENAME_EXCL = 0x00000004  # <sys/stdio.h>
_libc = ctypes.CDLL(None, use_errno=True)
_renamex_np = _libc.renamex_np
_renamex_np.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
_renamex_np.restype = ctypes.c_int

# Copy directly into the descriptor returned by mkstemp. Reopening its name
# could truncate another file before we have a chance to check its identity.
_COPYFILE_STAT = 1 << 1  # <copyfile.h>
_COPYFILE_DATA = 1 << 3
_fcopyfile = _libc.fcopyfile
_fcopyfile.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
_fcopyfile.restype = ctypes.c_int


def _lstat_if_present(path: Path) -> os.stat_result | None:
    """Treat only a missing name as absent. A failed lookup must stop recovery."""
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _unchanged_file(
    expected: os.stat_result | None, actual: os.stat_result | None
) -> bool:
    return (
        expected is not None
        and actual is not None
        and stat.S_ISREG(actual.st_mode)
        and os.path.samestat(expected, actual)
        and expected.st_size == actual.st_size
        and expected.st_mtime_ns == actual.st_mtime_ns
    )


def _open_for_reading(path: Path) -> int:
    # Refuse symlinks and avoid blocking if a FIFO took the file's place.
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)


def _matches_snapshot(
    path: Path, expected: os.stat_result | None, current: os.stat_result | None
) -> bool:
    """Confirm a matching lookup before relying on an output or backup.

    A stale directory entry can describe the original even after a rename
    replaced it. Check what actually opens under that name as well.
    """
    if not _unchanged_file(expected, current):
        return False
    fd = _open_for_reading(path)
    try:
        return _unchanged_file(expected, os.fstat(fd))
    finally:
        os.close(fd)


def _move_exclusive(source: Path, target: Path, identity: os.stat_result) -> None:
    """Move to a vacant name without overwriting a concurrent arrival."""
    if _renamex_np(os.fsencode(source), os.fsencode(target), _RENAME_EXCL) == 0:
        return
    error = ctypes.get_errno()
    if error != errno.ENOTSUP:
        raise OSError(error, os.strerror(error), source, None, target)
    # A lookup followed by replace() can clobber another file, even without
    # a concurrent writer if the lookup is stale. A hard link also claims
    # the name exclusively. If neither operation is supported, keep the files.
    os.link(source, target, follow_symlinks=False)
    if not _unchanged_file(identity, target.lstat()) or not _unchanged_file(
        identity, source.lstat()
    ):
        raise OSError(f"Could not verify linked files: {source}, {target}")
    source.unlink()


@dataclass(slots=True)
class _OutputBackup:
    """The copy of a previous output. Only the file we created is ours."""

    path: Path
    identity: os.stat_result | None = None
    complete: bool = False

    def verify(self) -> os.stat_result:
        current = self.path.lstat()
        if not _matches_snapshot(self.path, self.identity, current):
            raise OSError(f"Unverified backup at {self.path}")
        return current

    def discard(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.verify()
            self.path.unlink()

    def label(self) -> str:
        if self.complete:
            with contextlib.suppress(OSError):
                self.verify()
                return "Original backup"
        return "Unverified backup path"


@dataclass(slots=True)
class _OutputPublishEntry:
    """Retryable filesystem state for one track's output path."""

    track_index: int
    file: _PartialFile
    original: os.stat_result | None = None
    backup: _OutputBackup | None = None
    # A move is unconfirmed until it returns or we can see a candidate at
    # the destination. Seeing a file does not establish its identity.
    state: Literal["untouched", "unconfirmed", "observed", "restored"] = "untouched"

    @property
    def final_path(self) -> Path:
        return self.file.final_path

    def publish(self) -> None:
        if self.original is None:
            assert self.file.identity is not None
            _move_exclusive(self.file.partial_path, self.final_path, self.file.identity)
        else:
            self.file.partial_path.replace(self.final_path)

    def recognize_moved_copy(self, source: int) -> None:
        """Only compare a possible copy when the rename consumed the partial."""
        if _lstat_if_present(self.file.partial_path) is not None:
            return
        candidate = self.final_path.lstat()
        if not _unchanged_file(self.original, candidate):
            self.file.recognize_copy(source, candidate)

    def discard_backup(self) -> None:
        if self.backup is not None:
            self.backup.discard()
            self.backup = None

    def backup_details(self) -> str:
        if self.backup is None:
            return ""
        return (
            f". {self.backup.label()} for track {self.track_index} "
            f"({self.final_path}) at {self.backup.path}"
        )


@dataclass(slots=True)
class _OutputPublishTransaction:
    """In-memory transaction retained until commit or rollback completes."""

    entries: list[_OutputPublishEntry]
    # Error that stopped saving, or None if every track was saved. Every
    # stop() that rolls back re-raises it wrapped with each track's current
    # path.
    failure: BaseException | None = None


def _anchor_output_paths(paths: Sequence[Path | None]) -> list[Path | None]:
    """Resolve relative output paths against the current working directory.

    Reads cwd once for all tracks so a concurrent chdir while workers start
    can't split tracks across directories, then re-checks for collisions in
    case cwd changed since construction. Skips ``Path.cwd()`` when every path
    is already absolute, in case the working directory was removed.
    """
    anchored = list(paths)
    if any(path is not None and not path.is_absolute() for path in paths):
        working_directory = Path.cwd()
        anchored = [
            None if path is None else working_directory / path for path in paths
        ]
    _validate_distinct_output_paths(anchored)
    return anchored


@dataclass(frozen=True, slots=True)
class _CapturePolicy:
    """Capture and save behavior specific to each public recorder class."""

    # The error stop() raises when a buffer callback calls it.
    stop_in_callback_error: str
    # True saves every track or none, restoring replaced output files if a
    # track fails. False moves the single track's partial file directly.
    transactional_publish: bool
    # Watch the aggregate clock and input streams and verify them at stop.
    verify_aggregate_layout: bool


def _wait_interruptibly(wake: LockType, timeout: float | None) -> None:
    # A signal just before acquire() can remain pending until Python runs
    # again. Check periodically on the main thread, keeping the same deadline.
    interval = 0.25
    if threading.current_thread() is threading.main_thread():
        deadline = None if timeout is None else time.monotonic() + timeout
        while timeout is None or interval < timeout <= threading.TIMEOUT_MAX:
            if wake.acquire(timeout=interval):
                return
            if deadline is not None:
                timeout = max(0.0, deadline - time.monotonic())
    wake.acquire(timeout=-1 if timeout is None else timeout)


class _CaptureFailure:
    """Wake observers of just one capture, including on a clean stop."""

    def __init__(self) -> None:
        self.failed = False
        self._resolved = False
        self._waiters: set[LockType] = set()

    def for_start(self) -> _CaptureFailure:
        # A low-level caller can start waiting before the first start().
        # After stop, a slow waiter must keep its original result.
        return _CaptureFailure() if self._resolved else self

    def set(self) -> None:
        self.failed = True
        self.finish()

    def finish(self) -> None:
        self._resolved = True
        # Use pop() even for the final empty check so it synchronizes
        # with add() on free-threaded Python. Only the publisher that
        # removes a waiter may release its lock.
        while True:
            try:
                wake = self._waiters.pop()
            except KeyError:
                return
            wake.release()

    def wait(self, timeout: float | None) -> bool:
        if self._resolved or (timeout is not None and timeout <= 0):
            return self.failed
        # On CPython 3.11 and 3.12, SimpleQueue.get() can wait forever
        # if its deadline expires between lock attempts. Give each caller
        # a private lock. A publisher only releases it, so an interrupted
        # waiter cannot block shutdown.
        wake = allocate_lock()
        wake.acquire()
        try:
            # Register before rechecking so a concurrent finish either
            # wakes us or leaves the result visible here.
            self._waiters.add(wake)
            if not self._resolved:
                _wait_interruptibly(wake, timeout)
        finally:
            self._waiters.discard(wake)
        return self.failed


class _CaptureCore:
    """Shared capture implementation behind the public recorder classes.

    The public wrappers validate arguments and forward calls here. This
    class owns the Core Audio objects, native recorder, threads, lifecycle
    state, and Ctrl-C shield.
    """

    def __init__(
        self,
        *,
        tap_ids: list[int],
        output_paths: list[Path | None],
        on_track_buffer: Callable[[int, AudioBuffer], None] | None,
        max_pending_buffers: int,
        input_device_uid: str | None,
        input_stream_count: int,
        drift_compensation_quality: DriftCompensationQuality | None,
        policy: _CapturePolicy,
    ) -> None:
        self._policy = policy
        self.tap_ids = tap_ids
        self.output_paths = output_paths
        self.input_device_uid = input_device_uid
        self.input_stream_count = input_stream_count
        self.drift_compensation_quality = drift_compensation_quality
        self._on_track_buffer = on_track_buffer
        self.max_pending_buffers = max_pending_buffers
        track_count = len(output_paths)

        self._capture_engine = _TapCaptureEngine()
        self._capture_session: _TapCaptureSession | None = None
        self._aggregate_device_id: int | None = None
        self._native_recorder: NativeCoreAudioRecorder | None = None
        self._drift_watch: _CompositeDriftWatch | None = None
        self._capture_failure_event = _CaptureFailure()

        self._lifecycle_lock = threading.Lock()
        self._lifecycle_state = "idle"
        self._shield = _LifecycleShield()
        self._outer_shield = self._shield
        self._is_recording = False
        # The outer start must accept this take before it can replace a
        # file, even if cleanup of a canceled start is itself interrupted.
        self._start_call: _Call | None = None
        # State carried across an interrupted stop() until every file is saved,
        # kept, or deleted, so a retry cannot save a failed recording or only
        # some of its tracks.
        self._tap_check_due = False
        self._capture_errors: list[BaseException] = []
        self._files: dict[int, _PartialFile] = {}
        self._publish_transaction: _OutputPublishTransaction | None = None

        self._stats_lock = threading.Lock()
        self._next_sample_time: float | None = None
        self._sample_time_discontinuities = 0
        self._track_count = track_count
        self._track_has_audio = [False] * track_count

        self._start_tap_formats: dict[int, _TapStreamFormat] = {}
        self._start_input_stream_count = 0
        self._stream_formats: list[_TapStreamFormat] = []
        self._public_formats: list[AudioStreamFormat] = []
        self._mid_capture_drift_lock = threading.Lock()
        self._mid_capture_drift: list[str] = []
        self._callback_state_lock = threading.Lock()
        self._callbacks_enabled = True

        self._drain_thread: threading.Thread | None = None
        self._drain_stop_event: threading.Event | None = None
        self._drain_abort_event: threading.Event | None = None
        self._drain_done_event: threading.Event | None = None
        self._drain_failures: list[RuntimeError] = []

        self._writers = _WorkerGroup("WAV", self._capture_failure_event)
        self._callbacks = _WorkerGroup("callback", self._capture_failure_event)

    @property
    def track_count(self) -> int:
        """Number of tracks this recorder captures."""
        return self._track_count

    @property
    def _workers(self) -> list[_AudioWorker]:
        return self._writers.workers + self._callbacks.workers

    def _start_workers(self, paths: Sequence[Path | None]) -> None:
        """Start exactly one worker per requested output on each track."""
        for index in range(self.track_count):
            path = paths[index]
            if path is not None:
                self._writers.start_track(index, self._make_worker_config(index, path))
            if self._on_track_buffer is not None:
                self._callbacks.start_track(
                    index, self._make_worker_config(index, None)
                )
        # No user callback can run before the device starts.
        self._shield.worker_rejections = self._outer_shield.worker_rejections = {
            thread: self._policy.stop_in_callback_error
            for worker in self._workers
            if (thread := worker.thread) is not None
        }

    def _make_worker_config(
        self,
        track_index: int,
        output_path: Path | None,
    ) -> _WorkerConfig:
        stream_format = self._public_formats[track_index]
        convert_float_output = (
            stream_format.is_float and stream_format.bits_per_sample == 32
        )
        on_buffer: Callable[[AudioBuffer], None] | None = None
        if output_path is None and self._on_track_buffer is not None:
            user_callback = self._on_track_buffer

            def on_buffer(
                buffer: AudioBuffer,
                _track_index: int = track_index,
                _user_callback: Callable[[int, AudioBuffer], None] = user_callback,
            ) -> None:
                with self._callback_state_lock:
                    if not self._callbacks_enabled:
                        return
                try:
                    _user_callback(_track_index, buffer)
                except BaseException:
                    # Stop every track from starting further user callbacks
                    # after one shared callback fails. Calls already in flight
                    # on another track may finish.
                    with self._callback_state_lock:
                        self._callbacks_enabled = False
                    raise

        return _WorkerConfig(
            output_path=output_path,
            on_buffer=on_buffer,
            max_pending_buffers=self.max_pending_buffers,
            stream_format=stream_format,
            output_bits_per_sample=(
                16 if convert_float_output else stream_format.bits_per_sample
            ),
            convert_float_output=convert_float_output,
        )

    def _apply_stream_formats(
        self,
        formats: list[_TapStreamFormat],
        sample_rate: float,
    ) -> None:
        """Validate and store the aggregate's per-track stream formats.

        ``sample_rate`` is the aggregate's nominal rate. Every track is
        published at that rate: a tap stream's own format can report the
        tap's rate even when the aggregate's clock (an input device) runs at
        another rate and the tap's frames arrive resampled onto it.
        """
        expected = self.track_count
        if len(formats) != expected:
            raise OSError(
                "Aggregate device exposed an unexpected stream layout: "
                f"expected {expected} input stream(s) "
                f"({self.input_stream_count} device stream(s) plus "
                f"{len(self.tap_ids)} tap(s)), got {len(formats)}"
            )
        for stream_format in formats:
            _validate_tap_stream_format(stream_format)
        # Callers can configure the next take before stopping this one.
        self._start_input_stream_count = self.input_stream_count
        self._stream_formats = formats
        self._public_formats = [
            AudioStreamFormat(
                sample_rate=sample_rate,
                num_channels=stream_format.num_channels,
                bits_per_sample=stream_format.bits_per_sample,
                sample_type="float" if stream_format.is_float else "signed_integer",
                format_id=_format_id_to_fourcc(stream_format.format_id),
            )
            for stream_format in formats
        ]

    def _tap_change(self, tap_id: int) -> str | None:
        return _stream_format_change(
            f"Tap {tap_id} stream",
            self._start_tap_formats[tap_id],
            self._capture_engine.describe_tap_stream(tap_id),
            resampled=self._start_input_stream_count > 0,
        )

    def _aggregate_change(self) -> str | None:
        """Check the delivery clock and PCM layout against the worker formats."""
        device_id = self._aggregate_device_id
        if not self._policy.verify_aggregate_layout or device_id is None:
            return None
        rate = self._capture_engine.describe_aggregate_sample_rate(device_id)
        expected_rate = self._public_formats[0].sample_rate
        if rate != expected_rate:
            return (
                "Aggregate sample rate changed during capture "
                f"({expected_rate:g} Hz to {rate:g} Hz)"
            )
        current = self._capture_engine.describe_aggregate_input_streams(device_id)
        if len(current) != self.track_count:
            return (
                "Aggregate input stream count changed during capture "
                f"({self.track_count} to {len(current)})"
            )
        for index, stream in enumerate(current):
            change = _stream_format_change(
                f"Aggregate input stream {index}",
                self._stream_formats[index],
                stream,
                resampled=0 < self._start_input_stream_count <= index,
            )
            if change:
                return change
        return None

    def _record_mid_capture_drift(self, message: str) -> None:
        with self._mid_capture_drift_lock:
            if message not in self._mid_capture_drift:
                self._mid_capture_drift.append(message)
        # Teardown stays on the thread that later calls stop().
        self._capture_failure_event.set()

    def _on_drift_event(self, event: AudioPropertyEvent) -> None:
        if event.object_id != kAudioObjectSystemObject:
            # Tap, stream and clock notifications can arrive in any order,
            # including a rate notification when the clock hasn't changed.
            # A temporary read failure leaves verification to stop().
            with contextlib.suppress(OSError):
                if change := self._aggregate_change():
                    # Leave already queued audio with the workers. Stop feeding
                    # them groups whose format no longer matches their headers.
                    if (abort := self._drain_abort_event) is not None:
                        abort.set()
                    self._record_mid_capture_drift(change)
                    return
        # Only a system tap-list notification needs to check every tap.
        for tap_id in self._start_tap_formats:
            if event.object_id not in (tap_id, kAudioObjectSystemObject):
                continue
            try:
                change = self._tap_change(tap_id)
            except AudioTapNotFoundError:
                change = f"Tap {tap_id} disappeared during capture"
            except BaseException:
                continue
            if change:
                self._record_mid_capture_drift(change)

    def _start_drift_watch(self) -> None:
        with self._mid_capture_drift_lock:
            self._mid_capture_drift = []
        aggregate_id = (
            self._aggregate_device_id if self._policy.verify_aggregate_layout else None
        )
        stream_ids: list[int] = []
        if aggregate_id is not None:
            with contextlib.suppress(OSError):
                stream_ids = self._capture_engine.aggregate_input_stream_ids(
                    aggregate_id
                )
        try:
            self._drift_watch = _CompositeDriftWatch(
                self.tap_ids, self._on_drift_event, aggregate_id, stream_ids
            )
        except (OSError, RuntimeError, ValueError):
            self._drift_watch = None

    def _close_drift_watch(self) -> list[BaseException]:
        watch = self._drift_watch
        if watch is None:
            return []
        try:
            watch.close()
        except BaseException as exc:
            return [exc]
        self._drift_watch = None
        return []

    def _detect_tap_drift(self) -> list[BaseException]:
        """Return drift failures gathered mid-capture and at stop time."""
        with self._mid_capture_drift_lock:
            messages = list(self._mid_capture_drift)
        errors: list[BaseException] = [RuntimeError(message) for message in messages]

        for tap_id in self._start_tap_formats:
            try:
                change = self._tap_change(tap_id)
            except AudioTapNotFoundError as exc:
                errors.append(
                    _translate_exception(
                        OSError,
                        f"Tap {tap_id} disappeared during capture: {exc}",
                        exc,
                    )
                )
                continue
            except BaseException as exc:
                errors.append(
                    _translate_exception(
                        OSError,
                        f"Could not verify tap {tap_id} stream format at stop: {exc}",
                        exc,
                    )
                )
                continue
            if change and change not in messages:
                errors.append(RuntimeError(change))
        return errors

    def _create_native_recorder(self) -> NativeCoreAudioRecorder:
        frame_sizes = [
            _packed_bytes_per_frame(stream_format)
            for stream_format in self._stream_formats
        ]
        return NativeCoreAudioRecorder(
            # Each callback consumes one slot per track, so scale the shared
            # ring to keep max_pending_buffers meaningful per track.
            slot_count=self.max_pending_buffers * self.track_count,
            slot_capacity=_NATIVE_SLOT_FRAME_CAPACITY * max(frame_sizes),
            expected_channel_count=[
                stream_format.num_channels for stream_format in self._stream_formats
            ],
            bytes_per_frame=frame_sizes,
        )

    def _drain_native_group(
        self,
        native_recorder: NativeCoreAudioRecorder,
        abort_event: threading.Event,
    ) -> bool:
        """Read one complete group, returning False on empty or abort."""
        if abort_event.is_set():
            return False
        first_chunk = native_recorder.read()
        if first_chunk is None:
            return False
        group = [first_chunk]
        for _ in range(1, self.track_count):
            chunk = native_recorder.read()
            if chunk is None:
                raise RuntimeError(
                    "Native recorder exposed an incomplete audio buffer group"
                )
            group.append(chunk)
        self._validate_native_group(group)
        # The clock or layout can change while read() is in progress.
        if abort_event.is_set():
            return False
        self._check_sample_time(first_chunk)
        self._enqueue_native_group(group)
        return True

    def _check_sample_time(self, chunk: NativeAudioChunk) -> None:
        """Count whole-frame jumps once per group, before any worker drops."""
        # Only the drain thread advances this clock. A missing timestamp breaks
        # the comparison. A clock reset tells us nothing about frames lost.
        start = chunk.input_sample_time
        expected = self._next_sample_time
        self._next_sample_time = None if start is None else start + chunk.frame_count
        if start is not None and expected is not None and abs(start - expected) >= 1:
            with self._stats_lock:
                self._sample_time_discontinuities += 1

    def _validate_native_group(self, group: Sequence[NativeAudioChunk]) -> None:
        """Enforce the native all-buffers/same-timeline contract again."""
        if len(group) != self.track_count:
            raise RuntimeError(
                "Native recorder reported an unexpected audio buffer group "
                f"size: expected {self.track_count}, got {len(group)}"
            )
        frame_count = group[0].frame_count
        if frame_count <= 0:
            raise RuntimeError("Native recorder reported a non-positive frame count")
        sample_time = group[0].input_sample_time
        if sample_time is not None and not math.isfinite(sample_time):
            raise RuntimeError(
                "Native recorder reported a non-finite input sample time"
            )

        for track_index, chunk in enumerate(group):
            if chunk.buffer_index != track_index:
                raise RuntimeError(
                    "Native audio buffer group was torn or out of order: "
                    f"expected track {track_index}, got {chunk.buffer_index}"
                )
            if chunk.frame_count != frame_count:
                raise RuntimeError(
                    "Native audio buffer group reported unequal frame counts: "
                    f"track 0 has {frame_count}, track {track_index} has "
                    f"{chunk.frame_count}"
                )
            if chunk.input_sample_time != sample_time:
                raise RuntimeError(
                    "Native audio buffer group reported inconsistent input sample times"
                )
            expected_byte_count = frame_count * _packed_bytes_per_frame(
                self._stream_formats[track_index]
            )
            if len(chunk.data) != expected_byte_count:
                raise RuntimeError(
                    "Native audio buffer size did not match its track format: "
                    f"track {track_index} has {len(chunk.data)} byte(s), "
                    f"expected {expected_byte_count}"
                )

    def _enqueue_native_group(self, group: Sequence[NativeAudioChunk]) -> None:
        """Keep the tracks aligned within each independently bounded output."""
        writers = self._writers.enqueue(group)
        callbacks = self._callbacks.enqueue(group)
        # Callbacks cover every track. If only WAVs took this group, exclude
        # tracks with no output path from the silence check.
        for worker in callbacks or writers:
            index = worker.track_index
            if self._track_has_audio[index]:
                continue
            data = group[index].data
            if data.count(0) != len(data):
                with self._stats_lock:
                    self._track_has_audio[index] = True

    def _drain_loop(
        self,
        native_recorder: NativeCoreAudioRecorder,
        stop_event: threading.Event,
        abort_event: threading.Event,
        done_event: threading.Event,
    ) -> None:
        try:
            while True:
                drained = self._drain_native_group(native_recorder, abort_event)
                if abort_event.is_set():
                    return
                if stop_event.is_set():
                    # The last callback can land between an empty read and
                    # stop. A stopped device leaves at most one ring to drain.
                    remaining = self.max_pending_buffers
                    session = self._capture_session
                    if session is not None and session.started:
                        # Device stop failed. The IOProc can keep refilling
                        # the ring, so count its contents at a group boundary.
                        queued = native_recorder.stats().ring.queued_chunks
                        remaining = queued // self.track_count
                    for _ in range(remaining):
                        if not self._drain_native_group(native_recorder, abort_event):
                            break
                    return

                if native_recorder.capture_failed:
                    self._capture_failure_event.set()
                    if not drained:
                        # Once the native recorder reports a failure, reads skip
                        # the wait. Avoid spinning while we drain the ring.
                        stop_event.wait(0.001)
        except BaseException as exc:
            failure = _translate_exception(
                RuntimeError, f"Drain thread failed: {exc}", exc
            )
            assert isinstance(failure, RuntimeError)
            self._drain_failures.append(failure)
            self._capture_failure_event.set()
        finally:
            done_event.set()

    def _start_drain(self, native_recorder: NativeCoreAudioRecorder) -> None:
        self._drain_stop_event = threading.Event()
        self._drain_abort_event = threading.Event()
        self._drain_done_event = threading.Event()
        self._drain_failures = []
        thread = threading.Thread(
            target=self._drain_loop,
            args=(
                native_recorder,
                self._drain_stop_event,
                self._drain_abort_event,
                self._drain_done_event,
            ),
            name="catap-native-audio-drain",
            daemon=True,
        )
        self._drain_thread = thread
        thread.start()

    def _stop_drain(self, *, drain_remaining: bool) -> list[BaseException]:
        errors: list[BaseException] = []
        if not drain_remaining and self._drain_abort_event is not None:
            self._drain_abort_event.set()
        if self._drain_stop_event is not None:
            self._drain_stop_event.set()
            if self._native_recorder is not None:
                try:
                    self._native_recorder.cancel_wait()
                except BaseException as exc:
                    # A timed read can still return. Join it before cleanup.
                    errors.append(exc)

        thread = self._drain_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=30.0)
            if thread.is_alive():
                errors.append(RuntimeError("Drain thread did not stop"))
                return errors

        self._drain_thread = None
        self._drain_stop_event = None
        self._drain_abort_event = None
        self._drain_done_event = None
        errors.extend(self._drain_failures)
        self._drain_failures = []
        return errors

    def _drain_is_quiesced(self) -> bool:
        thread = self._drain_thread
        if thread is None:
            return True
        done_event = self._drain_done_event
        if done_event is not None and done_event.is_set():
            return True
        return not thread.is_alive() and getattr(thread, "ident", None) is None

    def _release_native_recorder(self, drain_quiesced: bool) -> list[BaseException]:
        """Free native state only when no raw-pointer reader can remain."""
        native_recorder = self._native_recorder
        if native_recorder is None:
            return []
        capture_session = self._capture_session
        io_proc_destroyed = capture_session is None or capture_session.io_proc_destroyed
        safe_to_close = io_proc_destroyed and drain_quiesced
        errors: list[BaseException] = []
        if safe_to_close:
            try:
                native_recorder.close()
            except BaseException as exc:
                errors.append(exc)
        else:
            if capture_session is not None:
                # Keep a process-lifetime reference before clearing the
                # ctypes handle.
                with _ABANDONED_NATIVE_CAPTURES_LOCK:
                    _ABANDONED_NATIVE_CAPTURES.append(
                        (capture_session, native_recorder)
                    )
            native_recorder.abandon()
            errors.append(
                RuntimeError(
                    "Retained native recorder state because cleanup did not confirm "
                    "both IOProc destruction and drain quiescence."
                )
            )
        with _NATIVE_OWNERS_LOCK:
            _NATIVE_OWNERS.discard(self)
        self._native_recorder = None
        return errors

    def start(self) -> None:
        """Start the capture, undoing the start if Ctrl-C arrives during it."""
        self._shield.run(self._start, undo=self._stop)

    def _start(self) -> None:
        cleanup: list[Callable[[], None]] = []
        lifecycle_claimed = False
        start_succeeded = False
        failure: _CaptureFailure | None = None
        try:
            with self._lifecycle_lock:
                if self._lifecycle_state == "recording":
                    raise RuntimeError("Already recording")
                if self.needs_cleanup:
                    raise RuntimeError(
                        "Recorder has pending cleanup; call stop() before restarting"
                    )
                if self._lifecycle_state != "idle":
                    raise _LifecycleBusyError(
                        "Recorder is already starting or stopping"
                    )
                with _exit_stop_registered(self):
                    lifecycle_claimed = True
                    self._lifecycle_state = "starting"

            # Keep the previous capture's failure query sticky until a new
            # start has successfully claimed the idle lifecycle.
            failure = self._capture_failure_event.for_start()
            self._capture_failure_event = failure
            self._start_call = None
            # Clear previous formats alongside the counters so a failed
            # start() can't leave stale stream formats behind.
            self._stream_formats = []
            self._public_formats = []
            self._next_sample_time = None
            self._writers = _WorkerGroup("WAV", self._capture_failure_event)
            self._callbacks = _WorkerGroup("callback", self._capture_failure_event)
            with self._stats_lock:
                self._sample_time_discontinuities = 0
                self._track_has_audio = [False] * self.track_count
            with self._callback_state_lock:
                self._callbacks_enabled = True

            output_paths = _anchor_output_paths(self.output_paths)
            # Callers can change paths between takes. Never start a track
            # without a destination, even if construction validated the old paths.
            if len(output_paths) != self.track_count:
                raise ValueError(f"Expected {self.track_count} output paths")
            if self._on_track_buffer is None and None in output_paths:
                raise ValueError("Each track needs an output path or a buffer callback")
            self._start_tap_formats = {
                tap_id: self._capture_engine.describe_tap_stream(tap_id)
                for tap_id in self.tap_ids
            }

            input_device_uids = (
                (self.input_device_uid,) if self.input_device_uid else ()
            )
            aggregate_id = self._capture_engine.create_aggregate_for_taps(
                self.tap_ids,
                input_device_uids=input_device_uids,
                drift_compensation_quality=self.drift_compensation_quality,
            )
            self._aggregate_device_id = aggregate_id

            self._apply_stream_formats(
                self._capture_engine.describe_aggregate_input_streams(aggregate_id),
                self._capture_engine.describe_aggregate_sample_rate(aggregate_id),
            )

            native_recorder = self._create_native_recorder()
            self._native_recorder = native_recorder
            with _NATIVE_OWNERS_LOCK:
                _NATIVE_OWNERS.add(self)

            capture_session = self._capture_engine.attach_io_proc(
                aggregate_id,
                native_recorder.io_proc_pointer,
                native_recorder.handle,
            )
            self._capture_session = capture_session

            # Register before the first worker starts so a failure starting
            # worker N still finishes workers 0..N-1 and deletes their partial
            # files. Finishing a never-started worker is a no-op.
            cleanup.append(self._cleanup_workers_step)
            self._start_workers(output_paths)

            # Registered before _start_drain() so self._drain_thread is
            # cleared even if Thread.start() fails.
            cleanup.append(self._cleanup_drain_step)
            self._start_drain(native_recorder)

            self._start_drift_watch()
            cleanup.append(self._cleanup_drift_watch_step)

            # Cover changes between the initial snapshot and registration.
            if change := self._aggregate_change():
                raise RuntimeError(change)

            with self._lifecycle_lock:
                self._is_recording = True

            self._capture_engine.start(capture_session)
            start_succeeded = True
            self._start_call = self._outer_shield.current
        except BaseException as exc:
            if not lifecycle_claimed:
                raise
            with self._lifecycle_lock:
                self._is_recording = False
            for step in reversed(cleanup):
                try:
                    step()
                except BaseException as cleanup_exc:
                    _add_secondary_failure(
                        exc,
                        "Cleanup failure during recorder startup",
                        cleanup_exc,
                    )
            close_errors = self._close_capture_session()
            for cleanup_exc in close_errors:
                _add_secondary_failure(
                    exc,
                    "Cleanup failure during recorder startup",
                    cleanup_exc,
                )
            for cleanup_exc in self._release_native_recorder(self._drain_is_quiesced()):
                _add_secondary_failure(
                    exc,
                    "Cleanup failure during recorder startup",
                    cleanup_exc,
                )
            # A listener can fire while the device is starting. No capture
            # succeeded, so only the start() error belongs to this attempt.
            if failure is not None:
                failure.failed = False
                failure.finish()
            raise
        finally:
            if lifecycle_claimed:
                with self._lifecycle_lock:
                    if start_succeeded:
                        self._lifecycle_state = "recording"
                    elif self.needs_cleanup:
                        self._lifecycle_state = "cleanup_failed"
                    else:
                        self._lifecycle_state = "idle"

    def _cleanup_workers_step(self) -> None:
        errors: list[BaseException] = []
        self._finish_workers(errors)
        for file in self._files.values():
            errors.extend(self._delete_file(file))
        self._files = {}
        if errors:
            raise _combine_errors(
                "Failed to stop worker threads during cleanup", errors
            )

    def _finish_workers(self, errors: list[BaseException]) -> None:
        """Stop every worker, collecting failures in errors and files in _files."""
        # Seal every WAV even when a callback takes a long time to return.
        self._writers.finish(errors, self._files)
        self._callbacks.finish(errors, self._files)
        self._shield.worker_rejections = self._outer_shield.worker_rejections = {}

    def _cleanup_drain_step(self) -> None:
        errors = self._stop_drain(drain_remaining=False)
        if errors:
            raise _combine_errors("Failed to stop drain thread during cleanup", errors)

    def _cleanup_drift_watch_step(self) -> None:
        errors = self._close_drift_watch()
        if errors:
            raise _combine_errors("Failed to close drift watch during cleanup", errors)

    def _close_capture_session(self) -> list[BaseException]:
        """Close the capture session, which owns the IOProc and the aggregate.

        A start() that failed before attaching the IOProc leaves an aggregate
        with no session, and this destroys it instead.
        """
        capture_session = self._capture_session
        aggregate_id = self._aggregate_device_id
        errors: list[BaseException] = []
        try:
            if capture_session is not None:
                self._capture_engine.close(capture_session)
            elif aggregate_id is not None:
                self._capture_engine.destroy_aggregate_device(aggregate_id)
        except BaseException as exc:
            errors.append(exc)
            # When stopping the device fails, engine close() still destroys
            # the IOProc and aggregate before raising. Nothing remains to retry.
            if capture_session is None or not (
                capture_session.io_proc_destroyed
                and capture_session.aggregate_device_destroyed
            ):
                return errors
        self._capture_session = None
        self._aggregate_device_id = None
        return errors

    def _prepare_publication_backups(
        self,
        transaction: _OutputPublishTransaction,
    ) -> None:
        """Snapshot every existing output file before replacing any of them."""
        for entry in transaction.entries:
            original = _lstat_if_present(entry.final_path)
            if original is None:
                continue
            if not stat.S_ISREG(original.st_mode):
                raise OSError(f"Output path is not a regular file: {entry.final_path}")
            entry.original = original
            with contextlib.ExitStack() as stack:
                source = _open_for_reading(entry.final_path)
                stack.callback(os.close, source)
                if not _unchanged_file(original, os.fstat(source)):
                    raise OSError(
                        f"Output file changed while saving: {entry.final_path}"
                    )
                fd, name = tempfile.mkstemp(
                    dir=entry.final_path.parent,
                    prefix=f".{entry.final_path.name}.",
                    suffix=".catap-backup",
                )
                stack.callback(os.close, fd)
                backup = _OutputBackup(Path(name))
                entry.backup = backup
                try:
                    if _fcopyfile(source, fd, None, _COPYFILE_DATA | _COPYFILE_STAT):
                        error = ctypes.get_errno()
                        raise OSError(error, os.strerror(error), entry.final_path)
                finally:
                    # Even a partial copy must be identified before cleanup.
                    backup.identity = os.fstat(fd)
                if backup.identity.st_size != original.st_size:
                    raise OSError(f"Incomplete backup of {entry.final_path}")
            backup.complete = True

    def _verify_unchanged_output_file(self, entry: _OutputPublishEntry) -> None:
        """Refuse to overwrite an output file changed after its snapshot."""
        if entry.backup is not None:
            entry.backup.verify()
        current = _lstat_if_present(entry.final_path)
        if entry.original is not None:
            if not _matches_snapshot(entry.final_path, entry.original, current):
                raise RuntimeError(
                    f"Output file changed while saving: {entry.final_path}"
                )
        elif current is not None:
            raise RuntimeError(
                f"A file appeared at the output path while saving: {entry.final_path}"
            )

    def _publish_track(self, entry: _OutputPublishEntry) -> None:
        """Keep a read handle across the rename in case its outcome is ambiguous."""
        file = entry.file
        with contextlib.ExitStack() as stack:
            # Read access is optional. A recording can have write-only permissions.
            source = None
            with contextlib.suppress(OSError):
                source = _open_for_reading(file.partial_path)
                stack.callback(os.close, source)
            self._verify_unchanged_output_file(entry)
            file.verify(file.partial_path)
            entry.state = "unconfirmed"
            try:
                entry.publish()
            except OSError:
                if source is not None:
                    with contextlib.suppress(OSError):
                        entry.recognize_moved_copy(source)
                raise
            entry.state = "observed"

    def _commit_publication(
        self,
        transaction: _OutputPublishTransaction,
    ) -> list[BaseException]:
        """Delete backup files after every track is saved."""
        errors: list[BaseException] = []
        for entry in transaction.entries:
            try:
                entry.discard_backup()
            except BaseException as exc:
                errors.append(exc)
        if not errors:
            self._publish_transaction = None
        elif isinstance(errors[0], OSError):
            message = f"Tracks saved, but backup cleanup failed: {errors[0]}"
            backups = "".join(entry.backup_details() for entry in transaction.entries)
            errors[0] = _translate_exception(
                _BackupCleanupError, message + backups, errors[0]
            )
        return errors

    @staticmethod
    def _rollback_track(entry: _OutputPublishEntry) -> None:
        """Reconcile the files we can identify on this attempt.

        A server can perform a rename and lose its reply. Missing paths
        cannot tell us whether that happened, even on a later stop().
        """
        if entry.state == "untouched":
            entry.discard_backup()
            return

        current = _lstat_if_present(entry.final_path)
        backup = entry.backup
        if backup is not None and (
            _matches_snapshot(entry.final_path, entry.original, current)
            or _matches_snapshot(entry.final_path, backup.identity, current)
        ):
            # The original is still in place, or a prior restore took effect
            # without a reply. Only now is the backup redundant.
            entry.discard_backup()
            return

        if current is not None:
            entry.state = "observed"
            identity = entry.file.identity
            if identity is not None and os.path.samestat(identity, current):
                partial = entry.file.partial_path
                if current.st_nlink > 1 and _unchanged_file(
                    current, _lstat_if_present(partial)
                ):
                    # The link succeeded but removing the old name failed.
                    entry.file.verify(entry.final_path)
                    entry.final_path.unlink()
                else:
                    _move_exclusive(entry.final_path, partial, current)
            elif backup is None and entry.file.location() == entry.file.partial_path:
                # The rename failed and an unrelated file appeared. We have
                # no previous output to restore and our recording is safe.
                return
            else:
                raise FileExistsError(
                    errno.EEXIST, "Unverified file at output path", entry.final_path
                )
        elif backup is None:
            if entry.state == "unconfirmed":
                # No reply and neither name visible can mean an outage.
                entry.file.verify(entry.file.partial_path)
            # Without a backup to move, no exclusive rename will catch a
            # stale negative lookup for a previously published track.
            try:
                fd = _open_for_reading(entry.final_path)
            except FileNotFoundError:
                return
            os.close(fd)
            raise OSError(f"Conflicting lookups at output path: {entry.final_path}")

        if backup is not None:
            _move_exclusive(backup.path, entry.final_path, backup.verify())
            entry.backup = None

    def _rollback_publication(
        self,
        transaction: _OutputPublishTransaction,
    ) -> list[BaseException]:
        """Restore each original output path and keep every track's partial file.

        Returns the unsaved-recording error first, followed by any rollback
        errors. A retry that finishes the rollback still returns the first
        error so the final exception lists each track's current file path.
        """
        errors: dict[int, BaseException] = {}
        for entry in transaction.entries:
            if entry.state == "restored":
                continue
            try:
                self._rollback_track(entry)
            except BaseException as exc:
                errors[entry.track_index] = exc
            else:
                entry.state = "restored"

        if not errors:
            self._publish_transaction = None
        return [self._unsaved_recording_error(transaction, errors), *errors.values()]

    def _unsaved_recording_error(
        self,
        transaction: _OutputPublishTransaction,
        errors: dict[int, BaseException],
    ) -> Exception:
        """Report recovery information in str(error), which is what the CLI prints."""
        cause = transaction.failure
        assert cause is not None
        message = [f"Failed to save the recording: {cause}"]
        kept: dict[int, Path | None] = {}
        for entry in transaction.entries:
            index = entry.track_index
            kept[index] = entry.file.location()
            if index in errors:
                message.append(f". Recovery pending for track {index}: {errors[index]}")
                message.append(entry.backup_details())
                if entry.state != "untouched" and kept[index] is None:
                    message.append(
                        f". Unverified recording paths for track {index}: "
                        f"{entry.file.partial_path}, {entry.final_path}"
                    )
        message.append(self._kept_in(kept))
        return _translate_exception(_PublicationError, "".join(message), cause)

    def _kept_in(self, locations: dict[int, Path | None]) -> str:
        """Return the end of an error message that says where the audio is."""
        names = [
            f"{path} (track {track_index})" if self.track_count > 1 else str(path)
            for track_index, path in locations.items()
            if path is not None
        ]
        return f". The recorded audio was kept in {', '.join(names)}" if names else ""

    def _save_files(self) -> list[BaseException]:
        """Move every track's file to its output path, or none of them."""
        if not self._policy.transactional_publish:
            for track_index, file in self._files.items():
                try:
                    file.verify(file.partial_path)
                    file.partial_path.replace(file.final_path)
                except OSError as exc:
                    self._capture_failure_event.set()
                    message = (
                        f"Failed to save the recording to {file.final_path}: {exc}"
                        f"{self._kept_in({track_index: file.location()})}"
                    )
                    return [_translate_exception(OSError, message, exc)]
            return []

        transaction = _OutputPublishTransaction(
            [
                _OutputPublishEntry(track_index, file)
                for track_index, file in self._files.items()
            ]
        )
        self._publish_transaction = transaction
        try:
            self._prepare_publication_backups(transaction)
            for entry in transaction.entries:
                self._publish_track(entry)
        except BaseException as exc:
            transaction.failure = exc
            self._capture_failure_event.set()
            return self._rollback_publication(transaction)

        return self._commit_publication(transaction)

    @staticmethod
    def _delete_file(file: _PartialFile) -> list[OSError | RuntimeError]:
        try:
            file.delete()
        except OSError as exc:
            message = f"Failed to delete unused partial file: {exc}"
            return [_translate_exception(OSError, message, exc)]
        return []

    def _frame_total_errors(self) -> list[RuntimeError]:
        """Reject any cross-track divergence that escaped group admission."""
        errors = []
        for group in (self._writers, self._callbacks):
            totals = tuple(worker.accepted_frames for worker in group.workers)
            if len(set(totals)) > 1:
                errors.append(
                    RuntimeError(
                        f"Worker threads accepted unequal frame totals {totals}"
                    )
                )
        return errors

    def stop(self) -> None:
        """Stop the capture, saving output or keeping recorded audio on failure."""
        self._shield.run(self._stop)

    def _stop_at_exit(self) -> None:
        # A session can still owe an interrupted startup its rollback
        # after the inner recorder has started successfully.
        self._outer_shield.finish(self._stop)

    def _stop(self) -> None:
        # The exit hook normally runs earlier. During late finalization,
        # stopping or retrying cleanup can block on suspended audio threads.
        if is_finalizing():
            raise _LifecycleBusyError(
                "Too late to stop or retry cleanup during interpreter finalization"
            )
        with self._lifecycle_lock:
            if self._lifecycle_state == "idle" and not self.needs_cleanup:
                raise _NotRecordingError("Not recording")
            if self._lifecycle_state not in {
                "idle",
                "recording",
                "cleanup_failed",
            }:
                raise _LifecycleBusyError("Recorder is already starting or stopping")
            self._lifecycle_state = "stopping"
            self._is_recording = False

        errors = self._capture_errors
        cleanup_errors: list[BaseException] = []
        try:
            capture_session = self._capture_session
            native_recorder = self._native_recorder

            if capture_session is not None and capture_session.started:
                self._tap_check_due = True
                try:
                    self._capture_engine.stop(capture_session)
                except BaseException as exc:
                    errors.append(exc)

            errors.extend(self._stop_drain(drain_remaining=True))
            drain_quiesced = self._drain_is_quiesced()

            errors.extend(self._close_drift_watch())

            # Check each capture once. A later stop() is only finishing cleanup,
            # and the taps may have been destroyed since.
            tap_check_due = self._tap_check_due
            if tap_check_due:
                errors.extend(self._detect_tap_drift())

            # Notifications are best effort. Check again before destroying
            # the aggregate, even when no property listener could be installed.
            if tap_check_due and not errors:
                try:
                    change = self._aggregate_change()
                except BaseException as exc:
                    errors.append(
                        _translate_exception(
                            OSError,
                            "Could not verify the aggregate stream layout at "
                            f"stop: {exc}",
                            exc,
                        )
                    )
                else:
                    if change:
                        errors.append(RuntimeError(change))
            self._tap_check_due = False

            if native_recorder is not None:
                try:
                    stats = native_recorder.stats()
                except BaseException as exc:
                    errors.append(exc)
                else:
                    errors.extend(
                        _native_recorder_stat_errors(
                            stats,
                            self.track_count,
                            running=capture_session is not None
                            and capture_session.started,
                        )
                    )

            # Close errors still surface from stop(), but they do not prevent
            # saving the recording. When nothing else failed, the device has
            # stopped and the drain thread has delivered all audio to the
            # workers.
            cleanup_errors.extend(self._close_capture_session())
            cleanup_errors.extend(self._release_native_recorder(drain_quiesced))

            self._finish_workers(errors)
            errors.extend(self._frame_total_errors())
            if (
                not errors
                and self._files
                and self._start_call is not None
                and self._start_call.incomplete
            ):
                errors.append(RuntimeError("Recording interrupted before completion"))
            if errors:
                self._capture_failure_event.set()

            started = self._start_call is not None and self._start_call.accepted
            transaction = self._publish_transaction
            if transaction is not None:
                # An earlier stop() left backup deletion or rollback unfinished.
                if transaction.failure is None:
                    errors.extend(self._commit_publication(transaction))
                else:
                    errors.extend(self._rollback_publication(transaction))
            elif started and not errors:
                errors.extend(self._save_files())
            else:
                kept: dict[int, Path | None] = {}
                for track_index, file in self._files.items():
                    if started and file.frame_count:
                        kept[track_index] = file.location()
                    else:
                        cleanup_errors.extend(self._delete_file(file))
                if where := self._kept_in(kept):
                    # Extend the message in place so callers still get the
                    # same exception, with its cause and attributes.
                    errors[0].args = (str(errors[0]).removesuffix(".") + where,)
            self._files = {}
            self._capture_errors = []
        finally:
            self._capture_failure_event.finish()
            with self._lifecycle_lock:
                still_needs_cleanup = self.needs_cleanup
                self._lifecycle_state = (
                    "cleanup_failed" if still_needs_cleanup else "idle"
                )

        if errors or cleanup_errors:
            raise _combine_errors(
                "Failed to stop recording cleanly", [*errors, *cleanup_errors]
            )

    @property
    def is_recording(self) -> bool:
        """True if currently recording."""
        return self._is_recording

    @property
    def needs_cleanup(self) -> bool:
        """True when a failed cleanup still owns retryable resources."""
        return not self._is_recording and (
            self._capture_session is not None
            or self._aggregate_device_id is not None
            or self._native_recorder is not None
            or self._drain_thread is not None
            or self._drift_watch is not None
            or self._publish_transaction is not None
            or bool(self._files or self._capture_errors)
            or any(worker.needs_cleanup for worker in self._workers)
        )

    @property
    def capture_failed(self) -> bool:
        """True once a live or background capture failure was detected."""
        return self._capture_failure_event.failed

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        """Wait for failure without stopping or cleaning up any capture state."""
        failure = self._capture_failure_event
        # A clean stop joins callbacks before it wakes failure waiters.
        if (
            timeout is None
            and not failure.failed
            and threading.current_thread() in self._shield.worker_rejections
        ):
            raise RuntimeError(
                "Cannot wait indefinitely inside a recording callback. "
                "Check capture_failed instead."
            )
        return failure.wait(timeout)

    @property
    def sample_time_discontinuities(self) -> int:
        """Number of observed jumps in the aggregate input sample clock."""
        with self._stats_lock:
            return self._sample_time_discontinuities

    @property
    def frames_recorded(self) -> int:
        """Track WAV progress when recording files, otherwise callback progress."""
        workers = self._writers.workers or self._callbacks.workers
        return workers[0].accepted_frames if workers else 0

    @property
    def duration_seconds(self) -> float:
        """Duration of recorded audio in seconds."""
        formats = self._public_formats
        frames = self.frames_recorded
        # A restart replaces the formats before resetting the workers.
        if not formats or formats is not self._public_formats:
            return 0.0
        return frames / formats[0].sample_rate

    @property
    def stream_formats(self) -> list[AudioStreamFormat]:
        """Per-track stream formats, once the capture has started."""
        return list(self._public_formats)

    @property
    def captured_only_silence(self) -> bool:
        """True while no track has produced a nonzero audio sample."""
        with self._stats_lock:
            return not any(self._track_has_audio)

    @property
    def track_captured_only_silence(self) -> tuple[bool, ...]:
        """Per-track silence flags, in track order."""
        with self._stats_lock:
            return tuple(not has_audio for has_audio in self._track_has_audio)

    def close(self) -> None:
        """Stop if needed and release resources. Idempotent."""
        self._shield.run(self._close)

    def _close(self) -> None:
        if self._is_recording or self.needs_cleanup:
            self._stop()
