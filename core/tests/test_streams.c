/* Bodies of unknown length, such as live audio: both sides, over connections joined in memory. */

/* A window of chunks fits in the queue. */
#define QUEUE (1536u * 1024u)

#include "wire.h"

#define NOW 1000
#define DEADLINE 61000
#define LONGEST (3u * RF_WINDOW)

static uint8_t body[LONGEST];
static uint8_t arrived[LONGEST]; /* what the replier was given */
static uint8_t scratch[QUEUE];
static end a, b; /* large: not on the stack */

static const rf_bytes key = {.ptr = (const uint8_t *)"listen", .len = 6};

static rf_id id_of(uint8_t n) {
    rf_id id = {{0}};
    id.bytes[0] = n;
    return id;
}

static rf_config settings(uint32_t max_bodies) {
    rf_config config;
    rf_config_default(&config);
    config.max_bodies = max_bodies;
    return config;
}

/* `a` asks and `b` replies. */
static void pair(uint32_t mine, uint32_t theirs) {
    rf_config left = settings(mine);
    rf_config right = settings(theirs);
    open_end(&a, &left);
    open_end(&b, &right);
    join(&a, &b, NOW, NOW);
    memset(arrived, 0, sizeof arrived);
}

static void unpair(void) {
    close_end(&a);
    close_end(&b);
}

/* The next event of `e`, after the frames it dropped. RF_EV_NONE: it needs more bytes. */
static rf_event next(end *e, uint64_t now) {
    rf_event event;
    rf_status status = step(e, now, scratch, &event);
    CHECK(status == RF_OK || (status == RF_NEED_MORE && event.kind == RF_EV_NONE));
    return event;
}

static void closes(end *e, rf_status status) {
    rf_event event;
    CHECK(step(e, NOW, scratch, &event) == status);
    CHECK(event.kind == RF_EV_CLOSE && event.status == status);
}

static rf_status offer(end *from, end *to, uint8_t n, uint64_t total, int repeat) {
    uint8_t header[RF_HEADER_SIZE];
    uint8_t body_of_offer[RF_OFFER_SIZE];
    flush(from, to);
    rf_status status = rf_request_chunked(from->peer, id_of(n), key, total, 0, DEADLINE, repeat,
                                          NOW, header, body_of_offer);
    if (status == RF_OK) {
        put(to, header, sizeof header);
        put(to, key.ptr, key.len);
        put(to, body_of_offer, sizeof body_of_offer);
    }
    return status;
}

/* Sends one DATA of at most `cap` bytes, taken from the start of `body` at the offset it names. */
static rf_status chunk(end *from, end *to, uint8_t n, size_t cap) {
    uint8_t header[RF_HEADER_SIZE];
    uint64_t offset = 0;
    size_t len = 0;
    flush(from, to);
    rf_status status = rf_body_next(from->peer, id_of(n), cap, NOW, &offset, &len, header);
    if (status == RF_OK) {
        CHECK(len > 0 && len <= cap && offset + len <= LONGEST);
        put(to, header, sizeof header);
        put(to, body + offset, len);
    }
    return status;
}

static rf_status finish(end *from, end *to, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    flush(from, to);
    rf_status status = rf_body_end(from->peer, id_of(n), NOW, header);
    if (status == RF_OK) {
        put(to, header, sizeof header);
    }
    return status;
}

/* A frame that no core call made. */
static void forge(end *to, uint8_t kind, uint8_t flags, uint8_t n, uint64_t argument, size_t len) {
    rf_header frame = {
        .kind = kind, .flags = flags, .id = id_of(n), .argument = argument, .body_len = len};
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_header_encode(&frame, RF_DEFAULT_MAX_LENGTH, header) == RF_OK);
    put(to, header, sizeof header);
    put(to, body, len);
}

static rf_event started(end *e, uint8_t n) {
    rf_event event = next(e, NOW);
    CHECK(event.kind == RF_EV_BODY_START && event.id.bytes[0] == n);
    CHECK(event.number == 0 && event.total == RF_TOTAL_UNKNOWN && event.deadline == DEADLINE);
    CHECK(event.key.len == key.len && memcmp(event.key.ptr, key.ptr, key.len) == 0);
    return event;
}

/* The bytes of one DATA arrive, and are copied. */
static rf_event piece(end *e, uint8_t n, uint64_t offset, size_t len, int last) {
    rf_event event = next(e, NOW);
    CHECK(event.kind == RF_EV_BODY_DATA && event.id.bytes[0] == n);
    CHECK(event.number == offset && event.body.len == len);
    CHECK(last ? event.flags == RF_BODY_LAST : event.flags == 0);
    if (last) {
        CHECK(event.total == offset + len);
    } else {
        CHECK(event.total == RF_TOTAL_UNKNOWN);
    }
    if (len > 0) {
        memcpy(arrived + offset, event.body.ptr, len);
    }
    return event;
}

/* The replier took `upto` bytes, and the requester reads the ACK. */
static rf_event acked(uint8_t n, uint64_t upto, uint8_t flags) {
    CHECK(rf_body_taken(b.peer, id_of(n), upto) == RF_OK);
    flush(&b, &a);
    rf_event event = next(&a, NOW);
    CHECK(event.kind == RF_EV_BODY_ACK && event.id.bytes[0] == n && event.number == upto);
    CHECK(event.flags == flags);
    return event;
}

/* Offer, START and the first ACK of a new stream. */
static void begin(uint8_t n) {
    CHECK(offer(&a, &b, n, RF_TOTAL_UNKNOWN, 0) == RF_OK);
    CHECK(chunk(&a, &b, n, 100) == RF_BODY_WAIT); /* rule C3: no bytes before the first ACK */
    CHECK(finish(&a, &b, n) == RF_BODY_WAIT);
    started(&b, n);
    flush(&b, &a);
    rf_event event = next(&a, NOW);
    CHECK(event.kind == RF_EV_BODY_ACK && event.number == 0 && event.total == RF_TOTAL_UNKNOWN);
    CHECK(event.flags == 0);
}

static void answer(uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    flush(&b, &a);
    CHECK(rf_end(b.peer, id_of(n), header) == RF_OK);
    put(&a, header, sizeof header);
    rf_event event = next(&a, NOW);
    CHECK(event.kind == RF_EV_OUTCOME && event.outcome == RF_COMPLETED);
}

static void test_a_stream_arrives_and_is_done(void) {
    pair(2, 2);
    CHECK((rf_capabilities(a.peer) & RF_CAP_STREAMS) != 0);
    begin(1);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(chunk(&a, &b, 1, 50) == RF_OK);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK); /* more bytes: the caller has them now */
    CHECK(finish(&a, &b, 1) == RF_OK);
    CHECK(finish(&a, &b, 1) == RF_ERR_STATE);
    CHECK(chunk(&a, &b, 1, 100) == RF_BODY_WAIT); /* the end was written */
    piece(&b, 1, 0, 100, 0);
    piece(&b, 1, 100, 100, 0);
    piece(&b, 1, 200, 50, 0);
    piece(&b, 1, 250, 100, 0);
    piece(&b, 1, 350, 0, 1);
    CHECK(memcmp(arrived, body, 350) == 0);
    /* The ACK waits until the handler took the bytes, and says "done" for the last one. */
    acked(1, 100, 0);
    acked(1, 350, RF_ACK_DONE);
    CHECK(rf_body_taken(b.peer, id_of(1), 350) == RF_ERR_UNKNOWN_ID); /* the slot is free */
    answer(1);
    unpair();
}

static void test_the_handler_answers_while_the_body_comes(void) {
    pair(2, 2);
    begin(1);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    piece(&b, 1, 0, 100, 0);
    flush(&b, &a);
    CHECK(rf_reply(b.peer, id_of(1), 5, 0, header) == RF_OK);
    put(&a, header, sizeof header);
    put(&a, (const uint8_t *)"hello", 5);
    rf_event event = next(&a, NOW);
    CHECK(event.kind == RF_EV_REPLY && event.number == 0 && event.body.len == 5);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK); /* the sender goes on */
    piece(&b, 1, 100, 100, 0);
    unpair();
}

static void test_the_window_and_the_pace_of_the_handler(void) {
    pair(2, 2);
    begin(1);
    size_t sent = 0;
    while (chunk(&a, &b, 1, RF_CHUNK_MAX) == RF_OK) {
        sent += RF_CHUNK_MAX;
    }
    CHECK(sent == RF_WINDOW);
    for (uint64_t at = 0; at < RF_WINDOW; at += RF_CHUNK_MAX) {
        piece(&b, 1, at, RF_CHUNK_MAX, 0);
    }
    /* The ACK is not written while the handler took nothing: the sender waits. */
    flush(&b, &a);
    CHECK(next(&a, NOW).kind == RF_EV_NONE);
    CHECK(chunk(&a, &b, 1, RF_CHUNK_MAX) == RF_BODY_WAIT);
    acked(1, RF_CHUNK_MAX, 0);
    CHECK(chunk(&a, &b, 1, RF_CHUNK_MAX) == RF_OK);
    CHECK(chunk(&a, &b, 1, RF_CHUNK_MAX) == RF_BODY_WAIT);
    unpair();
}

static void test_a_handler_that_ends_early_frees_the_body(void) {
    pair(2, 2);
    begin(1);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    piece(&b, 1, 0, 100, 0);
    answer(1); /* the request ends before the body does */
    CHECK(rf_body_taken(b.peer, id_of(1), 100) == RF_ERR_UNKNOWN_ID);
    /* What the sender still sends is dropped. */
    CHECK(chunk(&a, &b, 1, 100) == RF_ERR_UNKNOWN_ID); /* the outcome closed the request */
    forge(&b, RF_DATA, 0, 1, 100, 10);
    CHECK(next(&b, NOW).kind == RF_EV_NONE);
    forge(&b, RF_DATA, RF_DATA_LAST, 1, 110, 0);
    CHECK(next(&b, NOW).kind == RF_EV_NONE);
    unpair();
}

static void test_a_refusal_frees_the_body(void) {
    pair(2, 2);
    CHECK(offer(&a, &b, 1, RF_TOTAL_UNKNOWN, 0) == RF_OK);
    started(&b, 1);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_refuse(b.peer, id_of(1), RF_END_BUSY, header) == RF_OK);
    put(&a, header, sizeof header);
    rf_event event = next(&a, NOW);
    CHECK(event.kind == RF_EV_OUTCOME && event.outcome == RF_BUSY);
    CHECK(rf_body_taken(b.peer, id_of(1), 0) == RF_ERR_UNKNOWN_ID);
    unpair();
}

static void test_a_stream_is_never_sent_again(void) {
    pair(2, 2);
    begin(1);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    piece(&b, 1, 0, 100, 0);
    rf_disconnected(a.peer);
    rf_disconnected(b.peer);
    join(&a, &b, NOW, NOW);
    rf_event event;
    rf_poll(a.peer, NOW, &event);
    CHECK(event.kind == RF_EV_NONE); /* no RF_EV_RESEND: the caller abandons the request */
    CHECK(rf_stop(a.peer, id_of(1), (uint8_t[RF_HEADER_SIZE]){0}) == RF_OK);
    /* A copy marked as sent again cannot be made, and one that arrives ends the connection. */
    CHECK(offer(&a, &b, 2, RF_TOTAL_UNKNOWN, 1) == RF_ERR_STATE);
    unpair();
}

static void test_a_stop_cancels_the_handler(void) {
    pair(2, 2);
    begin(1);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    piece(&b, 1, 0, 100, 0);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_stop(a.peer, id_of(1), header) == RF_OK);
    put(&b, header, sizeof header);
    rf_event event = next(&b, NOW);
    CHECK(event.kind == RF_EV_STOP && event.id.bytes[0] == 1);
    CHECK(rf_body_taken(b.peer, id_of(1), 100) == RF_ERR_UNKNOWN_ID);
    unpair();
}

static void test_the_deadline_frees_the_body(void) {
    pair(2, 2);
    begin(1);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    piece(&b, 1, 0, 100, 0);
    rf_event event;
    rf_poll(b.peer, DEADLINE, &event);
    CHECK(event.kind == RF_EV_NONE); /* the handler of a stream has its own deadline */
    CHECK(rf_body_taken(b.peer, id_of(1), 100) == RF_ERR_UNKNOWN_ID);
    unpair();
}

static void test_calls_that_send_nothing(void) {
    uint8_t header[RF_HEADER_SIZE];
    pair(2, 2);
    CHECK(rf_body_end(a.peer, id_of(1), NOW, header) == RF_ERR_UNKNOWN_ID);
    CHECK(offer(&a, &b, 1, 250, 0) == RF_OK); /* a body of known length */
    CHECK(rf_body_end(a.peer, id_of(1), NOW, header) == RF_ERR_STATE);
    CHECK(rf_body_end(a.peer, id_of(1), DEADLINE, header) == RF_ERR_STATE);
    CHECK(offer(&a, &b, 2, RF_TOTAL_UNKNOWN, 0) == RF_OK);
    CHECK(rf_body_end(a.peer, id_of(2), DEADLINE, header) == RF_ERR_EXPIRED);
    rf_disconnected(a.peer);
    CHECK(rf_body_end(a.peer, id_of(2), NOW, header) == RF_ERR_NOT_READY);
    unpair();
    /* A side that takes no chunks takes no stream. */
    pair(2, 0);
    CHECK(offer(&a, &b, 1, RF_TOTAL_UNKNOWN, 0) == RF_ERR_STATE);
    unpair();
    pair(0, 2);
    CHECK(offer(&a, &b, 1, RF_TOTAL_UNKNOWN, 0) == RF_ERR_STATE);
    unpair();
}

static void test_wrong_frames_end_the_connection(void) {
    /* An end for a body of known length. */
    pair(2, 2);
    CHECK(offer(&a, &b, 1, 250, 0) == RF_OK);
    CHECK(next(&b, NOW).kind == RF_EV_BODY_START);
    forge(&b, RF_DATA, RF_DATA_LAST, 1, 0, 0);
    closes(&b, RF_ERR_CHUNK);
    unpair();
    /* Bytes after the end. */
    pair(2, 2);
    begin(1);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(finish(&a, &b, 1) == RF_OK);
    piece(&b, 1, 0, 100, 0);
    piece(&b, 1, 100, 0, 1);
    forge(&b, RF_DATA, 0, 1, 100, 10);
    closes(&b, RF_ERR_CHUNK);
    unpair();
    /* An ACK "done" before the end was sent, and for a body of known length. */
    pair(2, 2);
    begin(1);
    forge(&a, RF_ACK, RF_ACK_DONE, 1, 0, 0);
    closes(&a, RF_ERR_CHUNK);
    unpair();
    pair(2, 2);
    CHECK(offer(&a, &b, 1, 250, 0) == RF_OK);
    CHECK(next(&b, NOW).kind == RF_EV_BODY_START);
    flush(&b, &a);
    CHECK(next(&a, NOW).kind == RF_EV_BODY_ACK);
    forge(&a, RF_ACK, RF_ACK_DONE, 1, 0, 0);
    closes(&a, RF_ERR_CHUNK);
    unpair();
    /* A marked offer of a stream. */
    pair(2, 2);
    uint8_t offer_body[RF_OFFER_SIZE] = {0};
    memset(offer_body, 0xFF, 8);
    rf_header frame = {.kind = RF_REQUEST,
                       .flags = RF_REQUEST_CHUNKED | RF_REQUEST_REPEAT,
                       .id = id_of(1),
                       .argument = DEADLINE,
                       .key_len = key.len,
                       .body_len = RF_OFFER_SIZE};
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_header_encode(&frame, RF_DEFAULT_MAX_LENGTH, header) == RF_OK);
    put(&b, header, sizeof header);
    put(&b, key.ptr, key.len);
    put(&b, offer_body, sizeof offer_body);
    closes(&b, RF_ERR_FLAGS);
    unpair();
}

int main(void) {
    for (size_t i = 0; i < sizeof body; i++) {
        body[i] = (uint8_t)(i * 31 + i / 251);
    }
    test_a_stream_arrives_and_is_done();
    test_the_handler_answers_while_the_body_comes();
    test_the_window_and_the_pace_of_the_handler();
    test_a_handler_that_ends_early_frees_the_body();
    test_a_refusal_frees_the_body();
    test_a_stream_is_never_sent_again();
    test_a_stop_cancels_the_handler();
    test_the_deadline_frees_the_body();
    test_calls_that_send_nothing();
    test_wrong_frames_end_the_connection();
    return 0;
}
