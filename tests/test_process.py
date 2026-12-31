"""Process enumeration tests."""

from __future__ import annotations

import os
import struct
import subprocess
from types import SimpleNamespace
from typing import cast

import pytest

import catap.bindings.process as process_module


class _FakeApp:
    def __init__(self, bundle_id: str, name: str | None) -> None:
        self._bundle_id = bundle_id
        self._name = name

    def bundleIdentifier(self) -> str:
        return self._bundle_id

    def localizedName(self) -> str | None:
        return self._name


def _install_process_names(
    monkeypatch: pytest.MonkeyPatch,
    apps_by_pid: dict[int, _FakeApp],
    executables_by_pid: dict[int, str] | None = None,
) -> None:
    monkeypatch.setattr(
        process_module,
        "NSRunningApplication",
        SimpleNamespace(runningApplicationWithProcessIdentifier_=apps_by_pid.get),
    )
    # Always replaced, so a test PID is never looked up on the real system.
    monkeypatch.setattr(
        process_module, "_executable_name", (executables_by_pid or {}).get
    )


def test_list_audio_processes_decodes_bundle_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = struct.pack("<I", 9001)
    is_outputting = struct.pack("<I", 1)
    is_running = struct.pack("<I", 1)
    is_inputting = struct.pack("<I", 0)

    def get_object_ids(object_id: int, selector: int) -> list[int]:
        assert object_id == process_module.kAudioObjectSystemObject
        assert selector == process_module.kAudioHardwarePropertyProcessObjectList
        return [41]

    def get_property(
        object_id: int,
        selector: int,
        scope: int = 0,
        element: int = 0,
    ) -> bytes:
        del scope, element
        if object_id == 41 and selector == process_module.kAudioProcessPropertyPID:
            return pid
        if (
            object_id == 41
            and selector == process_module.kAudioProcessPropertyIsRunningOutput
        ):
            return is_outputting
        if (
            object_id == 41
            and selector == process_module.kAudioProcessPropertyIsRunning
        ):
            return is_running
        if (
            object_id == 41
            and selector == process_module.kAudioProcessPropertyIsRunningInput
        ):
            return is_inputting
        raise AssertionError(f"unexpected property lookup: {(object_id, selector)}")

    monkeypatch.setattr(process_module, "_get_audio_object_ids", get_object_ids)
    monkeypatch.setattr(process_module, "_get_audio_object_property", get_property)
    monkeypatch.setattr(
        process_module,
        "_get_optional_audio_object_cfstring_property",
        lambda object_id, selector, scope=0, element=0: (
            "com.apple.Music"
            if (object_id, selector)
            == (41, process_module.kAudioProcessPropertyBundleID)
            else None
        ),
    )
    _install_process_names(monkeypatch, {9001: _FakeApp("com.apple.Music", "Music")})

    processes = process_module.list_audio_processes()

    assert processes == [
        process_module.AudioProcess(
            audio_object_id=41,
            pid=9001,
            bundle_id="com.apple.Music",
            name="Music",
            is_outputting=True,
            is_running=True,
            is_inputting=False,
        )
    ]


def test_list_audio_processes_names_each_process_by_its_own_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pids = {41: 9001, 42: 9002, 43: 9003, 44: 9004, 45: 9005}

    def get_property(
        object_id: int,
        selector: int,
        scope: int = 0,
        element: int = 0,
    ) -> bytes:
        del scope, element
        if selector == process_module.kAudioProcessPropertyPID:
            return struct.pack("<I", pids[object_id])
        return struct.pack("<I", 0)

    monkeypatch.setattr(
        process_module,
        "_get_audio_object_ids",
        lambda object_id, selector: list(pids),
    )
    monkeypatch.setattr(process_module, "_get_audio_object_property", get_property)
    monkeypatch.setattr(
        process_module,
        "_get_optional_audio_object_cfstring_property",
        lambda object_id, selector, scope=0, element=0: (
            None if object_id == 45 else "com.apple.WebKit.GPU"
        ),
    )
    _install_process_names(
        monkeypatch,
        {
            9001: _FakeApp("com.apple.WebKit.GPU", "Safari Graphics and Media"),
            9002: _FakeApp("com.apple.WebKit.GPU", "Mail Graphics and Media"),
            9005: _FakeApp("com.example.Player", None),
        },
        {
            9002: "com.apple.WebKit.GPU",
            9003: "com.apple.WebKit.GPU",
            9005: "player",
        },
    )

    processes = process_module.list_audio_processes()

    assert [
        (process.pid, process.name, process.bundle_id) for process in processes
    ] == [
        # No running application, so it is named after its executable.
        (9003, "com.apple.WebKit.GPU", "com.apple.WebKit.GPU"),
        (9002, "Mail Graphics and Media", "com.apple.WebKit.GPU"),
        # The application has no name, and only it knows the bundle ID.
        (9005, "player", "com.example.Player"),
        (9001, "Safari Graphics and Media", "com.apple.WebKit.GPU"),
        (9004, "Unknown", "com.apple.WebKit.GPU"),
    ]


def test_executable_name_reads_a_live_process() -> None:
    with subprocess.Popen(["/bin/sleep", "60"]) as child:
        try:
            assert process_module._executable_name(child.pid) == "sleep"
        finally:
            child.kill()


def test_executable_name_is_none_for_a_pid_that_does_not_exist() -> None:
    # macOS never assigns a PID this large.
    assert process_module._executable_name(process_module._PID_T_MAX) is None


def test_list_audio_processes_propagates_core_audio_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        process_module,
        "_get_audio_object_ids",
        lambda object_id, selector: (_ for _ in ()).throw(
            OSError("core audio unavailable")
        ),
    )

    with pytest.raises(OSError, match="core audio unavailable"):
        process_module.list_audio_processes()


def test_find_process_by_name_prefers_exact_name_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        process_module,
        "list_audio_processes",
        lambda: [
            process_module.AudioProcess(
                2,
                200,
                "com.apple.MusicHelper",
                "MusicBox",
                False,
            ),
            process_module.AudioProcess(1, 100, "com.apple.Music", "Music", True),
        ],
    )

    process = process_module.find_process_by_name("music")

    assert process == process_module.AudioProcess(
        audio_object_id=1,
        pid=100,
        bundle_id="com.apple.Music",
        name="Music",
        is_outputting=True,
    )


def test_find_process_by_name_ignores_whitespace_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = process_module.AudioProcess(1, os.getpid() + 1, None, "Music Helper", True)
    monkeypatch.setattr(process_module, "list_audio_processes", lambda: [app])

    assert process_module.find_process_by_name(" ") is None
    assert process_module.find_process_by_name(" Helper") is app


def test_find_process_by_name_raises_on_ambiguous_partial_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        process_module,
        "list_audio_processes",
        lambda: [
            process_module.AudioProcess(1, 100, "com.apple.Music", "Music", True),
            process_module.AudioProcess(
                2,
                200,
                "com.apple.MusicHelper",
                "Music Helper",
                False,
            ),
        ],
    )

    with pytest.raises(
        process_module.AmbiguousAudioProcessError,
        match="Multiple audio processes match 'mus'",
    ) as exc_info:
        process_module.find_process_by_name("mus")

    assert len(exc_info.value.matches) == 2


def test_find_process_by_name_prefers_exact_bundle_id_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = process_module.AudioProcess(
        2,
        200,
        "com.apple.MusicHelper",
        "Music Helper",
        False,
    )
    target = process_module.AudioProcess(
        1,
        100,
        "com.apple.Music",
        "Music Player",
        True,
    )
    monkeypatch.setattr(
        process_module,
        "list_audio_processes",
        lambda: [helper, target],
    )

    assert process_module.find_process_by_name("com.apple.music") is target


def test_find_process_by_name_treats_name_and_bundle_id_matches_alike(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The second helper has no application name, so it is named after its
    # executable, which matches the bundle ID both helpers share.
    helpers = [
        process_module.AudioProcess(
            1, 100, "com.apple.WebKit.GPU", "Safari Graphics and Media", True
        ),
        process_module.AudioProcess(
            2, 200, "com.apple.WebKit.GPU", "com.apple.WebKit.GPU", False
        ),
    ]
    monkeypatch.setattr(process_module, "list_audio_processes", lambda: helpers)

    with pytest.raises(process_module.AmbiguousAudioProcessError) as exc_info:
        process_module.find_process_by_name("com.apple.webkit.gpu")

    assert list(exc_info.value.matches) == helpers


def test_find_process_by_name_never_returns_the_calling_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = process_module.AudioProcess(1, os.getpid(), None, "python3.14", False)
    other = process_module.AudioProcess(2, 200, None, "python3.14", True)
    processes = [own]
    monkeypatch.setattr(process_module, "list_audio_processes", lambda: processes)

    assert process_module.find_process_by_name("python3.14") is None
    assert process_module.find_process_by_name("python") is None

    processes.append(other)
    assert process_module.find_process_by_name("python") is other


def test_find_process_by_pid_returns_none_for_unknown_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _translate(object_id: int, selector: int, qualifier: object) -> int:
        assert object_id == process_module.kAudioObjectSystemObject
        assert (
            selector == process_module.kAudioHardwarePropertyTranslatePIDToProcessObject
        )
        assert qualifier.value == 4242  # ty: ignore[missing-attribute]
        return process_module.kAudioObjectUnknown

    monkeypatch.setattr(process_module, "_translate_qualifier", _translate)

    assert process_module.find_process_by_pid(4242) is None


@pytest.mark.parametrize(
    "pid",
    [True, 1.5, "42", None],
    ids=["bool", "float", "string", "none"],
)
def test_find_process_by_pid_rejects_non_integer_pid(pid: object) -> None:
    with pytest.raises(TypeError, match="pid must be an int"):
        process_module.find_process_by_pid(cast(int, pid))


@pytest.mark.parametrize(
    "pid",
    [-1, 0, 2**31],
    ids=["negative", "zero", "above-pid-t-range"],
)
def test_find_process_by_pid_rejects_out_of_range_pid(pid: int) -> None:
    with pytest.raises(ValueError, match="pid must be between"):
        process_module.find_process_by_pid(pid)


def test_find_process_by_pid_propagates_translation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = OSError("translation failed")
    error.status = -50  # ty: ignore[missing-attribute]
    monkeypatch.setattr(
        process_module,
        "_translate_qualifier",
        lambda object_id, selector, qualifier: (_ for _ in ()).throw(error),
    )

    with pytest.raises(OSError, match="translation failed") as exc_info:
        process_module.find_process_by_pid(4242)

    assert exc_info.value is error


def test_find_process_by_pid_builds_process_from_translated_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _translate(object_id: int, selector: int, qualifier: object) -> int:
        assert object_id == process_module.kAudioObjectSystemObject
        assert (
            selector == process_module.kAudioHardwarePropertyTranslatePIDToProcessObject
        )
        assert qualifier.value == 9001  # ty: ignore[missing-attribute]
        return 41

    def get_property(
        object_id: int,
        selector: int,
        scope: int = 0,
        element: int = 0,
    ) -> bytes:
        del scope, element
        assert object_id == 41
        if selector == process_module.kAudioProcessPropertyPID:
            return struct.pack("<I", 9001)
        if selector == process_module.kAudioProcessPropertyIsRunningOutput:
            return struct.pack("<I", 1)
        if selector == process_module.kAudioProcessPropertyIsRunning:
            return struct.pack("<I", 1)
        if selector == process_module.kAudioProcessPropertyIsRunningInput:
            return struct.pack("<I", 0)
        raise AssertionError(f"unexpected property lookup: {selector}")

    monkeypatch.setattr(process_module, "_translate_qualifier", _translate)
    monkeypatch.setattr(process_module, "_get_audio_object_property", get_property)
    monkeypatch.setattr(
        process_module,
        "_get_optional_audio_object_cfstring_property",
        lambda object_id, selector, scope=0, element=0: (
            "com.apple.Music"
            if (object_id, selector)
            == (41, process_module.kAudioProcessPropertyBundleID)
            else None
        ),
    )
    _install_process_names(monkeypatch, {9001: _FakeApp("com.apple.Music", "Music")})

    process = process_module.find_process_by_pid(9001)

    assert process == process_module.AudioProcess(
        audio_object_id=41,
        pid=9001,
        bundle_id="com.apple.Music",
        name="Music",
        is_outputting=True,
        is_running=True,
        is_inputting=False,
    )
