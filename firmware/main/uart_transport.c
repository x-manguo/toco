#include "uart_transport.h"

#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp_timer.h"

#include "generated_persona.h"
#include "wire_proto.h"
#include "usb_touch_hid.h"
#include "touch_player.h"
#include "ble_kbd_hid.h"

#define TOCO_UART_NUM      UART_NUM_0
#define TOCO_UART_BAUD     921600
#define TOCO_UART_RX_BUF   4096
#define TOCO_UART_TX_BUF   2048

static SemaphoreHandle_t s_tx_mutex = NULL;
static uint8_t s_tx_buf[TOCO_WIRE_MAX_ENCODED];

void uart_send_raw(uint8_t msg_type, uint16_t seq, const void *payload, uint16_t payload_len) {
    if (s_tx_mutex == NULL) {
        return;
    }
    if (xSemaphoreTake(s_tx_mutex, pdMS_TO_TICKS(50)) != pdTRUE) {
        return;
    }
    size_t enc_len = toco_wire_pack(
        msg_type,
        seq,
        (const uint8_t *)payload,
        payload_len,
        s_tx_buf,
        sizeof(s_tx_buf)
    );
    if (enc_len > 0) {
        uart_write_bytes(TOCO_UART_NUM, (const char *)s_tx_buf, enc_len);
    }
    xSemaphoreGive(s_tx_mutex);
}

void uart_send_ack(uint16_t seq, uint16_t free_frames, uint8_t state) {
    uint8_t p[5];
    toco_wr_u16_le(&p[0], seq);
    toco_wr_u16_le(&p[2], free_frames);
    p[4] = state;
    uart_send_raw(TOCO_MSG_ACK, seq, p, sizeof(p));
}

void uart_send_done(uint16_t seq, uint32_t elapsed_ms, uint16_t frames_played, uint8_t final_state) {
    uint8_t p[9];
    toco_wr_u16_le(&p[0], seq);
    toco_wr_u32_le(&p[2], elapsed_ms);
    toco_wr_u16_le(&p[6], frames_played);
    p[8] = final_state;
    uart_send_raw(TOCO_MSG_DONE, seq, p, sizeof(p));
}

void uart_send_err(uint16_t seq, uint8_t err_code, uint16_t detail) {
    uint8_t p[5];
    toco_wr_u16_le(&p[0], seq);
    p[2] = err_code;
    toco_wr_u16_le(&p[3], detail);
    uart_send_raw(TOCO_MSG_ERR, seq, p, sizeof(p));
}

void uart_send_event(uint8_t event_code, uint32_t detail) {
    uint8_t p[5];
    p[0] = event_code;
    toco_wr_u32_le(&p[1], detail);
    uart_send_raw(TOCO_MSG_EVENT, 0, p, sizeof(p));
}

static void handle_hello(uint16_t seq) {
    /* fw_ver(3B) | max_contacts(1B) | ring_cap(2B) | usb_mounted(1B) | ble_state(1B) | persona_id(32B) */
    uint8_t p[40];
    memset(p, 0, sizeof(p));
    p[0] = TOCO_FW_VER_MAJOR;
    p[1] = TOCO_FW_VER_MINOR;
    p[2] = TOCO_FW_VER_PATCH;
    p[3] = (uint8_t)TOCO_TOUCH_MAX_CONTACTS;
    toco_wr_u16_le(&p[4], (uint16_t)TOCO_TOUCH_RING_CAP);
    p[6] = usb_touch_hid_is_mounted() ? 1U : 0U;
    p[7] = (uint8_t)ble_kbd_get_state();
    strncpy((char *)&p[8], TOCO_PERSONA_ID, 31);
    uart_send_raw(TOCO_MSG_HELLO_ACK, seq, p, sizeof(p));
}

static void handle_status(uint16_t seq) {
    /* usb_mounted(1B) | ble_state(1B) | player_state(1B) | active_contacts(1B) | free_frames(2B) | uptime_ms(4B) */
    uint8_t p[10];
    p[0] = usb_touch_hid_is_mounted() ? 1U : 0U;
    p[1] = (uint8_t)ble_kbd_get_state();
    p[2] = (uint8_t)touch_player_get_state();
    p[3] = touch_player_active_contacts();
    toco_wr_u16_le(&p[4], touch_player_free_frames());
    toco_wr_u32_le(&p[6], (uint32_t)(esp_timer_get_time() / 1000LL));
    uart_send_raw(TOCO_MSG_STATUS_RSP, seq, p, sizeof(p));
}

static void dispatch_frame(uint8_t msg_type, uint16_t seq, const uint8_t *payload, uint16_t payload_len) {
    switch (msg_type) {
        case TOCO_MSG_HELLO:
            handle_hello(seq);
            break;
        case TOCO_MSG_STATUS:
            handle_status(seq);
            break;
        case TOCO_MSG_TOUCH_STREAM:
            touch_player_handle_stream(seq, payload, payload_len);
            break;
        case TOCO_MSG_TOUCH_KEEPALIVE:
            touch_player_handle_keepalive(seq, payload, payload_len);
            break;
        case TOCO_MSG_KEY_SEQ:
            ble_kbd_handle_key_seq(seq, payload, payload_len);
            break;
        case TOCO_MSG_BLE_CTRL:
            ble_kbd_handle_ctrl(seq, payload, payload_len);
            break;
        case TOCO_MSG_ABORT:
            ble_kbd_abort();
            touch_player_abort(seq, true);
            break;
        default:
            uart_send_err(seq, TOCO_ERR_UNSUPPORTED, msg_type);
            break;
    }
}

static void uart_rx_task(void *arg) {
    (void)arg;
    static uint8_t rx_chunk[256];
    static uint8_t frame_buf[TOCO_WIRE_MAX_ENCODED];
    static uint8_t payload_buf[TOCO_WIRE_MAX_PAYLOAD];
    size_t frame_len = 0;

    while (true) {
        int n = uart_read_bytes(TOCO_UART_NUM, rx_chunk, sizeof(rx_chunk), pdMS_TO_TICKS(10));
        if (n <= 0) {
            continue;
        }
        for (int i = 0; i < n; ++i) {
            uint8_t b = rx_chunk[i];
            if (b == 0x00U) {
                if (frame_len > 0) {
                    uint8_t mtype = 0;
                    uint16_t seq = 0;
                    uint16_t plen = 0;
                    int rc = toco_wire_unpack(
                        frame_buf,
                        frame_len,
                        &mtype,
                        &seq,
                        payload_buf,
                        &plen,
                        sizeof(payload_buf)
                    );
                    if (rc == 0) {
                        dispatch_frame(mtype, seq, payload_buf, plen);
                    } else if (rc == -2) {
                        uart_send_err(0, TOCO_ERR_CRC_BAD, (uint16_t)frame_len);
                    }
                    frame_len = 0;
                }
            } else {
                if (frame_len < sizeof(frame_buf)) {
                    frame_buf[frame_len++] = b;
                } else {
                    /* Overflow: drop until next 0x00 frame delimiter */
                    frame_len = 0;
                }
            }
        }
    }
}

void uart_transport_init(void) {
    s_tx_mutex = xSemaphoreCreateMutex();
    const uart_config_t cfg = {
        .baud_rate  = TOCO_UART_BAUD,
        .data_bits  = UART_DATA_8_BITS,
        .parity     = UART_PARITY_DISABLE,
        .stop_bits  = UART_STOP_BITS_1,
        .flow_ctrl  = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_ERROR_CHECK(uart_driver_install(TOCO_UART_NUM, TOCO_UART_RX_BUF, TOCO_UART_TX_BUF, 0, NULL, 0));
    ESP_ERROR_CHECK(uart_param_config(TOCO_UART_NUM, &cfg));
    ESP_ERROR_CHECK(uart_set_pin(TOCO_UART_NUM, GPIO_NUM_43, GPIO_NUM_44, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE));

    xTaskCreatePinnedToCore(uart_rx_task, "toco_uart_rx", 4096, NULL, 10, NULL, 0);
}
