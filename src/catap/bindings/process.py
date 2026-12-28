"""Enumerate audio-producing processes."""

from __future__ import annotations

import ctypes
import os
import struct
from collections.abc import Iterable
from dataclasses import dataclass

from AppKit import NSRunningApplication  # ty: ignore[missing-module-member]

from catap.bindings._coreaudio import (
    get_optional_property_cfstring as _get_optional_audio_object_cfstring_property,
    get_property_bytes as _get_audio_object_property,
    get_property_object_id_with_qualifier as _translate_qualifier,
    get_property_object_ids as _get_audio_object_ids,
    kAudioObjectSystemObject,
    kAudioObjectUnknown,
)

# Property selectors
kAudioHardwarePropertyProcessObjectList = int.from_bytes(b"prs#", "big")
kAudioHardwarePropertyTranslatePIDToProcessObject = int.from_bytes(b"id2p", "big")
kAudioProcessPropertyPID = int.from_bytes(b"ppid", "big")
kAudioProcessPropertyBundleID = int.from_bytes(b"pbid", "big")
kAudioProcessPropertyIsRunning = int.from_bytes(b"pir?", "big")
kAudioProcessPropertyIsRunningInput = int.from_bytes(b"piri", "big")
kAudioProcessPropertyIsRunningOutput = int.from_bytes(b"piro", "big")

_PID_T_MAX = (1 << 31) - 1

_proc_pidpath = ctypes.cdll.LoadLibrary("/usr/lib/libproc.dylib").proc_pidpath
_proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
_proc_pidpath.restype = ctypes.c_int

# PROC_PIDPATHINFO_MAXSIZE from <sys/proc_info.h>. proc_pidpath() rejects a
# larger buffer.
_PROC_PIDPATHINFO_MAXSIZE = 4096


@dataclass
class AudioProcess:
    """Represents a process that is using audio."""

    audio_object_id: int
    pid: int
    bundle_id: str | None
    name: str
    is_outputting: bool
    is_running: bool = False
    is_inputting: bool = False


class AmbiguousAudioProcessError(LookupError):
    """Raised when a process query matches more than one audio process."""

    def __init__(self, query: str, matches: Iterable[AudioProcess]) -> None:
        self.query = query
        self.matches = tuple(matches)

        formatted_matches = ", ".join(
            (
                f"{process.name} "
                f"(PID: {process.pid}, Bundle ID: {process.bundle_id or 'N/A'})"
            )
            for process in self.matches[:5]
        )
        if len(self.matches) > 5:
            formatted_matches = f"{formatted_matches}, and {len(self.matches) - 5} more"

        super().__init__(
            f"Multiple audio processes match '{query}': {formatted_matches}"
        )


def _get_process_bool_property(audio_id: int, selector: int) -> bool:
    """Read an optional UInt32 boolean process property, defaulting to False."""
    try:
        data = _get_audio_object_property(audio_id, selector)
    except OSError:
        return False
    if len(data) < 4:
        return False
    return struct.unpack("<I", data[:4])[0] != 0


def _executable_name(pid: int) -> str | None:
    """Return the filename of the executable ``pid`` is running, if available."""
    buffer = ctypes.create_string_buffer(_PROC_PIDPATHINFO_MAXSIZE)
    # Returns 0 on failure, for example when the process has already exited.
    length = _proc_pidpath(pid, buffer, len(buffer))
    return os.path.basename(os.fsdecode(buffer.raw[:length])) or None


def _read_audio_process(audio_id: int) -> AudioProcess:
    """Build an ``AudioProcess`` from one Core Audio process object."""
    pid_data = _get_audio_object_property(audio_id, kAudioProcessPropertyPID)
    pid = struct.unpack("<I", pid_data[:4])[0]

    bundle_id = _get_optional_audio_object_cfstring_property(
        audio_id, kAudioProcessPropertyBundleID
    )

    is_outputting = _get_process_bool_property(
        audio_id, kAudioProcessPropertyIsRunningOutput
    )
    is_running = _get_process_bool_property(audio_id, kAudioProcessPropertyIsRunning)
    is_inputting = _get_process_bool_property(
        audio_id, kAudioProcessPropertyIsRunningInput
    )

    # Look the name up by PID, not by bundle ID. Processes can share a bundle
    # ID (every WebKit GPU helper is com.apple.WebKit.GPU), so a lookup by
    # bundle ID can return another process's name.
    name = None
    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if app:
        if localized_name := app.localizedName():
            name = str(localized_name)
        if not bundle_id and (app_bundle_id := app.bundleIdentifier()):
            bundle_id = str(app_bundle_id)
    # Daemons and some app helpers have no NSRunningApplication.
    if name is None:
        name = _executable_name(pid) or "Unknown"

    return AudioProcess(
        audio_object_id=audio_id,
        pid=pid,
        bundle_id=bundle_id,
        name=name,
        is_outputting=is_outputting,
        is_running=is_running,
        is_inputting=is_inputting,
    )


def list_audio_processes() -> list[AudioProcess]:
    """List all processes currently registered with Core Audio."""
    process_ids = _get_audio_object_ids(
        kAudioObjectSystemObject, kAudioHardwarePropertyProcessObjectList
    )
    if not process_ids:
        return []

    processes = []
    for audio_id in process_ids:
        try:
            processes.append(_read_audio_process(audio_id))
        except (OSError, struct.error):
            continue

    return sorted(processes, key=lambda process: (process.name.casefold(), process.pid))


def find_process_by_pid(pid: int) -> AudioProcess | None:
    """Find the audio process object for an OS process ID.

    Uses Core Audio's PID translation property, so it does not need to
    enumerate every process object. Returns None when the PID has no audio
    process object.
    """
    if isinstance(pid, bool) or not isinstance(pid, int):
        raise TypeError("pid must be an int")
    if not 1 <= pid <= _PID_T_MAX:
        raise ValueError(f"pid must be between 1 and {_PID_T_MAX}, got {pid}")

    audio_id = _translate_qualifier(
        kAudioObjectSystemObject,
        kAudioHardwarePropertyTranslatePIDToProcessObject,
        ctypes.c_int32(pid),
    )
    if audio_id == kAudioObjectUnknown:
        return None

    try:
        return _read_audio_process(audio_id)
    except (OSError, struct.error):
        return None


def find_process_by_name(name: str) -> AudioProcess | None:
    """Find an audio process by name, bundle ID, or unique partial name.

    Exact name and bundle ID matches take precedence over partial name
    matches. Matching is case-insensitive, and the calling process is
    excluded. Raises AmbiguousAudioProcessError when multiple processes match
    at the same precedence level. Returns None for a blank query.
    """
    if not name or name.isspace():
        return None

    query = name.casefold()
    # Core Audio lists the calling process too. Skip it so a query such as
    # "python" can't select catap itself.
    own_pid = os.getpid()
    processes = [
        process for process in list_audio_processes() if process.pid != own_pid
    ]

    # Exact name and bundle ID matches share the same precedence because
    # WebKit's XPC services name their executable after their bundle ID. If
    # names took precedence, "com.apple.WebKit.GPU" would pick an unnamed GPU
    # helper over the others.
    matches = [
        process
        for process in processes
        if process.name.casefold() == query
        or (process.bundle_id and process.bundle_id.casefold() == query)
    ] or [process for process in processes if query in process.name.casefold()]
    if len(matches) > 1:
        raise AmbiguousAudioProcessError(name, matches)
    return matches[0] if matches else None
