/* Core-0 UART0 Transport (CH343, 921600bps, Toco Wire Protocol v1) */
#pragma once

#include <stdint.h>

void uart_transport_init(void);

void uart_send_raw(uint8_t msg_type, uint16_t seq, const void *payload, uint16_t payload_len);
void uart_send_ack(uint16_t seq, uint16_t free_frames, uint8_t state);
void uart_send_done(uint16_t seq, uint32_t elapsed_ms, uint16_t frames_played, uint8_t final_state);
void uart_send_err(uint16_t seq, uint8_t err_code, uint16_t detail);
void uart_send_event(uint8_t event_code, uint32_t detail);
