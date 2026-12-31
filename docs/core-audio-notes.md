# Core Audio Notes

## Implemented

- List audio processes (with running/input/output state), devices, streams,
  and visible taps.
- Build every public `CATapDescription` variant: process mixdowns (stereo or
  mono), global taps with exclusions, device-stream taps, and macOS 26
  bundle-ID taps with process restore.
- Create and destroy process taps; read and set tap descriptions on live
  taps (`kAudioTapPropertyDescription` is settable, TCC-gated); read tap
  stream formats.
- Translate PIDs to process objects and UIDs to taps through the dedicated
  translation properties instead of scanning.
- Watch property changes (process list, tap list, device list, default
  output device, tap format) through `AudioObjectAddPropertyListener`,
  delivered on a catap dispatcher thread.
- Record a single tap through a private aggregate device, or multiple taps
  (plus an optional input device) through a shared aggregate. The IOProc
  receives one buffer per input stream and enqueues each callback as an
  atomic group.
- Record packed, interleaved linear PCM through the bundled native IOProc.
- Optionally set Core Audio's drift-compensation quality (`minimum` through
  `maximum`) for every tap in a capture aggregate, leaving Core Audio's
  default unchanged when omitted.
- Watch for tap format changes and tap destruction. Multitrack recordings
  also watch the aggregate's nominal sample rate and each input stream's
  virtual format. A notification triggers a property read. The aggregate can
  send a rate notification even when its rate stays the same. With a hardware
  input as the clock, the tap and its virtual stream can report a different
  rate while the delivered rate and PCM layout stay unchanged.
- Report dropped buffers when the native ring or a worker queue fills.
  A native drop affects all tracks and outputs. The WAV queues admit or
  skip a whole group together, independently of the callback queues.
- `capture_failed` and `wait_for_capture_failure()` expose a sticky failure
  flag so `record_for()` and the CLI can wake early while keeping cleanup on
  the owning thread.

On a confirmed aggregate format change the drain stops passing new groups to
the workers. Already queued groups can still reach files and callbacks.
Notifications are asynchronous and registration is best effort. The check
at `stop()` catches a persistent change, but a change that reverses before
any property read can go undetected.

Unsupported tap formats fail at startup. Core Audio reports an unsatisfiable
description (such as a global non-mixdown tap) by returning tap ID 0, which
`create_process_tap` turns into an error.

## Recovering an unfinished WAV

Wait for cleanup to finish or the recording process to exit. Keep the
original `.partial` file and try opening a copy with a `.wav` extension.
Most `stop()` errors leave a complete header. If the process died during
recording or `stop()` couldn't finish the header, the length may be wrong.
A damaged file signature can prevent even FFmpeg from opening the file.

If the duration is wrong or the end is missing, use
[FFmpeg](https://ffmpeg.org/ffmpeg-formats.html) to write a fresh header.
Check the input codec first, replacing the example filename with yours.

```sh
ffprobe -v error -select_streams a:0 -show_entries stream=codec_name,sample_rate,channels \
  "meeting.wav.3f9a2c1b.partial"
```

For `pcm_s16le` input, run the command below. For `pcm_s24le` or
`pcm_s32le`, substitute that codec after `-c:a` to keep the sample depth.
Choose a fresh output path with enough space for a second copy.

```sh
ffmpeg -n -ignore_length 1 -i "meeting.wav.3f9a2c1b.partial" \
  -map 0:a:0 -c:a pcm_s16le -rf64 auto "recovered.wav"
```

`-n` protects an existing output. FFmpeg reads past the unfinished length,
can discard a trailing fraction of a frame and switches to RF64 for large
files. It can warn about the placeholder length or a corrupt final packet.
Check the recovered duration and listen near the end. Recovery cannot
restore audio that never reached disk.

## Multitrack timing

All tracks share the aggregate device's sample clock. Within a continuous
recording, `AudioBuffer.input_sample_time` gives a buffer's position on
that clock when available. A clock reset may repeat earlier positions.
Each track has its own worker, so callbacks can run at different times.

The audio within those buffers can have different delays. In a local test
on macOS 27.0.1 at 48 kHz, the same signal appeared about 48 frames (1 ms)
later on the second app tap than on the first. The offset changed with
drift-compensation quality and the choice of clock. Measure with a shared
reference signal on your route before compensating for any delay.

## Unsupported

- Automatic recovery after sleep/wake, a vanished aggregate or IOProc, or
  device switches that change the stream format. Switching the default output
  device without changing the stream format kept working in local testing.
  Detectable faults fail the recording rather than reconnecting.
- Non-interleaved, compressed, padded, or unusual stream formats.
- Live mutation of a running aggregate's tap list
  (`kAudioAggregateDevicePropertyTapList`); sessions recreate instead.
- Core Audio areas outside process taps and simple device metadata:
  controls, clocks, plug-ins, and AudioServerPlugIn drivers.
- Crash recovery during the final multi-file save in multitrack sessions: an
  abrupt process kill or power loss mid-save is not journal-recovered.

## Empirical behaviors (macOS 26.2)

- A multi-tap aggregate delivers exactly one IOProc buffer per tap, in
  tap-list order; with a hardware input subdevice, the subdevice's input
  streams come first, then the taps.
- With a hardware input subdevice as the aggregate's clock, every stream
  delivers frames at the aggregate's nominal sample rate, but a tap stream's
  `kAudioStreamPropertyVirtualFormat` still reports the tap's own rate (a
  48 kHz tap behind a 44.1 kHz microphone reports 48 kHz; observed on macOS
  26.4). Both recorders take every track's rate from the aggregate's
  `kAudioDevicePropertyNominalSampleRate`.
- An aggregate with one tap and no input device reports the tap's own stream
  layout and sample rate (measured on macOS 27 at 48 and 44.1 kHz for global,
  mixdown, and device-stream taps).
- Non-mixdown taps require a device UID and stream; a global non-mixdown
  description "succeeds" with tap ID 0.
- `CATapDescription.processRestoreEnabled` defaults to true on macOS 26.
- Setting `kAudioTapPropertyDescription` without System Audio Recording
  permission fails with `!hog` (kAudioDevicePermissionsError).
