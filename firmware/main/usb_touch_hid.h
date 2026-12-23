/* Dual-Profile USB OTG HID Stack (Profile A: Android Touch+Keys | Profile B: iOS Boot Kbd+Mouse+Consumer) */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "generated_persona.h"
#include "wire_proto.h"

/* Android Interface 0 (Digitizer Touch Screen) Report IDs */
#define TOCO_HID_REPORT_ID_TOUCH        0x01U
#define TOCO_HID_REPORT_ID_MAX_CONTACTS 0x02U

/* Android Interface 1 (Special Control Keys) Report IDs */
#define TOCO_ANDR_RID_SYS_CTRL          0x01U
#define TOCO_ANDR_RID_CONSUMER          0x02U

/* Bitmask returned in DONE.frames_played for TOCO_MSG_USB_WAKE / TOCO_MSG_USB_ACTION */
#define TOCO_USB_WAKE_FLAG_WAS_SUSPENDED     (1U << 0)
#define TOCO_USB_WAKE_FLAG_REMOTE_WAKEUP_EN  (1U << 1)
#define TOCO_USB_WAKE_FLAG_RESUME_SENT       (1U << 2)
#define TOCO_USB_WAKE_FLAG_RESUMED_OK        (1U << 3)
#define TOCO_USB_WAKE_FLAG_PRESS_OK          (1U << 4)
#define TOCO_USB_WAKE_FLAG_RELEASE_OK        (1U << 5)
#define TOCO_USB_WAKE_FLAG_USB_MOUNTED       (1U << 6)

typedef enum {
    TOCO_USB_WAKE_OK              = 0,
    TOCO_USB_WAKE_ERR_NOT_MOUNTED = 1,
    TOCO_USB_WAKE_ERR_RESUME_TMO  = 2,
    TOCO_USB_WAKE_ERR_HID_BUSY    = 3,
    TOCO_USB_WAKE_ERR_REPORT_FAIL = 4,
    TOCO_USB_WAKE_ERR_UNSUPPORTED = 5,
    TOCO_USB_WAKE_ERR_ABORTED     = 6,
} toco_usb_wake_rc_t;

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

toco_os_profile_t usb_hid_get_profile(void);
uint16_t usb_hid_get_vid(void);
uint16_t usb_hid_get_pid(void);
bool usb_hid_save_profile_nvs(toco_os_profile_t profile);

bool usb_touch_hid_is_mounted(void);
bool usb_touch_hid_is_ready(void);
bool usb_touch_hid_is_suspended(void);
bool usb_touch_hid_remote_wakeup_enabled(void);

/* Android Interface 0 Multi-Touch report (no-op in iOS profile) */
bool usb_touch_hid_send_report(const toco_hid_mt_report_t *report);

/* Async worker command handlers (validate immediately, reply ACK + DONE or ERR) */
void usb_hid_handle_wake(uint16_t seq);
void usb_hid_handle_action(uint16_t seq, const uint8_t *payload, uint16_t payload_len);
void usb_hid_handle_mouse(uint16_t seq, const uint8_t *payload, uint16_t payload_len);
void usb_hid_handle_key_combo(uint16_t seq, const uint8_t *payload, uint16_t payload_len);

/* Interrupt ongoing USB HID action/mouse move and release any held buttons/keys */
void usb_hid_abort(void);
