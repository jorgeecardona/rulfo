/* rf_peer against docs/operations.md and docs/wire-format.md. */
#include "wire.h"

#include <stdalign.h>

static void test_config_and_memory(void) {
    rf_config config;
    rf_config_default(&config);
    size_t size = rf_peer_size(&config);
    CHECK(size > config.max_out);

    rf_config bad = config;
    bad.max_out = 39;
    CHECK(rf_peer_size(&bad) == 0);
    bad = config;
    bad.handshake_ms = 0;
    CHECK(rf_peer_size(&bad) == 0);
    bad = config;
    bad.keep_ms = bad.handshake_ms - 1;
    CHECK(rf_peer_size(&bad) == 0);

    uint8_t *memory = malloc(size + 1);
    CHECK(memory != NULL);
    rf_peer *peer = NULL;
    CHECK(rf_peer_init(memory, size, &bad, &peer) == RF_ERR_CONFIG);
    CHECK(rf_peer_init(memory, size - 1, &config, &peer) == RF_ERR_MEMORY);
    CHECK(rf_peer_init(memory + 1, size, &config, &peer) == RF_ERR_MEMORY);
    CHECK(rf_peer_init(NULL, size, &config, &peer) == RF_ERR_MEMORY);
    CHECK(peer == NULL);
    CHECK(rf_peer_init(memory, size, &config, &peer) == RF_OK);
    CHECK(peer != NULL);
    free(memory);
}

static void test_no_connection(void) {
    rf_config config;
    rf_config_default(&config);
    end a;
    open_end(&a, &config);
    uint8_t byte = 0;
    size_t used = 1;
    rf_event event;
    CHECK(rf_input(a.peer, &byte, 1, 0, &used, &event) == RF_ERR_STATE);
    CHECK(used == 0 && event.kind == RF_EV_NONE);
    CHECK(rf_output(a.peer, &byte, 1) == 0);
    CHECK(rf_next_time(a.peer) == UINT64_MAX);
    close_end(&a);
}

static void test_handshake(void) {
    rf_config config;
    rf_config_default(&config);
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);

    rf_connected(a.peer, 100);
    CHECK(rf_next_time(a.peer) == 100 + 5000 + 1);
    uint8_t out[64];
    CHECK(rf_output(a.peer, out, sizeof out) == RF_PREFACE_SIZE);
    uint16_t capabilities = 0;
    CHECK(rf_preface_decode(out, RF_PREFACE_SIZE, &capabilities) == RF_OK);
    CHECK(capabilities == (RF_CAP_DROPS_REPEATS | RF_CAP_VALUES | RF_CAP_STOP));
    /* No CLOCK before the other preface arrived. */
    CHECK(rf_output(a.peer, out, sizeof out) == 0);

    join(&a, &b, 100, 900000);
    CHECK(rf_next_time(a.peer) == UINT64_MAX);
    close_end(&a);
    close_end(&b);
}

/* The bytes a peer with another clock sends first. */
static size_t greeting(uint8_t *out, uint64_t clock) {
    rf_preface_encode(RF_CAP_DROPS_REPEATS, out);
    rf_header header = {.kind = RF_CLOCK, .argument = clock};
    CHECK(rf_header_encode(&header, 0, out + RF_PREFACE_SIZE) == RF_OK);
    return RF_PREFACE_SIZE + RF_HEADER_SIZE;
}

static void test_every_split_of_the_greeting(void) {
    rf_config config;
    rf_config_default(&config);
    uint8_t bytes[64];
    size_t total = greeting(bytes, 7);
    for (size_t first = 0; first <= total; first++) {
        end a;
        open_end(&a, &config);
        rf_connected(a.peer, 0);
        uint8_t scratch[QUEUE];
        rf_event event;
        put(&a, bytes, first);
        rf_status status = step(&a, 1, scratch, &event);
        if (first < total) {
            CHECK(status == RF_NEED_MORE);
            put(&a, bytes + first, total - first);
            status = step(&a, 1, scratch, &event);
        }
        CHECK(status == RF_OK && event.kind == RF_EV_READY);
        CHECK(a.len == 0);
        close_end(&a);
    }
}

static void test_the_handshake_limit(void) {
    rf_config config;
    rf_config_default(&config);
    uint8_t bytes[64];
    size_t total = greeting(bytes, 7);
    uint8_t scratch[QUEUE];
    rf_event event;
    end a;
    open_end(&a, &config);

    /* At the limit the CLOCK is accepted. */
    rf_connected(a.peer, 1000);
    put(&a, bytes, total);
    CHECK(step(&a, 6000, scratch, &event) == RF_OK && event.kind == RF_EV_READY);

    rf_connected(a.peer, 1000);
    a.len = 0;
    put(&a, bytes, total);
    CHECK(step(&a, 6001, scratch, &event) == RF_ERR_HANDSHAKE);
    CHECK(event.kind == RF_EV_CLOSE && event.status == RF_ERR_HANDSHAKE);
    CHECK(step(&a, 6001, scratch, &event) == RF_ERR_STATE);

    /* Without any byte, rf_poll closes. */
    rf_connected(a.peer, 1000);
    rf_poll(a.peer, 6000, &event);
    CHECK(event.kind == RF_EV_NONE);
    rf_poll(a.peer, rf_next_time(a.peer), &event);
    CHECK(event.kind == RF_EV_CLOSE && event.status == RF_ERR_HANDSHAKE);
    rf_poll(a.peer, 9000, &event);
    CHECK(event.kind == RF_EV_NONE);

    /* A clock that went back does not count as a wait. */
    rf_connected(a.peer, 1000);
    rf_poll(a.peer, 0, &event);
    CHECK(event.kind == RF_EV_NONE);

    /* Near the end of the clock the next time does not wrap around. */
    rf_connected(a.peer, UINT64_MAX - 1);
    CHECK(rf_next_time(a.peer) == UINT64_MAX);
    close_end(&a);
}

static void expect_close(const uint8_t *bytes, size_t len, rf_status status) {
    rf_config config;
    rf_config_default(&config);
    uint8_t scratch[QUEUE];
    rf_event event;
    end a;
    open_end(&a, &config);
    rf_connected(a.peer, 0);
    put(&a, bytes, len);
    rf_status got = step(&a, 0, scratch, &event);
    if (got == RF_OK && event.kind == RF_EV_READY) {
        got = step(&a, 0, scratch, &event);
    }
    CHECK(got == status);
    CHECK(event.kind == RF_EV_CLOSE && event.status == status);
    close_end(&a);
}

static void test_protocol_errors(void) {
    uint8_t bytes[128];
    size_t total = greeting(bytes, 7);

    uint8_t wrong[128];
    memcpy(wrong, bytes, total);
    wrong[0] = 'X';
    expect_close(wrong, total, RF_ERR_MAGIC);

    /* A second CLOCK. */
    memcpy(bytes + total, bytes + RF_PREFACE_SIZE, RF_HEADER_SIZE);
    expect_close(bytes, total + RF_HEADER_SIZE, RF_ERR_HANDSHAKE);

    /* Another frame before the CLOCK. */
    rf_header end_frame = {.kind = RF_END};
    CHECK(rf_header_encode(&end_frame, 0, bytes + RF_PREFACE_SIZE) == RF_OK);
    expect_close(bytes, total, RF_ERR_HANDSHAKE);

    bytes[RF_PREFACE_SIZE + 4] = 0x7F;
    expect_close(bytes, total, RF_ERR_KIND);
}

/* The frames of chunks: this side announces no capability bit for them. */
static void test_chunks_are_refused(void) {
    const struct {
        rf_header header;
        rf_status status;
    } cases[] = {
        {{.kind = RF_DATA, .body_len = 1}, RF_ERR_KIND},
        {{.kind = RF_ACK}, RF_ERR_KIND},
        {{.kind = RF_REQUEST, .flags = RF_REQUEST_CHUNKED, .key_len = 1,
          .body_len = RF_OFFER_SIZE},
         RF_ERR_FLAGS},
        {{.kind = RF_REPLY, .flags = RF_REPLY_CHUNKED, .body_len = RF_OFFER_SIZE}, RF_ERR_FLAGS},
        {{.kind = RF_END, .flags = RF_END_TOO_LARGE}, RF_ERR_FLAGS},
    };
    for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        uint8_t bytes[128];
        size_t total = greeting(bytes, 7);
        CHECK(rf_header_encode(&cases[i].header, RF_DEFAULT_MAX_LENGTH, bytes + total) == RF_OK);
        rf_config config;
        rf_config_default(&config);
        end a;
        open_end(&a, &config);
        uint8_t scratch[QUEUE];
        rf_event event;
        rf_connected(a.peer, 0);
        put(&a, bytes, total + RF_HEADER_SIZE);
        CHECK(step(&a, 0, scratch, &event) == RF_OK && event.kind == RF_EV_READY);
        CHECK(step(&a, 0, scratch, &event) == cases[i].status);
        CHECK(event.kind == RF_EV_CLOSE && event.status == cases[i].status);
        close_end(&a);
    }
}

static void test_small_output(void) {
    rf_config config;
    rf_config_default(&config);
    config.max_out = RF_PREFACE_SIZE + RF_HEADER_SIZE;
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    uint8_t bytes[64];
    size_t total = greeting(bytes, 7);
    uint8_t scratch[QUEUE];
    rf_event event;

    /* The preface still fills 8 of the 40 bytes, so the CLOCK fits exactly. */
    rf_connected(a.peer, 0);
    put(&a, bytes, total);
    CHECK(step(&a, 0, scratch, &event) == RF_OK && event.kind == RF_EV_READY);

    /* One byte at a time. */
    size_t n = 0;
    uint8_t out[64];
    while (rf_output(a.peer, out + n, 1) == 1) {
        n++;
    }
    CHECK(n == total);
    uint16_t capabilities;
    CHECK(rf_preface_decode(out, n, &capabilities) == RF_OK);
    rf_header header;
    CHECK(rf_header_decode(out + RF_PREFACE_SIZE, RF_HEADER_SIZE, 0, &header) == RF_OK);
    CHECK(header.kind == RF_CLOCK && header.argument == 0);
    close_end(&a);
    close_end(&b);
}

/* A requester joined to a replier that the test plays with the codec. */
typedef struct {
    end a;
    uint8_t scratch[QUEUE];
    rf_event event;
} scripted;

static void greet(scripted *s, uint64_t now, uint16_t capabilities) {
    uint8_t bytes[64];
    size_t total = greeting(bytes, 7);
    rf_preface_encode(capabilities, bytes);
    s->a.len = 0;
    rf_connected(s->a.peer, now);
    uint8_t out[64];
    while (rf_output(s->a.peer, out, sizeof out) > 0) {
    }
    put(&s->a, bytes, total);
    CHECK(step(&s->a, now, s->scratch, &s->event) == RF_OK && s->event.kind == RF_EV_READY);
    while (rf_output(s->a.peer, out, sizeof out) > 0) {
    }
}

static void start(scripted *s, uint32_t max_requests) {
    rf_config config;
    rf_config_default(&config);
    config.max_requests = max_requests;
    open_end(&s->a, &config);
    greet(s, 0, RF_CAP_DROPS_REPEATS);
}

static rf_id id_of(uint8_t n) {
    rf_id id = {{0}};
    id.bytes[15] = n;
    return id;
}

static const rf_bytes some_key = {.ptr = (const uint8_t *)"k", .len = 1};

static rf_status ask(scripted *s, uint8_t n, uint64_t deadline, int repeat, uint64_t now) {
    uint8_t header[RF_HEADER_SIZE];
    return rf_request(s->a.peer, id_of(n), some_key, 0, deadline, repeat, now, header);
}

/* The replier of the test sends a frame, and the requester reads it at `now`. */
static void answer(scripted *s, uint8_t kind, uint8_t flags, uint8_t n, uint64_t argument,
                   const char *body, uint64_t now) {
    rf_frame frame = {.kind = kind,
                      .flags = flags,
                      .id = id_of(n),
                      .argument = argument,
                      .body = {.ptr = (const uint8_t *)body, .len = strlen(body)}};
    uint8_t out[256];
    size_t size = 0;
    CHECK(rf_frame_encode(&frame, RF_DEFAULT_MAX_LENGTH, out, sizeof out, &size) == RF_OK);
    put(&s->a, out, size);
    rf_status status = step(&s->a, now, s->scratch, &s->event);
    CHECK(status == RF_OK || status == RF_NEED_MORE);
    CHECK(s->a.len == 0);
}

static void expect_outcome(const scripted *s, uint8_t n, rf_outcome outcome, uint64_t replies) {
    CHECK(s->event.kind == RF_EV_OUTCOME);
    CHECK(s->event.id.bytes[15] == n);
    CHECK(s->event.outcome == outcome && s->event.number == replies);
}

static void expect_nothing_due(scripted *s, uint64_t now) {
    rf_poll(s->a.peer, now, &s->event);
    CHECK(s->event.kind == RF_EV_NONE);
}

static void test_request_header(void) {
    scripted s;
    start(&s, 4);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_request(s.a.peer, id_of(1), some_key, 3, 50, 0, 10, header) == RF_OK);
    rf_header read;
    CHECK(rf_header_decode(header, sizeof header, 100, &read) == RF_OK);
    CHECK(read.kind == RF_REQUEST && read.flags == 0 && read.argument == 50);
    CHECK(read.key_len == 1 && read.body_len == 3 && read.id.bytes[15] == 1);
    CHECK(rf_next_time(s.a.peer) == 50);
    close_end(&s.a);
}

static void test_replies_in_order_then_completed(void) {
    scripted s;
    start(&s, 4);
    CHECK(ask(&s, 1, 100, 0, 0) == RF_OK);
    answer(&s, RF_REPLY, 0, 1, 0, "one", 1);
    CHECK(s.event.kind == RF_EV_REPLY && s.event.number == 0 && s.event.flags == 0);
    CHECK(s.event.body.len == 3 && memcmp(s.event.body.ptr, "one", 3) == 0);
    /* A number it already has, and one above the next, are dropped (rule 3). */
    answer(&s, RF_REPLY, 0, 1, 0, "one", 2);
    CHECK(s.event.kind == RF_EV_NONE);
    answer(&s, RF_REPLY, 0, 1, 2, "three", 2);
    CHECK(s.event.kind == RF_EV_NONE);
    /* An end that counts a reply that did not arrive is dropped (rule 5). */
    answer(&s, RF_END, 0, 1, 2, "", 3);
    CHECK(s.event.kind == RF_EV_NONE);
    answer(&s, RF_REPLY, RF_REPLY_ERROR, 1, 1, "two", 3);
    CHECK(s.event.kind == RF_EV_REPLY && s.event.number == 1);
    CHECK(s.event.flags == RF_REPLY_ERROR);
    answer(&s, RF_END, 0, 1, 2, "", 4);
    expect_outcome(&s, 1, RF_COMPLETED, 2);
    /* After the outcome nothing arrives, and there is no second outcome. */
    answer(&s, RF_REPLY, 0, 1, 2, "late", 5);
    CHECK(s.event.kind == RF_EV_NONE);
    answer(&s, RF_END, 0, 1, 2, "", 5);
    CHECK(s.event.kind == RF_EV_NONE);
    expect_nothing_due(&s, 1000);
    close_end(&s.a);
}

static void test_a_reply_in_pieces(void) {
    scripted s;
    start(&s, 4);
    CHECK(ask(&s, 1, 100, 0, 0) == RF_OK);
    rf_frame frame = {.kind = RF_REPLY,
                      .id = id_of(1),
                      .body = {.ptr = (const uint8_t *)"abc", .len = 3}};
    uint8_t out[64];
    size_t size = 0;
    CHECK(rf_frame_encode(&frame, 3, out, sizeof out, &size) == RF_OK);
    for (size_t i = 0; i + 1 < size; i++) {
        put(&s.a, out + i, 1);
        CHECK(step(&s.a, 1, s.scratch, &s.event) == RF_NEED_MORE);
    }
    put(&s.a, out + size - 1, 1);
    CHECK(step(&s.a, 1, s.scratch, &s.event) == RF_OK);
    CHECK(s.event.kind == RF_EV_REPLY && memcmp(s.event.body.ptr, "abc", 3) == 0);

    /* A dropped reply is not buffered: each piece is consumed as it comes. */
    for (size_t i = 0; i < size; i++) {
        put(&s.a, out + i, 1);
        CHECK(step(&s.a, 1, s.scratch, &s.event) == RF_NEED_MORE);
        CHECK(s.a.len == (i < RF_HEADER_SIZE - 1 ? i + 1 : 0));
    }
    answer(&s, RF_END, 0, 1, 1, "", 2);
    expect_outcome(&s, 1, RF_COMPLETED, 1);
    close_end(&s.a);
}

static void test_refusals(void) {
    scripted s;
    start(&s, 4);
    CHECK(ask(&s, 1, 100, 0, 0) == RF_OK);
    answer(&s, RF_END, RF_END_BUSY, 1, 0, "", 1);
    expect_outcome(&s, 1, RF_BUSY, 0);
    /* Rule 13: the same id and deadline again, as a new copy. */
    CHECK(ask(&s, 1, 100, 0, 2) == RF_OK);
    answer(&s, RF_END, RF_END_NO_HANDLER, 1, 0, "", 3);
    expect_outcome(&s, 1, RF_UNROUTABLE, 0);
    close_end(&s.a);
}

static void test_expired(void) {
    scripted s;
    start(&s, 4);
    CHECK(ask(&s, 1, 100, 0, 100) == RF_ERR_EXPIRED);
    CHECK(ask(&s, 1, 100, 0, 99) == RF_OK);
    expect_nothing_due(&s, 99);
    /* At the deadline an end is too late, and rf_poll gives the one outcome. */
    answer(&s, RF_END, 0, 1, 0, "", 100);
    CHECK(s.event.kind == RF_EV_NONE);
    answer(&s, RF_REPLY, 0, 1, 0, "x", 100);
    CHECK(s.event.kind == RF_EV_NONE);
    rf_poll(s.a.peer, 100, &s.event);
    expect_outcome(&s, 1, RF_EXPIRED, 0);
    expect_nothing_due(&s, 200);
    /* Also without a connection. */
    CHECK(ask(&s, 2, 300, 0, 200) == RF_OK);
    rf_disconnected(s.a.peer);
    CHECK(rf_next_time(s.a.peer) == 300);
    rf_poll(s.a.peer, 300, &s.event);
    expect_outcome(&s, 2, RF_EXPIRED, 0);
    close_end(&s.a);
}

static void test_calls_that_are_refused(void) {
    scripted s;
    start(&s, 1);
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xEE, sizeof header);
    rf_bytes empty = {.ptr = NULL, .len = 0};
    rf_bytes bad = {.ptr = (const uint8_t *)"\xFF", .len = 1};
    CHECK(rf_request(s.a.peer, id_of(1), empty, 0, 100, 0, 0, header) == RF_ERR_KEY);
    CHECK(rf_request(s.a.peer, id_of(1), bad, 0, 100, 0, 0, header) == RF_ERR_KEY);
    CHECK(rf_request(s.a.peer, id_of(1), some_key, RF_DEFAULT_MAX_LENGTH, 100, 0, 0, header) ==
          RF_ERR_LENGTH);
    CHECK(header[0] == 0xEE && header[RF_HEADER_SIZE - 1] == 0xEE);
    CHECK(rf_next_time(s.a.peer) == UINT64_MAX); /* nothing was opened */

    CHECK(ask(&s, 1, 100, 0, 0) == RF_OK);
    CHECK(ask(&s, 2, 100, 0, 0) == RF_ERR_FULL);
    /* Rule 12: one copy without an end per connection. */
    CHECK(ask(&s, 1, 100, 0, 0) == RF_ERR_STATE);
    CHECK(ask(&s, 1, 100, 1, 0) == RF_ERR_STATE);

    rf_disconnected(s.a.peer);
    CHECK(ask(&s, 1, 100, 1, 0) == RF_ERR_NOT_READY);
    rf_connected(s.a.peer, 0);
    CHECK(ask(&s, 1, 100, 1, 0) == RF_ERR_NOT_READY);
    close_end(&s.a);
}

static void test_core_bytes_go_first(void) {
    scripted s;
    start(&s, 4);
    uint8_t bytes[64];
    size_t total = greeting(bytes, 7);
    rf_connected(s.a.peer, 0);
    s.a.len = 0;
    put(&s.a, bytes, total);
    CHECK(step(&s.a, 0, s.scratch, &s.event) == RF_OK && s.event.kind == RF_EV_READY);
    /* The preface and the CLOCK still wait in the core. */
    CHECK(ask(&s, 1, 100, 0, 0) == RF_WOULD_BLOCK);
    uint8_t out[64];
    CHECK(rf_output(s.a.peer, out, sizeof out) == RF_PREFACE_SIZE + RF_HEADER_SIZE);
    CHECK(ask(&s, 1, 100, 0, 0) == RF_OK);
    close_end(&s.a);
}

static void test_resend_after_a_reconnect(void) {
    scripted s;
    start(&s, 4);
    CHECK(ask(&s, 1, 100, 0, 0) == RF_OK);
    answer(&s, RF_REPLY, 0, 1, 0, "one", 1);
    expect_nothing_due(&s, 1);
    rf_disconnected(s.a.peer);
    expect_nothing_due(&s, 2);

    greet(&s, 10, RF_CAP_DROPS_REPEATS);
    CHECK(rf_next_time(s.a.peer) == 0);
    rf_poll(s.a.peer, 10, &s.event);
    CHECK(s.event.kind == RF_EV_RESEND && s.event.id.bytes[15] == 1);
    CHECK(s.event.deadline == 100);
    expect_nothing_due(&s, 10); /* once for each connection */
    CHECK(rf_next_time(s.a.peer) == 100);

    /* Before the new copy is sent, a refusal answers nothing (rules 11 and 12). */
    answer(&s, RF_END, RF_END_BUSY, 1, 0, "", 10);
    CHECK(s.event.kind == RF_EV_NONE);
    CHECK(ask(&s, 1, 100, 0, 10) == RF_ERR_STATE); /* repeat must be set */
    CHECK(ask(&s, 1, 101, 1, 10) == RF_ERR_STATE); /* the same deadline */
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_request(s.a.peer, id_of(1), some_key, 0, 100, 1, 10, header) == RF_OK);
    CHECK(header[5] == RF_REQUEST_REPEAT);
    /* A copy marked as sent again is never answered with a refusal. */
    answer(&s, RF_END, RF_END_BUSY, 1, 0, "", 11);
    CHECK(s.event.kind == RF_EV_NONE);
    answer(&s, RF_END, RF_END_NO_HANDLER, 1, 0, "", 11);
    CHECK(s.event.kind == RF_EV_NONE);
    /* The replies sent again count once, and the numbering goes on. */
    answer(&s, RF_REPLY, 0, 1, 0, "one", 12);
    CHECK(s.event.kind == RF_EV_NONE);
    answer(&s, RF_REPLY, 0, 1, 1, "two", 12);
    CHECK(s.event.kind == RF_EV_REPLY && s.event.number == 1);
    answer(&s, RF_END, 0, 1, 2, "", 13);
    expect_outcome(&s, 1, RF_COMPLETED, 2);
    close_end(&s.a);
}

static void test_no_resend_to_a_peer_that_runs_repeats(void) {
    scripted s;
    start(&s, 4);
    greet(&s, 0, 0);
    CHECK(ask(&s, 1, 100, 1, 0) == RF_ERR_STATE);
    CHECK(ask(&s, 1, 100, 0, 0) == RF_OK);
    greet(&s, 1, 0);
    expect_nothing_due(&s, 1);
    CHECK(ask(&s, 1, 100, 1, 1) == RF_ERR_STATE);
    CHECK(rf_next_time(s.a.peer) == 100);
    close_end(&s.a);
}

static void test_another_process_sent_the_first_copy(void) {
    scripted s;
    start(&s, 4);
    CHECK(ask(&s, 1, 100, 1, 0) == RF_OK);
    answer(&s, RF_END, 0, 1, 0, "", 1);
    expect_outcome(&s, 1, RF_COMPLETED, 0);
    close_end(&s.a);
}

static void test_abandon(void) {
    scripted s;
    start(&s, 1);
    CHECK(rf_abandon(s.a.peer, id_of(1)) == RF_ERR_UNKNOWN_ID);
    CHECK(ask(&s, 1, 100, 0, 0) == RF_OK);
    CHECK(rf_abandon(s.a.peer, id_of(1)) == RF_OK);
    CHECK(rf_abandon(s.a.peer, id_of(1)) == RF_ERR_UNKNOWN_ID);
    CHECK(rf_next_time(s.a.peer) == UINT64_MAX);
    /* Nothing arrives for it, and it has no outcome. */
    answer(&s, RF_REPLY, 0, 1, 0, "one", 1);
    CHECK(s.event.kind == RF_EV_NONE);
    answer(&s, RF_END, 0, 1, 1, "", 1);
    CHECK(s.event.kind == RF_EV_NONE);
    expect_nothing_due(&s, 100);
    /* The one slot is free. */
    CHECK(ask(&s, 2, 300, 0, 100) == RF_OK);
    /* Without a connection too, and then it is not sent again. */
    rf_disconnected(s.a.peer);
    CHECK(rf_abandon(s.a.peer, id_of(2)) == RF_OK);
    greet(&s, 200, RF_CAP_DROPS_REPEATS);
    expect_nothing_due(&s, 200);
    close_end(&s.a);
}

/* Greeting with link check: preface (caps include RF_CAP_LINK_CHECK) + CLOCK + PING. */
static size_t greeting_lc(uint8_t *out, uint64_t clock, uint32_t ping_ms) {
    rf_preface_encode(RF_CAP_DROPS_REPEATS | RF_CAP_LINK_CHECK, out);
    rf_header clock_h = {.kind = RF_CLOCK, .argument = clock};
    CHECK(rf_header_encode(&clock_h, 0, out + RF_PREFACE_SIZE) == RF_OK);
    rf_header ping_h = {.kind = RF_PING, .argument = ping_ms};
    CHECK(rf_header_encode(&ping_h, 0, out + RF_PREFACE_SIZE + RF_HEADER_SIZE) == RF_OK);
    return RF_PREFACE_SIZE + 2 * RF_HEADER_SIZE;
}

/* Config with link check enabled. */
static rf_config config_lc(void) {
    rf_config c;
    rf_config_default(&c);
    c.ping_ms = 1000;
    c.silent_ms = 3000;
    return c;
}

/* Join with link check: runs the full handshake including consuming both initial PINGs. */
static void join_lc(end *a, end *b, uint64_t now) {
    uint8_t scratch[QUEUE];
    rf_event event;
    a->len = 0;
    b->len = 0;
    rf_connected(a->peer, now);
    rf_connected(b->peer, now);
    flush(a, b);
    flush(b, a);
    CHECK(step(a, now, scratch, &event) == RF_NEED_MORE);
    CHECK(step(b, now, scratch, &event) == RF_NEED_MORE);
    flush(a, b);
    flush(b, a);
    CHECK(step(a, now, scratch, &event) == RF_OK && event.kind == RF_EV_READY);
    CHECK(step(b, now, scratch, &event) == RF_OK && event.kind == RF_EV_READY);
    /* Each side still has the other's initial PING to read. Consume them. */
    CHECK(step(a, now, scratch, &event) == RF_NEED_MORE);
    CHECK(step(b, now, scratch, &event) == RF_NEED_MORE);
}

/* After reading a link-check preface, the peer sends a PING right after the CLOCK. */
static void test_link_check_first_ping(void) {
    rf_config config = config_lc();
    end a;
    open_end(&a, &config);

    uint8_t bytes[96];
    size_t total = greeting_lc(bytes, 1000, 1000);

    rf_connected(a.peer, 0);
    uint8_t drain[256];
    rf_output(a.peer, drain, sizeof drain); /* drain preface */

    uint8_t scratch[QUEUE];
    rf_event event;
    put(&a, bytes, total);
    /* step() reads preface (RF_EV_NONE), reads CLOCK (RF_EV_READY), stops. PING queued in out. */
    CHECK(step(&a, 0, scratch, &event) == RF_OK && event.kind == RF_EV_READY);

    uint8_t out[256];
    size_t n = rf_output(a.peer, out, sizeof out);
    CHECK(n == 2 * RF_HEADER_SIZE); /* CLOCK + PING */
    rf_header h1, h2;
    CHECK(rf_header_decode(out, RF_HEADER_SIZE, 0, &h1) == RF_OK);
    CHECK(rf_header_decode(out + RF_HEADER_SIZE, RF_HEADER_SIZE, 0, &h2) == RF_OK);
    CHECK(h1.kind == RF_CLOCK);
    CHECK(h2.kind == RF_PING && h2.argument == 1000);
    close_end(&a);
}

/* When the other side has no RF_CAP_LINK_CHECK, link check is off: no PING, no silent close. */
static void test_link_check_no_ping_no_cap(void) {
    rf_config config = config_lc();
    end a;
    open_end(&a, &config);

    uint8_t bytes[64];
    size_t total = greeting(bytes, 1000); /* no RF_CAP_LINK_CHECK */

    rf_connected(a.peer, 0);
    uint8_t drain[256];
    rf_output(a.peer, drain, sizeof drain);

    uint8_t scratch[QUEUE];
    rf_event event;
    put(&a, bytes, total);
    CHECK(step(&a, 0, scratch, &event) == RF_OK && event.kind == RF_EV_READY);

    /* Only the CLOCK was queued, no PING. */
    uint8_t out[64];
    size_t n = rf_output(a.peer, out, sizeof out);
    CHECK(n == RF_HEADER_SIZE);
    rf_header h;
    CHECK(rf_header_decode(out, RF_HEADER_SIZE, 0, &h) == RF_OK);
    CHECK(h.kind == RF_CLOCK);
    CHECK(rf_output(a.peer, out, sizeof out) == 0);

    /* One hour of silence: link check is off, so no silent close. */
    rf_poll(a.peer, 3600000, &event);
    CHECK(event.kind == RF_EV_NONE);
    CHECK(rf_next_time(a.peer) == UINT64_MAX);
    close_end(&a);
}

/* After link check is set up, silence beyond the limit closes the connection. */
static void test_link_check_silent_close(void) {
    /* step=250, limit=max(3000,3*1000)=3000. At count=3000 no close, at 3250 close. */
    rf_config config = config_lc();
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    join_lc(&a, &b, 0);

    rf_event event;
    /* 12 steps: count=3000, not > 3000. */
    for (int i = 0; i < 12; i++) {
        rf_poll(a.peer, (uint64_t)(i + 1) * 250, &event);
        CHECK(event.kind == RF_EV_NONE);
    }
    /* 13th step: count=3250 > 3000. */
    rf_poll(a.peer, 13 * 250, &event);
    CHECK(event.kind == RF_EV_CLOSE && event.status == RF_ERR_SILENT);
    close_end(&a);
    close_end(&b);
}

/* The limit grows to 3 * their announced ping time when that is larger than silent_ms. */
static void test_link_check_limit_their_ping(void) {
    /* a: ping=1000, silent=3000. b announces ping=2000. limit=max(3000,6000)=6000. */
    rf_config config = config_lc();
    end a;
    open_end(&a, &config);

    uint8_t bytes[96];
    size_t total = greeting_lc(bytes, 1000, 2000); /* b's ping_ms=2000 */
    rf_connected(a.peer, 0);
    uint8_t drain[256];
    rf_output(a.peer, drain, sizeof drain);

    uint8_t scratch[QUEUE];
    rf_event event;
    put(&a, bytes, total);
    CHECK(step(&a, 0, scratch, &event) == RF_OK && event.kind == RF_EV_READY);
    CHECK(step(&a, 0, scratch, &event) == RF_NEED_MORE); /* consume b's PING */

    /* 24 steps (6000ms): count=6000, not > 6000. */
    for (int i = 0; i < 24; i++) {
        rf_poll(a.peer, (uint64_t)(i + 1) * 250, &event);
        CHECK(event.kind == RF_EV_NONE);
    }
    /* 25th step: count=6250 > 6000. */
    rf_poll(a.peer, 25 * 250, &event);
    CHECK(event.kind == RF_EV_CLOSE && event.status == RF_ERR_SILENT);
    close_end(&a);
}

/* Any byte received, even a partial frame, resets the silence count. */
static void test_link_check_pieces(void) {
    rf_config config = config_lc();
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    join_lc(&a, &b, 0);

    rf_event event;
    /* 10 steps without bytes: count=2500. */
    for (int i = 0; i < 10; i++) {
        rf_poll(a.peer, (uint64_t)(i + 1) * 250, &event);
        CHECK(event.kind == RF_EV_NONE);
    }

    /* One byte of a partial CLOCK resets count to 0. */
    uint8_t partial[1] = {0x00};
    size_t used = 0;
    rf_input(a.peer, partial, 1, 2500, &used, &event);

    /* 12 steps from now=2500: count goes 0 → 3000, not > 3000. */
    for (int i = 0; i < 12; i++) {
        rf_poll(a.peer, 2500 + (uint64_t)(i + 1) * 250, &event);
        CHECK(event.kind == RF_EV_NONE);
    }
    /* 13th step: count=3250, closes. */
    rf_poll(a.peer, 2500 + 13 * 250, &event);
    CHECK(event.kind == RF_EV_CLOSE && event.status == RF_ERR_SILENT);
    close_end(&a);
    close_end(&b);
}

/* A large time gap adds only one step (250ms), not the full elapsed time. */
static void test_link_check_gap(void) {
    rf_config config = config_lc();
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    join_lc(&a, &b, 0);

    rf_event event;
    /* 10 minutes: advance_count adds min(600000, 250)=250. count=250, no close. */
    rf_poll(a.peer, 600000, &event);
    CHECK(event.kind == RF_EV_NONE);

    /* From count=250, need 11 more steps to reach 3000. */
    for (int i = 0; i < 11; i++) {
        rf_poll(a.peer, 600000 + (uint64_t)(i + 1) * 250, &event);
        CHECK(event.kind == RF_EV_NONE);
    }
    /* 12th step from 600000: count=250+12*250=3250 > 3000. */
    rf_poll(a.peer, 600000 + 12 * 250, &event);
    CHECK(event.kind == RF_EV_CLOSE && event.status == RF_ERR_SILENT);
    close_end(&a);
    close_end(&b);
}

/* rf_next_time wakes at step intervals; calling it drives the connection to silent close. */
static void test_link_check_next_time(void) {
    rf_config config = config_lc();
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    join_lc(&a, &b, 0);

    /* First wake is in one step. */
    CHECK(rf_next_time(a.peer) == 250);

    rf_event event;
    uint64_t prev = 0;
    /* Drive by next_time for the first 4 steps. */
    for (int i = 0; i < 4; i++) {
        uint64_t t = rf_next_time(a.peer);
        CHECK(t == prev + 250);
        rf_poll(a.peer, t, &event);
        prev = t;
    }
    /* At t=1000 rf_poll queued a new PING; next is still step-spaced. */
    CHECK(rf_next_time(a.peer) == 1250);
    close_end(&a);
    close_end(&b);
}

/* Bad PING frames (argument=0, non-zero id) close the connection. */
static void test_link_check_ping_errors(void) {
    uint8_t scratch[QUEUE];
    rf_event event;

    /* PING with argument=0. */
    {
        rf_config config = config_lc();
        end a;
        open_end(&a, &config);
        uint8_t bytes[96];
        size_t total = greeting_lc(bytes, 1000, 1000);
        rf_connected(a.peer, 0);
        uint8_t drain[256];
        rf_output(a.peer, drain, sizeof drain);
        put(&a, bytes, total);
        CHECK(step(&a, 0, scratch, &event) == RF_OK && event.kind == RF_EV_READY);
        CHECK(step(&a, 0, scratch, &event) == RF_NEED_MORE);
        uint8_t bad[RF_HEADER_SIZE] = {0};
        bad[4] = RF_PING; /* argument stays 0 */
        put(&a, bad, RF_HEADER_SIZE);
        CHECK(step(&a, 0, scratch, &event) == RF_ERR_ARGUMENT);
        close_end(&a);
    }

    /* PING with non-zero id. */
    {
        rf_config config = config_lc();
        end a;
        open_end(&a, &config);
        uint8_t bytes[96];
        size_t total = greeting_lc(bytes, 1000, 1000);
        rf_connected(a.peer, 0);
        uint8_t drain[256];
        rf_output(a.peer, drain, sizeof drain);
        put(&a, bytes, total);
        CHECK(step(&a, 0, scratch, &event) == RF_OK && event.kind == RF_EV_READY);
        CHECK(step(&a, 0, scratch, &event) == RF_NEED_MORE);
        uint8_t bad[RF_HEADER_SIZE] = {0};
        bad[4] = RF_PING;
        bad[8] = 1;    /* non-zero id */
        bad[24] = 0xe8; bad[25] = 0x03; /* argument=1000 LE */
        put(&a, bad, RF_HEADER_SIZE);
        CHECK(step(&a, 0, scratch, &event) == RF_ERR_ID);
        close_end(&a);
    }
}

/* A PING to a peer whose preface has no RF_CAP_LINK_CHECK is a protocol error. */
static void test_link_check_ping_no_cap(void) {
    rf_config config;
    rf_config_default(&config); /* ping_ms=0: no cap bit in preface */
    end a;
    open_end(&a, &config);

    uint8_t bytes[96];
    /* b announces link check and sends a PING; a does not know the PING kind. */
    size_t total = greeting_lc(bytes, 1000, 1000);
    rf_connected(a.peer, 0);
    uint8_t drain[256];
    rf_output(a.peer, drain, sizeof drain);

    uint8_t scratch[QUEUE];
    rf_event event;
    put(&a, bytes, total);
    /* step stops at RF_EV_READY after the CLOCK; PING is still in queue. */
    CHECK(step(&a, 0, scratch, &event) == RF_OK && event.kind == RF_EV_READY);
    CHECK(step(&a, 0, scratch, &event) == RF_ERR_KIND);
    close_end(&a);
}

/* When the buffer is full, queue_ping queues at most one PING and rf_next_time still advances. */
static void test_link_check_full_buffer(void) {
    rf_config config = config_lc();
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    join_lc(&a, &b, 0);

    rf_event event;
    /* Advance to first PING time (4 steps). */
    for (int i = 0; i < 4; i++) {
        rf_poll(a.peer, (uint64_t)(i + 1) * 250, &event);
    }
    /* PING queued; don't drain it. Advance 4 more steps (second ping time). */
    for (int i = 0; i < 4; i++) {
        rf_poll(a.peer, 1000 + (uint64_t)(i + 1) * 250, &event);
        CHECK(event.kind == RF_EV_NONE);
    }
    /* The waiting PING kept a second one out; rf_next_time is in the future, not now. */
    CHECK(rf_next_time(a.peer) > 2000);
    close_end(&a);
    close_end(&b);
}

/* A PING that rf_output gives in several parts counts as taken: the next one is queued. */
static void test_link_check_ping_in_parts(void) {
    rf_config config = config_lc();
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    join_lc(&a, &b, 0);

    rf_event event;
    uint8_t out[RF_HEADER_SIZE];
    for (uint64_t now = 250; now <= 1000; now += 250) {
        rf_poll(a.peer, now, &event);
    }
    CHECK(rf_output(a.peer, out, 10) == 10);
    CHECK(rf_output(a.peer, out, sizeof out) == RF_HEADER_SIZE - 10);
    CHECK(rf_output(a.peer, out, sizeof out) == 0);
    for (uint64_t now = 1250; now <= 2000; now += 250) {
        rf_poll(a.peer, now, &event);
    }
    CHECK(rf_output(a.peer, out, sizeof out) == RF_HEADER_SIZE);
    CHECK(out[4] == RF_PING);
    close_end(&a);
    close_end(&b);
}

/* The next PING is due by the clock, also when the caller calls late. */
static void test_link_check_late_calls_keep_the_ping_time(void) {
    rf_config config = config_lc();
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    join_lc(&a, &b, 0);

    rf_event event;
    uint8_t out[64];
    rf_poll(a.peer, 999, &event);
    CHECK(rf_output(a.peer, out, sizeof out) == 0);
    CHECK(rf_next_time(a.peer) == 1000);
    rf_poll(a.peer, 5000, &event); /* one late call: one step of silence, and a PING at once */
    CHECK(event.kind == RF_EV_NONE);
    CHECK(rf_output(a.peer, out, sizeof out) == RF_HEADER_SIZE);
    CHECK(out[4] == RF_PING);
    close_end(&a);
    close_end(&b);
}

/* PINGs go on while the CLOCK of the other side has not arrived: that side may be ready. */
static void test_link_check_pings_before_the_other_clock(void) {
    rf_config config = config_lc();
    end a;
    open_end(&a, &config);
    uint8_t bytes[96], out[128], scratch[QUEUE];
    rf_event event;
    (void)greeting_lc(bytes, 1000, 1000);
    rf_connected(a.peer, 0);
    CHECK(rf_output(a.peer, out, sizeof out) == RF_PREFACE_SIZE);
    put(&a, bytes, RF_PREFACE_SIZE);
    CHECK(step(&a, 0, scratch, &event) == RF_NEED_MORE);
    CHECK(rf_output(a.peer, out, sizeof out) == 2 * RF_HEADER_SIZE); /* CLOCK and PING */
    for (uint64_t now = 250; now <= 1000; now += 250) {
        CHECK(rf_next_time(a.peer) == now);
        rf_poll(a.peer, now, &event);
        CHECK(event.kind == RF_EV_NONE);
    }
    CHECK(rf_output(a.peer, out, sizeof out) == RF_HEADER_SIZE);
    CHECK(out[4] == RF_PING);
    close_end(&a);
}

/* Rule 6: a step is a quarter of the ping time, and at most an eighth of the silence time. */
static void test_link_check_step(void) {
    static const struct {
        uint32_t ping, silent;
        uint64_t step;
    } cases[] = {{10000, 30000, 2500},   /* the defaults of the Python package */
                 {120000, 30000, 3750},  /* a long ping time: the silence time limits */
                 {40000, 600000, 10000}, /* nothing limits it to 1 s */
                 {3, 30000, 1},
                 {10000, 7, 1}};
    for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        rf_config c;
        rf_config_default(&c);
        c.ping_ms = cases[i].ping;
        c.silent_ms = cases[i].silent;
        end a;
        open_end(&a, &c);
        rf_connected(a.peer, 1000);
        uint8_t out[64];
        while (rf_output(a.peer, out, sizeof out) > 0) {
        }
        uint8_t bytes[RF_PREFACE_SIZE];
        rf_preface_encode(RF_CAP_DROPS_REPEATS | RF_CAP_LINK_CHECK, bytes);
        put(&a, bytes, sizeof bytes);
        uint8_t scratch[QUEUE];
        rf_event event;
        CHECK(step(&a, 1000, scratch, &event) == RF_NEED_MORE);
        /* Without their CLOCK, the handshake limit can come first. */
        uint64_t due = 1000 + cases[i].step;
        uint64_t late = 1000 + c.handshake_ms + 1;
        CHECK(rf_next_time(a.peer) == (due < late ? due : late));
        close_end(&a);
    }
}

/* With ping_ms=0 (default), no link check: no PINGs and rf_next_time stays UINT64_MAX. */
static void test_link_check_ping_ms_zero(void) {
    rf_config config;
    rf_config_default(&config);
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    join(&a, &b, 0, 0);

    CHECK(rf_next_time(a.peer) == UINT64_MAX);
    uint8_t out[64];
    CHECK(rf_output(a.peer, out, sizeof out) == 0);
    close_end(&a);
    close_end(&b);
}

int main(void) {
    test_config_and_memory();
    test_no_connection();
    test_handshake();
    test_every_split_of_the_greeting();
    test_the_handshake_limit();
    test_protocol_errors();
    test_chunks_are_refused();
    test_small_output();
    test_request_header();
    test_replies_in_order_then_completed();
    test_a_reply_in_pieces();
    test_refusals();
    test_expired();
    test_calls_that_are_refused();
    test_core_bytes_go_first();
    test_resend_after_a_reconnect();
    test_no_resend_to_a_peer_that_runs_repeats();
    test_another_process_sent_the_first_copy();
    test_abandon();
    test_link_check_first_ping();
    test_link_check_no_ping_no_cap();
    test_link_check_silent_close();
    test_link_check_limit_their_ping();
    test_link_check_pieces();
    test_link_check_gap();
    test_link_check_next_time();
    test_link_check_ping_errors();
    test_link_check_ping_no_cap();
    test_link_check_full_buffer();
    test_link_check_ping_in_parts();
    test_link_check_late_calls_keep_the_ping_time();
    test_link_check_pings_before_the_other_clock();
    test_link_check_step();
    test_link_check_ping_ms_zero();
    puts("peer: all tests passed");
    return 0;
}
