# Performance Notes

## The real-time callback

Core Audio calls a C function (the IOProc) on a real-time thread. It checks
buffer count, channel count, byte size and frame alignment, then publishes
one complete group to a preallocated single-producer/single-consumer ring.
It updates counters and signals a private Mach semaphore when needed.
The callback never runs Python, allocates audio storage, writes files,
takes an application lock or waits for the reader to run.

When Clang supports `__attribute__((nonblocking))`, it checks the IOProc
and its callees. We treat `-Wfunction-effects` warnings as errors.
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

Each recorder has a private semaphore and a single reader. During normal
capture, audio and loss share one pending bit, so at most one signal is
outstanding. Stop sends a separate signal. The exception covers only
signaling. The IOProc never waits on the semaphore. Revisit this choice
if Apple advises against signaling from an IOProc or if traces show the
signal delaying audio past a deadline on a supported system.

`catap` sizes every ring slot for the widest track. Before recording,
it touches at least the first 16 KiB of each slot to reduce page faults
in the callback. That covers at least 512 frames in any supported format,
or 2,048 frames of float32 stereo. With the default 256 pending buffers,
that works out to about 4 MiB per track for up to eight float32 channels.
A wider track increases the amount touched for every track. These pages
can still be evicted. Larger buffers can reach untouched pages.

## How the reader wakes

At 48 kHz, a device delivering 512 frames at a time calls the IOProc
about 94 times a second. Polling every millisecond can wake the reader
several times between callbacks. When the ring is empty, the drain
thread now waits in native code with the GIL released. It doesn't need
to predict when the next buffer will arrive.

At 32 frames per buffer, the same device can deliver 1,500 groups per
second. Waking the reader that often can cost more CPU time even as
timer wakeups fall. Wakeup counts alone cannot tell us how much energy
the machine uses.

The ring holds the audio. The semaphore tells the reader to check it.
Before capture, `catap` signals the new semaphore once and consumes that
signal. During capture, the producer sets a pending bit after publishing
a group or reporting a loss. Even a rejected group sets the bit. The
producer signals the reader only when the bit changes from clear to set.

After a successful wait, the reader clears the bit and checks the ring
and loss counters again. A group arriving before the clear is covered
by that check. A group arriving afterward can signal again. Interrupted
or timed-out waits leave the bit alone. This lets a single wake cover a
backlog without stranding the last group.

Stop disables further waits and wakes the reader to drain the remaining
audio. If a signal fails, the reader needs a way to detect the error
even if no more callbacks arrive. Each wait has a 100 ms timeout. With
no callbacks, that costs about ten checks per second under normal
scheduling. When a signal succeeds, the reader can resume as soon
as the scheduler permits.

A notification error fails the take. The drain can still collect good
audio for a partial file. After any native failure, including a dropped
group or a rejected buffer, the drain waits 1 ms whenever it finds the
ring empty to avoid spinning.

`catap` releases the semaphore only after the IOProc is detached and the
reader has finished. If cleanup cannot confirm both, `catap` reports an
error and retains the native state until process exit.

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

The drain never waits for space. For each group, it checks every WAV
queue before sending audio to any writer. If one is full, all WAV
tracks skip that group. The drain makes the same decision separately
for the callback queues. Either overflow fails the take, even if the
other output keeps up.

If the native ring fills or a buffer exceeds its slot capacity, both
outputs miss the entire group. On builds with the GIL enabled, Python
code that holds it too long can starve the drain.

The native dylib is required for recording. If it is missing or has an
incompatible ABI version, recording fails at startup.
