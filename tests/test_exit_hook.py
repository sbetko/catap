"""Tests for stopping live recorders at interpreter exit.

Most tests run a subprocess (see _exit_hook_child.py) and check the child's
exit status, output, and saved files.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import wave
import weakref
from pathlib import Path

import pytest

import catap._recording_support as support_module
from _fakes import CtrlC

_CHILD_SCRIPT = Path(__file__).with_name("_exit_hook_child.py")
_FRAME_COUNT = 2_000
_CHILD_TIMEOUT_SECONDS = 15.0
# Without exit-time threads, stops run on the main thread with no deadline.
_needs_exit_threads = pytest.mark.skipif(
    (3, 12, 0) <= sys.version_info[:3] <= (3, 12, 2),
    reason="Python 3.12.0-3.12.2 cannot start threads during shutdown",
)


def _run_child(
    kind: str,
    scenario: str,
    output_dir: Path,
    *,
    exit_threads: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the child helper (blocks exit-time threads unless ``exit_threads``)."""
    return subprocess.run(
        [
            sys.executable,
            str(_CHILD_SCRIPT),
            kind,
            scenario,
            str(output_dir),
            str(_FRAME_COUNT),
            *(["threads"] if exit_threads else []),
        ],
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SECONDS,
        check=False,
    )


def _assert_saved(
    result: subprocess.CompletedProcess[str],
    output_dir: Path,
    names: list[str],
    frame_count: int = _FRAME_COUNT,
    tracebacks: int = 0,
) -> None:
    assert result.stderr.count("Traceback") == tracebacks, result.stderr
    assert sorted(path.name for path in output_dir.iterdir()) == names
    for name in names:
        with wave.open(str(output_dir / name), "rb") as wav_file:
            assert wav_file.getnframes() == frame_count


@pytest.mark.parametrize("exit_threads", [False, True])
@pytest.mark.parametrize(
    ("scenario", "returncode"),
    [("end", 0), ("raise", 1)],
)
def test_exit_saves_recording_left_running(
    tmp_path: Path,
    scenario: str,
    returncode: int,
    exit_threads: bool,
) -> None:
    result = _run_child("single", scenario, tmp_path, exit_threads=exit_threads)

    assert result.returncode == returncode, result.stderr
    # The only traceback is the script's own.
    _assert_saved(result, tmp_path, ["recording.wav"], tracebacks=returncode)


def test_close_after_exit_hook_finishes(tmp_path: Path) -> None:
    result = _run_child("single", "late-close", tmp_path, exit_threads=True)

    assert result.returncode == 0, result.stderr
    if sys.version_info[:2] == (3, 11):
        assert "closed during finalization" in result.stdout
    _assert_saved(result, tmp_path, ["recording.wav"])


def test_exit_saves_multitrack_recording_left_running(tmp_path: Path) -> None:
    result = _run_child("multitrack", "end", tmp_path)

    assert result.returncode == 0, result.stderr
    _assert_saved(result, tmp_path, ["track-0.wav", "track-1.wav"])


@pytest.mark.parametrize(
    ("kind", "names"),
    [
        ("single", ["recording.wav"]),
        ("multitrack", ["track-0.wav", "track-1.wav"]),
    ],
)
def test_exit_saves_a_recording_whose_recorder_the_script_dropped(
    tmp_path: Path, kind: str, names: list[str]
) -> None:
    result = _run_child(kind, "dropped", tmp_path)

    assert result.returncode == 0, result.stderr
    _assert_saved(result, tmp_path, names)


@pytest.mark.parametrize(("kind", "tracks"), [("single", 1), ("multitrack", 2)])
def test_exit_finds_a_dropped_recorder_even_if_its_drain_failed(
    tmp_path: Path, kind: str, tracks: int
) -> None:
    result = _run_child(kind, "failed-drain", tmp_path)

    assert result.returncode == 0, result.stderr
    assert "non-finite input sample time" in result.stderr
    kept = list(tmp_path.iterdir())
    assert len(kept) == tracks
    for path in kept:
        assert path.suffix == ".partial"
        assert str(path) in result.stderr
        with wave.open(str(path), "rb") as wav_file:
            assert wav_file.getnframes() == _FRAME_COUNT


def test_exit_saves_two_recordings_left_running(tmp_path: Path) -> None:
    result = _run_child("pair", "end", tmp_path)

    assert result.returncode == 0, result.stderr
    _assert_saved(result, tmp_path, ["recording-0.wav", "recording-1.wav"])


@_needs_exit_threads
def test_ctrl_c_during_exit_waits_for_stop(tmp_path: Path) -> None:
    result = _run_child("multitrack", "interrupt", tmp_path, exit_threads=True)

    assert result.returncode == 0, result.stderr
    assert "KeyboardInterrupt" in result.stderr
    _assert_saved(result, tmp_path, ["track-0.wav", "track-1.wav"], tracebacks=1)


def test_ctrl_c_without_exit_threads_still_saves_other_recordings(
    tmp_path: Path,
) -> None:
    result = _run_child("pair", "interrupt", tmp_path)

    assert result.returncode == 0, result.stderr
    assert "KeyboardInterrupt" in result.stderr
    kept, saved = sorted(tmp_path.iterdir())
    assert kept.suffix == ".partial"
    assert saved.name == "recording-1.wav"
    for path in (kept, saved):
        with wave.open(str(path), "rb") as wav_file:
            assert wav_file.getnframes() == _FRAME_COUNT


@pytest.mark.parametrize("scenario", ["fail", "abandoned"])
@pytest.mark.parametrize("exit_threads", [False, True])
def test_exit_reports_a_stop_that_fails(
    tmp_path: Path, scenario: str, exit_threads: bool
) -> None:
    result = _run_child("single", scenario, tmp_path, exit_threads=exit_threads)

    assert result.returncode == 0, result.stderr
    assert "Tap 123 stream format changed during capture" in result.stderr
    (kept_path,) = tmp_path.iterdir()
    assert kept_path.suffix == ".partial"
    assert f"The recorded audio was kept in {kept_path}\n" in result.stderr
    with wave.open(str(kept_path), "rb") as wav_file:
        assert wav_file.getnframes() == _FRAME_COUNT


def test_exit_waits_for_stop_running_on_another_thread(tmp_path: Path) -> None:
    result = _run_child("single", "stopping", tmp_path)

    assert result.returncode == 0, result.stderr
    _assert_saved(result, tmp_path, ["recording.wav"])


@_needs_exit_threads
def test_exit_waits_for_start_running_on_another_thread(tmp_path: Path) -> None:
    result = _run_child("single", "starting", tmp_path, exit_threads=True)

    assert result.returncode == 0, result.stderr
    _assert_saved(result, tmp_path, ["recording.wav"], frame_count=0)


def test_exit_refuses_a_recording_started_during_exit(tmp_path: Path) -> None:
    result = _run_child("single", "late-start", tmp_path, exit_threads=True)

    assert result.returncode == 0, result.stderr
    assert "late start refused" in result.stderr
    _assert_saved(result, tmp_path, ["recording.wav"])


def test_forked_child_leaves_the_recording_to_its_parent(tmp_path: Path) -> None:
    result = _run_child("single", "fork", tmp_path)

    assert result.returncode == 0, result.stderr
    assert "still stopping at exit" not in result.stderr
    _assert_saved(result, tmp_path, ["recording.wav"])


@_needs_exit_threads
def test_exit_gives_up_on_stop_blocked_by_callback(tmp_path: Path) -> None:
    result = _run_child("single", "hang", tmp_path, exit_threads=True)

    assert result.returncode >= 0, result.stderr
    assert (
        "1 recording was still stopping at exit and may not have been saved. "
        "Look for a .partial file beside the output path."
    ) in result.stderr
    (partial_path,) = tmp_path.iterdir()
    assert partial_path.suffix == ".partial"


@_needs_exit_threads
def test_exit_saves_other_recordings_when_one_callback_never_returns(
    tmp_path: Path,
) -> None:
    result = _run_child("pair", "hang", tmp_path, exit_threads=True)

    assert "1 recording was still stopping at exit" in result.stderr
    assert not (tmp_path / "recording-0.wav").exists()
    with wave.open(str(tmp_path / "recording-1.wav"), "rb") as wav_file:
        assert wav_file.getnframes() == _FRAME_COUNT


class _IdleRecorder:
    """Stand-in for a recorder that start() has not claimed yet."""

    def __init__(self) -> None:
        self._lifecycle_state = "idle"
        self.needs_cleanup = False
        self.stop_calls = 0

    def _stop_at_exit(self) -> None:
        self.stop_calls += 1
        self._lifecycle_state = "idle"


def test_exit_hook_skips_a_helper_thread_that_never_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(support_module, "_exit_stop_begun", False)
    monkeypatch.setattr(support_module, "_EXIT_STOP_RECORDERS", weakref.WeakSet())
    # Ctrl-C during Thread.start() can leave an unstarted thread in
    # threading.enumerate().
    helper = threading.Thread(name=support_module._HELPER_THREAD_NAME)
    monkeypatch.setattr(threading, "enumerate", lambda: [helper])

    support_module._stop_live_recorders_at_exit()


def test_interrupt_while_checking_for_live_recorders_still_stops_them(
    monkeypatch: pytest.MonkeyPatch, ctrl_c: CtrlC
) -> None:
    recorder = _IdleRecorder()
    recorder._lifecycle_state = "recording"
    monkeypatch.setattr(support_module, "_exit_stop_begun", False)
    monkeypatch.setattr(
        support_module, "_EXIT_STOP_RECORDERS", weakref.WeakSet([recorder])
    )

    def check(candidate: _IdleRecorder) -> bool:
        assert candidate is recorder
        assert threading.current_thread() is not threading.main_thread()
        ctrl_c.send()
        return True

    monkeypatch.setattr(support_module, "_is_live", check)
    with pytest.raises(KeyboardInterrupt):
        support_module._stop_live_recorders_at_exit()
    assert recorder.stop_calls == 1


def test_exit_hook_waits_for_a_start_that_is_claiming_its_recorder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(support_module, "_exit_stop_begun", False)
    monkeypatch.setattr(
        support_module,
        "_EXIT_STOP_RECORDERS",
        weakref.WeakSet(),
    )
    recorder = _IdleRecorder()
    hook = threading.Thread(target=support_module._stop_live_recorders_at_exit)

    with support_module._exit_stop_registered(recorder):
        hook.start()
        # If the exit hook doesn't wait for this block, it checks live
        # recorders during this pause, sees this one as idle, and skips it.
        hook.join(0.1)
        recorder._lifecycle_state = "starting"
    hook.join(10.0)

    assert not hook.is_alive()
    assert recorder.stop_calls == 1
