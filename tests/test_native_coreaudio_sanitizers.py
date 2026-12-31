"""Native ring and recorder checks built with Clang sanitizers."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

_NATIVE = Path(__file__).resolve().parents[1] / "native" / "catap_coreaudio"


@pytest.mark.parametrize("sanitizers", ["thread", "address,undefined"])
def test_native_harness_passes_under_sanitizers(
    tmp_path: Path, sanitizers: str
) -> None:
    program = tmp_path / "native_coreaudio_harness"
    subprocess.run(
        [
            "cc",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-O1",
            "-g",
            f"-fsanitize={sanitizers}",
            # Without this, UBSan prints its report and the program exits 0.
            "-fno-sanitize-recover=all",
            "-I",
            str(_NATIVE / "include"),
            str(_NATIVE / "src" / "catap_coreaudio.c"),
            str(Path(__file__).with_name("native_coreaudio_harness.c")),
            "-framework",
            "CoreAudio",
            "-o",
            str(program),
        ],
        check=True,
    )

    # Nothing else ends a hung harness: pytest's faulthandler_timeout only
    # prints tracebacks.
    result = subprocess.run(
        [program], capture_output=True, text=True, timeout=20, check=False
    )

    assert result.returncode == 0, result.stdout + result.stderr
