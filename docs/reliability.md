# Reliability and recovery

If an error names a `.partial` file or a backup, leave it in place until
cleanup finishes. Check `session.needs_cleanup` before moving anything.
If you used the CLI, read the paths in the final error.

[Failed capture](#if-capture-fails) · [Failed multitrack save](#recovering-a-failed-multitrack-save) ·
[Cleanup retries](#cleanup-retries) · [Gaps](#checking-for-gaps) ·
[Ctrl-C and shutdown](#ctrl-c-and-shutdown)

## If capture fails

Dropped buffers, a vanished tap, a format change, a full disk or a
callback exception can fail a recording. `record_for()` and the CLI
stop early when they detect a failure. If you called `start()` yourself,
call `stop()` promptly and check the exception.

A **capture failure** leaves previous outputs alone. Each track with
recorded frames keeps a file like `meeting.wav.3f9a2c1b.partial` beside
its output. Delete it when you no longer need it. A failed or canceled
`start()` discards its partial files.

A **save failure** can leave some files at their final paths. Check the
locations in the error. For separate tracks, follow the
[multitrack recovery steps](#recovering-a-failed-multitrack-save).

After cleanup, give a **copy** of the partial file a `.wav` extension
and try playing it. A full disk or a crash can leave the header
unfinished. If the duration looks wrong or playback stops near 4 GiB,
[copy the complete frames with FFmpeg](core-audio-notes.md#recovering-an-unfinished-wav).
Missing audio cannot be recovered. Audio recorded after a format
change may sound wrong.

If a downstream pipe closes while the CLI announces a recording, the
CLI stops early and reports any partial files on stderr. If the pipe
closes when you press Ctrl-C, the CLI still saves the take.

## Recovering a failed multitrack save

Before replacing an output, `catap` backs it up beside the original as
`.meeting.wav.3f9a2c1b.catap-backup` or a similar hidden name. A move to
a vacant path requires exclusive rename or hard-link support.

If the error says **Tracks saved**, the new WAVs are in place. Retrying
cleanup removes only verified backups. Otherwise, `catap` tries to move
the new recordings back to their partial paths and restore the originals.

1. **Keep the files in place.** The error lists recordings and original
   backups separately. An **unverified** path may be missing, unavailable
   or occupied by another file. On a network filesystem, a move may have
   succeeded even if the server timed out.
2. **Retry cleanup.** Restore access to the directory. If
   `session.needs_cleanup` is true, call `session.close()` or `session.stop()`
   again on that session. Even a successful rollback raises the original
   error with updated locations. Recheck `needs_cleanup`. The CLI retries
   automatically before printing the error.
3. **Copy before moving or deleting anything.** If cleanup remains
   blocked, copy the files somewhere safe. Identify any file blocking
   recovery before moving it aside. Keep the original backups intact.

`catap` checks file identities. A remounted filesystem can assign new
identities, and recreating a file under the same name won't restore its
identity. Leave the files alone during cleanup. A path can change between
a check and a move, and in-place edits can go undetected.

After the process exits, recovery is manual. A crash or power loss
during the save leaves no on-disk record of which moves completed.

## Cleanup retries

If `stop()` or `close()` fails and `needs_cleanup` remains true, call
`close()` again on the same object. Finish cleanup before starting another
take. If Core Audio couldn't destroy a device or detach a callback after
capture, the WAV files may already be in place.

Check `needs_cleanup` even when a `with` block raises an exception.
If both the body of the block and `close()` raise, the original exception
takes precedence over an `Exception` from `close()`. Check the exception
notes for the cleanup error.

Only destroy a manually created tap once `is_recording` and `needs_cleanup`
are both false. A [muted tap](mute-behavior.md) can keep a process muted
until you destroy the tap.

## Output files

A clean stop replaces existing files at the requested paths, even if no
frames arrived. `catap` resolves relative paths at startup, so a later
`os.chdir()` cannot redirect the recording. Empty path strings raise
`ValueError`. Use `None` to stream without writing a file.

Integer PCM keeps its bit depth on disk. Float32 audio converts to
16-bit PCM. Use `on_buffer` or `on_track_buffer` for the original samples.

At 4 GiB (about 6 hours 13 minutes at 48 kHz, 16-bit stereo), the writer
switches to RF64. FFmpeg, Core Audio and `soundfile` read RF64. Python's
`wave` module does not. Even small WAVs reserve room for the RF64 `ds64`
chunk. Audio starts at byte 80. Use a WAV parser to find it.

## Detecting failure during a recording

Background failures set `session.capture_failed` and wake
`session.wait_for_capture_failure()`. The wait returns `True` on a failure
signal and `False` on timeout or when the capture ends without that
signal. A waiting thread keeps the result for its take even if another
recording starts immediately. Always check `stop()` or `close()` for
errors that occur while saving.

### Queues and dropped audio

A track with both a WAV and a callback has separate workers and queues.
A slow callback can miss buffers while the WAV keeps all its audio.
A slow disk can leave gaps in the WAV while callbacks keep up.

- Each queue holds at most `max_pending_buffers` items (default 256),
  including the buffer currently being processed.
- In multitrack mode, WAV workers accept or skip an entire buffer group
  together. Callback workers apply the same all-or-nothing group check
  independently of WAV workers.
- If a worker queue fills, `stop()` reports which destination overflowed and
  how many buffers (or buffer groups) and frames it missed. Even when only
  callbacks overflow, recorded WAV audio stays in `.partial` files and
  existing output files stay untouched.
- If the native ring fills or a buffer is too large for a slot, every
  track and output misses the same group. `stop()` normally reports groups
  and frames per track. If the device is still running or the counters
  cannot be divided evenly, the error reports totals across tracks.
  A rejected group can have an unknown length.

A jump in the sample clock can reflect the same missing audio as a
drop. Don't add those counts together.

## Checking for gaps

`session.sample_time_discontinuities` counts jumps of at least one frame
forward or backward from the expected input sample time. A clock reset
also counts. Each group adds at most one, regardless of how many frames
went missing. A missing timestamp breaks the comparison.

Read the count during or after a recording. It resets on the next take.
The CLI warns after a successful recording if the count is nonzero.
The WAV contains only the frames received. `catap` inserts no silence.

Zero means no jumps were observed. Core Audio can send silent buffers
with regular timestamps during an output switch.

When a microphone sets the clock for a multitrack session, a tap can
change its own rate while Core Audio continues delivering all tracks at
the original rate. Recording continues in that case. If `catap` detects a
change in the aggregate sample rate or the PCM layout, the recording
fails even if the format later returns to normal. Notifications can
arrive late. A change that reverses before any property read can go
undetected.

## Managing a session

Give each session one owner. Overlapping calls to `start()`, `stop()`
or `close()` can raise `RuntimeError`. Use separate sessions and output
paths for concurrent recordings.

A `with` block closes the session on exit, even if you already stopped
the first take and started another. Wait for the block to finish before
reusing that session. A timed `record_for()` call closes only the take
it started. Its timer can't stop a later recording.

With `multiprocessing`, use
[`spawn`](https://docs.python.org/3/library/multiprocessing.html#contexts-and-start-methods)
and create the session in the process that records. Avoid `fork()` during
recording. `catap` unregisters its exit hook in the child, but leaving an
inherited `with` block can still cause the child to try to close the
parent's recording.

## Ctrl-C and shutdown

When you call `start()`, `stop()` or `close()` on the main thread,
`catap` hands the operation to a helper. With Python's default signal
handler, the first Ctrl-C after handoff waits for that operation to
finish.

- During `stop()` or `close()`, `catap` finishes saving or attaches any
  failure as a note on `KeyboardInterrupt`.
- During `start()`, `catap` rolls back startup before raising
  `KeyboardInterrupt`. A canceled start leaves earlier recordings alone.
- A second Ctrl-C interrupts the wait. The helper may still be working.
  The next `start()`, `stop()` or `close()` on the same object from
  the main thread waits for that cleanup.

Other exceptions raised by signal handlers, such as `SystemExit` from a
`SIGTERM` handler, receive the same treatment. An interrupt can arrive as
a `with` block starts or ends. If your program catches `KeyboardInterrupt`
and continues, assign the session before entering the block. You can then
call `session.close()` in `finally` and check for cleanup errors.

### Interpreter exit

If Python exits during a recording, `catap` tries to stop it and save the
file. When Python can start threads, the exit hook waits up to 30 seconds
in total for stop workers and helpers left running after a second Ctrl-C.
It defers the first Ctrl-C while it checks for active recordings, starts
workers and waits for them. A Ctrl-C before the check, a second Ctrl-C
or a timeout can leave a partial file. If the hook can't start a worker,
it tries to stop that recording on the calling thread without a timeout.

Prefer `record_for()`, a `with` block or `try`/`finally`. Close recordings
explicitly while Python still has the modules it needs.

### Why a helper thread is involved

To defer signals, `catap` runs the lifecycle call on a helper thread while the
main thread waits. A short-lived starter thread launches that helper so an
interrupt during thread registration cannot retain a reference to the recorder
or trigger a
[CPython 3.14 registry-lock deadlock](https://github.com/python/cpython/issues/148874).

If Python cannot start a helper thread (for example at the process thread
limit, or during shutdown on Python 3.12.0 through 3.12.2), the call falls
back to the main thread where Ctrl-C can interrupt it partway. During late
interpreter finalization, an idle recorder can still close on the calling
thread, while stopping an active recorder, retrying cleanup, or waiting on a
suspended helper or tap update raises `RuntimeError`.
