"""CLI behavior tests."""

from __future__ import annotations

import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from queue import Empty, SimpleQueue
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import catap.cli as cli
from catap.bindings.device import AudioDevice, AudioDeviceStream
from catap.bindings.process import AmbiguousAudioProcessError, AudioProcess
from catap.cli import main


@dataclass
class _FakeProcess:
    audio_object_id: int
    pid: int
    bundle_id: str | None
    name: str
    is_outputting: bool


def _set_cli_symbols(monkeypatch: pytest.MonkeyPatch, **attrs: object) -> None:
    for name, value in attrs.items():
        monkeypatch.setattr(cli, name, value)


class _SuccessfulSession:
    def __init__(self, tap_desc: object, output: str) -> None:
        self.tap_desc = tap_desc
        self.output = output
        self.tap_id = 42
        self.duration_seconds = 0.01
        self.sample_time_discontinuities = 0
        self.captured_only_silence = False
        self._capture_failure_event = threading.Event()

    def start(self) -> None:
        self._capture_failure_event.clear()
        return None

    def stop(self) -> None:
        return None

    def close(self) -> None:
        return None

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        return self._capture_failure_event.wait(timeout)


def test_capture_wait_skips_waiter_when_stop_was_already_requested() -> None:
    class _UnexpectedWaiter:
        def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
            del timeout
            raise AssertionError("failure waiter should not be called")

    stop: SimpleQueue[None] = SimpleQueue()
    stop.put(None)

    cli._wait_for_stop_or_capture_failure(_UnexpectedWaiter(), stop, None)


def test_capture_wait_preserves_monotonic_duration_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 0.0
    timeouts: list[float] = []

    class _AdvancingWaiter:
        def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
            nonlocal clock
            assert timeout is not None
            timeouts.append(timeout)
            clock += timeout
            return False

    monkeypatch.setattr(cli.time, "monotonic", lambda: clock)

    cli._wait_for_stop_or_capture_failure(
        _AdvancingWaiter(),
        SimpleQueue(),
        0.25,
    )

    assert timeouts == pytest.approx([0.1, 0.1, 0.05])


def test_list_apps_filters_idle_processes_by_default(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_cli_symbols(
        monkeypatch,
        list_audio_processes=lambda: [
            _FakeProcess(1, 111, "com.apple.Music", "Music", True),
            _FakeProcess(2, 222, "com.tinyspeck.slackmacgap", "Slack", False),
        ],
    )

    exit_code = main(["list-apps"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Music" in captured.out
    assert "Slack" not in captured.out


def test_list_apps_all_includes_idle_processes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_cli_symbols(
        monkeypatch,
        list_audio_processes=lambda: [
            _FakeProcess(1, 111, "com.apple.Music", "Music", True),
            _FakeProcess(2, 222, "com.tinyspeck.slackmacgap", "Slack", False),
        ],
    )

    exit_code = main(["list-apps", "--all"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Music" in captured.out
    assert "Slack" in captured.out


def test_record_returns_error_when_process_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_cli_symbols(
        monkeypatch,
        find_process_by_name=lambda _: None,
        list_audio_processes=lambda: [
            _FakeProcess(2, 222, "com.tinyspeck.slackmacgap", "Slack", False)
        ],
    )

    exit_code = main(["record", "Music", "-d", "1"])
    captured = capsys.readouterr()

    assert exit_code != 0
    assert "No audio process found matching 'Music'" in captured.err
    assert "Available audio processes:" in captured.err
    assert "Slack" in captured.err
    assert "PID: 222" in captured.err
    assert "Audio ID: 2" in captured.err
    assert "Bundle ID: com.tinyspeck.slackmacgap" in captured.err


def test_record_duration_must_be_positive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record", "Music", "-d", "0"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "must be greater than 0" in captured.err


@pytest.mark.parametrize("duration", ["nan", "inf", "-inf"])
def test_record_duration_must_be_finite(
    duration: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record", "Music", f"--duration={duration}"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "must be finite" in captured.err


def test_record_output_path_must_not_be_empty(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record", "Music", "-o", ""])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "output path must not be empty" in captured.err
    assert "Traceback" not in captured.err


def test_record_requires_a_target(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "a target is required" in captured.err
    assert "--bundle-id" in captured.err


def test_record_does_not_report_output_error_as_permissions_issue(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_tap = object()

    class _FakeSession:
        def __init__(self, tap_desc: object, output: str) -> None:
            self.tap_desc = tap_desc
            self.output = output
            self.tap_id = None

        def start(self) -> None:
            raise FileNotFoundError(2, "No such file or directory", self.output)

        def close(self) -> None:
            return None

    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [object()],
        _build_processes_tap=lambda processes, **kwargs: fake_tap,
        RecordingSession=_FakeSession,
    )

    exit_code = main(["record", "Music", "-o", "/tmp/missing/output.wav"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "This looks like an output file problem" in captured.err
    assert "Screen & System Audio Recording" not in captured.err


def test_record_reports_core_audio_oserror_with_permission_hint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_tap = object()

    class _FakeSession:
        def __init__(self, tap_desc: object, output: str) -> None:
            self.tap_desc = tap_desc
            self.output = output

        def start(self) -> None:
            raise OSError("Core Audio rejected capture")

        def close(self) -> None:
            return None

    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [object()],
        _build_processes_tap=lambda processes, **kwargs: fake_tap,
        RecordingSession=_FakeSession,
    )

    exit_code = main(["record", "Music"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Error starting recording: Core Audio rejected capture" in captured.err
    assert "Screen & System Audio Recording" in captured.err
    assert "output file problem" not in captured.err


def test_record_reports_runtime_error_during_start_without_hint_or_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_tap = object()

    class _FakeSession:
        def __init__(self, tap_desc: object, output: str) -> None:
            self.tap_desc = tap_desc
            self.output = output

        def start(self) -> None:
            raise RuntimeError("native recorder unavailable")

        def close(self) -> None:
            raise RuntimeError("cleanup also failed")

    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [object()],
        _build_processes_tap=lambda processes, **kwargs: fake_tap,
        RecordingSession=_FakeSession,
    )

    exit_code = main(["record", "Music"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Error starting recording: native recorder unavailable" in captured.err
    assert "cleanup also failed" not in captured.err
    assert "Screen & System Audio Recording" not in captured.err
    assert "output file problem" not in captured.err
    assert "Traceback" not in captured.err


def test_record_reports_unsupported_format_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _UnsupportedFormatSession(_SuccessfulSession):
        def start(self) -> None:
            raise cli.UnsupportedTapFormatError(
                "Unsupported tap layout: non-interleaved audio"
            )

    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [object()],
        _build_processes_tap=lambda processes, **kwargs: object(),
        RecordingSession=_UnsupportedFormatSession,
    )

    exit_code = main(["record", "Music"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Error starting recording: Unsupported tap layout" in captured.err
    assert "Traceback" not in captured.err


def test_broken_pipe_announcing_live_tap_closes_the_session(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _Session(_SuccessfulSession):
        closed = False
        incomplete = False

        def _mark_incomplete(self) -> None:
            self.incomplete = True

        def close(self) -> None:
            self.closed = True

    def announce() -> None:
        raise BrokenPipeError("pipe closed")

    session = _Session(object(), "test.wav")
    previous = signal.getsignal(signal.SIGINT)
    code = cli._run_capture(session, 0.01, on_started=announce, on_stopped=lambda: None)

    assert code == 1
    assert session.closed
    assert session.incomplete
    assert signal.getsignal(signal.SIGINT) is previous
    assert "Recording error: pipe closed" in capsys.readouterr().err


def test_record_reports_runtime_error_during_stop_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_tap = object()

    class _FakeSession(_SuccessfulSession):
        def stop(self) -> None:
            raise RuntimeError("dropped native audio buffers")

        def close(self) -> None:
            raise RuntimeError("cleanup also failed")

    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [object()],
        _build_processes_tap=lambda processes, **kwargs: fake_tap,
        RecordingSession=_FakeSession,
    )

    exit_code = main(["record", "Music", "-d", "0.001"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Recording error: dropped native audio buffers" in captured.err
    assert "cleanup also failed" not in captured.err
    assert "Traceback" not in captured.err


def test_record_live_failure_wakes_indefinite_wait_and_uses_stop_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _FailedSession(_SuccessfulSession):
        def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
            del timeout
            return True

        def stop(self) -> None:
            raise RuntimeError("tap disappeared")

    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [object()],
        _build_processes_tap=lambda processes, **kwargs: object(),
        RecordingSession=_FailedSession,
    )

    exit_code = main(["record", "Music"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Recording error: tap disappeared" in captured.err
    assert "Traceback" not in captured.err


def test_record_suppresses_runtime_error_from_final_close(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_tap = object()

    class _FakeSession(_SuccessfulSession):
        def close(self) -> None:
            raise RuntimeError("already closed")

    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [object()],
        _build_processes_tap=lambda processes, **kwargs: fake_tap,
        RecordingSession=_FakeSession,
    )

    exit_code = main(["record", "Music", "-d", "0.001"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Saved to: output.wav" in captured.out
    assert "already closed" not in captured.err
    assert "Traceback" not in captured.err


def test_record_reports_ambiguous_process_matches(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    matches = (
        AudioProcess(1, 111, "com.apple.Music", "Music", True),
        AudioProcess(2, 222, "com.apple.MusicHelper", "Music", False),
    )

    def _raise_ambiguous(_: str) -> AudioProcess | None:
        raise AmbiguousAudioProcessError("Music", matches)

    _set_cli_symbols(monkeypatch, find_process_by_name=_raise_ambiguous)

    exit_code = main(["record", "Music", "-d", "1"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Multiple audio processes match 'Music':" in captured.err
    assert "PID: 111" in captured.err
    assert "PID: 222" in captured.err


def test_record_can_target_process_by_pid(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_tap = object()
    process = AudioProcess(11, 111, "com.example.tone", "Tone", True)
    seen: dict[str, object] = {}

    def _build_tap(
        processes_arg: list[AudioProcess],
        *,
        mute: object = False,
        mono: bool = False,
        visible: bool = False,
    ) -> object:
        seen["processes"] = tuple(processes_arg)
        seen["mute"] = mute
        return fake_tap

    _set_cli_symbols(
        monkeypatch,
        list_audio_processes=lambda: [process],
        build_processes_tap_description=_build_tap,
        RecordingSession=_SuccessfulSession,
    )

    exit_code = main(
        ["record", "--pid", "111", "--mute", "-d", "0.001", "-o", "tone.wav"]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert seen == {"processes": (process,), "mute": cli.TapMuteBehavior.MUTED}
    assert "Recording from: Tone (PID: 111, Audio ID: 11)" in captured.out


def test_record_can_target_process_by_audio_object_id(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_tap = object()
    process = AudioProcess(11, 111, "com.example.tone", "Tone", True)
    seen: dict[str, object] = {}

    def _build_tap(
        processes_arg: list[AudioProcess],
        *,
        mute: object = False,
        mono: bool = False,
        visible: bool = False,
    ) -> object:
        seen["processes"] = tuple(processes_arg)
        seen["mute"] = mute
        return fake_tap

    _set_cli_symbols(
        monkeypatch,
        list_audio_processes=lambda: [process],
        build_processes_tap_description=_build_tap,
        RecordingSession=_SuccessfulSession,
    )

    exit_code = main(
        [
            "record",
            "--audio-id",
            "11",
            "-d",
            "0.001",
            "-o",
            "tone.wav",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert seen == {
        "processes": (process,),
        "mute": cli.TapMuteBehavior.UNMUTED,
    }
    assert "Recording from: Tone (PID: 111, Audio ID: 11)" in captured.out


def test_record_warns_when_capture_contains_only_silence(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    process = AudioProcess(11, 111, "com.example.tone", "Tone", True)

    class _SilentSession(_SuccessfulSession):
        def __init__(self, tap_desc: object, output: str) -> None:
            super().__init__(tap_desc, output)
            self.captured_only_silence = True

    _set_cli_symbols(
        monkeypatch,
        list_audio_processes=lambda: [process],
        build_processes_tap_description=lambda processes_arg, **kwargs: object(),
        RecordingSession=_SilentSession,
    )

    exit_code = main(["record", "--pid", "111", "-d", "0.001", "-o", "tone.wav"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "contained only silence" in captured.err
    assert "Screen & System Audio Recording" in captured.err


def test_record_does_not_warn_when_capture_has_audio(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    process = AudioProcess(11, 111, "com.example.tone", "Tone", True)

    _set_cli_symbols(
        monkeypatch,
        list_audio_processes=lambda: [process],
        build_processes_tap_description=lambda processes_arg, **kwargs: object(),
        RecordingSession=_SuccessfulSession,
    )

    exit_code = main(["record", "--pid", "111", "-d", "0.001", "-o", "tone.wav"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "contained only silence" not in captured.err


@pytest.mark.parametrize(
    "args",
    [
        ["--system", "-e", "Missing"],
        ["--system", "--exclude-pid", "999"],
        ["--system", "--exclude-audio-id", "99"],
        ["--system", "-e", "Music", "-e", "Missing"],
        ["--system", "--exclude-pid", "111", "--exclude-audio-id", "99"],
        ["--device", "Speakers", "-e", "Missing"],
    ],
)
def test_record_refuses_to_capture_without_every_exclusion(
    args: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)

    def unexpected_tap(*args: object, **kwargs: object) -> None:
        pytest.fail("An unresolved exclusion must prevent tap creation")

    _set_cli_symbols(
        monkeypatch,
        find_process_by_name=lambda name: music if name == "Music" else None,
        list_audio_processes=lambda: [music],
        _resolve_device_output_stream=lambda *_: SimpleNamespace(
            device_name="Speakers", stream_index=0
        ),
        build_system_tap_description=unexpected_tap,
        build_device_tap_description=unexpected_tap,
    )

    assert main(["record", *args]) == 1
    captured = capsys.readouterr()
    assert "No audio process found" in captured.err
    assert "Excluding:" not in captured.out


def test_system_record_can_exclude_by_pid_and_audio_object_id(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_tap = object()
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    tone = AudioProcess(12, 222, None, "Unknown", True)
    seen: dict[str, object] = {}

    def _build_system_tap(
        excluded: list[AudioProcess],
        *,
        mono: bool = False,
        visible: bool = False,
    ) -> object:
        seen["excluded"] = tuple(excluded)
        return fake_tap

    _set_cli_symbols(
        monkeypatch,
        list_audio_processes=lambda: [music, tone],
        build_system_tap_description=_build_system_tap,
        RecordingSession=_SuccessfulSession,
    )

    exit_code = main(
        [
            "record",
            "--system",
            "--exclude-pid",
            "111",
            "--exclude-audio-id",
            "11",
            "--exclude-audio-id",
            "12",
            "-d",
            "0.001",
            "-o",
            "mix.wav",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert seen == {"excluded": (music, tone)}
    assert captured.out.count("Excluding:") == 2
    assert "Excluding: Music (PID: 111, Audio ID: 11)" in captured.out
    assert "Excluding: Unknown (PID: 222, Audio ID: 12)" in captured.out


def test_record_combines_process_selectors_into_one_tap(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_tap = object()
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    tone = AudioProcess(12, 222, "com.example.tone", "Tone", True)
    seen: dict[str, object] = {}

    def _build_tap(
        processes_arg: list[AudioProcess],
        *,
        mute: object = False,
        mono: bool = False,
        visible: bool = False,
    ) -> object:
        seen["processes"] = tuple(processes_arg)
        return fake_tap

    _set_cli_symbols(
        monkeypatch,
        find_process_by_name=lambda name: music if name == "Music" else None,
        list_audio_processes=lambda: [music, tone],
        build_processes_tap_description=_build_tap,
        RecordingSession=_SuccessfulSession,
    )

    exit_code = main(
        ["record", "Music", "--pid", "222", "-d", "0.001", "-o", "mix.wav"]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert seen == {"processes": (music, tone)}
    assert "Recording from: Music (PID: 111, Audio ID: 11)" in captured.out
    assert "Recording from: Tone (PID: 222, Audio ID: 12)" in captured.out


def test_record_rejects_process_selectors_with_system(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record", "--system", "--pid", "111"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "choose one target kind" in captured.err


def test_record_rejects_both_mute_modes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record", "Music", "--mute", "--mute-when-tapped"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "--mute and --mute-when-tapped are mutually exclusive" in captured.err


def test_record_rejects_tap_creation_options_with_tap(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record", "--tap", "some-uid", "--mute"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "records an existing tap" in captured.err


def test_record_rejects_mono_with_device(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record", "--device", "Speakers", "--mono"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "--mono cannot be used with --device" in captured.err


def test_record_rejects_no_restore_without_bundle_id(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record", "Music", "--no-restore"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "--no-restore requires --bundle-id" in captured.err


def test_record_rejects_stream_without_device(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record", "Music", "--stream", "0"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "--stream requires --device" in captured.err


def test_record_multitrack_requires_a_target(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record-multitrack"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "APP_NAME, --pid, or --audio-object-id is required" in captured.err


def test_record_multitrack_rejects_both_mute_modes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(
        ["record-multitrack", "Music", "Zoom", "--mute", "--mute-when-tapped"]
    )
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "--mute and --mute-when-tapped are mutually exclusive" in captured.err


def test_record_multitrack_rejects_single_app_without_mic(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    process = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [process],
    )

    exit_code = main(["record-multitrack", "Music"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "needs at least two tracks" in captured.err
    assert "'catap record'" in captured.err


def test_record_multitrack_output_directory_must_not_be_empty(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["record-multitrack", "Music", "Zoom", "--output-dir", ""])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "output path must not be empty" in captured.err
    assert "Traceback" not in captured.err


def test_record_multitrack_reports_unsupported_format_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)

    class _UnsupportedFormatSession:
        track_labels = ("Music", "Zoom")
        output_paths = ("Music.wav", "Zoom.wav")

        def start(self) -> None:
            raise cli.UnsupportedTapFormatError("Unsupported tap channel count: 0")

        def close(self) -> None:
            return None

    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [music, zoom],
        record_multitrack=lambda *args, **kwargs: _UnsupportedFormatSession(),
    )

    exit_code = main(["record-multitrack", "Music", "Zoom"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Error starting recording: Unsupported tap channel count" in captured.err
    assert "Traceback" not in captured.err


def test_record_multitrack_live_failure_wakes_indefinite_wait(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)

    class _FailedSession:
        track_labels = ("Music", "Zoom")
        output_paths = ("Music.wav", "Zoom.wav")

        def start(self) -> None:
            return None

        def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
            del timeout
            return True

        def stop(self) -> None:
            raise RuntimeError("track worker failed")

        def close(self) -> None:
            return None

    _set_cli_symbols(
        monkeypatch,
        _resolve_record_processes=lambda names, pids, audio_ids: [music, zoom],
        record_multitrack=lambda *args, **kwargs: _FailedSession(),
    )

    exit_code = main(["record-multitrack", "Music", "Zoom"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Recording error: track worker failed" in captured.err
    assert "Traceback" not in captured.err


class _FakeSignalModule:
    """Stand-in for ``signal`` that captures handlers instead of installing them."""

    SIGINT = signal.SIGINT

    def __init__(self) -> None:
        self.handlers: list[object] = []

    def signal(self, signum: int, handler: object) -> object:
        assert signum == signal.SIGINT
        self.handlers.append(handler)
        return signal.SIG_DFL

    def interrupt(self) -> None:
        handler = self.handlers[0]
        assert callable(handler)
        # Model an interrupt while Event.wait() or an earlier handler holds
        # the event lock. Acquiring it again would hang the test process.
        with patch.object(
            threading.Event, "set", side_effect=AssertionError("reentrant Event.set")
        ):
            handler(signal.SIGINT, None)


class _NonReentrantStdout:
    """Stdout stub that raises on reentrant writes, like BufferedWriter."""

    def __init__(self, *, interrupt_on: str, interrupt: Callable[[], None]) -> None:
        self.text = ""
        self.reentrant_writes: list[str] = []
        self._interrupt_on = interrupt_on
        self._interrupt: Callable[[], None] | None = interrupt
        self._writing = False

    def write(self, text: str) -> int:
        if self._writing:
            self.reentrant_writes.append(text)
            raise RuntimeError(
                "reentrant call inside <_io.BufferedWriter name='<stdout>'>"
            )
        self._writing = True
        try:
            self.text += text
            if self._interrupt is not None and text.startswith(self._interrupt_on):
                # Deliver Ctrl-C while this write is still in progress.
                interrupt, self._interrupt = self._interrupt, None
                interrupt()
        finally:
            self._writing = False
        return len(text)

    def flush(self) -> None:
        return None


class _InterruptibleSession(_SuccessfulSession):
    track_labels = ("Music", "Zoom")
    output_paths = ("Music.wav", "Zoom.wav")
    track_captured_only_silence = (False, False)

    def __init__(self, on_wait: Callable[[], None] | None = None) -> None:
        super().__init__(object(), "output.wav")
        self.on_wait = on_wait
        self.wait_calls = 0

    def wait_for_capture_failure(self, timeout: float | None = None) -> bool:
        del timeout
        self.wait_calls += 1
        if self.wait_calls > 1:
            raise AssertionError("Ctrl-C did not set the stop event")
        if self.on_wait is not None:
            self.on_wait()
        return False


def _install_interruptible_recording(
    monkeypatch: pytest.MonkeyPatch,
    session: _InterruptibleSession,
    signals: _FakeSignalModule,
) -> None:
    music = AudioProcess(11, 111, "com.apple.Music", "Music", True)
    zoom = AudioProcess(12, 222, "us.zoom.xos", "Zoom", True)
    _set_cli_symbols(
        monkeypatch,
        signal=signals,
        _resolve_record_processes=lambda names, pids, audio_ids: [music, zoom],
        _build_processes_tap=lambda processes, **kwargs: object(),
        RecordingSession=lambda tap_desc, output: session,
        record_multitrack=lambda *args, **kwargs: session,
    )


_RECORDING_COMMANDS = [
    pytest.param(["record", "Music", "Zoom"], id="record"),
    pytest.param(["record-multitrack", "Music", "Zoom"], id="record-multitrack"),
]


@pytest.mark.parametrize("argv", _RECORDING_COMMANDS)
def test_recording_warns_about_sample_time_jumps_after_saving(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    signals = _FakeSignalModule()
    session = _InterruptibleSession(on_wait=signals.interrupt)
    session.sample_time_discontinuities = 2
    _install_interruptible_recording(monkeypatch, session, signals)

    assert main(argv) == 0
    captured = capsys.readouterr()
    assert "Saved" in captured.out
    assert "2 input sample time jumps" in captured.err
    assert "may contain gaps" in captured.err


@pytest.mark.parametrize("argv", _RECORDING_COMMANDS)
def test_ctrl_c_during_startup_closes_without_publishing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    signals = _FakeSignalModule()
    calls: list[str] = []

    class _Session(_InterruptibleSession):
        def start(self) -> None:
            signals.interrupt()

        def _mark_incomplete(self) -> None:
            calls.append("incomplete")

        def stop(self) -> None:
            calls.append("stop")

        def close(self) -> None:
            calls.append("close")

    session = _Session()
    _install_interruptible_recording(monkeypatch, session, signals)

    assert main(argv) == 1
    assert "canceled during startup" in capsys.readouterr().err
    assert calls == ["incomplete", "close"]
    assert session.wait_calls == 0
    assert signals.handlers[-1] == signal.SIG_DFL


@pytest.mark.parametrize("argv", _RECORDING_COMMANDS)
def test_recording_interrupt_handler_only_requests_stop(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
) -> None:
    session = _InterruptibleSession()
    signals = _FakeSignalModule()
    _install_interruptible_recording(monkeypatch, session, signals)
    stdout = _NonReentrantStdout(
        interrupt_on="Recording... (Ctrl-C to stop)",
        interrupt=signals.interrupt,
    )
    monkeypatch.setattr(sys, "stdout", stdout)

    exit_code = main(argv)

    assert exit_code == 0
    assert stdout.reentrant_writes == []
    assert session.wait_calls == 0
    assert stdout.text.count("Stopping recording...") == 1


@pytest.mark.parametrize("argv", _RECORDING_COMMANDS)
def test_recording_prints_stopping_message_once_after_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    signals = _FakeSignalModule()

    def _press_ctrl_c_twice() -> None:
        signals.interrupt()
        signals.interrupt()

    session = _InterruptibleSession(on_wait=_press_ctrl_c_twice)
    _install_interruptible_recording(monkeypatch, session, signals)

    exit_code = main(argv)
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.out.count("Stopping recording...") == 1
    recording = captured.out.index("Recording... (Ctrl-C to stop)\n")
    stopping = captured.out.index("\nStopping recording...\n")
    recorded = captured.out.index("Recorded 0.01 seconds\n")
    assert recording < stopping < recorded
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("argv", _RECORDING_COMMANDS)
@pytest.mark.parametrize("save_fails", [False, True])
def test_pipe_closing_on_ctrl_c_still_stops_and_reports_any_save_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    save_fails: bool,
) -> None:
    calls = []

    class _Session(_InterruptibleSession):
        def stop(self) -> None:
            calls.append("stop")
            if save_fails:
                raise OSError("Audio kept in meeting.wav.tmp.partial")

        def close(self) -> None:
            calls.append("close")

    def broken() -> None:
        raise BrokenPipeError("pipe closed")

    signals = _FakeSignalModule()
    session = _Session(on_wait=signals.interrupt)
    _install_interruptible_recording(monkeypatch, session, signals)
    stdout = _NonReentrantStdout(interrupt_on="\nStopping recording", interrupt=broken)
    monkeypatch.setattr(sys, "stdout", stdout)

    assert main(argv) == 1
    assert calls == ["stop", "close"]
    error = capsys.readouterr().err
    assert ("meeting.wav.tmp.partial" if save_fails else "pipe closed") in error


class _SlowStdout:
    """Stdout stub that sleeps during writes to expose unsynchronized prints."""

    def __init__(self) -> None:
        self.text = ""

    def write(self, text: str) -> int:
        self.text += text
        time.sleep(0.01)
        return len(text)

    def flush(self) -> None:
        return None


def test_watch_rechecks_for_a_pending_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals = _FakeSignalModule()
    closed: list[bool] = []

    class StopQueue(SimpleQueue[None]):
        def get(self, block: bool = True, timeout: float | None = None) -> None:
            if timeout == 0:
                super().get(block=False)
                return
            assert timeout is not None
            assert 0 < timeout <= 0.25
            if self.empty():
                # The OS signal arrived just before get() slept. Python only
                # runs the handler when the empty wait returns.
                signals.interrupt()
                assert not self.empty()
                raise Empty
            super().get(block=False)

    _set_cli_symbols(
        monkeypatch,
        signal=signals,
        SimpleQueue=StopQueue,
        catap_events=SimpleNamespace(
            watch_audio_processes=lambda _: SimpleNamespace(
                close=lambda: closed.append(True)
            )
        ),
    )
    assert main(["watch", "--processes"]) == 0
    assert closed == [True]


def test_watch_serialises_concurrent_event_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals = _FakeSignalModule()
    callbacks: list[Callable[[object], None]] = []

    def _register(callback: Callable[[object], None]) -> SimpleNamespace:
        callbacks.append(callback)
        return SimpleNamespace(close=lambda: None)

    def _register_last_and_fire_all(
        callback: Callable[[object], None],
    ) -> SimpleNamespace:
        watch = _register(callback)
        barrier = threading.Barrier(len(callbacks))

        def _dispatch(fire: Callable[[object], None]) -> None:
            barrier.wait()
            fire(None)

        dispatchers = [
            threading.Thread(target=_dispatch, args=(fire,)) for fire in callbacks
        ]
        for dispatcher in dispatchers:
            dispatcher.start()
        for dispatcher in dispatchers:
            dispatcher.join()
        signals.interrupt()
        return watch

    _set_cli_symbols(
        monkeypatch,
        signal=signals,
        catap_events=SimpleNamespace(
            watch_audio_processes=_register,
            watch_audio_taps=_register,
            watch_audio_devices=_register,
            watch_default_output_device=_register_last_and_fire_all,
        ),
        list_audio_processes=lambda: [],
        list_audio_taps=lambda: [],
        list_audio_devices=lambda: [],
    )
    stdout = _SlowStdout()
    monkeypatch.setattr(sys, "stdout", stdout)

    exit_code = main(["watch"])

    assert exit_code == 0
    event_lines = [line for line in stdout.text.splitlines() if " changed" in line]
    assert len(event_lines) == 4
    assert all(line.count(" changed") == 1 for line in event_lines)


def test_list_taps_reports_when_no_taps_are_visible(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_cli_symbols(monkeypatch, list_audio_taps=lambda: [])

    exit_code = main(["list-taps"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "No visible audio taps." in captured.out
    assert captured.err == ""


@pytest.mark.parametrize(
    ("exclusive", "expected"),
    [(False, "1 bundle ID"), (True, "global -1 bundle ID")],
    ids=["inclusive", "exclusive"],
)
def test_list_taps_reports_bundle_id_targets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exclusive: bool,
    expected: str,
) -> None:
    description = SimpleNamespace(
        bundle_ids=["com.apple.Music"],
        is_exclusive=exclusive,
        processes=[],
        mute_behavior=cli.TapMuteBehavior.UNMUTED,
    )
    tap = SimpleNamespace(
        description=description,
        device_uid=None,
        stream=None,
        name="Music bundle tap",
        uid="tap-uid",
        is_private=False,
    )
    _set_cli_symbols(monkeypatch, list_audio_taps=lambda: [tap])

    exit_code = main(["list-taps"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert expected in captured.out
    assert "0 process(es)" not in captured.out


def test_list_devices_prints_device_and_stream_details(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stream = AudioDeviceStream(
        audio_object_id=71,
        device_uid="BuiltInSpeakerDevice",
        device_name="MacBook Pro Speakers",
        stream_index=0,
        direction="output",
        name="Speaker Stream",
        num_channels=2,
        sample_rate=48_000.0,
        bits_per_channel=32,
        is_float=True,
        format_id=0,
    )
    device = AudioDevice(
        audio_object_id=70,
        uid="BuiltInSpeakerDevice",
        name="MacBook Pro Speakers",
        manufacturer="Apple",
        streams=(stream,),
        is_default_input=False,
        is_default_output=True,
        is_default_system_output=False,
    )
    _set_cli_symbols(monkeypatch, list_audio_devices=lambda: [device])

    exit_code = main(["list-devices"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "MacBook Pro Speakers (default output)" in captured.out
    assert "UID: BuiltInSpeakerDevice" in captured.out
    assert "[output 0] 2ch 48000 Hz float32" in captured.out


def test_record_rejects_bundle_id_with_device(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(
        ["record", "--device", "Speakers", "--bundle-id", "com.apple.Music"]
    )
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "--bundle-id cannot be used with --device" in captured.err
