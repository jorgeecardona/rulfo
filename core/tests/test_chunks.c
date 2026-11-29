/* Large bodies in chunks: both sides, over connections joined in memory. */

/* A window of chunks fits in the queue. */
#define QUEUE (1536u * 1024u)

#include "wire.h"

#define NOW 1000
#define DEADLINE 61000
#define LONGEST (3u * RF_WINDOW) /* the longest body of these tests */

static uint8_t body[LONGEST];
static uint8_t arrived[LONGEST]; /* what the replier was given */
static uint8_t scratch[QUEUE];
static end a, b, c; /* large: not on the stack */

static const rf_bytes key = {.ptr = (const uint8_t *)"load", .len = 4};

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

static void again(end *from, end *to) {
    rf_disconnected(from->peer);
    rf_disconnected(to->peer);
    join(from, to, NOW, NOW);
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

static rf_status offer(end *from, end *to, uint8_t n, uint64_t total, uint64_t tag, int repeat) {
    uint8_t header[RF_HEADER_SIZE];
    uint8_t body_of_offer[RF_OFFER_SIZE];
    flush(from, to);
    rf_status status = rf_request_chunked(from->peer, id_of(n), key, total, tag, DEADLINE, repeat,
                                          NOW, header, body_of_offer);
    if (status == RF_OK) {
        put(to, header, sizeof header);
        put(to, key.ptr, key.len);
        put(to, body_of_offer, sizeof body_of_offer);
    }
    return status;
}

/* Sends one DATA of at most `cap` bytes. */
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

/* A DATA frame that no core call made. */
static void forge(end *to, uint8_t kind, uint8_t flags, uint8_t n, uint64_t argument, size_t len) {
    rf_header frame = {
        .kind = kind, .flags = flags, .id = id_of(n), .argument = argument, .body_len = len};
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_header_encode(&frame, RF_DEFAULT_MAX_LENGTH, header) == RF_OK);
    put(to, header, sizeof header);
    put(to, body, len);
}

static rf_event started(end *e, uint8_t n, uint64_t have, uint64_t total) {
    rf_event event = next(e, NOW);
    CHECK(event.kind == RF_EV_BODY_START && event.id.bytes[0] == n);
    CHECK(event.number == have && event.total == total && event.deadline == DEADLINE);
    CHECK(event.key.len == key.len && memcmp(event.key.ptr, key.ptr, key.len) == 0);
    return event;
}

/* The bytes of one DATA arrive, and are copied. */
static rf_event data(end *e, uint8_t n, uint64_t offset, size_t len) {
    rf_event event = next(e, NOW);
    CHECK(event.kind == RF_EV_BODY_DATA && event.id.bytes[0] == n);
    CHECK(event.number == offset && event.body.len == len);
    memcpy(arrived + offset, event.body.ptr, len);
    CHECK((event.flags == RF_BODY_LAST) == (offset + len == event.total));
    return event;
}

/* The replier stored `upto` bytes, and the requester reads the ACK. */
static void acked(end *from, end *to, uint8_t n, uint64_t upto) {
    CHECK(rf_body_taken(to->peer, id_of(n), upto) == RF_OK);
    flush(to, from);
    rf_event event = next(from, NOW);
    CHECK(event.kind == RF_EV_BODY_ACK && event.id.bytes[0] == n && event.number == upto);
}

/* Offer, START and the first ACK of a new body of `total` bytes. */
static void begin(uint8_t n, uint64_t total) {
    CHECK(offer(&a, &b, n, total, 7, 0) == RF_OK);
    CHECK(chunk(&a, &b, n, 100) == RF_BODY_WAIT); /* rule C3 */
    started(&b, n, 0, total);
    flush(&b, &a);
    rf_event event = next(&a, NOW);
    CHECK(event.kind == RF_EV_BODY_ACK && event.number == 0 && event.total == total);
}

static void answer(uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    flush(&b, &a);
    CHECK(rf_end(b.peer, id_of(n), header) == RF_OK);
    put(&a, header, sizeof header);
    rf_event event = next(&a, NOW);
    CHECK(event.kind == RF_EV_OUTCOME && event.outcome == RF_COMPLETED);
}

static void test_settings(void) {
    rf_config none = settings(0);
    rf_config some = settings(4);
    CHECK(rf_peer_size(&some) > rf_peer_size(&none));
    CHECK(rf_peer_size(&some) - rf_peer_size(&none) <= 4 * 96);
    CHECK(rf_ids_size(&some) > rf_ids_size(&none));
    some.max_ids = 0;
    rf_config store_config = settings(2);
    void *memory = malloc(rf_ids_size(&store_config));
    void *mine = malloc(rf_peer_size(&some) + 4096);
    rf_ids *ids = NULL;
    rf_peer *peer = NULL;
    CHECK(rf_ids_init(memory, rf_ids_size(&store_config), &store_config, &ids) == RF_OK);
    CHECK(rf_peer_init_shared(mine, rf_peer_size(&some), &some, ids, &peer) == RF_ERR_CONFIG);
    some.max_bodies = 0;
    CHECK(rf_peer_init_shared(mine, rf_peer_size(&some), &some, ids, &peer) == RF_OK);
    free(mine);
    free(memory);
}

static void test_a_body_arrives_in_chunks(void) {
    pair(2, 2);
    CHECK((rf_capabilities(a.peer) & RF_CAP_CHUNKS) != 0);
    begin(1, 250);
    uint8_t header[RF_HEADER_SIZE];
    /* No answer before the body is complete. */
    CHECK(rf_reply(b.peer, id_of(1), 0, 0, header) == RF_ERR_STATE);
    CHECK(rf_end(b.peer, id_of(1), header) == RF_ERR_STATE);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(chunk(&a, &b, 1, 100) == RF_BODY_WAIT); /* all was sent */
    data(&b, 1, 0, 100);
    data(&b, 1, 100, 100);
    data(&b, 1, 200, 50);
    CHECK(memcmp(arrived, body, 250) == 0);
    CHECK(rf_body_taken(b.peer, id_of(1), 251) == RF_ERR_STATE);
    acked(&a, &b, 1, 100);
    CHECK(rf_body_taken(b.peer, id_of(1), 99) == RF_ERR_STATE);
    acked(&a, &b, 1, 250);
    /* The ACK of the last byte frees the slot. */
    CHECK(rf_body_taken(b.peer, id_of(1), 250) == RF_ERR_UNKNOWN_ID);
    answer(1);
    CHECK(chunk(&a, &b, 1, 100) == RF_ERR_UNKNOWN_ID);
    unpair();
}

static void test_the_window(void) {
    pair(2, 2);
    uint64_t total = 2 * RF_WINDOW;
    begin(1, total);
    for (uint64_t i = 0; i < RF_WINDOW / RF_CHUNK_MAX; i++) {
        CHECK(chunk(&a, &b, 1, SIZE_MAX) == RF_OK); /* cut to RF_CHUNK_MAX */
    }
    CHECK(chunk(&a, &b, 1, SIZE_MAX) == RF_BODY_WAIT);
    for (uint64_t i = 0; i < RF_WINDOW / RF_CHUNK_MAX; i++) {
        data(&b, 1, i * RF_CHUNK_MAX, RF_CHUNK_MAX);
    }
    CHECK(chunk(&a, &b, 1, SIZE_MAX) == RF_BODY_WAIT);
    acked(&a, &b, 1, 100);
    CHECK(chunk(&a, &b, 1, SIZE_MAX) == RF_OK); /* 100 bytes of room */
    data(&b, 1, RF_WINDOW, 100);
    CHECK(chunk(&a, &b, 1, SIZE_MAX) == RF_BODY_WAIT);
    unpair();
}

static void test_a_transfer_goes_on_after_a_reconnect(void) {
    pair(2, 2);
    begin(1, 400);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK); /* lost with the connection */
    data(&b, 1, 0, 100);
    data(&b, 1, 100, 100);
    CHECK(rf_body_taken(b.peer, id_of(1), 100) == RF_OK);
    again(&a, &b);
    CHECK(chunk(&a, &b, 1, 100) == RF_BODY_WAIT);
    rf_event event;
    rf_poll(a.peer, NOW, &event);
    CHECK(event.kind == RF_EV_RESEND && event.deadline == DEADLINE);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_request(a.peer, id_of(1), key, 400, DEADLINE, 1, NOW, header) == RF_ERR_STATE);
    CHECK(offer(&a, &b, 1, 401, 7, 1) == RF_ERR_STATE);
    CHECK(offer(&a, &b, 1, 400, 8, 1) == RF_ERR_STATE);
    CHECK(offer(&a, &b, 1, 400, 7, 1) == RF_OK);
    event = started(&b, 1, 200, 400);
    CHECK(event.flags == RF_REQUEST_REPEAT);
    /* The first ACK waits until every byte given was stored. */
    flush(&b, &a);
    CHECK(next(&a, NOW).kind == RF_EV_NONE);
    acked(&a, &b, 1, 200);
    CHECK(chunk(&a, &b, 1, 400) == RF_OK);
    data(&b, 1, 200, 200);
    CHECK(memcmp(arrived, body, 400) == 0);
    acked(&a, &b, 1, 400);
    answer(1);
    unpair();
}

/* A second process, or one that restarted, offers another body under the id. */
static void test_another_body_starts_anew(void) {
    pair(2, 2);
    begin(1, 300);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    data(&b, 1, 0, 100);
    close_end(&a);
    rf_config config = settings(2);
    open_end(&a, &config);
    again(&a, &b);
    CHECK(offer(&a, &b, 1, 500, 8, 1) == RF_OK);
    started(&b, 1, 0, 500);
    flush(&b, &a);
    rf_event event = next(&a, NOW);
    CHECK(event.kind == RF_EV_BODY_ACK && event.number == 0 && event.total == 500);
    CHECK(chunk(&a, &b, 1, 500) == RF_OK);
    data(&b, 1, 0, 500);
    unpair();

    /* The same tag with another length is a protocol error. */
    pair(2, 2);
    begin(1, 300);
    close_end(&a);
    open_end(&a, &config);
    again(&a, &b);
    CHECK(offer(&a, &b, 1, 301, 7, 1) == RF_OK);
    closes(&b, RF_ERR_BODY);
    unpair();
}

static void test_a_body_that_is_complete(void) {
    pair(2, 2);
    begin(1, 100);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    data(&b, 1, 0, 100);
    /* The ACK was not written yet: it goes on the next connection. */
    CHECK(rf_body_taken(b.peer, id_of(1), 100) == RF_OK);
    again(&a, &b);
    CHECK(offer(&a, &b, 1, 100, 7, 1) == RF_OK);
    rf_event event = next(&b, NOW);
    CHECK(event.kind == RF_EV_REPEAT && event.number == 0 && !event.ended);
    flush(&b, &a);
    event = next(&a, NOW);
    CHECK(event.kind == RF_EV_BODY_ACK && event.number == 100);
    CHECK(chunk(&a, &b, 1, 100) == RF_BODY_WAIT);
    /* Written and lost: the id answers the offer. */
    again(&a, &b);
    CHECK(offer(&a, &b, 1, 100, 7, 1) == RF_OK);
    CHECK(next(&b, NOW).kind == RF_EV_REPEAT);
    flush(&b, &a);
    event = next(&a, NOW);
    CHECK(event.kind == RF_EV_BODY_ACK && event.number == 100);
    answer(1);
    unpair();
}

/* Refuses before rf_output was called: no ACK of the offer is written. */
static void refused(rf_status expected, uint8_t flags) {
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_refuse(b.peer, id_of(1), flags, header) == expected);
    if (expected == RF_OK) {
        put(&a, header, sizeof header);
    }
}

static void test_refusals(void) {
    pair(2, 2);
    CHECK(offer(&a, &b, 1, 100, 7, 0) == RF_OK);
    started(&b, 1, 0, 100);
    refused(RF_OK, RF_END_TOO_LARGE);
    CHECK(rf_body_taken(b.peer, id_of(1), 0) == RF_ERR_UNKNOWN_ID);
    rf_event event = next(&a, NOW);
    CHECK(event.kind == RF_EV_OUTCOME && event.outcome == RF_BUSY);
    CHECK(event.flags == RF_END_TOO_LARGE);
    unpair();

    /* After the first ACK: the DATA that is on the way is dropped. */
    pair(2, 2);
    begin(1, 300);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    refused(RF_OK, RF_END_BUSY);
    CHECK(next(&b, NOW).kind == RF_EV_NONE);
    CHECK(b.len == 0);
    event = next(&a, NOW);
    CHECK(event.kind == RF_EV_OUTCOME && event.outcome == RF_BUSY && event.flags == 0);
    unpair();

    /* A marked copy is never refused (rule 11). */
    pair(2, 2);
    CHECK(offer(&a, &b, 1, 100, 7, 1) == RF_OK);
    started(&b, 1, 0, 100);
    refused(RF_DROPPED, RF_END_TOO_LARGE);
    CHECK(rf_body_taken(b.peer, id_of(1), 0) == RF_ERR_UNKNOWN_ID);
    unpair();

    /* Too large is a refusal of a body that is not complete. */
    pair(2, 2);
    begin(1, 100);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    data(&b, 1, 0, 100);
    refused(RF_ERR_FLAGS, RF_END_TOO_LARGE);
    refused(RF_OK, RF_END_BUSY);
    CHECK(rf_body_taken(b.peer, id_of(1), 100) == RF_ERR_UNKNOWN_ID);
    unpair();

    /* No free slot: busy, without an event. */
    pair(2, 1);
    begin(1, 100);
    CHECK(offer(&a, &b, 2, 100, 7, 0) == RF_OK);
    CHECK(next(&b, NOW).kind == RF_EV_NONE);
    flush(&b, &a);
    event = next(&a, NOW);
    CHECK(event.kind == RF_EV_OUTCOME && event.id.bytes[0] == 2 && event.outcome == RF_BUSY);
    /* A marked one is dropped. */
    CHECK(offer(&a, &b, 3, 100, 7, 1) == RF_OK);
    CHECK(next(&b, NOW).kind == RF_EV_NONE);
    flush(&b, &a);
    CHECK(next(&a, NOW).kind == RF_EV_NONE);
    unpair();
}

static void test_a_stop_drops_the_body(void) {
    pair(2, 2);
    begin(1, 300);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    data(&b, 1, 0, 100);
    uint8_t header[RF_HEADER_SIZE];
    flush(&a, &b);
    CHECK(rf_stop(a.peer, id_of(1), header) == RF_OK);
    put(&b, header, sizeof header);
    rf_event event = next(&b, NOW);
    CHECK(event.kind == RF_EV_BODY_DROPPED && event.id.bytes[0] == 1);
    CHECK(rf_body_taken(b.peer, id_of(1), 100) == RF_ERR_UNKNOWN_ID);
    CHECK(chunk(&a, &b, 1, 100) == RF_ERR_UNKNOWN_ID);
    CHECK(rf_end(b.peer, id_of(1), header) == RF_ERR_STATE);
    /* The id is kept: a later copy gets nothing. */
    again(&a, &b);
    CHECK(offer(&a, &b, 1, 300, 7, 1) == RF_OK);
    CHECK(next(&b, NOW).kind == RF_EV_NONE);
    flush(&b, &a);
    CHECK(next(&a, NOW).kind == RF_EV_NONE);
    unpair();
}

static void test_the_deadline_drops_the_body(void) {
    pair(2, 2);
    begin(1, 300);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(rf_next_time(b.peer) == DEADLINE);
    rf_disconnected(b.peer);
    rf_event event;
    rf_poll(b.peer, DEADLINE - 1, &event);
    CHECK(event.kind == RF_EV_NONE);
    rf_poll(b.peer, DEADLINE, &event);
    CHECK(event.kind == RF_EV_BODY_DROPPED && event.id.bytes[0] == 1);
    CHECK(rf_body_taken(b.peer, id_of(1), 0) == RF_ERR_UNKNOWN_ID);
    rf_poll(b.peer, DEADLINE, &event);
    CHECK(event.kind == RF_EV_NONE);
    rf_poll(b.peer, DEADLINE + 60000, &event);
    CHECK(event.kind == RF_EV_FORGOT && event.id.bytes[0] == 1);
    uint8_t header[RF_HEADER_SIZE];
    uint64_t offset;
    size_t len;
    CHECK(rf_body_next(a.peer, id_of(1), 100, DEADLINE, &offset, &len, header) == RF_ERR_EXPIRED);
    rf_poll(a.peer, DEADLINE, &event);
    CHECK(event.kind == RF_EV_OUTCOME && event.outcome == RF_EXPIRED);
    unpair();
}

static void test_calls_that_send_nothing(void) {
    pair(2, 2);
    uint8_t header[RF_HEADER_SIZE];
    uint8_t body_of_offer[RF_OFFER_SIZE];
    uint64_t offset;
    size_t len;
    CHECK(offer(&a, &b, 1, 0, 7, 0) == RF_ERR_BODY);
    CHECK(rf_request(a.peer, id_of(2), key, 0, DEADLINE, 0, NOW, header) == RF_OK);
    CHECK(rf_body_next(a.peer, id_of(2), 100, NOW, &offset, &len, header) == RF_ERR_STATE);
    CHECK(rf_body_next(a.peer, id_of(3), 100, NOW, &offset, &len, header) == RF_ERR_UNKNOWN_ID);
    begin(1, 100);
    CHECK(rf_body_next(a.peer, id_of(1), 0, NOW, &offset, &len, header) == RF_ERR_SPACE);
    rf_disconnected(a.peer);
    CHECK(rf_body_next(a.peer, id_of(1), 9, NOW, &offset, &len, header) == RF_ERR_NOT_READY);
    CHECK(rf_request_chunked(a.peer, id_of(4), key, 9, 1, DEADLINE, 0, NOW, header,
                             body_of_offer) == RF_ERR_NOT_READY);
    unpair();
}

/* A side with max_bodies 0 takes no chunks, and none are sent to it. */
static void test_a_side_without_chunks(void) {
    pair(2, 0);
    CHECK((rf_capabilities(a.peer) & RF_CAP_CHUNKS) == 0);
    CHECK(offer(&a, &b, 1, 100, 7, 0) == RF_ERR_STATE);
    forge(&a, RF_ACK, 0, 1, 0, 0);
    closes(&a, RF_ERR_KIND);
    unpair();

    pair(0, 2);
    CHECK(offer(&a, &b, 1, 100, 7, 0) == RF_ERR_STATE);
    forge(&b, RF_DATA, 0, 1, 0, 1);
    closes(&b, RF_ERR_KIND);
    unpair();

    /* An open body is not sent again to a side that takes none: it expires. */
    pair(2, 2);
    begin(1, 100);
    close_end(&b);
    rf_config config = settings(0);
    open_end(&b, &config);
    again(&a, &b);
    rf_event event;
    rf_poll(a.peer, NOW, &event);
    CHECK(event.kind == RF_EV_NONE && rf_next_time(a.peer) == DEADLINE);
    unpair();
}

static void test_wrong_chunks_end_the_connection(void) {
    const struct {
        uint8_t flags;
        uint64_t offset;
        size_t len;
        rf_status status;
    } cases[] = {
        {0, 1, 1, RF_ERR_CHUNK},     /* not the next byte */
        {0, 0, 301, RF_ERR_CHUNK},   /* past the end */
        {RF_BODY_REPLY, 0, 1, RF_ERR_FLAGS},
    };
    for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        pair(2, 2);
        begin(1, 300);
        forge(&b, RF_DATA, cases[i].flags, 1, cases[i].offset, cases[i].len);
        closes(&b, cases[i].status);
        unpair();
    }
    /* Before the first ACK. */
    pair(2, 2);
    CHECK(offer(&a, &b, 1, 300, 7, 0) == RF_OK);
    forge(&b, RF_DATA, 0, 1, 0, 1);
    rf_event event;
    CHECK(step(&b, NOW, scratch, &event) == RF_OK && event.kind == RF_EV_BODY_START);
    closes(&b, RF_ERR_CHUNK);
    unpair();
    /* Past the window. */
    pair(2, 2);
    begin(1, 2 * RF_WINDOW);
    for (uint64_t i = 0; i < RF_WINDOW / RF_CHUNK_MAX; i++) {
        CHECK(chunk(&a, &b, 1, SIZE_MAX) == RF_OK);
        data(&b, 1, i * RF_CHUNK_MAX, RF_CHUNK_MAX);
    }
    forge(&b, RF_DATA, 0, 1, RF_WINDOW, 1);
    closes(&b, RF_ERR_CHUNK);
    unpair();
    /* An offer of no bytes. */
    pair(2, 2);
    rf_header frame = {.kind = RF_REQUEST,
                       .flags = RF_REQUEST_CHUNKED,
                       .id = id_of(1),
                       .argument = DEADLINE,
                       .key_len = 1,
                       .body_len = RF_OFFER_SIZE};
    uint8_t header[RF_HEADER_SIZE];
    const uint8_t zeros[1 + RF_OFFER_SIZE] = {'k'};
    CHECK(rf_header_encode(&frame, RF_DEFAULT_MAX_LENGTH, header) == RF_OK);
    put(&b, header, sizeof header);
    put(&b, zeros, sizeof zeros);
    closes(&b, RF_ERR_BODY);
    unpair();
    /* A reply in chunks is not read yet. */
    pair(2, 2);
    rf_header reply = {
        .kind = RF_REPLY, .flags = RF_REPLY_CHUNKED, .id = id_of(1), .body_len = RF_OFFER_SIZE};
    CHECK(rf_header_encode(&reply, RF_DEFAULT_MAX_LENGTH, header) == RF_OK);
    put(&a, header, sizeof header);
    closes(&a, RF_ERR_FLAGS);
    unpair();
}

static void test_wrong_acks_end_the_connection(void) {
    const struct {
        uint8_t flags;
        uint64_t number;
        rf_status status;
    } cases[] = {
        {0, 301, RF_ERR_CHUNK}, /* more than the body */
        {0, 200, RF_ERR_CHUNK}, /* more than was sent */
        {0, 40, RF_ERR_CHUNK},  /* lower than the one before */
        {RF_BODY_REPLY, 100, RF_ERR_FLAGS},
    };
    for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        pair(2, 2);
        begin(1, 300);
        CHECK(chunk(&a, &b, 1, 100) == RF_OK);
        data(&b, 1, 0, 100);
        acked(&a, &b, 1, 50);
        forge(&a, RF_ACK, cases[i].flags, 1, cases[i].number, 0);
        closes(&a, cases[i].status);
        unpair();
    }
    /* An ACK of nothing that is open is dropped. */
    pair(2, 2);
    forge(&a, RF_ACK, 0, 9, 7, 0);
    CHECK(next(&a, NOW).kind == RF_EV_NONE && a.len == 0);
    unpair();
}

/* Two connections of one party share the ids and the bodies. */
static void test_a_second_connection_of_a_party_goes_on(void) {
    rf_config store_config = settings(2);
    void *memory = malloc(rf_ids_size(&store_config));
    rf_ids *ids = NULL;
    CHECK(rf_ids_init(memory, rf_ids_size(&store_config), &store_config, &ids) == RF_OK);
    rf_config shared = settings(0);
    shared.max_ids = 0;
    rf_config asking = settings(2);
    static end other; /* the second replier */
    open_end(&a, &asking);
    open_end(&c, &asking);
    b.memory = malloc(rf_peer_size(&shared));
    other.memory = malloc(rf_peer_size(&shared));
    CHECK(rf_peer_init_shared(b.memory, rf_peer_size(&shared), &shared, ids, &b.peer) == RF_OK);
    CHECK(rf_peer_init_shared(other.memory, rf_peer_size(&shared), &shared, ids, &other.peer) ==
          RF_OK);
    b.len = 0;
    other.len = 0;
    join(&a, &b, NOW, NOW);
    join(&c, &other, NOW, NOW);
    memset(arrived, 0, sizeof arrived);
    begin(1, 300);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    CHECK(chunk(&a, &b, 1, 100) == RF_OK);
    data(&b, 1, 0, 100);
    CHECK(rf_body_taken(b.peer, id_of(1), 100) == RF_OK);
    CHECK(offer(&c, &other, 1, 300, 7, 1) == RF_OK);
    started(&other, 1, 100, 300);
    /* The DATA that waits on the first connection is dropped, and its ACK is not sent. */
    CHECK(next(&b, NOW).kind == RF_EV_NONE && b.len == 0);
    flush(&b, &a);
    CHECK(next(&a, NOW).kind == RF_EV_NONE);
    flush(&other, &c);
    rf_event event = next(&c, NOW);
    CHECK(event.kind == RF_EV_BODY_ACK && event.number == 100);
    CHECK(chunk(&c, &other, 1, 300) == RF_OK);
    data(&other, 1, 100, 200);
    CHECK(memcmp(arrived, body, 300) == 0);
    close_end(&a);
    close_end(&b);
    close_end(&c);
    close_end(&other);
    free(memory);
}

int main(void) {
    for (size_t i = 0; i < sizeof body; i++) {
        body[i] = (uint8_t)(i * 31 + i / 251);
    }
    test_settings();
    test_a_body_arrives_in_chunks();
    test_the_window();
    test_a_transfer_goes_on_after_a_reconnect();
    test_another_body_starts_anew();
    test_a_body_that_is_complete();
    test_refusals();
    test_a_stop_drops_the_body();
    test_the_deadline_drops_the_body();
    test_calls_that_send_nothing();
    test_a_side_without_chunks();
    test_wrong_chunks_end_the_connection();
    test_wrong_acks_end_the_connection();
    test_a_second_connection_of_a_party_goes_on();
    return 0;
}
