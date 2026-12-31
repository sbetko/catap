/*
 * Test program for catap_coreaudio.c, compiled with Clang sanitizers by
 * tests/test_native_coreaudio_sanitizers.py. It runs every argument and
 * buffer check of the ring and recorder functions from one thread, then runs
 * catap_recorder_io_proc and catap_recorder_read on two threads at once, as
 * the Core Audio I/O thread and catap's drain thread do.
 */
#include "catap_coreaudio.h"

#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define CHECK(condition)                                                       \
    do {                                                                       \
        if (!(condition)) {                                                    \
            fprintf(                                                           \
                stderr, "%s:%d: check failed: %s\n", __FILE__, __LINE__,       \
                #condition                                                     \
            );                                                                 \
            exit(1);                                                           \
        }                                                                      \
    } while (0)

enum { STRESS_CALLBACKS = 200000, STRESS_SLOT_CAPACITY = 64 };

/* Both configs have an odd number of physical slots (slot_count + 1), so
 * some two-buffer groups start in the last slot and wrap to slot 0. */
static const catap_recorder_config_t edge_config = {
    .slot_count = 2,
    .slot_capacity = 8,
    .buffer_count = 2,
    .expected_channel_count = {2, 1},
    .bytes_per_frame = {8, 4},
};

static const catap_recorder_config_t stress_config = {
    .slot_count = 4,
    .slot_capacity = STRESS_SLOT_CAPACITY,
    .buffer_count = 2,
    .expected_channel_count = {2, 1},
    .bytes_per_frame = {8, 4},
};

#define CHECK_INVALID_CONFIG(field, value)                                     \
    do {                                                                       \
        catap_recorder_config_t config = edge_config;                          \
        config.field = value;                                                  \
        catap_recorder_t *rejected = NULL;                                     \
        CHECK(                                                                 \
            catap_recorder_create(&config, &rejected) ==                       \
            CATAP_STATUS_INVALID_ARGUMENT                                      \
        );                                                                     \
    } while (0)

/* The list is allocated for exactly count buffers, as Core Audio allocates
 * it, so ASan reports any read past mNumberBuffers. */
static void call_io_proc(
    catap_recorder_t *recorder,
    UInt32 count,
    const AudioBuffer *buffers,
    const AudioTimeStamp *input_time
) {
    AudioBufferList *list = malloc(
        offsetof(AudioBufferList, mBuffers) + count * sizeof(AudioBuffer)
    );
    CHECK(list != NULL);
    list->mNumberBuffers = count;
    memcpy(list->mBuffers, buffers, count * sizeof(AudioBuffer));
    CHECK(
        catap_recorder_io_proc(0, NULL, list, input_time, NULL, NULL, recorder)
        == noErr
    );
    free(list);
}

/* Runs the IOProc and checks that nothing was queued or dropped,
 * callback_failures matches whether error is non-OK, and last_error_status
 * equals error. Resets the recorder afterward. */
static void check_ignored(
    catap_recorder_t *recorder,
    UInt32 count,
    const AudioBuffer *buffers,
    int32_t error
) {
    call_io_proc(recorder, count, buffers, NULL);
    catap_recorder_stats_t stats;
    CHECK(catap_recorder_stats(recorder, &stats) == CATAP_STATUS_OK);
    CHECK(stats.captured_chunks == 0 && stats.ring.queued_chunks == 0);
    CHECK(stats.ring.dropped_chunks == 0);
    CHECK(stats.callback_failures == (error != CATAP_STATUS_OK));
    CHECK(stats.last_error_status == error);
    catap_recorder_reset(recorder);
}

static catap_audio_chunk_info_t read_chunk(
    catap_recorder_t *recorder,
    const uint8_t *expected,
    uint32_t byte_count
) {
    uint8_t data[8];
    catap_audio_chunk_info_t info;
    CHECK(
        catap_recorder_read(recorder, data, sizeof data, &info) ==
        CATAP_STATUS_OK
    );
    CHECK(info.byte_count == byte_count);
    CHECK(memcmp(data, expected, byte_count) == 0);
    return info;
}

static void check_ring_edges(void) {
    catap_audio_ring_t *ring = NULL;
    CHECK(catap_audio_ring_create(0, 8, &ring) == CATAP_STATUS_INVALID_ARGUMENT);
    CHECK(catap_audio_ring_create(1, 0, &ring) == CATAP_STATUS_INVALID_ARGUMENT);
    CHECK(
        catap_audio_ring_create(UINT32_MAX, 8, &ring) ==
        CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(catap_audio_ring_create(1, 8, NULL) == CATAP_STATUS_INVALID_ARGUMENT);
    catap_audio_ring_destroy(NULL);
    catap_audio_ring_reset(NULL);
    CHECK(catap_audio_ring_create(1, 8, &ring) == CATAP_STATUS_OK);

    /* Every array is exactly as long as the bytes passed with it, so ASan
     * reports a copy of even one byte too many. */
    const uint8_t full[8] = {1, 2, 3, 4, 5, 6, 7, 8};
    const uint8_t over[9] = {0};
    const uint8_t half[4] = {9, 10, 11, 12};
    uint8_t small[7];
    uint8_t out[8];
    catap_audio_chunk_info_t info;
    catap_audio_ring_stats_t stats;

    CHECK(
        catap_audio_ring_try_write(NULL, full, 8, 2, 0, 0.0, 0) ==
        CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(
        catap_audio_ring_try_write(ring, NULL, 8, 2, 0, 0.0, 0) ==
        CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(
        catap_audio_ring_try_read(NULL, out, 8, &info) ==
        CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(
        catap_audio_ring_try_read(ring, out, 8, NULL) ==
        CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(catap_audio_ring_try_read(ring, out, 8, &info) == CATAP_STATUS_RING_EMPTY);

    CHECK(catap_audio_ring_try_write(ring, full, 8, 2, 0, 0.0, 0) == CATAP_STATUS_OK);
    CHECK(
        catap_audio_ring_try_write(ring, full, 8, 2, 0, 0.0, 0) ==
        CATAP_STATUS_RING_FULL
    );
    CHECK(
        catap_audio_ring_try_read(ring, small, sizeof small, &info) ==
        CATAP_STATUS_BUFFER_TOO_SMALL
    );
    CHECK(
        catap_audio_ring_try_read(ring, NULL, 8, &info) ==
        CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(catap_audio_ring_try_read(ring, out, 8, &info) == CATAP_STATUS_OK);
    CHECK(info.byte_count == 8 && memcmp(out, full, 8) == 0);

    /* The write index is now 1, the last physical slot. Slots share one
     * allocation, so ASan sees a copy past slot_capacity only from here. */
    CHECK(
        catap_audio_ring_try_write(ring, over, 9, 3, 0, 0.0, 0) ==
        CATAP_STATUS_BUFFER_TOO_LARGE
    );
    CHECK(
        catap_audio_ring_try_write(
            ring, full, 8, 2, 1, 5.0, CATAP_CHUNK_HAS_INPUT_SAMPLE_TIME
        ) == CATAP_STATUS_OK
    );
    CHECK(catap_audio_ring_try_read(ring, out, 8, &info) == CATAP_STATUS_OK);
    CHECK(info.byte_count == 8 && memcmp(out, full, 8) == 0);
    CHECK(info.buffer_index == 1 && info.input_sample_time == 5.0);

    CHECK(catap_audio_ring_try_write(ring, half, 4, 1, 0, 0.0, 0) == CATAP_STATUS_OK);
    CHECK(catap_audio_ring_try_read(ring, out, 8, &info) == CATAP_STATUS_OK);
    CHECK(info.byte_count == 4 && memcmp(out, half, 4) == 0);
    CHECK(catap_audio_ring_try_write(ring, NULL, 0, 0, 0, 0.0, 0) == CATAP_STATUS_OK);
    CHECK(catap_audio_ring_try_read(ring, NULL, 0, &info) == CATAP_STATUS_OK);
    CHECK(info.byte_count == 0);

    CHECK(catap_audio_ring_stats(NULL, &stats) == CATAP_STATUS_INVALID_ARGUMENT);
    CHECK(catap_audio_ring_stats(ring, NULL) == CATAP_STATUS_INVALID_ARGUMENT);
    CHECK(catap_audio_ring_stats(ring, &stats) == CATAP_STATUS_OK);
    CHECK(stats.queued_chunks == 0 && stats.oversized_chunks == 1);
    CHECK(stats.dropped_chunks == 2 && stats.dropped_frames == 5);
    catap_audio_ring_reset(ring);
    CHECK(catap_audio_ring_stats(ring, &stats) == CATAP_STATUS_OK);
    CHECK(stats.dropped_chunks == 0 && stats.oversized_chunks == 0);
    catap_audio_ring_destroy(ring);
}

static void check_recorder_edges(void) {
    CHECK_INVALID_CONFIG(slot_count, 0);
    CHECK_INVALID_CONFIG(slot_count, 1);
    CHECK_INVALID_CONFIG(slot_capacity, 0);
    CHECK_INVALID_CONFIG(buffer_count, 0);
    CHECK_INVALID_CONFIG(expected_channel_count[1], 0);
    CHECK_INVALID_CONFIG(bytes_per_frame[1], 0);

    /* Every layout entry is valid, so only the CATAP_MAX_BUFFERS bound keeps
     * catap_recorder_create from reading past both arrays. */
    catap_recorder_config_t too_many = {
        .slot_count = 32,
        .slot_capacity = 8,
        .buffer_count = CATAP_MAX_BUFFERS + 1,
    };
    for (uint32_t index = 0; index < CATAP_MAX_BUFFERS; ++index) {
        too_many.expected_channel_count[index] = 1;
        too_many.bytes_per_frame[index] = 4;
    }
    catap_recorder_t *recorder = NULL;
    CHECK(
        catap_recorder_create(&too_many, &recorder) ==
        CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(catap_recorder_create(NULL, &recorder) == CATAP_STATUS_INVALID_ARGUMENT);
    CHECK(
        catap_recorder_create(&edge_config, NULL) == CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(catap_recorder_create(&edge_config, &recorder) == CATAP_STATUS_OK);

    uint8_t left[8] = {1, 2, 3, 4, 5, 6, 7, 8};
    uint8_t right[4] = {9, 10, 11, 12};
    uint8_t wide[16] = {0};
    const AudioBuffer group[2] = {{2, 8, left}, {1, 4, right}};
    catap_audio_chunk_info_t info;
    catap_recorder_stats_t stats;

    CHECK(
        catap_recorder_read(NULL, left, 8, &info) == CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(
        catap_recorder_read(recorder, left, 8, NULL) == CATAP_STATUS_INVALID_ARGUMENT
    );
    CHECK(catap_recorder_stats(NULL, &stats) == CATAP_STATUS_INVALID_ARGUMENT);
    CHECK(catap_recorder_stats(recorder, NULL) == CATAP_STATUS_INVALID_ARGUMENT);
    CHECK(catap_recorder_destroy(NULL) == CATAP_STATUS_OK);
    catap_recorder_reset(NULL);
    catap_recorder_cancel_wait(NULL);

    CHECK(catap_recorder_io_proc(0, NULL, NULL, NULL, NULL, NULL, recorder) == noErr);
    CHECK(catap_recorder_stats(recorder, &stats) == CATAP_STATUS_OK);
    CHECK(stats.callback_failures == 0);
    call_io_proc(NULL, 2, group, NULL);

    check_ignored(recorder, 0, group, CATAP_STATUS_OK);
    check_ignored(
        recorder, 2, (AudioBuffer[]){{99, 0, NULL}, {0, 0, NULL}}, CATAP_STATUS_OK
    );
    check_ignored(recorder, 1, group, CATAP_STATUS_UNSUPPORTED_AUDIO_LAYOUT);
    /* One more buffer than the IOProc's frame_counts array holds. */
    check_ignored(
        recorder,
        CATAP_MAX_BUFFERS + 1,
        (AudioBuffer[CATAP_MAX_BUFFERS + 1]){{2, 8, left}, {1, 4, right}},
        CATAP_STATUS_UNSUPPORTED_AUDIO_LAYOUT
    );
    check_ignored(
        recorder,
        2,
        (AudioBuffer[]){{2, 8, NULL}, {1, 4, right}},
        CATAP_STATUS_INVALID_AUDIO_BUFFER
    );
    check_ignored(
        recorder,
        2,
        (AudioBuffer[]){{1, 8, left}, {1, 4, right}},
        CATAP_STATUS_UNSUPPORTED_AUDIO_LAYOUT
    );
    check_ignored(
        recorder,
        2,
        (AudioBuffer[]){{2, 4, left}, {1, 4, right}},
        CATAP_STATUS_INVALID_AUDIO_BUFFER
    );
    check_ignored(
        recorder,
        2,
        (AudioBuffer[]){{2, 8, left}, {1, 8, left}},
        CATAP_STATUS_INVALID_AUDIO_BUFFER
    );
    check_ignored(
        recorder,
        2,
        (AudioBuffer[]){{2, 8, left}, {1, 0, NULL}},
        CATAP_STATUS_INVALID_AUDIO_BUFFER
    );
    check_ignored(
        recorder,
        2,
        (AudioBuffer[]){{2, 0, NULL}, {1, 4, right}},
        CATAP_STATUS_INVALID_AUDIO_BUFFER
    );

    call_io_proc(recorder, 2, group, NULL);
    info = read_chunk(recorder, left, 8);
    CHECK(info.buffer_index == 0 && info.frame_count == 1 && info.flags == 0);
    info = read_chunk(recorder, right, 4);
    CHECK(info.buffer_index == 1 && info.frame_count == 1 && info.flags == 0);

    /* The write index is now 2, the last physical slot, so ASan sees a copy
     * of the oversized buffer if the IOProc lets one through. */
    call_io_proc(recorder, 2, (AudioBuffer[]){{2, 16, wide}, {1, 8, left}}, NULL);
    const AudioTimeStamp time = {
        .mSampleTime = 7.0, .mFlags = kAudioTimeStampSampleTimeValid
    };
    call_io_proc(recorder, 2, group, &time);
    call_io_proc(recorder, 2, group, &time);
    info = read_chunk(recorder, left, 8);
    CHECK(info.buffer_index == 0 && info.input_sample_time == 7.0);
    CHECK(info.flags == (CATAP_CHUNK_HAS_INPUT_SAMPLE_TIME | CATAP_READ_CAPTURE_FAILED));
    info = read_chunk(recorder, right, 4);
    CHECK(info.buffer_index == 1 && info.input_sample_time == 7.0);

    CHECK(catap_recorder_stats(recorder, &stats) == CATAP_STATUS_OK);
    CHECK(stats.captured_chunks == 4 && stats.captured_frames == 4);
    CHECK(stats.ring.dropped_chunks == 4 && stats.ring.dropped_frames == 6);
    CHECK(stats.ring.oversized_chunks == 1 && stats.ring.queued_chunks == 0);
    CHECK(stats.callback_failures == 0);
    CHECK(stats.notification_error == 0);
    CHECK(catap_recorder_destroy(recorder) == CATAP_STATUS_OK);
}

static uint32_t stress_frames(uint32_t sequence) {
    return 1 + sequence % 8;
}

/* Bytes 0 to 3 encode the sequence number and buffer 1 adds 64 to every
 * byte, so a chunk copied from another callback or buffer never matches. */
static void fill_payload(
    uint8_t *bytes,
    uint32_t byte_count,
    uint32_t sequence,
    uint32_t buffer_index
) {
    for (uint32_t index = 0; index < byte_count; ++index) {
        bytes[index] = (uint8_t)((sequence >> (8 * (index % 4))) + 64 * buffer_index);
    }
}

/* Sleeping hands the CPU to the other thread: the reader empties the ring
 * while the writer sleeps, and the writer fills it while the reader sleeps. */
static void pause_thread(void) {
    nanosleep(&(struct timespec){.tv_nsec = 20000}, NULL);
}

static atomic_bool writer_done;
static uint64_t frames_written;

static void *write_callbacks(void *recorder) {
    uint8_t bytes[2][STRESS_SLOT_CAPACITY];
    AudioTimeStamp time = {.mFlags = kAudioTimeStampSampleTimeValid};
    for (uint32_t sequence = 0; sequence < STRESS_CALLBACKS; ++sequence) {
        AudioBuffer buffers[2];
        for (uint32_t index = 0; index < 2; ++index) {
            const uint32_t byte_count =
                stress_frames(sequence) * stress_config.bytes_per_frame[index];
            fill_payload(bytes[index], byte_count, sequence, index);
            buffers[index] = (AudioBuffer){
                stress_config.expected_channel_count[index], byte_count, bytes[index]
            };
        }
        time.mSampleTime = sequence;
        call_io_proc(recorder, 2, buffers, &time);
        frames_written += 2 * stress_frames(sequence);
        if (sequence % 256 == 0) {
            pause_thread();
        }
    }
    atomic_store(&writer_done, true);
    return NULL;
}

static void run_stress(void) {
    catap_recorder_t *recorder = NULL;
    CHECK(catap_recorder_create(&stress_config, &recorder) == CATAP_STATUS_OK);
    pthread_t writer;
    CHECK(pthread_create(&writer, NULL, write_callbacks, recorder) == 0);

    uint8_t data[STRESS_SLOT_CAPACITY];
    uint8_t expected[STRESS_SLOT_CAPACITY];
    uint64_t chunks_read = 0;
    uint64_t frames_read = 0;
    uint64_t empty_reads = 0;
    uint32_t next_sequence = 0;
    catap_recorder_stats_t stats;
    for (;;) {
        /* Loaded before the read, so an empty ring after the writer finished
         * means every callback has been read or dropped. */
        const bool done = atomic_load(&writer_done);
        catap_audio_chunk_info_t info;
        const int32_t status =
            catap_recorder_read(recorder, data, sizeof data, &info);
        if (status == CATAP_STATUS_RING_EMPTY) {
            if (done) {
                CHECK(info.flags == CATAP_READ_CAPTURE_FAILED);
                break;
            }
            ++empty_reads;
            /* Stats are also available while the IOProc runs. */
            CHECK(catap_recorder_stats(recorder, &stats) == CATAP_STATUS_OK);
            CHECK(stats.ring.queued_chunks <= stress_config.slot_count);
            continue;
        }
        CHECK(status == CATAP_STATUS_OK);
        CHECK((info.flags & ~CATAP_READ_CAPTURE_FAILED) == CATAP_CHUNK_HAS_INPUT_SAMPLE_TIME);
        const uint32_t sequence = (uint32_t)info.input_sample_time;
        /* Groups are queued whole, so buffers 0 and 1 alternate and share a
         * sequence number, and sequence numbers only increase. */
        CHECK(info.buffer_index == chunks_read % 2);
        if (info.buffer_index == 0) {
            CHECK(sequence >= next_sequence);
            next_sequence = sequence + 1;
        } else {
            CHECK(sequence + 1 == next_sequence);
        }
        CHECK(info.frame_count == stress_frames(sequence));
        CHECK(
            info.byte_count ==
            info.frame_count * stress_config.bytes_per_frame[info.buffer_index]
        );
        fill_payload(expected, info.byte_count, sequence, info.buffer_index);
        CHECK(memcmp(data, expected, info.byte_count) == 0);
        ++chunks_read;
        frames_read += info.frame_count;
        /* Pausing after buffer 0 of a group leaves an odd number of chunks
         * queued, so the IOProc runs while one slot is free, too few for a
         * two-buffer group. */
        if (chunks_read % 512 == 1) {
            pause_thread();
        }
    }
    CHECK(pthread_join(writer, NULL) == 0);

    /* Every chunk the reader did not get must be counted as dropped. */
    CHECK(catap_recorder_stats(recorder, &stats) == CATAP_STATUS_OK);
    CHECK(stats.callback_failures == 0 && stats.ring.oversized_chunks == 0);
    CHECK(stats.captured_chunks == chunks_read);
    CHECK(stats.captured_frames == frames_read);
    CHECK(2 * STRESS_CALLBACKS == chunks_read + stats.ring.dropped_chunks);
    CHECK(frames_written == frames_read + stats.ring.dropped_frames);
    /* Fail a run that never filled the ring or never found it empty. */
    CHECK(stats.ring.dropped_chunks > 0 && empty_reads > 0);
    CHECK(stats.notification_error == 0);
    CHECK(catap_recorder_destroy(recorder) == CATAP_STATUS_OK);
}

int main(void) {
    check_ring_edges();
    check_recorder_edges();
    run_stress();
    return 0;
}
