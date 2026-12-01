#include "hid_telephony.h"

#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "tusb.h"

static const char *TAG = "hid_tel";

#define TELEPHONY_REPORT_ID  1
#define BIT_HOOK_SWITCH      (1U << 0)
#define BIT_PHONE_MUTE       (1U << 1)

static bool s_hook_state = false;

static bool send_report(uint8_t bits)
{
    if (!tud_mounted() || !tud_hid_ready()) {
        ESP_LOGW(TAG, "HID not ready (mounted=%d)", (int)tud_mounted());
        return false;
    }
    return tud_hid_report(TELEPHONY_REPORT_ID, &bits, 1);
}

bool hid_telephony_set_hook(bool off_hook)
{
    s_hook_state = off_hook;
    uint8_t bits = off_hook ? BIT_HOOK_SWITCH : 0;
    ESP_LOGI(TAG, "set_hook=%d", (int)off_hook);
    return send_report(bits);
}

bool hid_telephony_pulse_hook(void)
{
    bool next = !s_hook_state;
    ESP_LOGI(TAG, "pulse_hook -> %d", (int)next);
    if (!send_report(BIT_HOOK_SWITCH)) {
        return false;
    }
    vTaskDelay(pdMS_TO_TICKS(120));
    s_hook_state = false;
    return send_report(0);
}

bool hid_telephony_toggle_mute(void)
{
    uint8_t base = s_hook_state ? BIT_HOOK_SWITCH : 0;
    ESP_LOGI(TAG, "toggle_mute");
    if (!send_report(base | BIT_PHONE_MUTE)) {
        return false;
    }
    vTaskDelay(pdMS_TO_TICKS(80));
    return send_report(base);
}
