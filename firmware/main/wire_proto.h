/* Toco Wire Protocol v1 — COBS + CRC16-CCITT framing */
#pragma once

#include <stddef.h>
#include <stdint.h>

#define TOCO_WIRE_VER          0x01U
#define TOCO_WIRE_HDR_LEN      6U
#define TOCO_WIRE_CRC_LEN      2U
#define TOCO_WIRE_MAX_PAYLOAD  1024U
#define TOCO_WIRE_MAX_RAW      (TOCO_WIRE_HDR_LEN + TOCO_WIRE_MAX_PAYLOAD + TOCO_WIRE_CRC_LEN)
#define TOCO_WIRE_MAX_ENCODED  (TOCO_WIRE_MAX_RAW + 16U)

typedef enum {
    TOCO_MSG_HELLO           = 0x01,
    TOCO_MSG_STATUS          = 0x02,
    TOCO_MSG_GET_PROFILE     = 0x03,
    TOCO_MSG_SET_PROFILE     = 0x04,
    TOCO_MSG_TOUCH_STREAM    = 0x10,
    TOCO_MSG_TOUCH_KEEPALIVE = 0x11,
    TOCO_MSG_USB_WAKE        = 0x12,
    TOCO_MSG_USB_ACTION      = 0x13,
    TOCO_MSG_USB_MOUSE       = 0x14,
    TOCO_MSG_USB_KEY_COMBO   = 0x15,
    TOCO_MSG_KEY_SEQ         = 0x20,
    TOCO_MSG_BLE_CTRL        = 0x21,
    TOCO_MSG_ABORT           = 0x30,

    TOCO_MSG_ACK             = 0x80,
    TOCO_MSG_HELLO_ACK       = 0x81,
    TOCO_MSG_STATUS_RSP      = 0x82,
    TOCO_MSG_PROFILE_RSP     = 0x83,
    TOCO_MSG_DONE            = 0x88,
    TOCO_MSG_ERR             = 0x8E,
    TOCO_MSG_EVENT           = 0x8F,
} toco_msg_type_t;

typedef enum {
    TOCO_OS_PROFILE_ANDROID = 0,
    TOCO_OS_PROFILE_IOS     = 1,
} toco_os_profile_t;

typedef enum {
    TOCO_USB_ACT_WAKE       = 1,
    TOCO_USB_ACT_SLEEP      = 2,
    TOCO_USB_ACT_HOME       = 3,
    TOCO_USB_ACT_BACK       = 4,
    TOCO_USB_ACT_VOL_UP     = 5,
    TOCO_USB_ACT_VOL_DOWN   = 6,
    TOCO_USB_ACT_POWER_MENU = 7,
    TOCO_USB_ACT_MENU       = 8,
} toco_usb_action_t;

typedef enum {
    TOCO_MOUSE_OP_RESET  = 1,
    TOCO_MOUSE_OP_MOVE   = 2,
    TOCO_MOUSE_OP_CLICK  = 3,
    TOCO_MOUSE_OP_SCROLL = 4,
    TOCO_MOUSE_OP_DRAG   = 5,
    TOCO_MOUSE_OP_BUTTON = 6,
} toco_mouse_op_t;

typedef enum {
    TOCO_ERR_CRC_BAD           = 1,
    TOCO_ERR_BAD_FORMAT        = 2,
    TOCO_ERR_QUEUE_FULL        = 3,
    TOCO_ERR_USB_NOT_MOUNTED   = 4,
    TOCO_ERR_BLE_NOT_CONNECTED = 5,
    TOCO_ERR_INVALID_STATE     = 6,
    TOCO_ERR_UNSUPPORTED       = 7,
} toco_err_code_t;

typedef enum {
    TOCO_EVT_BOOT_READY        = 1,
    TOCO_EVT_WATCHDOG_RELEASED = 2,
    TOCO_EVT_USB_MOUNTED       = 3,
    TOCO_EVT_USB_UNMOUNTED     = 4,
    TOCO_EVT_BLE_CONNECTED     = 5,
    TOCO_EVT_BLE_DISCONNECTED  = 6,
    TOCO_EVT_USB_SUSPENDED     = 7,
    TOCO_EVT_USB_RESUMED       = 8,
} toco_event_code_t;

typedef enum {
    TOCO_TOUCH_END_CONTINUE = 0x00,
    TOCO_TOUCH_END_RELEASE  = 0x01,
    TOCO_TOUCH_END_HOLD     = 0x02,
} toco_touch_end_mode_t;

typedef enum {
    TOCO_PLAYER_IDLE            = 0,
    TOCO_PLAYER_PLAYING         = 1,
    TOCO_PLAYER_HOLDING         = 2,
    TOCO_PLAYER_FAULT_RELEASING = 3,
} toco_player_state_t;

typedef enum {
    TOCO_BLE_STATE_DISABLED    = 0,
    TOCO_BLE_STATE_IDLE        = 1,
    TOCO_BLE_STATE_ADVERTISING = 2,
    TOCO_BLE_STATE_CONNECTED   = 3,
    TOCO_BLE_STATE_ENCRYPTED   = 4,
} toco_ble_state_t;

typedef enum {
    TOCO_BLE_OP_STATUS      = 0,
    TOCO_BLE_OP_CONNECT     = 1,
    TOCO_BLE_OP_DISCONNECT  = 2,
    TOCO_BLE_OP_PAIRING     = 3,
    TOCO_BLE_OP_CLEAR_BONDS = 4,
} toco_ble_op_t;

uint16_t toco_crc16_ccitt(const uint8_t *data, size_t len);
size_t toco_cobs_encode(const uint8_t *in, size_t len, uint8_t *out);
int toco_cobs_decode(const uint8_t *in, size_t len, uint8_t *out, size_t out_cap);

size_t toco_wire_pack(
    uint8_t msg_type,
    uint16_t seq,
    const uint8_t *payload,
    uint16_t payload_len,
    uint8_t *out_cobs,
    size_t out_cap
);

/* Returns 0 on success, -1 on format/length error, -2 on CRC error. */
int toco_wire_unpack(
    const uint8_t *cobs_frame,
    size_t cobs_len,
    uint8_t *msg_type,
    uint16_t *seq,
    uint8_t *payload_out,
    uint16_t *payload_len_out,
    uint16_t payload_cap
);

static inline uint16_t toco_rd_u16_le(const uint8_t *p) {
    return (uint16_t)p[0] | ((uint16_t)p[1] << 8);
}

static inline int16_t toco_rd_i16_le(const uint8_t *p) {
    return (int16_t)toco_rd_u16_le(p);
}

static inline void toco_wr_u16_le(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)(v & 0xFFU);
    p[1] = (uint8_t)((v >> 8) & 0xFFU);
}

static inline void toco_wr_u32_le(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v & 0xFFU);
    p[1] = (uint8_t)((v >> 8) & 0xFFU);
    p[2] = (uint8_t)((v >> 16) & 0xFFU);
    p[3] = (uint8_t)((v >> 24) & 0xFFU);
}
