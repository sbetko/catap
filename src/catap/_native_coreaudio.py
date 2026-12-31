"""ctypes loader for catap's native Core Audio library."""

from __future__ import annotations

import ctypes
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from sys import is_finalizing
from typing import Final

_LIBRARY_NAME: Final = "libcatap_coreaudio.dylib"
_ENV_LIBRARY_PATH: Final = "CATAP_NATIVE_COREAUDIO_PATH"
_ABI_VERSION: Final = 4

CATAP_MAX_BUFFERS: Final = 16

CATAP_STATUS_OK: Final = 0
CATAP_STATUS_RING_EMPTY: Final = 2
CATAP_CHUNK_HAS_INPUT_SAMPLE_TIME: Final = 1
CATAP_READ_CAPTURE_FAILED: Final = 2


class NativeCoreAudioUnavailable(RuntimeError):
    """Raised when the native Core Audio dylib cannot be loaded."""


class NativeCoreAudioError(RuntimeError):
    """Raised when the native Core Audio dylib reports an unexpected failure."""

    def __init__(self, status: int, status_name: str) -> None:
        super().__init__(f"Native Core Audio call failed: {status_name} ({status})")
        self.status = status
        self.status_name = status_name


class _AudioChunkInfo(ctypes.Structure):
    _fields_ = [
        ("byte_count", ctypes.c_uint32),
        ("frame_count", ctypes.c_uint32),
        ("buffer_index", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("input_sample_time", ctypes.c_double),
    ]


class _AudioRingStats(ctypes.Structure):
    _fields_ = [
        ("slot_count", ctypes.c_uint32),
        ("slot_capacity", ctypes.c_uint32),
        ("queued_chunks", ctypes.c_uint32),
        ("dropped_chunks", ctypes.c_uint64),
        ("dropped_frames", ctypes.c_uint64),
        ("oversized_chunks", ctypes.c_uint64),
    ]


class _RecorderConfig(ctypes.Structure):
    _fields_ = [
        ("slot_count", ctypes.c_uint32),
        ("slot_capacity", ctypes.c_uint32),
        ("buffer_count", ctypes.c_uint32),
        ("expected_channel_count", ctypes.c_uint32 * CATAP_MAX_BUFFERS),
        ("bytes_per_frame", ctypes.c_uint32 * CATAP_MAX_BUFFERS),
    ]


class _RecorderStats(ctypes.Structure):
    _fields_ = [
        ("captured_chunks", ctypes.c_uint64),
        ("captured_frames", ctypes.c_uint64),
        ("callback_failures", ctypes.c_uint64),
        ("last_error_status", ctypes.c_int32),
        ("notification_error", ctypes.c_int32),
        ("ring", _AudioRingStats),
    ]


@dataclass(frozen=True, slots=True)
class NativeAudioChunk:
    """One audio chunk read from the native SPSC ring."""

    data: bytes
    frame_count: int
    input_sample_time: float | None
    buffer_index: int = 0


@dataclass(frozen=True, slots=True)
class NativeAudioRingStats:
    """Counters exported by the native SPSC ring."""

    slot_count: int
    slot_capacity: int
    queued_chunks: int
    dropped_chunks: int
    dropped_frames: int
    oversized_chunks: int


@dataclass(frozen=True, slots=True)
class NativeCoreAudioRecorderStats:
    """Counters exported by the native recorder IOProc."""

    captured_chunks: int
    captured_frames: int
    callback_failures: int
    last_error_status: int
    last_error_name: str
    notification_error: int
    ring: NativeAudioRingStats


class NativeCoreAudioLibrary:
    """Loaded native Core Audio dylib with ctypes signatures attached."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        try:
            self._cdll = ctypes.CDLL(str(self.path))
        except OSError as exc:
            raise NativeCoreAudioUnavailable(
                f"Failed to load native Core Audio dylib at {self.path}: {exc}"
            ) from exc
        # Check before looking up symbols a previous build may not export.
        self._cdll.catap_abi_version.argtypes = []
        self._cdll.catap_abi_version.restype = ctypes.c_uint32
        version = self.abi_version()
        if version != _ABI_VERSION:
            raise NativeCoreAudioUnavailable(
                "Unsupported native Core Audio ABI version "
                f"{version}; expected {_ABI_VERSION}"
            )
        self._bind()

    def _bind(self) -> None:
        lib = self._cdll

        lib.catap_status_name.argtypes = [ctypes.c_int32]
        lib.catap_status_name.restype = ctypes.c_char_p

        lib.catap_recorder_create.argtypes = [
            ctypes.POINTER(_RecorderConfig),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.catap_recorder_create.restype = ctypes.c_int32

        lib.catap_recorder_destroy.argtypes = [ctypes.c_void_p]
        lib.catap_recorder_destroy.restype = ctypes.c_int32

        lib.catap_recorder_cancel_wait.argtypes = [ctypes.c_void_p]
        lib.catap_recorder_cancel_wait.restype = None

        lib.catap_recorder_read.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(_AudioChunkInfo),
        ]
        lib.catap_recorder_read.restype = ctypes.c_int32

        lib.catap_recorder_stats.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_RecorderStats),
        ]
        lib.catap_recorder_stats.restype = ctypes.c_int32

        lib.catap_recorder_io_proc.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        lib.catap_recorder_io_proc.restype = ctypes.c_int32

    @property
    def cdll(self) -> ctypes.CDLL:
        return self._cdll

    def abi_version(self) -> int:
        return int(self._cdll.catap_abi_version())

    def status_name(self, status: int) -> str:
        raw = self._cdll.catap_status_name(status)
        if raw is None:
            return "UNKNOWN"
        return raw.decode("ascii")

    def raise_for_status(self, status: int) -> None:
        if status != CATAP_STATUS_OK:
            raise NativeCoreAudioError(status, self.status_name(status))


class NativeCoreAudioRecorder:
    """Owner for the native recorder handle and Core Audio IOProc callback."""

    def __init__(
        self,
        *,
        slot_count: int,
        slot_capacity: int,
        expected_channel_count: Sequence[int],
        bytes_per_frame: Sequence[int],
        library: NativeCoreAudioLibrary | None = None,
    ) -> None:
        """Create the native recorder.

        ``expected_channel_count`` and ``bytes_per_frame`` are equal-length
        sequences describing every buffer of the aggregate device's input
        AudioBufferList in buffer order.
        """
        channel_counts = list(expected_channel_count)
        frame_sizes = list(bytes_per_frame)
        if len(channel_counts) != len(frame_sizes):
            raise ValueError(
                "expected_channel_count and bytes_per_frame must describe "
                f"the same buffers; got {len(channel_counts)} and "
                f"{len(frame_sizes)}"
            )
        if not 1 <= len(channel_counts) <= CATAP_MAX_BUFFERS:
            raise ValueError(
                "Native recorder supports 1 to "
                f"{CATAP_MAX_BUFFERS} buffers, got {len(channel_counts)}"
            )
        # Ring sizes cross the ABI as UInt32 fields; ctypes would silently
        # truncate larger values into a tiny (or invalid) ring.
        for name, value in (
            ("slot_count", slot_count),
            ("slot_capacity", slot_capacity),
        ):
            if not 0 < value < 2**32:
                raise ValueError(
                    f"{name} must fit an unsigned 32-bit integer, got {value}"
                )

        self._library = load_native_coreaudio() if library is None else library
        self._handle = ctypes.c_void_p()
        self._read_buffer = ctypes.create_string_buffer(slot_capacity)
        self.capture_failed = False
        config = _RecorderConfig(
            slot_count=slot_count,
            slot_capacity=slot_capacity,
            buffer_count=len(channel_counts),
        )
        for index, (channels, frame_size) in enumerate(
            zip(channel_counts, frame_sizes, strict=True)
        ):
            config.expected_channel_count[index] = channels
            config.bytes_per_frame[index] = frame_size
        status = self._library.cdll.catap_recorder_create(
            ctypes.byref(config),
            ctypes.byref(self._handle),
        )
        self._library.raise_for_status(status)

    @property
    def handle(self) -> ctypes.c_void_p:
        """Opaque recorder handle to pass as Core Audio client data."""
        return self._handle

    @property
    def io_proc_pointer(self) -> ctypes.c_void_p:
        """Function pointer for ``AudioDeviceCreateIOProcID``."""
        return ctypes.cast(self._library.cdll.catap_recorder_io_proc, ctypes.c_void_p)

    def close(self) -> None:
        handle = self._handle
        if handle.value is None:
            return
        self._handle = ctypes.c_void_p()
        # Destroy consumes the handle even on a semaphore cleanup error.
        status = self._library.cdll.catap_recorder_destroy(handle)
        self._library.raise_for_status(status)

    def abandon(self) -> None:
        """Leak native state that Core Audio may still reference.

        This is reserved for failed IOProc deregistration. Clearing the Python
        handle prevents ``__del__`` from freeing client data that a live HAL
        callback may still access; the operating system reclaims it at process
        exit.
        """
        self._handle = ctypes.c_void_p()

    def __enter__(self) -> NativeCoreAudioRecorder:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.close()

    def __del__(self) -> None:
        # After the exit hook times out, module teardown can drop the last
        # owner while Core Audio still holds the client-data pointer.
        if is_finalizing():
            return
        if hasattr(self, "_handle") and hasattr(self, "_library"):
            self.close()

    def cancel_wait(self) -> None:
        """Wake the reader for a prompt stop, including the final drain."""
        self._library.cdll.catap_recorder_cancel_wait(self._handle)

    def read(self) -> NativeAudioChunk | None:
        """Return the oldest chunk or None if the ring stays empty.

        If the ring is empty, the reader can wait for audio, failure,
        cancellation or a timeout. Either result can set ``capture_failed``.
        Only one thread may read at a time. Each call reuses the same
        buffer and copies the audio into bytes before returning a chunk.
        """
        info = _AudioChunkInfo()
        status = int(
            self._library.cdll.catap_recorder_read(
                self._handle,
                self._read_buffer,
                len(self._read_buffer),
                info,
            )
        )
        flags = info.flags
        if flags & CATAP_READ_CAPTURE_FAILED:
            self.capture_failed = True
        if status == CATAP_STATUS_RING_EMPTY:
            return None
        self._library.raise_for_status(status)

        sample_time = (
            info.input_sample_time
            if flags & CATAP_CHUNK_HAS_INPUT_SAMPLE_TIME
            else None
        )
        return NativeAudioChunk(
            # Slicing a c_char array returns bytes, including embedded zeros.
            data=self._read_buffer[: info.byte_count],  # ty: ignore[invalid-argument-type]
            frame_count=info.frame_count,
            input_sample_time=sample_time,
            buffer_index=info.buffer_index,
        )

    def stats(self) -> NativeCoreAudioRecorderStats:
        stats = _RecorderStats()
        status = self._library.cdll.catap_recorder_stats(
            self._handle,
            ctypes.byref(stats),
        )
        self._library.raise_for_status(status)
        return NativeCoreAudioRecorderStats(
            captured_chunks=stats.captured_chunks,
            captured_frames=stats.captured_frames,
            callback_failures=stats.callback_failures,
            last_error_status=stats.last_error_status,
            last_error_name=self._library.status_name(stats.last_error_status),
            notification_error=stats.notification_error,
            ring=_ring_stats_from_native(stats.ring),
        )


def _ring_stats_from_native(stats: _AudioRingStats) -> NativeAudioRingStats:
    return NativeAudioRingStats(
        slot_count=stats.slot_count,
        slot_capacity=stats.slot_capacity,
        queued_chunks=stats.queued_chunks,
        dropped_chunks=stats.dropped_chunks,
        dropped_frames=stats.dropped_frames,
        oversized_chunks=stats.oversized_chunks,
    )


def _bundled_library_path() -> Path:
    return Path(__file__).with_name("native") / _LIBRARY_NAME


def find_native_coreaudio_path(path: str | Path | None = None) -> Path:
    """Resolve the native dylib path from an explicit path, env var, or bundle."""
    if path is not None:
        return Path(path)

    env_path = os.environ.get(_ENV_LIBRARY_PATH)
    if env_path:
        return Path(env_path)

    return _bundled_library_path()


def load_native_coreaudio(path: str | Path | None = None) -> NativeCoreAudioLibrary:
    """Load catap's native Core Audio dylib."""
    library_path = find_native_coreaudio_path(path)
    if not library_path.exists():
        raise NativeCoreAudioUnavailable(
            "Native Core Audio dylib is not available at "
            f"{library_path}. Build it with scripts/build_native_coreaudio.py "
            f"or set {_ENV_LIBRARY_PATH}."
        )
    return NativeCoreAudioLibrary(library_path)
