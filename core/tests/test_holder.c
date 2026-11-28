/* The holder side of `latest` in rf_peer, against docs/operations.md and docs/wire-format.md.
 * In most tests the test plays the watcher with the codec. The last ones join two peers. */
#include "wire.h"

#include <stdbool.h>

typedef struct {
    end b;
    uint8_t scratch[QUEUE];
    rf_event event;
} holder;

static void drain(rf_peer *peer) {
    uint8_t out[256];
    while (rf_output(peer, out, sizeof out) > 0) {
    }
}

/* A new connection at `now`. The other side holds no values. */
static void greet(holder *h, uint64_t now) {
    uint8_t bytes[64];
    rf_preface_encode(RF_CAP_DROPS_REPEATS, bytes);
    rf_header clock = {.kind = RF_CLOCK, .argument = 7};
    CHECK(rf_header_encode(&clock, 0, bytes + RF_PREFACE_SIZE) == RF_OK);
    h->b.len = 0;
    rf_connected(h->b.peer, now);
    drain(h->b.peer);
    put(&h->b, bytes, RF_PREFACE_SIZE + RF_HEADER_SIZE);
    CHECK(step(&h->b, now, h->scratch, &h->event) == RF_OK && h->event.kind == RF_EV_READY);
    drain(h->b.peer);
}

static void start(holder *h, uint32_t max_watched) {
    rf_config config;
    rf_config_default(&config);
    config.max_watched = max_watched;
    open_end(&h->b, &config);
    greet(h, 0);
}

static rf_id id_of(uint8_t n) {
    rf_id id = {{0}};
    id.bytes[15] = n;
    return id;
}

/* The bytes of a WATCH or an UNWATCH. The key is not checked, so a test can send a bad one. */
static size_t ask_frame(uint8_t *out, size_t cap, uint8_t kind, uint8_t n, const char *key) {
    rf_header header = {.kind = kind, .id = id_of(n), .key_len = strlen(key)};
    CHECK(cap >= RF_HEADER_SIZE + header.key_len);
    CHECK(rf_header_encode(&header, RF_DEFAULT_MAX_LENGTH, out) == RF_OK);
    memcpy(out + RF_HEADER_SIZE, key, header.key_len);
    return RF_HEADER_SIZE + header.key_len;
}

/* The watcher of the test sends a WATCH or an UNWATCH, and the holder reads it. */
static rf_status ask(holder *h, uint8_t kind, uint8_t n, const char *key) {
    uint8_t out[128];
    size_t size = ask_frame(out, sizeof out, kind, n, key);
    put(&h->b, out, size);
    return step(&h->b, 1, h->scratch, &h->event);
}

static void watch(holder *h, uint8_t n) {
    CHECK(ask(h, RF_WATCH, n, "k") == RF_OK);
    CHECK(h->event.kind == RF_EV_WATCH && h->event.id.bytes[15] == n);
    CHECK(h->b.len == 0);
}

/* A WATCH or an UNWATCH that gives no event. */
static void ask_quietly(holder *h, uint8_t kind, uint8_t n) {
    CHECK(ask(h, kind, n, kind == RF_WATCH ? "k" : "") == RF_NEED_MORE);
    CHECK(h->event.kind == RF_EV_NONE && h->b.len == 0);
}

static rf_status send_value(holder *h, uint8_t n, uint64_t version) {
    uint8_t header[RF_HEADER_SIZE];
    return rf_value(h->b.peer, id_of(n), version, 0, 0, header);
}

static rf_status refuse(holder *h, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    return rf_watch_refuse(h->b.peer, id_of(n), header);
}

/* Takes one header that the core queued and checks that it refuses watch `n`. */
static void expect_refusal(holder *h, uint8_t n) {
    uint8_t out[RF_HEADER_SIZE];
    CHECK(rf_output(h->b.peer, out, sizeof out) == sizeof out);
    rf_header read;
    CHECK(rf_header_decode(out, sizeof out, 0, &read) == RF_OK);
    CHECK(read.kind == RF_VALUE && read.flags == RF_VALUE_REFUSED && read.argument == 0);
    CHECK(read.key_len == 0 && read.body_len == 0 && read.id.bytes[15] == n);
}

static void expect_no_output(holder *h) {
    uint8_t out[1];
    CHECK(rf_output(h->b.peer, out, sizeof out) == 0);
}

static uint16_t preface_of(const rf_config *config) {
    end e;
    open_end(&e, config);
    rf_connected(e.peer, 0);
    uint8_t out[RF_PREFACE_SIZE];
    CHECK(rf_output(e.peer, out, sizeof out) == sizeof out);
    uint16_t capabilities = 0;
    CHECK(rf_preface_decode(out, sizeof out, &capabilities) == RF_OK);
    close_end(&e);
    return capabilities;
}

static void test_the_values_bit(void) {
    rf_config config;
    rf_config_default(&config);
    CHECK(config.max_watched == 64);
    CHECK(preface_of(&config) == (RF_CAP_DROPS_REPEATS | RF_CAP_VALUES | RF_CAP_STOP));
    size_t with = rf_peer_size(&config);
    config.max_watched = 0;
    CHECK(preface_of(&config) == (RF_CAP_DROPS_REPEATS | RF_CAP_STOP));
    size_t without = rf_peer_size(&config);
    CHECK(without > 0 && with >= without + 64 * (16 + 8));
    config.max_watched = 1;
    config.ping_ms = 1000;
    config.silent_ms = 3000;
    CHECK(preface_of(&config) ==
          (RF_CAP_DROPS_REPEATS | RF_CAP_LINK_CHECK | RF_CAP_VALUES | RF_CAP_STOP));
}

/* A WATCH or an UNWATCH to a side whose own preface has no values bit is a protocol error. */
static void test_a_side_that_holds_no_values(void) {
    const uint8_t kinds[] = {RF_WATCH, RF_UNWATCH};
    for (size_t i = 0; i < sizeof kinds; i++) {
        holder h;
        start(&h, 0);
        CHECK(ask(&h, kinds[i], 1, kinds[i] == RF_WATCH ? "k" : "") == RF_ERR_KIND);
        CHECK(h.event.kind == RF_EV_CLOSE && h.event.status == RF_ERR_KIND);
        expect_no_output(&h);
        close_end(&h.b);
    }
}

static void test_watch_event(void) {
    holder h;
    start(&h, 4);
    CHECK(ask(&h, RF_WATCH, 3, "a/b") == RF_OK);
    CHECK(h.event.kind == RF_EV_WATCH && h.event.id.bytes[15] == 3);
    CHECK(h.event.key.len == 3 && memcmp(h.event.key.ptr, "a/b", 3) == 0);
    CHECK(h.b.len == 0);
    /* The answer is the caller's: the core sends nothing by itself. */
    expect_no_output(&h);
    CHECK(rf_next_time(h.b.peer) == UINT64_MAX);
    close_end(&h.b);
}

/* Every cut of a WATCH and the UNWATCH after it. */
static void test_watch_in_pieces(void) {
    uint8_t bytes[128];
    size_t first = ask_frame(bytes, sizeof bytes, RF_WATCH, 1, "some/key");
    size_t total = first + ask_frame(bytes + first, sizeof bytes - first, RF_UNWATCH, 1, "");
    for (size_t cut = 0; cut <= total; cut++) {
        holder h;
        start(&h, 2);
        put(&h.b, bytes, cut);
        rf_status status = step(&h.b, 1, h.scratch, &h.event);
        bool watched = cut >= first;
        if (!watched) {
            CHECK(status == RF_NEED_MORE && h.event.kind == RF_EV_NONE);
            put(&h.b, bytes + cut, total - cut);
            status = step(&h.b, 1, h.scratch, &h.event);
        }
        CHECK(status == RF_OK && h.event.kind == RF_EV_WATCH);
        CHECK(h.event.key.len == 8 && memcmp(h.event.key.ptr, "some/key", 8) == 0);
        if (watched && cut < total) {
            CHECK(step(&h.b, 1, h.scratch, &h.event) == RF_NEED_MORE);
            put(&h.b, bytes + cut, total - cut);
        }
        CHECK(step(&h.b, 1, h.scratch, &h.event) == RF_OK && h.event.kind == RF_EV_UNWATCH);
        CHECK(h.b.len == 0);
        close_end(&h.b);
    }
}

static void test_a_key_that_is_not_utf8(void) {
    holder h;
    start(&h, 2);
    CHECK(ask(&h, RF_WATCH, 1, "\xff") == RF_ERR_KEY);
    CHECK(h.event.kind == RF_EV_CLOSE && h.event.status == RF_ERR_KEY);
    close_end(&h.b);
}

static void test_value_header(void) {
    holder h;
    start(&h, 2);
    watch(&h, 1);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_value(h.b.peer, id_of(1), 9, 5, 0, header) == RF_OK);
    rf_header read;
    CHECK(rf_header_decode(header, sizeof header, 100, &read) == RF_OK);
    CHECK(read.kind == RF_VALUE && read.flags == 0 && read.argument == 9);
    CHECK(read.key_len == 0 && read.body_len == 5 && read.id.bytes[15] == 1);

    CHECK(rf_value(h.b.peer, id_of(1), 10, 0, RF_VALUE_NONE, header) == RF_OK);
    CHECK(rf_header_decode(header, sizeof header, 100, &read) == RF_OK);
    CHECK(read.kind == RF_VALUE && read.flags == RF_VALUE_NONE && read.argument == 10);
    CHECK(read.body_len == 0);
    close_end(&h.b);
}

/* Rule 8: after the first VALUE of a watch, only a higher version is sent. */
static void test_only_a_higher_version_is_sent(void) {
    holder h;
    start(&h, 2);
    watch(&h, 1);
    watch(&h, 2);
    /* Rule 5: the answer to a WATCH has any version, also 0 for a key that never had a value. */
    CHECK(rf_value(h.b.peer, id_of(1), 0, 0, RF_VALUE_NONE, (uint8_t[RF_HEADER_SIZE]){0}) ==
          RF_OK);
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    CHECK(rf_value(h.b.peer, id_of(1), 0, 0, RF_VALUE_NONE, header) == RF_ERR_STATE);
    CHECK(header[4] == 0xAA);
    CHECK(send_value(&h, 1, 5) == RF_OK);
    CHECK(send_value(&h, 1, 5) == RF_ERR_STATE);
    CHECK(send_value(&h, 1, 4) == RF_ERR_STATE);
    CHECK(send_value(&h, 1, 6) == RF_OK);
    /* The version of one watch says nothing about another. */
    CHECK(send_value(&h, 2, 3) == RF_OK);
    CHECK(send_value(&h, 2, 3) == RF_ERR_STATE);
    CHECK(send_value(&h, 1, UINT64_MAX) == RF_OK);
    CHECK(send_value(&h, 1, UINT64_MAX) == RF_ERR_STATE);
    expect_no_output(&h);
    close_end(&h.b);
}

/* A call that fails changes nothing: the version of a refused call is not the last one sent. */
static void test_a_failed_value_changes_nothing(void) {
    rf_config config;
    rf_config_default(&config);
    config.max_length = 100;
    holder h;
    open_end(&h.b, &config);
    greet(&h, 0);
    watch(&h, 1);
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    CHECK(rf_value(h.b.peer, id_of(1), 9, 1, RF_VALUE_NONE, header) == RF_ERR_BODY);
    CHECK(rf_value(h.b.peer, id_of(1), 9, 101, 0, header) == RF_ERR_LENGTH);
    CHECK(rf_value(h.b.peer, id_of(1), 9, 0, RF_VALUE_REFUSED, header) == RF_ERR_FLAGS);
    CHECK(rf_value(h.b.peer, id_of(1), 9, 0, 0x04, header) == RF_ERR_FLAGS);
    CHECK(rf_value(h.b.peer, id_of(2), 9, 0, 0, header) == RF_ERR_UNKNOWN_ID);
    CHECK(header[4] == 0xAA);
    /* Still the first VALUE of the watch: any version. */
    CHECK(send_value(&h, 1, 2) == RF_OK);
    CHECK(rf_value(h.b.peer, id_of(1), 9, 101, 0, header) == RF_ERR_LENGTH);
    CHECK(send_value(&h, 1, 3) == RF_OK);
    CHECK(rf_value(h.b.peer, id_of(1), 100, 100, 0, header) == RF_OK);
    close_end(&h.b);
}

static void test_unwatch(void) {
    holder h;
    start(&h, 1);
    watch(&h, 1);
    CHECK(send_value(&h, 1, 1) == RF_OK);
    CHECK(ask(&h, RF_UNWATCH, 1, "") == RF_OK);
    CHECK(h.event.kind == RF_EV_UNWATCH && h.event.id.bytes[15] == 1);
    CHECK(send_value(&h, 1, 2) == RF_ERR_UNKNOWN_ID);
    CHECK(refuse(&h, 1) == RF_ERR_UNKNOWN_ID);
    /* An UNWATCH for an id that is not watched is dropped. */
    ask_quietly(&h, RF_UNWATCH, 1);
    ask_quietly(&h, RF_UNWATCH, 7);
    /* The slot is free, and the id too. Its first VALUE has any version again. */
    watch(&h, 1);
    CHECK(send_value(&h, 1, 1) == RF_OK);
    expect_no_output(&h);
    close_end(&h.b);
}

/* A WATCH with an id that is watched on this connection is a protocol error. */
static void test_a_second_watch_with_one_id(void) {
    holder h;
    start(&h, 4);
    watch(&h, 1);
    CHECK(ask(&h, RF_WATCH, 1, "other") == RF_ERR_WATCH);
    CHECK(h.event.kind == RF_EV_CLOSE && h.event.status == RF_ERR_WATCH);
    CHECK(send_value(&h, 1, 1) == RF_ERR_UNKNOWN_ID);
    /* The id is free on a new connection, */
    greet(&h, 10);
    watch(&h, 1);
    /* after a refusal, */
    CHECK(refuse(&h, 1) == RF_OK);
    watch(&h, 1);
    /* and after its UNWATCH. */
    CHECK(ask(&h, RF_UNWATCH, 1, "") == RF_OK && h.event.kind == RF_EV_UNWATCH);
    watch(&h, 1);
    close_end(&h.b);
}

/* Rule 13: the core refuses a watch above max_watched, with no event. */
static void test_too_many_watches(void) {
    holder h;
    start(&h, 2);
    watch(&h, 1);
    watch(&h, 2);
    ask_quietly(&h, RF_WATCH, 3);
    expect_refusal(&h, 3);
    expect_no_output(&h);
    CHECK(send_value(&h, 3, 1) == RF_ERR_UNKNOWN_ID);
    /* The watcher may send the id again: it was not watched. */
    ask_quietly(&h, RF_WATCH, 3);
    expect_refusal(&h, 3);
    /* An UNWATCH that crossed the refusal is dropped. */
    ask_quietly(&h, RF_UNWATCH, 3);
    expect_no_output(&h);
    /* The two that are kept still work. */
    CHECK(send_value(&h, 1, 1) == RF_OK);
    CHECK(send_value(&h, 2, 1) == RF_OK);
    CHECK(ask(&h, RF_UNWATCH, 1, "") == RF_OK && h.event.kind == RF_EV_UNWATCH);
    watch(&h, 3);
    expect_no_output(&h);
    close_end(&h.b);
}

/* The default: 64 watches on a connection, and a VALUE for each. */
static void test_64_watches(void) {
    holder h;
    start(&h, 64);
    for (uint8_t n = 1; n <= 64; n++) {
        watch(&h, n);
    }
    ask_quietly(&h, RF_WATCH, 65);
    expect_refusal(&h, 65);
    for (uint8_t n = 1; n <= 64; n++) {
        CHECK(send_value(&h, n, n) == RF_OK);
        CHECK(send_value(&h, n, n) == RF_ERR_STATE);
    }
    close_end(&h.b);
}

/* Fills the output of the core with one busy END: the peer refuses every request. */
static void make_the_core_queue_an_end(holder *h) {
    rf_frame request = {.kind = RF_REQUEST,
                        .id = id_of(99),
                        .argument = 1000,
                        .key = {.ptr = (const uint8_t *)"k", .len = 1}};
    uint8_t bytes[64];
    size_t size = 0;
    CHECK(rf_frame_encode(&request, 100, bytes, sizeof bytes, &size) == RF_OK);
    put(&h->b, bytes, size);
    CHECK(step(&h->b, 1, h->scratch, &h->event) == RF_NEED_MORE);
    CHECK(h->b.len == 0);
}

/* The refusal of the core waits for room. The WATCH is not consumed until then, and the
 * refusal goes out whole after the frame before it, whatever the size of the pieces. */
static void test_the_refusal_waits_for_room(void) {
    for (size_t piece = 1; piece <= RF_HEADER_SIZE; piece++) {
        rf_config config;
        rf_config_default(&config);
        config.max_out = RF_PREFACE_SIZE + RF_HEADER_SIZE; /* room for one frame of the core */
        config.max_ids = 0;
        config.max_watched = 1;
        holder h;
        open_end(&h.b, &config);
        greet(&h, 0);
        watch(&h, 1);
        make_the_core_queue_an_end(&h);

        uint8_t bytes[64];
        size_t size = ask_frame(bytes, sizeof bytes, RF_WATCH, 2, "k");
        put(&h.b, bytes, size);
        uint8_t out[2 * RF_HEADER_SIZE];
        size_t taken = 0;
        rf_status status;
        while ((status = step(&h.b, 1, h.scratch, &h.event)) == RF_WOULD_BLOCK) {
            CHECK(h.b.len == size && h.event.kind == RF_EV_NONE);
            /* The END still waits: a refusal after it needs 32 free bytes of the 40. */
            CHECK(taken < RF_HEADER_SIZE);
            taken += rf_output(h.b.peer, out + taken, piece);
        }
        CHECK(status == RF_NEED_MORE && h.b.len == 0 && h.event.kind == RF_EV_NONE);
        CHECK(taken >= RF_HEADER_SIZE - 8);
        /* The caller goes on taking pieces. */
        size_t n;
        while ((n = rf_output(h.b.peer, out + taken, piece)) > 0) {
            taken += n;
        }
        CHECK(taken == 2 * RF_HEADER_SIZE);
        rf_header read;
        CHECK(rf_header_decode(out, RF_HEADER_SIZE, 0, &read) == RF_OK);
        CHECK(read.kind == RF_END && read.flags == RF_END_BUSY && read.id.bytes[15] == 99);
        CHECK(rf_header_decode(out + RF_HEADER_SIZE, RF_HEADER_SIZE, 0, &read) == RF_OK);
        CHECK(read.kind == RF_VALUE && read.flags == RF_VALUE_REFUSED && read.id.bytes[15] == 2);
        close_end(&h.b);
    }
}

/* A header of the caller never goes between the bytes of a frame of the core. */
static void test_value_waits_for_the_bytes_of_the_core(void) {
    rf_config config;
    rf_config_default(&config);
    config.max_ids = 0;
    holder h;
    open_end(&h.b, &config);
    greet(&h, 0);
    watch(&h, 1);
    watch(&h, 2);
    CHECK(send_value(&h, 1, 5) == RF_OK);
    make_the_core_queue_an_end(&h);

    uint8_t out[1];
    for (size_t taken = 0; taken < RF_HEADER_SIZE; taken++) {
        CHECK(send_value(&h, 1, 6) == RF_WOULD_BLOCK);
        CHECK(refuse(&h, 2) == RF_WOULD_BLOCK);
        CHECK(rf_output(h.b.peer, out, 1) == 1);
    }
    expect_no_output(&h);
    /* RF_WOULD_BLOCK changed nothing: version 6 was not counted as sent, and watch 2 is kept. */
    CHECK(send_value(&h, 1, 6) == RF_OK);
    CHECK(send_value(&h, 2, 1) == RF_OK);
    CHECK(refuse(&h, 2) == RF_OK);
    close_end(&h.b);
}

/* Rule 13: the holder ends a watch at any time, also after it sent values. */
static void test_refuse(void) {
    holder h;
    start(&h, 1);
    watch(&h, 1);
    CHECK(send_value(&h, 1, 4) == RF_OK);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_watch_refuse(h.b.peer, id_of(1), header) == RF_OK);
    rf_header read;
    CHECK(rf_header_decode(header, sizeof header, 0, &read) == RF_OK);
    CHECK(read.kind == RF_VALUE && read.flags == RF_VALUE_REFUSED && read.argument == 0);
    CHECK(read.key_len == 0 && read.body_len == 0 && read.id.bytes[15] == 1);
    memset(header, 0xAA, sizeof header);
    CHECK(rf_watch_refuse(h.b.peer, id_of(1), header) == RF_ERR_UNKNOWN_ID);
    CHECK(header[4] == 0xAA);
    CHECK(send_value(&h, 1, 5) == RF_ERR_UNKNOWN_ID);
    /* The UNWATCH that crossed the refusal gives no event. */
    ask_quietly(&h, RF_UNWATCH, 1);
    /* The slot is free. */
    watch(&h, 2);
    expect_no_output(&h);
    close_end(&h.b);
}

/* Rule 4: the holder keeps nothing of a watch after its connection ended. */
static void test_nothing_is_kept_after_the_connection(void) {
    holder h;
    start(&h, 2);
    watch(&h, 1);
    watch(&h, 2);
    CHECK(send_value(&h, 1, 8) == RF_OK);
    rf_disconnected(h.b.peer);
    CHECK(send_value(&h, 1, 9) == RF_ERR_UNKNOWN_ID);
    CHECK(refuse(&h, 2) == RF_ERR_UNKNOWN_ID);
    greet(&h, 10);
    CHECK(send_value(&h, 1, 9) == RF_ERR_UNKNOWN_ID);
    /* Both slots are free, and the first VALUE has any version again (rule 5). */
    watch(&h, 1);
    watch(&h, 2);
    CHECK(send_value(&h, 1, 8) == RF_OK);
    CHECK(send_value(&h, 1, 8) == RF_ERR_STATE);

    /* rf_connected with no rf_disconnected before it: a takeover. */
    greet(&h, 20);
    CHECK(send_value(&h, 1, 9) == RF_ERR_UNKNOWN_ID);
    watch(&h, 1);

    /* A protocol error ends the connection too. */
    uint8_t bad[RF_HEADER_SIZE] = {0};
    bad[4] = 0x7F;
    put(&h.b, bad, sizeof bad);
    CHECK(step(&h.b, 1, h.scratch, &h.event) == RF_ERR_KIND);
    CHECK(send_value(&h, 1, 9) == RF_ERR_UNKNOWN_ID);
    CHECK(refuse(&h, 1) == RF_ERR_UNKNOWN_ID);
    close_end(&h.b);
}

/* Without a WATCH there is no VALUE: before the first connection every call says so. */
static void test_no_connection(void) {
    rf_config config;
    rf_config_default(&config);
    holder h;
    open_end(&h.b, &config);
    CHECK(send_value(&h, 1, 1) == RF_ERR_UNKNOWN_ID);
    CHECK(refuse(&h, 1) == RF_ERR_UNKNOWN_ID);
    close_end(&h.b);
}

/* ---- Two peers ---- */

typedef struct {
    end a, b;
    uint8_t scratch[QUEUE];
    rf_event event;
} pair;

static const rf_bytes some_key = {.ptr = (const uint8_t *)"k", .len = 1};

/* Sends a header of `from`, with its key or body, to `to`. */
static void send(end *to, const uint8_t *header, const char *rest) {
    put(to, header, RF_HEADER_SIZE);
    put(to, (const uint8_t *)rest, strlen(rest));
}

static void expect(pair *p, end *e, uint8_t kind, uint8_t n) {
    CHECK(step(e, 1, p->scratch, &p->event) == RF_OK);
    CHECK(p->event.kind == kind && p->event.id.bytes[15] == n);
}

static void expect_quiet(pair *p, end *e) {
    CHECK(step(e, 1, p->scratch, &p->event) == RF_NEED_MORE && p->event.kind == RF_EV_NONE);
}

/* `watcher` sends the WATCH of `n`, and `holder` reads it. */
static void watch_from(pair *p, end *watcher, end *holder_end, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_watch(watcher->peer, id_of(n), some_key, header) == RF_OK);
    send(holder_end, header, "k");
    expect(p, holder_end, RF_EV_WATCH, n);
    CHECK(p->event.key.len == 1 && p->event.key.ptr[0] == 'k');
}

/* `holder` sends a VALUE of `n`, and `watcher` reads it. */
static void value_from(pair *p, end *holder_end, end *watcher, uint8_t n, uint64_t version,
                       const char *body) {
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_value(holder_end->peer, id_of(n), version, strlen(body), 0, header) == RF_OK);
    send(watcher, header, body);
    expect(p, watcher, RF_EV_VALUE, n);
    CHECK(p->event.number == version && p->event.body.len == strlen(body));
    CHECK(memcmp(p->event.body.ptr, body, strlen(body)) == 0);
}

static void open_pair(pair *p, uint32_t max_watched_b) {
    rf_config config;
    rf_config_default(&config);
    open_end(&p->a, &config);
    config.max_watched = max_watched_b;
    open_end(&p->b, &config);
    join(&p->a, &p->b, 0, 500);
}

static void close_pair(pair *p) {
    close_end(&p->a);
    close_end(&p->b);
}

/* Rules 4, 5 and 9 over a reconnect: the watch is sent again, and its answer is taken. */
static void test_a_watch_over_a_reconnect(void) {
    pair p;
    open_pair(&p, 4);
    watch_from(&p, &p.a, &p.b, 1);
    value_from(&p, &p.b, &p.a, 1, 7, "seven");

    join(&p.a, &p.b, 10, 510);
    rf_poll(p.a.peer, 10, &p.event);
    CHECK(p.event.kind == RF_EV_WATCH_SEND && p.event.id.bytes[15] == 1);
    /* The holder kept nothing. */
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_value(p.b.peer, id_of(1), 8, 0, 0, header) == RF_ERR_UNKNOWN_ID);
    watch_from(&p, &p.a, &p.b, 1);
    /* Nothing changed in between: the same version is sent and taken. */
    value_from(&p, &p.b, &p.a, 1, 7, "seven");
    value_from(&p, &p.b, &p.a, 1, 8, "eight");
    close_pair(&p);
}

/* Rule 13 with two peers: the core of the holder refuses, and the watcher ends the watch. */
static void test_a_refusal_reaches_the_watcher(void) {
    pair p;
    open_pair(&p, 1);
    watch_from(&p, &p.a, &p.b, 1);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_watch(p.a.peer, id_of(2), some_key, header) == RF_OK);
    send(&p.b, header, "k");
    expect_quiet(&p, &p.b);
    /* The refusal is in the output of the holder's core: nothing else brings it. */
    expect_quiet(&p, &p.a);
    flush(&p.b, &p.a);
    expect(&p, &p.a, RF_EV_WATCH_ENDED, 2);
    /* Watch 1 goes on. */
    value_from(&p, &p.b, &p.a, 1, 1, "v");

    /* The holder ends watch 1 by itself. */
    CHECK(rf_watch_refuse(p.b.peer, id_of(1), header) == RF_OK);
    send(&p.a, header, "");
    expect(&p, &p.a, RF_EV_WATCH_ENDED, 1);
    /* Neither is sent again. */
    join(&p.a, &p.b, 10, 510);
    rf_poll(p.a.peer, 10, &p.event);
    CHECK(p.event.kind == RF_EV_NONE);
    close_pair(&p);
}

/* Rule 14 with two peers. */
static void test_an_unwatch_reaches_the_holder(void) {
    pair p;
    open_pair(&p, 2);
    watch_from(&p, &p.a, &p.b, 1);
    value_from(&p, &p.b, &p.a, 1, 1, "v");
    /* A VALUE is on the way when the watcher ends the watch. */
    uint8_t value_header[RF_HEADER_SIZE];
    CHECK(rf_value(p.b.peer, id_of(1), 2, 1, 0, value_header) == RF_OK);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_unwatch(p.a.peer, id_of(1), header) == RF_OK);
    send(&p.a, value_header, "w");
    expect_quiet(&p, &p.a);
    send(&p.b, header, "");
    expect(&p, &p.b, RF_EV_UNWATCH, 1);
    CHECK(rf_value(p.b.peer, id_of(1), 3, 0, 0, value_header) == RF_ERR_UNKNOWN_ID);
    close_pair(&p);
}

/* Each side is a holder and a watcher at once, with one id in both directions. */
static void test_both_directions(void) {
    pair p;
    open_pair(&p, 2);
    watch_from(&p, &p.a, &p.b, 1);
    watch_from(&p, &p.b, &p.a, 1);
    value_from(&p, &p.b, &p.a, 1, 5, "from b");
    value_from(&p, &p.a, &p.b, 1, 2, "from a");
    /* The version that a side took is not the version that it sent. */
    value_from(&p, &p.a, &p.b, 1, 3, "from a");
    value_from(&p, &p.b, &p.a, 1, 6, "from b");
    /* b ends its own watch: the watch of a, which b serves, goes on. */
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_unwatch(p.b.peer, id_of(1), header) == RF_OK);
    send(&p.a, header, "");
    expect(&p, &p.a, RF_EV_UNWATCH, 1);
    value_from(&p, &p.b, &p.a, 1, 7, "from b");
    CHECK(rf_value(p.a.peer, id_of(1), 4, 0, 0, header) == RF_ERR_UNKNOWN_ID);
    close_pair(&p);
}

/* A watcher gets values from a side that holds them, and holds none itself: a VALUE needs no
 * capability bit of the watcher. */
static void test_a_watcher_that_holds_no_values(void) {
    pair p;
    open_pair(&p, 0); /* b holds no values */
    watch_from(&p, &p.b, &p.a, 1);
    value_from(&p, &p.a, &p.b, 1, 1, "v");
    /* a cannot watch at b. */
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_watch(p.a.peer, id_of(2), some_key, header) == RF_OFFLINE);
    close_pair(&p);
}

int main(void) {
    test_the_values_bit();
    test_a_side_that_holds_no_values();
    test_watch_event();
    test_watch_in_pieces();
    test_a_key_that_is_not_utf8();
    test_value_header();
    test_only_a_higher_version_is_sent();
    test_a_failed_value_changes_nothing();
    test_unwatch();
    test_a_second_watch_with_one_id();
    test_too_many_watches();
    test_64_watches();
    test_the_refusal_waits_for_room();
    test_value_waits_for_the_bytes_of_the_core();
    test_refuse();
    test_nothing_is_kept_after_the_connection();
    test_no_connection();
    test_a_watch_over_a_reconnect();
    test_a_refusal_reaches_the_watcher();
    test_an_unwatch_reaches_the_holder();
    test_both_directions();
    test_a_watcher_that_holds_no_values();
    puts("holder: ok");
    return 0;
}
