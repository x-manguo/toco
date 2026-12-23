#include "ble_kbd_hid.h"

#include <string.h>
#include "generated_persona.h"
#include "uart_transport.h"

#if TOCO_BLE_ENABLED

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "esp_timer.h"
#include "nvs.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "host/ble_hs.h"
#include "host/ble_store.h"
#include "host/util/util.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"

void ble_store_config_init(void);

#define BLE_SVC_DIS_UUID16       0x180AU
#define BLE_CHR_MFR_NAME_UUID16  0x2A29U
#define BLE_CHR_PNP_ID_UUID16    0x2A50U

#define BLE_SVC_BAS_UUID16       0x180FU
#define BLE_CHR_BATT_LVL_UUID16  0x2A19U

#define BLE_SVC_HIDS_UUID16      0x1812U
#define BLE_CHR_HID_INFO_UUID16  0x2A4AU
#define BLE_CHR_REP_MAP_UUID16   0x2A4BU
#define BLE_CHR_HID_CTRL_UUID16  0x2A4CU
#define BLE_CHR_REPORT_UUID16    0x2A4DU
#define BLE_CHR_PROTO_UUID16     0x2A4EU
#define BLE_DSC_REP_REF_UUID16   0x2908U

#define BLE_KEY_KIND_KBD         1U
#define BLE_KEY_KIND_CONSUMER    2U
#define BLE_KEY_KIND_SYSCTRL     3U
#define BLE_MAX_SEQ_EVENTS       32U

typedef struct {
    uint16_t dt_ms;
    uint8_t  kind;
    uint8_t  report[8];
} ble_key_ev_t;

typedef struct {
    uint16_t     seq;
    uint8_t      count;
    ble_key_ev_t events[BLE_MAX_SEQ_EVENTS];
} ble_key_job_t;

/* Standard Keyboard (Report ID 1: 8B Input + 1B LED Output) + Consumer Control (Report ID 2: 2B Input) */
static const uint8_t s_ble_report_map[] = {
    /* Report ID 1: Keyboard */
    0x05, 0x01,        /* Usage Page (Generic Desktop) */
    0x09, 0x06,        /* Usage (Keyboard) */
    0xA1, 0x01,        /* Collection (Application) */
    0x85, 0x01,        /*   Report ID (1) */
    0x05, 0x07,        /*   Usage Page (Keyboard/Keypad) */
    0x19, 0xE0,        /*   Usage Minimum (Left Control) */
    0x29, 0xE7,        /*   Usage Maximum (Right GUI) */
    0x15, 0x00,        /*   Logical Minimum (0) */
    0x25, 0x01,        /*   Logical Maximum (1) */
    0x75, 0x01,        /*   Report Size (1) */
    0x95, 0x08,        /*   Report Count (8) */
    0x81, 0x02,        /*   Input (Data,Var,Abs) - Modifier byte */
    0x95, 0x01,        /*   Report Count (1) */
    0x75, 0x08,        /*   Report Size (8) */
    0x81, 0x01,        /*   Input (Const) - Reserved byte */
    0x95, 0x05,        /*   Report Count (5) */
    0x75, 0x01,        /*   Report Size (1) */
    0x05, 0x08,        /*   Usage Page (LEDs) */
    0x19, 0x01,        /*   Usage Minimum (Num Lock) */
    0x29, 0x05,        /*   Usage Maximum (Kana) */
    0x91, 0x02,        /*   Output (Data,Var,Abs) - LED report */
    0x95, 0x01,        /*   Report Count (1) */
    0x75, 0x03,        /*   Report Size (3) */
    0x91, 0x01,        /*   Output (Const) - LED padding */
    0x95, 0x06,        /*   Report Count (6) */
    0x75, 0x08,        /*   Report Size (8) */
    0x15, 0x00,        /*   Logical Minimum (0) */
    0x26, 0xFF, 0x00,  /*   Logical Maximum (255) */
    0x05, 0x07,        /*   Usage Page (Keyboard/Keypad) */
    0x19, 0x00,        /*   Usage Minimum (0) */
    0x29, 0xFF,        /*   Usage Maximum (255) */
    0x81, 0x00,        /*   Input (Data,Array) - 6 keycodes */
    0xC0,              /* End Collection */

    /* Report ID 2: Consumer Control (8 discrete keys, 2-byte bitfield — avoids ABS_VOLUME/JOYSTICK!) */
    0x05, 0x0C,        /* Usage Page (Consumer) */
    0x09, 0x01,        /* Usage (Consumer Control) */
    0xA1, 0x01,        /* Collection (Application) */
    0x85, 0x02,        /*   Report ID (2) */
    0x15, 0x00,        /*   Logical Minimum (0) */
    0x25, 0x01,        /*   Logical Maximum (1) */
    0x75, 0x01,        /*   Report Size (1) */
    0x95, 0x08,        /*   Report Count (8) */
    0x0A, 0x23, 0x02,  /*   bit0: AC Home (0x0223) */
    0x0A, 0x24, 0x02,  /*   bit1: AC Back (0x0224) */
    0x09, 0xE9,        /*   bit2: Volume Increment (0x00E9) */
    0x09, 0xEA,        /*   bit3: Volume Decrement (0x00EA) */
    0x09, 0xE2,        /*   bit4: Mute (0x00E2) */
    0x09, 0xCD,        /*   bit5: Play/Pause (0x00CD) */
    0x09, 0x30,        /*   bit6: Power (0x0030) */
    0x0A, 0x21, 0x02,  /*   bit7: AC Search (0x0221) */
    0x81, 0x02,        /*   Input (Data,Var,Abs) */
    0x75, 0x08,        /*   Report Size (8) */
    0x95, 0x01,        /*   Report Count (1) */
    0x81, 0x03,        /*   Input (Const,Var,Abs) - 1 byte padding -> 2 bytes total */
    0xC0,              /* End Collection */

    /* Report ID 3: System Control (0x81 Power Down, 0x82 Sleep, 0x83 Wake Up -> KEY_WAKEUP 143) */
    0x05, 0x01,        /* Usage Page (Generic Desktop) */
    0x09, 0x80,        /* Usage (System Control) */
    0xA1, 0x01,        /* Collection (Application) */
    0x85, 0x03,        /*   Report ID (3) */
    0x15, 0x00,        /*   Logical Minimum (0) */
    0x25, 0x01,        /*   Logical Maximum (1) */
    0x75, 0x01,        /*   Report Size (1) */
    0x95, 0x03,        /*   Report Count (3) */
    0x09, 0x81,        /*   bit0: System Power Down (0x81) */
    0x09, 0x82,        /*   bit1: System Sleep (0x82) */
    0x09, 0x83,        /*   bit2: System Wake Up (0x83 -> KEY_WAKEUP -> KEYCODE_WAKEUP) */
    0x81, 0x02,        /*   Input (Data,Var,Abs) */
    0x75, 0x05,        /*   Report Size (5) */
    0x95, 0x01,        /*   Report Count (1) */
    0x81, 0x03,        /*   Input (Const,Var,Abs) - 5-bit padding -> 1 byte total */
    0xC0               /* End Collection */
};

static const uint8_t s_pnp_id[7] = {
    TOCO_BLE_PNP_VENDOR_SRC,
    (uint8_t)(TOCO_BLE_VID & 0xFFU),
    (uint8_t)((TOCO_BLE_VID >> 8) & 0xFFU),
    (uint8_t)(TOCO_BLE_PID & 0xFFU),
    (uint8_t)((TOCO_BLE_PID >> 8) & 0xFFU),
    (uint8_t)(TOCO_BLE_VERSION & 0xFFU),
    (uint8_t)((TOCO_BLE_VERSION >> 8) & 0xFFU),
};

/* bcdHID=0x0111, bCountryCode=0x21 (en-US -> Keyboard language tag: en-US), Flags=0x02 */
static const uint8_t s_hid_info[4] = {0x11, 0x01, TOCO_BLE_COUNTRY_CODE, 0x02};

static const uint8_t s_ref_kbd_in[2]   = {0x01, 0x01};
static const uint8_t s_ref_kbd_out[2]  = {0x01, 0x02};
static const uint8_t s_ref_cons_in[2]  = {0x02, 0x01};
static const uint8_t s_ref_sys_in[2]   = {0x03, 0x01};

static uint8_t s_battery_level = TOCO_BLE_INITIAL_BATTERY_PCT;
static uint8_t s_protocol_mode = 0x01; /* Report Protocol */
static uint8_t s_last_kbd_in[8] = {0};
static uint8_t s_last_kbd_led = 0;
static uint8_t s_last_cons_in[2] = {0};
static uint8_t s_last_sys_in[1] = {0};

static uint16_t s_h_kbd_in = 0;
static uint16_t s_h_cons_in = 0;
static uint16_t s_h_sys_in = 0;
static uint16_t s_h_batt = 0;

static volatile uint16_t s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
static volatile toco_ble_state_t s_ble_state = TOCO_BLE_STATE_IDLE;
/* Default silent on boot (pure-touch mode); host may still wake BLE on demand via BLE_CTRL */
static volatile bool s_want_adv = false;
static uint8_t s_own_addr_type = BLE_OWN_ADDR_RANDOM;
static QueueHandle_t s_key_queue = NULL;
static volatile bool s_key_abort = false;

static int gatt_static_read_cb(uint16_t conn_h, uint16_t attr_h, struct ble_gatt_access_ctxt *ctxt, void *arg) {
    (void)conn_h;
    (void)attr_h;
    if (ctxt->op != BLE_GATT_ACCESS_OP_READ_CHR && ctxt->op != BLE_GATT_ACCESS_OP_READ_DSC) {
        return BLE_ATT_ERR_UNLIKELY;
    }
    uintptr_t tag = (uintptr_t)arg;
    switch (tag) {
        case 1: return os_mbuf_append(ctxt->om, TOCO_BLE_MANUFACTURER, strlen(TOCO_BLE_MANUFACTURER)) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 2: return os_mbuf_append(ctxt->om, s_pnp_id, sizeof(s_pnp_id)) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 3: return os_mbuf_append(ctxt->om, &s_battery_level, 1) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 4: return os_mbuf_append(ctxt->om, s_hid_info, sizeof(s_hid_info)) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 5: return os_mbuf_append(ctxt->om, s_ble_report_map, sizeof(s_ble_report_map)) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 6: return os_mbuf_append(ctxt->om, s_ref_kbd_in, 2) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 7: return os_mbuf_append(ctxt->om, s_ref_kbd_out, 2) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 8: return os_mbuf_append(ctxt->om, s_ref_cons_in, 2) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 9: return os_mbuf_append(ctxt->om, s_last_kbd_in, sizeof(s_last_kbd_in)) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 10: return os_mbuf_append(ctxt->om, s_last_cons_in, sizeof(s_last_cons_in)) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 11: return os_mbuf_append(ctxt->om, s_ref_sys_in, 2) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        case 12: return os_mbuf_append(ctxt->om, s_last_sys_in, sizeof(s_last_sys_in)) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        default: return BLE_ATT_ERR_UNLIKELY;
    }
}

static int gatt_rw_cb(uint16_t conn_h, uint16_t attr_h, struct ble_gatt_access_ctxt *ctxt, void *arg) {
    (void)conn_h;
    (void)attr_h;
    uintptr_t tag = (uintptr_t)arg;
    if (tag == 1) { /* Protocol Mode */
        if (ctxt->op == BLE_GATT_ACCESS_OP_READ_CHR) {
            return os_mbuf_append(ctxt->om, &s_protocol_mode, 1) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        }
        if (ctxt->op == BLE_GATT_ACCESS_OP_WRITE_CHR && OS_MBUF_PKTLEN(ctxt->om) >= 1) {
            ble_hs_mbuf_to_flat(ctxt->om, &s_protocol_mode, 1, NULL);
            return 0;
        }
        return 0;
    }
    if (tag == 2) { /* HID Control Point */
        return 0;
    }
    if (tag == 3) { /* LED Output Report */
        if (ctxt->op == BLE_GATT_ACCESS_OP_READ_CHR) {
            return os_mbuf_append(ctxt->om, &s_last_kbd_led, 1) == 0 ? 0 : BLE_ATT_ERR_INSUFFICIENT_RES;
        }
        if (ctxt->op == BLE_GATT_ACCESS_OP_WRITE_CHR && OS_MBUF_PKTLEN(ctxt->om) >= 1) {
            ble_hs_mbuf_to_flat(ctxt->om, &s_last_kbd_led, 1, NULL);
            return 0;
        }
        return 0;
    }
    return BLE_ATT_ERR_UNLIKELY;
}

static const struct ble_gatt_svc_def s_gatt_svcs[] = {
    {
        /* Device Information Service (0x180A) */
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = BLE_UUID16_DECLARE(BLE_SVC_DIS_UUID16),
        .characteristics = (struct ble_gatt_chr_def[]) {
            {
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_MFR_NAME_UUID16),
                .access_cb = gatt_static_read_cb,
                .arg = (void *)1,
                .flags = BLE_GATT_CHR_F_READ,
            },
            {
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_PNP_ID_UUID16),
                .access_cb = gatt_static_read_cb,
                .arg = (void *)2,
                .flags = BLE_GATT_CHR_F_READ,
            },
            {0},
        },
    },
    {
        /* Battery Service (0x180F) -> fixes InputDevice "Has battery: true" */
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = BLE_UUID16_DECLARE(BLE_SVC_BAS_UUID16),
        .characteristics = (struct ble_gatt_chr_def[]) {
            {
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_BATT_LVL_UUID16),
                .access_cb = gatt_static_read_cb,
                .arg = (void *)3,
                .val_handle = &s_h_batt,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_NOTIFY,
            },
            {0},
        },
    },
    {
        /* HID over GATT Service (0x1812) */
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = BLE_UUID16_DECLARE(BLE_SVC_HIDS_UUID16),
        .characteristics = (struct ble_gatt_chr_def[]) {
            {
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_HID_INFO_UUID16),
                .access_cb = gatt_static_read_cb,
                .arg = (void *)4,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC,
            },
            {
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_REP_MAP_UUID16),
                .access_cb = gatt_static_read_cb,
                .arg = (void *)5,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC,
            },
            {
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_PROTO_UUID16),
                .access_cb = gatt_rw_cb,
                .arg = (void *)1,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_WRITE_NO_RSP,
            },
            {
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_HID_CTRL_UUID16),
                .access_cb = gatt_rw_cb,
                .arg = (void *)2,
                .flags = BLE_GATT_CHR_F_WRITE_NO_RSP,
            },
            {
                /* Keyboard Input Report (ID 1) */
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_REPORT_UUID16),
                .access_cb = gatt_static_read_cb,
                .arg = (void *)9,
                .val_handle = &s_h_kbd_in,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC | BLE_GATT_CHR_F_NOTIFY,
                .descriptors = (struct ble_gatt_dsc_def[]) {
                    {
                        .uuid = BLE_UUID16_DECLARE(BLE_DSC_REP_REF_UUID16),
                        .att_flags = BLE_ATT_F_READ | BLE_ATT_F_READ_ENC,
                        .access_cb = gatt_static_read_cb,
                        .arg = (void *)6,
                    },
                    {0},
                },
            },
            {
                /* Keyboard LED Output Report (ID 1) */
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_REPORT_UUID16),
                .access_cb = gatt_rw_cb,
                .arg = (void *)3,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_NO_RSP | BLE_GATT_CHR_F_WRITE_ENC,
                .descriptors = (struct ble_gatt_dsc_def[]) {
                    {
                        .uuid = BLE_UUID16_DECLARE(BLE_DSC_REP_REF_UUID16),
                        .att_flags = BLE_ATT_F_READ | BLE_ATT_F_READ_ENC,
                        .access_cb = gatt_static_read_cb,
                        .arg = (void *)7,
                    },
                    {0},
                },
            },
            {
                /* Consumer Control Input Report (ID 2) */
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_REPORT_UUID16),
                .access_cb = gatt_static_read_cb,
                .arg = (void *)10,
                .val_handle = &s_h_cons_in,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC | BLE_GATT_CHR_F_NOTIFY,
                .descriptors = (struct ble_gatt_dsc_def[]) {
                    {
                        .uuid = BLE_UUID16_DECLARE(BLE_DSC_REP_REF_UUID16),
                        .att_flags = BLE_ATT_F_READ | BLE_ATT_F_READ_ENC,
                        .access_cb = gatt_static_read_cb,
                        .arg = (void *)8,
                    },
                    {0},
                },
            },
            {
                /* System Control Input Report (ID 3: Power Down / Sleep / Wake Up) */
                .uuid = BLE_UUID16_DECLARE(BLE_CHR_REPORT_UUID16),
                .access_cb = gatt_static_read_cb,
                .arg = (void *)12,
                .val_handle = &s_h_sys_in,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC | BLE_GATT_CHR_F_NOTIFY,
                .descriptors = (struct ble_gatt_dsc_def[]) {
                    {
                        .uuid = BLE_UUID16_DECLARE(BLE_DSC_REP_REF_UUID16),
                        .att_flags = BLE_ATT_F_READ | BLE_ATT_F_READ_ENC,
                        .access_cb = gatt_static_read_cb,
                        .arg = (void *)11,
                    },
                    {0},
                },
            },
            {0},
        },
    },
    {0},
};

static int ble_gap_event_cb(struct ble_gap_event *event, void *arg);

static void ble_start_advertising(void) {
    if (s_conn_handle != BLE_HS_CONN_HANDLE_NONE) {
        return;
    }
    struct ble_hs_adv_fields fields;
    memset(&fields, 0, sizeof(fields));
    fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    ble_uuid16_t hid_uuid = BLE_UUID16_INIT(BLE_SVC_HIDS_UUID16);
    fields.uuids16 = &hid_uuid;
    fields.num_uuids16 = 1;
    fields.uuids16_is_complete = 1;
    fields.appearance = 0x03C1;
    fields.appearance_is_present = 1;
    fields.name = (const uint8_t *)TOCO_BLE_DEVICE_NAME;
    fields.name_len = (uint8_t)strlen(TOCO_BLE_DEVICE_NAME);
    fields.name_is_complete = 1;

    if (ble_gap_adv_set_fields(&fields) != 0) {
        return;
    }
    struct ble_gap_adv_params adv_params;
    memset(&adv_params, 0, sizeof(adv_params));
    adv_params.conn_mode = BLE_GAP_CONN_MODE_UND;
    adv_params.disc_mode = BLE_GAP_DISC_MODE_GEN;
    adv_params.itvl_min = 0x0030; /* 30 ms */
    adv_params.itvl_max = 0x0060; /* 60 ms */

    if (ble_gap_adv_start(s_own_addr_type, NULL, BLE_HS_FOREVER, &adv_params, ble_gap_event_cb, NULL) == 0) {
        s_ble_state = TOCO_BLE_STATE_ADVERTISING;
    }
}

static int ble_gap_event_cb(struct ble_gap_event *event, void *arg) {
    (void)arg;
    switch (event->type) {
        case BLE_GAP_EVENT_CONNECT:
            if (event->connect.status == 0) {
                s_conn_handle = event->connect.conn_handle;
                s_ble_state = TOCO_BLE_STATE_CONNECTED;
                /* Initiate bonding/encryption promptly so Android mounts HOGP InputDevice */
                ble_gap_security_initiate(s_conn_handle);
                uart_send_event(TOCO_EVT_BLE_CONNECTED, 0);
            } else {
                s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
                s_ble_state = TOCO_BLE_STATE_IDLE;
                if (s_want_adv) {
                    ble_start_advertising();
                }
            }
            return 0;

        case BLE_GAP_EVENT_DISCONNECT:
            s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
            s_ble_state = TOCO_BLE_STATE_IDLE;
            uart_send_event(TOCO_EVT_BLE_DISCONNECTED, (uint32_t)event->disconnect.reason);
            if (s_want_adv) {
                ble_start_advertising();
            }
            return 0;

        case BLE_GAP_EVENT_ENC_CHANGE:
            if (event->enc_change.status == 0 && s_conn_handle != BLE_HS_CONN_HANDLE_NONE) {
                s_ble_state = TOCO_BLE_STATE_ENCRYPTED;
                uart_send_event(TOCO_EVT_BLE_CONNECTED, 1);
            }
            return 0;

        case BLE_GAP_EVENT_REPEAT_PAIRING: {
            struct ble_gap_conn_desc desc;
            if (ble_gap_conn_find(event->repeat_pairing.conn_handle, &desc) == 0) {
                ble_store_util_delete_peer(&desc.peer_id_addr);
            }
            return BLE_GAP_REPEAT_PAIRING_RETRY;
        }

        default:
            return 0;
    }
}

static void load_or_create_random_static_mac(uint8_t out_addr[6]) {
    nvs_handle_t h;
    size_t len = 6;
    if (nvs_open("toco_ble", NVS_READWRITE, &h) == ESP_OK) {
        if (nvs_get_blob(h, "rnd_mac", out_addr, &len) == ESP_OK && len == 6) {
            nvs_close(h);
            return;
        }
        ble_addr_t rnd;
        ble_hs_id_gen_rnd(0, &rnd);
        /* Ensure compliant BLE Random Static Address (top 2 MSBs = 11b) */
        rnd.val[5] |= 0xC0U;
        memcpy(out_addr, rnd.val, 6);
        nvs_set_blob(h, "rnd_mac", out_addr, 6);
        nvs_commit(h);
        nvs_close(h);
        return;
    }
    ble_addr_t fallback;
    ble_hs_id_gen_rnd(0, &fallback);
    fallback.val[5] |= 0xC0U;
    memcpy(out_addr, fallback.val, 6);
}

static void ble_on_sync(void) {
    uint8_t rnd_mac[6];
    load_or_create_random_static_mac(rnd_mac);
    if (ble_hs_id_set_rnd(rnd_mac) == 0) {
        s_own_addr_type = BLE_OWN_ADDR_RANDOM;
    } else {
        ble_hs_id_infer_auto(0, &s_own_addr_type);
    }
    s_ble_state = TOCO_BLE_STATE_IDLE;
    if (s_want_adv) {
        ble_start_advertising();
    }
}

static void ble_on_reset(int reason) {
    (void)reason;
    s_conn_handle = BLE_HS_CONN_HANDLE_NONE;
    s_ble_state = TOCO_BLE_STATE_IDLE;
}

static void ble_host_task(void *arg) {
    (void)arg;
    nimble_port_run();
    nimble_port_freertos_deinit();
}

static bool send_ble_report(uint8_t kind, const uint8_t report[8]) {
    uint16_t ch = s_conn_handle;
    if (ch == BLE_HS_CONN_HANDLE_NONE) {
        return false;
    }
    if (kind == BLE_KEY_KIND_KBD) {
        memcpy(s_last_kbd_in, report, 8);
        struct os_mbuf *om = ble_hs_mbuf_from_flat(report, 8);
        if (!om) return false;
        return ble_gatts_notify_custom(ch, s_h_kbd_in, om) == 0;
    }
    if (kind == BLE_KEY_KIND_CONSUMER) {
        uint16_t usage = (uint16_t)report[0] | ((uint16_t)report[1] << 8);
        uint8_t bits = 0;
        switch (usage) {
            case 0x0223: bits = (1U << 0); break; /* AC Home */
            case 0x0224: bits = (1U << 1); break; /* AC Back */
            case 0x00E9: bits = (1U << 2); break; /* Vol+ */
            case 0x00EA: bits = (1U << 3); break; /* Vol- */
            case 0x00E2: bits = (1U << 4); break; /* Mute */
            case 0x00CD: bits = (1U << 5); break; /* Play/Pause */
            case 0x0030: bits = (1U << 6); break; /* Power */
            case 0x0221: bits = (1U << 7); break; /* AC Search */
            default:     bits = 0;         break;
        }
        uint8_t pkt[2] = {bits, 0x00};
        memcpy(s_last_cons_in, pkt, 2);
        struct os_mbuf *om = ble_hs_mbuf_from_flat(pkt, 2);
        if (!om) return false;
        return ble_gatts_notify_custom(ch, s_h_cons_in, om) == 0;
    }
    if (kind == BLE_KEY_KIND_SYSCTRL) {
        uint8_t usage = report[0];
        uint8_t bits = 0;
        switch (usage) {
            case 0x81: bits = (1U << 0); break; /* System Power Down */
            case 0x82: bits = (1U << 1); break; /* System Sleep */
            case 0x83: bits = (1U << 2); break; /* System Wake Up -> KEY_WAKEUP (143) */
            default:   bits = 0;         break;
        }
        s_last_sys_in[0] = bits;
        struct os_mbuf *om = ble_hs_mbuf_from_flat(s_last_sys_in, 1);
        if (!om) return false;
        return ble_gatts_notify_custom(ch, s_h_sys_in, om) == 0;
    }
    return false;
}

static void ble_key_player_task(void *arg) {
    (void)arg;
    ble_key_job_t job;
    static const uint8_t zero8[8] = {0};

    while (true) {
        if (xQueueReceive(s_key_queue, &job, pdMS_TO_TICKS(50)) == pdTRUE) {
            int64_t t0 = esp_timer_get_time();
            uint16_t sent = 0;
            bool ok = true;
            for (uint8_t i = 0; i < job.count; ++i) {
                if (s_key_abort) {
                    send_ble_report(BLE_KEY_KIND_KBD, zero8);
                    send_ble_report(BLE_KEY_KIND_CONSUMER, zero8);
                    send_ble_report(BLE_KEY_KIND_SYSCTRL, zero8);
                    s_key_abort = false;
                    ok = false;
                    break;
                }
                if (job.events[i].dt_ms > 0) {
                    vTaskDelay(pdMS_TO_TICKS(job.events[i].dt_ms));
                }
                if (!send_ble_report(job.events[i].kind, job.events[i].report)) {
                    ok = false;
                    break;
                }
                sent++;
            }
            if (ok) {
                uint32_t elapsed = (uint32_t)((esp_timer_get_time() - t0) / 1000LL);
                uart_send_done(job.seq, elapsed, sent, (uint8_t)s_ble_state);
            } else {
                uart_send_err(job.seq, TOCO_ERR_BLE_NOT_CONNECTED, sent);
            }
        } else if (s_key_abort) {
            send_ble_report(BLE_KEY_KIND_KBD, zero8);
            send_ble_report(BLE_KEY_KIND_CONSUMER, zero8);
            send_ble_report(BLE_KEY_KIND_SYSCTRL, zero8);
            s_key_abort = false;
        }
    }
}

void ble_kbd_hid_init(void) {
    s_key_queue = xQueueCreate(4, sizeof(ble_key_job_t));

    ESP_ERROR_CHECK(nimble_port_init());

    ble_hs_cfg.reset_cb = ble_on_reset;
    ble_hs_cfg.sync_cb = ble_on_sync;
    ble_hs_cfg.store_status_cb = ble_store_util_status_rr;

    /* Security Manager: Just Works + LE Secure Connections + Bonding */
    ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_NO_IO;
    ble_hs_cfg.sm_bonding = 1;
    ble_hs_cfg.sm_mitm = 0;
    ble_hs_cfg.sm_sc = 1;
    ble_hs_cfg.sm_our_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;
    ble_hs_cfg.sm_their_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;

    ble_svc_gap_init();
    ble_svc_gatt_init();
    ble_svc_gap_device_name_set(TOCO_BLE_DEVICE_NAME);
    ble_svc_gap_device_appearance_set(0x03C1);

    ESP_ERROR_CHECK(ble_gatts_count_cfg(s_gatt_svcs));
    ESP_ERROR_CHECK(ble_gatts_add_svcs(s_gatt_svcs));
    ble_store_config_init();

    nimble_port_freertos_init(ble_host_task);
    xTaskCreatePinnedToCore(ble_key_player_task, "toco_ble_key", 3072, NULL, 5, NULL, 0);
}

void ble_kbd_handle_key_seq(uint16_t seq, const uint8_t *payload, uint16_t payload_len) {
    if (s_conn_handle == BLE_HS_CONN_HANDLE_NONE) {
        uart_send_err(seq, TOCO_ERR_BLE_NOT_CONNECTED, (uint16_t)s_ble_state);
        return;
    }
    if (payload_len < 1) {
        uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 1);
        return;
    }
    uint8_t cnt = payload[0];
    if (cnt == 0 || cnt > BLE_MAX_SEQ_EVENTS || payload_len < (uint16_t)(1U + cnt * 11U)) {
        uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 2);
        return;
    }
    ble_key_job_t job;
    memset(&job, 0, sizeof(job));
    job.seq = seq;
    job.count = cnt;
    size_t off = 1;
    for (uint8_t i = 0; i < cnt; ++i) {
        uint16_t dt = toco_rd_u16_le(&payload[off]);
        if (dt > 1000) dt = 1000;
        job.events[i].dt_ms = dt;
        job.events[i].kind = payload[off + 2];
        memcpy(job.events[i].report, &payload[off + 3], 8);
        off += 11;
    }
    if (xQueueSend(s_key_queue, &job, 0) != pdTRUE) {
        uart_send_err(seq, TOCO_ERR_QUEUE_FULL, 0);
        return;
    }
    uart_send_ack(seq, 0, (uint8_t)s_ble_state);
}

void ble_kbd_handle_ctrl(uint16_t seq, const uint8_t *payload, uint16_t payload_len) {
    if (payload_len < 1) {
        uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 1);
        return;
    }
    uint8_t op = payload[0];
    switch (op) {
        case TOCO_BLE_OP_STATUS:
            uart_send_ack(seq, 0, (uint8_t)s_ble_state);
            return;
        case TOCO_BLE_OP_CONNECT:
        case TOCO_BLE_OP_PAIRING:
            s_want_adv = true;
            if (s_conn_handle == BLE_HS_CONN_HANDLE_NONE) {
                ble_gap_adv_stop();
                ble_start_advertising();
            }
            uart_send_ack(seq, 0, (uint8_t)s_ble_state);
            return;
        case TOCO_BLE_OP_DISCONNECT:
            s_want_adv = false;
            ble_gap_adv_stop();
            if (s_conn_handle != BLE_HS_CONN_HANDLE_NONE) {
                ble_gap_terminate(s_conn_handle, BLE_ERR_REM_USER_CONN_TERM);
            } else {
                s_ble_state = TOCO_BLE_STATE_IDLE;
            }
            uart_send_ack(seq, 0, (uint8_t)s_ble_state);
            return;
        case TOCO_BLE_OP_CLEAR_BONDS:
            ble_gap_adv_stop();
            if (s_conn_handle != BLE_HS_CONN_HANDLE_NONE) {
                ble_gap_terminate(s_conn_handle, BLE_ERR_REM_USER_CONN_TERM);
            }
            ble_store_clear();
            s_want_adv = true;
            ble_start_advertising();
            uart_send_ack(seq, 0, (uint8_t)s_ble_state);
            return;
        default:
            uart_send_err(seq, TOCO_ERR_BAD_FORMAT, op);
            return;
    }
}

void ble_kbd_abort(void) {
    if (s_key_queue != NULL) {
        xQueueReset(s_key_queue);
    }
    s_key_abort = true;
}

toco_ble_state_t ble_kbd_get_state(void) {
    return s_ble_state;
}

#else

void ble_kbd_hid_init(void) {}
void ble_kbd_handle_key_seq(uint16_t seq, const uint8_t *p, uint16_t n) {
    (void)p; (void)n;
    uart_send_err(seq, TOCO_ERR_UNSUPPORTED, 0);
}
void ble_kbd_handle_ctrl(uint16_t seq, const uint8_t *p, uint16_t n) {
    (void)p; (void)n;
    uart_send_err(seq, TOCO_ERR_UNSUPPORTED, 0);
}
void ble_kbd_abort(void) {}
toco_ble_state_t ble_kbd_get_state(void) { return TOCO_BLE_STATE_DISABLED; }

#endif
