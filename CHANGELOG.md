# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

## [0.8.0] - 2026-12-31

### Upgrading from 0.7.0

- `catap record` now stops before recording if any requested exclusion
  cannot be resolved. Previously, a missing app name, PID or audio object
  ID produced a warning and the command recorded without that exclusion.
  Scripts that listed optional exclusions must now omit absent processes.
- An empty `include` in `record_device()` or `RecordingSession.from_device()`
  now raises `ValueError` instead of recording every app on the device.
  Omit `include` to record the device mix, including in wrappers that
  pass only an `exclude` list.
- Empty strings as Python output paths or directories now raise `ValueError`.
  With a callback they could silently disable a WAV. An empty directory
  string could cause files in the current folder to be replaced. Use
  `None` to stream a track without saving it, or `"."` to select the
  current directory.
- Multitrack sessions now reject hard links to the same output file when
  you build the session, before creating any taps. Startup rechecks paths
  in case the files or current directory changed.
- Fixed overlapping session starts leaving a hidden recording running,
  and an earlier `record_for()` stopping a later take. Overlapping control
  calls can raise `RuntimeError`. To keep each timer tied to its recording,
  `record_for()` no longer calls session subclass overrides of `start()`,
  `wait_for_capture_failure()` or `close()`.
- The bundled native library now uses ABI version 4. If you set
  `CATAP_NATIVE_COREAUDIO_PATH`, rebuild the library from the same revision
  or unset the variable to use the bundled copy.

### Recording and recovery

- On a capture failure, `stop()` now keeps recorded audio beside the
  requested output in a file like `meeting.wav.3f9a2c1b.partial`. Existing
  output files stay in place. The error lists the retained paths and, for
  multitrack recordings, their track numbers. Tracks with no audio leave
  no file. If you record to scratch paths, delete the partial files when
  you no longer need them.
- Recordings now appear as `.partial` files as soon as capture starts.
  Previously, a hidden `.tmp` file could appear empty after a crash.
  If the process dies before the WAV header is complete, some readers
  stop near 4 GiB. [Recover the complete frames with FFmpeg](docs/core-audio-notes.md#recovering-an-unfinished-wav).
- When closing a large WAV, catap writes the 64-bit sizes before changing
  the file signature to RF64. If the size write fails, readers can still
  open the partial file as an unfinished WAV.
- If a multitrack save fails, `catap` now checks file identities before
  restoring earlier recordings or deleting backups. It leaves uncertain
  paths alone and reports them separately. Saving to a vacant path requires
  exclusive rename or hard-link support on the destination filesystem.
- The CLI now retries cleanup after a failed multitrack save. In Python,
  check `needs_cleanup` and catch `OSError`. Save and backup cleanup errors
  can now be subclasses of `OSError`. See [multitrack recovery](docs/reliability.md#recovering-a-failed-multitrack-save).
- WAV writing and callbacks now have separate queues and threads when both
  are requested. A slow callback can overflow its queue while the WAV keeps
  all the audio. `stop()` reports the affected queue and keeps recorded
  audio in partial files as with other capture failures.
- If AudioToolbox reports an unexpected byte count after converting a
  buffer, the recording now fails without replacing an existing WAV.
- If Core Audio fails to stop a device, the drain thread still sends
  queued audio to the partial file and callbacks. It stops reading once
  it has drained the backlog it saw at shutdown, even if the device
  keeps sending audio. The recording still fails.
- `needs_cleanup` no longer stays `True` when deleting an unused partial file
  fails. The error is reported once.
- Capture failures no longer end with `; discarding output`. `Failed to
  finalize temporary WAV file` and `Failed to close temporary WAV file` are now
  `Failed to finalize WAV file` and `Failed to close WAV file`, and `Failed to
  discard temporary WAV file` is now `Failed to delete unused partial file`.

### Audio sources and timing

- Sessions and recorders expose `sample_time_discontinuities`. The CLI
  warns about jumps in the input sample clock, which can indicate gaps
  even when the recording finishes successfully.
- A detected change in the aggregate sample rate or stream format now
  fails a multitrack recording even if the format returns to normal
  before `stop()`. If the microphone sets the clock, a resampled tap can
  change its own rate without failing an otherwise unchanged recording.
- A recording session now refuses to start when a newly created tap is
  missing a requested process exclusion. This can happen if an excluded
  app has quit since the session was built. Create a fresh session after
  an app restarts.
- Fixed `set_processes()` rejecting a session's own process tap when Core
  Audio added a bundle ID. A bundle-ID session still refuses process
  changes after the app quits. Changing mute now keeps the requested
  sources for the next take.
- Process and device names made up entirely of whitespace no longer
  select an app or device by partial match.
- Prevented a mute change and a process change from overwriting each other.
  Concurrent live tap changes on one session can now raise `RuntimeError`.
  A single Ctrl-C on the main thread lets an update finish before raising.

### Failure reporting

- Multitrack errors for native drops now report groups and frames per
  track. If the device is still running or the counts don't divide evenly
  by the track count, the error reports totals across tracks.
- A full native ring can now wake `wait_for_capture_failure()` even if
  audio keeps arriving faster than the drain thread can read it. Previously
  the thread checked for dropped or rejected buffers only after catching up.
- A thread waiting in `wait_for_capture_failure()` wakes when that capture
  ends, even on a clean stop. Restarting cannot change the result of an
  earlier wait. Interrupting a wait no longer risks blocking failure
  reporting and shutdown.
- Calling `wait_for_capture_failure()` from the recording's own callback
  now raises `RuntimeError` if it would wait indefinitely. Check
  `capture_failed` there to avoid holding up `stop()`.
- `capture_failed` now stays `False` after a failed `start()`. Previously it
  depended on how far `start()` got.
- Fixed status queries raising `AttributeError` or `IndexError` while
  another thread started a recording or recovered from a failed start.

### Interrupts and shutdown

- Ctrl-C during CLI startup cancels the take and leaves previous files
  alone. Once the CLI starts announcing a recording, Ctrl-C still stops
  and saves it.
- If a pipe breaks while the CLI announces a recording, it keeps any
  audio in partial files and leaves previous recordings untouched.
  Ctrl-C still saves the take if the pipe closes at the same time.
- Fixed a deadlock when Ctrl-C interrupted a previous Ctrl-C handler
  or the start of a wait in `catap watch`.
- Fixed a separate race that could leave `catap watch` or a main-thread
  `wait_for_capture_failure()` waiting for another event after Ctrl-C.
- Fixed a canceled start replacing an existing WAV or discarding a later
  take when Ctrl-C was pressed twice. A recording can now replace a file only after startup
  succeeds.
- `record_for()` now closes its own take if Ctrl-C arrives after startup
  and before it begins waiting.
- If a second Ctrl-C interrupts `record_for()` while it saves, the next
  control call on the main thread waits for that cleanup to finish.
- Fixed a hang when the first Ctrl-C arrived just before the main thread
  blocked and the second failed to interrupt a stuck `stop()`.
- A callback that tries to stop its own session can no longer prevent the
  owning thread from closing it at the end of a `with` block.
- Pressing Ctrl-C just as a lifecycle helper starts no longer leaves an
  unstarted thread holding the recorder in memory. On CPython 3.14, this
  also fixes a hang in `start()`, `stop()`, or `close()`.
- When Python can start threads, the exit hook now defers the first
  Ctrl-C while it checks for active recordings, starts workers and
  waits for them. Without threads, the hook still tries to stop the
  other recordings if Ctrl-C interrupts a stop.
- If a second Ctrl-C interrupts the wait for `stop()`, `close()` or
  `start()`, the exit hook now gives background cleanup up to 30 seconds
  in total to finish and report any errors. Previously, an error could
  be lost or Python could abort.
- During late interpreter finalization, closing a recorder or session
  no longer waits for suspended audio threads, helpers or tap updates.
  CPython 3.11 could accept a new helper thread but never run it.

### Performance

- The native reader now waits for audio on a private Mach semaphore
  instead of polling every millisecond. This can lower CPU use and
  delivery latency. Very small buffers can cost more CPU. See the
  [performance notes](docs/performance.md) for the tradeoffs.
- Recording more than once in the same process uses less memory. In local
  testing, the native ring of a second float32 stereo recording took about
  4 MiB instead of 32 MiB at the default `max_pending_buffers`.
- Before recording, `catap` touches enough memory in each ring slot for
  at least 512 frames in every supported format, or 2,048 frames of
  float32 stereo. This reduces page faults during capture.

## [0.7.0] - 2026-12-22

- `import catap` now imports `catap.events` explicitly and lists `events` in
  `catap.__all__`, so type checkers accept `catap.events`.
- Fixed `MultitrackAudioRecorder` rejecting an output path that starts with
  `~` as a duplicate of the same path under the home directory. catap does not
  expand `~`, so the two paths name different files.
- Fixed `MultitrackAudioRecorder` accepting two output paths that macOS
  treats as the same filename when they differ in both case and Unicode
  normalization.
- Passing a single `str` or `Path` for `output_paths` in
  `MultitrackAudioRecorder`, `MultitrackRecordingSession`, or
  `record_multitrack` now treats it as a single-track path. Previously, a
  string was iterated by character and a `Path` raised `TypeError`.
- Property watches in `catap.events` now reject integers outside the unsigned
  32-bit range (`ValueError`) and non-`int`/`str` selectors including `bool`
  (`TypeError`). Previously, out-of-range integers were truncated to a
  different selector, `True` watched selector 1, and other types raised
  `AttributeError`.
- Fixed helper processes sharing a bundle ID all appearing under the same
  name (for example, every WebKit GPU helper showing up as "Safari Graphics
  and Media", causing `catap record Safari` to fail as ambiguous). Process
  names are now looked up by PID.
- Audio processes with no running-application record (daemons and some app
  helpers) are now named after their executable instead of "Unknown", so
  name queries can match them. `find_process_by_name` skips the calling
  process, so `catap record python` can't select catap itself.
- `find_process_by_name` now raises `AmbiguousAudioProcessError` when a
  query matches both one process's name and another's bundle ID (previously,
  the name match won).
- Pressing Ctrl-C during `stop()` or `close()` on the main thread no longer
  cuts the call short. The recording is saved and any taps the session
  created are destroyed before `KeyboardInterrupt` is raised. Previously,
  an interrupted `stop()` often lost the recording and could leave taps
  alive until the process exited. A second Ctrl-C is raised immediately,
  and the call finishes on a helper thread.
- Pressing Ctrl-C during `start()` on the main thread now rolls back startup
  before `KeyboardInterrupt` is raised. The capture is stopped without writing
  to disk, and any taps the session created are destroyed. Previously, an
  interrupted `start()` could leave a capture running or leak a thread or tap.
- Fixed `MultitrackAudioRecorder.stop()` reporting that a tap disappeared
  during capture when the tap was destroyed after the capture had ended. This
  happened when `stop()` was called again to finish a failed cleanup, or to
  clean up after a failed `start()`. Only the `stop()` that ends a capture
  checks its taps now.
- Fixed `MultitrackAudioRecorder.start()` leaving cleanup pending when the
  drain thread (which reads captured audio from the native ring) could not be
  started. `start()` now releases everything it created before raising, so the
  recorder can be started again without calling `stop()` first.
- Fixed `MultitrackAudioRecorder.stop()` discarding every track when it
  couldn't release the IOProc or aggregate device after the capture ended. The
  tracks are now saved, matching `AudioRecorder`: `stop()` still raises,
  `needs_cleanup` stays `True`, and calling `stop()` or `close()` again
  finishes cleanup. Capture failures (dropped buffers, a vanished tap, or a
  format change) still discard every track.
- Added `AudioRecorder.close()` and context-manager support (`with
  AudioRecorder(...)`), matching `MultitrackAudioRecorder`. `close()` stops a
  running recording or retries pending cleanup from a failed `start()`,
  `stop()`, or `close()`, and does nothing otherwise. The `with` block calls
  `start()` on entry and `close()` on exit. If the block raises and `close()`
  raises an `Exception`, the block's exception propagates with the cleanup
  error attached as a note.
- Fixed `stop()` deleting captured audio when it can't move the temporary WAV
  file to the output path (for example, if the output path became a
  directory). The temporary WAV file now stays beside the output path, and
  `stop()` raises `OSError` naming it (`Failed to save the recording to
  <path>: <reason>. The recorded audio was kept in <file>` for
  `AudioRecorder`, or `Failed to save the recording: <reason>. The recorded
  audio was kept in ...` for `MultitrackAudioRecorder`). For any failed save,
  `MultitrackAudioRecorder` now raises a plain `OSError` (never a subclass
  such as `PermissionError`) with the original exception as `__cause__`.
  Previously it raised `RuntimeError` when an output path changed or appeared
  mid-save, and the filesystem's own exception otherwise. Code that caught an
  `OSError` subclass must now catch `OSError`. It keeps every track's
  temporary file and restores any files already replaced. Failed captures are
  still discarded.
- Fixed `MultitrackAudioRecorder.stop()` reporting success when a track's
  temporary file was deleted during recording and an older file already
  existed at that track's output path. The older file was left in place as if
  it were the new track. `stop()` now raises `OSError` naming the missing
  temporary file, keeps the other tracks' temporary files, and leaves existing
  files untouched.
- Fixed `MultitrackAudioRecorder.stop()` leaving `needs_cleanup` `True` when
  the audio device could not be stopped but the recorder had released
  everything it held. `start()` was refused, and `MultitrackRecordingSession`
  kept its taps, so an app it had muted stayed muted, until `stop()` or
  `close()` was called again. `stop()` still raises the error and discards
  the tracks, and now leaves nothing to retry.
- Fixed `MultitrackAudioRecorder.stream_formats` still describing the previous
  recording after a `start()` that failed, although `frames_recorded` and the
  other counters had been reset. `stream_formats` is now cleared together
  with the counters when `start()` begins. `AudioRecorder` does the same with
  `stream_format` and its counters, where a `start()` that failed early used
  to leave the previous recording's values.
- Fixed `with MultitrackAudioRecorder(...)` dropping an error from `close()`
  when its block had raised. The block's exception is still the one raised,
  and the error from `close()` is now added to it as a note. A Ctrl-C pressed
  while `close()` was running was dropped the same way and is now raised.
- Fixed `with RecordingSession(...)` and `with MultitrackRecordingSession(...)`
  not raising a Ctrl-C pressed while `close()` was running when the block had
  raised. `KeyboardInterrupt` was added to the block's exception as a note,
  and is now raised.
- `AudioRecorder` and `MultitrackAudioRecorder` now share an implementation,
  with five caller-visible changes:
  - `AudioRecorder` now reads its stream format from the aggregate device
    rather than the tap, matching `MultitrackAudioRecorder`. A single-tap
    aggregate reports the tap's own layout and sample rate, so the WAV header
    and `stream_format` are expected to stay the same.
  - `AudioRecorder` errors for a tap format that changed or couldn't be read
    now include the tap ID (for example, `Tap 123 stream format changed during
    capture`).
  - `MultitrackAudioRecorder` error notes now use `AudioRecorder`'s wording
    (`Failed to stop recording cleanly` and `Cleanup failure during recorder
    startup`), without the word "multitrack".
  - `AudioRecorder.stop()` now waits at most 30 seconds for the drain thread,
    matching `MultitrackAudioRecorder.stop()`. If the thread hasn't exited by
    then, `stop()` raises `RuntimeError`, discards the recording, and leaves
    `needs_cleanup` `True`. Call `stop()` or `close()` again to retry cleanup.
  - Recordings still running at interpreter exit are stopped and saved as
    before, but a `stop()` override on a recorder subclass is no longer called.
- Reworded multitrack output-path error messages to use "output path",
  "output file", and "saving" consistently instead of "destination" and
  "published": duplicate-path `ValueError` messages now say `refer to the same
  output file`, and failed-save errors from `MultitrackAudioRecorder.stop()`
  now say `Output path is not a regular file`, `Output file changed while
  saving`, and `A file appeared at the output path while saving`.
- Reworded recorder error messages and notes to use "worker thread", "drain
  thread", "Core Audio", "IOProc", and "temporary WAV file" consistently:
  - Worker thread and output errors and notes now say `before they reached the
    worker thread`, `before they reached the worker threads`, `because the
    worker thread fell behind`, `Worker thread failed`, `Failed to finalize
    recording output`, `Cleanup failure while starting worker thread`, `Failed
    to stop worker threads during cleanup`, `Worker threads accepted unequal
    frame totals`, `Failed to finalize temporary WAV file`, and `Failed to
    close temporary WAV file`.
  - Drain thread errors and notes now say `Drain thread did not stop`,
    `Failed to stop drain thread during cleanup`, and `Drain thread failed`.
  - Native and Core Audio errors now say `Native Core Audio callback rejected`,
    `Native Core Audio call failed`, `Failed to load native Core Audio dylib`,
    `Unsupported native Core Audio ABI version`, `Native Core Audio dylib is
    not available`, `Failed to create IOProc`, and `Failed to destroy IOProc`.
- Reworded CLI help text and output to use "Ctrl-C", "app", "output path",
  "re-attach", and "Microphone permission" consistently:
  - Output lines now say `Recording... (Ctrl-C to stop)`, `Recording for
    <duration> seconds... (Ctrl-C to stop early)`, `Watching for Core Audio
    changes... (Ctrl-C to stop)`, `No apps currently outputting audio.` (from
    `catap list-apps`), and `The tap re-attaches to apps if they restart`
    (from `catap record --bundle-id`).
  - Help text now says `until Ctrl-C` (`watch` and `--duration`), `List apps
    producing audio` (`list-apps`), `App names to record` (`APP_NAME`),
    `Record apps by bundle ID` and `The tap re-attaches to apps when they
    restart` (`--bundle-id`), `Do not let a bundle-ID tap re-attach to apps
    when they restart` (`--no-restore`), `Output path (default: output.wav)`
    (`--output`), and `requires Microphone permission` (`--with-mic`).

## [0.6.3] - 2026-12-09

Bug-fix release.

- Fixed `record_multitrack` with a microphone writing app tracks with the
  wrong sample rate when the microphone and the output device run at
  different rates (for example a 44.1 kHz built-in microphone and 48 kHz
  speakers). The aggregate resamples every tap onto the microphone's clock,
  but each tap track's WAV header carried the tap's own rate, so the audio
  played back too fast and high-pitched and drifted out of sync with the
  microphone track. Every track now uses the aggregate's sample rate.

## [0.6.2] - 2026-12-01

Bug-fix release.

- Fixed a hang at interpreter exit when a script exited or raised without
  calling `stop()`. Capture threads are now daemon threads, and any recording
  still running at exit is stopped and saved automatically. Calling `start()`
  during interpreter shutdown raises `RuntimeError`.
- Fixed recordings longer than the 4 GiB WAV limit (~6 h 13 m at 48 kHz
  stereo 16-bit) failing at `stop()` and being discarded. Recordings at or
  above 4 GiB are now written as RF64 (supported by FFmpeg, Core Audio, and
  Python's `soundfile` package, though not the stdlib `wave` module); smaller
  files stay standard WAV. Because the header reserves space for the RF64
  `ds64` chunk, audio data now starts at byte 80 instead of 44, so code that
  skips a hardcoded 44-byte header needs to parse WAV chunks instead.
- Fixed relative output paths following a later `os.chdir()`. Output paths
  are now resolved when recording starts instead of at `stop()`, so changing
  the working directory mid-capture won't write into the new directory.
- Fixed a clean `stop()` dropping an audio buffer delivered just before the
  device stopped.
- A bare string passed where a list of bundle IDs, process names, or track
  labels is expected now means one item. `record_bundle_ids("com.apple.Music",
  ...)` previously tapped fifteen one-character bundle IDs.
- Fixed `catap record` and `catap record-multitrack` failing with "reentrant
  call" when Ctrl+C arrived while output was being written. `catap watch` no
  longer interleaves lines from concurrent events.
- Fixed new recordings always being created with mode `0600` regardless of
  umask. New files now respect the process umask, and overwriting an existing
  file preserves its mode.
- Fixed directories being accepted as output paths at `start()`, only to fail
  and discard the recording at `stop()`. `start()` now raises
  `IsADirectoryError` immediately.
- Documented output file behavior in the README, including float32-to-16-bit
  WAV conversion, RF64, atomic publication, path resolution, and exit cleanup.
- CI now runs each Quality job on its own Python version (every job had been
  running 3.14), checks formatting, and limits concurrency on the weekly run.

## [0.6.1] - 2026-11-04

Maintenance release with no behavior changes.

- Added support for Python 3.15. CI now covers CPython 3.15 and free-threaded
  3.15t.
- Verified macOS 27: the permissioned integration suite passed on macOS 27.0.1,
  and the macOS 27 SDK adds no tap APIs.
- Refreshed the locked development environment, including PyObjC 13, which is
  already resolved for new installations. The update also addresses advisories
  for certifi, urllib3, and setuptools, which are development and build tools
  that are not installed with `catap`.
- Fixed a race that caused `test_stop_preserves_callback_failure_cause` to fail
  intermittently on free-threaded builds. Recorder tests now also clean up
  worker threads that could previously cause pytest to hang at exit after a
  failure.
- Added CI job timeouts, a weekly scheduled run, and monthly Dependabot updates
  for `uv` and GitHub Actions. Updated GitHub Actions to current versions.

## [0.6.0] - 2026-08-25

Feature completeness against the Core Audio tap API surface from macOS 14.2
through macOS 26.

### Tap API surface

- Added the macOS 26 `CATapDescription` fields: `TapDescription.bundle_ids`
  (tap or exclude by bundle ID) and `process_restore_enabled` (tapped apps
  rejoin the capture when they restart), plus `bundle_id_taps_supported()`
  and a `TapDescription.uuid` setter. On earlier macOS the getters report
  empty/false and the setters raise with a clear availability message.
- Added `get_tap_format(tap_id)` returning a new public `TapStreamFormat`,
  and `set_tap_description(tap_id, description)` for retargeting a live tap
  (`kAudioTapPropertyDescription` is settable; requires System Audio
  Recording permission, surfaced as `PermissionError` without it).
- `find_tap_by_uid` now resolves through
  `kAudioHardwarePropertyTranslateUIDToTap` with the listing as fallback,
  and `find_process_by_pid` resolves through
  `kAudioHardwarePropertyTranslatePIDToProcessObject`.
- `AudioProcess` gained `is_running` and `is_inputting`.
- `create_process_tap` now raises when Core Audio reports success but
  returns tap ID 0 (its signal for an unsatisfiable description, for
  example a global non-mixdown tap).

### Event layer

- Added `catap.events`: `AudioPropertyWatch` over
  `AudioObjectAddPropertyListener`, with `watch_audio_processes`,
  `watch_audio_taps`, `watch_audio_devices`,
  `watch_default_output_device`, `watch_tap`, and `watch_property`.
  Callbacks run on a catap-owned dispatcher thread, never the HAL thread.
- Recorders now watch the tap's format and the tap list during capture, so a
  format change or vanished tap, even if recreated identically, is caught as
  it happens. The stop-time re-read remains as the backstop. Failures still
  discard the output.

### Capture variants

- Sessions and the CLI can record several apps mixed through one tap
  (`record_processes`, multiple CLI app names), one output device stream
  (`record_device`, `--device`/`--stream`), and bundle IDs on macOS 26
  (`record_bundle_ids`, `--bundle-id`, `--no-restore`).
- Process, system-audio, and bundle-ID session builders accept the full mute
  set (`mute=` takes a bool or `TapMuteBehavior`), `mono=True`, and
  `visible=True`. Device taps keep their native format and therefore omit
  `mono`; multitrack omits `visible`; existing-tap sessions reuse the tap's
  configuration. The CLI exposes the applicable creation options and limits
  mute options to app, bundle-ID, and device targets.
- `RecordingSession.set_processes` retargets inclusive process-list taps and
  rejects global/exclusive and bundle-ID taps, whose target lists have
  different semantics. `set_mute_behavior` changes mute behavior on any live
  tap without interrupting the recording.
- CLI parity: `list-taps`, `list-devices`, `record --tap UID`, and
  `catap watch` for streaming Core Audio change events.

### Multitrack capture

- Added `record_multitrack` / `MultitrackRecordingSession` /
  `MultitrackAudioRecorder`: one tap per app captured through a single
  aggregate device as sample-synchronized tracks, one WAV (or callback
  feed) per track; CLI `record-multitrack App1 App2 -o dir/`.
- Output-directory mode creates missing parent directories. Explicit and
  derived track destinations are checked for relative, case-only, and Unicode
  aliases before recording so two tracks cannot publish to the same path.
- Track files publish as one retryable in-process transaction that restores
  pre-existing destinations after an error or interruption. Abrupt process
  termination during the final multi-file commit is not journal-recovered.
- Optional experimental microphone track (`microphone=True` /
  `--with-mic`): one hardware input device records alongside the taps in
  the same aggregate, sample-locked to the app tracks. Requires the
  separate Microphone permission.
- Native ABI v2: the IOProc accepts one buffer per aggregate input stream
  and queues each callback's buffers as an atomic all-or-nothing group
  tagged with a buffer index, so per-track streams can never tear against
  each other; any drop or failure discards every track on stop.
- Per-track diagnostics: `track_captured_only_silence` distinguishes a
  silent (permission-zeroed) tap track from a live microphone track.

### Capture configuration

- Added `DriftCompensationQuality` and an opt-in
  `drift_compensation_quality=` argument across single-track, existing-tap,
  bundle-ID, device, and multitrack recorder/session paths. Omitting it keeps
  Core Audio's operating-system default; raw integers and booleans are
  rejected instead of forwarding unchecked values.
- Expanded the permissioned release gate with real microphone-plus-process
  alignment, bundle-ID restoration across a QuickTime Player quit/relaunch,
  and prompt fixed-duration wakeup after an external tap is destroyed.

### Capture reliability

- Added sticky `capture_failed` and `wait_for_capture_failure()` APIs to
  recorders and sessions. Live tap drift/disappearance, native ring or
  callback failures, worker failures, and multitrack group failures now wake
  fixed-duration and indefinite capture owners early; the CLI then follows
  its existing stop, discard, cleanup, and error-reporting path.
- Failure notification is passive: producer and property-listener threads do
  not tear down capture state. The signal remains set through shutdown and
  resets on the next start.

## [0.5.2] - 2026-08-24

- Re-checked the tap stream format at stop: if it changed mid-capture (for
  example after a default-device change) or the tap was destroyed by its
  owner, `stop()` now fails and discards the output instead of publishing a
  corrupt or truncated WAV.
- Changed `AudioRecorder.needs_cleanup` to report false during active
  recording, matching `RecordingSession.needs_cleanup` and its documented
  "failed teardown pending" meaning. Use `is_recording` for capture state.
- Added `captured_only_silence` to `AudioRecorder` and `RecordingSession`,
  and a CLI warning after all-zero recordings. macOS delivers zeroed tap
  audio when the hosting app lacks system-audio permission, so silent
  "successful" captures are now diagnosable instead of indistinguishable
  from success.
- Required setuptools 83+ for sdist builds and the locked development
  environment, picking up the fix for CVE-2026-59890 (MANIFEST.in exclusions
  bypassed by Unicode normalization on macOS filesystems). catap's ASCII-only
  tree was not exposed.
- CI now installs the built wheel into a clean environment and verifies the
  package version, native dylib load and ABI, and the `catap` entry point
  before uploading artifacts, in the CI and both publish workflows.
- CI now executes the x86_64 slice of the universal2 dylib by running the
  test suite under an x86_64 CPython through Rosetta 2 on Apple Silicon
  runners.
- Added an opt-in known-tone acceptance gate
  (`CATAP_RUN_TONE_INTEGRATION=1`): it plays a 1 kHz tone through the default
  output device and fails unless the capture actually contains it,
  distinguishing real audio delivery from permission-zeroed silence. The
  existing smoke test now also requires the WAV frame count to match
  `frames_recorded`.
- Documented the retryable cleanup contract in the README, the low-level
  `AudioRecorder` example, and the mute-behavior notes, and documented that
  shutdown drains queued buffers through `on_buffer` and waits on the
  in-flight callback.
- Added `RecordingSession.needs_cleanup`, making retryable cleanup an explicit
  public contract: after a failed `stop()` or `close()`, the property stays
  true until a retried `close()` succeeds, and a tap created with `mute=True`
  keeps its process muted until then.
- Closed the interruption windows during tap and aggregate-device creation:
  Core Audio now writes new object IDs into caller-owned storage, so a
  `KeyboardInterrupt` between creation and Python storing the ID no longer
  leaks the object. `create_process_tap` accepts an optional ``out``
  parameter for low-level callers who want the same recovery guarantee.
- Rejected non-finite tap sample rates and integer tap bit depths other than
  16, 24, and 32 bits up front with `UnsupportedTapFormatError`, instead of
  failing later in WAV setup or silently passing in streaming-only mode.

## [0.5.1] - 2026-08-24

- Hardened Core Audio teardown so native callback state is never released until
  IOProc deregistration and background draining are confirmed safe, including
  cleanup paths interrupted by `KeyboardInterrupt` or `SystemExit`.
- Rejected recorder and session stops from inside `on_buffer` callbacks before
  lifecycle state changes, and documented the owning-thread event pattern.
- Made session tap cleanup retryable and preserved primary exceptions when
  context-manager, fixed-duration, or startup cleanup also fails.
- Kept WAV publication transactional across callback, conversion, publish, and
  temporary-file cleanup failures.
- Reported CLI runtime failures without tracebacks or misleading permission
  hints, and rejected empty output paths and non-finite durations.
- Built the native Core Audio library correctly for editable installs, kept
  generated binaries out of source distributions, and made uv invalidate
  cached editable builds when native sources or headers change.

## [0.5.0] - 2026-05-05

- BREAKING: Replaced streaming callbacks from `on_data(data, num_frames)` with
  `on_buffer(buffer: AudioBuffer)`.
- Added callback metadata types: `AudioBuffer` and `AudioStreamFormat`.
- Added `stream_format` accessors on `AudioRecorder` and `RecordingSession`;
  use fields such as `stream_format.sample_rate` instead of scalar format
  convenience properties.
- Added a native macOS Core Audio dylib for the recorder IOProc and made it
  required for recording. The old pure-Python IOProc fallback has been removed.

  ```python
  # Before
  def on_data(data: bytes, num_frames: int) -> None: ...


  # After
  def on_buffer(buffer: AudioBuffer) -> None:
      data = buffer.data
      num_frames = buffer.frame_count
  ```

## [0.4.3] - 2026-04-28

- Tightened README, CLI help, and package metadata around supported process-tap
  scenarios and known gaps.

## [0.4.2] - 2026-04-27

- Added CI coverage for free-threaded CPython 3.13t and 3.14t on macOS.
- Replaced the recorder buffer-pool `deque` with `queue.SimpleQueue` to avoid
  relying on CPython deque atomicity in free-threaded builds.
- Documented local free-threaded test commands and the opt-in real-recording
  smoke check.

## [0.4.1] - 2026-04-26

- Added Python 3.11 support by replacing 3.12-only type-alias syntax and
  broadening package metadata.

## [0.4.0] - 2026-04-24

- Added strict tap stream format validation before capture starts. Unsupported
  Core Audio layouts now raise `UnsupportedTapFormatError` instead of risking
  plausible but corrupt WAV output.
- Reject non-linear PCM, big-endian PCM, non-packed PCM, non-interleaved audio,
  unsigned integer PCM, padded frames, invalid rates/channels/bit depths, and
  floating-point formats other than packed float32.
- Treat malformed callback buffers as capture failures instead of guessing:
  multi-buffer `AudioBufferList` layouts, missing data pointers, mismatched or
  missing channel counts, and partial-frame byte counts are surfaced on stop.
- Make WAV output transactional. Recorders now write to a sibling temporary file
  and publish it only after clean shutdown, preserving existing output files on
  failed startup or failed writes.
- Stop active capture sessions before destroying Core Audio resources and clear
  started state after stop attempts so cleanup paths are more deterministic.
- Reject non-integer `max_pending_buffers` values such as `True`, floats, and
  strings.
- Expanded pytest coverage around Core Audio lifecycle cleanup, recorder format
  handling, malformed callback buffers, output-file safety, public exports, and
  session queue-bound validation.

## [0.3.0] - 2026-04-23

- Refactored the recorder into focused internal capture-engine, worker, support,
  and session-backend modules.
- Preserved recorder cleanup failures across stop and close paths so secondary
  teardown errors are not lost.
- Surfaced Core Audio callback failures on recorder stop instead of silently
  swallowing them.
- Added synthetic and live profiling probes for worker throughput, conversion
  cost, callback timing, queue depth, and dropped-buffer behavior.
- Replaced the old private-internals profiling scripts with the new profiling
  harnesses.
- Added performance and real-time notes for the recorder callback, queueing
  model, CPython deque assumptions, and known tradeoffs.
- Tightened README wording and added the current tested macOS hardware/version.
- Consolidated Core Audio binding discovery helpers and expanded related tests.
- Updated locked development dependencies.

## [0.2.0] - 2026-04-21

- Initial public release of `catap`.
- Added device stream discovery so taps can target a specific input/output stream.
- Added discovery of existing process taps and the ability to record from them.
- Added shared-tap support: create, extend, and delete shared taps from the core lab demo.
- Raised clearer errors for stale shared taps and preserved zero-tap device stream metadata.
- Hardened audio recorder concurrency and cleanup lifecycle for free-threaded Python builds.
- Consolidated recorder structs and unified the cleanup cascade.
- Moved helper tone tooling into an internal devtools package and added regression coverage.
- Added worker queue latency profiling and restored synthetic profiler compatibility.
- Expanded the core lab demo with recording playback controls, helper tone device selection, shared-tap workflows, and bench-style chrome.
- Bumped supported Python floor metadata to include 3.14.
- Slimmed the README and split implementation notes into `docs/`.

## [0.1.0] - 2026-04-17

- Initial private release of `catap`.
- Added a CLI for listing audio processes and recording app or system audio.
- Added a Python API for process taps and WAV recording.
- Streamed WAV output during recording so long captures do not accumulate unbounded RAM.
- Improved macOS-only runtime errors and permission guidance.
- `find_process_by_name` now prefers exact application-name and bundle-ID matches over partial matches, and raises `AmbiguousAudioProcessError` (new public export) when a query matches multiple processes.
- `list_audio_processes` propagates Core Audio failures instead of silently returning an empty list.
- Recorder now uses a bounded work queue so the Core Audio callback no longer blocks or grows memory without bound; dropped buffers are surfaced as a `RuntimeError` on stop.
- Recorder queue bounds are now configurable via `max_pending_buffers` on the low-level recorder and the high-level session helpers.
- Recorder output-file lifecycle is hardened: failed WAV setup closes the underlying file, and the output file is closed in the worker's teardown.
- Recorder startup no longer touches the destination WAV path until Core Audio startup succeeds, preventing failed starts from clobbering existing files.
- Session and recorder setup now reject target-less "streaming" configurations unless an `on_data` callback is supplied.
- Recorder now uses Core Audio `AudioConverter` for the float32 -> int16 WAV path, improving worker throughput while changing the exact int16 rounding/clipping behavior to match Core Audio.
- CLI distinguishes output-file errors (bad path, unwritable directory) from permission errors when a recording fails to start.
- Added an opt-in integration smoke test that performs a short real recording and validates the resulting WAV file.
- Consolidated internal Core Audio bindings into a single `_coreaudio` module for easier maintenance.
- Added internal AudioToolbox bindings and synthetic profiling coverage for `AudioConverter` / `ExtAudioFile` comparisons.
- Flattened the package layout by moving `AudioRecorder` to `catap.recorder` and removing the one-file `catap.core` package.
- Added a Tkinter demo app for manually exercising the browser, high-level recording flows, callback streaming, and low-level tap/recorder APIs.
