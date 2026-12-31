"""Native Core Audio dylib smoke tests."""

from __future__ import annotations

import ctypes
import resource
import shutil
import subprocess
import sys
import tarfile
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

import pytest

from _coreaudio_structs import (
    AudioBuffer as CoreAudioBuffer,
    AudioTimeStamp,
    kAudioTimeStampSampleTimeValid,
)
from catap._capture_support import _NATIVE_SLOT_FRAME_CAPACITY
from catap._native_coreaudio import (
    CATAP_STATUS_OK,
    NativeCoreAudioError,
    NativeCoreAudioLibrary,
    NativeCoreAudioRecorder,
    NativeCoreAudioUnavailable,
    load_native_coreaudio,
)

_FAULT_SLOTS = 256
_NATIVE = Path(__file__).resolve().parents[1] / "native" / "catap_coreaudio"


@pytest.fixture(scope="session")
def native_library_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    output = tmp_path_factory.mktemp("native-coreaudio") / "libcatap_coreaudio.dylib"
    subprocess.run(
        [
            sys.executable,
            "scripts/build_native_coreaudio.py",
            "--output",
            str(output),
        ],
        check=True,
    )
    return output


@pytest.fixture(scope="session")
def native_library(native_library_path: Path) -> NativeCoreAudioLibrary:
    return load_native_coreaudio(native_library_path)


def _audio_buffer_list_pointer(
    *buffers: tuple[bytes, int],
) -> tuple[ctypes.c_void_p, list[object]]:
    class _TestAudioBufferList(ctypes.Structure):
        _fields_ = [
            ("mNumberBuffers", ctypes.c_uint32),
            ("mBuffers", CoreAudioBuffer * len(buffers)),
        ]

    buffer_list = _TestAudioBufferList()
    buffer_list.mNumberBuffers = len(buffers)
    keepalive: list[object] = [buffer_list]

    for index, (data, channels) in enumerate(buffers):
        data_buffer = (ctypes.c_char * len(data)).from_buffer_copy(data)
        keepalive.append(data_buffer)
        buffer_list.mBuffers[index].mNumberChannels = channels
        buffer_list.mBuffers[index].mDataByteSize = len(data)
        buffer_list.mBuffers[index].mData = ctypes.cast(data_buffer, ctypes.c_void_p)

    return (
        ctypes.cast(ctypes.pointer(buffer_list), ctypes.c_void_p),
        keepalive,
    )


def _timestamp_pointer(sample_time: float) -> tuple[ctypes.c_void_p, AudioTimeStamp]:
    timestamp = AudioTimeStamp()
    timestamp.mSampleTime = sample_time
    timestamp.mFlags = kAudioTimeStampSampleTimeValid
    return ctypes.cast(ctypes.pointer(timestamp), ctypes.c_void_p), timestamp


def _call_io_proc(
    library: NativeCoreAudioLibrary,
    recorder: NativeCoreAudioRecorder,
    input_data: ctypes.c_void_p,
    input_time: ctypes.c_void_p | None = None,
) -> int:
    return int(
        library.cdll.catap_recorder_io_proc(
            0,
            None,
            input_data,
            input_time,
            None,
            None,
            recorder.handle,
        )
    )


def test_loads_native_library(native_library_path: Path) -> None:
    library = load_native_coreaudio(native_library_path)

    assert library.abi_version() == 4
    assert library.status_name(CATAP_STATUS_OK) == "OK"


def test_old_library_reports_its_version_before_binding_new_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class OldLibrary:
        catap_abi_version = staticmethod(lambda: 3)

    monkeypatch.setattr(ctypes, "CDLL", lambda _: OldLibrary())
    with pytest.raises(NativeCoreAudioUnavailable, match="version 3; expected 4"):
        NativeCoreAudioLibrary("old-library.dylib")


def test_native_reader_semaphore_handoffs(tmp_path: Path) -> None:
    program = tmp_path / "reader_wait"
    subprocess.run(
        [
            "cc",
            "-std=c11",
            "-fsanitize=thread",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-I",
            str(_NATIVE / "include"),
            str(Path(__file__).with_name("native_reader_wait.c")),
            "-framework",
            "CoreAudio",
            "-o",
            str(program),
        ],
        check=True,
    )
    subprocess.run([program], check=True, timeout=5)


def _count_page_faults(library_path: Path, frame_count: int, channels: int) -> int:
    """Fill a new ring via the IOProc and return the page fault count."""
    library = load_native_coreaudio(library_path)
    data = bytes(4 * channels * frame_count)
    input_data, _keepalive = _audio_buffer_list_pointer((data, channels))
    with NativeCoreAudioRecorder(
        slot_count=_FAULT_SLOTS,
        slot_capacity=4 * channels * _NATIVE_SLOT_FRAME_CAPACITY,
        expected_channel_count=[channels],
        bytes_per_frame=[4 * channels],
        library=library,
    ) as recorder:
        before = resource.getrusage(resource.RUSAGE_SELF)
        for _ in range(_FAULT_SLOTS):
            assert _call_io_proc(library, recorder, input_data) == 0
        after = resource.getrusage(resource.RUSAGE_SELF)
        assert recorder.stats().captured_chunks == _FAULT_SLOTS
    return after.ru_minflt + after.ru_majflt - before.ru_minflt - before.ru_majflt


@pytest.mark.parametrize(("frame_count", "channels"), [(512, 2), (2048, 2), (512, 18)])
def test_io_proc_takes_no_page_fault_on_a_new_ring(
    native_library_path: Path, frame_count: int, channels: int
) -> None:
    # In a new process, because a ring that reuses the memory of an earlier one
    # takes no page faults either way.
    with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as executor:
        faults = executor.submit(
            _count_page_faults, native_library_path, frame_count, channels
        ).result(timeout=60)

    # Python itself can take a few. A ring that has not been written to takes
    # at least one per slot.
    assert faults < _FAULT_SLOTS // 4


def test_only_the_mach_signal_is_exempt_from_clang_checks() -> None:
    source = (_NATIVE / "src" / "catap_coreaudio.c").read_text()
    # Also guard the scope on builders too old to run the negative probes.
    _, exempt = source.split('#pragma clang diagnostic ignored "-Wfunction-effects"')
    body, end, _ = exempt.partition("#pragma clang diagnostic pop")
    assert end
    assert [
        line.strip() for line in body.splitlines() if line and not line.startswith("#")
    ] == ["const kern_return_t result = semaphore_signal(recorder->ready);"]


@pytest.mark.parametrize(
    ("statement", "offender"),
    [
        ("free(malloc(4));", "malloc"),
        ("pthread_mutex_lock(&lock);", "pthread_mutex_lock"),
        ("callback();", "callback"),
        ("semaphore_signal(MACH_PORT_NULL);", "semaphore_signal"),
    ],
    ids=["allocates", "locks", "calls-back", "unguarded-signal"],
)
def test_io_proc_that_could_block_does_not_compile(
    tmp_path: Path, statement: str, offender: str
) -> None:
    source = (_NATIVE / "src" / "catap_coreaudio.c").read_text()
    broken = tmp_path / "catap_coreaudio.c"

    def compile_with(added: str) -> subprocess.CompletedProcess[str]:
        # The IOProc calls this function for each buffer.
        head, name, body = source.partition("static void catap_audio_ring_fill_slot(")
        parameters, brace, rest = body.partition(") {\n")
        assert name
        assert brace
        broken.write_text(
            "#include <pthread.h>\n"
            "extern pthread_mutex_t lock;\n"
            "extern void (*callback)(void);\n"
            f"{head}{name}{parameters}{brace}{added}\n{rest}"
        )
        return subprocess.run(
            [
                "cc",
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-fsyntax-only",
                "-I",
                str(_NATIVE / "include"),
                str(broken),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    unchanged = compile_with("")
    assert unchanged.returncode == 0, unchanged.stderr
    # Clang 19 accepts the attribute without checking the function.
    probe = subprocess.run(
        ["cc", "-Werror=function-effects", "-fsyntax-only", "-xc", "-"],
        input=(
            "void f(void);\n"
            "void g(void) __attribute__((nonblocking));\n"
            "void g(void) __attribute__((nonblocking)) { f(); }\n"
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    if "-Wfunction-effects" not in probe.stderr:
        pytest.skip("this compiler does not check nonblocking functions")

    result = compile_with(statement)

    assert result.returncode != 0
    assert "-Wfunction-effects" in result.stderr
    assert offender in result.stderr


def test_editable_build_generates_bundled_native_library(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    editable_project = tmp_path / "editable-project"
    editable_project.mkdir()

    for filename in (
        "CHANGELOG.md",
        "LICENSE",
        "MANIFEST.in",
        "README.md",
        "pyproject.toml",
        "setup.py",
    ):
        shutil.copy2(project_root / filename, editable_project / filename)
    for directory in ("native", "scripts", "src"):
        shutil.copytree(
            project_root / directory,
            editable_project / directory,
            ignore=shutil.ignore_patterns("*.dylib", "*.egg-info", "__pycache__"),
        )

    bundled_library = (
        editable_project / "src" / "catap" / "native" / "libcatap_coreaudio.dylib"
    )
    assert not bundled_library.exists()

    build = subprocess.run(
        [
            sys.executable,
            "-c",
            "from setuptools.build_meta import build_editable; "
            "build_editable('wheelhouse')",
        ],
        cwd=editable_project,
        capture_output=True,
        text=True,
        check=False,
    )

    assert build.returncode == 0, build.stdout + build.stderr
    assert bundled_library.is_file()
    assert load_native_coreaudio(bundled_library).abi_version() == 4


def test_sdist_excludes_editable_native_build_output(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    source_project = tmp_path / "source-project"
    source_project.mkdir()

    for filename in (
        "CHANGELOG.md",
        "LICENSE",
        "MANIFEST.in",
        "README.md",
        "pyproject.toml",
        "setup.py",
    ):
        shutil.copy2(project_root / filename, source_project / filename)
    for directory in ("docs", "examples", "native", "scripts", "src"):
        shutil.copytree(
            project_root / directory,
            source_project / directory,
            ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"),
        )

    generated_library = (
        source_project / "src" / "catap" / "native" / "libcatap_coreaudio.dylib"
    )
    generated_library.parent.mkdir(parents=True, exist_ok=True)
    generated_library.write_bytes(b"editable build output")

    build = subprocess.run(
        [
            sys.executable,
            "-c",
            "from setuptools.build_meta import build_sdist; build_sdist('dist')",
        ],
        cwd=source_project,
        capture_output=True,
        text=True,
        check=False,
    )

    assert build.returncode == 0, build.stdout + build.stderr
    sdist = next((source_project / "dist").glob("catap-*.tar.gz"))
    with tarfile.open(sdist, "r:gz") as archive:
        members = archive.getnames()
    assert not any(member.endswith(".dylib") for member in members)
    assert any(member.endswith("catap_coreaudio.c") for member in members)
    assert any(member.endswith("catap_coreaudio.h") for member in members)
    assert any(member.endswith("/examples/stream_pcm.py") for member in members)
    for guide in (project_root / "docs").glob("*.md"):
        assert any(member.endswith(f"/docs/{guide.name}") for member in members)


def test_finalization_leaves_native_state_for_the_os(
    monkeypatch: pytest.MonkeyPatch, native_library: NativeCoreAudioLibrary
) -> None:
    # If shutdown interrupts the exit hook, the IOProc can still have the
    # pointer. Only explicit close following a safe detach may release it.
    with NativeCoreAudioRecorder(
        slot_count=2,
        slot_capacity=32,
        expected_channel_count=[2],
        bytes_per_frame=[4],
        library=native_library,
    ) as recorder:
        monkeypatch.setattr("catap._native_coreaudio.is_finalizing", lambda: True)
        recorder.__del__()
        assert recorder.handle.value is not None
    assert recorder.handle.value is None


def test_destroy_error_consumes_the_handle_once(
    monkeypatch: pytest.MonkeyPatch, native_library: NativeCoreAudioLibrary
) -> None:
    destroy = native_library.cdll.catap_recorder_destroy
    recorder = NativeCoreAudioRecorder(
        slot_count=2,
        slot_capacity=32,
        expected_channel_count=[2],
        bytes_per_frame=[4],
        library=native_library,
    )

    def fail_cleanup(handle: ctypes.c_void_p) -> int:
        assert destroy(handle) == CATAP_STATUS_OK
        return -6  # CATAP_STATUS_SEMAPHORE_DESTROY_FAILED

    monkeypatch.setattr(native_library.cdll, "catap_recorder_destroy", fail_cleanup)
    with pytest.raises(NativeCoreAudioError, match="SEMAPHORE_DESTROY_FAILED"):
        recorder.close()
    assert recorder.handle.value is None
    recorder.close()


def test_abandoned_recorder_handle_is_not_destroyed() -> None:
    destroyed_handles: list[int] = []

    class _FakeCdll:
        @staticmethod
        def catap_recorder_destroy(handle: ctypes.c_void_p) -> None:
            assert handle.value is not None
            destroyed_handles.append(handle.value)

    class _FakeLibrary:
        cdll = _FakeCdll()

    recorder = NativeCoreAudioRecorder.__new__(NativeCoreAudioRecorder)
    recorder._library = _FakeLibrary()  # ty: ignore[invalid-assignment]
    recorder._handle = ctypes.c_void_p(123)

    recorder.abandon()
    recorder.close()

    assert recorder.handle.value is None
    assert destroyed_handles == []


def test_env_path_can_select_native_library(
    monkeypatch: pytest.MonkeyPatch,
    native_library_path: Path,
) -> None:
    monkeypatch.setenv("CATAP_NATIVE_COREAUDIO_PATH", str(native_library_path))

    library = load_native_coreaudio()

    assert library.path == native_library_path


def test_native_recorder_accepts_per_buffer_layout_sequences(
    native_library: NativeCoreAudioLibrary,
) -> None:
    with NativeCoreAudioRecorder(
        slot_count=2,
        slot_capacity=32,
        expected_channel_count=[2, 1],
        bytes_per_frame=[8, 4],
        library=native_library,
    ) as recorder:
        assert recorder.handle.value is not None
        assert recorder.io_proc_pointer.value is not None


def test_native_recorder_rejects_mismatched_layout_sequences(
    native_library: NativeCoreAudioLibrary,
) -> None:
    with pytest.raises(ValueError, match="must describe the same buffers"):
        NativeCoreAudioRecorder(
            slot_count=2,
            slot_capacity=32,
            expected_channel_count=[2, 1],
            bytes_per_frame=[8],
            library=native_library,
        )


def test_native_recorder_rejects_too_many_buffers(
    native_library: NativeCoreAudioLibrary,
) -> None:
    with pytest.raises(ValueError, match="1 to 16 buffers, got 17"):
        NativeCoreAudioRecorder(
            slot_count=2,
            slot_capacity=32,
            expected_channel_count=[2] * 17,
            bytes_per_frame=[8] * 17,
            library=native_library,
        )


def test_native_recorder_io_proc_copies_core_audio_buffer(
    native_library: NativeCoreAudioLibrary,
) -> None:
    with NativeCoreAudioRecorder(
        slot_count=2,
        slot_capacity=16,
        expected_channel_count=[2],
        bytes_per_frame=[4],
        library=native_library,
    ) as recorder:
        input_data, keepalive = _audio_buffer_list_pointer((b"abcdefgh", 2))
        input_time, timestamp = _timestamp_pointer(321.5)

        assert recorder.io_proc_pointer.value is not None
        assert _call_io_proc(native_library, recorder, input_data, input_time) == 0

        chunk = recorder.read()
        assert chunk is not None
        assert chunk.data == b"abcdefgh"
        assert chunk.frame_count == 2
        assert chunk.input_sample_time == 321.5
        assert not recorder.capture_failed
        stats = recorder.stats()
        assert stats.captured_chunks == 1
        assert stats.captured_frames == 2
        assert stats.callback_failures == 0
        assert keepalive
        assert timestamp.mFlags == kAudioTimeStampSampleTimeValid


def test_native_recorder_io_proc_records_layout_failures(
    native_library: NativeCoreAudioLibrary,
) -> None:
    with NativeCoreAudioRecorder(
        slot_count=2,
        slot_capacity=16,
        expected_channel_count=[2],
        bytes_per_frame=[4],
        library=native_library,
    ) as recorder:
        input_data, keepalive = _audio_buffer_list_pointer((b"abcd", 1))

        assert _call_io_proc(native_library, recorder, input_data) == 0
        assert recorder.read() is None
        assert recorder.capture_failed
        stats = recorder.stats()
        assert stats.callback_failures == 1
        assert stats.last_error_name == "UNSUPPORTED_AUDIO_LAYOUT"
        # Native error statuses are negative, so this fails if the field is
        # read as unsigned.
        assert stats.last_error_status == -3
        assert keepalive


def test_native_recorder_io_proc_publishes_equal_frame_multibuffer_group(
    native_library: NativeCoreAudioLibrary,
) -> None:
    with NativeCoreAudioRecorder(
        slot_count=4,
        slot_capacity=16,
        expected_channel_count=[2, 1],
        bytes_per_frame=[4, 2],
        library=native_library,
    ) as recorder:
        # Include leading, interior and trailing zero bytes. Each chunk
        # must own its bytes even after the next read reuses the buffer.
        first = b"\0bcd\0fg\0"
        second = b"i\0k\0"
        input_data, keepalive = _audio_buffer_list_pointer((first, 2), (second, 1))

        assert _call_io_proc(native_library, recorder, input_data) == 0
        chunks = [recorder.read(), recorder.read()]
        assert [chunk.data for chunk in chunks if chunk is not None] == [first, second]
        assert all(chunk and isinstance(chunk.data, bytes) for chunk in chunks)
        assert [chunk.buffer_index for chunk in chunks if chunk is not None] == [
            0,
            1,
        ]
        assert [chunk.frame_count for chunk in chunks if chunk is not None] == [
            2,
            2,
        ]
        assert recorder.read() is None
        stats = recorder.stats()
        assert stats.captured_chunks == 2
        assert stats.captured_frames == 4
        assert stats.callback_failures == 0
        assert keepalive


@pytest.mark.parametrize(
    ("first_data", "second_data"),
    [
        (b"abcdefgh", b"ijkl"),
        (b"abcdefgh", b""),
        (b"", b"ijklmnop"),
    ],
)
def test_native_recorder_io_proc_rejects_unequal_frame_multibuffer_group(
    native_library: NativeCoreAudioLibrary,
    first_data: bytes,
    second_data: bytes,
) -> None:
    with NativeCoreAudioRecorder(
        slot_count=4,
        slot_capacity=16,
        expected_channel_count=[2, 1],
        bytes_per_frame=[4, 4],
        library=native_library,
    ) as recorder:
        input_data, keepalive = _audio_buffer_list_pointer(
            (first_data, 2),
            (second_data, 1),
        )

        assert _call_io_proc(native_library, recorder, input_data) == 0
        assert recorder.read() is None
        stats = recorder.stats()
        assert stats.captured_chunks == 0
        assert stats.captured_frames == 0
        assert stats.callback_failures == 1
        assert stats.last_error_name == "INVALID_AUDIO_BUFFER"
        assert keepalive


def test_native_recorder_io_proc_ignores_entirely_empty_multibuffer_group(
    native_library: NativeCoreAudioLibrary,
) -> None:
    with NativeCoreAudioRecorder(
        slot_count=4,
        slot_capacity=16,
        expected_channel_count=[2, 1],
        bytes_per_frame=[4, 4],
        library=native_library,
    ) as recorder:
        input_data, keepalive = _audio_buffer_list_pointer(
            (b"", 99),
            (b"", 0),
        )

        assert _call_io_proc(native_library, recorder, input_data) == 0
        assert recorder.read() is None
        stats = recorder.stats()
        assert stats.captured_chunks == 0
        assert stats.callback_failures == 0
        assert keepalive


def test_native_recorder_io_proc_counts_a_buffer_larger_than_a_slot(
    native_library: NativeCoreAudioLibrary,
) -> None:
    with NativeCoreAudioRecorder(
        slot_count=2,
        slot_capacity=4,
        expected_channel_count=[2],
        bytes_per_frame=[4],
        library=native_library,
    ) as recorder:
        input_data, keepalive = _audio_buffer_list_pointer((b"abcdefgh", 2))

        assert _call_io_proc(native_library, recorder, input_data) == 0
        assert recorder.read() is None
        assert recorder.capture_failed
        stats = recorder.stats()
        assert stats.callback_failures == 0
        assert stats.ring.oversized_chunks == 1
        assert stats.ring.dropped_chunks == 1
        assert stats.ring.dropped_frames == 2
        assert keepalive


def test_native_recorder_io_proc_drops_when_ring_is_full(
    native_library: NativeCoreAudioLibrary,
) -> None:
    with NativeCoreAudioRecorder(
        slot_count=1,
        slot_capacity=16,
        expected_channel_count=[2],
        bytes_per_frame=[4],
        library=native_library,
    ) as recorder:
        first_input_data, first_keepalive = _audio_buffer_list_pointer((b"abcd", 2))
        second_input_data, second_keepalive = _audio_buffer_list_pointer((b"efgh", 2))

        assert _call_io_proc(native_library, recorder, first_input_data) == 0
        assert _call_io_proc(native_library, recorder, second_input_data) == 0
        stats = recorder.stats()
        assert stats.captured_chunks == 1
        assert stats.captured_frames == 1
        assert stats.callback_failures == 0
        assert stats.ring.queued_chunks == 1
        assert stats.ring.dropped_chunks == 1
        assert stats.ring.dropped_frames == 1
        chunk = recorder.read()
        assert chunk is not None
        assert chunk.data == b"abcd"
        assert recorder.capture_failed
        assert first_keepalive
        assert second_keepalive
