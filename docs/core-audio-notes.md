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
  (plus an optional input device) through a shared aggregate as
  sample-synchronized tracks. The IOProc receives one buffer per aggregate
  input stream and enqueues each callback as an atomic group.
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
