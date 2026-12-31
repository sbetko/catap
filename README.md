# catap

[![CI](https://github.com/sbetko/catap/actions/workflows/ci.yml/badge.svg)](https://github.com/sbetko/catap/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/catap.svg)](https://pypi.org/project/catap/)
[![Python versions](https://img.shields.io/pypi/pyversions/catap.svg)](https://pypi.org/project/catap/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/sbetko/catap/blob/main/LICENSE)

Record macOS system audio or individual apps from Python. Save a WAV, stream
PCM to a callback, or record several apps as separate tracks on one clock.
`catap` uses Apple's Core Audio process taps. You can keep your usual output
device and volume controls. No loopback driver is required.

**macOS 14.2+ · Python 3.11+ · Apple silicon and Intel**

## Quick start

Play something you can recognize. Pick a fresh filename because a successful
save replaces an existing file. To try the CLI with [uv](https://docs.astral.sh/uv/),
record five seconds of **all system audio** in the current directory.

```bash
uvx catap record --system -d 5 -o mix.wav
```

On the first run, allow [system audio recording](#permissions) for the app
running the command. Play back `mix.wav` and check that you hear the source.

## Install

Install with `python -m pip install catap` or add `catap` to a uv project
with `uv add catap`. The Python functions build a session.
**To start recording**, use `record_for()`, `start()` or a `with` block.

```python
from catap import record_system_audio

session = record_system_audio("system.wav")
session.record_for(5)

if session.frames_recorded == 0:
    print("No frames arrived. Check the output device and try a longer capture.")
elif session.captured_only_silence:
    print("Only zeros arrived. Check playback and the host app's audio permission.")
else:
    print(f"Saved {session.duration_seconds:.2f} seconds to system.wav")
```

Wheels include the universal2 native library. Building from source requires
the macOS command line developer tools. CI covers CPython 3.11 through 3.15,
including free-threaded 3.13t, 3.14t and 3.15t, on macOS 15 and 26.

For projects that also support other platforms or older Python versions,
limit installation to macOS with Python 3.11 or newer.

```bash
uv add "catap; sys_platform == 'darwin' and python_version >= '3.11'"
```

Import `catap` only where it's supported. The marker checks the platform
and Python version. It can't check the macOS 14.2 requirement.

The quick start works with [catap 0.7.0](https://pypi.org/project/catap/0.7.0/).
The rest of this page describes the source tree. Version 0.7.0 can discard
audio after a capture failure. It has no sample clock warning and accepts
some inputs that the source version rejects.

## Choose a source

Import these session builders from `catap`, then start the session as above.

| To capture | Use |
| --- | --- |
| One app | `record_process("Safari", "safari.wav")` |
| Several apps in one mix | `record_processes(["Safari", "Music"], "both.wav")` |
| Separate WAVs on one clock | `record_multitrack(["Safari", "Music"], "tracks/")` |
| An app and a microphone on separate tracks | `record_multitrack(["Safari"], "call/", microphone=True)` |
| System audio except one app | `record_system_audio("mix.wav", exclude=["Zoom"])` |
| A specific output device | `record_device("MacBook Pro Speakers", "speakers.wav")` |
| An app across restarts on macOS 26+ | `record_bundle_ids(["com.apple.Music"], "music.wav")` |
| A visible tap created elsewhere | `record_tap(tap, "shared.wav")` |

Pass `on_buffer=` or `on_track_buffer=` and omit the path to stream only.
Microphone capture is experimental and requires a multitrack session.
`catap` does not create a virtual input device for other apps.
See [supported formats and limitations](https://github.com/sbetko/catap/blob/main/docs/core-audio-notes.md).

Process selections refer to the apps resolved when you build the
session. If an app quits or restarts, look it up again and create a
fresh session for your next take. Reusing a stale selection can give you
a silent recording.

For bundle IDs, keep the default `restore=True` if the app might start
or restart during capture. With `restore=False` or `--no-restore`, start
playback before recording. A tap can keep delivering silent buffers after
the app quits.

Name searches skip the calling process. They prefer exact names and bundle
IDs, then try a unique partial name. To exclude your own Python process,
use `process = catap.find_process_by_pid(os.getpid())`. If it returns
`None`, stop setup. Otherwise pass `exclude=[process]` to
`record_system_audio()` or `record_device()`. Helpers with their own PIDs
are separate sources.

## Usage

### Command line

For a uv project, prefix each command with `uv run`. For a one-off command,
use `uvx catap` in place of `catap`.

Exclusions apply to the audio processes found at setup. If Core Audio
leaves out a requested process ID when creating the tap, the session
refuses to start. This check runs at startup. An app can restart under a
different ID or play through a helper. Resolve the apps again before a
new take. If you only want audio from specific apps, select them directly.

The CLI requires every exclusion to match an audio process. The 0.7.0
CLI warns about a missing process and records without that exclusion.

```bash
catap list-apps
catap list-apps --all
catap list-taps
catap list-devices
catap record Safari -d 30 -o browser.wav
catap record Safari Music -d 30 -o both.wav
catap record Spotify --mute -d 60 -o muted.wav
catap record Spotify --mute-when-tapped -d 60 -o tapped.wav
catap record --system -e Music -e Zoom -d 30 -o filtered.wav
catap record --device "MacBook Pro Speakers" -d 30 -o speakers.wav
catap record --tap "$TAP_UID" -d 30 -o visible.wav
catap record --bundle-id com.apple.Music -d 30 -o music.wav
catap record-multitrack Safari Music -d 30 -o apps/
catap record-multitrack Safari --with-mic -d 30 -o call/
catap watch
```

Set `TAP_UID` from `list-taps` before using `--tap`. The `--bundle-id`
option requires macOS 26+. Use `record` to mix apps into one file or
`record-multitrack` to save separate files. Pick a fresh directory for
each take. Existing tracks with the same names will be replaced.

Without `-d`, recording continues until Ctrl-C or a failure. Ctrl-C during
startup cancels the take and leaves earlier files alone. Once the CLI
starts announcing the recording, Ctrl-C stops and saves it, even if no
frames arrived. Version 0.7.0 can save an empty take even during startup.
Use Ctrl-C to end `catap watch` too.

Run `catap record --help` and `catap record-multitrack --help` for the full
option set.

### Python API

A timed recording stops early if it detects a capture failure. To manage
the recording yourself, use a context manager or pair `start()` with
`stop()`. This example waits for five seconds or until a failure, then
closes the session and raises any recording error.

```python
from catap import record_process

session = record_process("Safari", "safari.wav")
with session:
    session.wait_for_capture_failure(timeout=5)

print(f"Recorded {session.duration_seconds:.2f} seconds")
```

If an app name matches multiple processes, `AmbiguousAudioProcessError`
lists the candidates. Run `catap list-apps` during playback and use
`catap record --pid 1234 -d 5 -o app.wav` with the PID from that list.

### Streaming PCM

Omit the output path to stream only. Each `AudioBuffer` holds immutable
interleaved PCM bytes you can keep, the frame count, the stream format and
the input sample time when available. Read the rate and channel count from
the format. This example measures the peak sample of a float32 stream.

```python
from catap import AudioBuffer, record_system_audio

peak = 0.0


def measure(buffer: AudioBuffer) -> None:
    global peak
    if not buffer.format.is_float or buffer.format.bits_per_sample != 32:
        raise ValueError(f"Expected float32 PCM, got {buffer.format}")
    samples = memoryview(buffer.data).cast("f")
    peak = max(peak, max(map(abs, samples), default=0.0))


session = record_system_audio(on_buffer=measure)
session.record_for(5)
print(f"{session.frames_recorded} frames, peak {peak:.4f}")
```

If you use NumPy, `np.frombuffer(buffer.data, dtype=np.float32)` gives a
read-only view of the same float32 samples. Call
`.reshape(buffer.frame_count, buffer.format.num_channels)` on that array
to get one row per frame. NumPy is optional.

To process buffers in a loop, see the
[streaming example](https://github.com/sbetko/catap/blob/main/examples/stream_pcm.py).
Run `uv run examples/stream_pcm.py Safari` from a checkout. It limits the
application queue to 32 buffers, reports a slow consumer and processes the
last buffers delivered during a clean stop.

A callback runs on a worker that `stop()` must join. To end recording from
a callback, signal the owning thread and let it close the session. Use a
timeout so a source that never delivers a buffer cannot block the owner.

```python
from queue import Empty, SimpleQueue

from catap import AudioBuffer, record_process

ready = SimpleQueue[bool]()


def on_buffer(buffer: AudioBuffer) -> None:
    pcm = memoryview(buffer.data)
    samples = pcm.cast("f") if buffer.format.is_float else pcm
    if ready.empty() and any(samples):
        ready.put(True)


session = record_process("Safari", on_buffer=on_buffer)
with session:
    try:
        detected = ready.get(timeout=5)
    except Empty:
        detected = False

print("Detected audio" if detected else "No nonzero audio in five seconds")
```

During `stop()`, any already-queued buffers are still delivered to `on_buffer`,
and `stop()` waits for any in-progress callback to finish before returning.
Keep callbacks quick. A blocked callback can hang `stop()`. Check
`capture_failed` inside a callback. If the callback tries to wait indefinitely
for its own recording to fail, `wait_for_capture_failure()` raises
`RuntimeError` when no failure has been signaled yet.

Let one thread or task manage a session. A `with` block closes the session
when it exits, even if you called `stop()` earlier and started a new take
on the same object. Wait for the block to end before reusing the session.
Give concurrent recordings separate sessions and output paths.

With `multiprocessing`, use [`spawn`](https://docs.python.org/3/library/multiprocessing.html#contexts-and-start-methods)
and create the session in the process that records. Avoid `fork()` while
recording. A child can try to stop its parent's recording during cleanup.

If two calls to `start()`, `stop()` or `close()` overlap, the second can
raise `RuntimeError`. A timed recording closes only the take it started.
If another thread stops it and starts a new one, the old timer leaves
the new one alone.

In Python with the default signal handler, once the main thread hands off
`start()`, `stop()` or `close()`, catap defers the first Ctrl-C until the
work finishes.

- During `stop()` or `close()`, catap finishes saving or reports any failure
  in the notes on `KeyboardInterrupt`.
- During `start()`, catap undoes startup before raising `KeyboardInterrupt`.
  A canceled take cannot replace a previous recording.
- When Python delivers a second Ctrl-C, catap raises `KeyboardInterrupt` while
  the call finishes in the background. The next `start()`, `stop()`, or
  `close()` call on the main thread waits for it. Interpreter exit also
  gives it time to finish.

Exceptions raised by other signal handlers, such as `SystemExit` from a
`SIGTERM` handler, are handled the same way. An interrupt can arrive
as a `with` block starts or ends. If your application catches
`KeyboardInterrupt` and continues, assign the session before entering the
block so you can call `session.close()` in `finally`. Check cleanup errors.

This protection runs the call on a helper thread while the main thread waits.
A short-lived thread starts the helper so an interrupt during registration
cannot leave Python holding a reference to the recorder or
[deadlock the helper on CPython 3.14](https://github.com/python/cpython/issues/148874).
If Python cannot start a helper, the call runs on the main thread and
Ctrl-C can interrupt it partway. This can happen at the process thread
limit or in exit handlers on Python 3.12.0 through 3.12.2. During late
interpreter finalization, an idle recorder can still close on the calling
thread. Stopping a recorder, retrying its cleanup or waiting for a
suspended helper or tap update raises `RuntimeError`.
Close recordings explicitly. By the time a destructor runs, Python may
have unloaded the modules it needs.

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

Core Audio can send buffers of zeros during an output switch while sample
times keep advancing normally. For a continuous recording, choose your
output before you start and keep it connected throughout the take.

### Capture variants

For process mixes and system audio, pass `mono=True` for mono or
`visible=True` to let other clients see a tap. Device capture uses the
device's native format. Multitrack sessions always create private taps.

To use a visible tap, select it from `list_audio_taps()`. The session uses
the existing settings and leaves the tap in place when it stops.

```python
from catap import list_audio_taps, record_tap

tap = next((t for t in list_audio_taps() if t.name == "Shared Mix"), None)
if tap is None:
    raise SystemExit("Create a visible tap named Shared Mix first")
record_tap(tap, "shared.wav").record_for(5)
```

Use `record_device(..., include=["Safari"])` to select apps on a device.
Omit `include` to record the device mix. An empty string, list or tuple now
raises `ValueError`. In 0.7.0, an empty selection removes the filter and
can record every app on the device.

With `mute=True`, the app stays muted for the lifetime of the recording
session. Pass `mute=TapMuteBehavior.MUTED_WHEN_TAPPED` to mute only while the
tap is actively being read. (In the CLI, `--mute` and `--mute-when-tapped` are
disallowed with `--system`.) See [`docs/mute-behavior.md`](https://github.com/sbetko/catap/blob/main/docs/mute-behavior.md)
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
  When Python can start threads, one Ctrl-C while the exit hook checks for
  live recordings, starts its workers or waits for them lets the workers
  finish within the shared 30-second limit. An interrupt before this check
  begins or a second Ctrl-C can leave a partial file.
  Treat this as a safety net. Prefer `record_for()`, a `with` block, or
  `try`/`finally`.
- **Killed process:** If the process is killed, the partial file stays on disk
  with the audio written so far. Its header lacks the final length. Core Audio
  and `soundfile` can stop reading near 4 GiB (about six hours of 48 kHz
  16-bit stereo). You can [recover the complete frames into a new WAV with FFmpeg](https://github.com/sbetko/catap/blob/main/docs/core-audio-notes.md#recovering-an-unfinished-wav).

### Multitrack capture

`record_multitrack` records each app to its own WAV file on a shared clock.
Pass `microphone=True` to add one track per input stream. This experimental
feature requires Microphone permission.

```python
from catap import record_multitrack

session = record_multitrack(["Safari", "Music"], "session/", microphone=True)
session.record_for(30)
print(session.track_labels, session.track_captured_only_silence)
```

The microphone streams come first, followed by the apps in selection order.
A missing `output_dir` is created automatically. Explicit `output_paths=`
entries must point to distinct files in existing directories. A capture failure
on any track stops all tracks from being saved. The error lists the partial
files that contain recorded audio.

Matching frame counts and sample times don't guarantee that the same sound
appears at the same frame on every track. Devices and taps can introduce
different delays. If you need sample accuracy, record a common reference
signal and measure the offset for your setup.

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

To add an app to a running mix, change the process list on the live tap.
Here the first five seconds contain Safari and the next five also include
Music. Start playback in both apps before running the example.

```python
from catap import record_processes

session = record_processes(["Safari"], "out.wav")
with session:
    if not session.wait_for_capture_failure(timeout=5):
        session.set_processes(["Safari", "Music"])
        session.wait_for_capture_failure(timeout=5)
```

You can also change the tap's mute behavior with `session.set_mute_behavior()`.

Run both updates on the thread that manages the session. A concurrent
change or a stop while looking up an app can make an update raise
`RuntimeError`. On the main thread, one Ctrl-C lets the update finish
before raising. After a second Ctrl-C the change can still take effect
in the background.

`set_processes` only works on inclusive process-list taps. It raises
`ValueError` on bundle-ID taps and exclusion-list taps (such as system-audio
taps). For a tap opened with `record_tap()`, the live description
determines which edits are allowed. Core Audio can add a bundle ID to a
process tap. A borrowed tap with a bundle ID refuses process updates.

At a lower level, `get_tap_description(tap_id)` and
`set_tap_description(tap_id, description)` expose the same Core Audio property
directly. Changing fields that alter the stream format (such as `mono`, mixdown
mode, or target device) mid-recording fails the capture.

### Watching Core Audio changes

`catap.events` delivers property-change notifications on a catap-owned
dispatcher thread. This example listens for ten seconds.

```python
import time

from catap import events


def on_change(event: events.AudioPropertyEvent) -> None:
    print("audio processes changed", event.selector_fourcc)


with events.watch_audio_processes(on_change):
    time.sleep(10)
```

Run `catap watch` for a continuous stream of changes. You can also watch
[devices, taps and individual properties](https://github.com/sbetko/catap/blob/main/src/catap/events.py).

### Low-level API

```python
from catap import (
    AudioRecorder,
    TapDescription,
    TapMuteBehavior,
    create_process_tap,
    destroy_process_tap,
    find_process_by_name,
)

process = find_process_by_name("Safari")
if process is None:
    raise SystemExit("Start playback in Safari first")

tap_desc = TapDescription.stereo_mixdown_of_processes([process.audio_object_id])
tap_desc.name = "My Recording"
tap_desc.is_private = True
tap_desc.mute_behavior = TapMuteBehavior.UNMUTED  # or MUTED

tap_id = create_process_tap(tap_desc)
recorder = None
try:
    recorder = AudioRecorder(tap_id, "output.wav")
    with recorder:
        recorder.wait_for_capture_failure(timeout=5)
finally:
    if recorder is None or not (recorder.is_recording or recorder.needs_cleanup):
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

When macOS prompts, grant access to the host app running `catap`, such as
Terminal, iTerm or your IDE. In **System Settings → Privacy & Security →
[Screen & System Audio Recording](https://support.apple.com/guide/mac-help/control-access-screen-system-audio-recording-mchld6aa7d23/mac)**,
you can allow audio alone. If you change access, restart the host app and
try again with a known source playing.

| What you see | What to check |
| --- | --- |
| `frames_recorded == 0` | No frames arrived. Try a longer recording, check the current output device and confirm that the source is playing. |
| Frames arrived and `captured_only_silence` is true | All captured bytes were zero. Check the source, app selection and system audio permission. |
| Only some tracks are silent | Compare `track_labels` with `track_captured_only_silence`. Check each source and its permission separately. |

Microphone tracks use the separate
[Microphone permission](https://support.apple.com/guide/mac-help/control-access-to-the-microphone-mchla1b1e1fe/mac).
A working mic cannot confirm access to app audio. Silence alone cannot
diagnose denied access, and nonzero samples can still be too quiet to hear.

Changing a live tap with `set_tap_description` or `session.set_processes`
requires system audio permission and raises `PermissionError` without it.

App bundles using Core Audio taps should include
`NSAudioCaptureUsageDescription` in their `Info.plist`. Sandboxed apps still
need their normal sandbox configuration. Core Audio taps do not add a separate
system-audio-capture entitlement.

## How it works

1. Process enumeration: reads
   `kAudioHardwarePropertyProcessObjectList` to find audio processes.
2. Tap creation: builds a `CATapDescription` through PyObjC and calls
   `AudioHardwareCreateProcessTap`.
3. Aggregate device: creates a private Core Audio aggregate device containing
   the tap, matching Apple's documented tap-capture path. `catap` destroys the
   aggregate when recording stops.
4. The native `AudioDeviceIOProc` copies each group of buffers into a
   preallocated ring. A private Mach semaphore wakes the reader when
   audio arrives or the capture loses a group.
5. A Python drain thread waits in native code with the GIL released. It
   feeds a worker for each requested WAV and a worker for each callback
   track. Both workers share immutable audio bytes when a track goes to
   both destinations.

See [`docs/core-audio-notes.md`](https://github.com/sbetko/catap/blob/main/docs/core-audio-notes.md) for Core Audio
details and [`docs/performance.md`](https://github.com/sbetko/catap/blob/main/docs/performance.md) for the callback and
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
microphone, and bundle-relaunch tests. See [`RELEASE.md`](https://github.com/sbetko/catap/blob/main/RELEASE.md) for host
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
