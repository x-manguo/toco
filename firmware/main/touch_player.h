/* Core-1 Hard-Real-Time 200Hz Touch Micro-Frame Player + HOLDING Micro-Tremor + Watchdog */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "generated_persona.h"
#include "wire_proto.h"

#define TOCO_TOUCH_RING_CAP 512U

void touch_player_init(void);

/* Parse and enqueue a TOUCH_STREAM payload. Sends ACK or ERR over UART. */
void touch_player_handle_stream(uint16_t seq, const uint8_t *payload, uint16_t payload_len);

/* Reset HOLDING watchdog TTL. Sends ACK or ERR over UART. */
void touch_player_handle_keepalive(uint16_t seq, const uint8_t *payload, uint16_t payload_len);

/* Immediately clear queue and smoothly release all active touches. */
void touch_player_abort(uint16_t abort_seq, bool send_done);

toco_player_state_t touch_player_get_state(void);
uint16_t touch_player_free_frames(void);
uint8_t touch_player_active_contacts(void);
