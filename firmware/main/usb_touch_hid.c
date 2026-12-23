#include "usb_touch_hid.h"

#include <string.h>
#include "esp_err.h"
#include "esp_rom_sys.h"
#include "tinyusb.h"
#include "class/hid/hid_device.h"
#include "uart_transport.h"
#include "wire_proto.h"

#define LO16(v) ((uint8_t)((v) & 0xFFU))
#define HI16(v) ((uint8_t)(((v) >> 8) & 0xFFU))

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

static const uint8_t s_hid_report_desc[] = {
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
    0xC0                                          /* End Collection */
};

static const tusb_desc_device_t s_device_desc = {
    .bLength            = sizeof(tusb_desc_device_t),
    .bDescriptorType    = TUSB_DESC_DEVICE,
    .bcdUSB             = 0x0200,
    .bDeviceClass       = 0x00,   /* Interface-defined: pure HID touch */
    .bDeviceSubClass    = 0x00,
    .bDeviceProtocol    = 0x00,
    .bMaxPacketSize0    = CFG_TUD_ENDPOINT0_SIZE,
    .idVendor           = TOCO_USB_VID,
    .idProduct          = TOCO_USB_PID,
    .bcdDevice          = TOCO_USB_BCD_DEVICE,
    .iManufacturer      = 0x01,
    .iProduct           = 0x02,
    .iSerialNumber      = 0x03,
    .bNumConfigurations = 0x01,
};

#define TUSB_DESC_TOTAL_LEN (TUD_CONFIG_DESC_LEN + TUD_HID_DESC_LEN)

static const uint8_t s_config_desc[] = {
    /* 1 config, strictly 1 interface (HID only), remote wakeup, 100mA */
    TUD_CONFIG_DESCRIPTOR(1, 1, 0, TUSB_DESC_TOTAL_LEN, TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),
    /* Interface 0, string idx 0, protocol NONE, EP IN 0x81, 64B MPS, bInterval=2ms */
    TUD_HID_DESCRIPTOR(
        0,
        0,
        HID_ITF_PROTOCOL_NONE,
        sizeof(s_hid_report_desc),
        0x81,
        64,
        TOCO_TOUCH_POLL_INTERVAL_MS
    ),
};

static const char *s_string_desc[] = {
    (const char[]){0x09, 0x04}, /* 0: English (US) */
    TOCO_USB_MANUFACTURER,      /* 1: Manufacturer */
    TOCO_USB_PRODUCT,           /* 2: Product */
    TOCO_USB_SERIAL,            /* 3: Serial */
};

static volatile bool s_usb_mounted = false;

uint8_t const *tud_hid_descriptor_report_cb(uint8_t instance) {
    (void)instance;
    return s_hid_report_desc;
}

uint16_t tud_hid_get_report_cb(
    uint8_t instance,
    uint8_t report_id,
    hid_report_type_t report_type,
    uint8_t *buffer,
    uint16_t reqlen
) {
    (void)instance;
    if (report_type == HID_REPORT_TYPE_FEATURE && report_id == TOCO_HID_REPORT_ID_MAX_CONTACTS) {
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
    uart_send_event(TOCO_EVT_USB_MOUNTED, 1);
}

void tud_umount_cb(void) {
    s_usb_mounted = false;
    uart_send_event(TOCO_EVT_USB_UNMOUNTED, 0);
}

void tud_suspend_cb(bool remote_wakeup_en) {
    (void)remote_wakeup_en;
}

void tud_resume_cb(void) {
}

void usb_touch_hid_init(void) {
    const tinyusb_config_t tusb_cfg = {
        .device_descriptor        = &s_device_desc,
        .string_descriptor        = s_string_desc,
        .string_descriptor_count  = sizeof(s_string_desc) / sizeof(s_string_desc[0]),
        .external_phy             = false,
        .configuration_descriptor = s_config_desc,
    };
    ESP_ERROR_CHECK(tinyusb_driver_install(&tusb_cfg));
}

bool usb_touch_hid_is_mounted(void) {
    return s_usb_mounted && tud_mounted();
}

bool usb_touch_hid_is_ready(void) {
    return usb_touch_hid_is_mounted() && tud_hid_ready();
}

bool usb_touch_hid_send_report(const toco_hid_mt_report_t *report) {
    if (!usb_touch_hid_is_mounted()) {
        return false;
    }
    /* Wait briefly (up to 4ms) if previous IN transfer is still completing */
    int spins = 0;
    while (!tud_hid_ready() && spins < 40) {
        esp_rom_delay_us(100);
        spins++;
    }
    if (!tud_hid_ready()) {
        return false;
    }
    return tud_hid_report(TOCO_HID_REPORT_ID_TOUCH, report, sizeof(toco_hid_mt_report_t));
}
