#include "wifi_ws_bridge.h"

#include <stdio.h>
#include <string.h>

#include "cJSON.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_websocket_client.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

static const char *TAG = "ws_bridge";

#define WIFI_CONNECTED_BIT BIT0

static EventGroupHandle_t s_wifi_ev;
static esp_websocket_client_handle_t s_ws;
static bridge_callbacks_t s_cbs;
static volatile bool s_ws_connected = false;
static uint8_t s_tx_buf[1 + 1280];

static void ws_event_handler(void *arg, esp_event_base_t base, int32_t event_id, void *event_data)
{
    (void)arg;
    (void)base;
    esp_websocket_event_data_t *data = (esp_websocket_event_data_t *)event_data;

    switch (event_id) {
    case WEBSOCKET_EVENT_CONNECTED:
        s_ws_connected = true;
        ESP_LOGI(TAG, "Gateway WebSocket connected");
        break;

    case WEBSOCKET_EVENT_DISCONNECTED:
        s_ws_connected = false;
        ESP_LOGW(TAG, "Gateway WebSocket disconnected");
        if (s_cbs.on_flush) {
            s_cbs.on_flush();
        }
        break;

    case WEBSOCKET_EVENT_DATA:
        if (!data || data->data_len <= 0) {
            break;
        }
        if (data->op_code == 0x02) {
            /* Binary audio frame: [0x02][PCM16 payload] */
            const uint8_t *raw = (const uint8_t *)data->data_ptr;
            if (data->payload_offset == 0 && raw[0] == WS_FRAME_DOWNLINK_AI && data->data_len > 1) {
                if (s_cbs.on_ai_audio) {
                    s_cbs.on_ai_audio(raw + 1, (size_t)(data->data_len - 1));
                }
            } else if (data->payload_offset > 0 && s_cbs.on_ai_audio) {
                s_cbs.on_ai_audio(raw, (size_t)data->data_len);
            }
        } else if (data->op_code == 0x01) {
            /* Text JSON control frame */
            cJSON *root = cJSON_ParseWithLength(data->data_ptr, (size_t)data->data_len);
            if (!root) {
                break;
            }
            const cJSON *type = cJSON_GetObjectItemCaseSensitive(root, "type");
            if (cJSON_IsString(type) && type->valuestring) {
                if (strcmp(type->valuestring, "flush") == 0) {
                    if (s_cbs.on_flush) {
                        s_cbs.on_flush();
                    }
                } else if (strcmp(type->valuestring, "hook") == 0) {
                    const cJSON *act = cJSON_GetObjectItemCaseSensitive(root, "action");
                    if (cJSON_IsString(act) && act->valuestring && s_cbs.on_hook_cmd) {
                        s_cbs.on_hook_cmd(act->valuestring);
                    }
                }
            }
            cJSON_Delete(root);
        }
        break;

    case WEBSOCKET_EVENT_ERROR:
        ESP_LOGW(TAG, "Gateway WebSocket error");
        break;

    default:
        break;
    }
}

static void start_websocket_client(void)
{
    if (s_ws) {
        return;
    }
    static char uri_buf[256];
    if (strlen(CONFIG_POC_GATEWAY_TOKEN) > 0) {
        const char *sep = strchr(CONFIG_POC_GATEWAY_WS_URL, '?') ? "&" : "?";
        snprintf(uri_buf, sizeof(uri_buf), "%s%stoken=%s",
                 CONFIG_POC_GATEWAY_WS_URL, sep, CONFIG_POC_GATEWAY_TOKEN);
    } else {
        snprintf(uri_buf, sizeof(uri_buf), "%s", CONFIG_POC_GATEWAY_WS_URL);
    }

    esp_websocket_client_config_t ws_cfg = {
        .uri = uri_buf,
        .reconnect_timeout_ms = 2000,
        .network_timeout_ms = 5000,
        .buffer_size = 4096,
        .task_stack = 6144,
        .ping_interval_sec = 10,
    };

    s_ws = esp_websocket_client_init(&ws_cfg);
    if (!s_ws) {
        ESP_LOGE(TAG, "Failed to init WebSocket client");
        return;
    }
    esp_websocket_register_events(s_ws, WEBSOCKET_EVENT_ANY, ws_event_handler, NULL);
    esp_websocket_client_start(s_ws);
    ESP_LOGI(TAG, "Connecting to gateway: %s", CONFIG_POC_GATEWAY_WS_URL);
}

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t event_id, void *event_data)
{
    (void)arg;
    if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        xEventGroupClearBits(s_wifi_ev, WIFI_CONNECTED_BIT);
        ESP_LOGW(TAG, "Wi-Fi disconnected, retrying...");
        esp_wifi_connect();
    } else if (base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)event_data;
        ESP_LOGI(TAG, "Wi-Fi got IP: " IPSTR, IP2STR(&ev->ip_info.ip));
        xEventGroupSetBits(s_wifi_ev, WIFI_CONNECTED_BIT);
        start_websocket_client();
    }
}

esp_err_t wifi_ws_bridge_start(const bridge_callbacks_t *cbs)
{
    if (cbs) {
        s_cbs = *cbs;
    }

    if (strlen(CONFIG_POC_WIFI_SSID) == 0) {
        ESP_LOGW(TAG, "CONFIG_POC_WIFI_SSID is empty; Wi-Fi bridge disabled (USB audio still active)");
        return ESP_OK;
    }

    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    s_wifi_ev = xEventGroupCreate();
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));

    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                                        &wifi_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                                        &wifi_event_handler, NULL, NULL));

    wifi_config_t wifi_cfg = { 0 };
    strncpy((char *)wifi_cfg.sta.ssid, CONFIG_POC_WIFI_SSID, sizeof(wifi_cfg.sta.ssid) - 1);
    strncpy((char *)wifi_cfg.sta.password, CONFIG_POC_WIFI_PASSWORD, sizeof(wifi_cfg.sta.password) - 1);
    wifi_cfg.sta.threshold.authmode = (strlen(CONFIG_POC_WIFI_PASSWORD) > 0)
                                          ? WIFI_AUTH_WPA_WPA2_PSK
                                          : WIFI_AUTH_OPEN;

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_cfg));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE)); /* Disable Wi-Fi sleep for low-jitter voice */
    ESP_ERROR_CHECK(esp_wifi_start());

    ESP_LOGI(TAG, "Wi-Fi STA connecting to SSID: %s", CONFIG_POC_WIFI_SSID);
    return ESP_OK;
}

bool wifi_ws_bridge_is_connected(void)
{
    return s_ws_connected && s_ws && esp_websocket_client_is_connected(s_ws);
}

bool wifi_ws_bridge_send_caller_audio(const uint8_t *pcm, size_t len)
{
    if (!wifi_ws_bridge_is_connected() || len == 0 || (len + 1) > sizeof(s_tx_buf)) {
        return false;
    }
    s_tx_buf[0] = WS_FRAME_UPLINK_CALLER;
    memcpy(s_tx_buf + 1, pcm, len);
    int sent = esp_websocket_client_send_bin(s_ws, (const char *)s_tx_buf, (int)(len + 1), pdMS_TO_TICKS(20));
    return sent > 0;
}

void wifi_ws_bridge_send_status(bool usb_mounted, bool spk_active, bool mic_active, uint32_t spk_rms)
{
    if (!wifi_ws_bridge_is_connected()) {
        return;
    }
    wifi_ap_record_t ap = { 0 };
    int rssi = (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) ? ap.rssi : 0;

    char msg[192];
    int n = snprintf(msg, sizeof(msg),
                     "{\"type\":\"status\",\"board\":\"sticks3\",\"usb_mounted\":%s,"
                     "\"spk_active\":%s,\"mic_active\":%s,\"spk_rms\":%lu,\"rssi\":%d}",
                     usb_mounted ? "true" : "false",
                     spk_active ? "true" : "false",
                     mic_active ? "true" : "false",
                     (unsigned long)spk_rms, rssi);
    if (n > 0) {
        esp_websocket_client_send_text(s_ws, msg, n, pdMS_TO_TICKS(20));
    }
}
