/* SPDX-License-Identifier: MIT
 * Copyright (c) 2026 audio-use contributors
 */
#ifndef AUDIOUSE_RING_BUFFER_H
#define AUDIOUSE_RING_BUFFER_H

#include <stdatomic.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>

#define AU_RING_CAPACITY 65536u
#define AU_RING_MAX_QUEUED 4800u
#define AU_RING_CATCHUP 960u

_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2, "64-bit atomics must be lock-free");
_Static_assert(sizeof(float) == sizeof(uint32_t), "float32 required");
_Static_assert((AU_RING_CAPACITY & (AU_RING_CAPACITY - 1)) == 0, "power of two required");

/* One HAL WriteMix producer and one HAL ReadInput consumer, irrespective of
 * client count: HAL mixes output and fans input out to clients. Slots contain
 * a float32 plus a sequence tag in one atomic word. Overwrite never races a
 * non-atomic sample read, even if the consumer is descheduled for a full wrap.
 * Only the newest 100ms are readable; older physical slots are inaccessible.
 * No retries, allocation, locks, or system calls on either audio path.
 */
typedef struct {
    _Atomic unsigned long long slots[AU_RING_CAPACITY];
    _Atomic unsigned long long written;
    _Atomic unsigned long long read;
} AURing;

static inline void au_ring_init(AURing *ring) {
    for (size_t i = 0; i < AU_RING_CAPACITY; ++i)
        atomic_init(&ring->slots[i], 0);
    atomic_init(&ring->written, 0);
    atomic_init(&ring->read, 0);
}

/* Call only while the mic consumer is stopped. The producer may keep running. */
static inline void au_ring_discard(AURing *ring) {
    atomic_store_explicit(&ring->read,
        atomic_load_explicit(&ring->written, memory_order_acquire), memory_order_release);
}

static inline size_t au_ring_queued(const AURing *ring) {
    uint64_t read = atomic_load_explicit(&ring->read, memory_order_acquire);
    uint64_t written = atomic_load_explicit(&ring->written, memory_order_acquire);
    uint64_t count = written >= read ? written - read : 0;
    return count > AU_RING_MAX_QUEUED ? AU_RING_MAX_QUEUED : (size_t)count;
}

static inline void au_ring_write_stereo(AURing *ring, const float *stereo,
                                       size_t frames, float gain) {
    uint64_t start = atomic_load_explicit(&ring->written, memory_order_relaxed);
    size_t skip = frames > AU_RING_MAX_QUEUED ? frames - AU_RING_MAX_QUEUED : 0;
    for (size_t i = skip; i < frames; ++i) {
        float sample = gain == 0.0f ? 0.0f :
            (stereo[2 * i] * 0.5f + stereo[2 * i + 1] * 0.5f) * gain;
        uint32_t bits;
        memcpy(&bits, &sample, sizeof(bits));
        uint64_t position = start + i;
        unsigned long long tagged = ((uint64_t)(uint32_t)position << 32) | bits;
        atomic_store_explicit(&ring->slots[position & (AU_RING_CAPACITY - 1)],
                              tagged, memory_order_release);
    }
    atomic_store_explicit(&ring->written, start + frames, memory_order_release);
}

static inline size_t au_ring_read_mono(AURing *ring, float *mono,
                                      size_t frames, float gain) {
    uint64_t read = atomic_load_explicit(&ring->read, memory_order_relaxed);
    uint64_t written = atomic_load_explicit(&ring->written, memory_order_acquire);
    if (written - read > AU_RING_MAX_QUEUED)
        read = written - AU_RING_CATCHUP;
    size_t available = (size_t)(written - read);
    size_t count = available < frames ? available : frames;
    for (size_t i = 0; i < count; ++i) {
        uint64_t position = read + i;
        uint64_t tagged = atomic_load_explicit(
            &ring->slots[position & (AU_RING_CAPACITY - 1)], memory_order_acquire);
        uint32_t bits = (uint32_t)tagged;
        float sample;
        memcpy(&sample, &bits, sizeof(sample));
        mono[i] = (uint32_t)(tagged >> 32) == (uint32_t)position && gain != 0.0f
            ? sample * gain : 0.0f;
    }
    for (size_t i = count; i < frames; ++i)
        mono[i] = 0.0f;
    atomic_store_explicit(&ring->read, read + count, memory_order_release);
    return count;
}

#endif
