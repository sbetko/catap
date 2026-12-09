"""Opt-in Ctrl-C stress test on real captures.

Each case runs in a subprocess (see _interrupt_stress_child.py), so a stray
KeyboardInterrupt cannot end the pytest session, and taps and aggregate
devices that a failed trial leaks are destroyed when the child exits.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

RUN_INTERRUPT_STRESS = os.getenv("CATAP_RUN_INTERRUPT_STRESS") == "1"
# Trials per case. The default keeps each case under pytest's 30-second
# faulthandler_timeout from pyproject.toml.
TRIALS = int(os.getenv("CATAP_INTERRUPT_STRESS_TRIALS", "80"))
# Set to True when stop() and close() publish the recording before raising
# KeyboardInterrupt and an interrupted start() is undone. While False, those
# outcomes are printed but not asserted.
ENFORCE_CTRL_C_GUARANTEES = False

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(platform.system() != "Darwin", reason="macOS-only"),
]

_CHILD_SCRIPT = Path(__file__).with_name("_interrupt_stress_child.py")
# A trial takes about 0.1 seconds; the limit only has to turn a hang into a
# failure.
_CHILD_TIMEOUT_SECONDS = 60.0 + 2.0 * TRIALS
# Fewer landed trials than this make the printed counts too coarse to compare
# between runs.
_MIN_LANDED = 10

_Trial = dict[str, Any]


def _published(trial: _Trial) -> bool:
    return set(trial["outputs"]) == {"new"}


# Postconditions that must hold after recovery in every landed trial.
_MUST_HOLD: dict[str, Callable[[_Trial], bool]] = {
    "needs_cleanup is false": lambda trial: not trial["needs_cleanup"],
    "not recording": lambda trial: not trial["recording"],
    "no threads left": lambda trial: not trial["threads"],
    "no taps or devices left": lambda trial: not trial["leaked_objects"],
    "every destination published or untouched": lambda trial: (
        _published(trial) or set(trial["outputs"]) == {"earlier"}
    ),
}
_GUARANTEES: dict[str, tuple[str, Callable[[_Trial], bool]]] = {
    "stop": ("recording published", _published),
    "start": (
        "start undone",
        lambda trial: (
            not trial["recording_after_call"] and "new" not in trial["outputs"]
        ),
    ),
}


def _summary(case: str, window: float, trials: list[_Trial]) -> str:
    """Format an aligned summary line of counts over the landed trials.

    ``published`` counts trials that replaced every destination, ``recording``
    trials still recording right after the interrupted call, ``close()``
    trials that needed ``close()`` to finish cleanup, and ``staging`` trials
    that left hidden files next to the destination.
    """
    landed = [trial for trial in trials if trial["landed"]]

    def count(holds: Callable[[_Trial], bool]) -> str:
        return f"{sum(map(holds, landed)):>3}/{len(landed):<3}"

    other = {name for trial in landed for name in trial["raised"]}
    other.discard("KeyboardInterrupt")
    return (
        f"{case:<19} window {window * 1000:5.1f} ms"
        f"  landed {len(landed):>4}/{len(trials):<4}"
        f"  published {count(_published)}"
        f"  recording {count(lambda trial: trial['recording_after_call'])}"
        f"  close() {count(lambda trial: trial['close_calls'] > 0)}"
        f"  staging {count(lambda trial: bool(trial['staging']))}"
        f"  other exceptions {', '.join(sorted(other)) or '-'}"
    )


@pytest.mark.parametrize("call", ["start", "stop"])
@pytest.mark.parametrize("kind", ["single", "multitrack"])
def test_ctrl_c_inside_call(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    call: str,
) -> None:
    if not RUN_INTERRUPT_STRESS:
        pytest.skip("set CATAP_RUN_INTERRUPT_STRESS=1 to run the Ctrl-C stress test")

    result = subprocess.run(
        [sys.executable, str(_CHILD_SCRIPT), kind, call, str(TRIALS), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    trials = report["trials"]
    landed = [trial for trial in trials if trial["landed"]]
    # Shown even when the test passes, so runs before and after a change can
    # be compared.
    with capsys.disabled():
        print(f"\n{_summary(f'{kind} {call}()', report['window'], trials)}")

    assert len(landed) >= _MIN_LANDED, (
        f"only {len(landed)} of {len(trials)} signals landed inside {call}()"
    )
    checks = list(_MUST_HOLD.items())
    if ENFORCE_CTRL_C_GUARANTEES:
        checks.append(_GUARANTEES[call])
    failures: list[str] = []
    for name, holds in checks:
        broken = [trial for trial in landed if not holds(trial)]
        if broken:
            failures.append(
                f"{name} failed in {len(broken)} of {len(landed)} landed trials; "
                f"first: {broken[0]}"
            )
    assert not failures, "\n".join(failures)
