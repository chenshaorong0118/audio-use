/*
 * CallStick USB Descriptors (ESP32-S3 / M5Stack StickS3)
 *
 * Composite USB 2.0 Full-Speed device:
 *   1. UAC 2.0 Full-Duplex Synchronous Headset (16 kHz / 16-bit mono, Terminal 0x0402)
 *      - No Explicit Feedback EP => unified compatibility across Windows, macOS, iOS, Android
 *   2. HID Telephony (Usage Page 0x0B: Hook Switch 0x20 + Phone Mute 0x2F)
 */

#include <string.h>
#include "sdkconfig.h"
#include "tusb.h"
#include "uac_descriptors.h"

#define CALLSTICK_VID           0x303A
#define CALLSTICK_PID           0x8421
#define CALLSTICK_MANUFACTURER  "AudioUse"
#define CALLSTICK_PRODUCT       "AudioUse Headset"
#define CALLSTICK_SERIAL        "AU-S3-0001"

/* USB-IF Bi-directional Headset Terminal Type (TN3190 / USB Audio Term Types 2.0) */
#define TERM_TYPE_HEADSET       0x0402

/* Endpoints (total 4 physical EPs including EP0; ESP32-S3 limit = 6) */
#define EPNUM_AUDIO_OUT         0x01
#define EPNUM_AUDIO_IN          0x82
#define EPNUM_HID_IN            0x83

/* ---- Device Descriptor ---- */
tusb_desc_device_t const desc_device = {
    .bLength            = sizeof(tusb_desc_device_t),
    .bDescriptorType    = TUSB_DESC_DEVICE,
    .bcdUSB             = 0x0200,
    .bDeviceClass       = TUSB_CLASS_MISC,
    .bDeviceSubClass    = MISC_SUBCLASS_COMMON,
    .bDeviceProtocol    = MISC_PROTOCOL_IAD,
    .bMaxPacketSize0    = CFG_TUD_ENDPOINT0_SIZE,
    .idVendor           = CALLSTICK_VID,
    .idProduct          = CALLSTICK_PID,
    .bcdDevice          = 0x0100,
    .iManufacturer      = 0x01,
    .iProduct           = 0x02,
    .iSerialNumber      = 0x03,
    .bNumConfigurations = 0x01,
};

uint8_t const *tud_descriptor_device_cb(void)
{
    return (uint8_t const *)&desc_device;
}

/* ---- HID Report Descriptor: Telephony Headset (ID 1) + Consumer Control (ID 2, iOS EarPods center button) ---- */
uint8_t const desc_hid_report[] = {
    /* Collection 1: Telephony Headset (Hook Switch 0x20, Phone Mute 0x2F, Drop 0x26) */
    0x05, 0x0B,        /* Usage Page (Telephony) */
    0x09, 0x05,        /* Usage (Headset) */
    0xA1, 0x01,        /* Collection (Application) */
    0x85, 0x01,        /*   Report ID (1) */
    0x15, 0x00,        /*   Logical Minimum (0) */
    0x25, 0x01,        /*   Logical Maximum (1) */
    0x75, 0x01,        /*   Report Size (1) */
    0x95, 0x01,        /*   Report Count (1) */
    0x09, 0x20,        /*   Usage (Hook Switch) - bit 0 (Abs) */
    0x81, 0x02,        /*   Input (Data, Var, Abs) */
    0x09, 0x2F,        /*   Usage (Phone Mute)  - bit 1 (Rel) */
    0x81, 0x06,        /*   Input (Data, Var, Rel) */
    0x09, 0x26,        /*   Usage (Drop)        - bit 2 (Rel) */
    0x81, 0x06,        /*   Input (Data, Var, Rel) */
    0x95, 0x05,        /*   Report Count (5) - padding */
    0x81, 0x03,        /*   Input (Const, Var, Abs) */
    0xC0,              /* End Collection */

    /* Collection 2: Consumer Control (Play/Pause 0xCD = Apple USB-C EarPods center button for iOS answer/hangup) */
    0x05, 0x0C,        /* Usage Page (Consumer) */
    0x09, 0x01,        /* Usage (Consumer Control) */
    0xA1, 0x01,        /* Collection (Application) */
    0x85, 0x02,        /*   Report ID (2) */
    0x15, 0x00,        /*   Logical Minimum (0) */
    0x25, 0x01,        /*   Logical Maximum (1) */
    0x75, 0x01,        /*   Report Size (1) */
    0x95, 0x01,        /*   Report Count (1) */
    0x09, 0xCD,        /*   Usage (Play/Pause)  - bit 0 */
    0x81, 0x02,        /*   Input (Data, Var, Abs) */
    0x95, 0x07,        /*   Report Count (7) - padding */
    0x81, 0x03,        /*   Input (Const, Var, Abs) */
    0xC0               /* End Collection */
};

uint8_t const *tud_hid_descriptor_report_cb(uint8_t instance)
{
    (void)instance;
    return desc_hid_report;
}

uint16_t tud_hid_get_report_cb(uint8_t instance, uint8_t report_id,
                               hid_report_type_t report_type,
                               uint8_t *buffer, uint16_t reqlen)
{
    (void)instance;
    (void)report_id;
    (void)report_type;
    (void)buffer;
    (void)reqlen;
    return 0;
}

void tud_hid_set_report_cb(uint8_t instance, uint8_t report_id,
                           hid_report_type_t report_type,
                           uint8_t const *buffer, uint16_t bufsize)
{
    (void)instance;
    (void)report_id;
    (void)report_type;
    (void)buffer;
    (void)bufsize;
}

/* ---- Configuration Descriptor: Synchronous UAC 2.0 Headset + HID Telephony ---- */
#define CONFIG_TOTAL_LEN (TUD_CONFIG_DESC_LEN + CALLSTICK_UAC_DESC_LEN + TUD_HID_DESC_LEN)

uint8_t const desc_configuration[] = {
    /* Config 1, 4 interfaces, bus-powered 250 mA (safe for iPhone USB-C / Android OTG) */
    TUD_CONFIG_DESCRIPTOR(1, ITF_NUM_TOTAL, 0, CONFIG_TOTAL_LEN, 0x00, 250),

    /* --- UAC 2.0 Function (3 interfaces: AC + SPK AS + MIC AS) --- */
    TUD_AUDIO_DESC_IAD(ITF_NUM_AUDIO_CONTROL, 3, 0x00),
    TUD_AUDIO_DESC_STD_AC(ITF_NUM_AUDIO_CONTROL, 0x00, 4),
    TUD_AUDIO_DESC_CS_AC(0x0200, AUDIO_FUNC_HEADSET, CALLSTICK_CS_AC_TOTAL_LEN, AUDIO_CS_AS_INTERFACE_CTRL_LATENCY_POS),
    TUD_AUDIO_DESC_CLK_SRC(UAC2_ENTITY_CLOCK, 3, 7, 0x00, 0x00),

    /* Speaker path: USB Streaming -> Feature Unit -> Headset Output (0x0402) */
    TUD_AUDIO_DESC_INPUT_TERM(UAC2_ENTITY_SPK_INPUT_TERMINAL, AUDIO_TERM_TYPE_USB_STREAMING, 0x00,
                              UAC2_ENTITY_CLOCK, SPEAK_CHANNEL_NUM, AUDIO_CHANNEL_CONFIG_FRONT_CENTER,
                              0x00, (AUDIO_CTRL_R << AUDIO_IN_TERM_CTRL_CONNECTOR_POS), 0x00),
    TUD_AUDIO_DESC_FEATURE_UNIT_N_CHANNEL(TUD_AUDIO_DESC_SPK_FEATURE_UNIT_N_CHANNEL_LEN,
                                          UAC2_ENTITY_SPK_FEATURE_UNIT, UAC2_ENTITY_SPK_INPUT_TERMINAL,
                                          0x00, INPUT_CTRL),
    TUD_AUDIO_DESC_OUTPUT_TERM(UAC2_ENTITY_SPK_OUTPUT_TERMINAL, TERM_TYPE_HEADSET, 0x00,
                               UAC2_ENTITY_SPK_FEATURE_UNIT, UAC2_ENTITY_CLOCK, 0x0000, 0x00),

    /* Microphone path: Headset Input (0x0402) -> USB Streaming (+ Feature Unit) */
    TUD_AUDIO_DESC_INPUT_TERM(UAC2_ENTITY_MIC_INPUT_TERMINAL, TERM_TYPE_HEADSET,
                              UAC2_ENTITY_MIC_OUTPUT_TERMINAL, UAC2_ENTITY_CLOCK,
                              MIC_CHANNEL_NUM, AUDIO_CHANNEL_CONFIG_FRONT_CENTER,
                              0x00, (AUDIO_CTRL_R << AUDIO_IN_TERM_CTRL_CONNECTOR_POS), 0x00),
    TUD_AUDIO_DESC_OUTPUT_TERM(UAC2_ENTITY_MIC_OUTPUT_TERMINAL, AUDIO_TERM_TYPE_USB_STREAMING, 0x00,
                               UAC2_ENTITY_MIC_INPUT_TERMINAL, UAC2_ENTITY_CLOCK, 0x0000, 0x00),
    TUD_AUDIO_DESC_FEATURE_UNIT_N_CHANNEL(TUD_AUDIO_DESC_MIC_FEATURE_UNIT_N_CHANNEL_LEN,
                                          UAC2_ENTITY_MIC_FEATURE_TERMINAL, UAC2_ENTITY_MIC_INPUT_TERMINAL,
                                          0x00, MIC_CTRL),

    /* Speaker AS Interface (ITF 1): Alt 0 (zero-bw) & Alt 1 (Synchronous ISO OUT, NO FB EP) */
    TUD_AUDIO_DESC_STD_AS_INT(ITF_NUM_AUDIO_STREAMING_SPK, 0x00, 0x00, 5),
    TUD_AUDIO_DESC_STD_AS_INT(ITF_NUM_AUDIO_STREAMING_SPK, 0x01, 0x01, 5),
    TUD_AUDIO_DESC_CS_AS_INT(UAC2_ENTITY_SPK_INPUT_TERMINAL, AUDIO_CTRL_NONE, AUDIO_FORMAT_TYPE_I,
                             AUDIO_DATA_FORMAT_TYPE_I_PCM, SPEAK_CHANNEL_NUM,
                             AUDIO_CHANNEL_CONFIG_FRONT_CENTER, 0x00),
    TUD_AUDIO_DESC_TYPE_I_FORMAT(CFG_TUD_AUDIO_FUNC_1_FORMAT_1_N_BYTES_PER_SAMPLE_RX,
                                 CFG_TUD_AUDIO_FUNC_1_FORMAT_1_RESOLUTION_RX),
    TUD_AUDIO_DESC_STD_AS_ISO_EP(EPNUM_AUDIO_OUT,
                                 (TUSB_XFER_ISOCHRONOUS | TUSB_ISO_EP_ATT_SYNCHRONOUS | TUSB_ISO_EP_ATT_DATA),
                                 CFG_TUD_AUDIO_FUNC_1_FORMAT_1_EP_SZ_OUT, 1),
    TUD_AUDIO_DESC_CS_AS_ISO_EP(AUDIO_CS_AS_ISO_DATA_EP_ATT_NON_MAX_PACKETS_OK, AUDIO_CTRL_NONE,
                                AUDIO_CS_AS_ISO_DATA_EP_LOCK_DELAY_UNIT_MILLISEC, 0x0001),

    /* Microphone AS Interface (ITF 2): Alt 0 (zero-bw) & Alt 1 (Synchronous ISO IN) */
    TUD_AUDIO_DESC_STD_AS_INT(ITF_NUM_AUDIO_STREAMING_MIC, 0x00, 0x00, 6),
    TUD_AUDIO_DESC_STD_AS_INT(ITF_NUM_AUDIO_STREAMING_MIC, 0x01, 0x01, 6),
    TUD_AUDIO_DESC_CS_AS_INT(UAC2_ENTITY_MIC_OUTPUT_TERMINAL, AUDIO_CTRL_NONE, AUDIO_FORMAT_TYPE_I,
                             AUDIO_DATA_FORMAT_TYPE_I_PCM, MIC_CHANNEL_NUM,
                             AUDIO_CHANNEL_CONFIG_FRONT_CENTER, 0x00),
    TUD_AUDIO_DESC_TYPE_I_FORMAT(CFG_TUD_AUDIO_FUNC_1_FORMAT_1_N_BYTES_PER_SAMPLE_TX,
                                 CFG_TUD_AUDIO_FUNC_1_FORMAT_1_RESOLUTION_TX),
    TUD_AUDIO_DESC_STD_AS_ISO_EP(EPNUM_AUDIO_IN,
                                 (TUSB_XFER_ISOCHRONOUS | TUSB_ISO_EP_ATT_SYNCHRONOUS | TUSB_ISO_EP_ATT_DATA),
                                 CFG_TUD_AUDIO_FUNC_1_FORMAT_1_EP_SZ_IN, 1),
    TUD_AUDIO_DESC_CS_AS_ISO_EP(AUDIO_CS_AS_ISO_DATA_EP_ATT_NON_MAX_PACKETS_OK, AUDIO_CTRL_NONE,
                                AUDIO_CS_AS_ISO_DATA_EP_LOCK_DELAY_UNIT_UNDEFINED, 0x0000),

    /* --- HID Telephony Interface (ITF 3): Hook Switch + Phone Mute --- */
    TUD_HID_DESCRIPTOR(ITF_NUM_HID_TELEPHONY, 7, HID_ITF_PROTOCOL_NONE,
                       sizeof(desc_hid_report), EPNUM_HID_IN, CFG_TUD_HID_EP_BUFSIZE, 10),
};

_Static_assert(sizeof(desc_configuration) == CONFIG_TOTAL_LEN,
               "desc_configuration byte length does not match CONFIG_TOTAL_LEN");

uint8_t const *tud_descriptor_configuration_cb(uint8_t index)
{
    (void)index;
    return desc_configuration;
}

/* ---- String Descriptors ---- */
static char const *string_desc_arr[] = {
    (const char[]){ 0x09, 0x04 }, /* 0: English (US) */
    CALLSTICK_MANUFACTURER,       /* 1: Manufacturer */
    CALLSTICK_PRODUCT,            /* 2: Product */
    CALLSTICK_SERIAL,             /* 3: Serial */
    "AudioUse Audio",             /* 4: Audio Control */
    "AudioUse Earpiece",          /* 5: Speaker */
    "AudioUse Mic",               /* 6: Microphone */
    "AudioUse Telephony",         /* 7: HID Telephony */
};

static uint16_t s_desc_str[32];

uint16_t const *tud_descriptor_string_cb(uint8_t index, uint16_t langid)
{
    (void)langid;
    uint8_t chr_count = 0;

    if (index == 0) {
        memcpy(&s_desc_str[1], string_desc_arr[0], 2);
        chr_count = 1;
    } else {
        if (index >= (sizeof(string_desc_arr) / sizeof(string_desc_arr[0]))) {
            return NULL;
        }
        const char *str = string_desc_arr[index];
        chr_count = (uint8_t)strlen(str);
        if (chr_count > 31) {
            chr_count = 31;
        }
        for (uint8_t i = 0; i < chr_count; i++) {
            s_desc_str[1 + i] = (uint16_t)str[i];
        }
    }

    s_desc_str[0] = (uint16_t)((TUSB_DESC_STRING << 8) | (2 * chr_count + 2));
    return s_desc_str;
}
