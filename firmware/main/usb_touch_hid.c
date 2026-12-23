#include "usb_touch_hid.h"

#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "esp_err.h"
#include "esp_rom_sys.h"
#include "esp_timer.h"
#include "nvs.h"
#include "tinyusb.h"
#include "class/hid/hid_device.h"
#include "touch_player.h"
#include "uart_transport.h"
#include "wire_proto.h"

#define LO16(v) ((uint8_t)((v) & 0xFFU))
#define HI16(v) ((uint8_t)(((v) >> 8) & 0xFFU))

#define TOCO_NVS_NS_USB_CFG      "usb_cfg"
#define TOCO_NVS_KEY_PROFILE     "profile"

/* Android HID instance indices */
#define ANDR_HID_ITF_TOUCH       0U
#define ANDR_HID_ITF_KEYS        1U

/* iOS HID instance indices */
#define IOS_HID_ITF_KBD          0U
#define IOS_HID_ITF_MOUSE        1U
#define IOS_HID_ITF_CONSUMER     2U

/* ============================================================================
 * 1. Report Descriptors (Strictly Isolated Between Android & iOS Profiles)
 * ============================================================================ */

/* Each Finger Logical Collection encodes strictly 10 bytes:
 *   byte 0: tip(1b) + in_range(1b) + pad(6b)
 *   byte 1: contact_id(8b)
 *   byte 2..3: X (16b, SI cm * 10^-2)
 *   byte 4..5: Y (16b, SI cm * 10^-2)
 *   byte 6: tip_pressure (8b)
 *   byte 7..8: width(8b), height(8b) (SI cm * 10^-2)
 *   byte 9: reserved pad (8b)
 */
#define TOCO_MT_FINGER_DESC()                                                                   \
    0x05, 0x0D,                                   /* Usage Page (Digitizers) */                 \
    0x09, 0x22,                                   /* Usage (Finger) */                          \
    0xA1, 0x02,                                   /* Collection (Logical) */                    \
    0x09, 0x42,                                   /*   Usage (Tip Switch) */                    \
    0x09, 0x32,                                   /*   Usage (In Range) */                      \
    0x15, 0x00,                                   /*   Logical Minimum (0) */                   \
    0x25, 0x01,                                   /*   Logical Maximum (1) */                   \
    0x35, 0x00,                                   /*   Physical Minimum (0) */                  \
    0x45, 0x01,                                   /*   Physical Maximum (1) */                  \
    0x55, 0x00,                                   /*   Unit Exponent (0) */                     \
    0x65, 0x00,                                   /*   Unit (None) */                           \
    0x75, 0x01,                                   /*   Report Size (1) */                       \
    0x95, 0x02,                                   /*   Report Count (2) */                      \
    0x81, 0x02,                                   /*   Input (Data,Var,Abs) */                  \
    0x95, 0x06,                                   /*   Report Count (6) */                      \
    0x81, 0x03,                                   /*   Input (Const,Var,Abs) */                 \
    0x09, 0x51,                                   /*   Usage (Contact Identifier) */            \
    0x26, 0xFF, 0x00,                             /*   Logical Maximum (255) */                 \
    0x46, 0xFF, 0x00,                             /*   Physical Maximum (255) */                \
    0x75, 0x08,                                   /*   Report Size (8) */                       \
    0x95, 0x01,                                   /*   Report Count (1) */                      \
    0x81, 0x02,                                   /*   Input (Data,Var,Abs) */                  \
    0x05, 0x01,                                   /*   Usage Page (Generic Desktop) */          \
    0x09, 0x30,                                   /*   Usage (X) */                             \
    0x15, 0x00,                                   /*   Logical Minimum (0) */                   \
    0x26, LO16(TOCO_TOUCH_LOGICAL_MAX_X), HI16(TOCO_TOUCH_LOGICAL_MAX_X),                       \
    0x35, 0x00,                                   /*   Physical Minimum (0) */                  \
    0x46, LO16(TOCO_TOUCH_PHYSICAL_W_001CM), HI16(TOCO_TOUCH_PHYSICAL_W_001CM),                 \
    0x55, 0x0E,                                   /*   Unit Exponent (-2) */                    \
    0x65, 0x11,                                   /*   Unit (SI Linear: cm) */                  \
    0x75, 0x10,                                   /*   Report Size (16) */                      \
    0x95, 0x01,                                   /*   Report Count (1) */                      \
    0x81, 0x02,                                   /*   Input (Data,Var,Abs) */                  \
    0x09, 0x31,                                   /*   Usage (Y) */                             \
    0x26, LO16(TOCO_TOUCH_LOGICAL_MAX_Y), HI16(TOCO_TOUCH_LOGICAL_MAX_Y),                       \
    0x46, LO16(TOCO_TOUCH_PHYSICAL_H_001CM), HI16(TOCO_TOUCH_PHYSICAL_H_001CM),                 \
    0x81, 0x02,                                   /*   Input (Data,Var,Abs) */                  \
    0x05, 0x0D,                                   /*   Usage Page (Digitizers) */               \
    0x09, 0x30,                                   /*   Usage (Tip Pressure) */                  \
    0x26, 0xFF, 0x00,                             /*   Logical Maximum (255) */                 \
    0x46, 0xFF, 0x00,                             /*   Physical Maximum (255) */                \
    0x55, 0x00,                                   /*   Unit Exponent (0) */                     \
    0x65, 0x00,                                   /*   Unit (None) */                           \
    0x75, 0x08,                                   /*   Report Size (8) */                       \
    0x95, 0x01,                                   /*   Report Count (1) */                      \
    0x81, 0x02,                                   /*   Input (Data,Var,Abs) */                  \
    0x09, 0x48,                                   /*   Usage (Width) */                         \
    0x09, 0x49,                                   /*   Usage (Height) */                        \
    0x55, 0x0E,                                   /*   Unit Exponent (-2) */                    \
    0x65, 0x11,                                   /*   Unit (SI Linear: cm) */                  \
    0x95, 0x02,                                   /*   Report Count (2) */                      \
    0x81, 0x02,                                   /*   Input (Data,Var,Abs) */                  \
    0x55, 0x00,                                   /*   Unit Exponent (0) */                     \
    0x65, 0x00,                                   /*   Unit (None) */                           \
    0x95, 0x01,                                   /*   Report Count (1) */                      \
    0x81, 0x03,                                   /*   Input (Const,Var,Abs) */                 \
    0xC0                                          /* End Collection (Logical) */

/* Profile A (ANDROID) Interface 0: Pure 0x0D Digitizer Multi-Touch Screen */
static const uint8_t s_hid_desc_android_touch[] = {
    0x05, 0x0D,                                   /* Usage Page (Digitizers) */
    0x09, 0x04,                                   /* Usage (Touch Screen) */
    0xA1, 0x01,                                   /* Collection (Application) */
    0x85, TOCO_HID_REPORT_ID_TOUCH,               /*   Report ID (1) */
#if TOCO_TOUCH_MAX_CONTACTS >= 1
    TOCO_MT_FINGER_DESC(),
#endif
#if TOCO_TOUCH_MAX_CONTACTS >= 2
    TOCO_MT_FINGER_DESC(),
#endif
#if TOCO_TOUCH_MAX_CONTACTS >= 3
    TOCO_MT_FINGER_DESC(),
#endif
#if TOCO_TOUCH_MAX_CONTACTS >= 4
    TOCO_MT_FINGER_DESC(),
#endif
#if TOCO_TOUCH_MAX_CONTACTS >= 5
    TOCO_MT_FINGER_DESC(),
#endif
    0x05, 0x0D,                                   /*   Usage Page (Digitizers) */
    0x09, 0x56,                                   /*   Usage (Scan Time) */
    0x15, 0x00,                                   /*   Logical Minimum (0) */
    0x27, 0xFF, 0xFF, 0x00, 0x00,                 /*   Logical Maximum (65535) */
    0x35, 0x00,                                   /*   Physical Minimum (0) */
    0x47, 0xFF, 0xFF, 0x00, 0x00,                 /*   Physical Maximum (65535) */
    0x55, 0x0C,                                   /*   Unit Exponent (-4 -> 100 us) */
    0x66, 0x01, 0x10,                             /*   Unit (SI Time: Seconds) */
    0x75, 0x10,                                   /*   Report Size (16) */
    0x95, 0x01,                                   /*   Report Count (1) */
    0x81, 0x02,                                   /*   Input (Data,Var,Abs) */
    0x09, 0x54,                                   /*   Usage (Contact Count) */
    0x25, TOCO_TOUCH_MAX_CONTACTS,                /*   Logical Maximum (MAX_CONTACTS) */
    0x45, TOCO_TOUCH_MAX_CONTACTS,                /*   Physical Maximum (MAX_CONTACTS) */
    0x55, 0x00,                                   /*   Unit Exponent (0) */
    0x65, 0x00,                                   /*   Unit (None) */
    0x75, 0x08,                                   /*   Report Size (8) */
    0x95, 0x01,                                   /*   Report Count (1) */
    0x81, 0x02,                                   /*   Input (Data,Var,Abs) */
    0x85, TOCO_HID_REPORT_ID_MAX_CONTACTS,        /*   Report ID (2) */
    0x09, 0x55,                                   /*   Usage (Contact Count Maximum) */
    0x25, 0x0A,                                   /*   Logical Maximum (10) */
    0x75, 0x08,                                   /*   Report Size (8) */
    0x95, 0x01,                                   /*   Report Count (1) */
    0xB1, 0x02,                                   /*   Feature (Data,Var,Abs) */
    0xC0                                          /* End Collection (Touch Screen) */
};

/* Profile A (ANDROID) Interface 1: Special Control Keys (System Control + Discrete Consumer Control)
 * - STRICTLY ZERO Usage Page 0x07 Keyboard and ZERO Mouse -> Android keeps soft keyboard enabled!
 * - Discrete 8-bit Consumer bitfield avoids Usage 0x00E0 (ABS_VOLUME), preventing Android EventHub
 *   from falsely tagging the device as JOYSTICK | DPAD! */
static const uint8_t s_hid_desc_android_keys[] = {
    /* Report ID 1: System Control (Array 1..3: 0x01=Power, 0x02=Sleep, 0x03=Wake, 0x00=Release) */
    TUD_HID_REPORT_DESC_SYSTEM_CONTROL(HID_REPORT_ID(TOCO_ANDR_RID_SYS_CTRL)),

    /* Report ID 2: Discrete Consumer Control (8-bit bitfield, 1 byte) */
    0x05, 0x0C,                                   /* Usage Page (Consumer) */
    0x09, 0x01,                                   /* Usage (Consumer Control) */
    0xA1, 0x01,                                   /* Collection (Application) */
    0x85, TOCO_ANDR_RID_CONSUMER,                 /*   Report ID (2) */
    0x15, 0x00,                                   /*   Logical Minimum (0) */
    0x25, 0x01,                                   /*   Logical Maximum (1) */
    0x75, 0x01,                                   /*   Report Size (1) */
    0x95, 0x08,                                   /*   Report Count (8) */
    0x0A, 0x23, 0x02,                             /*   bit0: AC Home (0x0223) */
    0x0A, 0x24, 0x02,                             /*   bit1: AC Back (0x0224) */
    0x09, 0xE9,                                   /*   bit2: Volume Increment (0x00E9) */
    0x09, 0xEA,                                   /*   bit3: Volume Decrement (0x00EA) */
    0x09, 0xE2,                                   /*   bit4: Mute (0x00E2) */
    0x09, 0xCD,                                   /*   bit5: Play/Pause (0x00CD) */
    0x09, 0x40,                                   /*   bit6: Menu (0x0040) */
    0x0A, 0x21, 0x02,                             /*   bit7: AC Search (0x0221) */
    0x81, 0x02,                                   /*   Input (Data,Var,Abs) */
    0xC0                                          /* End Collection */
};

/* Profile B (IOS) Interface 0: Standard Boot Keyboard (no Report ID, 8B report) */
static const uint8_t s_hid_desc_ios_kbd[] = {
    TUD_HID_REPORT_DESC_KEYBOARD()
};

/* Profile B (IOS) Interface 1: Standard Boot Mouse + Wheel + Pan (no Report ID, 5B report) */
static const uint8_t s_hid_desc_ios_mouse[] = {
    TUD_HID_REPORT_DESC_MOUSE()
};

/* Profile B (IOS) Interface 2: Consumer Control (no Report ID, 2B LE 16-bit Usage) */
static const uint8_t s_hid_desc_ios_consumer[] = {
    TUD_HID_REPORT_DESC_CONSUMER()
};

/* ============================================================================
 * 2. Device, Configuration, and String Descriptors per Profile
 * ============================================================================ */

static const tusb_desc_device_t s_dev_desc_android = {
    .bLength            = sizeof(tusb_desc_device_t),
    .bDescriptorType    = TUSB_DESC_DEVICE,
    .bcdUSB             = 0x0200,
    .bDeviceClass       = 0x00,
    .bDeviceSubClass    = 0x00,
    .bDeviceProtocol    = 0x00,
    .bMaxPacketSize0    = CFG_TUD_ENDPOINT0_SIZE,
    .idVendor           = TOCO_USB_VID,
    .idProduct          = TOCO_USB_ANDROID_PID,
    .bcdDevice          = TOCO_USB_BCD_DEVICE,
    .iManufacturer      = 0x01,
    .iProduct           = 0x02,
    .iSerialNumber      = 0x03,
    .bNumConfigurations = 0x01,
};

#define TOCO_ANDROID_CFG_LEN (TUD_CONFIG_DESC_LEN + (2U * TUD_HID_DESC_LEN))

static const uint8_t s_cfg_desc_android[] = {
    /* 1 config, 2 HID interfaces, Remote Wakeup (0xA0), 100mA */
    TUD_CONFIG_DESCRIPTOR(1, 2, 0, TOCO_ANDROID_CFG_LEN, TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),
    /* ITF 0: 0x0D Digitizer Touch Screen (SubClass=0, Protocol=0, EP 0x81, 64B, 2ms) */
    TUD_HID_DESCRIPTOR(
        ANDR_HID_ITF_TOUCH,
        0,
        HID_ITF_PROTOCOL_NONE,
        sizeof(s_hid_desc_android_touch),
        0x81,
        64,
        TOCO_TOUCH_POLL_INTERVAL_MS
    ),
    /* ITF 1: System Control + Consumer Control (SubClass=0, Protocol=0, EP 0x82, 8B, 8ms) */
    TUD_HID_DESCRIPTOR(
        ANDR_HID_ITF_KEYS,
        0,
        HID_ITF_PROTOCOL_NONE,
        sizeof(s_hid_desc_android_keys),
        0x82,
        8,
        8
    ),
};

static const char *s_str_desc_android[] = {
    (const char[]){0x09, 0x04}, /* 0: English (US) */
    TOCO_USB_MANUFACTURER,      /* 1: Manufacturer */
    TOCO_USB_PRODUCT,           /* 2: Product */
    TOCO_USB_SERIAL,            /* 3: Serial */
};

static const tusb_desc_device_t s_dev_desc_ios = {
    .bLength            = sizeof(tusb_desc_device_t),
    .bDescriptorType    = TUSB_DESC_DEVICE,
    .bcdUSB             = 0x0200,
    .bDeviceClass       = 0x00,
    .bDeviceSubClass    = 0x00,
    .bDeviceProtocol    = 0x00,
    .bMaxPacketSize0    = CFG_TUD_ENDPOINT0_SIZE,
    .idVendor           = TOCO_USB_IOS_VID,
    .idProduct          = TOCO_USB_IOS_PID,
    .bcdDevice          = TOCO_USB_IOS_BCD_DEVICE,
    .iManufacturer      = 0x01,
    .iProduct           = 0x02,
    .iSerialNumber      = 0x03,
    .bNumConfigurations = 0x01,
};

#define TOCO_IOS_CFG_LEN (TUD_CONFIG_DESC_LEN + (3U * TUD_HID_DESC_LEN))

static const uint8_t s_cfg_desc_ios[] = {
    /* 1 config, 3 HID interfaces, Remote Wakeup (0xA0), 100mA; bInterval=8ms (125Hz) */
    TUD_CONFIG_DESCRIPTOR(1, 3, 0, TOCO_IOS_CFG_LEN, TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),
    /* ITF 0: Boot Keyboard (SubClass=1, Protocol=1, EP 0x81, 8B, 8ms) */
    TUD_HID_DESCRIPTOR(
        IOS_HID_ITF_KBD,
        0,
        HID_ITF_PROTOCOL_KEYBOARD,
        sizeof(s_hid_desc_ios_kbd),
        0x81,
        8,
        8
    ),
    /* ITF 1: Boot Mouse + Wheel (SubClass=1, Protocol=2, EP 0x82, 8B, 8ms) */
    TUD_HID_DESCRIPTOR(
        IOS_HID_ITF_MOUSE,
        0,
        HID_ITF_PROTOCOL_MOUSE,
        sizeof(s_hid_desc_ios_mouse),
        0x82,
        8,
        8
    ),
    /* ITF 2: Consumer Control (SubClass=0, Protocol=0, EP 0x83, 8B, 8ms) */
    TUD_HID_DESCRIPTOR(
        IOS_HID_ITF_CONSUMER,
        0,
        HID_ITF_PROTOCOL_NONE,
        sizeof(s_hid_desc_ios_consumer),
        0x83,
        8,
        8
    ),
};

static const char *s_str_desc_ios[] = {
    (const char[]){0x09, 0x04}, /* 0: English (US) */
    TOCO_USB_IOS_MANUFACTURER,  /* 1: Manufacturer */
    TOCO_USB_IOS_PRODUCT,       /* 2: Product */
    TOCO_USB_IOS_SERIAL,        /* 3: Serial */
};

/* ============================================================================
 * 3. Runtime State, NVS Persistence, and TinyUSB Callbacks
 * ============================================================================ */

static toco_os_profile_t s_active_profile = TOCO_OS_PROFILE_ANDROID;
static volatile bool s_usb_mounted = false;
static volatile bool s_usb_suspended = false;
static volatile bool s_remote_wakeup_en = false;
static volatile bool s_usb_abort = false;

static QueueHandle_t s_hid_job_queue = NULL;
static uint32_t s_rng = 0x5A17C391U;

static uint32_t next_rng(void) {
    uint32_t x = s_rng ^ (uint32_t)(esp_timer_get_time() & 0xFFFFFFFFULL);
    if (x == 0) x = 0x9E3779B9U;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    s_rng = x;
    return x;
}

static uint16_t pick_natural_hold_ms(uint16_t requested_ms) {
    if (requested_ms == 0) {
        /* 55..80 ms natural human press duration */
        return (uint16_t)(55U + (next_rng() % 26U));
    }
    if (requested_ms < 20U) return 20U;
    if (requested_ms > 5000U) return 5000U;
    return requested_ms;
}

static toco_os_profile_t load_profile_from_nvs(void) {
    nvs_handle_t h;
    uint8_t val = (uint8_t)TOCO_OS_PROFILE_ANDROID;
    if (nvs_open(TOCO_NVS_NS_USB_CFG, NVS_READONLY, &h) == ESP_OK) {
        if (nvs_get_u8(h, TOCO_NVS_KEY_PROFILE, &val) != ESP_OK) {
            val = (uint8_t)TOCO_OS_PROFILE_ANDROID;
        }
        nvs_close(h);
    }
    return (val == (uint8_t)TOCO_OS_PROFILE_IOS) ? TOCO_OS_PROFILE_IOS : TOCO_OS_PROFILE_ANDROID;
}

bool usb_hid_save_profile_nvs(toco_os_profile_t profile) {
    nvs_handle_t h;
    if (nvs_open(TOCO_NVS_NS_USB_CFG, NVS_READWRITE, &h) != ESP_OK) {
        return false;
    }
    esp_err_t e1 = nvs_set_u8(h, TOCO_NVS_KEY_PROFILE, (uint8_t)profile);
    esp_err_t e2 = (e1 == ESP_OK) ? nvs_commit(h) : e1;
    nvs_close(h);
    return (e2 == ESP_OK);
}

toco_os_profile_t usb_hid_get_profile(void) {
    return s_active_profile;
}

uint16_t usb_hid_get_vid(void) {
    return (s_active_profile == TOCO_OS_PROFILE_IOS) ? TOCO_USB_IOS_VID : TOCO_USB_VID;
}

uint16_t usb_hid_get_pid(void) {
    return (s_active_profile == TOCO_OS_PROFILE_IOS) ? TOCO_USB_IOS_PID : TOCO_USB_ANDROID_PID;
}

uint8_t const *tud_hid_descriptor_report_cb(uint8_t instance) {
    if (s_active_profile == TOCO_OS_PROFILE_IOS) {
        switch (instance) {
            case IOS_HID_ITF_KBD:      return s_hid_desc_ios_kbd;
            case IOS_HID_ITF_MOUSE:    return s_hid_desc_ios_mouse;
            case IOS_HID_ITF_CONSUMER: return s_hid_desc_ios_consumer;
            default:                   return NULL;
        }
    }
    switch (instance) {
        case ANDR_HID_ITF_TOUCH: return s_hid_desc_android_touch;
        case ANDR_HID_ITF_KEYS:  return s_hid_desc_android_keys;
        default:                 return NULL;
    }
}

uint16_t tud_hid_get_report_cb(
    uint8_t instance,
    uint8_t report_id,
    hid_report_type_t report_type,
    uint8_t *buffer,
    uint16_t reqlen
) {
    if (s_active_profile == TOCO_OS_PROFILE_ANDROID &&
        instance == ANDR_HID_ITF_TOUCH &&
        report_type == HID_REPORT_TYPE_FEATURE &&
        report_id == TOCO_HID_REPORT_ID_MAX_CONTACTS) {
        if (reqlen >= 1) {
            buffer[0] = (uint8_t)TOCO_TOUCH_MAX_CONTACTS;
            return 1;
        }
    }
    return 0;
}

void tud_hid_set_report_cb(
    uint8_t instance,
    uint8_t report_id,
    hid_report_type_t report_type,
    uint8_t const *buffer,
    uint16_t bufsize
) {
    (void)instance;
    (void)report_id;
    (void)report_type;
    (void)buffer;
    (void)bufsize;
}

void tud_mount_cb(void) {
    s_usb_mounted = true;
    s_usb_suspended = false;
    uart_send_event(TOCO_EVT_USB_MOUNTED, (uint32_t)s_active_profile);
}

void tud_umount_cb(void) {
    s_usb_mounted = false;
    s_usb_suspended = false;
    s_remote_wakeup_en = false;
    uart_send_event(TOCO_EVT_USB_UNMOUNTED, (uint32_t)s_active_profile);
}

void tud_suspend_cb(bool remote_wakeup_en) {
    s_usb_suspended = true;
    s_remote_wakeup_en = remote_wakeup_en;
    uart_send_event(TOCO_EVT_USB_SUSPENDED, remote_wakeup_en ? 1U : 0U);
}

void tud_resume_cb(void) {
    s_usb_suspended = false;
    uart_send_event(TOCO_EVT_USB_RESUMED, s_remote_wakeup_en ? 1U : 0U);
}

bool usb_touch_hid_is_mounted(void) {
    return s_usb_mounted && tud_mounted();
}

bool usb_touch_hid_is_ready(void) {
    return usb_touch_hid_is_mounted() && tud_hid_n_ready(0);
}

bool usb_touch_hid_is_suspended(void) {
    return s_usb_suspended || tud_suspended();
}

bool usb_touch_hid_remote_wakeup_enabled(void) {
    return s_remote_wakeup_en;
}

bool usb_touch_hid_send_report(const toco_hid_mt_report_t *report) {
    if (s_active_profile != TOCO_OS_PROFILE_ANDROID || !usb_touch_hid_is_mounted()) {
        return false;
    }
    int spins = 0;
    while (!tud_hid_n_ready(ANDR_HID_ITF_TOUCH) && spins < 40) {
        esp_rom_delay_us(100);
        spins++;
    }
    if (!tud_hid_n_ready(ANDR_HID_ITF_TOUCH)) {
        return false;
    }
    return tud_hid_n_report(ANDR_HID_ITF_TOUCH, TOCO_HID_REPORT_ID_TOUCH, report, sizeof(toco_hid_mt_report_t));
}

/* ============================================================================
 * 4. Shared USB Remote Wakeup & Endpoint Helpers
 * ============================================================================ */

static toco_usb_wake_rc_t usb_ensure_bus_active(uint16_t *flags_io) {
    bool mounted = usb_touch_hid_is_mounted();
    if (mounted) {
        *flags_io |= TOCO_USB_WAKE_FLAG_USB_MOUNTED;
    }
    if (!mounted && !usb_touch_hid_is_suspended()) {
        return TOCO_USB_WAKE_ERR_NOT_MOUNTED;
    }
    if (usb_touch_hid_is_suspended()) {
        *flags_io |= TOCO_USB_WAKE_FLAG_WAS_SUSPENDED;
        if (s_remote_wakeup_en) {
            *flags_io |= TOCO_USB_WAKE_FLAG_REMOTE_WAKEUP_EN;
        }
        if (tud_remote_wakeup()) {
            *flags_io |= TOCO_USB_WAKE_FLAG_RESUME_SENT;
        }
        int64_t r0 = esp_timer_get_time();
        while (usb_touch_hid_is_suspended() && ((esp_timer_get_time() - r0) < 250000LL)) {
            if (s_usb_abort) {
                return TOCO_USB_WAKE_ERR_ABORTED;
            }
            vTaskDelay(pdMS_TO_TICKS(5));
        }
        if (usb_touch_hid_is_suspended()) {
            return TOCO_USB_WAKE_ERR_RESUME_TMO;
        }
        *flags_io |= TOCO_USB_WAKE_FLAG_RESUMED_OK;
        /* Brief recovery margin for host USB HID driver after SOF resumes */
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    return TOCO_USB_WAKE_OK;
}

static bool wait_hid_n_ready(uint8_t instance, uint32_t timeout_ms) {
    int64_t t0 = esp_timer_get_time();
    int64_t limit_us = (int64_t)timeout_ms * 1000LL;
    while (!tud_hid_n_ready(instance)) {
        if (s_usb_abort) {
            return false;
        }
        if ((esp_timer_get_time() - t0) >= limit_us) {
            return false;
        }
        vTaskDelay(pdMS_TO_TICKS(2));
    }
    return true;
}

static bool sleep_abortable_ms(uint32_t ms) {
    if (ms == 0) {
        return !s_usb_abort;
    }
    int64_t target = esp_timer_get_time() + ((int64_t)ms * 1000LL);
    while (true) {
        if (s_usb_abort) {
            return false;
        }
        int64_t rem = target - esp_timer_get_time();
        if (rem <= 0) {
            return true;
        }
        vTaskDelay(pdMS_TO_TICKS((rem > 10000LL) ? 10U : 1U));
    }
}

static bool send_ios_mouse_pkt(uint8_t buttons, int8_t dx, int8_t dy, int8_t wheel, int8_t pan) {
    if (!wait_hid_n_ready(IOS_HID_ITF_MOUSE, 60U)) {
        return false;
    }
    if (tud_hid_n_get_protocol(IOS_HID_ITF_MOUSE) == HID_PROTOCOL_BOOT) {
        uint8_t boot_pkt[3] = {buttons, (uint8_t)dx, (uint8_t)dy};
        return tud_hid_n_report(IOS_HID_ITF_MOUSE, 0, boot_pkt, sizeof(boot_pkt));
    }
    return tud_hid_n_mouse_report(IOS_HID_ITF_MOUSE, 0, buttons, dx, dy, wheel, pan);
}

static void release_all_hid_inputs(void) {
    if (!usb_touch_hid_is_mounted() || usb_touch_hid_is_suspended()) {
        return;
    }
    if (s_active_profile == TOCO_OS_PROFILE_IOS) {
        uint8_t kbd0[6] = {0};
        uint16_t c0 = 0;
        if (tud_hid_n_ready(IOS_HID_ITF_KBD)) {
            tud_hid_n_keyboard_report(IOS_HID_ITF_KBD, 0, 0, kbd0);
        }
        if (tud_hid_n_ready(IOS_HID_ITF_MOUSE)) {
            tud_hid_n_mouse_report(IOS_HID_ITF_MOUSE, 0, 0, 0, 0, 0, 0);
        }
        if (tud_hid_n_ready(IOS_HID_ITF_CONSUMER)) {
            tud_hid_n_report(IOS_HID_ITF_CONSUMER, 0, &c0, sizeof(c0));
        }
    } else {
        uint8_t s0 = 0;
        uint8_t c0 = 0;
        if (tud_hid_n_ready(ANDR_HID_ITF_KEYS)) {
            tud_hid_n_report(ANDR_HID_ITF_KEYS, TOCO_ANDR_RID_SYS_CTRL, &s0, 1);
            vTaskDelay(pdMS_TO_TICKS(5));
        }
        if (tud_hid_n_ready(ANDR_HID_ITF_KEYS)) {
            tud_hid_n_report(ANDR_HID_ITF_KEYS, TOCO_ANDR_RID_CONSUMER, &c0, 1);
        }
    }
}

/* ============================================================================
 * 5. Unified Action Execution (Android & iOS) + iOS Mouse/Keyboard Primitives
 * ============================================================================ */

static bool is_action_supported(toco_os_profile_t prof, toco_usb_action_t act) {
    if (prof == TOCO_OS_PROFILE_ANDROID) {
        switch (act) {
            case TOCO_USB_ACT_WAKE:
            case TOCO_USB_ACT_SLEEP:
            case TOCO_USB_ACT_HOME:
            case TOCO_USB_ACT_BACK:
            case TOCO_USB_ACT_VOL_UP:
            case TOCO_USB_ACT_VOL_DOWN:
            case TOCO_USB_ACT_POWER_MENU:
                return true;
            default:
                return false;
        }
    }
    /* IOS profile */
    switch (act) {
        case TOCO_USB_ACT_WAKE:
        case TOCO_USB_ACT_SLEEP:
        case TOCO_USB_ACT_HOME:
        case TOCO_USB_ACT_VOL_UP:
        case TOCO_USB_ACT_VOL_DOWN:
        case TOCO_USB_ACT_MENU:
            return true;
        default:
            return false;
    }
}

static toco_usb_wake_rc_t exec_usb_action(toco_usb_action_t action, uint16_t *flags_out) {
    uint16_t flags = 0;
    if (!is_action_supported(s_active_profile, action)) {
        *flags_out = 0;
        return TOCO_USB_WAKE_ERR_UNSUPPORTED;
    }

    toco_usb_wake_rc_t rc = usb_ensure_bus_active(&flags);
    if (rc != TOCO_USB_WAKE_OK) {
        *flags_out = flags;
        return rc;
    }

    bool ok1 = false;
    bool ok2 = false;

    if (s_active_profile == TOCO_OS_PROFILE_ANDROID) {
        if (!wait_hid_n_ready(ANDR_HID_ITF_KEYS, 100U)) {
            *flags_out = flags;
            return TOCO_USB_WAKE_ERR_HID_BUSY;
        }
        if (action == TOCO_USB_ACT_WAKE || action == TOCO_USB_ACT_SLEEP || action == TOCO_USB_ACT_POWER_MENU) {
            /* System Control Array encoding: 0x01=Power, 0x02=Sleep, 0x03=Wake, 0x00=Release */
            uint8_t val = (action == TOCO_USB_ACT_WAKE) ? 0x03U : ((action == TOCO_USB_ACT_SLEEP) ? 0x02U : 0x01U);
            uint8_t rel = 0x00U;
            uint32_t hold_ms = (action == TOCO_USB_ACT_POWER_MENU) ? 600U : 45U;
            ok1 = tud_hid_n_report(ANDR_HID_ITF_KEYS, TOCO_ANDR_RID_SYS_CTRL, &val, 1);
            if (ok1) flags |= TOCO_USB_WAKE_FLAG_PRESS_OK;
            sleep_abortable_ms(hold_ms);
            wait_hid_n_ready(ANDR_HID_ITF_KEYS, 50U);
            ok2 = tud_hid_n_report(ANDR_HID_ITF_KEYS, TOCO_ANDR_RID_SYS_CTRL, &rel, 1);
            if (ok2) flags |= TOCO_USB_WAKE_FLAG_RELEASE_OK;
        } else {
            uint8_t bits = 0;
            switch (action) {
                case TOCO_USB_ACT_HOME:     bits = (1U << 0); break; /* AC Home */
                case TOCO_USB_ACT_BACK:     bits = (1U << 1); break; /* AC Back */
                case TOCO_USB_ACT_VOL_UP:   bits = (1U << 2); break; /* Vol+ */
                case TOCO_USB_ACT_VOL_DOWN: bits = (1U << 3); break; /* Vol- */
                default:                    bits = 0;         break;
            }
            uint8_t rel = 0;
            ok1 = tud_hid_n_report(ANDR_HID_ITF_KEYS, TOCO_ANDR_RID_CONSUMER, &bits, 1);
            if (ok1) flags |= TOCO_USB_WAKE_FLAG_PRESS_OK;
            sleep_abortable_ms(pick_natural_hold_ms(0));
            wait_hid_n_ready(ANDR_HID_ITF_KEYS, 50U);
            ok2 = tud_hid_n_report(ANDR_HID_ITF_KEYS, TOCO_ANDR_RID_CONSUMER, &rel, 1);
            if (ok2) flags |= TOCO_USB_WAKE_FLAG_RELEASE_OK;
        }
    } else {
        /* IOS Profile */
        if (action == TOCO_USB_ACT_WAKE || action == TOCO_USB_ACT_HOME) {
            if (!wait_hid_n_ready(IOS_HID_ITF_KBD, 100U)) {
                *flags_out = flags;
                return TOCO_USB_WAKE_ERR_HID_BUSY;
            }
            uint8_t mod = (action == TOCO_USB_ACT_WAKE) ? 0x01U : 0x08U; /* Left Ctrl vs Left GUI (Cmd) */
            uint8_t keys[6] = {0};
            uint8_t zero[6] = {0};
            if (action == TOCO_USB_ACT_HOME) {
                keys[0] = 0x0BU; /* 'H' -> Cmd + H */
            }
            uint32_t hold_ms = (action == TOCO_USB_ACT_WAKE) ? 45U : pick_natural_hold_ms(0);
            ok1 = tud_hid_n_keyboard_report(IOS_HID_ITF_KBD, 0, mod, keys);
            if (ok1) flags |= TOCO_USB_WAKE_FLAG_PRESS_OK;
            sleep_abortable_ms(hold_ms);
            wait_hid_n_ready(IOS_HID_ITF_KBD, 50U);
            ok2 = tud_hid_n_keyboard_report(IOS_HID_ITF_KBD, 0, 0, zero);
            if (ok2) flags |= TOCO_USB_WAKE_FLAG_RELEASE_OK;
        } else {
            if (!wait_hid_n_ready(IOS_HID_ITF_CONSUMER, 100U)) {
                *flags_out = flags;
                return TOCO_USB_WAKE_ERR_HID_BUSY;
            }
            uint16_t usage = 0;
            switch (action) {
                case TOCO_USB_ACT_SLEEP:    usage = 0x019EU; break; /* AL Terminal Lock */
                case TOCO_USB_ACT_MENU:     usage = 0x0040U; break; /* Menu / Home fallback */
                case TOCO_USB_ACT_VOL_UP:   usage = 0x00E9U; break;
                case TOCO_USB_ACT_VOL_DOWN: usage = 0x00EAU; break;
                default:                    usage = 0;       break;
            }
            uint16_t rel = 0;
            uint32_t hold_ms = (action == TOCO_USB_ACT_SLEEP) ? 45U : pick_natural_hold_ms(0);
            ok1 = tud_hid_n_report(IOS_HID_ITF_CONSUMER, 0, &usage, 2);
            if (ok1) flags |= TOCO_USB_WAKE_FLAG_PRESS_OK;
            sleep_abortable_ms(hold_ms);
            wait_hid_n_ready(IOS_HID_ITF_CONSUMER, 50U);
            ok2 = tud_hid_n_report(IOS_HID_ITF_CONSUMER, 0, &rel, 2);
            if (ok2) flags |= TOCO_USB_WAKE_FLAG_RELEASE_OK;
        }
    }

    *flags_out = flags;
    if (s_usb_abort) {
        return TOCO_USB_WAKE_ERR_ABORTED;
    }
    return (ok1 && ok2) ? TOCO_USB_WAKE_OK : TOCO_USB_WAKE_ERR_REPORT_FAIL;
}

/* Rate-limited micro-step interpolation keeping displacement inside iOS linear low-speed zone */
static toco_usb_wake_rc_t ios_mouse_move_interp(
    int32_t dx_total,
    int32_t dy_total,
    uint8_t max_step,
    uint8_t step_ms,
    uint8_t buttons,
    uint16_t *frames_sent_io
) {
    if (max_step == 0) max_step = 5U;
    if (max_step > 12U) max_step = 12U;
    if (step_ms < 4U) step_ms = 8U;
    if (step_ms > 25U) step_ms = 25U;

    int32_t rem_x = dx_total;
    int32_t rem_y = dy_total;
    uint32_t step_idx = 0;

    while (rem_x != 0 || rem_y != 0) {
        if (s_usb_abort) {
            return TOCO_USB_WAKE_ERR_ABORTED;
        }
        int32_t ax = (rem_x >= 0) ? rem_x : -rem_x;
        int32_t ay = (rem_y >= 0) ? rem_y : -rem_y;
        int32_t rem_max = (ax > ay) ? ax : ay;

        /* Subtle ease-in (first 2 frames) & ease-out (tail) while staying strictly <= max_step */
        int32_t cap = (int32_t)max_step;
        if (max_step >= 4U && (step_idx < 2U || rem_max <= (int32_t)(max_step * 2U))) {
            cap = (int32_t)(max_step / 2U);
            if (cap < 2) cap = 2;
        }

        int32_t sx = 0;
        int32_t sy = 0;
        if (rem_max <= cap) {
            sx = rem_x;
            sy = rem_y;
        } else {
            sx = (rem_x >= 0)
                ? ((rem_x * cap + (rem_max / 2)) / rem_max)
                : -(((-rem_x) * cap + (rem_max / 2)) / rem_max);
            sy = (rem_y >= 0)
                ? ((rem_y * cap + (rem_max / 2)) / rem_max)
                : -(((-rem_y) * cap + (rem_max / 2)) / rem_max);
            if (sx == 0 && sy == 0) {
                if (ax >= ay) sx = (rem_x > 0) ? 1 : -1;
                else sy = (rem_y > 0) ? 1 : -1;
            }
        }
        if (sx > 127) sx = 127;
        if (sx < -127) sx = -127;
        if (sy > 127) sy = 127;
        if (sy < -127) sy = -127;

        if (!send_ios_mouse_pkt(buttons, (int8_t)sx, (int8_t)sy, 0, 0)) {
            return TOCO_USB_WAKE_ERR_HID_BUSY;
        }
        rem_x -= sx;
        rem_y -= sy;
        (*frames_sent_io)++;
        step_idx++;

        if (rem_x != 0 || rem_y != 0) {
            if (!sleep_abortable_ms(step_ms)) {
                return TOCO_USB_WAKE_ERR_ABORTED;
            }
        }
    }
    return TOCO_USB_WAKE_OK;
}

/* ============================================================================
 * 6. Async Worker Queue & Command Handlers
 * ============================================================================ */

typedef enum {
    USB_JOB_ACTION    = 1,
    USB_JOB_MOUSE     = 2,
    USB_JOB_KEY_COMBO = 3,
} usb_job_kind_t;

typedef struct {
    usb_job_kind_t kind;
    uint16_t       seq;
    /* Action fields */
    toco_usb_action_t action;
    /* Mouse fields */
    toco_mouse_op_t mouse_op;
    int16_t         dx;
    int16_t         dy;
    uint8_t         buttons;
    uint8_t         max_step;
    uint8_t         step_ms;
    uint8_t         count;
    uint16_t        hold_ms;
    uint16_t        post_hold_ms;
    /* Key combo fields */
    uint8_t         modifier;
    uint8_t         keycodes[6];
} usb_hid_job_t;

static toco_usb_wake_rc_t exec_usb_mouse(const usb_hid_job_t *job, uint16_t *frames_out) {
    uint16_t flags = 0;
    *frames_out = 0;
    toco_usb_wake_rc_t rc = usb_ensure_bus_active(&flags);
    if (rc != TOCO_USB_WAKE_OK) {
        return rc;
    }

    switch (job->mouse_op) {
        case TOCO_MOUSE_OP_RESET: {
            uint8_t n = job->count ? job->count : 18U;
            if (n < 10U) n = 10U;
            if (n > 30U) n = 30U;
            uint8_t dt = job->step_ms ? job->step_ms : 8U;
            if (dt < 4U) dt = 4U;
            if (dt > 20U) dt = 20U;
            for (uint8_t i = 0; i < n; ++i) {
                if (s_usb_abort) return TOCO_USB_WAKE_ERR_ABORTED;
                if (!send_ios_mouse_pkt(0, -127, -127, 0, 0)) {
                    return TOCO_USB_WAKE_ERR_HID_BUSY;
                }
                (*frames_out)++;
                if (i + 1U < n && !sleep_abortable_ms(dt)) {
                    return TOCO_USB_WAKE_ERR_ABORTED;
                }
            }
            return TOCO_USB_WAKE_OK;
        }

        case TOCO_MOUSE_OP_MOVE:
            return ios_mouse_move_interp(
                job->dx,
                job->dy,
                job->max_step ? job->max_step : 5U,
                job->step_ms ? job->step_ms : 8U,
                job->buttons,
                frames_out
            );

        case TOCO_MOUSE_OP_CLICK: {
            uint8_t btn = job->buttons ? job->buttons : 0x01U;
            uint8_t cnt = job->count ? job->count : 1U;
            if (cnt > 3U) cnt = 3U;
            for (uint8_t i = 0; i < cnt; ++i) {
                if (s_usb_abort) return TOCO_USB_WAKE_ERR_ABORTED;
                if (!send_ios_mouse_pkt(btn, 0, 0, 0, 0)) {
                    return TOCO_USB_WAKE_ERR_HID_BUSY;
                }
                (*frames_out)++;
                sleep_abortable_ms(pick_natural_hold_ms(job->hold_ms));
                if (!send_ios_mouse_pkt(0, 0, 0, 0, 0)) {
                    return TOCO_USB_WAKE_ERR_HID_BUSY;
                }
                (*frames_out)++;
                if (i + 1U < cnt) {
                    uint16_t gap = (uint16_t)(75U + (next_rng() % 21U));
                    if (!sleep_abortable_ms(gap)) {
                        return TOCO_USB_WAKE_ERR_ABORTED;
                    }
                }
            }
            return s_usb_abort ? TOCO_USB_WAKE_ERR_ABORTED : TOCO_USB_WAKE_OK;
        }

        case TOCO_MOUSE_OP_SCROLL: {
            int32_t rem_v = job->dx; /* dx carries vertical wheel ticks */
            int32_t rem_h = job->dy; /* dy carries horizontal pan ticks */
            uint8_t dt = job->step_ms ? job->step_ms : 16U;
            if (dt < 8U) dt = 8U;
            if (dt > 100U) dt = 100U;
            while (rem_v != 0 || rem_h != 0) {
                if (s_usb_abort) return TOCO_USB_WAKE_ERR_ABORTED;
                int8_t sv = 0;
                int8_t sh = 0;
                if (rem_v > 0) sv = (rem_v > 2) ? 2 : (int8_t)rem_v;
                else if (rem_v < 0) sv = (rem_v < -2) ? -2 : (int8_t)rem_v;
                if (rem_h > 0) sh = (rem_h > 2) ? 2 : (int8_t)rem_h;
                else if (rem_h < 0) sh = (rem_h < -2) ? -2 : (int8_t)rem_h;

                if (!send_ios_mouse_pkt(0, 0, 0, sv, sh)) {
                    return TOCO_USB_WAKE_ERR_HID_BUSY;
                }
                rem_v -= sv;
                rem_h -= sh;
                (*frames_out)++;
                if ((rem_v != 0 || rem_h != 0) && !sleep_abortable_ms(dt)) {
                    return TOCO_USB_WAKE_ERR_ABORTED;
                }
            }
            return TOCO_USB_WAKE_OK;
        }

        case TOCO_MOUSE_OP_DRAG: {
            uint16_t pre_ms = job->hold_ms ? job->hold_ms : pick_natural_hold_ms(0);
            uint16_t post_ms = job->post_hold_ms ? job->post_hold_ms : 55U;
            if (!send_ios_mouse_pkt(0x01U, 0, 0, 0, 0)) {
                return TOCO_USB_WAKE_ERR_HID_BUSY;
            }
            (*frames_out)++;
            if (!sleep_abortable_ms(pre_ms)) {
                send_ios_mouse_pkt(0, 0, 0, 0, 0);
                return TOCO_USB_WAKE_ERR_ABORTED;
            }
            rc = ios_mouse_move_interp(
                job->dx,
                job->dy,
                job->max_step ? job->max_step : 5U,
                job->step_ms ? job->step_ms : 8U,
                0x01U,
                frames_out
            );
            if (rc == TOCO_USB_WAKE_OK) {
                sleep_abortable_ms(post_ms);
            }
            send_ios_mouse_pkt(0, 0, 0, 0, 0);
            (*frames_out)++;
            return rc;
        }

        case TOCO_MOUSE_OP_BUTTON:
            if (!send_ios_mouse_pkt(job->buttons, 0, 0, 0, 0)) {
                return TOCO_USB_WAKE_ERR_HID_BUSY;
            }
            (*frames_out)++;
            return TOCO_USB_WAKE_OK;

        default:
            return TOCO_USB_WAKE_ERR_UNSUPPORTED;
    }
}

static toco_usb_wake_rc_t exec_usb_key_combo(const usb_hid_job_t *job, uint16_t *flags_out) {
    uint16_t flags = 0;
    toco_usb_wake_rc_t rc = usb_ensure_bus_active(&flags);
    if (rc != TOCO_USB_WAKE_OK) {
        *flags_out = flags;
        return rc;
    }
    if (!wait_hid_n_ready(IOS_HID_ITF_KBD, 100U)) {
        *flags_out = flags;
        return TOCO_USB_WAKE_ERR_HID_BUSY;
    }
    uint8_t zero[6] = {0};
    bool ok1 = tud_hid_n_keyboard_report(IOS_HID_ITF_KBD, 0, job->modifier, job->keycodes);
    if (ok1) flags |= TOCO_USB_WAKE_FLAG_PRESS_OK;
    sleep_abortable_ms(pick_natural_hold_ms(job->hold_ms));
    wait_hid_n_ready(IOS_HID_ITF_KBD, 50U);
    bool ok2 = tud_hid_n_keyboard_report(IOS_HID_ITF_KBD, 0, 0, zero);
    if (ok2) flags |= TOCO_USB_WAKE_FLAG_RELEASE_OK;
    *flags_out = flags;
    if (s_usb_abort) return TOCO_USB_WAKE_ERR_ABORTED;
    return (ok1 && ok2) ? TOCO_USB_WAKE_OK : TOCO_USB_WAKE_ERR_REPORT_FAIL;
}

static void usb_hid_worker_task(void *arg) {
    (void)arg;
    usb_hid_job_t job;

    while (true) {
        if (xQueueReceive(s_hid_job_queue, &job, pdMS_TO_TICKS(50)) == pdTRUE) {
            s_usb_abort = false;
            int64_t t0 = esp_timer_get_time();
            uint16_t meta = 0;
            toco_usb_wake_rc_t rc = TOCO_USB_WAKE_OK;

            if (job.kind == USB_JOB_ACTION) {
                rc = exec_usb_action(job.action, &meta);
            } else if (job.kind == USB_JOB_MOUSE) {
                rc = exec_usb_mouse(&job, &meta);
            } else if (job.kind == USB_JOB_KEY_COMBO) {
                rc = exec_usb_key_combo(&job, &meta);
            }

            if (s_usb_abort) {
                release_all_hid_inputs();
                s_usb_abort = false;
            }
            int64_t dt_ms = (esp_timer_get_time() - t0) / 1000LL;
            uint32_t elapsed = (dt_ms > 0) ? (uint32_t)dt_ms : 0U;
            uart_send_done(job.seq, elapsed, meta, (uint8_t)rc);
        } else if (s_usb_abort) {
            release_all_hid_inputs();
            s_usb_abort = false;
        }
    }
}

void usb_touch_hid_init(void) {
    s_active_profile = load_profile_from_nvs();
    s_hid_job_queue = xQueueCreate(4, sizeof(usb_hid_job_t));

    tinyusb_config_t tusb_cfg = {0};
    tusb_cfg.external_phy = false;
    if (s_active_profile == TOCO_OS_PROFILE_IOS) {
        tusb_cfg.device_descriptor        = &s_dev_desc_ios;
        tusb_cfg.string_descriptor        = s_str_desc_ios;
        tusb_cfg.string_descriptor_count  = sizeof(s_str_desc_ios) / sizeof(s_str_desc_ios[0]);
        tusb_cfg.configuration_descriptor = s_cfg_desc_ios;
    } else {
        tusb_cfg.device_descriptor        = &s_dev_desc_android;
        tusb_cfg.string_descriptor        = s_str_desc_android;
        tusb_cfg.string_descriptor_count  = sizeof(s_str_desc_android) / sizeof(s_str_desc_android[0]);
        tusb_cfg.configuration_descriptor = s_cfg_desc_android;
    }
    ESP_ERROR_CHECK(tinyusb_driver_install(&tusb_cfg));
    xTaskCreatePinnedToCore(usb_hid_worker_task, "toco_usb_hid", 4096, NULL, 8, NULL, 0);
}

static void enqueue_hid_job(const usb_hid_job_t *job) {
    if (s_hid_job_queue == NULL || xQueueSend(s_hid_job_queue, job, 0) != pdTRUE) {
        uart_send_err(job->seq, TOCO_ERR_QUEUE_FULL, 0);
        return;
    }
    uart_send_ack(job->seq, touch_player_free_frames(), (uint8_t)touch_player_get_state());
}

void usb_hid_handle_wake(uint16_t seq) {
    usb_hid_job_t job;
    memset(&job, 0, sizeof(job));
    job.kind = USB_JOB_ACTION;
    job.seq = seq;
    job.action = TOCO_USB_ACT_WAKE;
    enqueue_hid_job(&job);
}

void usb_hid_handle_action(uint16_t seq, const uint8_t *payload, uint16_t payload_len) {
    if (payload_len < 1U) {
        uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 1);
        return;
    }
    toco_usb_action_t act = (toco_usb_action_t)payload[0];
    if (!is_action_supported(s_active_profile, act)) {
        uart_send_err(seq, TOCO_ERR_UNSUPPORTED, (uint16_t)act);
        return;
    }
    usb_hid_job_t job;
    memset(&job, 0, sizeof(job));
    job.kind = USB_JOB_ACTION;
    job.seq = seq;
    job.action = act;
    enqueue_hid_job(&job);
}

void usb_hid_handle_mouse(uint16_t seq, const uint8_t *payload, uint16_t payload_len) {
    if (s_active_profile != TOCO_OS_PROFILE_IOS) {
        uart_send_err(seq, TOCO_ERR_UNSUPPORTED, TOCO_MSG_USB_MOUSE);
        return;
    }
    if (payload_len < 1U) {
        uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 1);
        return;
    }
    usb_hid_job_t job;
    memset(&job, 0, sizeof(job));
    job.kind = USB_JOB_MOUSE;
    job.seq = seq;
    job.mouse_op = (toco_mouse_op_t)payload[0];

    switch (job.mouse_op) {
        case TOCO_MOUSE_OP_RESET:
            job.count   = (payload_len >= 2U) ? payload[1] : 18U;
            job.step_ms = (payload_len >= 3U) ? payload[2] : 8U;
            break;

        case TOCO_MOUSE_OP_MOVE:
            if (payload_len < 5U) {
                uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 2);
                return;
            }
            job.dx       = toco_rd_i16_le(&payload[1]);
            job.dy       = toco_rd_i16_le(&payload[3]);
            job.max_step = (payload_len >= 6U) ? payload[5] : 5U;
            job.step_ms  = (payload_len >= 7U) ? payload[6] : 8U;
            job.buttons  = (payload_len >= 8U) ? payload[7] : 0U;
            break;

        case TOCO_MOUSE_OP_CLICK:
            job.buttons = (payload_len >= 2U) ? payload[1] : 0x01U;
            job.hold_ms = (payload_len >= 4U) ? toco_rd_u16_le(&payload[2]) : 0U;
            job.count   = (payload_len >= 5U) ? payload[4] : 1U;
            break;

        case TOCO_MOUSE_OP_SCROLL:
            if (payload_len < 5U) {
                uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 3);
                return;
            }
            job.dx      = toco_rd_i16_le(&payload[1]); /* vertical */
            job.dy      = toco_rd_i16_le(&payload[3]); /* horizontal */
            job.step_ms = (payload_len >= 6U) ? payload[5] : 16U;
            break;

        case TOCO_MOUSE_OP_DRAG:
            if (payload_len < 5U) {
                uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 4);
                return;
            }
            job.dx           = toco_rd_i16_le(&payload[1]);
            job.dy           = toco_rd_i16_le(&payload[3]);
            job.max_step     = (payload_len >= 6U) ? payload[5] : 5U;
            job.step_ms      = (payload_len >= 7U) ? payload[6] : 8U;
            job.hold_ms      = (payload_len >= 9U) ? toco_rd_u16_le(&payload[7]) : 65U;
            job.post_hold_ms = (payload_len >= 11U) ? toco_rd_u16_le(&payload[9]) : 55U;
            break;

        case TOCO_MOUSE_OP_BUTTON:
            if (payload_len < 2U) {
                uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 5);
                return;
            }
            job.buttons = payload[1];
            break;

        default:
            uart_send_err(seq, TOCO_ERR_BAD_FORMAT, (uint16_t)job.mouse_op);
            return;
    }

    enqueue_hid_job(&job);
}

void usb_hid_handle_key_combo(uint16_t seq, const uint8_t *payload, uint16_t payload_len) {
    if (s_active_profile != TOCO_OS_PROFILE_IOS) {
        uart_send_err(seq, TOCO_ERR_UNSUPPORTED, TOCO_MSG_USB_KEY_COMBO);
        return;
    }
    if (payload_len < 2U) {
        uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 1);
        return;
    }
    usb_hid_job_t job;
    memset(&job, 0, sizeof(job));
    job.kind = USB_JOB_KEY_COMBO;
    job.seq = seq;
    job.modifier = payload[0];
    if (payload_len >= 7U) {
        memcpy(job.keycodes, &payload[1], 6);
        job.hold_ms = (payload_len >= 9U) ? toco_rd_u16_le(&payload[7]) : 0U;
    } else {
        job.keycodes[0] = payload[1];
        job.hold_ms = (payload_len >= 4U) ? toco_rd_u16_le(&payload[2]) : 0U;
    }
    enqueue_hid_job(&job);
}

void usb_hid_abort(void) {
    if (s_hid_job_queue != NULL) {
        xQueueReset(s_hid_job_queue);
    }
    s_usb_abort = true;
}
