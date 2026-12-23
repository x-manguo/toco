/* Single-interface USB OTG Multi-Touch Screen (Generic Open HID Touch Profile) */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "generated_persona.h"

#define TOCO_HID_REPORT_ID_TOUCH        0x01U
#define TOCO_HID_REPORT_ID_MAX_CONTACTS 0x02U

typedef struct __attribute__((packed)) {
    uint8_t  flags;       /* bit0: Tip Switch (0x42), bit1: In Range (0x32) */
    uint8_t  contact_id;  /* 0..9 */
    uint16_t x;           /* 0..TOCO_TOUCH_LOGICAL_MAX_X */
    uint16_t y;           /* 0..TOCO_TOUCH_LOGICAL_MAX_Y */
    uint8_t  pressure;    /* 0..255 */
    uint8_t  width;       /* 0..255 (0.01 cm) -> AXIS_TOUCH_MAJOR */
    uint8_t  height;      /* 0..255 (0.01 cm) -> AXIS_TOUCH_MINOR */
    uint8_t  reserved;    /* 0 */
} toco_hid_mt_slot_t;

typedef struct __attribute__((packed)) {
    toco_hid_mt_slot_t slots[TOCO_TOUCH_MAX_CONTACTS];
    uint16_t           scan_time;  /* 100 us units */
    uint8_t            count;      /* valid slots in this report (including lifting tip=0) */
} toco_hid_mt_report_t;

void usb_touch_hid_init(void);
bool usb_touch_hid_is_mounted(void);
bool usb_touch_hid_is_ready(void);
bool usb_touch_hid_send_report(const toco_hid_mt_report_t *report);
