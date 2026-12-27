"""Internal queueing and sink pipeline for audio recorders."""

from __future__ import annotations

import contextlib
import errno
import os
import queue
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, TypeAlias

from catap._recording_support import (
    _add_secondary_failure,
    _translate_exception,
)
from catap._wav_writer import _WavWriter
from catap.audio_buffer import (
    AudioBuffer,
    AudioStreamFormat,
)
from catap.bindings._audiotoolbox import (
    PcmAudioConverter,
    make_linear_pcm_asbd,
)

_WorkerFailure: TypeAlias = OSError | RuntimeError


@dataclass(slots=True)
class _AudioWorkItem:
    """Owned audio bytes queued for the worker thread."""

    data: bytes
    num_frames: int
    input_sample_time: float | None


_WorkerItem: TypeAlias = _AudioWorkItem | None


@dataclass(slots=True)
class _WorkerConfig:
    """Immutable worker configuration derived from recorder stream state."""

    output_path: Path | None
    on_buffer: Callable[[AudioBuffer], None] | None
    max_pending_buffers: int
    stream_format: AudioStreamFormat
    output_bits_per_sample: int
    convert_float_output: bool


@dataclass(slots=True)
class _PartialFile:
    """The file one track wrote, even if someone reuses its name."""

    partial_path: Path
    final_path: Path
    # Whole frames in the file, set when the worker thread closes it.
    frame_count: int = 0
    identity: os.stat_result | None = None

    def close(self, file: BinaryIO) -> None:
        try:
            # FAT32 and exFAT can assign a new inode when an empty file
            # first receives data. Use the open file after the last write.
            self.identity = os.fstat(file.fileno())
        finally:
            file.close()

    def verify(self, path: Path) -> None:
        # A rename or unlink acts on the symlink itself, not its target.
        if self.identity is None:
            raise OSError(f"Could not identify partial file: {path}")
        if not os.path.samestat(self.identity, path.lstat()):
            raise OSError(f"Partial file was replaced or its identity changed: {path}")

    def recognize_copy(self, source: int, candidate: os.stat_result) -> None:
        """A server may move the recording but report an error and a new inode.

        In that case only accept the new identity after comparing all bytes.
        """
        original = self.identity
        if original is None or not os.path.samestat(original, os.fstat(source)):
            return
        if (
            os.path.samestat(original, candidate)
            or not stat.S_ISREG(candidate.st_mode)
            or candidate.st_size != original.st_size
        ):
            return
        fd = os.open(self.final_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not os.path.samestat(candidate, os.fstat(fd)):
                return
            remaining = original.st_size
            while remaining:
                chunk = os.read(source, min(remaining, 1024 * 1024))
                if not chunk or os.read(fd, len(chunk)) != chunk:
                    return
                remaining -= len(chunk)
            self.identity = candidate
        finally:
            os.close(fd)

    def delete(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.verify(self.partial_path)
            self.partial_path.unlink()

    def location(self) -> Path | None:
        """Only name a file in an error if we can still identify it."""
        for path in (self.partial_path, self.final_path):
            with contextlib.suppress(OSError):
                self.verify(path)
                return path
        return None


@dataclass(slots=True)
class _WorkerState:
    """Worker state owned by the drain thread and worker thread."""

    work_queue: queue.SimpleQueue[_WorkerItem]
    pending_slots: threading.BoundedSemaphore
    output_file: BinaryIO | None = None
    wav_file: _WavWriter | None = None
    pcm_converter: PcmAudioConverter | None = None
    thread: threading.Thread | None = None
    partial_file: _PartialFile | None = None
    failures: list[_WorkerFailure] = field(default_factory=list)
    # Keep the two sink failures independent so one broken sink does not
    # silence the other for the rest of the capture.
    callback_failed: bool = False
    writer_failed: bool = False


class _AudioWorker:
    """Owns the non-real-time recording pipeline and its resources."""

    def __init__(
        self,
        *,
        record_accepted_frames: Callable[[int], None],
        record_dropped_frames: Callable[[int], None],
        read_dropped_stats: Callable[[], tuple[int, int]],
        capture_failure_event: threading.Event,
    ) -> None:
        self._record_accepted_frames = record_accepted_frames
        self._record_dropped_frames = record_dropped_frames
        self._read_dropped_stats = read_dropped_stats
        self._capture_failure_event = capture_failure_event
        self._state: _WorkerState | None = None

    def _record_failure(
        self,
        state: _WorkerState,
        error_type: type[OSError] | type[RuntimeError],
        message: str,
        cause: BaseException,
    ) -> None:
        """Store a failure for finish() to return, then wake the owning thread."""
        state.failures.append(
            _translate_exception(error_type, f"{message}: {cause}", cause)
        )
        self._capture_failure_event.set()

    @property
    def thread(self) -> threading.Thread | None:
        state = self._state
        return None if state is None else state.thread

    @property
    def output_file(self) -> BinaryIO | None:
        state = self._state
        return None if state is None else state.output_file

    @property
    def wav_file(self) -> _WavWriter | None:
        state = self._state
        return None if state is None else state.wav_file

    @property
    def pcm_converter(self) -> PcmAudioConverter | None:
        state = self._state
        return None if state is None else state.pcm_converter

    @property
    def is_worker_thread(self) -> bool:
        """True when called from the active worker thread."""
        state = self._state
        return state is not None and state.thread is threading.current_thread()

    @property
    def needs_cleanup(self) -> bool:
        """True between start() and finish()."""
        return self._state is not None

    def start(self, config: _WorkerConfig) -> None:
        """Start the worker thread for file writes and user callbacks."""
        if self._state is not None:
            raise RuntimeError("Worker already started")

        self._create_state(config)

    def finish(self) -> tuple[list[BaseException], _PartialFile | None]:
        """Drain the queue, join the worker thread, and close its resources.

        Returns the worker's failures and its partial file, if any. The caller
        decides whether to save, keep, or delete the file.
        """
        state = self._state
        if state is None:
            return [], None
        assert state.thread is not None
        state.work_queue.put(None)
        state.thread.join()

        errors: list[BaseException] = list(state.failures)
        dropped_buffers, dropped_frames = self._read_dropped_stats()
        if dropped_buffers > 0:
            errors.append(
                RuntimeError(
                    "Dropped "
                    f"{dropped_buffers} audio buffer(s) "
                    f"({dropped_frames} frame(s)) because the worker thread fell "
                    "behind. Try a faster output path or a lighter on_buffer "
                    "callback."
                )
            )
        # Cleared last, so that a finish() cut short by Ctrl-C can be repeated.
        self._state = None
        return errors, state.partial_file

    def try_reserve_audio_slot(self) -> bool:
        """Reserve one queue slot without recording a per-track drop."""
        state = self._state
        if state is None:
            raise RuntimeError("Worker is not started")
        return state.pending_slots.acquire(blocking=False)

    def cancel_reserved_audio_slot(self) -> None:
        """Return an unused slot reserved by ``try_reserve_audio_slot``."""
        state = self._state
        if state is None:
            raise RuntimeError("Worker is not started")
        state.pending_slots.release()

    def enqueue_reserved_audio_bytes(
        self,
        data: bytes,
        num_frames: int,
        input_sample_time: float | None = None,
    ) -> None:
        """Queue bytes after the producer has reserved one worker slot."""
        state = self._state
        if state is None:
            raise RuntimeError("Worker is not started")
        item = _AudioWorkItem(
            data=data,
            num_frames=num_frames,
            input_sample_time=input_sample_time,
        )
        # The worker loop releases the slot after processing this item.
        state.work_queue.put(item)

    def record_dropped_audio_buffer(self, num_frames: int) -> None:
        """Record a group-level drop selected by a coordinating producer."""
        self._record_dropped_frames(num_frames)

    def _create_state(self, config: _WorkerConfig) -> None:
        """Create worker-owned queueing state and start the worker thread."""
        stream_format = config.stream_format
        state = _WorkerState(
            work_queue=queue.SimpleQueue(),
            pending_slots=threading.BoundedSemaphore(config.max_pending_buffers),
        )
        cleanup_failures: list[BaseException] = []

        try:
            with contextlib.ExitStack() as stack:
                final_output_path = config.output_path
                if final_output_path is not None:
                    if final_output_path.is_dir():
                        # os.replace() can't overwrite a directory; fail at
                        # start() instead of failing to save at stop().
                        raise IsADirectoryError(
                            errno.EISDIR,
                            os.strerror(errno.EISDIR),
                            str(final_output_path),
                        )
                    partial_path = final_output_path.with_name(
                        f"{final_output_path.name}.{os.urandom(4).hex()}.partial"
                    )
                    partial = _PartialFile(partial_path, final_output_path)
                    output_file = partial_path.open("xb", buffering=0)
                    stack.callback(
                        self._run_startup_cleanup,
                        partial.delete,
                        cleanup_failures,
                    )
                    stack.callback(
                        self._run_startup_cleanup,
                        lambda: partial.close(output_file),
                        cleanup_failures,
                    )
                    # Preserve the existing file's permissions when overwriting it.
                    with contextlib.suppress(FileNotFoundError):
                        os.fchmod(
                            output_file.fileno(),
                            final_output_path.stat().st_mode & 0o777,
                        )

                    wav_file = _WavWriter(
                        output_file,
                        nchannels=stream_format.num_channels,
                        sampwidth=config.output_bits_per_sample // 8,
                        framerate=int(stream_format.sample_rate),
                    )

                    pcm_converter: PcmAudioConverter | None = None
                    if config.convert_float_output:
                        pcm_converter = PcmAudioConverter(
                            make_linear_pcm_asbd(
                                stream_format.sample_rate,
                                stream_format.num_channels,
                                stream_format.bits_per_sample,
                                is_float=True,
                            ),
                            make_linear_pcm_asbd(
                                stream_format.sample_rate,
                                stream_format.num_channels,
                                config.output_bits_per_sample,
                                is_float=False,
                            ),
                        )
                        stack.callback(
                            self._run_startup_cleanup,
                            pcm_converter.close,
                            cleanup_failures,
                        )

                    state.output_file = output_file
                    state.wav_file = wav_file
                    state.pcm_converter = pcm_converter
                    state.partial_file = partial

                thread = threading.Thread(
                    target=self._worker_loop,
                    args=(state, config.on_buffer, stream_format),
                    name="catap-audio-worker",
                    daemon=True,
                )
                state.thread = thread
                thread.start()
                self._state = state

                stack.pop_all()
        except BaseException as exc:
            for cleanup_exc in cleanup_failures:
                _add_secondary_failure(
                    exc,
                    "Cleanup failure while starting worker thread",
                    cleanup_exc,
                )
            raise

    @staticmethod
    def _run_startup_cleanup(
        action: Callable[[], None],
        cleanup_failures: list[BaseException],
    ) -> None:
        """Run one startup cleanup without masking the primary failure."""
        try:
            action()
        except BaseException as exc:
            cleanup_failures.append(exc)

    def _worker_loop(
        self,
        state: _WorkerState,
        on_buffer: Callable[[AudioBuffer], None] | None,
        stream_format: AudioStreamFormat,
    ) -> None:
        """Drain queued audio outside the Core Audio callback thread."""
        try:
            while True:
                item = state.work_queue.get()
                if item is None:
                    break

                data = item.data
                num_frames = item.num_frames
                self._record_accepted_frames(num_frames)

                try:
                    if on_buffer is not None and not state.callback_failed:
                        try:
                            on_buffer(
                                AudioBuffer(
                                    data=data,
                                    frame_count=num_frames,
                                    format=stream_format,
                                    input_sample_time=item.input_sample_time,
                                )
                            )
                        except BaseException as exc:
                            state.callback_failed = True
                            self._record_failure(
                                state, RuntimeError, "Audio buffer callback failed", exc
                            )

                    if state.wav_file is not None and not state.writer_failed:
                        try:
                            if state.pcm_converter is not None:
                                state.pcm_converter.convert(data)
                                output_data = state.pcm_converter.output_view()
                            else:
                                output_data = data
                            state.wav_file.writeframesraw(output_data)
                        except BaseException as exc:
                            state.writer_failed = True
                            self._record_failure(
                                state, OSError, "Failed to write WAV data", exc
                            )
                finally:
                    state.pending_slots.release()
        except BaseException as exc:
            self._record_failure(state, RuntimeError, "Worker thread failed", exc)
        finally:
            self._close_resources(state)

    def _close_resources(self, state: _WorkerState) -> None:
        """Close worker-owned resources and retain any failures."""
        if state.wav_file is not None:
            assert state.partial_file is not None
            state.partial_file.frame_count = state.wav_file.frame_count
            try:
                state.wav_file.close()
            except BaseException as exc:
                self._record_failure(state, OSError, "Failed to finalize WAV file", exc)
            finally:
                state.wav_file = None

        if state.output_file is not None:
            assert state.partial_file is not None
            try:
                state.partial_file.close(state.output_file)
            except BaseException as exc:
                self._record_failure(state, OSError, "Failed to close WAV file", exc)
            finally:
                state.output_file = None

        if state.pcm_converter is not None:
            try:
                state.pcm_converter.close()
            except BaseException as exc:
                self._record_failure(
                    state, OSError, "Failed to dispose PCM converter", exc
                )
            finally:
                state.pcm_converter = None
