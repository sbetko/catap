# Performance Notes

`catap` records through a native Core Audio dylib. The Core Audio IOProc is a C
function, not a Python callback.

On the real-time thread, the native IOProc checks buffer count, channel count,
byte size, and group frame alignment, then copies the audio into a
preallocated single-producer/single-consumer ring (one chunk per single-track
callback, or an atomic group for multitrack), updates its counters, and
returns. It never runs Python, allocates memory, writes files, invokes user
callbacks, or waits on a worker thread.

A Python drain thread reads the native ring and routes chunks to one worker
thread per track. WAV writing and callbacks run outside the Core Audio
real-time path. The worker thread writes to an unbuffered file (`buffering=0`)
as each buffer arrives so little audio is lost if the process is killed.

If the native ring fills, `catap` drops the incoming buffer or callback group
and fails the capture. `max_pending_buffers` controls native and worker queue
depth.

The native dylib is required for recording. If it is missing or has an
incompatible ABI version, recording fails at startup.
