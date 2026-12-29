# Performance Notes

`catap` records through a native Core Audio dylib. The Core Audio IOProc is a C
function, not a Python callback.

On the real-time thread, the native IOProc checks buffer count, channel count,
byte size, and group frame alignment, then copies the audio into a
preallocated single-producer/single-consumer ring (one chunk per single-track
callback, or an atomic group for multitrack), updates its counters, and
returns. It never runs Python, allocates memory, writes files, invokes user
callbacks, or waits on a worker thread. Recent versions of Clang enforce this
at build time. The IOProc is marked `__attribute__((nonblocking))` with
`-Wfunction-effects` as an error, so allocating, locking, or calling an
unverified function fails the build.

`catap` pre-faults the start of every ring slot when recording starts so the
IOProc takes no page faults on first use. This covers callbacks up to 512
frames in any format, or up to 2,048 frames in float32 stereo, using 16 KiB per
slot (more above 8 float32 channels) or about 4 MiB per track at the default
`max_pending_buffers`.

A Python drain thread reads the native ring. A file-only or callback-only
track has one worker thread. A track with both outputs has two. Its queues
share an immutable chunk, so adding a callback requires no second copy of
the audio. Each writer uses an unbuffered file (`buffering=0`) to limit the
audio lost if the process is killed.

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
