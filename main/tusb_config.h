/*
 * TinyUSB compile-time configuration for CallStick (ESP32-S3 / M5Stack StickS3)
 *
 * Key cross-platform design:
 *   - UAC 2.0 Synchronous full-duplex Headset (16 kHz / 16-bit mono)
 *   - Explicit Feedback EP DISABLED (eliminates Windows 16.16 vs macOS/iOS 10.14 split)
 *   - USB HID Telephony (Usage Page 0x0B: Hook Switch + Phone Mute)
 *   - Total endpoints used: EP0 + 0x01 (SPK OUT) + 0x82 (MIC IN) + 0x83 (HID IN) = 4 <= 6
 */

#pragma once

#ifdef __cplusplus
extern "C" {
#endif

#include "sdkconfig.h"
#include "uac_config.h"

/* ---- Root port & OS ---- */
#define CFG_TUSB_RHPORT0_MODE   (OPT_MODE_DEVICE | OPT_MODE_FULL_SPEED)
#define CONFIG_USB_HS           0

#ifndef CFG_TUSB_MCU
#error CFG_TUSB_MCU must be defined
#endif

#ifndef CFG_TUSB_OS
#define CFG_TUSB_OS             OPT_OS_FREERTOS
#endif

#ifndef ESP_PLATFORM
#define ESP_PLATFORM            1
#endif

#ifndef CFG_TUSB_DEBUG
#define CFG_TUSB_DEBUG          0
#endif

#define CFG_TUSB_OS_INC_PATH    freertos/
#define CFG_TUD_ENABLED         1
#define CFG_TUSB_MEM_SECTION
#define CFG_TUSB_MEM_ALIGN      __attribute__ ((aligned(4)))
#define CFG_TUD_ENDPOINT0_SIZE  64

/* ---- Interface numbering (AS_PART=y owned by project) ---- */
enum {
    ITF_NUM_AUDIO_CONTROL = 0,
    ITF_NUM_AUDIO_STREAMING_SPK,
    ITF_NUM_AUDIO_STREAMING_MIC,
    ITF_NUM_HID_TELEPHONY,
    ITF_NUM_TOTAL
};

/* ---- UAC 2.0 Synchronous descriptor length (no Explicit Feedback EP) ---- */
/* Matches uac_descriptors.h entity topology except SPK Alt1 drops the 7-byte FB EP */
#define CALLSTICK_CS_AC_TOTAL_LEN ( \
    8 /* TUD_AUDIO_DESC_CLK_SRC_LEN (USB Audio 2.0 Table 4-6) */ + \
    (6 + (SPEAK_CHANNEL_NUM + 1) * 4) /* SPK Feature Unit */ + \
    17 /* SPK Input Terminal */ + \
    12 /* SPK Output Terminal */ + \
    17 /* MIC Input Terminal */ + \
    12 /* MIC Output Terminal */ + \
    (6 + (MIC_CHANNEL_NUM + 1) * 4) /* MIC Feature Unit */)

#define CALLSTICK_UAC_DESC_LEN ( \
    8  /* IAD */ + \
    9  /* STD AC */ + \
    9  /* CS AC */ + \
    CALLSTICK_CS_AC_TOTAL_LEN + \
    9  /* SPK Alt0 */ + \
    9 + 16 + 6 + 7 + 8 /* SPK Alt1 (no FB EP) */ + \
    9  /* MIC Alt0 */ + \
    9 + 16 + 6 + 7 + 8 /* MIC Alt1 */)

/* ---- Audio class configuration ---- */
#define CFG_TUD_AUDIO                                   1
/* Keep feedback type definitions compiled for usb_device_uac.c; our descriptors use
 * Synchronous endpoints with NO Explicit Feedback EP, so no FB endpoint is opened. */
#define CFG_TUD_AUDIO_ENABLE_FEEDBACK_EP                1
#define CFG_TUD_AUDIO_FUNC_1_DESC_LEN                   CALLSTICK_UAC_DESC_LEN
#define CFG_TUD_AUDIO_FUNC_1_N_FORMATS                  1
#define CFG_TUD_AUDIO_FUNC_1_MAX_SAMPLE_RATE            DEFAULT_SAMPLE_RATE
#define CFG_TUD_AUDIO_FUNC_1_N_CHANNELS_TX              MIC_CHANNEL_NUM
#define CFG_TUD_AUDIO_FUNC_1_N_CHANNELS_RX              SPEAK_CHANNEL_NUM

#define CFG_TUD_AUDIO_FUNC_1_FORMAT_1_N_BYTES_PER_SAMPLE_TX  CONFIG_UAC_BYTES_PER_SAMPLE
#define CFG_TUD_AUDIO_FUNC_1_FORMAT_1_RESOLUTION_TX          CONFIG_UAC_BIT_RESOLUTION
#define CFG_TUD_AUDIO_FUNC_1_FORMAT_1_N_BYTES_PER_SAMPLE_RX  CONFIG_UAC_BYTES_PER_SAMPLE
#define CFG_TUD_AUDIO_FUNC_1_FORMAT_1_RESOLUTION_RX          CONFIG_UAC_BIT_RESOLUTION

#define CFG_TUD_AUDIO_FUNC_1_FORMAT_1_FRAME_SZ_TX       (CFG_TUD_AUDIO_FUNC_1_FORMAT_1_N_BYTES_PER_SAMPLE_TX * CFG_TUD_AUDIO_FUNC_1_N_CHANNELS_TX)
#define CFG_TUD_AUDIO_FUNC_1_FORMAT_1_FRAME_SZ_RX       (CFG_TUD_AUDIO_FUNC_1_FORMAT_1_N_BYTES_PER_SAMPLE_RX * CFG_TUD_AUDIO_FUNC_1_N_CHANNELS_RX)

#define CFG_TUD_AUDIO_ENABLE_EP_IN                      1
#define CFG_TUD_AUDIO_FUNC_1_FORMAT_1_EP_SZ_IN          ((CFG_TUD_AUDIO_FUNC_1_MAX_SAMPLE_RATE / 1000 * CFG_TUD_AUDIO_FUNC_1_FORMAT_1_FRAME_SZ_TX) + CFG_TUD_AUDIO_FUNC_1_FORMAT_1_FRAME_SZ_TX)
#if (2 * MIC_INTERVAL_MS + 2) > 4
#define UAC_MIC_FIFO_PACKETS                            (2 * MIC_INTERVAL_MS + 2)
#else
#define UAC_MIC_FIFO_PACKETS                            4
#endif
#define CFG_TUD_AUDIO_FUNC_1_EP_IN_SW_BUF_SZ            (CFG_TUD_AUDIO_FUNC_1_FORMAT_1_EP_SZ_IN * UAC_MIC_FIFO_PACKETS)
#define CFG_TUD_AUDIO_FUNC_1_EP_IN_SZ_MAX               CFG_TUD_AUDIO_FUNC_1_FORMAT_1_EP_SZ_IN

#define CFG_TUD_AUDIO_ENABLE_EP_OUT                     1
#define CFG_TUD_AUDIO_FUNC_1_FORMAT_1_EP_SZ_OUT         ((CFG_TUD_AUDIO_FUNC_1_MAX_SAMPLE_RATE / 1000 * CFG_TUD_AUDIO_FUNC_1_FORMAT_1_FRAME_SZ_RX) + CFG_TUD_AUDIO_FUNC_1_FORMAT_1_FRAME_SZ_RX)
#define CFG_TUD_AUDIO_FUNC_1_EP_OUT_SW_BUF_SZ           (CFG_TUD_AUDIO_FUNC_1_FORMAT_1_EP_SZ_OUT * (SPK_INTERVAL_MS + 1))
#define CFG_TUD_AUDIO_FUNC_1_EP_OUT_SZ_MAX              CFG_TUD_AUDIO_FUNC_1_FORMAT_1_EP_SZ_OUT

#define CFG_TUD_AUDIO_FUNC_1_N_AS_INT                   2
#define CFG_TUD_AUDIO_FUNC_1_CTRL_BUF_SZ                64

/* ---- HID Telephony class configuration ---- */
#define CFG_TUD_HID                                     1
#define CFG_TUD_HID_EP_BUFSIZE                          16

#ifdef __cplusplus
}
#endif
