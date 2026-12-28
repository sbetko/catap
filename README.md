# catap

[![CI](https://github.com/sbetko/catap/actions/workflows/ci.yml/badge.svg)](https://github.com/sbetko/catap/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/catap.svg)](https://pypi.org/project/catap/)
[![Python versions](https://img.shields.io/pypi/pyversions/catap.svg)](https://pypi.org/project/catap/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Python bindings and recording utilities for Apple's Core Audio process-tap API
(macOS 14.2+). `catap` captures outgoing process audio through Core Audio taps,
without installing or selecting a third-party loopback driver.

## Install

```bash
pip install catap
```

`catap` is macOS-only and requires macOS 14.2 or later. Importing it on other
platforms raises `ImportError`. CI covers CPython 3.11 through 3.15, including
free-threaded 3.13t, 3.14t, and 3.15t, on macOS 15 and 26.

Recording requires the bundled native Core Audio dylib. Wheels include a
universal2 build; source builds require the macOS command-line developer tools.

## Quick start

CLI:

```bash
catap record Safari -d 10 -o safari.wav    # record an app for 10 seconds
catap record --system -d 10 -o mix.wav     # record system audio
catap record-multitrack Safari Music -o session/   # one synced WAV per app
catap list-apps                            # see what's producing audio
```

Python:

```python
from catap import record_process

session = record_process("Safari", output_path="safari.wav")
session.record_for(10)

print(f"Recorded {session.duration_seconds:.2f} seconds")
```

## What it does

- Record a single app, several apps mixed together, system audio, a
  specific output device stream, or an existing visible tap.
- Record each app as its own sample-synchronized track (multitrack), with one
  optional input-device track per input stream.
- Record apps by bundle ID on macOS 26+, surviving app restarts.
- Exclude selected apps from a system-audio or device recording.
- Mute tapped apps always or only while the tap is read.
- Mix captures down to stereo or mono, and create private or visible taps.
- Retarget a live tap mid-capture: change its process set or mute behavior
  without interrupting the recording.
- Watch Core Audio changes (process list, tap list, devices, default output)
  through a property-listener event layer.
- Write WAV files, or stream PCM buffers to your own callback.
- Bound memory usage with fixed-size queues; overflow fails the capture and
  reports dropped buffers and frames.

## Scope

`catap` captures outgoing app and system audio through macOS's Core Audio tap
API. It does not create a virtual audio device for other apps to record from,
and it is not a general microphone recorder (the only input-device support is
experimental synchronized microphone capture in multitrack sessions). See
[`docs/core-audio-notes.md`](docs/core-audio-notes.md) for supported formats
and known limitations.

## Usage

### Command line

Exclusions apply to the audio processes found at setup. They do not cover
new processes or app restarts. If you only want audio from specific apps,
select those apps directly. Every exclusion must match one audio process
before recording starts. The 0.7.0 CLI warns about a missing process and
records without that exclusion.

Common commands:

```bash
catap list-apps
catap list-apps --all
catap list-taps
catap list-devices
catap record Safari -d 30 -o safari.wav
catap record Safari Music -d 30 -o both.wav        # two apps, one mixed tap
catap record Spotify --mute -d 60 -o spotify.wav
catap record Spotify --mute-when-tapped -o spotify.wav
catap record --system -e Music -e Zoom -d 30 -o system.wav
catap record --device "MacBook Pro Speakers" -d 30 -o speakers.wav
catap record --tap <uid> -o shared.wav             # an existing visible tap
catap record --bundle-id com.apple.Music -o music.wav   # macOS 26+
catap record-multitrack Safari Music -o session/   # one synced WAV per app
catap record-multitrack Safari --with-mic -o call/ # app + microphone tracks
catap watch                                        # stream Core Audio changes
```

Run `catap record --help` and `catap record-multitrack --help` for the full
option set.

### Python API

The `record_*` functions are session builders. They configure a session, and
nothing is captured until you call `start()` or `record_for()`, or enter a
`with` block:

```python
import time

from catap import record_process

with record_process("Safari", output_path="output.wav") as session:
    time.sleep(5)

print(f"Recorded {session.duration_seconds:.2f} seconds")
```

When matching by app name, a query that matches multiple processes raises
`AmbiguousAudioProcessError` with the candidate list rather than picking one.

If you pass `on_buffer=...`, the callback runs on `catap`'s worker thread so
the Core Audio IOProc stays lightweight. It receives an `AudioBuffer` with
copied audio bytes (safe to keep), frame count, stream format, and Core Audio
timing metadata. Omit `output_path` for streaming-only mode:

```python
from catap import AudioBuffer, record_process


def on_buffer(buffer: AudioBuffer) -> None:
    print(buffer.frame_count, buffer.format.sample_rate, buffer.input_sample_time)


session = record_process("Safari", on_buffer=on_buffer)
session.record_for(5)
```

Do not call `session.stop()` or `recorder.stop()` directly from `on_buffer`.
The callback runs on the worker thread that `stop()` must join and finalize.
Signal the owning thread instead, then let that thread stop the session:

```python
from threading import Event

from catap import AudioBuffer, record_process

stop_requested = Event()
frames_received = 0


def on_buffer(buffer: AudioBuffer) -> None:
    global frames_received
    frames_received += buffer.frame_count
    if frames_received >= buffer.format.sample_rate * 5:
        stop_requested.set()


session = record_process("Safari", on_buffer=on_buffer)
session.start()
try:
    stop_requested.wait()
finally:
    session.stop()
```

During `stop()`, any already-queued buffers are still delivered to `on_buffer`,
and `stop()` waits for any in-progress callback to finish before returning.
Keep callbacks quick: a callback that blocks forever will hang `stop()`.

Have one thread manage the session. If two calls to `start()`, `stop()` or
`close()` overlap, the second can raise `RuntimeError` while the first is
still working. A timed recording closes only the take it started. If another
thread stops it and starts a new one, the old timer leaves the new one alone.
Finish a `with` block before reusing its session because leaving the block
closes the session.

Once the main thread hands off a call to `start()`, `stop()` or `close()`,
catap defers the first Ctrl-C until the work finishes.

- During `stop()` or `close()`, catap finishes saving or reports any failure
  in the notes on `KeyboardInterrupt`.
- During `start()`, catap undoes startup before raising `KeyboardInterrupt`.
  A canceled take cannot replace a previous recording.
- When Python delivers a second Ctrl-C, catap raises `KeyboardInterrupt` while
  the call finishes in the background. The next `start()`, `stop()`, or
  `close()` call on the main thread waits for it. Interpreter exit also
  gives it time to finish.

Exceptions raised by other signal handlers, such as `SystemExit` from a
`SIGTERM` handler, are handled the same way. An interrupt can also arrive
before a call begins work or just after it succeeds. Use `close()` in
`finally` if you manage the session manually.

This protection runs the call on a helper thread while the main thread waits.
A short-lived thread starts the helper so an interrupt during registration
cannot leave Python holding a reference to the recorder or
[deadlock the helper on CPython 3.14](https://github.com/python/cpython/issues/148874).
If Python cannot start a required thread, the call falls back to the main thread
and Ctrl-C can interrupt it partway. That happens if the process hits its
thread limit, or during shutdown on Python 3.12.0 through 3.12.2, which
cannot start new threads while exiting.

When you request both a WAV and a callback, they run on separate threads
with separate queues. A slow callback can miss buffers while the WAV keeps
all its audio. A slow disk can leave gaps in the WAV while callbacks keep
up. In a multitrack session, the file queues accept or skip a group together.
The callback queues make that decision independently.

`max_pending_buffers` defaults to 256 per queue, including the buffer in
progress. A full queue skips the incoming buffer or group and signals a
capture failure. `stop()` reports which queue overflowed and how many
buffers and frames it missed. Even if only callbacks fell behind, recorded
audio stays in [partial files](#output-files) and existing outputs are left
untouched.

If the native ring fills, every track misses the same group. The stop
error reports the number of groups and the frames lost **per track**.
A rejected input group can have an unknown length. A clock jump can
also reflect the same missing audio, so don't add it to the drop count.

During a long capture, background failures (such as queue overflow or a
vanished tap) set `session.capture_failed` and wake
`session.wait_for_capture_failure()`, and `stop()` then raises the error.
The wait returns `False` on timeout or if another thread ends the capture
without a failure signal. A waiting thread keeps the result of that take
even if you start another one immediately. Always check for errors from
`stop()` or `close()`, including failures while saving the files.

### Checking for gaps

A device change can skip audio even when every track stays at the same
sample rate. Check `session.sample_time_discontinuities` during or after a
recording. The CLI warns after a successful recording if this count is
nonzero. The WAV contains the frames received, with no silence added.

The count increases once per buffer group when the input sample time jumps
forward or backward by at least one frame from the expected next position.
A clock reset also counts, so a jump alone cannot tell you how many frames
are missing. A missing timestamp breaks the comparison. Zero means no jumps
were observed. The count resets on the next capture.

### Capture variants

Session builders accept `mute=` (a `bool` or `TapMuteBehavior`), `mono=True`,
and `visible=True` (so other audio clients can see the tap) where they apply:
device capture uses the device's native format (no `mono=`), multitrack taps
are always private (no `visible=`), and `record_tap` uses the existing tap's
settings. Like `record_process`, each call below returns a session ready to
start:

```python
from catap import (
    TapMuteBehavior,
    list_audio_taps,
    record_bundle_ids,
    record_device,
    record_processes,
    record_system_audio,
    record_tap,
)

record_processes(["Safari", "Music"], "both.wav")  # one mixed tap
record_system_audio("mix.wav", exclude=["Zoom"], mono=True)
record_device("MacBook Pro Speakers", "speakers.wav")  # one device stream
record_processes(["Safari"], "s.wav", mute=TapMuteBehavior.MUTED_WHEN_TAPPED)

# macOS 26+: tap by bundle ID; the tap re-attaches if the app restarts.
record_bundle_ids(["com.apple.Music"], "music.wav", restore=True)

# Attach to an existing non-private tap without taking ownership of it.
tap = next(tap for tap in list_audio_taps() if tap.name == "Shared Mix")
record_tap(tap, output_path="shared-mix.wav")
```

Use `record_device(..., include=["Safari"])` to select apps on a device.
Omit `include` to record the device mix. An empty string, list or tuple now
raises `ValueError`. In 0.7.0, an empty selection removes the filter and
can record every app on the device.

With `mute=True`, the app stays muted for the lifetime of the recording
session; pass `mute=TapMuteBehavior.MUTED_WHEN_TAPPED` to mute only while the
tap is actively being read. (In the CLI, `--mute` and `--mute-when-tapped` are
disallowed with `--system`.) See [`docs/mute-behavior.md`](docs/mute-behavior.md)
for how the mute modes behave when a tap outlives its recorder.

Recorders and session builders also accept `drift_compensation_quality=` with a
`DriftCompensationQuality` member (`MINIMUM`, `LOW`, `MEDIUM`, `HIGH`, or
`MAXIMUM`), or `None` to keep Core Audio's default.

### Output files

Use `None` to stream without saving a WAV. To save multitrack files in the
current directory, pass `output_dir="."`. Empty strings raise `ValueError`.

- **Format:** Integer PCM WAV. Taps normally deliver float32 audio, which is
  converted to 16-bit PCM on disk; integer formats keep their original bit
  depth. Use `on_buffer=` to receive the raw samples.
- **Long recordings:** Files that reach 4 GiB (~6 h 13 m at 48 kHz stereo
  16-bit) are written as RF64, the 64-bit WAV extension. FFmpeg, Core Audio,
  and Python's `soundfile` package read RF64 natively, while the stdlib `wave`
  module does not. Smaller files stay standard WAV. Because every file
  reserves header space for the RF64 `ds64` chunk, audio data starts at byte
  80 rather than 44, so use a WAV parser instead of skipping a fixed 44-byte
  header.
- **While recording**, `catap` writes audio to a partial file beside the output
  path, named like `meeting.wav.3f9a2c1b.partial`. When recording stops cleanly,
  the file is moved to the output path, replacing any existing file there
  even if no frames arrived. Choose a fresh name to keep earlier takes.
- If a pipe closes while the CLI announces a new recording, it stops early,
  leaves the previous files alone and reports any partial files on stderr.
  If the pipe closes when you press Ctrl-C, the CLI still saves the take.
- **If capture fails** (dropped buffers, a vanished tap, a format change,
  a full disk, or an exception in `on_buffer`), `stop()` raises and leaves
  existing outputs untouched. If saving fails, a move may already
  have taken effect. The error lists the files where `catap` could identify
  recorded audio. After cleanup, give a kept partial file a `.wav` extension
  to play it. Dropped audio is missing, and audio after a format change can
  sound wrong. `record_for()` and the CLI stop when they detect a failure.
- Leave partial files, backups and output paths alone while `catap` is saving
  or cleaning up. It checks file identities before moving or deleting files.
  A name can still change between a check and the operation, and an edit to
  the same file can go undetected.
- **Deleting partial files:** On a failed capture, `catap` deletes a partial
  file only if it holds no audio. It also deletes partial files when `start()`
  fails or is interrupted by Ctrl-C. Delete kept partial files yourself when
  you no longer need them.
- **Paths:** A relative output path is resolved when recording starts, so a
  later `os.chdir()` does not change where the recording is saved.
- **Forgotten `stop()`:** If the program exits while a recording is still
  running, `catap` stops it and saves the file during interpreter shutdown.
  When Python can start threads, one Ctrl-C while the exit hook starts or
  waits for its workers lets them finish within the shared 30-second limit.
  Interrupting again can leave a partial file.
  Treat this as a safety net. Prefer `record_for()`, a `with` block, or
  `try`/`finally`.
- **Killed process:** If the process is killed, the partial file stays on disk
  with the audio written so far. Its header doesn't have the final length, but
  FFmpeg reads it to the end. Core Audio and `soundfile` do too, up to 4 GiB
  (about 6 hours of 48 kHz 16-bit stereo).

### Multitrack capture

`record_multitrack` records each app to its own sample-synchronized WAV file
using a shared aggregate device and clock. Pass `microphone=True` to add a
track per input-device stream (experimental; requires Microphone permission):

```python
from catap import record_multitrack

session = record_multitrack(["Safari", "Music"], "session/", microphone=True)
session.record_for(30)
print(session.track_labels, session.track_captured_only_silence)
```

A missing `output_dir` is created automatically. Explicit `output_paths=`
entries must point to distinct files in existing directories. A capture failure
on any track stops all tracks from being saved. The error lists the partial
files that contain recorded audio.

When a microphone sets the recording clock, a tap can change its own rate
while Core Audio keeps delivering all tracks at the original rate. Recording
continues in that case. If `catap` detects a change to the shared clock rate
or the audio layout, `wait_for_capture_failure()` wakes and `stop()` raises
even if the original format returns. Call `stop()` promptly if you manage
the recording yourself. Core Audio notifications can arrive late, so the
end of a partial file may already contain audio in the changed format.

#### Recovering a failed multitrack save

Before replacing any outputs, `catap` backs up each existing file beside it
under a hidden name like `.meeting.wav.3f9a2c1b.catap-backup`. If a move fails,
it tries to return the new recordings to their partial paths and restore the
previous outputs. Moving to a vacant name requires exclusive rename or hard
link support. If neither is available, `catap` leaves the files for recovery.

1. **Keep all candidate files.** The error lists identified recordings and
   original backups separately. An **unverified** path may be missing,
   temporarily inaccessible or in use by a different file. A move may have
   succeeded even if the file server timed out.
2. **Retry in place first.** Restore access to the directory. If
   `session.needs_cleanup` is true, call `session.stop()` again on the same
   session. Even a successful rollback raises the original save error with
   updated locations. Check `needs_cleanup` again. The CLI retries cleanup
   before printing the error. After the process exits, recovery is manual.
3. **If recovery is still blocked**, copy the files to a safe location before
   making changes. Only move a blocker aside if you have independently
   identified it. Keep the original backup intact. If the filesystem reports
   a different file identity after reconnecting, automatic recovery may be
   impossible. Recreating a file under the same name won't resolve this.

If the error says **Tracks saved**, the new WAVs are already in place.
Retrying backup cleanup only removes backups that `catap` can still verify.

### Live tap retargeting

A running session's tap can be modified without interrupting the capture:

```python
with record_processes(["Safari"], "out.wav") as session:
    session.set_processes(["Safari", "Music"])  # add Music mid-capture
    session.set_mute_behavior(True)  # mute the apps mid-capture
```

Run both updates on the thread that manages the session. A concurrent
change or a stop while looking up an app can make an update raise
`RuntimeError`. On the main thread, one Ctrl-C lets the update finish
before raising. After a second Ctrl-C the change can still take effect
in the background.

`set_processes` only works on inclusive process-list taps. It raises
`ValueError` on bundle-ID taps and exclusion-list taps (such as system-audio
taps).

At a lower level, `get_tap_description(tap_id)` and
`set_tap_description(tap_id, description)` expose the same Core Audio property
directly. Changing fields that alter the stream format (such as `mono`, mixdown
mode, or target device) mid-recording fails the capture.

### Watching Core Audio changes

`catap.events` delivers property-change notifications on a catap-owned
dispatcher thread (never the HAL thread):

```python
from catap import events


def on_change(event: events.AudioPropertyEvent) -> None:
    print("audio processes changed", event.selector_fourcc)


with events.watch_audio_processes(on_change):
    ...  # also: watch_audio_taps, watch_audio_devices,
    # watch_default_output_device, watch_tap, watch_property
```

The CLI equivalent is `catap watch`.

### Low-level API

```python
import time

from catap import (
    AudioRecorder,
    TapDescription,
    TapMuteBehavior,
    create_process_tap,
    destroy_process_tap,
    find_process_by_name,
)

process = find_process_by_name("Safari")
print(f"Found: {process.name} (PID: {process.pid})")

tap_desc = TapDescription.stereo_mixdown_of_processes([process.audio_object_id])
tap_desc.name = "My Recording"
tap_desc.mute_behavior = TapMuteBehavior.UNMUTED  # or MUTED

tap_id = create_process_tap(tap_desc)
recorder = AudioRecorder(tap_id, "output.wav")
try:
    with recorder:
        time.sleep(5)
finally:
    if not recorder.needs_cleanup:
        destroy_process_tap(tap_id)

print(f"Recorded {recorder.duration_seconds:.2f} seconds")
```

The `with` block calls `recorder.start()` on entry and `recorder.close()` on
exit. `close()` stops a running recording or retries pending cleanup, and does
nothing otherwise, so it's safe to call more than once. You can also call
`start()` and `stop()` directly.

If `recorder.needs_cleanup` is still `True` afterwards, the recorder still
holds resources it couldn't safely release (such as Core Audio objects). Call
`close()` again to retry cleanup, and only destroy the tap once `needs_cleanup`
is `False` (a muted tap keeps its process muted until the tap is destroyed).
Check `needs_cleanup` even when the `with` block raised: an exception from the
block takes precedence over an `Exception` from `close()`, which is attached as
a note.
`RecordingSession` handles this for you and exposes the same `needs_cleanup`
flag: if `session.close()` fails, call it again to retry.

## Permissions

Core Audio taps require System Audio Recording permission. macOS prompts the
first time an app starts recording from an aggregate device that contains a tap;
if access was previously denied, enable it in System Settings.

When you run from a terminal (for example `uv run catap record Spotify`),
macOS attributes capture to the terminal app, so grant permission to
Terminal, iTerm, or whichever host is launching `catap`.

Without permission, macOS still delivers audio buffers, but they're all zeros.
If audio was playing and the capture is silent, the host app probably hasn't
been granted access or hasn't been restarted since you enabled it. Check
`session.captured_only_silence` after recording (the CLI prints a warning
automatically).

Modifying a live tap's description (`set_tap_description`,
`session.set_processes`) requires the same permission and raises
`PermissionError` without it.

Multitrack microphone tracks use the separate Microphone permission. Granting
one permission does not grant the other. If microphone tracks have audio while
every tap track reports silence, System Audio Recording permission is missing.
Check `session.track_captured_only_silence`.

App bundles using Core Audio taps should include
`NSAudioCaptureUsageDescription` in their `Info.plist`. Sandboxed apps still
need their normal sandbox configuration; Core Audio taps do not add a separate
system-audio-capture entitlement.

## How it works

1. Process enumeration: reads
   `kAudioHardwarePropertyProcessObjectList` to find audio processes.
2. Tap creation: builds a `CATapDescription` through PyObjC and calls
   `AudioHardwareCreateProcessTap`.
3. Aggregate device: creates a private Core Audio aggregate device containing
   the tap, matching Apple's documented tap-capture path. `catap` destroys the
   aggregate when recording stops.
4. Audio capture: registers the bundled native dylib's `AudioDeviceIOProc`
   and copies tap audio into a preallocated native ring.
5. A Python drain thread feeds a worker for each requested WAV and a worker
   for each callback track. Both workers share immutable audio bytes when
   a track goes to both destinations.

See [`docs/core-audio-notes.md`](docs/core-audio-notes.md) for Core Audio
details and [`docs/performance.md`](docs/performance.md) for the callback and
queueing design.

## Development

```bash
git clone https://github.com/sbetko/catap.git
cd catap
uv sync --group dev
```

### Quality checks

```bash
uv run --group dev ruff check .
uv run --group dev ruff format --check .
uv run --group dev ty check --error-on-warning src tests
uv run --group dev pytest
uv run --group dev python -m build
uv run --group dev twine check dist/*
```

### Free-threaded checks

```bash
uv python install 3.13t 3.14t 3.15t
uv run --python 3.13t --group dev pytest
uv run --python 3.14t --group dev pytest
uv run --python 3.15t --group dev pytest
CATAP_RUN_INTEGRATION=1 uv run --python 3.14t --group dev pytest \
  tests/test_integration.py::test_record_system_audio_smoke
```

### Integration tests

```bash
CATAP_RUN_INTEGRATION=1 uv run --group dev pytest -m integration
```

`CATAP_RUN_INTEGRATION=1` runs the structural Core Audio cases. Add
`CATAP_RUN_TONE_INTEGRATION=1` for permissioned tone, live mutation,
microphone, and bundle-relaunch tests. See [`RELEASE.md`](RELEASE.md) for host
setup and the release gate.

`CATAP_RUN_INTERRUPT_STRESS=1` runs `tests/test_interrupt_stress.py`, which
starts real captures (unmuted private taps, no audio played), sends `SIGINT`
at a random point inside `start()` or `stop()`, and recovers via `stop()` and
`close()`. Set `CATAP_INTERRUPT_STRESS_TRIALS` to change the trial count per
case (default 80). For before/after comparisons, run enough trials to land
~100 signals per case:

```bash
CATAP_RUN_INTERRUPT_STRESS=1 CATAP_INTERRUPT_STRESS_TRIALS=400 \
  uv run --group dev pytest tests/test_interrupt_stress.py
```

## License

MIT
