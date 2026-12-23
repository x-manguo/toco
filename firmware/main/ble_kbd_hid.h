/* Core-0 NimBLE HOGP Keyboard (Generic Open HID Keyboard Profile) */
#pragma once

#include <stdint.h>
#include "wire_proto.h"

void ble_kbd_hid_init(void);
void ble_kbd_handle_key_seq(uint16_t seq, const uint8_t *payload, uint16_t payload_len);
void ble_kbd_handle_ctrl(uint16_t seq, const uint8_t *payload, uint16_t payload_len);
void ble_kbd_abort(void);
toco_ble_state_t ble_kbd_get_state(void);
