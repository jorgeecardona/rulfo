#include "frame_internal.h"

#include <string.h>

static const uint8_t magic[4] = {'R', 'U', 'L', 'D'};

#define WATCH_BODY_SIZE 16

/* The rules of one kind that need only the header. Decode and encode share them. */
static rf_status check_dgram(const rf_header *header, uint64_t epoch) {
    uint8_t flags = header->flags;
    if (epoch == 0) {
        return RF_ERR_ARGUMENT;
    }
    switch (header->kind) {
    case RF_WATCH:
        if (flags != 0) {
            return RF_ERR_FLAGS;
        }
        if (header->key_len == 0) {
            return RF_ERR_KEY;
        }
        if (header->body_len != WATCH_BODY_SIZE) {
            return RF_ERR_BODY;
        }
        return header->argument != 0 ? RF_ERR_ARGUMENT : RF_OK;
    case RF_VALUE:
        if (flags != 0 && flags != RF_VALUE_NONE && flags != RF_VALUE_REFUSED &&
            flags != RF_VALUE_CURRENT) {
            return RF_ERR_FLAGS;
        }
        if (header->key_len != 0) {
            return RF_ERR_KEY;
        }
        if (flags != 0 && header->body_len != 0) {
            return RF_ERR_BODY;
        }
        return flags == RF_VALUE_REFUSED && header->argument != 0 ? RF_ERR_ARGUMENT : RF_OK;
    case RF_UNWATCH:
        if (flags != 0) {
            return RF_ERR_FLAGS;
        }
        if (header->key_len != 0) {
            return RF_ERR_KEY;
        }
        if (header->body_len != 0) {
            return RF_ERR_BODY;
        }
        return header->argument != 0 ? RF_ERR_ARGUMENT : RF_OK;
    default:
        return RF_ERR_KIND;
    }
}

rf_status rf_dgram_decode(const uint8_t *in, size_t len, rf_dgram *out) {
    if (len < RF_DGRAM_PREFACE_SIZE + RF_HEADER_SIZE || len > RF_DGRAM_MAX_SIZE) {
        return RF_ERR_LENGTH;
    }
    if (memcmp(in, magic, sizeof magic) != 0) {
        return RF_ERR_MAGIC;
    }
    if (in[4] != 1) {
        return RF_ERR_VERSION;
    }
    if (in[5] != 0 || in[6] != 0 || in[7] != 0) {
        return RF_ERR_RESERVED;
    }
    uint64_t epoch = rf_load_le(in + 8, 8);
    const uint8_t *frame = in + RF_DGRAM_PREFACE_SIZE;
    rf_header header;
    rf_status status = rf_header_read(frame, &header);
    if (status != RF_OK) {
        return status;
    }
    size_t rest = len - RF_DGRAM_PREFACE_SIZE - RF_HEADER_SIZE;
    if (header.key_len + header.body_len != rest) {
        return RF_ERR_LENGTH;
    }
    status = check_dgram(&header, epoch);
    if (status != RF_OK) {
        return status;
    }
    const uint8_t *key = frame + RF_HEADER_SIZE;
    const uint8_t *body = key + header.key_len;
    if (!rf_is_utf8(key, header.key_len)) {
        return RF_ERR_KEY;
    }

    rf_dgram read = {.kind = header.kind, .flags = header.flags, .id = header.id, .epoch = epoch};
    if (header.kind == RF_WATCH) {
        read.have.epoch = rf_load_le(body, 8);
        read.have.count = rf_load_le(body + 8, 8);
        read.key = (rf_bytes){.ptr = key, .len = header.key_len};
    } else if (header.kind == RF_VALUE) {
        read.count = header.argument;
        read.body = (rf_bytes){.ptr = body, .len = header.body_len};
    }
    *out = read;
    return RF_OK;
}

rf_status rf_dgram_encode(const rf_dgram *datagram, uint8_t *out, size_t cap, size_t *size) {
    uint8_t watch_body[WATCH_BODY_SIZE];
    /* Every field is read for every kind, so a field that the kind does not have is refused. */
    rf_header header = {.kind = datagram->kind,
                        .flags = datagram->flags,
                        .id = datagram->id,
                        .argument = datagram->count,
                        .key_len = datagram->key.len,
                        .body_len = datagram->body.len};
    const uint8_t *body = datagram->body.ptr;
    if (datagram->kind == RF_WATCH) {
        if (datagram->body.len != 0) {
            return RF_ERR_BODY;
        }
        rf_store_le(watch_body, datagram->have.epoch, 8);
        rf_store_le(watch_body + 8, datagram->have.count, 8);
        header.body_len = WATCH_BODY_SIZE;
        body = watch_body;
    }
    const uint8_t *key = datagram->key.ptr;
    if (header.key_len > RF_DGRAM_MAX_LENGTH || header.body_len > RF_DGRAM_MAX_LENGTH ||
        header.key_len + header.body_len > RF_DGRAM_MAX_LENGTH) {
        return RF_ERR_LENGTH;
    }
    rf_status status = check_dgram(&header, datagram->epoch);
    if (status != RF_OK) {
        return status;
    }
    if (!rf_is_utf8(key, header.key_len)) {
        return RF_ERR_KEY;
    }

    size_t total = RF_DGRAM_PREFACE_SIZE + RF_HEADER_SIZE + header.key_len + header.body_len;
    if (cap < total) {
        *size = total;
        return RF_ERR_SPACE;
    }
    memcpy(out, magic, sizeof magic);
    out[4] = 1;
    out[5] = 0;
    out[6] = 0;
    out[7] = 0;
    rf_store_le(out + 8, datagram->epoch, 8);
    rf_header_write(&header, out + RF_DGRAM_PREFACE_SIZE);
    uint8_t *at = out + RF_DGRAM_PREFACE_SIZE + RF_HEADER_SIZE;
    /* memcpy from NULL is undefined, even for 0 bytes. */
    if (header.key_len > 0) {
        memcpy(at, key, header.key_len);
    }
    if (header.body_len > 0) {
        memcpy(at + header.key_len, body, header.body_len);
    }
    *size = total;
    return RF_OK;
}

rf_take rf_dgram_take(rf_version have, uint64_t newest, const rf_dgram *value) {
    if (value->epoch < newest) {
        return RF_TAKE_DROP;
    }
    if (value->flags == RF_VALUE_REFUSED) {
        return RF_TAKE_REFUSED;
    }
    bool same = value->epoch == have.epoch && value->count == have.count;
    if (value->flags == RF_VALUE_CURRENT) {
        return same ? RF_TAKE_CURRENT : RF_TAKE_DROP;
    }
    bool newer = value->epoch > have.epoch ||
                 (value->epoch == have.epoch && value->count > have.count);
    return newer ? RF_TAKE_NEW : RF_TAKE_DROP;
}
