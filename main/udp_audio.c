#include "udp_audio.h"

#include <errno.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <netdb.h>
#include <arpa/inet.h>
#include <unistd.h>

#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "udp_audio";

typedef struct __attribute__((packed)) {
    uint8_t  magic[2];
    uint8_t  type;
    uint8_t  flags;
    uint32_t seq;
} udp_hdr_t;

static int s_sock = -1;
static struct sockaddr_in s_dest_addr;
static bool s_dest_ready = false;
static udp_audio_callbacks_t s_cbs;
static uint32_t s_tx_seq = 0;
static volatile uint32_t s_rx_packets = 0;
static volatile uint32_t s_rx_lost = 0;
static uint32_t s_last_rx_seq = 0;
static bool s_have_rx_seq = false;

static void udp_rx_task(void *arg)
{
    (void)arg;
    static uint8_t rx_buf[sizeof(udp_hdr_t) + 2048];

    while (1) {
        if (s_sock < 0) {
            vTaskDelay(pdMS_TO_TICKS(100));
            continue;
        }
        struct sockaddr_in from;
        socklen_t from_len = sizeof(from);
        int n = recvfrom(s_sock, rx_buf, sizeof(rx_buf), 0,
                         (struct sockaddr *)&from, &from_len);
        if (n < (int)sizeof(udp_hdr_t)) {
            continue;
        }
        const udp_hdr_t *hdr = (const udp_hdr_t *)rx_buf;
        if (hdr->magic[0] != UDP_AUDIO_MAGIC_0 || hdr->magic[1] != UDP_AUDIO_MAGIC_1) {
            continue;
        }
        if (hdr->flags & UDP_AUDIO_FLAG_FLUSH) {
            if (s_cbs.on_flush) {
                s_cbs.on_flush();
            }
            s_have_rx_seq = false;
        }
        if (hdr->type == UDP_AUDIO_TYPE_DOWNLINK) {
            uint32_t seq = hdr->seq;
            if (s_have_rx_seq && seq > s_last_rx_seq + 1) {
                uint32_t gap = seq - s_last_rx_seq - 1;
                if (gap < 1000) {
                    s_rx_lost += gap;
                }
            }
            s_last_rx_seq = seq;
            s_have_rx_seq = true;
            s_rx_packets++;

            size_t pcm_len = (size_t)(n - (int)sizeof(udp_hdr_t)) & ~(size_t)1U;
            if (pcm_len > 0 && s_cbs.on_ai_audio) {
                s_cbs.on_ai_audio(rx_buf + sizeof(udp_hdr_t), pcm_len);
            }
        }
    }
}

esp_err_t udp_audio_start(const char *gateway_host, uint16_t gateway_port,
                          const udp_audio_callbacks_t *cbs)
{
    if (!gateway_host || gateway_host[0] == '\0' || gateway_port == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (cbs) {
        s_cbs = *cbs;
    }

    memset(&s_dest_addr, 0, sizeof(s_dest_addr));
    s_dest_addr.sin_family = AF_INET;
    s_dest_addr.sin_port = htons(gateway_port);
    if (inet_pton(AF_INET, gateway_host, &s_dest_addr.sin_addr) != 1) {
        struct hostent *he = gethostbyname(gateway_host);
        if (!he || !he->h_addr_list[0]) {
            ESP_LOGE(TAG, "Failed to resolve gateway host: %s", gateway_host);
            return ESP_FAIL;
        }
        memcpy(&s_dest_addr.sin_addr, he->h_addr_list[0], sizeof(s_dest_addr.sin_addr));
    }

    if (s_sock < 0) {
        s_sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        if (s_sock < 0) {
            ESP_LOGE(TAG, "socket() failed: errno=%d", errno);
            return ESP_FAIL;
        }
        struct timeval tv = { .tv_sec = 0, .tv_usec = 200000 };
        setsockopt(s_sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        int rcvbuf = 32768;
        setsockopt(s_sock, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));

        struct sockaddr_in local = { 0 };
        local.sin_family = AF_INET;
        local.sin_port = htons(0);
        local.sin_addr.s_addr = htonl(INADDR_ANY);
        bind(s_sock, (struct sockaddr *)&local, sizeof(local));

        xTaskCreatePinnedToCore(udp_rx_task, "udp_rx", 4096, NULL, 5, NULL, 0);
    }

    s_dest_ready = true;
    ESP_LOGI(TAG, "UDP audio ready -> %s:%u", gateway_host, (unsigned)gateway_port);
    udp_audio_send_hello();
    return ESP_OK;
}

bool udp_audio_send_uplink(const uint8_t *pcm, size_t len)
{
    if (s_sock < 0 || !s_dest_ready || len == 0 || len > 1400) {
        return false;
    }
    static uint8_t pkt[sizeof(udp_hdr_t) + 1400];
    udp_hdr_t *hdr = (udp_hdr_t *)pkt;
    hdr->magic[0] = UDP_AUDIO_MAGIC_0;
    hdr->magic[1] = UDP_AUDIO_MAGIC_1;
    hdr->type = UDP_AUDIO_TYPE_UPLINK;
    hdr->flags = 0;
    hdr->seq = ++s_tx_seq;
    memcpy(pkt + sizeof(udp_hdr_t), pcm, len);

    int sent = sendto(s_sock, pkt, sizeof(udp_hdr_t) + len, 0,
                      (const struct sockaddr *)&s_dest_addr, sizeof(s_dest_addr));
    return sent > 0;
}

void udp_audio_send_hello(void)
{
    if (s_sock < 0 || !s_dest_ready) {
        return;
    }
    udp_hdr_t hdr = {
        .magic = { UDP_AUDIO_MAGIC_0, UDP_AUDIO_MAGIC_1 },
        .type = UDP_AUDIO_TYPE_HELLO,
        .flags = 0,
        .seq = s_tx_seq,
    };
    sendto(s_sock, &hdr, sizeof(hdr), 0,
           (const struct sockaddr *)&s_dest_addr, sizeof(s_dest_addr));
}

uint32_t udp_audio_get_rx_packets(void)
{
    return s_rx_packets;
}

uint32_t udp_audio_get_rx_lost(void)
{
    return s_rx_lost;
}
