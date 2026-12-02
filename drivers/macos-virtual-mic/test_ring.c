/* SPDX-License-Identifier: MIT */
#include "ring_buffer.h"
#include <assert.h>
#include <pthread.h>
#include <stdio.h>
#include <sched.h>

static AURing ring;
static float stereo[2 * (AU_RING_CAPACITY + 1000)];
static float mono[AU_RING_MAX_QUEUED + 64];
static _Atomic int done;

static void fill(size_t frames, float value) {
    for (size_t i = 0; i < frames; ++i) {
        stereo[2 * i] = value;
        stereo[2 * i + 1] = value + 2.0f;
    }
}
static void test_basics(void) {
    au_ring_init(&ring);
    assert(atomic_is_lock_free(&ring.slots[0]));
    assert(au_ring_read_mono(&ring, mono, 64, 1.0f) == 0);
    for (size_t i = 0; i < 64; ++i) assert(mono[i] == 0.0f);
    fill(100, 2.0f);
    au_ring_write_stereo(&ring, stereo, 100, 0.5f);
    assert(au_ring_queued(&ring) == 100);
    assert(au_ring_read_mono(&ring, mono, 128, 0.5f) == 100);
    for (size_t i = 0; i < 128; ++i) assert(mono[i] == (i < 100 ? 0.75f : 0.0f));
    au_ring_write_stereo(&ring, stereo, 100, 0.0f);
    assert(au_ring_read_mono(&ring, mono, 100, 1.0f) == 100);
    for (size_t i = 0; i < 100; ++i) assert(mono[i] == 0.0f);
    au_ring_write_stereo(&ring, stereo, 100, 1.0f);
    assert(au_ring_read_mono(&ring, mono, 100, 0.0f) == 100);
    for (size_t i = 0; i < 100; ++i) assert(mono[i] == 0.0f);
    assert(au_ring_queued(&ring) == 0); /* Muting still drains input. */
}
static void test_overflow_and_wrap(void) {
    au_ring_init(&ring);
    /* More than a physical wrap, including an oversized individual IO block. */
    size_t frames = AU_RING_CAPACITY + 1000;
    for (size_t i = 0; i < frames; ++i) stereo[2 * i] = stereo[2 * i + 1] = (float)i;
    au_ring_write_stereo(&ring, stereo, frames, 1.0f);
    assert(au_ring_queued(&ring) == AU_RING_MAX_QUEUED);
    assert(au_ring_read_mono(&ring, mono, AU_RING_MAX_QUEUED, 1.0f) == AU_RING_CATCHUP);
    for (size_t i = 0; i < AU_RING_MAX_QUEUED; ++i)
        assert(mono[i] == (i < AU_RING_CATCHUP ? (float)(frames - AU_RING_CATCHUP + i) : 0.0f));
    for (int j = 0; j < 1000; ++j) {
        fill(256, (float)j);
        au_ring_write_stereo(&ring, stereo, 256, 1.0f);
        assert(au_ring_read_mono(&ring, mono, 256, 1.0f) == 256);
        for (size_t i = 0; i < 256; ++i) assert(mono[i] == (float)j + 1.0f);
    }
    fill(AU_RING_MAX_QUEUED, 8.0f);
    for (int j = 0; j < 100; ++j) {
        au_ring_write_stereo(&ring, stereo, AU_RING_MAX_QUEUED, 1.0f);
        assert(au_ring_queued(&ring) <= AU_RING_MAX_QUEUED);
    }
    au_ring_discard(&ring);
    assert(au_ring_read_mono(&ring, mono, 64, 1.0f) == 0);
}
static void *producer(void *unused) {
    (void)unused;
    float block[256];
    for (unsigned i = 1; i <= 2048000; i += 128) {
        for (unsigned j = 0; j < 128; ++j) block[2 * j] = block[2 * j + 1] = (float)(i + j);
        au_ring_write_stereo(&ring, block, 128, 1.0f);
    }
    atomic_store(&done, 1);
    return NULL;
}
static void test_concurrent(void) {
    au_ring_init(&ring);
    atomic_store(&done, 0);
    pthread_t thread;
    assert(pthread_create(&thread, NULL, producer, NULL) == 0);
    float last = 0.0f;
    do {
        size_t count = au_ring_read_mono(&ring, mono, 127, 1.0f);
        for (size_t i = 0; i < count; ++i) {
            if (mono[i] == 0.0f) continue; /* Safely detected concurrent overwrite. */
            assert(mono[i] > last && mono[i] <= 2048000.0f);
            last = mono[i];
        }
        if (!count) sched_yield();
    } while (!atomic_load(&done) || au_ring_queued(&ring));
    assert(pthread_join(thread, NULL) == 0);
    assert(last > 0.0f);
}
int main(void) {
    test_basics();
    test_overflow_and_wrap();
    test_concurrent();
    puts("test_ring: passed (mix, gain, mute, underrun, overflow, wrap, restart, concurrency)");
    return 0;
}
