"""Process five seconds of one app's audio on the calling thread."""

import argparse
from collections.abc import Callable
from queue import Empty, SimpleQueue
from time import monotonic

from catap import AudioBuffer, record_process


def stream(app: str, process: Callable[[AudioBuffer], None]) -> None:
    """Stop on failure. On success, process every buffer, including the last."""
    pending = SimpleQueue[AudioBuffer]()
    # A token reserves space for one buffer. Never block catap's callback
    # waiting for the consumer, even while the consumer is stopping capture.
    slots = SimpleQueue[None]()
    for _ in range(32):
        slots.put(None)

    def receive(buffer: AudioBuffer) -> None:
        try:
            slots.get_nowait()
        except Empty:
            raise RuntimeError("Audio processing fell behind") from None
        pending.put(buffer)

    with record_process(app, on_buffer=receive) as session:
        end = monotonic() + 5
        while not session.capture_failed:
            remaining = end - monotonic()
            if remaining <= 0:
                break
            try:
                buffer = pending.get(timeout=min(remaining, 0.05))
            except Empty:
                continue  # Check the deadline and failure even on a quiet source.
            process(buffer)
            slots.put(None)

    # The callback has finished, so the queue can only shrink now.
    while not pending.empty():
        process(pending.get_nowait())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", help="Name of a playing app from catap list-apps")
    frames = 0

    def count(buffer: AudioBuffer) -> None:
        nonlocal frames
        if not frames:
            print(buffer.format)
        frames += buffer.frame_count

    stream(parser.parse_args().app, count)
    print(f"Processed {frames} frames")


if __name__ == "__main__":
    main()
