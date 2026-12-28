"""Reproduce python/cpython#148874 at the start of a catap helper thread."""

import signal
import threading

from catap._shield import _LifecycleShield

registry = threading._active_limbo_lock  # ty: ignore[missing-attribute]
main = threading.get_ident()


class InterruptOnEntry:
    """Send one Ctrl-C after acquisition, before the with statement can unwind."""

    armed = True

    def __enter__(self) -> None:
        registry.acquire()
        if self.armed:
            self.armed = False
            signal.pthread_kill(main, signal.SIGINT)

    def __exit__(self, *args: object) -> None:
        registry.release()


steps: list[str] = []
threading._active_limbo_lock = InterruptOnEntry()  # ty: ignore[missing-attribute]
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
