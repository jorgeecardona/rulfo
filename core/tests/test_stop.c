/* STOP: a requester that stops waiting tells the replier (docs/operations.md, rules 17 and 18). */
#include "wire.h"

#include <stdbool.h>

#define OLD_PEER (RF_CAP_DROPS_REPEATS | RF_CAP_LINK_CHECK | RF_CAP_VALUES) /* rulfo 0.1.26 */
#define NEW_PEER (RF_CAP_DROPS_REPEATS | RF_CAP_STOP)

/* One rf_peer joined to a side that the test plays with the codec. */
typedef struct {
    end a;
    uint8_t scratch[QUEUE];
    rf_event event;
} scripted;

static void drain(rf_peer *peer) {
    uint8_t out[256];
    while (rf_output(peer, out, sizeof out) > 0) {
    }
}

static void nothing_to_send(rf_peer *peer) {
    uint8_t out[8];
    CHECK(rf_output(peer, out, sizeof out) == 0);
}

/* A new connection at `now` to a side whose preface has `capabilities` and whose clock is 0. */
static void greet(scripted *s, uint64_t now, uint16_t capabilities) {
    uint8_t bytes[RF_PREFACE_SIZE + RF_HEADER_SIZE];
    rf_preface_encode(capabilities, bytes);
    rf_header clock = {.kind = RF_CLOCK, .argument = 0};
    CHECK(rf_header_encode(&clock, 0, bytes + RF_PREFACE_SIZE) == RF_OK);
    s->a.len = 0;
    rf_connected(s->a.peer, now);
    drain(s->a.peer);
    put(&s->a, bytes, sizeof bytes);
    CHECK(step(&s->a, now, s->scratch, &s->event) == RF_OK && s->event.kind == RF_EV_READY);
    drain(s->a.peer);
}

static void start(scripted *s, uint16_t capabilities, uint32_t max_ids) {
    rf_config config;
    rf_config_default(&config);
    config.max_ids = max_ids;
    open_end(&s->a, &config);
    greet(s, 0, capabilities);
}

static rf_id id_of(uint8_t n) {
    rf_id id = {{0}};
    id.bytes[15] = n;
    return id;
}

static const rf_bytes some_key = {.ptr = (const uint8_t *)"k", .len = 1};

static rf_status ask(scripted *s, uint8_t n, uint64_t deadline, uint64_t now) {
    uint8_t header[RF_HEADER_SIZE];
    return rf_request(s->a.peer, id_of(n), some_key, 0, deadline, 0, now, header);
}

/* The other side sends a frame, and the peer reads it at `now`. */
static rf_status feed(scripted *s, uint8_t kind, uint8_t flags, uint8_t n, uint64_t argument,
                      const char *key, uint64_t now) {
    rf_frame frame = {.kind = kind,
                      .flags = flags,
                      .id = id_of(n),
                      .argument = argument,
                      .key = {.ptr = (const uint8_t *)key, .len = strlen(key)}};
    uint8_t out[64];
    size_t size = 0;
    CHECK(rf_frame_encode(&frame, 100, out, sizeof out, &size) == RF_OK);
    put(&s->a, out, size);
    return step(&s->a, now, s->scratch, &s->event);
}

/* The other side sends request `n` with the deadline 100, and the peer takes it. */
static void take(scripted *s, uint8_t n, uint8_t flags, uint64_t now) {
    CHECK(feed(s, RF_REQUEST, flags, n, 100, "op", now) == RF_OK);
    CHECK(s->event.kind == RF_EV_REQUEST && s->event.id.bytes[15] == n);
}

/* The other side sends a STOP for `n`. Returns whether the peer gave RF_EV_STOP for it. */
static bool stop(scripted *s, uint8_t n, uint64_t now) {
    rf_status status = feed(s, RF_STOP, 0, n, 0, "", now);
    CHECK(s->a.len == 0);
    if (status == RF_NEED_MORE) {
        CHECK(s->event.kind == RF_EV_NONE);
        return false;
    }
    CHECK(status == RF_OK && s->event.kind == RF_EV_STOP && s->event.id.bytes[15] == n);
    return true;
}

static bool untouched(const uint8_t *header) {
    for (size_t i = 0; i < RF_HEADER_SIZE; i++) {
        if (header[i] != 0xAA) {
            return false;
        }
    }
    return true;
}

static void test_the_frame(void) {
    static const uint8_t bytes[RF_HEADER_SIZE] = {0, 0, 0, 0, 0x06, 0, 0, 0, 1,  2,  3,
                                                  4, 5, 6, 7, 8,    9, 10, 11, 12, 13, 14,
                                                  15, 16, 0, 0, 0,   0, 0, 0,  0,  0};
    rf_frame frame = {.kind = RF_STOP};
    for (uint8_t i = 0; i < 16; i++) {
        frame.id.bytes[i] = (uint8_t)(i + 1);
    }
    uint8_t out[64];
    size_t size = 0;
    CHECK(rf_frame_encode(&frame, 100, out, sizeof out, &size) == RF_OK);
    CHECK(size == sizeof bytes && memcmp(out, bytes, size) == 0);
    rf_frame read;
    CHECK(rf_frame_decode(bytes, sizeof bytes, 100, &read, &size) == RF_OK);
    CHECK(read.kind == RF_STOP && memcmp(read.id.bytes, frame.id.bytes, 16) == 0);

    frame.flags = 1;
    CHECK(rf_frame_encode(&frame, 100, out, sizeof out, &size) == RF_ERR_FLAGS);
    frame.flags = 0;
    frame.argument = 1;
    CHECK(rf_frame_encode(&frame, 100, out, sizeof out, &size) == RF_ERR_ARGUMENT);
    frame.argument = 0;
    frame.key = some_key;
    CHECK(rf_frame_encode(&frame, 100, out, sizeof out, &size) == RF_ERR_KEY);
    frame.key = (rf_bytes){0};
    frame.body = some_key;
    CHECK(rf_frame_encode(&frame, 100, out, sizeof out, &size) == RF_ERR_BODY);

    /* The same four on the way in: each one ends the connection. */
    static const struct {
        size_t at;
        uint8_t value;
        rf_status status;
    } bad[] = {{5, 1, RF_ERR_FLAGS}, {24, 1, RF_ERR_ARGUMENT}, {0, 1, RF_ERR_BODY}};
    for (size_t i = 0; i < sizeof bad / sizeof bad[0]; i++) {
        scripted s;
        start(&s, NEW_PEER, 4);
        uint8_t changed[RF_HEADER_SIZE + 1] = {0};
        memcpy(changed, bytes, sizeof bytes);
        changed[bad[i].at] = bad[i].value;
        put(&s.a, changed, sizeof changed);
        CHECK(step(&s.a, 1, s.scratch, &s.event) == bad[i].status);
        CHECK(s.event.kind == RF_EV_CLOSE && s.event.status == bad[i].status);
        close_end(&s.a);
    }
}

static void test_the_preface_has_the_stop_bit(void) {
    rf_config config;
    rf_config_default(&config);
    end e;
    open_end(&e, &config);
    rf_connected(e.peer, 0);
    uint8_t out[RF_PREFACE_SIZE];
    CHECK(rf_output(e.peer, out, sizeof out) == sizeof out);
    uint16_t capabilities = 0;
    CHECK(rf_preface_decode(out, sizeof out, &capabilities) == RF_OK);
    CHECK((capabilities & RF_CAP_STOP) != 0);
    close_end(&e);
}

static void test_a_stop_is_written_and_the_wait_is_over(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_ERR_UNKNOWN_ID);
    CHECK(ask(&s, 1, 100, 0) == RF_OK);
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_OK);
    rf_header read;
    CHECK(rf_header_decode(header, sizeof header, 100, &read) == RF_OK);
    CHECK(read.kind == RF_STOP && read.flags == 0 && read.argument == 0);
    CHECK(read.key_len == 0 && read.body_len == 0 && read.id.bytes[15] == 1);
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_ERR_UNKNOWN_ID);
    CHECK(rf_next_time(s.a.peer) == UINT64_MAX);
    /* Nothing arrives for it, and it has no outcome (rule 15). */
    CHECK(feed(&s, RF_REPLY, 0, 1, 0, "", 1) == RF_NEED_MORE && s.event.kind == RF_EV_NONE);
    CHECK(feed(&s, RF_END, 0, 1, 0, "", 1) == RF_NEED_MORE && s.event.kind == RF_EV_NONE);
    rf_poll(s.a.peer, 100, &s.event);
    CHECK(s.event.kind == RF_EV_NONE);
    close_end(&s.a);
}

static void test_no_stop_for_a_peer_without_the_bit(void) {
    scripted s;
    start(&s, OLD_PEER, 4);
    CHECK((rf_capabilities(s.a.peer) & RF_CAP_STOP) == 0);
    CHECK(ask(&s, 1, 100, 0) == RF_OK);
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_OFFLINE);
    CHECK(untouched(header));
    nothing_to_send(s.a.peer);
    /* The wait is over all the same. */
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_ERR_UNKNOWN_ID);
    CHECK(rf_abandon(s.a.peer, id_of(1)) == RF_ERR_UNKNOWN_ID);
    rf_poll(s.a.peer, 100, &s.event);
    CHECK(s.event.kind == RF_EV_NONE);
    close_end(&s.a);
}

/* Whether the bytes of the core are STOPs for exactly `n` ids, in any order. */
static uint32_t stops_sent(rf_peer *peer, uint32_t *ids) {
    uint8_t out[1024];
    size_t size = rf_output(peer, out, sizeof out);
    CHECK(size % RF_HEADER_SIZE == 0);
    *ids = 0;
    for (size_t at = 0; at < size; at += RF_HEADER_SIZE) {
        rf_header header;
        CHECK(rf_header_decode(out + at, RF_HEADER_SIZE, 100, &header) == RF_OK);
        CHECK(header.kind == RF_STOP && header.flags == 0 && header.argument == 0);
        *ids |= 1u << header.id.bytes[15];
    }
    return (uint32_t)(size / RF_HEADER_SIZE);
}

static void test_a_stop_without_a_connection_goes_on_the_next_one(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    CHECK(ask(&s, 1, 100, 0) == RF_OK);
    CHECK(ask(&s, 2, 100, 0) == RF_OK);
    CHECK(ask(&s, 3, 100, 0) == RF_OK);
    rf_disconnected(s.a.peer);
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_OFFLINE && untouched(header));
    CHECK(rf_stops_waiting(s.a.peer) == 1);
    CHECK(rf_next_time(s.a.peer) == 100);
    /* The request is not open any more. */
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_ERR_UNKNOWN_ID);
    CHECK(rf_abandon(s.a.peer, id_of(1)) == RF_ERR_UNKNOWN_ID);
    /* During the handshake the other side is not known yet. */
    rf_connected(s.a.peer, 1);
    CHECK(rf_stop(s.a.peer, id_of(2), header) == RF_OFFLINE && untouched(header));
    rf_poll(s.a.peer, 1, &s.event);
    CHECK(s.event.kind == RF_EV_NONE && rf_stops_waiting(s.a.peer) == 2);

    greet(&s, 2, NEW_PEER);
    CHECK(rf_next_time(s.a.peer) == 0);
    CHECK(ask(&s, 1, 100, 2) == RF_ERR_STATE);
    /* Nothing arrives for a stopped id. */
    CHECK(feed(&s, RF_REPLY, 0, 1, 0, "", 2) == RF_NEED_MORE && s.event.kind == RF_EV_NONE);
    CHECK(feed(&s, RF_END, 0, 1, 0, "", 2) == RF_NEED_MORE && s.event.kind == RF_EV_NONE);
    CHECK(feed(&s, RF_END, RF_END_BUSY, 2, 0, "", 2) == RF_NEED_MORE);
    CHECK(s.event.kind == RF_EV_NONE);
    rf_poll(s.a.peer, 2, &s.event);
    CHECK(s.event.kind == RF_EV_RESEND && s.event.id.bytes[15] == 3); /* only the open one */
    rf_poll(s.a.peer, 2, &s.event);
    CHECK(s.event.kind == RF_EV_NONE);
    uint32_t ids = 0;
    CHECK(stops_sent(s.a.peer, &ids) == 2 && ids == (1u << 1 | 1u << 2));
    CHECK(rf_stops_waiting(s.a.peer) == 0);
    rf_poll(s.a.peer, 2, &s.event);
    nothing_to_send(s.a.peer); /* each is sent once */
    close_end(&s.a);
}

static void test_a_waiting_stop_ends_at_the_deadline_and_needs_the_bit(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    CHECK(ask(&s, 1, 100, 0) == RF_OK);
    CHECK(ask(&s, 2, 200, 0) == RF_OK);
    rf_disconnected(s.a.peer);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_OFFLINE);
    CHECK(rf_stop(s.a.peer, id_of(2), header) == RF_OFFLINE);
    rf_poll(s.a.peer, 100, &s.event);
    CHECK(s.event.kind == RF_EV_NONE && rf_stops_waiting(s.a.peer) == 1); /* no outcome */
    greet(&s, 101, OLD_PEER);
    rf_poll(s.a.peer, 101, &s.event);
    CHECK(s.event.kind == RF_EV_NONE && rf_stops_waiting(s.a.peer) == 0);
    nothing_to_send(s.a.peer);
    CHECK(rf_next_time(s.a.peer) == UINT64_MAX);
    close_end(&s.a);
}

static void test_a_new_request_takes_the_slot_of_the_nearest_waiting_stop(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    rf_config config;
    rf_config_default(&config);
    close_end(&s.a);
    config.max_requests = 3;
    open_end(&s.a, &config);
    greet(&s, 0, NEW_PEER);
    CHECK(ask(&s, 1, 300, 0) == RF_OK);
    CHECK(ask(&s, 2, 200, 0) == RF_OK);
    CHECK(ask(&s, 3, 100, 0) == RF_OK);
    rf_disconnected(s.a.peer);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_OFFLINE);
    CHECK(rf_stop(s.a.peer, id_of(2), header) == RF_OFFLINE);
    greet(&s, 1, NEW_PEER);
    /* Before rf_poll: both STOPs wait. The open request 3 is never taken. */
    CHECK(ask(&s, 4, 100, 1) == RF_OK);
    CHECK(rf_stops_waiting(s.a.peer) == 1);
    CHECK(ask(&s, 5, 100, 1) == RF_OK);
    CHECK(rf_stops_waiting(s.a.peer) == 0);
    CHECK(ask(&s, 6, 100, 1) == RF_ERR_FULL);
    close_end(&s.a);

    open_end(&s.a, &config);
    greet(&s, 0, NEW_PEER);
    CHECK(ask(&s, 1, 300, 0) == RF_OK);
    CHECK(ask(&s, 2, 200, 0) == RF_OK);
    CHECK(ask(&s, 3, 100, 0) == RF_OK);
    rf_disconnected(s.a.peer);
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_OFFLINE);
    CHECK(rf_stop(s.a.peer, id_of(2), header) == RF_OFFLINE);
    greet(&s, 1, NEW_PEER);
    CHECK(ask(&s, 4, 100, 1) == RF_OK); /* takes the slot of 2: deadline 200 */
    rf_poll(s.a.peer, 1, &s.event);
    while (s.event.kind != RF_EV_NONE) {
        rf_poll(s.a.peer, 1, &s.event);
    }
    uint32_t ids = 0;
    CHECK(stops_sent(s.a.peer, &ids) == 1 && ids == 1u << 1);
    close_end(&s.a);
}

static void test_more_waiting_stops_than_the_room_of_the_core(void) {
    rf_config config;
    rf_config_default(&config);
    config.max_out = 2 * RF_HEADER_SIZE + RF_PREFACE_SIZE; /* room for 2 STOPs, not for 3 */
    config.max_requests = 5;
    scripted s;
    open_end(&s.a, &config);
    greet(&s, 0, NEW_PEER);
    for (uint8_t n = 1; n <= 5; n++) {
        CHECK(ask(&s, n, 100, 0) == RF_OK);
    }
    rf_disconnected(s.a.peer);
    uint8_t header[RF_HEADER_SIZE];
    for (uint8_t n = 1; n <= 5; n++) {
        CHECK(rf_stop(s.a.peer, id_of(n), header) == RF_OFFLINE);
    }
    greet(&s, 1, NEW_PEER);
    uint32_t all = 0;
    uint32_t sent = 0;
    for (int turn = 0; turn < 5 && rf_next_time(s.a.peer) == 0; turn++) {
        rf_poll(s.a.peer, 1, &s.event);
        CHECK(s.event.kind == RF_EV_NONE);
        uint32_t ids = 0;
        sent += stops_sent(s.a.peer, &ids);
        all |= ids;
    }
    CHECK(sent == 5 && all == 0x3E && rf_stops_waiting(s.a.peer) == 0);
    close_end(&s.a);
}

static void test_a_stop_waits_for_the_bytes_of_the_core(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    CHECK(ask(&s, 1, 100, 0) == RF_OK);
    /* A request with a deadline too far away: the core queues a busy end. */
    CHECK(feed(&s, RF_REQUEST, 0, 9, 99999999, "op", 1) == RF_NEED_MORE);
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_WOULD_BLOCK && untouched(header));
    /* The request is still open: it can end. */
    CHECK(feed(&s, RF_END, 0, 1, 0, "", 2) == RF_OK && s.event.kind == RF_EV_OUTCOME);
    CHECK(ask(&s, 2, 100, 2) == RF_WOULD_BLOCK);
    drain(s.a.peer);
    CHECK(ask(&s, 2, 100, 2) == RF_OK);
    CHECK(rf_stop(s.a.peer, id_of(2), header) == RF_OK && header[4] == RF_STOP);
    close_end(&s.a);
}

static void test_a_stop_for_a_copy_of_an_earlier_connection(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    CHECK(ask(&s, 1, 100, 0) == RF_OK);
    greet(&s, 1, NEW_PEER);
    CHECK(rf_next_time(s.a.peer) == 0); /* the copy waits to be sent again */
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_stop(s.a.peer, id_of(1), header) == RF_OK && header[4] == RF_STOP);
    rf_poll(s.a.peer, 1, &s.event);
    CHECK(s.event.kind == RF_EV_NONE); /* and is not sent again after the STOP */
    CHECK(rf_next_time(s.a.peer) == UINT64_MAX);
    close_end(&s.a);
}

static void test_a_stopped_request_sends_nothing_and_keeps_its_id(void) {
    scripted s;
    start(&s, OLD_PEER, 4); /* a STOP needs no bit of the side that sends it */
    take(&s, 1, 0, 1);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_reply(s.a.peer, id_of(1), 3, 0, header) == RF_OK);
    CHECK(stop(&s, 1, 2));
    CHECK(!stop(&s, 1, 2)); /* given once */
    nothing_to_send(s.a.peer);

    /* Rule 18: no reply, no end, and nothing again. */
    memset(header, 0xAA, sizeof header);
    CHECK(rf_reply(s.a.peer, id_of(1), 3, 0, header) == RF_DROPPED && untouched(header));
    CHECK(rf_reply(s.a.peer, id_of(1), 3, 0x80, header) == RF_DROPPED);
    CHECK(rf_reply_again(s.a.peer, id_of(1), 0, 3, 0, header) == RF_ERR_STATE);
    CHECK(rf_end_again(s.a.peer, id_of(1), header) == RF_ERR_STATE);
    CHECK(untouched(header));
    /* The handler has not ended: the id is not forgotten (rule 7). */
    rf_poll(s.a.peer, 100 + 60000, &s.event);
    CHECK(s.event.kind == RF_EV_NONE);
    CHECK(rf_next_time(s.a.peer) == UINT64_MAX);
    CHECK(rf_end(s.a.peer, id_of(1), header) == RF_DROPPED && untouched(header));
    CHECK(rf_end(s.a.peer, id_of(1), header) == RF_ERR_STATE);
    CHECK(rf_reply(s.a.peer, id_of(1), 3, 0, header) == RF_ERR_STATE);
    CHECK(!stop(&s, 1, 3));
    CHECK(rf_next_time(s.a.peer) == 100 + 60000);

    /* The id is still known: a copy on a new connection does not run and asks for nothing. */
    greet(&s, 4, OLD_PEER);
    CHECK(feed(&s, RF_REQUEST, RF_REQUEST_REPEAT, 1, 100, "op", 5) == RF_NEED_MORE);
    CHECK(s.event.kind == RF_EV_NONE && s.a.len == 0);
    CHECK(feed(&s, RF_REQUEST, 0, 1, 100, "op", 5) == RF_NEED_MORE);
    CHECK(s.event.kind == RF_EV_NONE);
    nothing_to_send(s.a.peer);
    CHECK(rf_reply_again(s.a.peer, id_of(1), 0, 3, 0, header) == RF_ERR_STATE);
    CHECK(rf_end_again(s.a.peer, id_of(1), header) == RF_ERR_STATE);

    /* It is forgotten as any other id: at the deadline plus the keep time. */
    rf_poll(s.a.peer, 100 + 60000 - 1, &s.event);
    CHECK(s.event.kind == RF_EV_NONE);
    rf_poll(s.a.peer, 100 + 60000, &s.event);
    CHECK(s.event.kind == RF_EV_FORGOT && s.event.id.bytes[15] == 1);
    close_end(&s.a);
}

static void test_a_stop_for_an_unknown_or_ended_id_is_dropped(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    CHECK(!stop(&s, 1, 1));
    /* It left nothing behind: the copy that comes after it runs. */
    take(&s, 1, 0, 2);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_reply(s.a.peer, id_of(1), 3, 0, header) == RF_OK);
    CHECK(rf_end(s.a.peer, id_of(1), header) == RF_OK);
    CHECK(!stop(&s, 1, 3));
    /* An ended request is not stopped: its replies can be sent again. */
    greet(&s, 4, NEW_PEER);
    CHECK(feed(&s, RF_REQUEST, RF_REQUEST_REPEAT, 1, 100, "op", 5) == RF_OK);
    CHECK(s.event.kind == RF_EV_REPEAT && s.event.number == 1 && s.event.ended);
    CHECK(rf_reply_again(s.a.peer, id_of(1), 0, 3, 0, header) == RF_OK);
    CHECK(rf_end_again(s.a.peer, id_of(1), header) == RF_OK);
    close_end(&s.a);
}

static void test_a_stop_on_a_later_connection(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    take(&s, 1, 0, 1);
    rf_disconnected(s.a.peer);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_reply(s.a.peer, id_of(1), 3, 0, header) == RF_OFFLINE);
    greet(&s, 2, NEW_PEER);
    CHECK(stop(&s, 1, 3));
    CHECK(rf_reply(s.a.peer, id_of(1), 3, 0, header) == RF_DROPPED);
    /* Also without a connection nothing is counted for it. */
    rf_disconnected(s.a.peer);
    CHECK(rf_reply(s.a.peer, id_of(1), 3, 0, header) == RF_DROPPED);
    CHECK(rf_end(s.a.peer, id_of(1), header) == RF_DROPPED);
    close_end(&s.a);
}

static void test_a_stopped_request_keeps_its_place_until_it_ends(void) {
    scripted s;
    start(&s, NEW_PEER, 1);
    take(&s, 1, 0, 1);
    CHECK(stop(&s, 1, 2));
    /* The one place is taken: a STOP frees no place in the store. */
    CHECK(feed(&s, RF_REQUEST, 0, 2, 100, "op", 3) == RF_NEED_MORE);
    uint8_t out[64];
    CHECK(rf_output(s.a.peer, out, sizeof out) == RF_HEADER_SIZE);
    CHECK(out[4] == RF_END && out[5] == RF_END_BUSY && out[23] == 2);
    close_end(&s.a);
}

static void test_a_stopped_request_that_is_refused(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    take(&s, 1, 0, 1);
    CHECK(stop(&s, 1, 2));
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    /* A refusal says that the request did not run. Nobody waits for it: it is not sent. */
    CHECK(rf_refuse(s.a.peer, id_of(1), RF_END_BUSY, header) == RF_DROPPED);
    CHECK(untouched(header));
    /* Rule 18: the request ends and the id is kept. A later copy does not run. */
    CHECK(rf_end(s.a.peer, id_of(1), header) == RF_ERR_STATE);
    greet(&s, 3, NEW_PEER);
    CHECK(feed(&s, RF_REQUEST, RF_REQUEST_REPEAT, 1, 100, "op", 4) == RF_NEED_MORE);
    CHECK(s.event.kind == RF_EV_NONE);
    rf_poll(s.a.peer, 100 + 60000, &s.event);
    CHECK(s.event.kind == RF_EV_FORGOT && s.event.id.bytes[15] == 1);
    close_end(&s.a);
}

static void test_a_stop_in_pieces(void) {
    scripted s;
    start(&s, NEW_PEER, 4);
    take(&s, 1, 0, 1);
    rf_header header = {.kind = RF_STOP, .id = id_of(1)};
    uint8_t bytes[RF_HEADER_SIZE];
    CHECK(rf_header_encode(&header, 0, bytes) == RF_OK);
    for (size_t i = 0; i + 1 < sizeof bytes; i++) {
        put(&s.a, bytes + i, 1);
        CHECK(step(&s.a, 2, s.scratch, &s.event) == RF_NEED_MORE);
        CHECK(s.event.kind == RF_EV_NONE);
    }
    put(&s.a, bytes + sizeof bytes - 1, 1);
    CHECK(step(&s.a, 2, s.scratch, &s.event) == RF_OK && s.event.kind == RF_EV_STOP);
    CHECK(s.a.len == 0);
    close_end(&s.a);
}

static void move(end *from, end *to, const uint8_t *header, const char *rest) {
    flush(from, to);
    put(to, header, RF_HEADER_SIZE);
    put(to, (const uint8_t *)rest, strlen(rest));
}

static void test_two_peers(void) {
    rf_config config;
    rf_config_default(&config);
    end a, b;
    open_end(&a, &config);
    open_end(&b, &config);
    join(&a, &b, 0, 500);
    CHECK((rf_capabilities(a.peer) & RF_CAP_STOP) != 0);
    uint8_t scratch[QUEUE];
    uint8_t header[RF_HEADER_SIZE];
    rf_event event;
    CHECK(rf_request(a.peer, id_of(1), some_key, 0, 100, 0, 0, header) == RF_OK);
    move(&a, &b, header, "k");
    CHECK(step(&b, 500, scratch, &event) == RF_OK && event.kind == RF_EV_REQUEST);
    CHECK(rf_reply(b.peer, id_of(1), 1, 0, header) == RF_OK);
    move(&b, &a, header, "x");
    CHECK(step(&a, 1, scratch, &event) == RF_OK && event.kind == RF_EV_REPLY);

    CHECK(rf_stop(a.peer, id_of(1), header) == RF_OK);
    move(&a, &b, header, "");
    CHECK(step(&b, 501, scratch, &event) == RF_OK && event.kind == RF_EV_STOP);
    CHECK(event.id.bytes[15] == 1);
    CHECK(rf_reply(b.peer, id_of(1), 1, 0, header) == RF_DROPPED);
    CHECK(rf_end(b.peer, id_of(1), header) == RF_DROPPED);
    flush(&b, &a);
    CHECK(a.len == 0);
    rf_poll(a.peer, 100, &event);
    CHECK(event.kind == RF_EV_NONE);
    close_end(&a);
    close_end(&b);
}

int main(void) {
    test_the_frame();
    test_the_preface_has_the_stop_bit();
    test_a_stop_is_written_and_the_wait_is_over();
    test_no_stop_for_a_peer_without_the_bit();
    test_a_stop_without_a_connection_goes_on_the_next_one();
    test_a_waiting_stop_ends_at_the_deadline_and_needs_the_bit();
    test_a_new_request_takes_the_slot_of_the_nearest_waiting_stop();
    test_more_waiting_stops_than_the_room_of_the_core();
    test_a_stop_waits_for_the_bytes_of_the_core();
    test_a_stop_for_a_copy_of_an_earlier_connection();
    test_a_stopped_request_sends_nothing_and_keeps_its_id();
    test_a_stop_for_an_unknown_or_ended_id_is_dropped();
    test_a_stop_on_a_later_connection();
    test_a_stopped_request_keeps_its_place_until_it_ends();
    test_a_stopped_request_that_is_refused();
    test_a_stop_in_pieces();
    test_two_peers();
    puts("stop: all tests passed");
    return 0;
}
