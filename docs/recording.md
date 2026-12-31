# Recording guide

[First recording](../README.md#quick-start) · [Choosing a source](#choosing-a-source) ·
[Command line](#command-line) · [Python sessions](#python-sessions) ·
[Streaming PCM](#streaming-pcm) · [Multitrack capture](#multitrack-capture) ·
[Live taps](#live-taps) · [Reliability and recovery](reliability.md)

## Choosing a source

Start playback and run `catap list-apps`. A browser might play sound
through a helper process with its own PID. Use the name or PID of the
process that actually produces the audio.

Name lookups skip the calling process. They prefer exact names and
bundle IDs, then try a unique partial name. If a name is ambiguous,
`AmbiguousAudioProcessError.matches` lists the candidates. Pass the
`AudioProcess` returned by `catap.find_process_by_pid(pid)` to
`catap.record_process()`. If the lookup returns `None`, check the
process list again.

After an app restarts, create a fresh session. A stale process selection
can give you silence or miss an exclusion. On macOS 26 and later,
`record_bundle_ids()` follows apps across restarts by default. With
`restore=False` or `--no-restore`, start playback first. A tap can keep
sending silent buffers after an app quits.

### Filters and exclusions

`record_device(..., include=["Safari"])` records Safari on a specific
output device. It uses the first output stream by default. To choose
another, pass its index as `stream=`. Omit `include` for the stream's
full mix. An empty string, list or tuple raises `ValueError`.

Both `record_system_audio()` and `record_device()` accept `exclude=`.
To exclude your own program, look it up with
`process = catap.find_process_by_pid(os.getpid())`. If the result is
`None`, stop setup. Otherwise, pass `exclude=[process]`. Helpers with
their own PIDs are separate sources.

An unresolved exclusion stops setup. If Core Audio omits a requested ID
from the new tap, the session refuses to start. These checks only cover
startup. To limit a recording to specific apps, select them directly.

## Command line

In a uv project, prefix each command with `uv run`. For one-off commands,
replace `catap` with `uvx catap`. Choose a fresh output path for each take.
If `catap` can't find an app you asked it to exclude, recording won't start.

```bash
# Discover apps, devices and visible taps
catap list-apps
catap list-apps --all
catap list-devices
catap list-taps

# Record apps, system audio, a device, a visible tap, or bundle IDs
catap record Safari -d 30 -o browser.wav
catap record Safari Music -d 30 -o both.wav
catap record --pid 1234 -d 30 -o app.wav
catap record Spotify --mute -d 60 -o muted.wav
catap record Spotify --mute-when-tapped -d 60 -o tapped.wav
catap record --system -e Music -e Zoom -d 30 -o filtered.wav
catap record --device "MacBook Pro Speakers" -d 30 -o speakers.wav
catap record --tap "$TAP_UID" -d 30 -o visible.wav
catap record --bundle-id com.apple.Music -d 30 -o music.wav

# Record separate tracks on one clock
catap record-multitrack Safari Music -d 30 -o apps/
catap record-multitrack Safari --with-mic -d 30 -o call/
```

Replace `1234` with a PID from `catap list-apps`. Set `TAP_UID` from `catap list-taps`
before using `--tap`. The `--bundle-id` option requires macOS 26 or later.

- With `--device`, exclude apps by name. The `--exclude-pid` and
  `--exclude-audio-object-id` options apply to `--system`.
- The CLI disallows `--mute` and `--mute-when-tapped` with `--system`.
- `record-multitrack` requires at least two tracks. Choose two apps, or
  one app with `--with-mic`. The Python API also accepts one app alone.

Without `-d`, recording continues until Ctrl-C or a failure. Ctrl-C during
startup cancels the take. Once the CLI starts announcing the recording,
Ctrl-C stops and saves it, even if no frames arrived.

## Python sessions

`record_for()` handles timed recordings. For more control, use a
`with` block. This one waits up to five seconds. A capture failure ends
the wait early and raises an exception when the block exits.

```python
from catap import record_process

session = record_process("Safari", "safari.wav")
with session:
    session.wait_for_capture_failure(timeout=5)

print(f"Recorded {session.duration_seconds:.2f} seconds")
```

If you call `start()` yourself, call `stop()` in a `finally` block and
check for errors. If your program continues after an interrupt, see
[Ctrl-C and shutdown](reliability.md#ctrl-c-and-shutdown).

### Session options

- `mute=True` mutes tapped apps for the session lifetime. Pass
  `mute=TapMuteBehavior.MUTED_WHEN_TAPPED` to mute only while a client reads
  the tap. See [mute behavior](mute-behavior.md) for cases where a tap
  outlives its recorder.
- `mono=True` mixes process, system, or bundle-ID taps to mono. Device taps
  keep the device stream's native format.
- `visible=True` exposes a single-track tap to other Core Audio clients.
  Multitrack sessions always create private taps.
- `drift_compensation_quality=` accepts a `DriftCompensationQuality` member
  (`MINIMUM`, `LOW`, `MEDIUM`, `HIGH`, `MAXIMUM`) or `None` to keep Core
  Audio's default.

## Streaming PCM

Pass `on_buffer=` with or without an output path. Each `AudioBuffer`
holds immutable interleaved PCM bytes in `data`, a `frame_count`, the
stream `format` and, when available, an `input_sample_time`.

For float32 audio, `np.frombuffer(buffer.data, dtype=np.float32)`
gives a read-only view without copying. Use
`.reshape(buffer.frame_count, buffer.format.num_channels)` for one
row per frame. NumPy is optional.

Run `uv run examples/stream_pcm.py Safari` from a checkout to see how
to process audio in a loop. The [example](../examples/stream_pcm.py)
queues up to 32 buffers, reports a slow consumer and handles the last
buffers delivered during a clean stop.

### Request a stop when audio arrives

A worker thread calls `on_buffer`. Calling `stop()` or `close()` from that
callback would make the worker wait for itself. Tell the owning thread
when you detect a nonzero sample and let it close the session. A timeout
prevents a silent source from blocking the owner forever.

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

`stop()` drains queued buffers and waits for the current callback to
return. A blocked callback can hang shutdown. Inside a callback, check
`session.capture_failed`. An indefinite `wait_for_capture_failure()` on
the same recording raises `RuntimeError` if it would have to wait.

## Multitrack capture

`record_multitrack()` gives each app a track on a shared clock. To add
a microphone, pass `microphone=True` for the default input or specify
a device name, UID or `AudioDevice`.

```python
from catap import record_multitrack

session = record_multitrack(["Safari", "Music"], "session/", microphone=True)
session.record_for(30)
print(session.track_labels, session.track_captured_only_silence)
```

Microphone capture is experimental and needs Microphone permission.
In `track_labels` and `output_paths`, input streams come first, followed
by apps in selection order.

`catap` creates a missing output directory. Pass `output_dir="."` to save
in the current directory. Explicit `output_paths=` must name distinct files
in existing directories. Use `None` for a track that should only stream.
The `on_track_buffer` callback receives `(track_index, buffer)`.

If any track fails during capture, `catap` leaves all existing WAVs
in place. Check the error for the locations of partial recordings.
See [multitrack timing](core-audio-notes.md#multitrack-timing) and
[recovering a failed save](reliability.md#recovering-a-failed-multitrack-save).

## Live taps

The following recording starts with Safari. After five seconds, Music
joins the mix. Start playback in both apps first.

```python
from catap import record_processes

session = record_processes(["Safari"], "out.wav")
with session:
    if not session.wait_for_capture_failure(timeout=5):
        session.set_processes(["Safari", "Music"])
        session.wait_for_capture_failure(timeout=5)
```

Run `set_processes()` and `set_mute_behavior()` on the thread that
manages the session. These updates require system audio permission.
A concurrent update or a stop during process lookup can raise
`RuntimeError`. On the main thread, the first Ctrl-C lets the update
finish before raising. After a second Ctrl-C the change can still take
effect in the background.

Only an inclusive process list supports `set_processes()`. Bundle-ID
taps and exclusion taps, including system audio taps, raise `ValueError`.
For a borrowed tap, the live tap description determines which edits are
allowed. Core Audio can add a bundle ID to a process tap. A borrowed tap
with a bundle ID refuses process updates.

To record an existing visible tap created elsewhere, look it up with
`list_audio_taps()`. The session uses the tap's settings and leaves it in
place on stop.

```python
from catap import list_audio_taps, record_tap

tap = next((t for t in list_audio_taps() if t.name == "Shared Mix"), None)
if tap is None:
    raise SystemExit("Create a visible tap named Shared Mix first")
record_tap(tap, "shared.wav").record_for(5)
```

`get_tap_description(tap_id)` and `set_tap_description(tap_id, description)`
read and update the Core Audio property directly. A format change during
recording can fail the capture. Create a new session to change the channel
layout or target device.

## Watching Core Audio changes

`catap.events` delivers Core Audio property-change notifications on a
`catap`-owned dispatcher thread, never the HAL thread.

```python
import time

from catap import events


def on_change(event: events.AudioPropertyEvent) -> None:
    print("audio processes changed", event.selector_fourcc)


with events.watch_audio_processes(on_change):
    time.sleep(10)
```

You can also watch devices, taps, default output changes, and arbitrary
property selectors. See
[src/catap/events.py](../src/catap/events.py)
or run `catap watch` and press Ctrl-C to stop.

## Low-level API

Use `AudioRecorder` or `MultitrackAudioRecorder` when you need to control
the lifetime of a tap. `RecordingSession` normally manages it for you.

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
tap_desc.mute_behavior = TapMuteBehavior.UNMUTED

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

The `with` block calls `start()` on entry and `close()` on exit. If
cleanup fails, call `close()` again. Destroy a manually created tap only
when the recorder has stopped and `needs_cleanup` is false. A muted tap
can keep the process muted until you destroy it.

## Installation

Wheels include the universal2 native library. Building from source requires
the macOS command line developer tools. CI covers CPython 3.11 through
3.15, including free-threaded 3.13t, 3.14t and 3.15t, on macOS 15 and 26.

For projects that also support other platforms or older Python versions,
add an environment marker.

```bash
uv add "catap; sys_platform == 'darwin' and python_version >= '3.11'"
```

Import `catap` only where it's supported. The marker checks the platform
and Python version. It can't check that macOS is at least 14.2.

App bundles using Core Audio taps should include
`NSAudioCaptureUsageDescription` in their `Info.plist`. Sandboxed apps
still need their usual sandbox configuration. Core Audio taps do not
add a separate system audio capture entitlement.
