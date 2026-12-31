#include "catap_coreaudio.h"

#include <mach/mach.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* Check the whole IOProc call graph except the one signal below. */
#if __has_attribute(nonblocking)
#pragma clang diagnostic error "-Wfunction-effects"
#define CATAP_NONBLOCKING __attribute__((nonblocking))
#else
#define CATAP_NONBLOCKING
#endif

_Static_assert(ATOMIC_INT_LOCK_FREE == 2 && ATOMIC_LLONG_LOCK_FREE == 2,
               "IOProc atomics must be lock-free");

typedef struct catap_audio_slot {
    uint8_t *data;
    catap_audio_chunk_info_t info;
} catap_audio_slot_t;

struct catap_audio_ring {
    uint32_t slot_count;
    uint32_t physical_slot_count;
    uint32_t slot_capacity;
    catap_audio_slot_t *slots;
    uint8_t *storage;
    atomic_uint write_index;
    atomic_uint read_index;
    atomic_ullong dropped_chunks;
    atomic_ullong dropped_frames;
    atomic_ullong oversized_chunks;
};

struct catap_recorder {
    catap_audio_ring_t *ring;
    uint32_t buffer_count;
    uint32_t expected_channel_count[CATAP_MAX_BUFFERS];
    uint32_t bytes_per_frame[CATAP_MAX_BUFFERS];
    atomic_ullong captured_chunks;
    atomic_ullong captured_frames;
    atomic_ullong callback_failures;
    atomic_int last_error_status;
    semaphore_t ready;
    pid_t owner;
    atomic_uint pending;
    atomic_int notification_error;
    atomic_bool stopped;
};

static uint32_t catap_next_index(const catap_audio_ring_t *ring, uint32_t index) {
    ++index;
    if (index == ring->physical_slot_count) {
        return 0;
    }
    return index;
}

static uint32_t catap_audio_ring_queued_count(const catap_audio_ring_t *ring) {
    const uint32_t write_index =
        atomic_load_explicit(&ring->write_index, memory_order_acquire);
    const uint32_t read_index =
        atomic_load_explicit(&ring->read_index, memory_order_acquire);

    if (write_index >= read_index) {
        return write_index - read_index;
    }
    return ring->physical_slot_count - read_index + write_index;
}

static uint32_t catap_audio_ring_free_count(const catap_audio_ring_t *ring) {
    return ring->slot_count - catap_audio_ring_queued_count(ring);
}

/* Writer-side slot fill; the caller has already checked capacity. */
static void catap_audio_ring_fill_slot(
    catap_audio_ring_t *ring,
    uint32_t write_index,
    const void *data,
    uint32_t byte_count,
    uint32_t frame_count,
    uint32_t buffer_index,
    double input_sample_time,
    uint32_t flags
) {
    catap_audio_slot_t *slot = &ring->slots[write_index];
    if (byte_count > 0) {
        memcpy(slot->data, data, byte_count);
    }
    slot->info.byte_count = byte_count;
    slot->info.frame_count = frame_count;
    slot->info.buffer_index = buffer_index;
    slot->info.flags = flags & CATAP_CHUNK_HAS_INPUT_SAMPLE_TIME;
    slot->info.input_sample_time =
        (slot->info.flags & CATAP_CHUNK_HAS_INPUT_SAMPLE_TIME)
            ? input_sample_time
            : 0.0;
}

static void catap_record_drop(catap_audio_ring_t *ring, uint32_t frame_count) {
    atomic_fetch_add_explicit(&ring->dropped_chunks, 1u, memory_order_relaxed);
    atomic_fetch_add_explicit(
        &ring->dropped_frames, (unsigned long long)frame_count, memory_order_relaxed
    );
}

/* The SDK lacks a nonblocking annotation for this call. A private Mach
 * signal can make the reader runnable without waiting for it to run.
 * See docs/performance.md for the kernel work we accept here. */
static kern_return_t catap_signal_reader(catap_recorder_t *recorder) CATAP_NONBLOCKING {
#if __has_attribute(nonblocking)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wfunction-effects"
#endif
    const kern_return_t result = semaphore_signal(recorder->ready);
#if __has_attribute(nonblocking)
#pragma clang diagnostic pop
#endif
    if (result != KERN_SUCCESS) {
        atomic_store_explicit(&recorder->notification_error, result, memory_order_release);
    }
    return result;
}

/* At most one outstanding signal for data or loss. Always exchange, even
 * when pending is set. The reader's acquire exchange then covers every
 * publication up to that point. A later one sees zero and signals again. */
static void catap_notify_reader(catap_recorder_t *recorder) {
    if (!atomic_exchange_explicit(&recorder->pending, 1u, memory_order_release)) {
        catap_signal_reader(recorder);
    }
}

static void catap_recorder_record_failure(
    catap_recorder_t *recorder,
    int32_t status
) {
    atomic_fetch_add_explicit(
        &recorder->callback_failures, 1u, memory_order_relaxed
    );
    atomic_store_explicit(
        &recorder->last_error_status, status, memory_order_relaxed
    );
    catap_notify_reader(recorder);
}

uint32_t catap_abi_version(void) {
    return CATAP_ABI_VERSION;
}

const char *catap_status_name(int32_t status) {
    switch (status) {
    case CATAP_STATUS_OK:
        return "OK";
    case CATAP_STATUS_RING_FULL:
        return "RING_FULL";
    case CATAP_STATUS_RING_EMPTY:
        return "RING_EMPTY";
    case CATAP_STATUS_BUFFER_TOO_SMALL:
        return "BUFFER_TOO_SMALL";
    case CATAP_STATUS_BUFFER_TOO_LARGE:
        return "BUFFER_TOO_LARGE";
    case CATAP_STATUS_INVALID_ARGUMENT:
        return "INVALID_ARGUMENT";
    case CATAP_STATUS_OUT_OF_MEMORY:
        return "OUT_OF_MEMORY";
    case CATAP_STATUS_UNSUPPORTED_AUDIO_LAYOUT:
        return "UNSUPPORTED_AUDIO_LAYOUT";
    case CATAP_STATUS_INVALID_AUDIO_BUFFER:
        return "INVALID_AUDIO_BUFFER";
    case CATAP_STATUS_SEMAPHORE_INIT_FAILED:
        return "SEMAPHORE_INIT_FAILED";
    case CATAP_STATUS_SEMAPHORE_DESTROY_FAILED:
        return "SEMAPHORE_DESTROY_FAILED";
    default:
        return "UNKNOWN";
    }
}

int32_t catap_audio_ring_create(
    uint32_t slot_count,
    uint32_t slot_capacity,
    catap_audio_ring_t **out_ring
) {
    if (slot_count == 0 || slot_capacity == 0 || out_ring == NULL) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }
    if (slot_count == UINT32_MAX) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }

    const uint32_t physical_slot_count = slot_count + 1u;
    if ((size_t)physical_slot_count > SIZE_MAX / (size_t)slot_capacity) {
        return CATAP_STATUS_OUT_OF_MEMORY;
    }

    catap_audio_ring_t *ring = calloc(1, sizeof(*ring));
    if (ring == NULL) {
        return CATAP_STATUS_OUT_OF_MEMORY;
    }

    ring->slots = calloc(physical_slot_count, sizeof(*ring->slots));
    if (ring->slots == NULL) {
        free(ring);
        return CATAP_STATUS_OUT_OF_MEMORY;
    }

    /* Use malloc rather than calloc because calloc zeroes recycled memory from
     * an earlier ring, committing physical pages for the unused tail of every
     * slot. */
    ring->storage = malloc((size_t)physical_slot_count * (size_t)slot_capacity);
    if (ring->storage == NULL) {
        free(ring->slots);
        free(ring);
        return CATAP_STATUS_OUT_OF_MEMORY;
    }

    ring->slot_count = slot_count;
    ring->physical_slot_count = physical_slot_count;
    ring->slot_capacity = slot_capacity;
    /* macOS faults in new pages on first write. Touch the start of each slot
     * here so the IOProc doesn't page-fault on first use. With 16,384-frame
     * slots, slot_capacity / 32 covers 512 frames (Core Audio's default buffer
     * size). The 16 KiB floor is one Apple silicon page and holds 2,048 float32
     * stereo frames. */
    size_t touched_bytes = slot_capacity / 32u;
    if (touched_bytes < 16384u) {
        touched_bytes = 16384u;
    }
    if (touched_bytes > slot_capacity) {
        touched_bytes = slot_capacity;
    }
    for (uint32_t index = 0; index < physical_slot_count; ++index) {
        ring->slots[index].data =
            ring->storage + ((size_t)index * (size_t)slot_capacity);
        memset(ring->slots[index].data, 0, touched_bytes);
    }

    /* Writing data pointers touches every metadata page except possibly
     * the tail of the last slot. Force that page in before the first wrap. */
    volatile catap_audio_slot_t *last = &ring->slots[slot_count];
    last->info.input_sample_time = 0;

    atomic_init(&ring->write_index, 0u);
    atomic_init(&ring->read_index, 0u);
    atomic_init(&ring->dropped_chunks, 0u);
    atomic_init(&ring->dropped_frames, 0u);
    atomic_init(&ring->oversized_chunks, 0u);

    *out_ring = ring;
    return CATAP_STATUS_OK;
}

void catap_audio_ring_destroy(catap_audio_ring_t *ring) {
    if (ring == NULL) {
        return;
    }
    free(ring->storage);
    free(ring->slots);
    free(ring);
}

void catap_audio_ring_reset(catap_audio_ring_t *ring) {
    if (ring == NULL) {
        return;
    }
    atomic_store_explicit(&ring->write_index, 0u, memory_order_release);
    atomic_store_explicit(&ring->read_index, 0u, memory_order_release);
    atomic_store_explicit(&ring->dropped_chunks, 0u, memory_order_relaxed);
    atomic_store_explicit(&ring->dropped_frames, 0u, memory_order_relaxed);
    atomic_store_explicit(&ring->oversized_chunks, 0u, memory_order_relaxed);
}

int32_t catap_audio_ring_try_write(
    catap_audio_ring_t *ring,
    const void *data,
    uint32_t byte_count,
    uint32_t frame_count,
    uint32_t buffer_index,
    double input_sample_time,
    uint32_t flags
) {
    if (ring == NULL || (byte_count > 0 && data == NULL)) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }
    if (byte_count > ring->slot_capacity) {
        catap_record_drop(ring, frame_count);
        atomic_fetch_add_explicit(&ring->oversized_chunks, 1u, memory_order_relaxed);
        return CATAP_STATUS_BUFFER_TOO_LARGE;
    }

    const uint32_t write_index =
        atomic_load_explicit(&ring->write_index, memory_order_relaxed);
    const uint32_t next_write_index = catap_next_index(ring, write_index);
    const uint32_t read_index =
        atomic_load_explicit(&ring->read_index, memory_order_acquire);

    if (next_write_index == read_index) {
        catap_record_drop(ring, frame_count);
        return CATAP_STATUS_RING_FULL;
    }

    catap_audio_ring_fill_slot(
        ring,
        write_index,
        data,
        byte_count,
        frame_count,
        buffer_index,
        input_sample_time,
        flags
    );

    atomic_store_explicit(&ring->write_index, next_write_index, memory_order_release);
    return CATAP_STATUS_OK;
}

int32_t catap_audio_ring_try_read(
    catap_audio_ring_t *ring,
    void *destination,
    uint32_t destination_capacity,
    catap_audio_chunk_info_t *out_info
) {
    if (ring == NULL || out_info == NULL) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }

    const uint32_t read_index =
        atomic_load_explicit(&ring->read_index, memory_order_relaxed);
    const uint32_t write_index =
        atomic_load_explicit(&ring->write_index, memory_order_acquire);

    if (read_index == write_index) {
        return CATAP_STATUS_RING_EMPTY;
    }

    catap_audio_slot_t *slot = &ring->slots[read_index];
    if (slot->info.byte_count > destination_capacity) {
        return CATAP_STATUS_BUFFER_TOO_SMALL;
    }
    if (slot->info.byte_count > 0 && destination == NULL) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }

    if (slot->info.byte_count > 0) {
        memcpy(destination, slot->data, slot->info.byte_count);
    }
    *out_info = slot->info;

    atomic_store_explicit(
        &ring->read_index, catap_next_index(ring, read_index), memory_order_release
    );
    return CATAP_STATUS_OK;
}

int32_t catap_audio_ring_stats(
    catap_audio_ring_t *ring,
    catap_audio_ring_stats_t *out_stats
) {
    if (ring == NULL || out_stats == NULL) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }

    out_stats->slot_count = ring->slot_count;
    out_stats->slot_capacity = ring->slot_capacity;
    out_stats->queued_chunks = catap_audio_ring_queued_count(ring);
    out_stats->dropped_chunks =
        atomic_load_explicit(&ring->dropped_chunks, memory_order_relaxed);
    out_stats->dropped_frames =
        atomic_load_explicit(&ring->dropped_frames, memory_order_relaxed);
    out_stats->oversized_chunks =
        atomic_load_explicit(&ring->oversized_chunks, memory_order_relaxed);
    return CATAP_STATUS_OK;
}

int32_t catap_recorder_create(
    const catap_recorder_config_t *config,
    catap_recorder_t **out_recorder
) {
    if (
        config == NULL ||
        out_recorder == NULL ||
        config->slot_count == 0 ||
        config->slot_capacity == 0 ||
        config->buffer_count == 0 ||
        config->buffer_count > CATAP_MAX_BUFFERS
    ) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }
    /* Every callback consumes buffer_count slots as one atomic group, so a
     * ring smaller than one group could never accept a single callback. */
    if (config->slot_count < config->buffer_count) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }
    for (uint32_t index = 0; index < config->buffer_count; ++index) {
        if (
            config->expected_channel_count[index] == 0 ||
            config->bytes_per_frame[index] == 0
        ) {
            return CATAP_STATUS_INVALID_ARGUMENT;
        }
    }

    catap_recorder_t *recorder = calloc(1, sizeof(*recorder));
    if (recorder == NULL) {
        return CATAP_STATUS_OUT_OF_MEMORY;
    }

    const int32_t status = catap_audio_ring_create(
        config->slot_count, config->slot_capacity, &recorder->ring
    );
    if (status != CATAP_STATUS_OK) {
        free(recorder);
        return status;
    }

    recorder->buffer_count = config->buffer_count;
    for (uint32_t index = 0; index < config->buffer_count; ++index) {
        recorder->expected_channel_count[index] =
            config->expected_channel_count[index];
        recorder->bytes_per_frame[index] = config->bytes_per_frame[index];
    }
    atomic_init(&recorder->captured_chunks, 0u);
    atomic_init(&recorder->captured_frames, 0u);
    atomic_init(&recorder->callback_failures, 0u);
    atomic_init(&recorder->last_error_status, CATAP_STATUS_OK);

    atomic_init(&recorder->pending, 0);
    atomic_init(&recorder->stopped, false);
    atomic_init(&recorder->notification_error, KERN_SUCCESS);
    recorder->owner = getpid();
    if (semaphore_create(mach_task_self(), &recorder->ready, SYNC_POLICY_FIFO, 0)
        != KERN_SUCCESS) {
        catap_audio_ring_destroy(recorder->ring);
        free(recorder);
        return CATAP_STATUS_SEMAPHORE_INIT_FAILED;
    }
    /* Resolve the actual post path and consume its credit before HAL starts. */
    if (catap_signal_reader(recorder) != KERN_SUCCESS ||
        semaphore_timedwait(recorder->ready, (mach_timespec_t){0, 0}) != KERN_SUCCESS) {
        catap_recorder_destroy(recorder);
        return CATAP_STATUS_SEMAPHORE_INIT_FAILED;
    }
    *out_recorder = recorder;
    return CATAP_STATUS_OK;
}

int32_t catap_recorder_destroy(catap_recorder_t *recorder) {
    if (recorder == NULL) {
        return CATAP_STATUS_OK;
    }
    /* A Mach port name may identify an unrelated right in a forked child. */
    int32_t status = CATAP_STATUS_OK;
    if (recorder->owner == getpid() &&
        semaphore_destroy(mach_task_self(), recorder->ready) != KERN_SUCCESS) {
        status = CATAP_STATUS_SEMAPHORE_DESTROY_FAILED;
    }
    catap_audio_ring_destroy(recorder->ring);
    free(recorder);
    return status;
}

void catap_recorder_reset(catap_recorder_t *recorder) {
    if (recorder == NULL || recorder->owner != getpid()) {
        return;
    }
    /* The producer, reader and canceler must all be idle. Discard any
     * unused data and stop credits before reusing the recorder. */
    kern_return_t result;
    do {
        result = semaphore_timedwait(recorder->ready, (mach_timespec_t){0, 0});
    } while (result == KERN_SUCCESS || result == KERN_ABORTED);
    atomic_store_explicit(
        &recorder->notification_error,
        result == KERN_OPERATION_TIMED_OUT ? KERN_SUCCESS : result,
        memory_order_relaxed
    );
    atomic_store_explicit(&recorder->pending, 0, memory_order_relaxed);
    catap_audio_ring_reset(recorder->ring);
    atomic_store_explicit(&recorder->stopped, false, memory_order_relaxed);
    atomic_store_explicit(&recorder->captured_chunks, 0u, memory_order_relaxed);
    atomic_store_explicit(&recorder->captured_frames, 0u, memory_order_relaxed);
    atomic_store_explicit(&recorder->callback_failures, 0u, memory_order_relaxed);
    atomic_store_explicit(
        &recorder->last_error_status, CATAP_STATUS_OK, memory_order_relaxed
    );
}

void catap_recorder_cancel_wait(catap_recorder_t *recorder) {
    if (recorder != NULL && recorder->owner == getpid() &&
        !atomic_exchange_explicit(&recorder->stopped, true, memory_order_release)) {
        /* A producer may have set pending without signaling yet. */
        catap_signal_reader(recorder);
    }
}

int32_t catap_recorder_read(
    catap_recorder_t *recorder,
    void *destination,
    uint32_t destination_capacity,
    catap_audio_chunk_info_t *out_info
) {
    if (recorder == NULL) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }
    catap_audio_ring_t *ring = recorder->ring;
    bool expired = false;
    for (;;) {
        const int32_t status = catap_audio_ring_try_read(
            ring, destination, destination_capacity, out_info
        );
        if (status == CATAP_STATUS_RING_EMPTY) {
            out_info->flags = 0;
        } else if (status != CATAP_STATUS_OK) {
            return status;
        }
        /* Report failures even with a backlog or an empty ring.
         * Keep good audio available for the normal and final drains. */
        if (atomic_load_explicit(&recorder->notification_error, memory_order_acquire) ||
            atomic_load_explicit(&recorder->callback_failures, memory_order_relaxed) ||
            atomic_load_explicit(&ring->dropped_chunks, memory_order_relaxed)) {
            out_info->flags |= CATAP_READ_CAPTURE_FAILED;
            return status;
        }
        if (status == CATAP_STATUS_OK || expired ||
            atomic_load_explicit(&recorder->stopped, memory_order_acquire) ||
            recorder->owner != getpid()) {
            return status;
        }

        /* A refused post can strand the last group, failure or stop.
         * The 100 ms backstop returns control even if the channel failed. */
        const kern_return_t result =
            semaphore_timedwait(recorder->ready, (mach_timespec_t){0, 100000000});
        if (result == KERN_SUCCESS) {
            /* Only a consumed signal lets us clear pending. Recheck the
             * ring after clearing it, even if the signal was for old data. */
            atomic_exchange_explicit(&recorder->pending, 0u, memory_order_acquire);
        } else if (result == KERN_OPERATION_TIMED_OUT) {
            expired = true;
        } else if (result != KERN_ABORTED) {
            atomic_store_explicit(
                &recorder->notification_error, result, memory_order_release
            );
        }
        /* Always recheck the ring, including after an interrupted wait. */
    }
}

int32_t catap_recorder_stats(
    catap_recorder_t *recorder,
    catap_recorder_stats_t *out_stats
) {
    if (recorder == NULL || out_stats == NULL) {
        return CATAP_STATUS_INVALID_ARGUMENT;
    }

    out_stats->notification_error =
        atomic_load_explicit(&recorder->notification_error, memory_order_acquire);
    out_stats->captured_chunks =
        atomic_load_explicit(&recorder->captured_chunks, memory_order_relaxed);
    out_stats->captured_frames =
        atomic_load_explicit(&recorder->captured_frames, memory_order_relaxed);
    out_stats->callback_failures =
        atomic_load_explicit(&recorder->callback_failures, memory_order_relaxed);
    out_stats->last_error_status =
        atomic_load_explicit(&recorder->last_error_status, memory_order_relaxed);
    return catap_audio_ring_stats(recorder->ring, &out_stats->ring);
}

OSStatus catap_recorder_io_proc(
    AudioObjectID device,
    const AudioTimeStamp *now,
    const AudioBufferList *input_data,
    const AudioTimeStamp *input_time,
    AudioBufferList *output_data,
    const AudioTimeStamp *output_time,
    void *client_data
) CATAP_NONBLOCKING {
    (void)device;
    (void)now;
    (void)output_data;
    (void)output_time;

    catap_recorder_t *recorder = client_data;
    if (recorder == NULL || input_data == NULL) {
        return noErr;
    }

    const uint32_t buffer_count = input_data->mNumberBuffers;
    if (buffer_count == 0) {
        return noErr;
    }
    if (buffer_count != recorder->buffer_count) {
        catap_recorder_record_failure(
            recorder, CATAP_STATUS_UNSUPPORTED_AUDIO_LAYOUT
        );
        return noErr;
    }

    /* Validate every buffer before writing anything, so one malformed
     * buffer never leaves the ring holding a torn callback group. */
    uint32_t frame_counts[CATAP_MAX_BUFFERS];
    uint32_t oversized_count = 0;
    uint32_t group_frame_count = 0;
    for (uint32_t index = 0; index < buffer_count; ++index) {
        const AudioBuffer *buffer = &input_data->mBuffers[index];
        const uint32_t byte_count = buffer->mDataByteSize;
        /* Core Audio can deliver an entirely empty AudioBufferList during a
         * transition. Its channel metadata is not reliable, so defer the
         * decision until every buffer has been inspected. A partly-empty
         * group is rejected below because publishing it would shorten only
         * some tracks and permanently shift their timelines. */
        if (byte_count == 0) {
            frame_counts[index] = 0;
            continue;
        }
        if (buffer->mData == NULL) {
            catap_recorder_record_failure(
                recorder, CATAP_STATUS_INVALID_AUDIO_BUFFER
            );
            return noErr;
        }
        if (buffer->mNumberChannels != recorder->expected_channel_count[index]) {
            catap_recorder_record_failure(
                recorder, CATAP_STATUS_UNSUPPORTED_AUDIO_LAYOUT
            );
            return noErr;
        }
        if (byte_count % recorder->bytes_per_frame[index] != 0) {
            catap_recorder_record_failure(
                recorder, CATAP_STATUS_INVALID_AUDIO_BUFFER
            );
            return noErr;
        }
        if (byte_count > recorder->ring->slot_capacity) {
            ++oversized_count;
        }
        frame_counts[index] = byte_count / recorder->bytes_per_frame[index];
    }
    group_frame_count = frame_counts[0];
    if (group_frame_count == 0) {
        for (uint32_t index = 1; index < buffer_count; ++index) {
            if (frame_counts[index] != 0) {
                catap_recorder_record_failure(
                    recorder, CATAP_STATUS_INVALID_AUDIO_BUFFER
                );
                return noErr;
            }
        }
        return noErr;
    }
    for (uint32_t index = 1; index < buffer_count; ++index) {
        if (frame_counts[index] != group_frame_count) {
            catap_recorder_record_failure(
                recorder, CATAP_STATUS_INVALID_AUDIO_BUFFER
            );
            return noErr;
        }
    }
    if (oversized_count > 0) {
        for (uint32_t index = 0; index < buffer_count; ++index) {
            catap_record_drop(recorder->ring, frame_counts[index]);
        }
        atomic_fetch_add_explicit(
            &recorder->ring->oversized_chunks,
            (unsigned long long)oversized_count,
            memory_order_relaxed
        );
        catap_notify_reader(recorder);
        return noErr;
    }

    /* All-or-nothing group write: either every buffer of this callback is
     * queued or the whole callback is dropped, so per-track streams never
     * fall out of step with each other. Only the IOProc writes, so the free
     * count cannot shrink underneath it. */
    if (catap_audio_ring_free_count(recorder->ring) < buffer_count) {
        for (uint32_t index = 0; index < buffer_count; ++index) {
            catap_record_drop(recorder->ring, frame_counts[index]);
        }
        catap_notify_reader(recorder);
        return noErr;
    }

    const uint32_t has_sample_time =
        input_time != NULL &&
        (input_time->mFlags & kAudioTimeStampSampleTimeValid) != 0;
    const double input_sample_time =
        has_sample_time ? input_time->mSampleTime : 0.0;
    const uint32_t flags =
        has_sample_time ? CATAP_CHUNK_HAS_INPUT_SAMPLE_TIME : 0u;

    uint32_t write_index =
        atomic_load_explicit(&recorder->ring->write_index, memory_order_relaxed);
    for (uint32_t index = 0; index < buffer_count; ++index) {
        const AudioBuffer *buffer = &input_data->mBuffers[index];
        catap_audio_ring_fill_slot(
            recorder->ring,
            write_index,
            buffer->mData,
            buffer->mDataByteSize,
            frame_counts[index],
            index,
            input_sample_time,
            flags
        );
        write_index = catap_next_index(recorder->ring, write_index);
    }
    atomic_store_explicit(
        &recorder->ring->write_index, write_index, memory_order_release
    );

    /* Both frame counters sum across every buffer of the group, so captured
     * and dropped totals stay comparable for multi-buffer captures. */
    atomic_fetch_add_explicit(
        &recorder->captured_chunks,
        (unsigned long long)buffer_count,
        memory_order_relaxed
    );
    atomic_fetch_add_explicit(
        &recorder->captured_frames,
        (unsigned long long)group_frame_count * (unsigned long long)buffer_count,
        memory_order_relaxed
    );
    catap_notify_reader(recorder);
    return noErr;
}
