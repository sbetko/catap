# catap

[![CI](https://github.com/sbetko/catap/actions/workflows/ci.yml/badge.svg)](https://github.com/sbetko/catap/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/catap.svg)](https://pypi.org/project/catap/)
[![Python versions](https://img.shields.io/pypi/pyversions/catap.svg)](https://pypi.org/project/catap/)
[![MIT License](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/sbetko/catap/blob/main/LICENSE)

Record macOS system audio or individual apps from Python. Save a WAV file,
stream PCM buffers to a callback, or record each app on a separate track.

`catap` uses Apple's Core Audio process taps. You keep your usual output
device and volume controls. No loopback driver is required.

**macOS 14.2+ · Python 3.11+ · Apple silicon and Intel**

## Quick start

Install with `python -m pip install catap` or `uv add catap`.

Play something you can recognize. This records five seconds of system
audio without opening the microphone. Choose a fresh filename because
a successful save replaces an existing file.

```python
import catap

session = catap.record_system_audio("mix.wav")
session.record_for(5)
```

If macOS asks, allow system audio recording for the app running Python,
usually Terminal or your IDE. Play back `mix.wav`. If it's silent,
[check permissions](#permissions).

With [uv](https://docs.astral.sh/uv/), you can also record from the command
line without creating a project.

```bash
uvx catap record --system -d 5 -o system.wav
```

## Record an app

If Safari and Music are both playing, you can record just Safari and
still hear both apps.

```python
import catap

catap.record_process("Safari", "safari.wav").record_for(10)
```

Run `catap list-apps` during playback to see which processes produce
audio. Browsers sometimes play sound through a helper process. If a
name matches several processes, [choose one by PID](https://github.com/sbetko/catap/blob/main/docs/recording.md#choosing-a-source).
If the app restarts, create a new session.

## Choose a source

Each function returns a session. To start recording, call `record_for()`,
use a `with` block or pair `start()` with `stop()`.

| To record | Create a session with |
| --- | --- |
| Two apps in one mix | `catap.record_processes(["Safari", "Music"], "both.wav")` |
| One WAV per app | `catap.record_multitrack(["Safari", "Music"], "tracks/")` |
| System audio except Music | `catap.record_system_audio("filtered.wav", exclude=["Music"])` |
| A specific output device | `catap.record_device("MacBook Pro Speakers", "speakers.wav")` |
| An app across restarts on macOS 26+ | `catap.record_bundle_ids(["com.apple.Music"], "music.wav")` |
| [An existing visible tap](https://github.com/sbetko/catap/blob/main/docs/recording.md#live-taps) | `catap.record_tap(tap, "shared.wav")` |

Exclusions apply to the processes found during setup. A restarted app
or a new helper can still enter the mix. If you only want audio from
specific apps, select them directly.

## Multitrack capture

To edit your voice separately from Safari's audio, record both into a
new directory. `microphone=True` adds the default input device.

Microphone capture is experimental. It's available in multitrack sessions
and requires separate [Microphone permission](https://support.apple.com/guide/mac-help/control-access-to-the-microphone-mchla1b1e1fe/mac).

```python
import catap

session = catap.record_multitrack(["Safari"], "call/", microphone=True)
session.record_for(30)
print(session.track_labels)
```

Each track gets its own WAV. `track_labels` lists the microphone tracks
first, one per input stream, then the apps in selection order.

The tracks share a clock, but devices and apps can have different delays.
For precise alignment, record a common sound and measure the offset.

## Streaming PCM

Omit the path to stream without saving a file. Each `AudioBuffer` holds
immutable, interleaved PCM bytes you can keep after the callback returns.
This example measures the peak sample in a float32 stream.

```python
import catap

peak = 0.0


def measure(buffer: catap.AudioBuffer) -> None:
    global peak
    if not buffer.format.is_float or buffer.format.bits_per_sample != 32:
        raise ValueError(f"Expected float32 PCM, got {buffer.format}")
    samples = memoryview(buffer.data).cast("f")
    peak = max(peak, max(map(abs, samples), default=0.0))


session = catap.record_system_audio(on_buffer=measure)
session.record_for(5)
print(f"{session.frames_recorded} frames, peak {peak:.4f}")
```

Pass a path as well as `on_buffer` to save a WAV while you stream.
Keep callbacks short. `stop()` waits for them to return, so call it from
the thread that owns the session. For slower processing, see the
[streaming example](https://github.com/sbetko/catap/blob/main/examples/stream_pcm.py).

## Command line

```bash
catap list-apps
catap list-devices
catap record Safari Music -d 30 -o apps.wav
catap record-multitrack Safari Music -d 30 -o apps/
```

Without `-d`, press Ctrl-C to stop and save. In a uv project, prefix
each command with `uv run`. Run `catap record --help` or
`catap record-multitrack --help` for all options.

The [recording guide](https://github.com/sbetko/catap/blob/main/docs/recording.md)
covers app selection, muting, changing sources during capture, and working
with Core Audio taps directly.

## Permissions

In **System Settings → Privacy & Security →
[Screen & System Audio Recording](https://support.apple.com/guide/mac-help/control-access-screen-system-audio-recording-mchld6aa7d23/mac)**,
allow system audio for the app running your code. You can grant audio
access alone. Restart the app after changing permissions and try again
with a source you can hear.

| What you see | What to check |
| --- | --- |
| `session.frames_recorded == 0` | No frames arrived. Check the output device and try a longer recording. |
| Frames arrived and `session.captured_only_silence` is true | Every captured byte was zero. Check playback, app selection and system audio permission. |
| Only some tracks are silent | Compare `session.track_labels` with `session.track_captured_only_silence`. Check each source separately. |

A working microphone doesn't confirm permission to record app audio.
Silence alone can't tell you whether macOS denied access.

## Checking for gaps

`session.sample_time_discontinuities` counts jumps in the input sample
clock. A jump can indicate [missing audio](https://github.com/sbetko/catap/blob/main/docs/reliability.md#checking-for-gaps).

During an output switch, Core Audio can deliver silence with regular
timestamps. The counter won't catch that. For continuous recording,
choose your output before you start and keep it connected.

## Output files

`catap` writes integer PCM WAV files. It converts float32 audio to 16-bit
PCM on disk. Recordings that reach 4 GiB switch to RF64.

During capture, `catap` writes beside the output path, for example
`mix.wav.3f9a2c1b.partial`. A clean stop moves the file into place,
even if no frames arrived.

If capture fails, `catap` keeps recorded audio in partial files and
leaves earlier recordings alone. If the final save fails, some
files may already have moved. Check the paths in the error before
moving anything.

Use `record_for()` or a `with` block to close the session promptly.
If Python can't start a helper thread, Ctrl-C can interrupt cleanup.
See [Reliability and recovery](https://github.com/sbetko/catap/blob/main/docs/reliability.md)
for handling interruptions and recovering a failed save.

## How it works

For an app recording, `catap` looks up the process in Core Audio,
creates a process tap and adds it to a private aggregate device.
It doesn't create a virtual microphone for other apps.

A native callback copies each group of buffers into a preallocated ring.
When the ring is empty, the reader waits on a private Mach semaphore
with the GIL released. The callback signals the reader when needed.
Separate workers write WAV files and run Python callbacks.

[Core Audio formats and limits](https://github.com/sbetko/catap/blob/main/docs/core-audio-notes.md) ·
[Performance notes](https://github.com/sbetko/catap/blob/main/docs/performance.md) ·
[Mute behavior](https://github.com/sbetko/catap/blob/main/docs/mute-behavior.md)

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

Building from source requires the macOS command line developer tools.
For projects that support several platforms, see the
[installation notes](https://github.com/sbetko/catap/blob/main/docs/recording.md#installation).

<details>
<summary>Free-threaded Python and live audio checks</summary>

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

Add `CATAP_RUN_TONE_INTEGRATION=1` to play test tones, change live
taps, capture the microphone and test app relaunches. Follow the
[release checklist](https://github.com/sbetko/catap/blob/main/RELEASE.md)
for setup.

The interruption test sends `SIGINT` during real calls to `start()` and
`stop()`. It creates private taps and plays no audio. The default is 80
trials per case. For comparisons, aim for about 100 signals per case.

```bash
CATAP_RUN_INTERRUPT_STRESS=1 CATAP_INTERRUPT_STRESS_TRIALS=400 \
  uv run --group dev pytest tests/test_interrupt_stress.py
```

</details>

## License

[MIT](https://github.com/sbetko/catap/blob/main/LICENSE)
