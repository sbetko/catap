"""Interrupt a helper's thread registration at a controlled boundary."""

import signal
import sys
import threading
import time

from catap._shield import _LifecycleShield

registry = threading._active_limbo_lock  # ty: ignore[missing-attribute]
main = threading.get_ident()
signal.signal(signal.SIGINT, signal.default_int_handler)
window = sys.argv[1]


class InterruptRegistration:
    """Send one Ctrl-C on entry or just after adding the unstarted thread."""

    armed = True

    def interrupt(self, stage: str) -> None:
        if self.armed and stage == window:
            self.armed = False
            signal.pthread_kill(main, signal.SIGINT)

    def __enter__(self) -> None:
        registry.acquire()
        self.interrupt("acquired")  # CPython 3.14 can miss __exit__ here.

    def __exit__(self, *args: object) -> None:
        registry.release()
        self.interrupt("registered")


steps: list[str] = []
threading._active_limbo_lock = InterruptRegistration()  # ty: ignore[missing-attribute]
try:
    _LifecycleShield().run(
        lambda: steps.append("work"), undo=lambda: steps.append("undo")
    )
except KeyboardInterrupt:
    pass
else:
    raise AssertionError("Ctrl-C was lost")
finally:
    threading._active_limbo_lock = registry  # ty: ignore[missing-attribute]

assert steps == ["work", "undo"]

# A retry can briefly overlap the first helper. An interrupted registration
# can leave an unstarted thread (and its target) in enumerate() forever.
deadline = time.monotonic() + 2
while any(t.name == "catap-lifecycle" for t in threading.enumerate()):
    assert time.monotonic() < deadline, "leaked helper registration"
    time.sleep(0.001)
