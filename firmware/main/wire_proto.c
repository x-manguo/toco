#include "wire_proto.h"

#include <string.h>

uint16_t toco_crc16_ccitt(const uint8_t *data, size_t len) {
    uint16_t crc = 0xFFFFU;
    for (size_t i = 0; i < len; ++i) {
        crc ^= (uint16_t)data[i] << 8;
        for (int b = 0; b < 8; ++b) {
            if (crc & 0x8000U) {
                crc = (uint16_t)((crc << 1) ^ 0x1021U);
            } else {
                crc = (uint16_t)(crc << 1);
            }
        }
    }
    return crc;
}

size_t toco_cobs_encode(const uint8_t *in, size_t len, uint8_t *out) {
    size_t read_idx = 0;
    size_t write_idx = 1;
    size_t code_idx = 0;
    uint8_t code = 1;

    while (read_idx < len) {
        if (in[read_idx] == 0x00U) {
            out[code_idx] = code;
            code = 1;
            code_idx = write_idx++;
            read_idx++;
        } else {
            out[write_idx++] = in[read_idx++];
            code++;
            if (code == 0xFFU) {
                out[code_idx] = code;
                code = 1;
                code_idx = write_idx++;
            }
        }
    }
    out[code_idx] = code;
    return write_idx;
}

int toco_cobs_decode(const uint8_t *in, size_t len, uint8_t *out, size_t out_cap) {
    if (len == 0) {
        return -1;
    }
    size_t read_idx = 0;
    size_t write_idx = 0;

    while (read_idx < len) {
        uint8_t code = in[read_idx];
        if (code == 0x00U || read_idx + code > len + 1) {
            return -1;
        }
        read_idx++;
        for (uint8_t i = 1; i < code; ++i) {
            if (read_idx >= len || write_idx >= out_cap) {
                return -1;
            }
            out[write_idx++] = in[read_idx++];
        }
        if (code < 0xFFU && read_idx < len) {
            if (write_idx >= out_cap) {
                return -1;
            }
            out[write_idx++] = 0x00U;
        }
    }
    return (int)write_idx;
}

size_t toco_wire_pack(
    uint8_t msg_type,
    uint16_t seq,
    const uint8_t *payload,
    uint16_t payload_len,
    uint8_t *out_cobs,
    size_t out_cap
) {
    if (payload_len > TOCO_WIRE_MAX_PAYLOAD) {
        return 0;
    }
    uint8_t raw[TOCO_WIRE_MAX_RAW];
    raw[0] = TOCO_WIRE_VER;
    raw[1] = msg_type;
    toco_wr_u16_le(&raw[2], seq);
    toco_wr_u16_le(&raw[4], payload_len);
    if (payload_len > 0 && payload != NULL) {
        memcpy(&raw[6], payload, payload_len);
    }
    size_t body_len = TOCO_WIRE_HDR_LEN + (size_t)payload_len;
    uint16_t crc = toco_crc16_ccitt(raw, body_len);
    toco_wr_u16_le(&raw[body_len], crc);
    size_t raw_len = body_len + TOCO_WIRE_CRC_LEN;

    /* Worst-case COBS overhead is 1 byte per 254 bytes + 1 byte + 1 trailing 0x00 */
    if (out_cap < raw_len + (raw_len / 254U) + 3U) {
        return 0;
    }
    size_t enc_len = toco_cobs_encode(raw, raw_len, out_cobs);
    out_cobs[enc_len++] = 0x00U;
    return enc_len;
}

int toco_wire_unpack(
    const uint8_t *cobs_frame,
    size_t cobs_len,
    uint8_t *msg_type,
    uint16_t *seq,
    uint8_t *payload_out,
    uint16_t *payload_len_out,
    uint16_t payload_cap
) {
    uint8_t raw[TOCO_WIRE_MAX_RAW];
    int raw_len = toco_cobs_decode(cobs_frame, cobs_len, raw, sizeof(raw));
    if (raw_len < (int)(TOCO_WIRE_HDR_LEN + TOCO_WIRE_CRC_LEN)) {
        return -1;
    }
    if (raw[0] != TOCO_WIRE_VER) {
        return -1;
    }
    uint16_t plen = toco_rd_u16_le(&raw[4]);
    if ((int)(TOCO_WIRE_HDR_LEN + plen + TOCO_WIRE_CRC_LEN) != raw_len) {
        return -1;
    }
    if (plen > payload_cap) {
        return -1;
    }
    uint16_t got_crc = toco_rd_u16_le(&raw[TOCO_WIRE_HDR_LEN + plen]);
    uint16_t exp_crc = toco_crc16_ccitt(raw, TOCO_WIRE_HDR_LEN + plen);
    if (got_crc != exp_crc) {
        return -2;
    }
    *msg_type = raw[1];
    *seq = toco_rd_u16_le(&raw[2]);
    *payload_len_out = plen;
    if (plen > 0 && payload_out != NULL) {
        memcpy(payload_out, &raw[6], plen);
    }
    return 0;
}
