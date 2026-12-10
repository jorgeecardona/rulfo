/* The datagrams of `latest` (docs/wire-format.md, "Datagrams"): each rule has a case that fails
 * without it. */
#include "check.h"
#include "rulfo.h"

#include <string.h>

static rf_id id16(void) {
    rf_id id;
    for (size_t i = 0; i < sizeof id.bytes; i++) {
        id.bytes[i] = (uint8_t)(0xA0 + i);
    }
    return id;
}

static rf_dgram watch(uint64_t session, const char *key, rf_version have) {
    return (rf_dgram){.kind = RF_WATCH,
                      .id = id16(),
                      .epoch = session,
                      .have = have,
                      .key = {(const uint8_t *)key, strlen(key)}};
}

static rf_dgram value(uint64_t start, uint64_t count, uint8_t flags, const char *body) {
    return (rf_dgram){.kind = RF_VALUE,
                      .flags = flags,
                      .id = id16(),
                      .epoch = start,
                      .count = count,
                      .body = {(const uint8_t *)body, strlen(body)}};
}

static size_t encode(const rf_dgram *d, uint8_t out[RF_DGRAM_MAX_SIZE]) {
    size_t size = 0;
    CHECK(rf_dgram_encode(d, out, RF_DGRAM_MAX_SIZE, &size) == RF_OK);
    return size;
}

static rf_status decode(const uint8_t *in, size_t len) {
    rf_dgram out;
    return rf_dgram_decode(in, len, &out);
}

static void test_known_bytes(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    rf_dgram v = value(0x0102030405060708u, 7, 0, "hi");
    size_t size = encode(&v, out);
    uint8_t expected_preface[16] = {'R', 'U', 'L', 'D', 1, 0, 0, 0,
                                    8,   7,   6,   5,   4, 3, 2, 1};
    CHECK(size == 48 + 2);
    CHECK(memcmp(out, expected_preface, sizeof expected_preface) == 0);
    /* The frame: length 2, kind 0x11, no flags, no key, the id, the count 7. */
    CHECK(out[16] == 2 && out[17] == 0 && out[18] == 0 && out[19] == 0);
    CHECK(out[20] == RF_VALUE && out[21] == 0 && out[22] == 0 && out[23] == 0);
    CHECK(memcmp(out + 24, id16().bytes, 16) == 0);
    CHECK(out[40] == 7 && out[41] == 0);
    CHECK(out[48] == 'h' && out[49] == 'i');

    rf_dgram back;
    CHECK(rf_dgram_decode(out, size, &back) == RF_OK);
    CHECK(back.kind == RF_VALUE && back.epoch == 0x0102030405060708u && back.count == 7);
    CHECK(back.body.len == 2 && back.body.ptr == out + 48);
    CHECK(back.key.len == 0);
}

static void test_watch_round_trip(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    rf_dgram w = watch(99, "temp/room", (rf_version){5, 6});
    size_t size = encode(&w, out);
    CHECK(size == 48 + 9 + 16);
    rf_dgram back;
    CHECK(rf_dgram_decode(out, size, &back) == RF_OK);
    CHECK(back.kind == RF_WATCH && back.epoch == 99);
    CHECK(back.have.epoch == 5 && back.have.count == 6);
    CHECK(back.key.len == 9 && memcmp(back.key.ptr, "temp/room", 9) == 0);
    CHECK(memcmp(back.id.bytes, id16().bytes, 16) == 0);

    /* The stream does not take the frame of a WATCH with a body: the rules differ. */
    rf_frame frame;
    size_t used = 0;
    CHECK(rf_frame_decode(out + RF_DGRAM_PREFACE_SIZE, size - RF_DGRAM_PREFACE_SIZE,
                          RF_DEFAULT_MAX_LENGTH, &frame, &used) == RF_ERR_BODY);

    /* Before any VALUE: both 0. */
    w = watch(99, "k", (rf_version){0, 0});
    CHECK(rf_dgram_encode(&w, out, sizeof out, &size) == RF_OK);
}

static void test_unwatch_and_flags(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    rf_dgram u = {.kind = RF_UNWATCH, .id = id16(), .epoch = 3};
    size_t size = encode(&u, out);
    CHECK(size == 48);
    CHECK(decode(out, size) == RF_OK);

    uint8_t flags[] = {RF_VALUE_NONE, RF_VALUE_REFUSED, RF_VALUE_CURRENT};
    for (size_t i = 0; i < sizeof flags; i++) {
        rf_dgram v = value(1, flags[i] == RF_VALUE_REFUSED ? 0 : 4, flags[i], "");
        size = encode(&v, out);
        CHECK(size == 48);
        rf_dgram back;
        CHECK(rf_dgram_decode(out, size, &back) == RF_OK && back.flags == flags[i]);
    }
}

static void test_sizes(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE + 1];
    rf_dgram v = value(1, 1, 0, "x");
    size_t size = encode(&v, out);

    CHECK(decode(out, 47) == RF_ERR_LENGTH);
    CHECK(decode(out, 0) == RF_ERR_LENGTH);
    /* `length` is one more, or one less, than the rest. */
    CHECK(decode(out, size - 1) == RF_ERR_LENGTH);
    CHECK(decode(out, size + 1) == RF_ERR_LENGTH);

    /* Exactly 1200 is taken, and 1201 is dropped. */
    uint8_t big[RF_DGRAM_MAX_SIZE + 1];
    uint8_t bytes[RF_DGRAM_MAX_LENGTH];
    memset(bytes, 'a', sizeof bytes);
    rf_dgram full = {.kind = RF_VALUE, .id = id16(), .epoch = 1, .count = 1,
                     .body = {bytes, sizeof bytes}};
    size = encode(&full, big);
    CHECK(size == RF_DGRAM_MAX_SIZE);
    CHECK(decode(big, size) == RF_OK);
    big[size] = 'a';
    CHECK(decode(big, size + 1) == RF_ERR_LENGTH);
    /* Even when `length` says what is left, 1201 bytes are too many. */
    big[16] = (uint8_t)((RF_DGRAM_MAX_LENGTH + 1) & 0xFF);
    big[17] = (uint8_t)((RF_DGRAM_MAX_LENGTH + 1) >> 8);
    CHECK(decode(big, size + 1) == RF_ERR_LENGTH);

    /* The encoder refuses one byte more, and writes nothing. */
    uint8_t more[RF_DGRAM_MAX_LENGTH + 1];
    memset(more, 'a', sizeof more);
    full.body = (rf_bytes){more, sizeof more};
    uint8_t untouched[RF_DGRAM_MAX_SIZE + 1];
    memset(untouched, 0x5A, sizeof untouched);
    CHECK(rf_dgram_encode(&full, untouched, sizeof untouched, &size) == RF_ERR_LENGTH);
    CHECK(untouched[0] == 0x5A);

    /* Key and body together are counted. */
    rf_dgram w = watch(1, "kkkkkkkkkk", (rf_version){0, 0});
    uint8_t long_key[RF_DGRAM_MAX_LENGTH];
    memset(long_key, 'k', sizeof long_key);
    w.key = (rf_bytes){long_key, RF_DGRAM_MAX_LENGTH - 16};
    CHECK(rf_dgram_encode(&w, untouched, sizeof untouched, &size) == RF_OK);
    w.key.len += 1;
    CHECK(rf_dgram_encode(&w, untouched, sizeof untouched, &size) == RF_ERR_LENGTH);
}

static void test_encode_refuses_what_the_kind_does_not_have(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    size_t size = 0;
    rf_dgram v = value(1, 1, 0, "x");
    v.key = (rf_bytes){(const uint8_t *)"k", 1};
    CHECK(rf_dgram_encode(&v, out, sizeof out, &size) == RF_ERR_KEY);

    rf_dgram w = watch(1, "k", (rf_version){0, 0});
    w.count = 9;
    CHECK(rf_dgram_encode(&w, out, sizeof out, &size) == RF_ERR_ARGUMENT);
    w.count = 0;
    w.body = (rf_bytes){(const uint8_t *)"x", 1};
    CHECK(rf_dgram_encode(&w, out, sizeof out, &size) == RF_ERR_BODY);

    rf_dgram u = {.kind = RF_UNWATCH, .id = id16(), .epoch = 3};
    u.key = (rf_bytes){(const uint8_t *)"k", 1};
    CHECK(rf_dgram_encode(&u, out, sizeof out, &size) == RF_ERR_KEY);
    u.key = (rf_bytes){NULL, 0};
    u.body = (rf_bytes){(const uint8_t *)"x", 1};
    CHECK(rf_dgram_encode(&u, out, sizeof out, &size) == RF_ERR_BODY);
    u.body = (rf_bytes){NULL, 0};
    u.count = 1;
    CHECK(rf_dgram_encode(&u, out, sizeof out, &size) == RF_ERR_ARGUMENT);
}

static void test_encode_space(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    rf_dgram v = value(1, 1, 0, "abc");
    size_t size = 0;
    CHECK(rf_dgram_encode(&v, out, 50, &size) == RF_ERR_SPACE);
    CHECK(size == 51);
}

static void test_preface_rules(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    rf_dgram v = value(1, 1, 0, "x");
    size_t size = encode(&v, out);

    uint8_t copy[RF_DGRAM_MAX_SIZE];
    memcpy(copy, out, size);
    memcpy(copy, "RULF", 4); /* the magic of a stream */
    CHECK(decode(copy, size) == RF_ERR_MAGIC);

    memcpy(copy, out, size);
    copy[4] = 2;
    CHECK(decode(copy, size) == RF_ERR_VERSION);
    copy[4] = 0;
    CHECK(decode(copy, size) == RF_ERR_VERSION);

    for (size_t i = 5; i < 8; i++) {
        memcpy(copy, out, size);
        copy[i] = 1;
        CHECK(decode(copy, size) == RF_ERR_RESERVED);
    }

    memcpy(copy, out, size);
    memset(copy + 8, 0, 8);
    CHECK(decode(copy, size) == RF_ERR_ARGUMENT);
    rf_dgram zero = value(0, 1, 0, "x");
    CHECK(rf_dgram_encode(&zero, copy, sizeof copy, &size) == RF_ERR_ARGUMENT);
}

static void test_kinds(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    rf_dgram v = value(1, 1, 0, "x");
    size_t size = encode(&v, out);
    uint8_t kinds[] = {RF_REQUEST, RF_REPLY, RF_END, RF_CLOCK, RF_PING,
                       RF_STOP,    RF_DATA,  RF_ACK, 0,        0x15};
    for (size_t i = 0; i < sizeof kinds; i++) {
        uint8_t copy[RF_DGRAM_MAX_SIZE];
        memcpy(copy, out, size);
        copy[20] = kinds[i];
        CHECK(decode(copy, size) == RF_ERR_KIND);
    }
}

static void test_watch_rules(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    rf_dgram w = watch(1, "k", (rf_version){0, 0});
    size_t size = encode(&w, out);
    uint8_t copy[RF_DGRAM_MAX_SIZE];

    /* The body is 16 bytes: 15 and 17 are refused. */
    memcpy(copy, out, size);
    copy[16] = (uint8_t)(copy[16] - 1);
    CHECK(decode(copy, size - 1) == RF_ERR_BODY);
    memcpy(copy, out, size);
    copy[16] = (uint8_t)(copy[16] + 1);
    copy[size] = 0;
    CHECK(decode(copy, size + 1) == RF_ERR_BODY);

    /* An empty key. */
    memcpy(copy, out, size);
    copy[22] = 0;
    copy[23] = 0;
    CHECK(decode(copy, size) == RF_ERR_KEY);
    rf_dgram empty = watch(1, "", (rf_version){0, 0});
    CHECK(rf_dgram_encode(&empty, copy, sizeof copy, &size) == RF_ERR_KEY);

    /* A key that is not UTF-8. */
    rf_dgram bad = watch(1, "\xC0\x80", (rf_version){0, 0});
    CHECK(rf_dgram_encode(&bad, copy, sizeof copy, &size) == RF_ERR_KEY);
    memcpy(copy, out, size = encode(&w, out));
    copy[48] = 0xFF;
    CHECK(decode(copy, size) == RF_ERR_KEY);

    /* A flag, and an argument. */
    memcpy(copy, out, size);
    copy[21] = 1;
    CHECK(decode(copy, size) == RF_ERR_FLAGS);
    memcpy(copy, out, size);
    copy[40] = 1;
    CHECK(decode(copy, size) == RF_ERR_ARGUMENT);
}

static void test_value_rules(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    uint8_t copy[RF_DGRAM_MAX_SIZE];
    rf_dgram v = value(1, 1, 0, "x");
    size_t size = encode(&v, out);

    /* A VALUE has no key. */
    memcpy(copy, out, size);
    copy[22] = 1;
    CHECK(decode(copy, size) == RF_ERR_KEY);

    /* Flag 8, and two flags. */
    uint8_t bad_flags[] = {0x08, 0x03, 0x05, 0x06, 0x07, 0x80};
    for (size_t i = 0; i < sizeof bad_flags; i++) {
        memcpy(copy, out, size);
        copy[21] = bad_flags[i];
        copy[16] = 0;
        CHECK(decode(copy, size - 1) == RF_ERR_FLAGS);
    }

    /* A body with a flag. */
    for (uint8_t flag = 1; flag <= 4; flag = (uint8_t)(flag * 2)) {
        memcpy(copy, out, size);
        copy[21] = flag;
        CHECK(decode(copy, size) == RF_ERR_BODY);
    }

    /* Refused with an argument. */
    rf_dgram refused = value(1, 5, RF_VALUE_REFUSED, "");
    CHECK(rf_dgram_encode(&refused, copy, sizeof copy, &size) == RF_ERR_ARGUMENT);
}

static void test_unwatch_rules(void) {
    uint8_t out[RF_DGRAM_MAX_SIZE];
    uint8_t copy[RF_DGRAM_MAX_SIZE];
    rf_dgram u = {.kind = RF_UNWATCH, .id = id16(), .epoch = 3};
    size_t size = encode(&u, out);

    memcpy(copy, out, size);
    copy[16] = 1;
    copy[size] = 0;
    CHECK(decode(copy, size + 1) == RF_ERR_BODY);
    memcpy(copy, out, size);
    copy[21] = 1;
    CHECK(decode(copy, size) == RF_ERR_FLAGS);
    memcpy(copy, out, size);
    copy[40] = 1;
    CHECK(decode(copy, size) == RF_ERR_ARGUMENT);
    /* A key: `length` and the key length are both 1. */
    memcpy(copy, out, size);
    copy[16] = 1;
    copy[22] = 1;
    copy[size] = 'k';
    CHECK(decode(copy, size + 1) == RF_ERR_KEY);
    /* A key longer than the length. */
    memcpy(copy, out, size);
    copy[22] = 5;
    CHECK(decode(copy, size) == RF_ERR_KEY_LENGTH);
}

static rf_take take(rf_version have, uint64_t start, uint64_t count, uint8_t flags) {
    rf_dgram v = value(start, count, flags, "");
    return rf_dgram_take(have, have.epoch, &v);
}

static void test_take(void) {
    rf_version have = {10, 3};
    CHECK(take(have, 9, 99, 0) == RF_TAKE_DROP);  /* an older start, whatever the count */
    CHECK(take(have, 10, 2, 0) == RF_TAKE_DROP);  /* a lower count */
    CHECK(take(have, 10, 3, 0) == RF_TAKE_DROP);  /* the same version */
    CHECK(take(have, 10, 4, 0) == RF_TAKE_NEW);   /* a higher count */
    CHECK(take(have, 11, 0, 0) == RF_TAKE_NEW);   /* a later start is newer, count 0 or not */
    CHECK(take(have, 11, 0, RF_VALUE_NONE) == RF_TAKE_NEW);
    CHECK(take(have, 10, 3, RF_VALUE_CURRENT) == RF_TAKE_CURRENT);
    CHECK(take(have, 10, 4, RF_VALUE_CURRENT) == RF_TAKE_DROP);  /* not the watcher's version */
    CHECK(take(have, 11, 3, RF_VALUE_CURRENT) == RF_TAKE_DROP);
    CHECK(take(have, 9, 3, RF_VALUE_CURRENT) == RF_TAKE_DROP);
    /* The newest start read may be above the version taken: a dropped VALUE of start 11 was read. */
    rf_dgram late = value(10, 4, 0, "");
    CHECK(rf_dgram_take(have, 11, &late) == RF_TAKE_DROP);
    rf_dgram next = value(11, 1, 0, "");
    CHECK(rf_dgram_take(have, 11, &next) == RF_TAKE_NEW);
    CHECK(take(have, 10, 0, RF_VALUE_REFUSED) == RF_TAKE_REFUSED);  /* count 0 is not "older" */
    CHECK(take(have, 11, 0, RF_VALUE_REFUSED) == RF_TAKE_REFUSED);
    CHECK(take(have, 9, 0, RF_VALUE_REFUSED) == RF_TAKE_DROP);  /* an old refusal */
    /* Nothing taken yet. */
    CHECK(take((rf_version){0, 0}, 1, 0, RF_VALUE_NONE) == RF_TAKE_NEW);
    CHECK(take((rf_version){0, 0}, 1, 0, RF_VALUE_REFUSED) == RF_TAKE_REFUSED);
}

int main(void) {
    test_known_bytes();
    test_watch_round_trip();
    test_unwatch_and_flags();
    test_sizes();
    test_encode_refuses_what_the_kind_does_not_have();
    test_encode_space();
    test_preface_rules();
    test_kinds();
    test_watch_rules();
    test_value_rules();
    test_unwatch_rules();
    test_take();
    return 0;
}
