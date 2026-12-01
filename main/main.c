/*
 * Audio Use USB-C Headset Firmware (M5Stack StickS3 / ESP32-S3)
 *
 * Modes (Kconfig):
 *   - BRIDGE     : USB-C UAC 2.0 Synchronous Headset <-> Wi-Fi WebSocket <-> AI Gateway
 *                  + USB HID Telephony Hook Switch / Mute control + SoftAP/NVS portal
 *   - LOOPBACK   : Offline 400ms digital loopback for 4-platform USB verification
 *   - TONE_440HZ : Offline 440Hz pulsed tone + downlink RMS monitor
 *
 * Supports UAC_SAMPLE_RATE = 16000 (native) or 48000 (3:1 integer decimation / linear
 * interpolation to internal 16 kHz PCM16 pipeline for iOS VoIP / WeChat compatibility).
 */

#include <inttypes.h>
#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "esp_err.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "hid_telephony.h"
#include "sdkconfig.h"
#include "tusb.h"
#include "udp_audio.h"
#include "usb_device_uac.h"
#include "wifi_ws_bridge.h"

static const char *TAG = "audiouse";

#define UAC_SAMPLE_RATE       CONFIG_UAC_SAMPLE_RATE
#define INTERNAL_SAMPLE_RATE  16000U
#define BYTES_PER_SAMPLE      2U
#define BYTES_PER_MS          ((INTERNAL_SAMPLE_RATE / 1000U) * BYTES_PER_SAMPLE) /* 32 B/ms */
#define WS_CHUNK_BYTES        (20U * BYTES_PER_MS) /* 20ms = 640 bytes atomic UDP packet (648B < MTU) */

_Static_assert(UAC_SAMPLE_RATE == 16000 || UAC_SAMPLE_RATE == 48000,
               "CONFIG_UAC_SAMPLE_RATE must be 16000 or 48000");

#define UAC_RATE_RATIO        (UAC_SAMPLE_RATE / INTERNAL_SAMPLE_RATE)

/* 256 KB power-of-two playback jitter buffer (~8.192 s at 16 kHz / 16-bit mono in PSRAM) */
#define PLAY_RING_SIZE        (256U * 1024U)
#define PLAY_RING_MASK        (PLAY_RING_SIZE - 1U)

/* 32 KB power-of-two uplink capture buffer (~1.024 s) for decoupling UAC from Wi-Fi TX */
#define CAP_RING_SIZE         (32U * 1024U)
#define CAP_RING_MASK         (CAP_RING_SIZE - 1U)

/* Require 6 consecutive empty callbacks (~60ms) before re-priming to avoid stutter on jitter */
#define UNDERRUN_REPRIME_STREAK 6U

#if CONFIG_POC_MODE_LOOPBACK
#define PREBUF_BYTES          ((uint32_t)CONFIG_POC_LOOPBACK_DELAY_MS * BYTES_PER_MS)
#elif CONFIG_POC_MODE_BRIDGE
#define PREBUF_BYTES          ((uint32_t)CONFIG_POC_BRIDGE_PREBUF_MS * BYTES_PER_MS)
#else
#define PREBUF_BYTES          0U
#endif

typedef struct {
    uint8_t *buf;
    uint32_t size;
    uint32_t mask;
    uint32_t head;
    uint32_t tail;
    uint32_t overruns;
} ring_t;

static EXT_RAM_BSS_ATTR uint8_t s_play_storage[PLAY_RING_SIZE];
static EXT_RAM_BSS_ATTR uint8_t s_cap_storage[CAP_RING_SIZE];
static ring_t s_play_ring = { .buf = s_play_storage, .size = PLAY_RING_SIZE, .mask = PLAY_RING_MASK };
static ring_t s_cap_ring  = { .buf = s_cap_storage,  .size = CAP_RING_SIZE,  .mask = CAP_RING_MASK  };

#if !CONFIG_POC_MODE_TONE_440HZ
static bool s_play_primed = false;
static uint32_t s_underrun_streak = 0;
#endif
static volatile bool s_usb_mounted = false;
static int64_t s_last_spk_us = 0;
static int64_t s_last_mic_us = 0;
static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;

#if UAC_RATE_RATIO == 3
static int32_t s_decim_sum = 0;
static uint8_t s_decim_cnt = 0;
static int16_t s_up_prev = 0;
static int16_t s_up_curr = 0;
static uint8_t s_up_phase = 0;
#endif

typedef struct {
    uint32_t spk_callbacks;
    uint32_t spk_bytes;
    uint32_t mic_callbacks;
    uint32_t mic_bytes;
    uint32_t play_underruns;
    uint32_t ws_tx_frames;
    uint32_t ws_rx_frames;
    uint32_t flushes;
    uint32_t spk_mute;
    uint32_t spk_volume;
    int64_t  spk_sq_sum;
    uint32_t spk_samples;
    int32_t  spk_peak;
} stats_t;

static stats_t s_stats;

/* ---- TinyUSB lifecycle callbacks (required when CONFIG_USB_DEVICE_UAC_AS_PART=y) ---- */
void tud_mount_cb(void)
{
    s_usb_mounted = true;
    ESP_LOGI(TAG, "USB mounted (%uHz Synchronous UAC + HID Telephony)", (unsigned)UAC_SAMPLE_RATE);
}

void tud_umount_cb(void)
{
    s_usb_mounted = false;
    ESP_LOGI(TAG, "USB unmounted");
}

void tud_suspend_cb(bool remote_wakeup_en)
{
    (void)remote_wakeup_en;
    s_usb_mounted = false;
    ESP_LOGI(TAG, "USB suspended");
}

void tud_resume_cb(void)
{
    s_usb_mounted = true;
    ESP_LOGI(TAG, "USB resumed");
}

/* ---- Lock-held ring buffer helpers ---- */
static inline uint32_t ring_used(const ring_t *r)
{
    return r->head - r->tail;
}

__attribute__((unused)) static void ring_clear(ring_t *r)
{
    r->tail = r->head;
}

__attribute__((unused)) static void ring_write(ring_t *r, const uint8_t *data, size_t len)
{
    /* Enforce 16-bit PCM sample alignment (always even byte count) */
    len &= ~(size_t)1U;
    if (len == 0) {
        return;
    }
    if (len >= r->size) {
        data += (len - r->size);
        len = r->size;
        r->tail = r->head;
        r->overruns++;
    } else {
        uint32_t free_sp = r->size - ring_used(r);
        if (len > free_sp) {
            uint32_t drop = ((uint32_t)(len - free_sp) + 1U) & ~1U;
            r->tail += drop;
            r->overruns++;
        }
    }
    uint32_t pos = r->head & r->mask;
    size_t first = r->size - pos;
    if (first > len) {
        first = len;
    }
    memcpy(&r->buf[pos], data, first);
    if (len > first) {
        memcpy(&r->buf[0], data + first, len - first);
    }
    r->head += (uint32_t)len;
}

__attribute__((unused)) static size_t ring_read(ring_t *r, uint8_t *dst, size_t len)
{
    uint32_t used = ring_used(r);
    if (used == 0) {
        return 0;
    }
    size_t n = (used < len) ? used : len;
    uint32_t pos = r->tail & r->mask;
    size_t first = r->size - pos;
    if (first > n) {
        first = n;
    }
    memcpy(dst, &r->buf[pos], first);
    if (n > first) {
        memcpy(dst + first, &r->buf[0], n - first);
    }
    r->tail += (uint32_t)n;
    return n;
}

#if CONFIG_POC_MODE_TONE_440HZ
static void fill_pulsed_tone(uint8_t *buf, size_t len)
{
    static uint32_t sample_idx = 0;
    static const float TWO_PI = 6.28318530718f;
    static const float TONE_HZ = 440.0f;
    static const float AMPLITUDE = 8000.0f;
    const uint32_t cycle = UAC_SAMPLE_RATE;
    const uint32_t on_len = (UAC_SAMPLE_RATE * 4U) / 10U;

    int16_t *pcm = (int16_t *)buf;
    size_t count = len / BYTES_PER_SAMPLE;
    for (size_t i = 0; i < count; i++) {
        uint32_t ph = sample_idx % cycle;
        pcm[i] = (ph < on_len)
                     ? (int16_t)(sinf(TWO_PI * TONE_HZ * (float)ph / (float)UAC_SAMPLE_RATE) * AMPLITUDE)
                     : 0;
        sample_idx++;
    }
}
#endif

/* ---- UAC callbacks ---- */
/* Host -> ESP32 (Caller / Meeting audio arriving from Phone/PC Speaker endpoint) */
static esp_err_t uac_output_cb(uint8_t *buf, size_t len, void *cb_ctx)
{
    (void)cb_ctx;
    int64_t sq_sum = 0;
    int32_t peak = 0;
    size_t samples = len / BYTES_PER_SAMPLE;
    const int16_t *pcm = (const int16_t *)buf;

#if UAC_RATE_RATIO == 3
    int16_t decimated[512];
    size_t out_n = 0;
#endif

    for (size_t i = 0; i < samples; i++) {
        int32_t v = pcm[i];
        int32_t av = (v < 0) ? -v : v;
        if (av > peak) {
            peak = av;
        }
        sq_sum += (int64_t)v * (int64_t)v;

#if UAC_RATE_RATIO == 3
        s_decim_sum += v;
        if (++s_decim_cnt == 3) {
            if (out_n < (sizeof(decimated) / sizeof(decimated[0]))) {
                decimated[out_n++] = (int16_t)(s_decim_sum / 3);
            }
            s_decim_sum = 0;
            s_decim_cnt = 0;
        }
#endif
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
#if UAC_RATE_RATIO == 3
    ring_write(&s_play_ring, (const uint8_t *)decimated, out_n * BYTES_PER_SAMPLE);
#else
    ring_write(&s_play_ring, buf, len);
#endif
#elif CONFIG_POC_MODE_BRIDGE
#if UAC_RATE_RATIO == 3
    ring_write(&s_cap_ring, (const uint8_t *)decimated, out_n * BYTES_PER_SAMPLE);
#else
    ring_write(&s_cap_ring, buf, len);
#endif
#endif
    portEXIT_CRITICAL(&s_lock);
    return ESP_OK;
}

/* Read internal 16kHz playback samples with hysteresis against brief jitter underruns */
#if !CONFIG_POC_MODE_TONE_440HZ
static void read_play_16k_locked(uint8_t *dst, size_t need_bytes)
{
    uint32_t used = ring_used(&s_play_ring);
    if (!s_play_primed) {
        if (used >= PREBUF_BYTES && used >= need_bytes) {
            s_play_primed = true;
            s_underrun_streak = 0;
        }
    }
    if (s_play_primed) {
        size_t got = ring_read(&s_play_ring, dst, need_bytes);
        if (got < need_bytes) {
            memset(dst + got, 0, need_bytes - got);
            s_stats.play_underruns++;
            if (got == 0) {
                s_underrun_streak++;
                if (s_underrun_streak >= UNDERRUN_REPRIME_STREAK) {
                    s_play_primed = false;
                    s_underrun_streak = 0;
                }
            } else {
                s_underrun_streak = 0;
            }
        } else {
            s_underrun_streak = 0;
        }
    } else {
        memset(dst, 0, need_bytes);
    }
}
#endif

/* ESP32 -> Host (AI voice sent into Phone/PC Mic endpoint) */
static esp_err_t uac_input_cb(uint8_t *buf, size_t len, size_t *bytes_read, void *cb_ctx)
{
    (void)cb_ctx;
    int64_t now_us = esp_timer_get_time();

#if CONFIG_POC_MODE_TONE_440HZ
    fill_pulsed_tone(buf, len);
    portENTER_CRITICAL(&s_lock);
    s_stats.mic_callbacks++;
    s_stats.mic_bytes += (uint32_t)len;
    s_last_mic_us = now_us;
    portEXIT_CRITICAL(&s_lock);
#elif UAC_RATE_RATIO == 3
    size_t out_samples = len / BYTES_PER_SAMPLE;
    /* Exact count of 16kHz samples needed for phase-continuous 3x interpolation */
    size_t rem = (s_up_phase == 0) ? 0U : (3U - s_up_phase);
    size_t need_16k = (out_samples > rem) ? ((out_samples - rem + 2U) / 3U) : 0U;
    int16_t src16[512];
    if (need_16k > (sizeof(src16) / sizeof(src16[0]))) {
        need_16k = sizeof(src16) / sizeof(src16[0]);
    }

    portENTER_CRITICAL(&s_lock);
    s_last_mic_us = now_us;
    if (need_16k > 0) {
        read_play_16k_locked((uint8_t *)src16, need_16k * BYTES_PER_SAMPLE);
    }
    s_stats.mic_callbacks++;
    s_stats.mic_bytes += (uint32_t)len;
    portEXIT_CRITICAL(&s_lock);

    int16_t *dst48 = (int16_t *)buf;
    size_t src_idx = 0;
    for (size_t i = 0; i < out_samples; i++) {
        if (s_up_phase == 0) {
            s_up_prev = s_up_curr;
            s_up_curr = (src_idx < need_16k) ? src16[src_idx++] : 0;
            dst48[i] = (int16_t)((2 * (int32_t)s_up_prev + (int32_t)s_up_curr) / 3);
            s_up_phase = 1;
        } else if (s_up_phase == 1) {
            dst48[i] = (int16_t)(((int32_t)s_up_prev + 2 * (int32_t)s_up_curr) / 3);
            s_up_phase = 2;
        } else {
            dst48[i] = s_up_curr;
            s_up_phase = 0;
        }
    }
#else
    portENTER_CRITICAL(&s_lock);
    s_last_mic_us = now_us;
    read_play_16k_locked(buf, len);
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
}

static void uac_set_volume_cb(uint32_t volume, void *cb_ctx)
{
    (void)cb_ctx;
    portENTER_CRITICAL(&s_lock);
    s_stats.spk_volume = volume;
    portEXIT_CRITICAL(&s_lock);
}

#if CONFIG_POC_MODE_BRIDGE
/* ---- Bridge callbacks (Gateway -> ESP32) ---- */
static void on_gateway_ai_audio(const uint8_t *pcm, size_t len)
{
    portENTER_CRITICAL(&s_lock);
    ring_write(&s_play_ring, pcm, len);
    s_stats.ws_rx_frames++;
    portEXIT_CRITICAL(&s_lock);
}

static void on_gateway_flush(void)
{
    portENTER_CRITICAL(&s_lock);
    ring_clear(&s_play_ring);
    s_play_primed = false;
    s_underrun_streak = 0;
#if UAC_RATE_RATIO == 3
    s_up_prev = 0;
    s_up_curr = 0;
    s_up_phase = 0;
#endif
    s_stats.flushes++;
    portEXIT_CRITICAL(&s_lock);
    ESP_LOGI(TAG, "Barge-in flush: playback queue cleared");
}

typedef enum {
    HOOK_CMD_NONE = 0,
    HOOK_CMD_ANSWER,
    HOOK_CMD_HANGUP,
    HOOK_CMD_CENTER,
    HOOK_CMD_DROP,
    HOOK_CMD_PULSE,
    HOOK_CMD_MUTE,
} hook_cmd_t;

typedef struct {
    bool pending;
    bool usb_mounted;
    bool spk_active;
    bool mic_active;
    uint32_t rms;
    uint32_t underruns;
} status_msg_t;

static volatile hook_cmd_t s_pending_hook = HOOK_CMD_NONE;
static status_msg_t s_pending_status;

static void on_gateway_hook_cmd(const char *action)
{
    /* Never block esp_websocket_client_task with vTaskDelay; dispatch asynchronously */
    hook_cmd_t cmd = HOOK_CMD_NONE;
    if (strcmp(action, "answer") == 0) {
        cmd = HOOK_CMD_ANSWER;
    } else if (strcmp(action, "hangup") == 0) {
        cmd = HOOK_CMD_HANGUP;
    } else if (strcmp(action, "center") == 0) {
        cmd = HOOK_CMD_CENTER;
    } else if (strcmp(action, "drop") == 0) {
        cmd = HOOK_CMD_DROP;
    } else if (strcmp(action, "pulse") == 0) {
        cmd = HOOK_CMD_PULSE;
    } else if (strcmp(action, "mute") == 0) {
        cmd = HOOK_CMD_MUTE;
    }
    if (cmd != HOOK_CMD_NONE) {
        s_pending_hook = cmd;
    }
}

static void execute_pending_hook(void)
{
    hook_cmd_t cmd = s_pending_hook;
    if (cmd == HOOK_CMD_NONE) {
        return;
    }
    s_pending_hook = HOOK_CMD_NONE;
    switch (cmd) {
    case HOOK_CMD_ANSWER:
    case HOOK_CMD_CENTER:
        hid_telephony_center_click();
        break;
    case HOOK_CMD_HANGUP:
        hid_telephony_hangup();
        break;
    case HOOK_CMD_DROP:
        hid_telephony_drop();
        break;
    case HOOK_CMD_PULSE:
        hid_telephony_pulse_hook();
        break;
    case HOOK_CMD_MUTE:
        hid_telephony_toggle_mute();
        break;
    default:
        break;
    }
}

static void on_wifi_ready_start_udp(const char *gateway_host, uint16_t udp_port)
{
    udp_audio_callbacks_t ucbs = {
        .on_ai_audio = on_gateway_ai_audio,
        .on_flush = on_gateway_flush,
    };
    udp_audio_start(gateway_host, udp_port, &ucbs);
}

/* Single network TX task: sends 20ms PCM16 via connectionless UDP (zero TCP stalls)
 * and sends 2-second JSON status via WebSocket control channel. */
static void ws_tx_task(void *arg)
{
    (void)arg;
    static uint8_t frame[WS_CHUNK_BYTES];
    while (1) {
        bool did_work = false;

        /* 1. Send periodic status snapshot + UDP keepalive hello every 2s */
        status_msg_t st = { 0 };
        portENTER_CRITICAL(&s_lock);
        if (s_pending_status.pending) {
            st = s_pending_status;
            s_pending_status.pending = false;
        }
        portEXIT_CRITICAL(&s_lock);

        if (st.pending) {
            udp_audio_send_hello();
            wifi_ws_bridge_send_status(st.usb_mounted, st.spk_active, st.mic_active,
                                       st.rms, st.underruns, UAC_SAMPLE_RATE);
            did_work = true;
        }

        /* 2. Drain captured caller audio in atomic 20ms (640B) UDP datagrams */
        size_t got = 0;
        portENTER_CRITICAL(&s_lock);
        if (ring_used(&s_cap_ring) >= WS_CHUNK_BYTES) {
            got = ring_read(&s_cap_ring, frame, WS_CHUNK_BYTES);
        }
        portEXIT_CRITICAL(&s_lock);

        if (got == WS_CHUNK_BYTES) {
            if (udp_audio_send_uplink(frame, got)) {
                portENTER_CRITICAL(&s_lock);
                s_stats.ws_tx_frames++;
                portEXIT_CRITICAL(&s_lock);
            }
            did_work = true;
        }

        vTaskDelay(pdMS_TO_TICKS(did_work ? 2 : 5));
    }
}
#endif

static const char *mode_name(void)
{
#if CONFIG_POC_MODE_BRIDGE
    return "BRIDGE";
#elif CONFIG_POC_MODE_LOOPBACK
    return "LOOPBACK";
#else
    return "TONE_440HZ";
#endif
}

static void stats_task(void *arg)
{
    (void)arg;
    int64_t last_stats_ms = 0;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(50));
#if CONFIG_POC_MODE_BRIDGE
        execute_pending_hook();
#endif
        int64_t now_ms = esp_timer_get_time() / 1000LL;
        if (now_ms - last_stats_ms < CONFIG_POC_STATS_INTERVAL_MS) {
            continue;
        }
        last_stats_ms = now_ms;

        stats_t snap;
        uint32_t play_buf = 0, cap_buf = 0, play_ovf = 0, cap_ovf = 0;
        int64_t now_us = esp_timer_get_time();
        bool spk_active = false, mic_active = false;

        portENTER_CRITICAL(&s_lock);
        snap = s_stats;
        play_buf = ring_used(&s_play_ring);
        cap_buf = ring_used(&s_cap_ring);
        play_ovf = s_play_ring.overruns;
        cap_ovf = s_cap_ring.overruns;
        spk_active = (s_last_spk_us != 0 && (now_us - s_last_spk_us) < 1000000LL);
        mic_active = (s_last_mic_us != 0 && (now_us - s_last_mic_us) < 1000000LL);
        s_stats.spk_callbacks = 0;
        s_stats.spk_bytes = 0;
        s_stats.mic_callbacks = 0;
        s_stats.mic_bytes = 0;
        s_stats.spk_sq_sum = 0;
        s_stats.spk_samples = 0;
        s_stats.spk_peak = 0;
        portEXIT_CRITICAL(&s_lock);

        uint32_t rms = snap.spk_samples > 0
                           ? (uint32_t)sqrtf((float)snap.spk_sq_sum / (float)snap.spk_samples)
                           : 0;

        ESP_LOGI(TAG,
                 "mode=%s rate=%u usb=%d ws=%d | spk_B=%" PRIu32 " rms=%" PRIu32 " peak=%" PRId32
                 " | mic_B=%" PRIu32 " | play=%" PRIu32 "ms(ovf=%" PRIu32 ",udf=%" PRIu32 ")"
                 " cap=%" PRIu32 "ms(ovf=%" PRIu32 ") | tx=%" PRIu32 " rx=%" PRIu32 " flush=%" PRIu32,
                 mode_name(), (unsigned)UAC_SAMPLE_RATE, (int)s_usb_mounted, (int)wifi_ws_bridge_is_connected(),
                 snap.spk_bytes, rms, snap.spk_peak, snap.mic_bytes,
                 play_buf / BYTES_PER_MS, play_ovf, snap.play_underruns,
                 cap_buf / BYTES_PER_MS, cap_ovf,
                 snap.ws_tx_frames, snap.ws_rx_frames, snap.flushes);

#if CONFIG_POC_MODE_BRIDGE
        portENTER_CRITICAL(&s_lock);
        s_pending_status.pending = true;
        s_pending_status.usb_mounted = s_usb_mounted;
        s_pending_status.spk_active = spk_active;
        s_pending_status.mic_active = mic_active;
        s_pending_status.rms = rms;
        s_pending_status.underruns = snap.play_underruns;
        portEXIT_CRITICAL(&s_lock);
#endif
    }
}

void app_main(void)
{
    ESP_LOGI(TAG, "=== AudioUse USB-C Headset (StickS3 / ESP32-S3) ===");
    ESP_LOGI(TAG, "Mode=%s | %uHz 16-bit mono Synchronous UAC 2.0 (0x0402) + HID Telephony",
             mode_name(), (unsigned)UAC_SAMPLE_RATE);

    uac_device_config_t uac_cfg = {
        .skip_tinyusb_init = false,
        .output_cb = uac_output_cb,
        .input_cb = uac_input_cb,
        .set_mute_cb = uac_set_mute_cb,
        .set_volume_cb = uac_set_volume_cb,
        .cb_ctx = NULL,
        .spk_itf_num = ITF_NUM_AUDIO_STREAMING_SPK,
        .mic_itf_num = ITF_NUM_AUDIO_STREAMING_MIC,
    };

    ESP_ERROR_CHECK(uac_device_init(&uac_cfg));

#if CONFIG_POC_MODE_BRIDGE
    bridge_callbacks_t cbs = {
        .on_ai_audio = on_gateway_ai_audio,
        .on_flush = on_gateway_flush,
        .on_hook_cmd = on_gateway_hook_cmd,
        .on_wifi_ready = on_wifi_ready_start_udp,
    };
    ESP_ERROR_CHECK(wifi_ws_bridge_start(&cbs));
    xTaskCreatePinnedToCore(ws_tx_task, "ws_tx", 4096, NULL, 4, NULL, 0);
#endif

    xTaskCreatePinnedToCore(stats_task, "stats", 3072, NULL, 2, NULL, 0);
}
