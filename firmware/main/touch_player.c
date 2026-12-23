#include "touch_player.h"

#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_timer.h"
#include "usb_touch_hid.h"
#include "uart_transport.h"

#define TOCO_HOLD_INTERVAL_US      8000LL   /* 125 Hz subtle breathing micro-tremor */
#define TOCO_DEFAULT_TTL_MS        15000U
#define TOCO_MAX_TTL_MS            30000U
#define TOCO_MIN_TTL_MS            1000U
#define TOCO_MAX_FRAME_DT_MS       500U

typedef struct {
    uint16_t           dt_ms;
    uint8_t            contact_count;
    uint8_t            end_mode;      /* toco_touch_end_mode_t */
    uint16_t           done_seq;      /* non-zero on last frame when DONE should be emitted */
    uint16_t           ttl_ms;        /* watchdog TTL update */
    toco_hid_mt_slot_t contacts[TOCO_TOUCH_MAX_CONTACTS];
} touch_q_frame_t;

static touch_q_frame_t s_ring[TOCO_TOUCH_RING_CAP];
static volatile uint16_t s_q_head = 0;
static volatile uint16_t s_q_tail = 0;
static volatile uint16_t s_q_count = 0;
static portMUX_TYPE s_q_mux = portMUX_INITIALIZER_UNLOCKED;

static volatile toco_player_state_t s_state = TOCO_PLAYER_IDLE;
static volatile uint8_t s_active_contacts = 0;
static volatile bool s_abort_req = false;
static volatile bool s_abort_send_done = false;
static volatile uint16_t s_abort_seq = 0;
static volatile int64_t s_watchdog_deadline_us = 0;

/* Track currently active contacts for HOLDING micro-tremor & graceful release */
static toco_hid_mt_slot_t s_hold_anchor[TOCO_TOUCH_MAX_CONTACTS];
static uint8_t s_hold_count = 0;

/* Sequence timing metrics */
static int64_t s_seq_start_us = 0;
static uint16_t s_seq_frames_played = 0;
static bool s_seq_active = false;

/* Fast deterministic xorshift32 for gentle biological micro-tremor */
static uint32_t s_rng = 0xA341316CU;
static inline int32_t next_jitter(int32_t max_abs) {
    uint32_t x = s_rng;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    s_rng = x;
    int32_t span = (max_abs * 2) + 1;
    return (int32_t)(x % (uint32_t)span) - max_abs;
}

static inline uint16_t clamp_u16(int32_t v, uint16_t lo, uint16_t hi) {
    if (v < (int32_t)lo) return lo;
    if (v > (int32_t)hi) return hi;
    return (uint16_t)v;
}

static inline uint8_t clamp_u8(int32_t v, uint8_t lo, uint8_t hi) {
    if (v < (int32_t)lo) return lo;
    if (v > (int32_t)hi) return hi;
    return (uint8_t)v;
}

static uint16_t current_scan_time_100us(void) {
    return (uint16_t)((esp_timer_get_time() / 100LL) & 0xFFFFLL);
}

static void emit_mt_report(const toco_hid_mt_slot_t *slots, uint8_t count) {
    toco_hid_mt_report_t rep;
    memset(&rep, 0, sizeof(rep));
    uint8_t n = (count > TOCO_TOUCH_MAX_CONTACTS) ? TOCO_TOUCH_MAX_CONTACTS : count;
    for (uint8_t i = 0; i < n; ++i) {
        rep.slots[i] = slots[i];
        rep.slots[i].x = clamp_u16(rep.slots[i].x, 0, TOCO_TOUCH_LOGICAL_MAX_X);
        rep.slots[i].y = clamp_u16(rep.slots[i].y, 0, TOCO_TOUCH_LOGICAL_MAX_Y);
        rep.slots[i].reserved = 0;
    }
    rep.scan_time = current_scan_time_100us();
    rep.count = n;
    usb_touch_hid_send_report(&rep);
}

static void update_hold_anchor(const toco_hid_mt_slot_t *slots, uint8_t count) {
    uint8_t active = 0;
    for (uint8_t i = 0; i < count && i < TOCO_TOUCH_MAX_CONTACTS; ++i) {
        if (slots[i].flags & 0x01U) {
            s_hold_anchor[active++] = slots[i];
        }
    }
    s_hold_count = active;
    s_active_contacts = active;
}

/* Smoothly taper pressure/ellipse over 3 frames (~18ms) then send tip=0 with count=active */
static void perform_graceful_release(void) {
    if (s_hold_count == 0) {
        s_active_contacts = 0;
        return;
    }
    static const uint8_t scales[3] = {65, 30, 0};
    for (int step = 0; step < 3; ++step) {
        toco_hid_mt_slot_t tmp[TOCO_TOUCH_MAX_CONTACTS];
        memset(tmp, 0, sizeof(tmp));
        for (uint8_t i = 0; i < s_hold_count; ++i) {
            tmp[i] = s_hold_anchor[i];
            if (scales[step] == 0) {
                /* Linux hid-multitouch requires count>0 with tip=0 to release slots cleanly */
                tmp[i].flags = 0x00U;
                tmp[i].pressure = 0;
                tmp[i].width = 0;
                tmp[i].height = 0;
            } else {
                tmp[i].flags = 0x03U;
                tmp[i].pressure = (uint8_t)((tmp[i].pressure * scales[step]) / 100U);
                tmp[i].width    = (uint8_t)((tmp[i].width    * scales[step]) / 100U);
                tmp[i].height   = (uint8_t)((tmp[i].height   * scales[step]) / 100U);
            }
        }
        emit_mt_report(tmp, s_hold_count);
        if (step < 2) {
            vTaskDelay(pdMS_TO_TICKS(6));
        }
    }
    s_hold_count = 0;
    s_active_contacts = 0;
}

static bool pop_frame(touch_q_frame_t *out) {
    bool ok = false;
    portENTER_CRITICAL(&s_q_mux);
    if (s_q_count > 0) {
        *out = s_ring[s_q_head];
        s_q_head = (uint16_t)((s_q_head + 1U) % TOCO_TOUCH_RING_CAP);
        s_q_count--;
        ok = true;
    }
    portEXIT_CRITICAL(&s_q_mux);
    return ok;
}

static void clear_queue(void) {
    portENTER_CRITICAL(&s_q_mux);
    s_q_head = 0;
    s_q_tail = 0;
    s_q_count = 0;
    portEXIT_CRITICAL(&s_q_mux);
}

static void touch_player_task(void *arg) {
    (void)arg;
    int64_t last_hold_emit_us = 0;
    int32_t jitter_x = 0, jitter_y = 0, jitter_p = 0;

    while (true) {
        /* 1. Highest priority: ABORT */
        if (s_abort_req) {
            bool do_done = s_abort_send_done;
            uint16_t aseq = s_abort_seq;
            s_abort_req = false;
            s_state = TOCO_PLAYER_FAULT_RELEASING;
            clear_queue();
            perform_graceful_release();
            s_seq_active = false;
            s_watchdog_deadline_us = 0;
            s_state = TOCO_PLAYER_IDLE;
            if (do_done) {
                uart_send_done(aseq, 0, 0, (uint8_t)s_state);
            }
            continue;
        }

        /* 2. Check queued frames */
        touch_q_frame_t f;
        if (pop_frame(&f)) {
            int64_t now_us = esp_timer_get_time();
            if (!s_seq_active) {
                s_seq_start_us = now_us;
                s_seq_frames_played = 0;
                s_seq_active = true;
            }
            s_state = TOCO_PLAYER_PLAYING;

            /* Precise wait for dt_ms before emitting frame */
            if (f.dt_ms > 0) {
                int64_t target_us = now_us + ((int64_t)f.dt_ms * 1000LL);
                while (true) {
                    if (s_abort_req) {
                        break;
                    }
                    int64_t rem_us = target_us - esp_timer_get_time();
                    if (rem_us <= 0) {
                        break;
                    }
                    if (rem_us > 1500) {
                        vTaskDelay(pdMS_TO_TICKS(1));
                    } else {
                        esp_rom_delay_us((uint32_t)rem_us);
                        break;
                    }
                }
                if (s_abort_req) {
                    continue;
                }
            }

            emit_mt_report(f.contacts, f.contact_count);
            update_hold_anchor(f.contacts, f.contact_count);
            s_seq_frames_played++;

            int64_t after_us = esp_timer_get_time();
            if (s_hold_count > 0) {
                uint32_t ttl = f.ttl_ms;
                if (ttl < TOCO_MIN_TTL_MS) ttl = TOCO_DEFAULT_TTL_MS;
                if (ttl > TOCO_MAX_TTL_MS) ttl = TOCO_MAX_TTL_MS;
                s_watchdog_deadline_us = after_us + ((int64_t)ttl * 1000LL);
            } else {
                s_watchdog_deadline_us = 0;
            }

            if (f.end_mode == TOCO_TOUCH_END_RELEASE) {
                /* Ensure no dangling finger remains down even if host forgot tip=0 */
                if (s_hold_count > 0) {
                    perform_graceful_release();
                }
                s_watchdog_deadline_us = 0;
                s_state = TOCO_PLAYER_IDLE;
                if (f.done_seq != 0) {
                    uint32_t elapsed_ms = (uint32_t)((esp_timer_get_time() - s_seq_start_us) / 1000LL);
                    uart_send_done(f.done_seq, elapsed_ms, s_seq_frames_played, (uint8_t)s_state);
                }
                s_seq_active = false;
            } else if (f.end_mode == TOCO_TOUCH_END_HOLD) {
                s_state = (s_hold_count > 0) ? TOCO_PLAYER_HOLDING : TOCO_PLAYER_IDLE;
                last_hold_emit_us = after_us;
                jitter_x = 0;
                jitter_y = 0;
                jitter_p = 0;
                if (f.done_seq != 0) {
                    uint32_t elapsed_ms = (uint32_t)((after_us - s_seq_start_us) / 1000LL);
                    uart_send_done(f.done_seq, elapsed_ms, s_seq_frames_played, (uint8_t)s_state);
                }
                s_seq_active = false;
            }
            continue;
        }

        /* 3. Queue empty: handle HOLDING micro-tremor & watchdog */
        int64_t now_us = esp_timer_get_time();
        if (s_hold_count > 0 && s_watchdog_deadline_us > 0 && now_us >= s_watchdog_deadline_us) {
            s_state = TOCO_PLAYER_FAULT_RELEASING;
            perform_graceful_release();
            s_watchdog_deadline_us = 0;
            s_seq_active = false;
            s_state = TOCO_PLAYER_IDLE;
            uart_send_event(TOCO_EVT_WATCHDOG_RELEASED, 0);
            continue;
        }

        if (s_state == TOCO_PLAYER_HOLDING && s_hold_count > 0) {
            if ((now_us - last_hold_emit_us) >= TOCO_HOLD_INTERVAL_US) {
                /* Gentle bounded random walk simulating physiological finger holding */
                jitter_x = (jitter_x + next_jitter(1));
                if (jitter_x > 2) jitter_x = 2;
                if (jitter_x < -2) jitter_x = -2;
                jitter_y = (jitter_y + next_jitter(1));
                if (jitter_y > 2) jitter_y = 2;
                if (jitter_y < -2) jitter_y = -2;
                jitter_p = (jitter_p + next_jitter(1));
                if (jitter_p > 3) jitter_p = 3;
                if (jitter_p < -3) jitter_p = -3;

                toco_hid_mt_slot_t tmp[TOCO_TOUCH_MAX_CONTACTS];
                memset(tmp, 0, sizeof(tmp));
                for (uint8_t i = 0; i < s_hold_count; ++i) {
                    tmp[i] = s_hold_anchor[i];
                    tmp[i].x = clamp_u16((int32_t)tmp[i].x + jitter_x, 0, TOCO_TOUCH_LOGICAL_MAX_X);
                    tmp[i].y = clamp_u16((int32_t)tmp[i].y + jitter_y, 0, TOCO_TOUCH_LOGICAL_MAX_Y);
                    tmp[i].pressure = clamp_u8((int32_t)tmp[i].pressure + jitter_p, 8, 255);
                }
                emit_mt_report(tmp, s_hold_count);
                last_hold_emit_us = now_us;
            }
        }

        vTaskDelay(pdMS_TO_TICKS(1));
    }
}

void touch_player_init(void) {
    xTaskCreatePinnedToCore(
        touch_player_task,
        "toco_touch",
        4096,
        NULL,
        configMAX_PRIORITIES - 2,
        NULL,
        1 /* Core 1: isolated from BLE & UART on Core 0 */
    );
}

void touch_player_handle_stream(uint16_t seq, const uint8_t *payload, uint16_t payload_len) {
    if (usb_hid_get_profile() != TOCO_OS_PROFILE_ANDROID) {
        uart_send_err(seq, TOCO_ERR_UNSUPPORTED, TOCO_MSG_TOUCH_STREAM);
        return;
    }
    if (!usb_touch_hid_is_mounted()) {
        uart_send_err(seq, TOCO_ERR_USB_NOT_MOUNTED, 0);
        return;
    }
    if (payload_len < 4) {
        uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 1);
        return;
    }
    uint8_t end_mode = payload[0];
    uint16_t ttl_ms = toco_rd_u16_le(&payload[1]);
    uint8_t frame_count = payload[3];

    if (end_mode > TOCO_TOUCH_END_HOLD || frame_count == 0) {
        uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 2);
        return;
    }

    /* Pass 1: validate entire payload cleanly before mutating queue */
    size_t off = 4;
    for (uint8_t i = 0; i < frame_count; ++i) {
        if (off + 3 > payload_len) {
            uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 3);
            return;
        }
        uint8_t ccnt = payload[off + 2];
        if (ccnt > TOCO_TOUCH_MAX_CONTACTS) {
            uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 4);
            return;
        }
        off += 3 + (size_t)ccnt * 9U;
        if (off > payload_len) {
            uart_send_err(seq, TOCO_ERR_BAD_FORMAT, 5);
            return;
        }
    }

    /* Check free capacity atomically */
    portENTER_CRITICAL(&s_q_mux);
    uint16_t free_slots = (uint16_t)(TOCO_TOUCH_RING_CAP - s_q_count);
    if (free_slots < frame_count) {
        portEXIT_CRITICAL(&s_q_mux);
        uart_send_err(seq, TOCO_ERR_QUEUE_FULL, free_slots);
        return;
    }

    /* Pass 2: enqueue */
    off = 4;
    for (uint8_t i = 0; i < frame_count; ++i) {
        touch_q_frame_t *dst = &s_ring[s_q_tail];
        memset(dst, 0, sizeof(*dst));
        uint16_t dt = toco_rd_u16_le(&payload[off]);
        if (dt > TOCO_MAX_FRAME_DT_MS) {
            dt = TOCO_MAX_FRAME_DT_MS;
        }
        dst->dt_ms = dt;
        uint8_t ccnt = payload[off + 2];
        dst->contact_count = ccnt;
        dst->ttl_ms = ttl_ms;
        if (i + 1 == frame_count) {
            dst->end_mode = end_mode;
            dst->done_seq = (end_mode != TOCO_TOUCH_END_CONTINUE) ? seq : 0;
        } else {
            dst->end_mode = TOCO_TOUCH_END_CONTINUE;
            dst->done_seq = 0;
        }
        off += 3;
        for (uint8_t c = 0; c < ccnt; ++c) {
            const uint8_t *p = &payload[off];
            dst->contacts[c].flags      = p[0] & 0x03U;
            dst->contacts[c].contact_id = p[1];
            dst->contacts[c].x          = clamp_u16(toco_rd_u16_le(&p[2]), 0, TOCO_TOUCH_LOGICAL_MAX_X);
            dst->contacts[c].y          = clamp_u16(toco_rd_u16_le(&p[4]), 0, TOCO_TOUCH_LOGICAL_MAX_Y);
            dst->contacts[c].pressure   = p[6];
            dst->contacts[c].width      = p[7];
            dst->contacts[c].height     = p[8];
            dst->contacts[c].reserved   = 0;
            off += 9;
        }
        s_q_tail = (uint16_t)((s_q_tail + 1U) % TOCO_TOUCH_RING_CAP);
        s_q_count++;
    }
    uint16_t rem_free = (uint16_t)(TOCO_TOUCH_RING_CAP - s_q_count);
    portEXIT_CRITICAL(&s_q_mux);

    uart_send_ack(seq, rem_free, (uint8_t)s_state);
}

void touch_player_handle_keepalive(uint16_t seq, const uint8_t *payload, uint16_t payload_len) {
    uint16_t ttl_ms = TOCO_DEFAULT_TTL_MS;
    if (payload_len >= 2) {
        ttl_ms = toco_rd_u16_le(payload);
    }
    if (ttl_ms < TOCO_MIN_TTL_MS) ttl_ms = TOCO_MIN_TTL_MS;
    if (ttl_ms > TOCO_MAX_TTL_MS) ttl_ms = TOCO_MAX_TTL_MS;

    if (s_hold_count > 0) {
        s_watchdog_deadline_us = esp_timer_get_time() + ((int64_t)ttl_ms * 1000LL);
    }
    uart_send_ack(seq, touch_player_free_frames(), (uint8_t)s_state);
}

void touch_player_abort(uint16_t abort_seq, bool send_done) {
    s_abort_seq = abort_seq;
    s_abort_send_done = send_done;
    s_abort_req = true;
}

toco_player_state_t touch_player_get_state(void) {
    return s_state;
}

uint16_t touch_player_free_frames(void) {
    portENTER_CRITICAL(&s_q_mux);
    uint16_t f = (uint16_t)(TOCO_TOUCH_RING_CAP - s_q_count);
    portEXIT_CRITICAL(&s_q_mux);
    return f;
}

uint8_t touch_player_active_contacts(void) {
    return s_active_contacts;
}
