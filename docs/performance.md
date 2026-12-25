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

A Python drain thread reads the native ring and routes chunks to one worker
thread per track. WAV writing and callbacks run outside the Core Audio
real-time path. The worker thread writes to an unbuffered file (`buffering=0`)
as each buffer arrives so little audio is lost if the process is killed.

If the native ring fills, `catap` drops the incoming buffer or callback group
and fails the capture. `max_pending_buffers` controls native and worker queue
depth.

The native dylib is required for recording. If it is missing or has an
incompatible ABI version, recording fails at startup.
