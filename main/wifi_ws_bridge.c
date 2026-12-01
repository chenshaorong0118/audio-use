#include "wifi_ws_bridge.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cJSON.h"
#include "esp_event.h"
#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "esp_websocket_client.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

static const char *TAG = "ws_bridge";

#define NVS_NAMESPACE       "audiouse"
#define SOFTAP_SSID         "AudioUse-Setup"
#define WIFI_CONNECTED_BIT  BIT0
#define MAX_STA_RETRIES_AP  5

typedef struct {
    char ssid[33];
    char pass[65];
    char ws_url[192];
    char token[65];
} bridge_cfg_t;

static bridge_cfg_t s_cfg;
static EventGroupHandle_t s_wifi_ev;
static SemaphoreHandle_t s_ws_tx_mux;
static esp_websocket_client_handle_t s_ws;
static httpd_handle_t s_httpd;
static bridge_callbacks_t s_cbs;
static volatile bool s_ws_connected = false;
static volatile bool s_ap_active = false;
static volatile int s_sta_fail_count = 0;
static char s_sta_ip[20] = "";
static uint8_t s_tx_buf[1 + 2048];
static uint8_t s_rx_frame[1 + 4096];
static size_t s_rx_frame_len = 0;
static bool s_rx_frame_valid = false;

/* ---- NVS config load/save ---- */
static void nvs_load_str(nvs_handle_t h, const char *key, char *dst, size_t dst_sz, const char *fallback)
{
    size_t len = dst_sz;
    if (h != 0 && nvs_get_str(h, key, dst, &len) == ESP_OK && dst[0] != '\0') {
        return;
    }
    snprintf(dst, dst_sz, "%s", fallback ? fallback : "");
}

static void load_bridge_config(void)
{
    nvs_handle_t h = 0;
    bool opened = (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK);
    nvs_load_str(opened ? h : 0, "ssid", s_cfg.ssid, sizeof(s_cfg.ssid), CONFIG_POC_WIFI_SSID);
    nvs_load_str(opened ? h : 0, "pass", s_cfg.pass, sizeof(s_cfg.pass), CONFIG_POC_WIFI_PASSWORD);
    nvs_load_str(opened ? h : 0, "ws_url", s_cfg.ws_url, sizeof(s_cfg.ws_url), CONFIG_POC_GATEWAY_WS_URL);
    nvs_load_str(opened ? h : 0, "token", s_cfg.token, sizeof(s_cfg.token), CONFIG_POC_GATEWAY_TOKEN);
    if (opened) {
        nvs_close(h);
    }
}

static esp_err_t save_bridge_config(const bridge_cfg_t *cfg)
{
    nvs_handle_t h = 0;
    esp_err_t err = nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h);
    if (err != ESP_OK) {
        return err;
    }
    err = nvs_set_str(h, "ssid", cfg->ssid);
    if (err == ESP_OK) {
        err = nvs_set_str(h, "pass", cfg->pass);
    }
    if (err == ESP_OK) {
        err = nvs_set_str(h, "ws_url", cfg->ws_url);
    }
    if (err == ESP_OK) {
        err = nvs_set_str(h, "token", cfg->token);
    }
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    return err;
}

/* ---- URL form decoding helpers ---- */
static int hex_val(char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static void url_decode(const char *src, size_t src_len, char *dst, size_t dst_sz)
{
    size_t di = 0;
    for (size_t i = 0; i < src_len && di + 1 < dst_sz; i++) {
        if (src[i] == '+') {
            dst[di++] = ' ';
        } else if (src[i] == '%' && i + 2 < src_len) {
            int hi = hex_val(src[i + 1]);
            int lo = hex_val(src[i + 2]);
            if (hi >= 0 && lo >= 0) {
                dst[di++] = (char)((hi << 4) | lo);
                i += 2;
            } else {
                dst[di++] = src[i];
            }
        } else {
            dst[di++] = src[i];
        }
    }
    dst[di] = '\0';
}

static bool form_get_field(const char *body, const char *key, char *dst, size_t dst_sz)
{
    size_t klen = strlen(key);
    const char *p = body;
    while (p && *p) {
        const char *amp = strchr(p, '&');
        size_t seg_len = amp ? (size_t)(amp - p) : strlen(p);
        if (seg_len > klen && strncmp(p, key, klen) == 0 && p[klen] == '=') {
            url_decode(p + klen + 1, seg_len - klen - 1, dst, dst_sz);
            return true;
        }
        p = amp ? (amp + 1) : NULL;
    }
    return false;
}

static void html_escape(const char *src, char *dst, size_t dst_sz)
{
    size_t di = 0;
    for (size_t i = 0; src[i] != '\0' && di + 6 < dst_sz; i++) {
        if (src[i] == '"') {
            memcpy(&dst[di], "&quot;", 6);
            di += 6;
        } else if (src[i] == '<') {
            memcpy(&dst[di], "&lt;", 4);
            di += 4;
        } else if (src[i] == '>') {
            memcpy(&dst[di], "&gt;", 4);
            di += 4;
        } else if (src[i] == '&') {
            memcpy(&dst[di], "&amp;", 5);
            di += 5;
        } else {
            dst[di++] = src[i];
        }
    }
    dst[di] = '\0';
}

static void delayed_restart_task(void *arg)
{
    (void)arg;
    vTaskDelay(pdMS_TO_TICKS(600));
    esp_restart();
}

/* ---- Provisioning HTTP Portal (192.168.4.1 in SoftAP, or STA IP when connected) ---- */
static esp_err_t http_root_get(httpd_req_t *req)
{
    char esc_ssid[128];
    char esc_url[256];
    html_escape(s_cfg.ssid, esc_ssid, sizeof(esc_ssid));
    html_escape(s_cfg.ws_url, esc_url, sizeof(esc_url));

    char *page = malloc(2048);
    if (!page) {
        httpd_resp_send_500(req);
        return ESP_FAIL;
    }

    snprintf(page, 2048,
             "<!doctype html><html><head><meta charset=utf-8>"
             "<meta name=viewport content='width=device-width,initial-scale=1'>"
             "<title>AudioUse Setup</title>"
             "<style>body{font-family:system-ui;background:#0f172a;color:#f1f5f9;margin:0;padding:18px}"
             ".c{max-width:440px;margin:auto;background:#1e293b;padding:18px;border-radius:12px}"
             "label{display:block;font-size:13px;color:#94a3b8;margin-top:12px}"
             "input{width:100%%;box-sizing:border-box;padding:10px;margin-top:4px;border-radius:8px;"
             "border:1px solid #334155;background:#0b1220;color:#fff;font-size:15px}"
             "button{width:100%%;margin-top:16px;padding:12px;border:0;border-radius:8px;"
             "background:#3b82f6;color:#fff;font-size:15px;font-weight:600}"
             ".st{font-size:12px;color:#86efac;margin-top:8px}</style></head><body><div class=c>"
             "<h2 style='margin:0'>AudioUse StickS3 Wi-Fi Setup</h2>"
             "<div class=st>STA IP: %s | WS: %s | UAC: %dHz</div>"
             "<form method=POST action=/save>"
             "<label>Wi-Fi SSID (2.4GHz / iPhone Hotspot)</label>"
             "<input name=ssid value=\"%s\" required placeholder='Home Wi-Fi or iPhone Hotspot'>"
             "<label>Wi-Fi Password (leave blank to keep unchanged)</label>"
             "<input name=pass type=password placeholder='Enter password'>"
             "<label>Gateway WebSocket URL</label>"
             "<input name=ws_url value=\"%s\" required placeholder='ws://192.168.1.3:8765/ws/device'>"
             "<label>Gateway Token (optional)</label>"
             "<input name=token placeholder='Optional shared token'>"
             "<button type=submit>Save &amp; Reboot</button></form></div></body></html>",
             s_sta_ip[0] ? s_sta_ip : "not connected",
             s_ws_connected ? "connected" : "offline",
             CONFIG_UAC_SAMPLE_RATE,
             esc_ssid,
             esc_url);

    httpd_resp_set_type(req, "text/html; charset=utf-8");
    esp_err_t ret = httpd_resp_sendstr(req, page);
    free(page);
    return ret;
}

static esp_err_t http_save_post(httpd_req_t *req)
{
    int total = req->content_len;
    if (total <= 0 || total > 1024) {
        httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid form size");
        return ESP_FAIL;
    }

    char body[1025];
    int received = 0;
    while (received < total) {
        int r = httpd_req_recv(req, body + received, total - received);
        if (r <= 0) {
            if (r == HTTPD_SOCK_ERR_TIMEOUT) {
                continue;
            }
            return ESP_FAIL;
        }
        received += r;
    }
    body[received] = '\0';

    bridge_cfg_t next = s_cfg;
    char tmp_ssid[sizeof(next.ssid)];
    char tmp_pass[sizeof(next.pass)];
    char tmp_url[sizeof(next.ws_url)];
    char tmp_token[sizeof(next.token)];

    if (form_get_field(body, "ssid", tmp_ssid, sizeof(tmp_ssid)) && tmp_ssid[0] != '\0') {
        memcpy(next.ssid, tmp_ssid, sizeof(next.ssid));
    }
    if (form_get_field(body, "pass", tmp_pass, sizeof(tmp_pass)) && tmp_pass[0] != '\0') {
        memcpy(next.pass, tmp_pass, sizeof(next.pass));
    }
    if (form_get_field(body, "ws_url", tmp_url, sizeof(tmp_url)) && tmp_url[0] != '\0') {
        memcpy(next.ws_url, tmp_url, sizeof(next.ws_url));
    }
    if (form_get_field(body, "token", tmp_token, sizeof(tmp_token))) {
        memcpy(next.token, tmp_token, sizeof(next.token));
    }

    if (save_bridge_config(&next) != ESP_OK) {
        httpd_resp_send_500(req);
        return ESP_FAIL;
    }

    ESP_LOGI(TAG, "Saved config to NVS (ssid=%s, ws_url=%s); rebooting...", next.ssid, next.ws_url);
    httpd_resp_set_type(req, "text/html; charset=utf-8");
    httpd_resp_sendstr(req,
                       "<!doctype html><html><body style='font-family:system-ui;background:#0f172a;"
                       "color:#86efac;padding:24px'><h3>Saved!</h3>"
                       "<p>StickS3 is rebooting and connecting to Wi-Fi...</p></body></html>");

    xTaskCreate(delayed_restart_task, "reboot", 2048, NULL, 5, NULL);
    return ESP_OK;
}

static esp_err_t http_status_get(httpd_req_t *req)
{
    char buf[512];
    snprintf(buf, sizeof(buf),
             "{\"ssid\":\"%s\",\"ws_url\":\"%s\",\"sta_ip\":\"%s\","
             "\"ws_connected\":%s,\"ap_active\":%s,\"uac_rate\":%d}",
             s_cfg.ssid, s_cfg.ws_url, s_sta_ip,
             s_ws_connected ? "true" : "false",
             s_ap_active ? "true" : "false",
             CONFIG_UAC_SAMPLE_RATE);
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_sendstr(req, buf);
}

static void start_config_httpd(void)
{
    if (s_httpd) {
        return;
    }
    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.stack_size = 6144;
    cfg.lru_purge_enable = true;

    if (httpd_start(&s_httpd, &cfg) != ESP_OK) {
        ESP_LOGW(TAG, "Failed to start config HTTP server");
        return;
    }
    static const httpd_uri_t uri_root = { .uri = "/", .method = HTTP_GET, .handler = http_root_get };
    static const httpd_uri_t uri_save = { .uri = "/save", .method = HTTP_POST, .handler = http_save_post };
    static const httpd_uri_t uri_status = { .uri = "/status", .method = HTTP_GET, .handler = http_status_get };
    httpd_register_uri_handler(s_httpd, &uri_root);
    httpd_register_uri_handler(s_httpd, &uri_save);
    httpd_register_uri_handler(s_httpd, &uri_status);
    ESP_LOGI(TAG, "Config HTTP portal started on port 80");
}

static void enable_softap(bool with_sta)
{
    wifi_config_t ap_cfg = { 0 };
    snprintf((char *)ap_cfg.ap.ssid, sizeof(ap_cfg.ap.ssid), "%s", SOFTAP_SSID);
    ap_cfg.ap.ssid_len = (uint8_t)strlen(SOFTAP_SSID);
    ap_cfg.ap.channel = 1;
    ap_cfg.ap.max_connection = 4;
    ap_cfg.ap.authmode = WIFI_AUTH_OPEN;

    esp_err_t e1 = esp_wifi_set_mode(with_sta ? WIFI_MODE_APSTA : WIFI_MODE_AP);
    esp_err_t e2 = esp_wifi_set_config(WIFI_IF_AP, &ap_cfg);
    if (e1 == ESP_OK && e2 == ESP_OK) {
        s_ap_active = true;
        ESP_LOGW(TAG, "SoftAP '%s' enabled -> open http://192.168.4.1 to configure Wi-Fi & Gateway", SOFTAP_SSID);
    } else {
        ESP_LOGW(TAG, "Failed to enable SoftAP (mode=%d cfg=%d)", (int)e1, (int)e2);
    }
}

/* ---- WebSocket client ---- */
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
        if (data->op_code == 0x02 || data->op_code == 0x00) {
            /* Reassemble complete binary audio frame [0x02][even-length PCM16] before writing to ring.
             * Prevents odd-byte TCP splits from ever shifting 16-bit PCM sample alignment into static noise. */
            const uint8_t *raw = (const uint8_t *)data->data_ptr;
            size_t off = (size_t)data->payload_offset;
            size_t len = (size_t)data->data_len;
            size_t total = (size_t)data->payload_len;

            if (off == 0) {
                s_rx_frame_valid = (total > 1 && total <= sizeof(s_rx_frame) && raw[0] == WS_FRAME_DOWNLINK_AI);
                s_rx_frame_len = 0;
            }
            if (s_rx_frame_valid && (off + len) <= sizeof(s_rx_frame)) {
                memcpy(s_rx_frame + off, raw, len);
                if (off + len > s_rx_frame_len) {
                    s_rx_frame_len = off + len;
                }
                if (s_rx_frame_len >= total) {
                    size_t pcm_len = (total - 1) & ~(size_t)1U;
                    if (pcm_len > 0 && s_cbs.on_ai_audio) {
                        s_cbs.on_ai_audio(s_rx_frame + 1, pcm_len);
                    }
                    s_rx_frame_valid = false;
                    s_rx_frame_len = 0;
                }
            } else {
                s_rx_frame_valid = false;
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
    if (s_ws || s_cfg.ws_url[0] == '\0') {
        return;
    }
    static char uri_buf[320];
    if (s_cfg.token[0] != '\0') {
        const char *sep = strchr(s_cfg.ws_url, '?') ? "&" : "?";
        snprintf(uri_buf, sizeof(uri_buf), "%s%stoken=%s", s_cfg.ws_url, sep, s_cfg.token);
    } else {
        snprintf(uri_buf, sizeof(uri_buf), "%s", s_cfg.ws_url);
    }

    esp_websocket_client_config_t ws_cfg = {
        .uri = uri_buf,
        .reconnect_timeout_ms = 1000,
        .network_timeout_ms = 2500,
        .buffer_size = 8192,
        .task_stack = 8192,
        .ping_interval_sec = 30,
        .disable_pingpong_discon = true,
    };

    s_ws = esp_websocket_client_init(&ws_cfg);
    if (!s_ws) {
        ESP_LOGE(TAG, "Failed to init WebSocket client");
        return;
    }
    esp_websocket_register_events(s_ws, WEBSOCKET_EVENT_ANY, ws_event_handler, NULL);
    esp_websocket_client_start(s_ws);
    ESP_LOGI(TAG, "Connecting to gateway: %s", s_cfg.ws_url);
}

static bool parse_ws_host_port(const char *url, char *host_out, size_t host_sz, uint16_t *port_out)
{
    const char *p = strstr(url, "://");
    p = p ? (p + 3) : url;
    const char *slash = strchr(p, '/');
    const char *end = slash ? slash : (p + strlen(p));
    const char *colon = NULL;
    for (const char *c = p; c < end; c++) {
        if (*c == ':') {
            colon = c;
            break;
        }
    }
    size_t hlen = colon ? (size_t)(colon - p) : (size_t)(end - p);
    if (hlen == 0 || hlen >= host_sz) {
        return false;
    }
    memcpy(host_out, p, hlen);
    host_out[hlen] = '\0';
    int port = colon ? atoi(colon + 1) : 8765;
    if (port <= 0 || port > 65534) {
        port = 8765;
    }
    *port_out = (uint16_t)port;
    return true;
}

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t event_id, void *event_data)
{
    (void)arg;
    if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        xEventGroupClearBits(s_wifi_ev, WIFI_CONNECTED_BIT);
        s_sta_ip[0] = '\0';
        s_sta_fail_count++;
        ESP_LOGW(TAG, "Wi-Fi disconnected (retry=%d)...", s_sta_fail_count);
        if (s_sta_fail_count == MAX_STA_RETRIES_AP && !s_ap_active) {
            /* Open fallback SoftAP so user can re-provision on a new Wi-Fi/hotspot */
            enable_softap(true);
        }
        esp_wifi_connect();
    } else if (base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)event_data;
        snprintf(s_sta_ip, sizeof(s_sta_ip), IPSTR, IP2STR(&ev->ip_info.ip));
        s_sta_fail_count = 0;
        ESP_LOGI(TAG, "Wi-Fi got IP: %s (portal at http://%s/)", s_sta_ip, s_sta_ip);
        xEventGroupSetBits(s_wifi_ev, WIFI_CONNECTED_BIT);
        if (s_ap_active) {
            /* Switch to pure STA to avoid AP/STA channel contention jitter during calls */
            esp_wifi_set_mode(WIFI_MODE_STA);
            s_ap_active = false;
        }
        start_websocket_client();
        if (s_cbs.on_wifi_ready) {
            char gw_host[128];
            uint16_t ws_port = 8765;
            if (parse_ws_host_port(s_cfg.ws_url, gw_host, sizeof(gw_host), &ws_port)) {
                s_cbs.on_wifi_ready(gw_host, (uint16_t)(ws_port + 1));
            }
        }
    }
}

esp_err_t wifi_ws_bridge_start(const bridge_callbacks_t *cbs)
{
    if (cbs) {
        s_cbs = *cbs;
    }

    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    load_bridge_config();

    s_wifi_ev = xEventGroupCreate();
    s_ws_tx_mux = xSemaphoreCreateMutex();
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();
    esp_netif_create_default_wifi_ap();

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));

    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                                        &wifi_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                                        &wifi_event_handler, NULL, NULL));

    if (s_cfg.ssid[0] == '\0') {
        enable_softap(false);
        ESP_ERROR_CHECK(esp_wifi_start());
        start_config_httpd();
        return ESP_OK;
    }

    wifi_config_t wifi_cfg = { 0 };
    strncpy((char *)wifi_cfg.sta.ssid, s_cfg.ssid, sizeof(wifi_cfg.sta.ssid) - 1);
    strncpy((char *)wifi_cfg.sta.password, s_cfg.pass, sizeof(wifi_cfg.sta.password) - 1);
    wifi_cfg.sta.threshold.authmode = (s_cfg.pass[0] != '\0')
                                          ? WIFI_AUTH_WPA_WPA2_PSK
                                          : WIFI_AUTH_OPEN;

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_cfg));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE)); /* Disable Wi-Fi sleep for low-jitter voice */
    ESP_ERROR_CHECK(esp_wifi_start());
    start_config_httpd();

    ESP_LOGI(TAG, "Wi-Fi STA connecting to SSID: %s (gateway=%s)", s_cfg.ssid, s_cfg.ws_url);
    return ESP_OK;
}

bool wifi_ws_bridge_is_connected(void)
{
    return s_ws_connected && s_ws && esp_websocket_client_is_connected(s_ws);
}

bool wifi_ws_bridge_send_caller_audio(const uint8_t *pcm, size_t len)
{
    if (!wifi_ws_bridge_is_connected() || len == 0 || (len + 1) > sizeof(s_tx_buf) || !s_ws_tx_mux) {
        return false;
    }
    if (xSemaphoreTake(s_ws_tx_mux, pdMS_TO_TICKS(50)) != pdTRUE) {
        return false;
    }
    int sent = -1;
    if (wifi_ws_bridge_is_connected()) {
        s_tx_buf[0] = WS_FRAME_UPLINK_CALLER;
        memcpy(s_tx_buf + 1, pcm, len);
        sent = esp_websocket_client_send_bin(s_ws, (const char *)s_tx_buf, (int)(len + 1), pdMS_TO_TICKS(500));
    }
    xSemaphoreGive(s_ws_tx_mux);
    return sent > 0;
}

void wifi_ws_bridge_send_status(bool usb_mounted, bool spk_active, bool mic_active,
                                uint32_t spk_rms, uint32_t play_underruns,
                                uint32_t uac_sample_rate)
{
    if (!wifi_ws_bridge_is_connected() || !s_ws_tx_mux) {
        return;
    }
    wifi_ap_record_t ap = { 0 };
    int rssi = (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) ? ap.rssi : 0;

    char msg[288];
    int n = snprintf(msg, sizeof(msg),
                     "{\"type\":\"status\",\"board\":\"sticks3\",\"usb_mounted\":%s,"
                     "\"spk_active\":%s,\"mic_active\":%s,\"spk_rms\":%lu,"
                     "\"underruns\":%lu,\"uac_rate\":%lu,\"ip\":\"%s\",\"rssi\":%d}",
                     usb_mounted ? "true" : "false",
                     spk_active ? "true" : "false",
                     mic_active ? "true" : "false",
                     (unsigned long)spk_rms,
                     (unsigned long)play_underruns,
                     (unsigned long)uac_sample_rate,
                     s_sta_ip,
                     rssi);
    if (n > 0 && xSemaphoreTake(s_ws_tx_mux, pdMS_TO_TICKS(100)) == pdTRUE) {
        if (wifi_ws_bridge_is_connected()) {
            esp_websocket_client_send_text(s_ws, msg, n, pdMS_TO_TICKS(500));
        }
        xSemaphoreGive(s_ws_tx_mux);
    }
}
