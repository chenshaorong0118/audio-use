/*
 * Route A - Stage 1 PoC: ESP32-S3 Pure USB-C UAC 2.0 Full-Duplex Headset
 *
 * Purpose:
 *   Validate iPhone / iOS USB-C UAC audio enumeration and bidirectional call
 *   audio routing (Voice Memos -> Phone -> FaceTime / WeChat -> Lock/Screen-off)
 *   before integrating Wi-Fi UDP audio transport and BLE HID.
 *
 * No external codec hardware is required; works on any ESP32-S3 board
 * (e.g., XIAO ESP32S3, M5Stack StickS3, ESP32-S3-DevKitC).
 */

#include <inttypes.h>
#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "esp_err.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "sdkconfig.h"
#include "usb_device_uac.h"

static const char *TAG = "uac_call_poc";

#define SAMPLE_RATE       CONFIG_UAC_SAMPLE_RATE
#define BYTES_PER_SAMPLE  2U
#define BYTES_PER_MS      ((SAMPLE_RATE / 1000U) * BYTES_PER_SAMPLE)

/* Power-of-two ring buffer (~1.024 s at 16 kHz / 16-bit mono) in internal BSS */
#define RING_SIZE         (32U * 1024U)
#define RING_MASK         (RING_SIZE - 1U)

#if CONFIG_POC_MODE_LOOPBACK
#define PREBUF_BYTES      ((uint32_t)CONFIG_POC_LOOPBACK_DELAY_MS * BYTES_PER_MS)
#else
#define PREBUF_BYTES      0U
#endif

static uint8_t s_ring[RING_SIZE];
static uint32_t s_ring_head = 0; /* write index */
static uint32_t s_ring_tail = 0; /* read index */
static bool s_loopback_primed = false;
static int64_t s_last_spk_us = 0;

typedef struct {
    uint32_t spk_callbacks;
    uint32_t spk_bytes;
    uint32_t mic_callbacks;
    uint32_t mic_bytes;
    uint32_t overruns;
    uint32_t underruns;
    uint32_t spk_mute;
    uint32_t spk_volume;
    int64_t  spk_sq_sum;
    uint32_t spk_samples;
    int32_t  spk_peak;
} poc_stats_t;

static poc_stats_t s_stats;
static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;

static inline uint32_t ring_used_locked(void)
{
    return s_ring_head - s_ring_tail;
}

static void ring_write_locked(const uint8_t *data, size_t len)
{
    if (len >= RING_SIZE) {
        data += (len - RING_SIZE);
        len = RING_SIZE;
        s_ring_tail = s_ring_head;
        s_stats.overruns++;
    } else {
        uint32_t free_space = RING_SIZE - ring_used_locked();
        if (len > free_space) {
            s_ring_tail += (uint32_t)(len - free_space);
            s_stats.overruns++;
        }
    }

    uint32_t pos = s_ring_head & RING_MASK;
    size_t first = RING_SIZE - pos;
    if (first > len) {
        first = len;
    }
    memcpy(&s_ring[pos], data, first);
    if (len > first) {
        memcpy(&s_ring[0], data + first, len - first);
    }
    s_ring_head += (uint32_t)len;
}

static size_t ring_read_locked(uint8_t *dst, size_t len)
{
    uint32_t used = ring_used_locked();
    if (!s_loopback_primed) {
        if (used < PREBUF_BYTES) {
            return 0;
        }
        s_loopback_primed = true;
    }

    if (used == 0) {
        s_loopback_primed = false;
        return 0;
    }

    size_t to_read = (used < len) ? used : len;
    uint32_t pos = s_ring_tail & RING_MASK;
    size_t first = RING_SIZE - pos;
    if (first > to_read) {
        first = to_read;
    }
    memcpy(dst, &s_ring[pos], first);
    if (to_read > first) {
        memcpy(dst + first, &s_ring[0], to_read - first);
    }
    s_ring_tail += (uint32_t)to_read;
    return to_read;
}

#if CONFIG_POC_MODE_TONE_440HZ
static void fill_pulsed_tone(uint8_t *buf, size_t len)
{
    static uint32_t sample_idx = 0;
    static const float TWO_PI = 6.28318530718f;
    static const float TONE_HZ = 440.0f;
    static const float AMPLITUDE = 8000.0f; /* ~-12 dBFS, clear without clipping */
    const uint32_t cycle_samples = SAMPLE_RATE;          /* 1000 ms */
    const uint32_t on_samples = (SAMPLE_RATE * 4U) / 10U; /* 400 ms on, 600 ms off */

    int16_t *pcm = (int16_t *)buf;
    size_t count = len / BYTES_PER_SAMPLE;
    for (size_t i = 0; i < count; i++) {
        uint32_t phase_in_cycle = sample_idx % cycle_samples;
        if (phase_in_cycle < on_samples) {
            float angle = TWO_PI * TONE_HZ * (float)phase_in_cycle / (float)SAMPLE_RATE;
            pcm[i] = (int16_t)(sinf(angle) * AMPLITUDE);
        } else {
            pcm[i] = 0;
        }
        sample_idx++;
    }
}
#endif

/* Downlink from iPhone (Host -> ESP32 Speaker endpoint) */
static esp_err_t uac_output_cb(uint8_t *buf, size_t len, void *cb_ctx)
{
    (void)cb_ctx;
    int64_t sq_sum = 0;
    int32_t peak = 0;
    size_t samples = len / BYTES_PER_SAMPLE;
    const int16_t *pcm = (const int16_t *)buf;

    for (size_t i = 0; i < samples; i++) {
        int32_t v = pcm[i];
        int32_t av = (v < 0) ? -v : v;
        if (av > peak) {
            peak = av;
        }
        sq_sum += (int64_t)v * (int64_t)v;
    }

    int64_t now_us = esp_timer_get_time();
    portENTER_CRITICAL(&s_lock);
    s_stats.spk_callbacks++;
    s_stats.spk_bytes += (uint32_t)len;
    s_stats.spk_sq_sum += sq_sum;
    s_stats.spk_samples += (uint32_t)samples;
    if (peak > s_stats.spk_peak) {
        s_stats.spk_peak = peak;
    }
    s_last_spk_us = now_us;
#if CONFIG_POC_MODE_LOOPBACK
    ring_write_locked(buf, len);
#endif
    portEXIT_CRITICAL(&s_lock);
    return ESP_OK;
}

/* Uplink to iPhone (ESP32 Mic endpoint -> Host) */
static esp_err_t uac_input_cb(uint8_t *buf, size_t len, size_t *bytes_read, void *cb_ctx)
{
    (void)cb_ctx;

#if CONFIG_POC_MODE_LOOPBACK
    int64_t now_us = esp_timer_get_time();
    size_t got = 0;
    portENTER_CRITICAL(&s_lock);
    /* Reset pre-buffer if speaker stream went idle for >250 ms */
    if (s_last_spk_us != 0 && (now_us - s_last_spk_us) > 250000LL && ring_used_locked() == 0) {
        s_loopback_primed = false;
    }
    got = ring_read_locked(buf, len);
    if (got < len) {
        memset(buf + got, 0, len - got);
        if (s_loopback_primed) {
            s_stats.underruns++;
        }
    }
    s_stats.mic_callbacks++;
    s_stats.mic_bytes += (uint32_t)len;
    portEXIT_CRITICAL(&s_lock);
#elif CONFIG_POC_MODE_TONE_440HZ
    fill_pulsed_tone(buf, len);
    portENTER_CRITICAL(&s_lock);
    s_stats.mic_callbacks++;
    s_stats.mic_bytes += (uint32_t)len;
    portEXIT_CRITICAL(&s_lock);
#else
    memset(buf, 0, len);
    portENTER_CRITICAL(&s_lock);
    s_stats.mic_callbacks++;
    s_stats.mic_bytes += (uint32_t)len;
    portEXIT_CRITICAL(&s_lock);
#endif

    *bytes_read = len;
    return ESP_OK;
}

static void uac_set_mute_cb(uint32_t mute, void *cb_ctx)
{
    (void)cb_ctx;
    portENTER_CRITICAL(&s_lock);
    s_stats.spk_mute = mute;
    portEXIT_CRITICAL(&s_lock);
    ESP_LOGI(TAG, "host set_mute=%" PRIu32, mute);
}

static void uac_set_volume_cb(uint32_t volume, void *cb_ctx)
{
    (void)cb_ctx;
    portENTER_CRITICAL(&s_lock);
    s_stats.spk_volume = volume;
    portEXIT_CRITICAL(&s_lock);
    ESP_LOGI(TAG, "host set_volume=%" PRIu32, volume);
}

static const char *mode_name(void)
{
#if CONFIG_POC_MODE_LOOPBACK
    return "LOOPBACK";
#elif CONFIG_POC_MODE_TONE_440HZ
    return "TONE_440HZ";
#else
    return "SILENCE_MONITOR";
#endif
}

static void stats_task(void *arg)
{
    (void)arg;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(CONFIG_POC_STATS_INTERVAL_MS));

        poc_stats_t snap;
        uint32_t buf_bytes = 0;
        bool primed = false;

        portENTER_CRITICAL(&s_lock);
        snap = s_stats;
        buf_bytes = ring_used_locked();
        primed = s_loopback_primed;
        s_stats.spk_callbacks = 0;
        s_stats.spk_bytes = 0;
        s_stats.mic_callbacks = 0;
        s_stats.mic_bytes = 0;
        s_stats.spk_sq_sum = 0;
        s_stats.spk_samples = 0;
        s_stats.spk_peak = 0;
        portEXIT_CRITICAL(&s_lock);

        uint32_t rms = 0;
        if (snap.spk_samples > 0) {
            rms = (uint32_t)sqrtf((float)snap.spk_sq_sum / (float)snap.spk_samples);
        }
        uint32_t buf_ms = buf_bytes / BYTES_PER_MS;

        ESP_LOGI(TAG,
                 "mode=%s spk_cb=%" PRIu32 " spk_B=%" PRIu32 " rms=%" PRIu32 " peak=%" PRId32
                 " | mic_cb=%" PRIu32 " mic_B=%" PRIu32
                 " | buf=%" PRIu32 "ms(primed=%d) ovf=%" PRIu32 " udf=%" PRIu32
                 " | mute=%" PRIu32 " vol=%" PRIu32,
                 mode_name(),
                 snap.spk_callbacks, snap.spk_bytes, rms, snap.spk_peak,
                 snap.mic_callbacks, snap.mic_bytes,
                 buf_ms, (int)primed, snap.overruns, snap.underruns,
                 snap.spk_mute, snap.spk_volume);
    }
}

void app_main(void)
{
    ESP_LOGI(TAG, "Starting ESP32-S3 UAC Headset PoC (Route A Stage 1)");
    ESP_LOGI(TAG, "Audio: %d Hz, 16-bit mono full-duplex, mode=%s, prebuf=%u ms",
             SAMPLE_RATE, mode_name(), (unsigned)(PREBUF_BYTES / BYTES_PER_MS));

    uac_device_config_t uac_cfg = {
        .skip_tinyusb_init = false,
        .output_cb = uac_output_cb,
        .input_cb = uac_input_cb,
        .set_mute_cb = uac_set_mute_cb,
        .set_volume_cb = uac_set_volume_cb,
        .cb_ctx = NULL,
    };

    ESP_ERROR_CHECK(uac_device_init(&uac_cfg));
    xTaskCreate(stats_task, "uac_stats", 3072, NULL, 2, NULL);
}
