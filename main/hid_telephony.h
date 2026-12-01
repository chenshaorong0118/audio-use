#pragma once

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Sends a USB HID Telephony Hook Switch state (true = off-hook/answer, false = on-hook/hangup) */
bool hid_telephony_set_hook(bool off_hook);

/* Sends a momentary Hook Switch pulse (toggle answer/hangup on iOS/Android/macOS/Windows) */
bool hid_telephony_pulse_hook(void);

/* Sends a momentary Phone Mute pulse */
bool hid_telephony_toggle_mute(void);

#ifdef __cplusplus
}
#endif
