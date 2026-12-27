"""Capture one or more tracks through a shared aggregate device.

A single aggregate device combines the taps (and optionally a hardware
input device) so every track shares a clock. The native IOProc queues
each callback's buffers as an atomic group tagged with a buffer index,
and a worker thread per track turns its stream into a WAV file or
callback feed.

Track order matches the aggregate's input stream order: the input device's
streams first (when present), then taps in ``tap_ids`` order.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import math
import os
import shutil
import stat
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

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
    _validate_tap_stream_format,
)
from catap._native_coreaudio import (
    NativeAudioChunk,
    NativeCoreAudioRecorder,
    NativeCoreAudioRecorderStats,
)
from catap._recording_support import (
    _add_secondary_failure,
    _combine_errors,
    _exit_stop_registered,
    _LifecycleBusyError,
    _NotRecordingError,
    _output_path_key,
    _run_native_drain_loop,
    _translate_exception,
)
from catap._recording_worker import _AudioWorker, _PartialFile, _WorkerConfig
from catap._shield import _LifecycleShield
from catap.audio_buffer import AudioBuffer, AudioStreamFormat, _format_id_to_fourcc
from catap.bindings.tap import AudioTapNotFoundError
from catap.drift import DriftCompensationQuality
from catap.events import AudioPropertyEvent, kAudioTapPropertyFormat

# Darwin's renamex_np checks the destination and moves in one operation.
_RENAME_EXCL = 0x00000004  # <sys/stdio.h>
_renamex_np = ctypes.CDLL(None, use_errno=True).renamex_np
_renamex_np.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
_renamex_np.restype = ctypes.c_int


def _restore_file(source: Path, target: Path) -> None:
    """Refuse to overwrite a file that appeared before a rollback or retry."""
    if _renamex_np(os.fsencode(source), os.fsencode(target), _RENAME_EXCL) == 0:
        return
    error = ctypes.get_errno()
    if error != errno.ENOTSUP:
        raise OSError(error, os.strerror(error), source, None, target)
    # Some volumes lack RENAME_EXCL. Still detect conflicts on a later
    # cleanup attempt, including dangling symlinks.
    try:
        target.lstat()
    except FileNotFoundError:
        source.replace(target)
    else:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), target)


@dataclass(slots=True)
class _OutputPublishEntry:
    """Retryable filesystem state for one track's output path."""

    track_index: int
    file: _PartialFile
    original_existed: bool = False
    original_signature: tuple[int, int, int, int] | None = None
    backup_path: Path | None = None
    attempted: bool = False
    published: bool = False
    published_removed: bool = False
    restored: bool = False

    @property
    def final_path(self) -> Path:
        return self.file.final_path


@dataclass(slots=True)
class _OutputPublishTransaction:
    """In-memory transaction retained until commit or rollback completes."""

    entries: list[_OutputPublishEntry]
    # Error that stopped saving, or None if every track was saved. Every
    # stop() that rolls back re-raises it wrapped with each track's current
    # path.
    failure: BaseException | None = None


def _validate_distinct_output_paths(paths: Sequence[Path | None]) -> None:
    """Reject output paths that can overwrite the same filesystem entry."""
    # A single output path has nothing to collide with. Leaving it unresolved
    # lets unresolvable paths raise OSError during worker setup instead of
    # ValueError here.
    if sum(path is not None for path in paths) < 2:
        return
    keyed_paths: dict[str, tuple[int, Path]] = {}
    concrete_paths: list[tuple[int, Path]] = []
    for index, path in enumerate(paths):
        if path is None:
            continue
        try:
            key = _output_path_key(path)
        except (OSError, RuntimeError) as exc:
            raise ValueError(
                f"Could not resolve output path for track {index}: {path}: {exc}"
            ) from exc
        previous = keyed_paths.get(key)
        if previous is not None:
            previous_index, previous_path = previous
            raise ValueError(
                "Output paths for tracks "
                f"{previous_index} and {index} refer to the same output file: "
                f"{previous_path} and {path}"
            )
        for previous_index, previous_path in concrete_paths:
            try:
                aliases_existing_file = path.samefile(previous_path)
            except OSError:
                aliases_existing_file = False
            if aliases_existing_file:
                raise ValueError(
                    "Output paths for tracks "
                    f"{previous_index} and {index} refer to the same output file: "
                    f"{previous_path} and {path}"
                )
        keyed_paths[key] = (index, path)
        concrete_paths.append((index, path))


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
    """What stop() does differently for each public recorder class."""

    # The error stop() raises when a buffer callback calls it.
    stop_in_callback_error: str
    # True saves every track or none, restoring replaced output files if a
    # track fails. False moves the single track's partial file directly.
    transactional_publish: bool
    # True re-reads the aggregate's input streams and fails the recording if
    # they changed during the capture.
    verify_aggregate_layout: bool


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
        self._capture_failure_event = threading.Event()

        self._lifecycle_lock = threading.Lock()
        self._lifecycle_state = "idle"
        self._shield = _LifecycleShield()
        self._is_recording = False
        # True once start() succeeds, until undo_start() or the next start().
        # When False, stop() deletes any partial files instead of saving or
        # keeping them.
        self._reached_recording = False
        # State carried across an interrupted stop() until every file is saved,
        # kept, or deleted, so a retry cannot save a failed recording or only
        # some of its tracks.
        self._tap_check_due = False
        self._capture_errors: list[BaseException] = []
        self._files: dict[int, _PartialFile] = {}
        self._publish_transaction: _OutputPublishTransaction | None = None

        self._stats_lock = threading.Lock()
        self._accepted_frames = [0] * track_count
        self._dropped_buffers = [0] * track_count
        self._dropped_frames = [0] * track_count
        self._track_has_audio = [False] * track_count

        self._start_tap_formats: dict[int, _TapStreamFormat] = {}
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

        self._workers = [
            _AudioWorker(
                record_accepted_frames=self._make_accepted_recorder(index),
                record_dropped_frames=self._make_dropped_recorder(index),
                read_dropped_stats=self._make_dropped_reader(index),
                capture_failure_event=self._capture_failure_event,
            )
            for index in range(track_count)
        ]

    @property
    def track_count(self) -> int:
        """Number of tracks this recorder captures."""
        return len(self._workers)

    def _make_accepted_recorder(self, track_index: int) -> Callable[[int], None]:
        def record(num_frames: int) -> None:
            with self._stats_lock:
                self._accepted_frames[track_index] += num_frames

        return record

    def _make_dropped_recorder(self, track_index: int) -> Callable[[int], None]:
        def record(num_frames: int) -> None:
            with self._stats_lock:
                self._dropped_buffers[track_index] += 1
                self._dropped_frames[track_index] += num_frames
            self._capture_failure_event.set()

        return record

    def _make_dropped_reader(self, track_index: int) -> Callable[[], tuple[int, int]]:
        def read() -> tuple[int, int]:
            with self._stats_lock:
                return (
                    self._dropped_buffers[track_index],
                    self._dropped_frames[track_index],
                )

        return read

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
        if self._on_track_buffer is not None:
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

    def _record_mid_capture_drift(self, message: str) -> None:
        with self._mid_capture_drift_lock:
            if message not in self._mid_capture_drift:
                self._mid_capture_drift.append(message)
        # The property dispatcher only wakes the owning thread. Teardown must
        # remain on the thread that later calls stop().
        self._capture_failure_event.set()

    def _on_drift_event(self, event: AudioPropertyEvent) -> None:
        baselines = self._start_tap_formats
        tap_id = event.object_id
        if event.selector == kAudioTapPropertyFormat and tap_id in baselines:
            # A format event names the affected tap; only tap-list events
            # need the full sweep to find which tap vanished.
            baselines = {tap_id: baselines[tap_id]}
        for tap_id, expected in baselines.items():
            try:
                current = self._capture_engine.describe_tap_stream(tap_id)
            except AudioTapNotFoundError:
                self._record_mid_capture_drift(
                    f"Tap {tap_id} disappeared during capture"
                )
                continue
            except BaseException:
                continue
            if current != expected:
                self._record_mid_capture_drift(
                    f"Tap {tap_id} stream format changed during capture "
                    f"(started as {expected}, now {current})"
                )

    def _start_drift_watch(self) -> None:
        with self._mid_capture_drift_lock:
            self._mid_capture_drift = []
        try:
            self._drift_watch = _CompositeDriftWatch(self.tap_ids, self._on_drift_event)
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

        for tap_id, expected in self._start_tap_formats.items():
            try:
                current = self._capture_engine.describe_tap_stream(tap_id)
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
            if current != expected:
                errors.append(
                    RuntimeError(
                        f"Tap {tap_id} stream format changed during capture "
                        f"(started as {expected}, now {current})"
                    )
                )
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

    def _drain_native_recorder(
        self,
        native_recorder: NativeCoreAudioRecorder,
        abort_event: threading.Event,
    ) -> bool:
        drained = False
        while True:
            if abort_event.is_set():
                return drained
            first_chunk = native_recorder.read()
            if first_chunk is None:
                return drained
            drained = True
            group = [first_chunk]
            for _ in range(1, self.track_count):
                chunk = native_recorder.read()
                if chunk is None:
                    raise RuntimeError(
                        "Native recorder exposed an incomplete audio buffer group"
                    )
                group.append(chunk)
            self._validate_native_group(group)
            self._enqueue_native_group(group)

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
        """Reserve every worker queue before admitting any track in a group."""
        for worker_index, worker in enumerate(self._workers):
            if not worker.try_reserve_audio_slot():
                for reserved_worker in self._workers[:worker_index]:
                    reserved_worker.cancel_reserved_audio_slot()
                frame_count = group[0].frame_count
                for dropped_worker in self._workers:
                    dropped_worker.record_dropped_audio_buffer(frame_count)
                return

        attempted_count = 0
        try:
            for track_index, (worker, chunk) in enumerate(
                zip(self._workers, group, strict=True)
            ):
                attempted_count = track_index + 1
                worker.enqueue_reserved_audio_bytes(
                    chunk.data,
                    chunk.frame_count,
                    chunk.input_sample_time,
                )
        except BaseException:
            # Return the reserved slots for workers not yet reached. Earlier
            # workers already queued their chunks, and the worker that raised
            # has been stopped, so it has no slot to return.
            for reserved_worker in self._workers[attempted_count:]:
                reserved_worker.cancel_reserved_audio_slot()
            raise

        for track_index, chunk in enumerate(group):
            if not self._track_has_audio[track_index] and chunk.data.strip(b"\x00"):
                with self._stats_lock:
                    self._track_has_audio[track_index] = True

    def _drain_loop(
        self,
        native_recorder: NativeCoreAudioRecorder,
        stop_event: threading.Event,
        abort_event: threading.Event,
        done_event: threading.Event,
    ) -> None:
        def record_failure(failure: RuntimeError) -> None:
            self._drain_failures.append(failure)
            self._capture_failure_event.set()

        _run_native_drain_loop(
            stop_event,
            abort_event,
            done_event,
            drain=lambda: self._drain_native_recorder(native_recorder, abort_event),
            poll_failure=lambda: self._poll_native_capture_failure(native_recorder),
            record_failure=record_failure,
        )

    def _native_stat_errors(
        self,
        stats: NativeCoreAudioRecorderStats,
    ) -> list[RuntimeError]:
        """Describe nonzero native counters in terms of this capture's tracks."""
        one_track = self.track_count == 1
        return _native_recorder_stat_errors(
            stats,
            rejected_unit="audio buffer(s)" if one_track else "audio buffer group(s)",
            consumer="the worker thread" if one_track else "the worker threads",
        )

    def _poll_native_capture_failure(
        self,
        native_recorder: NativeCoreAudioRecorder,
    ) -> None:
        """Wake the owner when native group or ring counters turn nonzero."""
        if self._native_stat_errors(native_recorder.stats()):
            self._capture_failure_event.set()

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
        if self._drain_stop_event is not None:
            self._drain_stop_event.set()
        if not drain_remaining and self._drain_abort_event is not None:
            self._drain_abort_event.set()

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
        if safe_to_close:
            native_recorder.close()
        else:
            if capture_session is not None:
                # Keep a process-lifetime reference before clearing the
                # ctypes handle.
                with _ABANDONED_NATIVE_CAPTURES_LOCK:
                    _ABANDONED_NATIVE_CAPTURES.append(
                        (capture_session, native_recorder)
                    )
            native_recorder.abandon()
        self._native_recorder = None
        if safe_to_close:
            return []
        return [
            RuntimeError(
                "Retained native recorder state because cleanup did not confirm "
                "both IOProc destruction and drain quiescence."
            )
        ]

    def start(self) -> None:
        """Start the capture, undoing the start if Ctrl-C arrives during it."""
        self._shield.run(self._start, undo=self.undo_start)

    def undo_start(self) -> None:
        """Stop a capture after an interrupted start(), discarding output."""
        self._reached_recording = False
        self._stop()

    def _start(self) -> None:
        cleanup: list[Callable[[], None]] = []
        lifecycle_claimed = False
        start_succeeded = False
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
            self._capture_failure_event.clear()
            self._reached_recording = False
            # Clear previous formats alongside the counters so a failed
            # start() can't leave stale stream formats behind.
            self._stream_formats = []
            self._public_formats = []
            with self._stats_lock:
                track_count = self.track_count
                self._accepted_frames = [0] * track_count
                self._dropped_buffers = [0] * track_count
                self._dropped_frames = [0] * track_count
                self._track_has_audio = [False] * track_count
            with self._callback_state_lock:
                self._callbacks_enabled = True

            output_paths = _anchor_output_paths(self.output_paths)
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
            for index, worker in enumerate(self._workers):
                worker.start(self._make_worker_config(index, output_paths[index]))

            # Registered before _start_drain() so self._drain_thread is
            # cleared even if Thread.start() fails.
            cleanup.append(self._cleanup_drain_step)
            self._start_drain(native_recorder)

            self._start_drift_watch()
            cleanup.append(self._cleanup_drift_watch_step)

            with self._lifecycle_lock:
                self._is_recording = True

            self._capture_engine.start(capture_session)
            start_succeeded = True
            self._reached_recording = True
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
        for track_index, worker in enumerate(self._workers):
            worker_errors, file = worker.finish()
            if file is not None:
                self._files[track_index] = file
            errors.extend(worker_errors)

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

    @staticmethod
    def _path_exists_including_symlink(path: Path) -> bool:
        return os.path.lexists(path)

    @staticmethod
    def _path_signature(path: Path) -> tuple[int, int, int, int]:
        path_stat = path.lstat()
        return (
            path_stat.st_dev,
            path_stat.st_ino,
            path_stat.st_size,
            path_stat.st_mtime_ns,
        )

    def _prepare_publication_backups(
        self,
        transaction: _OutputPublishTransaction,
    ) -> None:
        """Snapshot every existing output file before replacing any of them."""
        for entry in transaction.entries:
            if not self._path_exists_including_symlink(entry.final_path):
                continue
            path_stat = entry.final_path.lstat()
            if not stat.S_ISREG(path_stat.st_mode):
                raise OSError(f"Output path is not a regular file: {entry.final_path}")
            entry.original_existed = True
            entry.original_signature = self._path_signature(entry.final_path)
            file_descriptor, backup_name = tempfile.mkstemp(
                dir=entry.final_path.parent,
                prefix=f".{entry.final_path.name}.",
                suffix=".catap-backup",
            )
            entry.backup_path = Path(backup_name)
            os.close(file_descriptor)
            shutil.copy2(entry.final_path, entry.backup_path)

    def _verify_unchanged_output_file(self, entry: _OutputPublishEntry) -> None:
        """Refuse to overwrite an output file changed after its snapshot."""
        exists = self._path_exists_including_symlink(entry.final_path)
        if entry.original_existed:
            if (
                not exists
                or self._path_signature(entry.final_path) != entry.original_signature
            ):
                raise RuntimeError(
                    f"Output file changed while saving: {entry.final_path}"
                )
        elif exists:
            raise RuntimeError(
                f"A file appeared at the output path while saving: {entry.final_path}"
            )

    def _rename_took_effect(self, entry: _OutputPublishEntry) -> bool:
        """True when a track's replace() raised after moving the partial file.

        A rename can take effect and still raise, as on a network volume that
        loses the server's reply. The partial file is then gone, and the
        output path holds a file that wasn't there before saving. A partial
        file that vanished during recording leaves the output path unchanged.
        """
        if entry.file.location() == entry.file.partial_path:
            return False
        try:
            signature = self._path_signature(entry.final_path)
        except FileNotFoundError:
            return False
        return not entry.original_existed or signature != entry.original_signature

    def _publish_track(self, entry: _OutputPublishEntry) -> None:
        """Keep a read handle across the rename in case its outcome is ambiguous."""
        file = entry.file
        with contextlib.ExitStack() as stack:
            # Read access is optional. A recording can have write-only permissions.
            source = None
            with contextlib.suppress(OSError):
                source = os.open(
                    file.partial_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                )
                stack.callback(os.close, source)
            self._verify_unchanged_output_file(entry)
            file.verify(file.partial_path)
            entry.attempted = True
            try:
                file.partial_path.replace(file.final_path)
            except OSError:
                if source is not None:
                    with contextlib.suppress(OSError):
                        if self._rename_took_effect(entry):
                            entry.published = True
                            file.recognize_copy(source)
                raise
            entry.published = True

    def _commit_publication(
        self,
        transaction: _OutputPublishTransaction,
    ) -> list[BaseException]:
        """Delete backup files after every track is saved."""
        errors: list[BaseException] = []
        for entry in transaction.entries:
            backup_path = entry.backup_path
            if backup_path is None:
                continue
            try:
                backup_path.unlink(missing_ok=True)
            except BaseException as exc:
                errors.append(exc)
            else:
                entry.backup_path = None
        if not errors:
            self._publish_transaction = None
        return errors

    def _rollback_publication(
        self,
        transaction: _OutputPublishTransaction,
    ) -> list[BaseException]:
        """Restore each original output path and keep every track's partial file.

        Returns the unsaved-recording error first, followed by any rollback
        errors. A retry that finishes the rollback still returns the first
        error so the final exception lists each track's current file path.
        """
        errors: list[BaseException] = []
        for entry in transaction.entries:
            if entry.restored:
                continue
            try:
                # If this track's rename wasn't attempted, any file at its
                # output path isn't ours even if its partial file is gone.
                if entry.attempted and not entry.published:
                    entry.published = self._rename_took_effect(entry)

                if entry.published and not entry.published_removed:
                    # Move the new recording back to partial_path instead of
                    # deleting it. If something else removed it, there is
                    # nothing to move back and raising here would make every
                    # retry fail the same way.
                    with contextlib.suppress(FileNotFoundError):
                        entry.file.verify(entry.final_path)
                        _restore_file(entry.final_path, entry.file.partial_path)
                    entry.published_removed = True

                backup_path = entry.backup_path
                if entry.original_existed and entry.published:
                    if backup_path is not None and backup_path.exists():
                        _restore_file(backup_path, entry.final_path)
                        entry.backup_path = None
                    elif not self._path_exists_including_symlink(entry.final_path):
                        raise OSError(
                            "Original multitrack output backup disappeared: "
                            f"{entry.final_path}"
                        )
                    entry.restored = True
                else:
                    if backup_path is not None:
                        backup_path.unlink(missing_ok=True)
                        entry.backup_path = None
                    entry.restored = True
            except BaseException as exc:
                errors.append(exc)

        if not errors and all(entry.restored for entry in transaction.entries):
            self._publish_transaction = None
        return [self._unsaved_recording_error(transaction), *errors]

    def _unsaved_recording_error(
        self,
        transaction: _OutputPublishTransaction,
    ) -> Exception:
        """Build the OSError for a failed save, naming each track's file.

        Lists each track's partial file, or its output path if rollback hasn't
        moved it back yet. Omits tracks missing from both locations.
        """
        cause = transaction.failure
        assert cause is not None
        kept = {entry.track_index: entry.file for entry in transaction.entries}
        message = f"Failed to save the recording: {cause}{self._kept_in(kept)}"
        return _translate_exception(OSError, message, cause)

    def _kept_in(self, files: dict[int, _PartialFile]) -> str:
        """Return the end of an error message that says where the audio is."""
        names = [
            f"{path} (track {track_index})" if self.track_count > 1 else str(path)
            for track_index, file in files.items()
            if (path := file.location()) is not None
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
                        f"{self._kept_in({track_index: file})}"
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
        with self._stats_lock:
            frame_totals = tuple(self._accepted_frames)
        if not frame_totals or len(set(frame_totals)) == 1:
            return []
        return [
            RuntimeError(f"Worker threads accepted unequal frame totals {frame_totals}")
        ]

    def stop(self) -> None:
        """Stop the capture, saving output or keeping recorded audio on failure."""
        self._shield.run(self._stop)

    def _stop(self) -> None:
        for worker in self._workers:
            if worker.is_worker_thread:
                raise RuntimeError(self._policy.stop_in_callback_error)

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

            # Tap drift is watched live, but an input-device track has no
            # per-track format property to listen on. Re-read the aggregate's
            # stream layout before destroying it so a mid-capture change (for
            # example a microphone sample-rate switch) fails the recording
            # instead of saving silently drifted tracks.
            if (
                self._policy.verify_aggregate_layout
                and not errors
                and tap_check_due
                and self._aggregate_device_id is not None
                and self._stream_formats
            ):
                try:
                    current_streams = (
                        self._capture_engine.describe_aggregate_input_streams(
                            self._aggregate_device_id
                        )
                    )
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
                    if current_streams != self._stream_formats:
                        errors.append(
                            RuntimeError(
                                "Aggregate input streams changed during "
                                f"capture (started as {self._stream_formats}, "
                                f"now {current_streams})"
                            )
                        )
            self._tap_check_due = False

            if native_recorder is not None:
                try:
                    stats = native_recorder.stats()
                except BaseException as exc:
                    errors.append(exc)
                else:
                    errors.extend(self._native_stat_errors(stats))

            # Close errors still surface from stop(), but they do not prevent
            # saving the recording. When nothing else failed, the device has
            # stopped and the drain thread has delivered all audio to the
            # workers.
            cleanup_errors.extend(self._close_capture_session())
            cleanup_errors.extend(self._release_native_recorder(drain_quiesced))

            self._finish_workers(errors)
            errors.extend(self._frame_total_errors())
            if errors:
                self._capture_failure_event.set()

            transaction = self._publish_transaction
            if transaction is not None:
                # An earlier stop() left backup deletion or rollback unfinished.
                if transaction.failure is None:
                    errors.extend(self._commit_publication(transaction))
                else:
                    errors.extend(self._rollback_publication(transaction))
            elif self._reached_recording and not errors:
                errors.extend(self._save_files())
            else:
                kept: dict[int, _PartialFile] = {}
                for track_index, file in self._files.items():
                    if self._reached_recording and file.frame_count:
                        kept[track_index] = file
                    else:
                        cleanup_errors.extend(self._delete_file(file))
                if where := self._kept_in(kept):
                    # Extend the message in place so callers still get the
                    # same exception, with its cause and attributes.
                    errors[0].args = (str(errors[0]).removesuffix(".") + where,)
            self._files = {}
            self._capture_errors = []
        finally:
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
        return self._capture_failure_event.is_set()

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        """Wait for failure without stopping or cleaning up any capture state."""
        return self._capture_failure_event.wait(timeout)

    @property
    def frames_recorded(self) -> int:
        """Frames delivered to the first track's worker so far."""
        with self._stats_lock:
            return self._accepted_frames[0]

    @property
    def duration_seconds(self) -> float:
        """Duration of recorded audio in seconds."""
        if not self._public_formats:
            return 0.0
        return self.frames_recorded / self._public_formats[0].sample_rate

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
