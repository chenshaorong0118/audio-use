#include "hid_telephony.h"

#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "tusb.h"

static const char *TAG = "hid_tel";

#define TELEPHONY_REPORT_ID  1
#define CONSUMER_REPORT_ID   2

#define BIT_HOOK_SWITCH      (1U << 0)
#define BIT_PHONE_MUTE       (1U << 1)
#define BIT_DROP             (1U << 2)
#define BIT_PLAY_PAUSE       (1U << 0)

static bool s_hook_state = false;

static bool wait_and_send(uint8_t report_id, uint8_t bits)
{
    if (!tud_mounted()) {
        ESP_LOGW(TAG, "HID not mounted");
        return false;
    }
    for (int i = 0; i < 10 && !tud_hid_ready(); i++) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    if (!tud_hid_ready()) {
        ESP_LOGW(TAG, "HID endpoint busy (report_id=%u)", (unsigned)report_id);
        return false;
    }
    return tud_hid_report(report_id, &bits, 1);
}

bool hid_telephony_set_hook(bool off_hook)
{
    s_hook_state = off_hook;
    uint8_t bits = off_hook ? BIT_HOOK_SWITCH : 0;
    ESP_LOGI(TAG, "set_hook=%d", (int)off_hook);
    return wait_and_send(TELEPHONY_REPORT_ID, bits);
}

bool hid_telephony_pulse_hook(void)
{
    ESP_LOGI(TAG, "pulse_hook");
    if (!wait_and_send(TELEPHONY_REPORT_ID, BIT_HOOK_SWITCH)) {
        return false;
    }
    vTaskDelay(pdMS_TO_TICKS(120));
    s_hook_state = false;
    return wait_and_send(TELEPHONY_REPORT_ID, 0);
}

bool hid_telephony_toggle_mute(void)
{
    uint8_t base = s_hook_state ? BIT_HOOK_SWITCH : 0;
    ESP_LOGI(TAG, "toggle_mute");
    if (!wait_and_send(TELEPHONY_REPORT_ID, base | BIT_PHONE_MUTE)) {
        return false;
    }
    vTaskDelay(pdMS_TO_TICKS(80));
    return wait_and_send(TELEPHONY_REPORT_ID, base);
}

bool hid_telephony_drop(void)
{
    ESP_LOGI(TAG, "telephony_drop");
    if (!wait_and_send(TELEPHONY_REPORT_ID, BIT_DROP)) {
        return false;
    }
    vTaskDelay(pdMS_TO_TICKS(100));
    s_hook_state = false;
    return wait_and_send(TELEPHONY_REPORT_ID, 0);
}

bool hid_telephony_center_click(void)
{
    ESP_LOGI(TAG, "consumer_play_pause_click (iOS EarPods center button)");
    if (!wait_and_send(CONSUMER_REPORT_ID, BIT_PLAY_PAUSE)) {
        return false;
    }
    vTaskDelay(pdMS_TO_TICKS(120));
    return wait_and_send(CONSUMER_REPORT_ID, 0);
}

bool hid_telephony_hangup(void)
{
    ESP_LOGI(TAG, "cross-platform hangup: Consumer Play/Pause + Telephony Drop");
    bool ok1 = hid_telephony_center_click();
    vTaskDelay(pdMS_TO_TICKS(100));
    bool ok2 = hid_telephony_drop();
    return ok1 || ok2;
}
