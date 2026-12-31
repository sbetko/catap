/* Force publications on each side of the kernel wait without relying on
 * thread scheduling. Use real Mach credits, including when nobody waits. */
#include "catap_coreaudio.h"
#include <assert.h>
#include <mach/mach.h>
#include <pthread.h>
#include <stdbool.h>

static kern_return_t observe_wait(semaphore_t sem, mach_timespec_t timeout);
static bool refuse_signal;
#define semaphore_signal(s) (refuse_signal ? KERN_DENIED : semaphore_signal(s))
#define semaphore_timedwait(...) observe_wait(__VA_ARGS__)
#include "../native/catap_coreaudio/src/catap_coreaudio.c"
#undef semaphore_timedwait
#undef semaphore_signal

static catap_recorder_t *recorder;
static void (*before_wait)(void);
static void (*before_ack)(void);
static kern_return_t interrupt_wait;
static unsigned waits, timeouts;

static kern_return_t take_credit(semaphore_t sem) {
    return semaphore_timedwait(sem, (mach_timespec_t){0, 0});
}

/* In the threaded test each empty read requests exactly one group.
 * A lost signal must fail the test even if a later timeout finds the audio.
 * The parent process bounds the test, so slow scheduling is harmless. */
enum { HANDOFFS = 256 };
static semaphore_t request;

static kern_return_t wait_for_post(semaphore_t sem, mach_timespec_t timeout) {
    kern_return_t result;
    do {
        result = semaphore_timedwait(sem, timeout);
    } while (result == KERN_ABORTED || result == KERN_OPERATION_TIMED_OUT);
    return result;
}

static kern_return_t observe_wait(semaphore_t sem, mach_timespec_t timeout) {
    if (!timeout.tv_sec && !timeout.tv_nsec) {
        return take_credit(sem);  /* Startup or reset. */
    }
    assert(timeout.tv_sec == 0 && timeout.tv_nsec == 100000000);
    assert(++waits <= 3);
    if (request != MACH_PORT_NULL) {
        assert(semaphore_signal(request) == KERN_SUCCESS);
        return wait_for_post(sem, timeout);
    }
    if (before_wait) {
        before_wait();
        before_wait = NULL;
    }
    if (interrupt_wait) {
        const kern_return_t result = interrupt_wait;
        interrupt_wait = 0;
        return result;
    }
    /* The IOProc or cancellation must already have left a credit. */
    const kern_return_t result = take_credit(sem);
    if (result == KERN_OPERATION_TIMED_OUT) {
        ++timeouts;
    } else {
        assert(result == KERN_SUCCESS);
        if (before_ack) {
            before_ack();
            before_ack = NULL;
        }
    }
    return result;
}

static void send_buffer(uint32_t word, uint32_t channels, uint32_t bytes) {
    uint32_t data[2] = {word, 0};
    AudioBufferList input = {1, {{channels, bytes, data}}};
    assert(catap_recorder_io_proc(0, NULL, &input, NULL, NULL, NULL, recorder) == noErr);
}

static void *publish_on_request(void *unused) {
    (void)unused;
    for (uint32_t i = 1; i <= HANDOFFS; ++i) {
        assert(wait_for_post(request, (mach_timespec_t){1, 0}) == KERN_SUCCESS);
        send_buffer(i, 1, 4);
    }
    return NULL;
}

static void publish(void) { send_buffer(1, 1, 4); }
static void publish_next(void) { send_buffer(2, 1, 4); }
static void malformed(void) { send_buffer(1, 2, 4); }
static void oversized(void) { send_buffer(1, 1, 8); }
static void stop(void) { catap_recorder_cancel_wait(recorder); }

static void expect_read(uint32_t expected, uint32_t flags) {
    catap_audio_chunk_info_t info;
    uint32_t word = 0;
    waits = timeouts = 0;
    const int32_t status = catap_recorder_read(recorder, &word, sizeof word, &info);
    assert(status == (expected ? CATAP_STATUS_OK : CATAP_STATUS_RING_EMPTY));
    assert(word == expected && info.flags == flags);
    assert(!before_wait && !before_ack && !interrupt_wait);
}

static void reset(void) {
    refuse_signal = false;
    catap_recorder_reset(recorder);
    assert(!recorder->pending && !recorder->stopped && !recorder->notification_error);
    assert(take_credit(recorder->ready) == KERN_OPERATION_TIMED_OUT);
}

int main(void) {
    const catap_recorder_config_t config = {
        .slot_count = 2, .slot_capacity = 4, .buffer_count = 1,
        .expected_channel_count = {1}, .bytes_per_frame = {4},
    };
    refuse_signal = true;
    assert(catap_recorder_create(&config, &recorder) == CATAP_STATUS_SEMAPHORE_INIT_FAILED);
    assert(recorder == NULL);
    refuse_signal = false;
    assert(catap_recorder_create(&config, &recorder) == CATAP_STATUS_OK);
    assert(take_credit(recorder->ready) == KERN_OPERATION_TIMED_OUT);

    pthread_t writer;
    assert(semaphore_create(mach_task_self(), &request, SYNC_POLICY_FIFO, 0) == KERN_SUCCESS);
    assert(pthread_create(&writer, NULL, publish_on_request, NULL) == 0);
    for (uint32_t i = 1; i <= HANDOFFS; ++i) {
        expect_read(i, 0);
        assert(waits == 1 && !recorder->pending);
    }
    assert(pthread_join(writer, NULL) == 0);
    assert(semaphore_destroy(mach_task_self(), request) == KERN_SUCCESS);
    request = MACH_PORT_NULL;
    reset();

    /* Publish one group after the empty check and a second after the
     * wait succeeds, before the reader clears pending. */
    before_wait = publish;
    before_ack = publish_next;
    expect_read(1, 0);
    assert(waits == 1 && !timeouts && !recorder->pending);
    expect_read(2, 0);
    assert(!waits && take_credit(recorder->ready) == KERN_OPERATION_TIMED_OUT);

    /* Neither an interruption nor a timeout consumes the concurrent post.
     * The next empty read must still acknowledge it. */
    const kern_return_t races[] = {KERN_ABORTED, KERN_OPERATION_TIMED_OUT};
    for (size_t i = 0; i < 2; ++i) {
        before_wait = publish;
        interrupt_wait = races[i];
        expect_read(1, 0);
        assert(recorder->pending);
        before_ack = publish_next;
        expect_read(2, 0);
        assert(!recorder->pending && !timeouts);
    }
    interrupt_wait = KERN_ABORTED;
    expect_read(0, 0);
    assert(waits == 2 && timeouts == 1);

    /* Loss can be the last event even though nothing reached the ring. */
    before_wait = malformed;
    expect_read(0, CATAP_READ_CAPTURE_FAILED);
    assert(!timeouts);
    reset();
    before_wait = oversized;
    expect_read(0, CATAP_READ_CAPTURE_FAILED);
    assert(!timeouts);
    reset();
    before_wait = publish;
    before_ack = malformed;
    expect_read(1, CATAP_READ_CAPTURE_FAILED);
    reset();

    /* Stop must wake a reader that has not entered the kernel yet. */
    before_wait = stop;
    expect_read(0, 0);
    assert(waits == 1 && !timeouts);
    expect_read(0, 0);
    assert(!waits);
    reset();

    /* A reader can keep finding data without ever consuming a signal.
     * Stop has its own credit even with a data signal outstanding. */
    for (unsigned i = 0; i < 10000; ++i) {
        publish();
        expect_read(1, 0);
        assert(!waits);
    }
    stop();
    stop();
    assert(take_credit(recorder->ready) == KERN_SUCCESS);
    assert(take_credit(recorder->ready) == KERN_SUCCESS);
    assert(take_credit(recorder->ready) == KERN_OPERATION_TIMED_OUT);
    reset();
    publish();
    stop();
    expect_read(1, 0);
    expect_read(0, 0);
    assert(!waits);
    reset();

    /* A refused post leaves no credit. The timeout rechecks both the
     * error and the audio. Preserve simultaneous loss diagnostics. */
    refuse_signal = true;
    before_wait = publish;
    expect_read(1, CATAP_READ_CAPTURE_FAILED);
    assert(timeouts == 1);
    malformed();
    oversized();
    catap_recorder_stats_t stats;
    assert(catap_recorder_stats(recorder, &stats) == CATAP_STATUS_OK);
    assert(stats.notification_error == KERN_DENIED && stats.captured_chunks == 1);
    assert(stats.callback_failures == 1 && stats.ring.oversized_chunks == 1);
    reset();
    refuse_signal = true;
    before_wait = stop;
    expect_read(0, CATAP_READ_CAPTURE_FAILED);
    assert(timeouts == 1 && recorder->stopped);
    reset();
    interrupt_wait = KERN_INVALID_NAME;
    expect_read(0, CATAP_READ_CAPTURE_FAILED);
    assert(recorder->notification_error == KERN_INVALID_NAME);

    const semaphore_t name = recorder->ready;
    assert(catap_recorder_destroy(recorder) == CATAP_STATUS_OK);
    mach_port_type_t type;
    assert(mach_port_type(mach_task_self(), name, &type) == KERN_INVALID_NAME);

    /* In a forked child the same port name may refer to another object.
     * Simulate a different owner without forking a Core Audio process. */
    assert(catap_recorder_create(&config, &recorder) == CATAP_STATUS_OK);
    const semaphore_t foreign = recorder->ready;
    recorder->owner = 0;
    assert(semaphore_signal(foreign) == KERN_SUCCESS);
    catap_recorder_reset(recorder);
    expect_read(0, 0);
    assert(!waits);
    stop();
    assert(!recorder->stopped);
    assert(catap_recorder_destroy(recorder) == CATAP_STATUS_OK);
    assert(take_credit(foreign) == KERN_SUCCESS);
    assert(take_credit(foreign) == KERN_OPERATION_TIMED_OUT);
    assert(semaphore_destroy(mach_task_self(), foreign) == KERN_SUCCESS);
    return 0;
}
