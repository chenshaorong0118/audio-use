#pragma once

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Sends a USB HID Telephony Hook Switch state (true = off-hook/answer, false = on-hook/hangup) */
bool hid_telephony_set_hook(bool off_hook);

/* Sends a momentary Hook Switch pulse (toggle answer/hangup) */
bool hid_telephony_pulse_hook(void);

/* Sends a momentary Phone Mute pulse */
bool hid_telephony_toggle_mute(void);

/* Sends a Telephony Drop pulse (explicit hang-up, never answers) */
bool hid_telephony_drop(void);

/* Sends an Apple EarPods-style Consumer Play/Pause (0x0C/0xCD) center click (iOS answer/hangup) */
bool hid_telephony_center_click(void);

/* Cross-platform hang-up sequence: Consumer Play/Pause click (iOS) + Telephony Drop (Win/Mac/Teams) */
bool hid_telephony_hangup(void);

#ifdef __cplusplus
}
#endif
