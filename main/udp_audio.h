#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

#define UDP_AUDIO_MAGIC_0      'A'
#define UDP_AUDIO_MAGIC_1      'U'
#define UDP_AUDIO_TYPE_UPLINK  0x01
#define UDP_AUDIO_TYPE_DOWNLINK 0x02
#define UDP_AUDIO_TYPE_HELLO   0x03
#define UDP_AUDIO_FLAG_FLUSH   0x01

typedef struct {
    void (*on_ai_audio)(const uint8_t *pcm, size_t len);
    void (*on_flush)(void);
} udp_audio_callbacks_t;

esp_err_t udp_audio_start(const char *gateway_host, uint16_t gateway_port,
                          const udp_audio_callbacks_t *cbs);
bool udp_audio_send_uplink(const uint8_t *pcm, size_t len);
void udp_audio_send_hello(void);
uint32_t udp_audio_get_rx_packets(void);
uint32_t udp_audio_get_rx_lost(void);

#ifdef __cplusplus
}
#endif
