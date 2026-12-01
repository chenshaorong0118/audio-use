#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Binary WebSocket frame type prefixes (20ms 16kHz PCM16 LE mono) */
#define WS_FRAME_UPLINK_CALLER   0x01  /* ESP32 -> Gateway (audio from phone/PC speaker) */
#define WS_FRAME_DOWNLINK_AI     0x02  /* Gateway -> ESP32 (audio to phone/PC mic) */

typedef struct {
    void (*on_ai_audio)(const uint8_t *pcm, size_t len);
    void (*on_flush)(void);
    void (*on_hook_cmd)(const char *action);
    void (*on_wifi_ready)(const char *gateway_host, uint16_t udp_port);
} bridge_callbacks_t;

esp_err_t wifi_ws_bridge_start(const bridge_callbacks_t *cbs);
bool wifi_ws_bridge_is_connected(void);
bool wifi_ws_bridge_send_caller_audio(const uint8_t *pcm, size_t len);
void wifi_ws_bridge_send_status(bool usb_mounted, bool spk_active, bool mic_active,
                                uint32_t spk_rms, uint32_t play_underruns,
                                uint32_t uac_sample_rate);

#ifdef __cplusplus
}
#endif
