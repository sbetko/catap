# Performance Notes

## The real-time callback

Core Audio calls a C function (the IOProc) on a real-time thread. It checks
buffer count, channel count, byte size and frame alignment, then publishes
one complete group to a preallocated single-producer/single-consumer ring.
It updates counters and signals a private Mach semaphore when needed.
The callback never runs Python, allocates audio storage, writes files,
takes an application lock or waits for the reader to run.

On compilers that support it, Clang checks the IOProc and its callees
with `__attribute__((nonblocking))` and `-Wfunction-effects` as an error.
There is [one explicit exception](../native/catap_coreaudio/src/catap_coreaudio.c)
for the call to `semaphore_signal`. The SDK does not annotate this function.
Tests check the scope of the exception and verify that adding an unguarded
signal, allocation, mutex lock or indirect callback fails the build.

An ordinary signal can leave a credit or make a waiting thread runnable.
The caller can return even if the reader cannot acquire the GIL.
[Apple's published kernel](https://github.com/apple-oss-distributions/xnu/blob/xnu-12377.121.6/osfmk/kern/sync_sema.c#L660-L720)
uses the same internal signal operation where sleeping is forbidden.
The [full call](https://github.com/apple-oss-distributions/xnu/blob/xnu-12377.121.6/osfmk/kern/sync_sema.c#L490-L545)
also involves port lookup, kernel synchronization and potentially scheduler
work. We have no guaranteed worst-case duration for that work.

The exception relies on one private semaphore per recorder, one reader
and at most one outstanding data signal. It does not cover waiting on a
semaphore in the callback. Revisit the choice if Apple advises against
signaling from an IOProc or if traces show the signal delaying audio
past a deadline on a supported system.

Before recording, `catap` touches the start of every ring slot to reduce
first-use page faults. It touches at least 16 KiB per slot, enough for
512 frames in any supported format or 2,048 frames of float32 stereo.
That is about 4 MiB per track at the default `max_pending_buffers`, more
above eight float32 channels. These pages are not pinned in memory.
Larger buffers can reach pages that have not yet been touched.

## How the reader wakes

At 48 kHz, 512 frames arrive about 94 times a second. Polling every
millisecond can wake the reader many times between groups. The drain
thread instead waits in native code with the GIL released when the ring
is empty. Buffer size changes and irregular timestamps require no timing
prediction. There is a cost to waking the reader promptly. At 32 frames
the producer can publish 1,500 groups a second. More frequent handoffs
can increase CPU time even when timer wakeups fall. Wakeup counts alone
cannot tell us how much energy the machine uses.

The ring holds the audio. The semaphore tells the reader to check it.
Before capture, catap creates the semaphore, signals once and consumes
that signal. During capture the producer sets a pending bit after each
publication or loss, including a rejected group that put nothing in the
ring. Only a change from clear to set signals the reader.

After a successful wait, the reader clears the bit and checks the ring
and loss counters again. A group arriving before the clear is covered
by that check. A group arriving afterward can signal again. Interrupted
or timed-out waits leave the bit alone. This lets a single wake cover a
backlog without stranding the last group.

Stop sends its own wake and disables further waits so the reader can
drain the tail. A failed signal might leave the reader asleep with no
more callbacks coming. We chose a 100 ms timeout to surface that failure
within a fraction of a second under normal scheduling, at the cost of
about ten checks per second when callbacks cease. A successful signal
lets the reader resume as soon as the scheduler permits. A notification
error fails the take. The drain can still collect good audio for a
partial file, backing off for 1 ms on an empty ring after native failure.

Catap releases the semaphore only after the IOProc has been detached and
the reader has finished. If cleanup cannot confirm both, catap reports
an error and retains the native state until process exit.

## Worker queues

A file-only or callback-only track has one worker thread. A track with both
outputs has two. Its queues share an immutable chunk, so adding a callback
requires no second copy of the audio. Each writer uses an unbuffered file
(`buffering=0`) to limit the audio lost if the process is killed.

`max_pending_buffers` limits the native ring in groups and each worker queue
in buffers, including work in progress. Two workers can retain different
buffers, so budget for up to twice that many pending buffers per track in
Python when using both outputs. The limit excludes audio retained by your
own code.

The drain never waits for a queue to make room. It checks for room on
every WAV track before delivering a group to any writer. Only the drain
can add audio to these queues. It checks the callback queues independently.
An overflow fails the capture and skips that group for the affected output.
The other output can keep up. If the native ring fills, both outputs miss
the group. Python code that holds the GIL too long can still starve the
entire drain on builds with the GIL enabled.

The native dylib is required for recording. If it is missing or has an
incompatible ABI version, recording fails at startup.
