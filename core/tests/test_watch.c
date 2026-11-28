/* The watcher side of `latest` in rf_peer, against docs/operations.md and docs/wire-format.md.
 * The test plays the holder with the codec. */
#include "wire.h"

typedef struct {
    end a;
    uint8_t scratch[QUEUE];
    rf_event event;
} watcher;

static void drain(rf_peer *peer) {
    uint8_t out[256];
    while (rf_output(peer, out, sizeof out) > 0) {
    }
}

/* A new connection at `now` to a side whose preface has `capabilities`. */
static void greet(watcher *w, uint64_t now, uint16_t capabilities) {
    uint8_t bytes[64];
    rf_preface_encode(capabilities, bytes);
    rf_header clock = {.kind = RF_CLOCK, .argument = 7};
    CHECK(rf_header_encode(&clock, 0, bytes + RF_PREFACE_SIZE) == RF_OK);
    w->a.len = 0;
    rf_connected(w->a.peer, now);
    drain(w->a.peer);
    put(&w->a, bytes, RF_PREFACE_SIZE + RF_HEADER_SIZE);
    CHECK(step(&w->a, now, w->scratch, &w->event) == RF_OK && w->event.kind == RF_EV_READY);
    drain(w->a.peer);
}

#define HOLDER (RF_CAP_DROPS_REPEATS | RF_CAP_VALUES)

static void start(watcher *w, uint32_t max_watches) {
    rf_config config;
    rf_config_default(&config);
    config.max_watches = max_watches;
    open_end(&w->a, &config);
    greet(w, 0, HOLDER);
}

static rf_id id_of(uint8_t n) {
    rf_id id = {{0}};
    id.bytes[15] = n;
    return id;
}

static const rf_bytes some_key = {.ptr = (const uint8_t *)"k", .len = 1};

static rf_status watch_it(watcher *w, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    return rf_watch(w->a.peer, id_of(n), some_key, header);
}

static rf_status unwatch_it(watcher *w, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    return rf_unwatch(w->a.peer, id_of(n), header);
}

static size_t value_frame(uint8_t *out, size_t cap, uint8_t n, uint64_t version, uint8_t flags,
                          const char *body) {
    rf_frame frame = {.kind = RF_VALUE,
                      .flags = flags,
                      .id = id_of(n),
                      .argument = version,
                      .body = {.ptr = (const uint8_t *)body, .len = strlen(body)}};
    size_t size = 0;
    CHECK(rf_frame_encode(&frame, RF_DEFAULT_MAX_LENGTH, out, cap, &size) == RF_OK);
    return size;
}

/* The holder of the test sends a VALUE, and the watcher reads it. */
static void value(watcher *w, uint8_t n, uint64_t version, uint8_t flags, const char *body) {
    uint8_t out[256];
    size_t size = value_frame(out, sizeof out, n, version, flags, body);
    put(&w->a, out, size);
    rf_status status = step(&w->a, 1, w->scratch, &w->event);
    CHECK(status == RF_OK || status == RF_NEED_MORE);
    CHECK(w->a.len == 0);
}

static void expect_value(const watcher *w, uint8_t n, uint64_t version, uint8_t flags,
                         const char *body) {
    CHECK(w->event.kind == RF_EV_VALUE);
    CHECK(w->event.id.bytes[15] == n && w->event.number == version && w->event.flags == flags);
    CHECK(w->event.body.len == strlen(body));
    CHECK(memcmp(w->event.body.ptr, body, strlen(body)) == 0);
}

static void expect_dropped(const watcher *w) { CHECK(w->event.kind == RF_EV_NONE); }

static void expect_event(watcher *w, uint8_t kind, uint8_t n) {
    rf_poll(w->a.peer, 1, &w->event);
    CHECK(w->event.kind == kind);
    CHECK(kind == RF_EV_NONE || w->event.id.bytes[15] == n);
}

static void test_the_memory_grows_with_the_watches(void) {
    rf_config config;
    rf_config_default(&config);
    CHECK(config.max_watches == 64);
    size_t with = rf_peer_size(&config);
    config.max_watches = 0;
    size_t without = rf_peer_size(&config);
    CHECK(without > 0 && with >= without + 64 * (16 + 8));
}

static void test_watch_header(void) {
    watcher w;
    start(&w, 4);
    uint8_t header[RF_HEADER_SIZE];
    rf_bytes key = {.ptr = (const uint8_t *)"a/b", .len = 3};
    CHECK(rf_watch(w.a.peer, id_of(3), key, header) == RF_OK);
    rf_header read;
    CHECK(rf_header_decode(header, sizeof header, 100, &read) == RF_OK);
    CHECK(read.kind == RF_WATCH && read.flags == 0 && read.argument == 0);
    CHECK(read.key_len == 3 && read.body_len == 0 && read.id.bytes[15] == 3);
    /* Nothing of the core waits for it. */
    CHECK(rf_next_time(w.a.peer) == UINT64_MAX);
    close_end(&w.a);
}

static void test_bad_keys_are_not_recorded(void) {
    watcher w;
    start(&w, 1);
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    rf_bytes empty = {.ptr = NULL, .len = 0};
    CHECK(rf_watch(w.a.peer, id_of(1), empty, header) == RF_ERR_KEY);
    rf_bytes bad = {.ptr = (const uint8_t *)"\xff", .len = 1};
    CHECK(rf_watch(w.a.peer, id_of(1), bad, header) == RF_ERR_KEY);
    static uint8_t huge[65536];
    memset(huge, 'k', sizeof huge);
    rf_bytes long_key = {.ptr = huge, .len = sizeof huge};
    CHECK(rf_watch(w.a.peer, id_of(1), long_key, header) == RF_ERR_KEY_LENGTH);
    rf_bytes longest = {.ptr = huge, .len = 65535};
    CHECK(header[0] == 0xAA && header[31] == 0xAA);
    /* Without a connection too: a key that cannot be sent is refused, and takes no slot. */
    rf_disconnected(w.a.peer);
    CHECK(rf_watch(w.a.peer, id_of(1), empty, header) == RF_ERR_KEY);
    CHECK(rf_watch(w.a.peer, id_of(1), bad, header) == RF_ERR_KEY);
    CHECK(rf_watch(w.a.peer, id_of(1), long_key, header) == RF_ERR_KEY_LENGTH);
    CHECK(unwatch_it(&w, 1) == RF_ERR_UNKNOWN_ID);
    /* The one slot is still free. */
    CHECK(rf_watch(w.a.peer, id_of(2), longest, header) == RF_OFFLINE);
    close_end(&w.a);
}

static void test_too_many_watches(void) {
    watcher w;
    start(&w, 2);
    CHECK(watch_it(&w, 1) == RF_OK);
    CHECK(watch_it(&w, 2) == RF_OK);
    CHECK(watch_it(&w, 3) == RF_ERR_FULL);
    CHECK(unwatch_it(&w, 1) == RF_OK);
    CHECK(watch_it(&w, 3) == RF_OK);
    close_end(&w.a);

    watcher none;
    start(&none, 0);
    CHECK(watch_it(&none, 1) == RF_ERR_FULL);
    close_end(&none.a);
}

/* Rule 4: a watch is sent once on a connection. */
static void test_a_watch_is_sent_once_on_a_connection(void) {
    watcher w;
    start(&w, 2);
    CHECK(watch_it(&w, 1) == RF_OK);
    CHECK(watch_it(&w, 1) == RF_ERR_STATE);
    CHECK(watch_it(&w, 1) == RF_ERR_STATE);
    /* The second call took no second slot. */
    CHECK(watch_it(&w, 2) == RF_OK);
    close_end(&w.a);
}

/* Rule 9: the first VALUE is taken whatever its version, then only a higher one. */
static void test_values_go_up(void) {
    watcher w;
    start(&w, 2);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 5, 0, "five");
    expect_value(&w, 1, 5, 0, "five");
    value(&w, 1, 5, 0, "same");
    expect_dropped(&w);
    value(&w, 1, 4, 0, "four");
    expect_dropped(&w);
    value(&w, 1, 0, RF_VALUE_NONE, "");
    expect_dropped(&w);
    value(&w, 1, 6, RF_VALUE_NONE, "");
    expect_value(&w, 1, 6, RF_VALUE_NONE, "");
    value(&w, 1, UINT64_MAX, 0, "");
    expect_value(&w, 1, UINT64_MAX, 0, "");
    value(&w, 1, UINT64_MAX, 0, "x");
    expect_dropped(&w);
    close_end(&w.a);
}

/* A first VALUE with version 0 is taken: "first" is not "the last version is 0". */
static void test_the_first_value_can_be_version_zero(void) {
    watcher w;
    start(&w, 2);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 0, RF_VALUE_NONE, "");
    expect_value(&w, 1, 0, RF_VALUE_NONE, "");
    value(&w, 1, 0, RF_VALUE_NONE, "");
    expect_dropped(&w);
    close_end(&w.a);
}

static void test_a_value_goes_to_its_watch(void) {
    watcher w;
    start(&w, 3);
    CHECK(watch_it(&w, 1) == RF_OK);
    CHECK(watch_it(&w, 2) == RF_OK);
    value(&w, 2, 9, 0, "two");
    expect_value(&w, 2, 9, 0, "two");
    /* The version of watch 2 says nothing about watch 1. */
    value(&w, 1, 3, 0, "one");
    expect_value(&w, 1, 3, 0, "one");
    value(&w, 2, 4, 0, "old");
    expect_dropped(&w);
    value(&w, 1, 4, 0, "new");
    expect_value(&w, 1, 4, 0, "new");
    close_end(&w.a);
}

/* A VALUE for an id that is not watched is dropped with its body, and the next frame is read. */
static void test_a_value_of_no_watch_is_dropped(void) {
    watcher w;
    start(&w, 2);
    value(&w, 1, 1, 0, "nobody asked");
    expect_dropped(&w);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 2, 1, 0, "another id");
    expect_dropped(&w);
    value(&w, 1, 1, 0, "mine");
    expect_value(&w, 1, 1, 0, "mine");
    close_end(&w.a);
}

/* Every cut of two VALUE frames: one that is dropped, with a body, then one that is taken. */
static void test_values_in_pieces(void) {
    uint8_t bytes[256];
    size_t first = value_frame(bytes, sizeof bytes, 2, 1, 0, "dropped body");
    size_t total = first + value_frame(bytes + first, sizeof bytes - first, 1, 8, 0, "taken");
    for (size_t cut = 0; cut <= total; cut++) {
        watcher w;
        start(&w, 2);
        CHECK(watch_it(&w, 1) == RF_OK);
        put(&w.a, bytes, cut);
        rf_status status = step(&w.a, 1, w.scratch, &w.event);
        if (cut < total) {
            CHECK(status == RF_NEED_MORE && w.event.kind == RF_EV_NONE);
            put(&w.a, bytes + cut, total - cut);
            status = step(&w.a, 1, w.scratch, &w.event);
        }
        CHECK(status == RF_OK);
        expect_value(&w, 1, 8, 0, "taken");
        CHECK(w.a.len == 0);
        close_end(&w.a);
    }
}

/* Rule 14: after the end no VALUE of that id reaches the program. */
static void test_unwatch(void) {
    watcher w;
    start(&w, 1);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 1, 0, "v");
    expect_value(&w, 1, 1, 0, "v");
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_unwatch(w.a.peer, id_of(1), header) == RF_OK);
    rf_header read;
    CHECK(rf_header_decode(header, sizeof header, 0, &read) == RF_OK);
    CHECK(read.kind == RF_UNWATCH && read.flags == 0 && read.argument == 0);
    CHECK(read.key_len == 0 && read.body_len == 0 && read.id.bytes[15] == 1);
    /* A VALUE that was on the way. */
    value(&w, 1, 2, 0, "late");
    expect_dropped(&w);
    value(&w, 1, 0, RF_VALUE_REFUSED, "");
    expect_dropped(&w);
    CHECK(unwatch_it(&w, 1) == RF_ERR_UNKNOWN_ID);
    /* The slot is free. */
    CHECK(watch_it(&w, 2) == RF_OK);
    close_end(&w.a);
}

/* Rule 14: no UNWATCH for a WATCH that was not sent on this connection. */
static void test_unwatch_sends_nothing_for_a_watch_not_sent_here(void) {
    watcher w;
    start(&w, 2);
    CHECK(watch_it(&w, 1) == RF_OK);
    rf_disconnected(w.a.peer);
    /* Without a connection. */
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    CHECK(watch_it(&w, 2) == RF_OFFLINE);
    CHECK(rf_unwatch(w.a.peer, id_of(2), header) == RF_OFFLINE);
    CHECK(unwatch_it(&w, 2) == RF_ERR_UNKNOWN_ID);
    /* On the next connection, before the WATCH was sent again. */
    greet(&w, 10, HOLDER);
    CHECK(rf_unwatch(w.a.peer, id_of(1), header) == RF_OFFLINE);
    CHECK(header[4] == 0xAA);
    expect_event(&w, RF_EV_NONE, 0);
    CHECK(unwatch_it(&w, 1) == RF_ERR_UNKNOWN_ID);
    close_end(&w.a);
}

/* Rule 13: a refused watch is over, and is not sent again. */
static void test_a_refused_watch_is_over(void) {
    watcher w;
    start(&w, 1);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 3, 0, "v");
    expect_value(&w, 1, 3, 0, "v");
    value(&w, 1, 0, RF_VALUE_REFUSED, "");
    CHECK(w.event.kind == RF_EV_WATCH_ENDED && w.event.id.bytes[15] == 1);
    value(&w, 1, 4, 0, "after");
    expect_dropped(&w);
    value(&w, 1, 0, RF_VALUE_REFUSED, "");
    expect_dropped(&w);
    CHECK(unwatch_it(&w, 1) == RF_ERR_UNKNOWN_ID);
    greet(&w, 10, HOLDER);
    expect_event(&w, RF_EV_NONE, 0);
    CHECK(rf_next_time(w.a.peer) == UINT64_MAX);
    /* The slot is free. */
    CHECK(watch_it(&w, 2) == RF_OK);
    close_end(&w.a);
}

/* Rule 4: on a new connection each open watch is sent again, once. */
static void test_watches_are_sent_again(void) {
    watcher w;
    start(&w, 4);
    CHECK(watch_it(&w, 1) == RF_OK);
    CHECK(watch_it(&w, 2) == RF_OK);
    expect_event(&w, RF_EV_NONE, 0);

    rf_disconnected(w.a.peer);
    expect_event(&w, RF_EV_NONE, 0);
    CHECK(rf_next_time(w.a.peer) == UINT64_MAX);
    rf_connected(w.a.peer, 10);
    /* Not before the connection can be used. */
    expect_event(&w, RF_EV_NONE, 0);
    CHECK(rf_next_time(w.a.peer) == 10 + 5000 + 1);

    greet(&w, 10, HOLDER);
    CHECK(rf_next_time(w.a.peer) == 0);
    expect_event(&w, RF_EV_WATCH_SEND, 1);
    CHECK(rf_next_time(w.a.peer) == 0);
    expect_event(&w, RF_EV_WATCH_SEND, 2);
    /* Each once, also when the caller sends late. */
    expect_event(&w, RF_EV_NONE, 0);
    expect_event(&w, RF_EV_NONE, 0);
    CHECK(rf_next_time(w.a.peer) == UINT64_MAX);
    CHECK(watch_it(&w, 2) == RF_OK);
    CHECK(watch_it(&w, 2) == RF_ERR_STATE);
    CHECK(watch_it(&w, 1) == RF_OK);
    expect_event(&w, RF_EV_NONE, 0);
    close_end(&w.a);
}

/* A watch that the caller sent before it polled is not asked for. */
static void test_a_watch_sent_early_is_not_asked_for(void) {
    watcher w;
    start(&w, 4);
    CHECK(watch_it(&w, 1) == RF_OK);
    greet(&w, 10, HOLDER);
    CHECK(watch_it(&w, 1) == RF_OK);
    expect_event(&w, RF_EV_NONE, 0);
    CHECK(rf_next_time(w.a.peer) == UINT64_MAX);
    close_end(&w.a);
}

/* A watch that started with no connection is sent on the first one. */
static void test_a_watch_started_offline(void) {
    rf_config config;
    rf_config_default(&config);
    watcher w;
    open_end(&w.a, &config);
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    CHECK(rf_watch(w.a.peer, id_of(1), some_key, header) == RF_OFFLINE);
    CHECK(header[4] == 0xAA);
    /* Recorded once. */
    CHECK(watch_it(&w, 1) == RF_OFFLINE);
    expect_event(&w, RF_EV_NONE, 0);
    /* During the handshake too. */
    rf_connected(w.a.peer, 0);
    CHECK(watch_it(&w, 2) == RF_OFFLINE);
    greet(&w, 0, HOLDER);
    expect_event(&w, RF_EV_WATCH_SEND, 1);
    expect_event(&w, RF_EV_WATCH_SEND, 2);
    expect_event(&w, RF_EV_NONE, 0);
    /* No VALUE is taken before the WATCH was sent on this connection. */
    value(&w, 1, 1, 0, "early");
    expect_dropped(&w);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 1, 0, "v");
    expect_value(&w, 1, 1, 0, "v");
    close_end(&w.a);
}

/* Rule 9 after a reconnect: the answer to the new WATCH is taken, also with the version that
 * the watcher had, or a lower one of a holder that restarted. */
static void test_the_first_value_of_a_connection_is_taken(void) {
    watcher w;
    start(&w, 2);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 7, 0, "seven");
    expect_value(&w, 1, 7, 0, "seven");

    greet(&w, 10, HOLDER);
    /* A VALUE before the WATCH was sent here is not an answer. */
    value(&w, 1, 9, 0, "not asked");
    expect_dropped(&w);
    expect_event(&w, RF_EV_WATCH_SEND, 1);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 7, 0, "seven");
    expect_value(&w, 1, 7, 0, "seven");
    value(&w, 1, 7, 0, "seven");
    expect_dropped(&w);

    greet(&w, 20, HOLDER);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 2, 0, "restarted");
    expect_value(&w, 1, 2, 0, "restarted");
    value(&w, 1, 1, 0, "lower");
    expect_dropped(&w);
    value(&w, 1, 3, 0, "three");
    expect_value(&w, 1, 3, 0, "three");
    close_end(&w.a);
}

/* Rule 3: no WATCH to a side without the values bit, as rulfo 0.1.21 and older. */
static void test_no_watch_to_a_side_that_holds_no_values(void) {
    watcher w;
    start(&w, 2);
    CHECK(watch_it(&w, 1) == RF_OK);
    greet(&w, 10, RF_CAP_DROPS_REPEATS | RF_CAP_LINK_CHECK); /* the preface of 0.1.21 */
    expect_event(&w, RF_EV_NONE, 0);
    CHECK(rf_next_time(w.a.peer) == UINT64_MAX);
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    /* The open watch and a new one are recorded, and nothing is written. */
    CHECK(rf_watch(w.a.peer, id_of(1), some_key, header) == RF_OFFLINE);
    CHECK(rf_watch(w.a.peer, id_of(2), some_key, header) == RF_OFFLINE);
    CHECK(rf_watch(w.a.peer, id_of(2), some_key, header) == RF_OFFLINE);
    CHECK(rf_watch(w.a.peer, id_of(3), some_key, header) == RF_ERR_FULL);
    CHECK(header[4] == 0xAA);
    CHECK(rf_output(w.a.peer, header, sizeof header) == 0);
    /* A VALUE from that side is no answer. */
    value(&w, 1, 1, 0, "v");
    expect_dropped(&w);
    /* An UNWATCH is not sent either. */
    CHECK(watch_it(&w, 2) == RF_OFFLINE);
    CHECK(rf_unwatch(w.a.peer, id_of(2), header) == RF_OFFLINE);
    CHECK(header[4] == 0xAA);
    /* The next connection is to a side that holds values. */
    greet(&w, 20, HOLDER);
    expect_event(&w, RF_EV_WATCH_SEND, 1);
    expect_event(&w, RF_EV_NONE, 0);
    close_end(&w.a);
}

/* A header of the caller never goes between the bytes of a frame of the core, whatever the
 * size of the pieces that the caller takes. */
static void test_watch_waits_for_the_bytes_of_the_core(void) {
    rf_config config;
    rf_config_default(&config);
    watcher w;
    open_end(&w.a, &config);
    CHECK(watch_it(&w, 1) == RF_OFFLINE);

    uint8_t bytes[64];
    rf_preface_encode(HOLDER, bytes);
    rf_header clock = {.kind = RF_CLOCK, .argument = 7};
    CHECK(rf_header_encode(&clock, 0, bytes + RF_PREFACE_SIZE) == RF_OK);
    rf_connected(w.a.peer, 0);
    put(&w.a, bytes, RF_PREFACE_SIZE + RF_HEADER_SIZE);
    CHECK(step(&w.a, 0, w.scratch, &w.event) == RF_OK && w.event.kind == RF_EV_READY);
    expect_event(&w, RF_EV_WATCH_SEND, 1);

    /* The preface and the CLOCK of this side wait: 40 bytes, taken one at a time. */
    uint8_t out[1];
    for (size_t taken = 0; taken < RF_PREFACE_SIZE + RF_HEADER_SIZE; taken++) {
        CHECK(watch_it(&w, 1) == RF_WOULD_BLOCK);
        CHECK(watch_it(&w, 2) == RF_WOULD_BLOCK);
        CHECK(rf_output(w.a.peer, out, 1) == 1);
    }
    CHECK(rf_output(w.a.peer, out, 1) == 0);
    /* RF_WOULD_BLOCK recorded nothing for the new id, and kept the open one. */
    CHECK(unwatch_it(&w, 2) == RF_ERR_UNKNOWN_ID);
    /* The event is not given again: the caller calls again by itself. */
    expect_event(&w, RF_EV_NONE, 0);
    CHECK(watch_it(&w, 1) == RF_OK);
    close_end(&w.a);
}

static void test_unwatch_waits_for_the_bytes_of_the_core(void) {
    rf_config config;
    rf_config_default(&config);
    config.max_ids = 0; /* every request is refused as busy by the core */
    watcher w;
    open_end(&w.a, &config);
    greet(&w, 0, HOLDER);
    CHECK(watch_it(&w, 1) == RF_OK);

    rf_frame request = {.kind = RF_REQUEST,
                        .id = id_of(9),
                        .argument = 1000,
                        .key = {.ptr = (const uint8_t *)"k", .len = 1}};
    uint8_t bytes[64];
    size_t size = 0;
    CHECK(rf_frame_encode(&request, 100, bytes, sizeof bytes, &size) == RF_OK);
    put(&w.a, bytes, size);
    CHECK(step(&w.a, 1, w.scratch, &w.event) == RF_NEED_MORE);

    uint8_t out[RF_HEADER_SIZE];
    for (size_t taken = 0; taken < RF_HEADER_SIZE; taken += 8) {
        CHECK(unwatch_it(&w, 1) == RF_WOULD_BLOCK);
        CHECK(rf_output(w.a.peer, out + taken, 8) == 8);
    }
    /* The busy END left in one piece. */
    rf_header busy;
    CHECK(rf_header_decode(out, sizeof out, 0, &busy) == RF_OK);
    CHECK(busy.kind == RF_END && busy.flags == RF_END_BUSY);
    /* The watch was kept while the call could not be done. */
    value(&w, 1, 1, 0, "v");
    expect_value(&w, 1, 1, 0, "v");
    CHECK(unwatch_it(&w, 1) == RF_OK);
    close_end(&w.a);
}

/* A WATCH or an UNWATCH to a side whose own preface has no values bit is a protocol error,
 * also when that side has watches of its own. */
static void test_watch_to_this_side_is_a_protocol_error(void) {
    const uint8_t kinds[] = {RF_WATCH, RF_UNWATCH};
    for (size_t i = 0; i < sizeof kinds; i++) {
        rf_config config;
        rf_config_default(&config);
        config.max_watched = 0;
        watcher w;
        open_end(&w.a, &config);
        greet(&w, 0, HOLDER);
        CHECK(watch_it(&w, 2) == RF_OK);
        rf_frame frame = {.kind = kinds[i], .id = id_of(1)};
        if (kinds[i] == RF_WATCH) {
            frame.key = some_key;
        }
        uint8_t bytes[64];
        size_t size = 0;
        CHECK(rf_frame_encode(&frame, 100, bytes, sizeof bytes, &size) == RF_OK);
        put(&w.a, bytes, size);
        CHECK(step(&w.a, 1, w.scratch, &w.event) == RF_ERR_KIND);
        CHECK(w.event.kind == RF_EV_CLOSE && w.event.status == RF_ERR_KIND);
        close_end(&w.a);
    }
}

/* A protocol error ends the connection: the watch stays open and is sent on the next one. */
static void test_a_watch_outlives_a_protocol_error(void) {
    watcher w;
    start(&w, 2);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 5, 0, "v");
    expect_value(&w, 1, 5, 0, "v");
    uint8_t bad[RF_HEADER_SIZE] = {0};
    bad[4] = 0x7F;
    put(&w.a, bad, sizeof bad);
    CHECK(step(&w.a, 1, w.scratch, &w.event) == RF_ERR_KIND);
    /* The connection is over: nothing is written for it. */
    CHECK(watch_it(&w, 1) == RF_OFFLINE);
    greet(&w, 10, HOLDER);
    expect_event(&w, RF_EV_WATCH_SEND, 1);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 5, 0, "v");
    expect_value(&w, 1, 5, 0, "v");
    close_end(&w.a);
}

/* A watch and a request on one connection do not mix, with one id for both. */
static void test_a_watch_and_a_request_share_an_id(void) {
    watcher w;
    start(&w, 2);
    uint8_t header[RF_HEADER_SIZE];
    CHECK(rf_request(w.a.peer, id_of(1), some_key, 0, 100, 0, 1, header) == RF_OK);
    CHECK(watch_it(&w, 1) == RF_OK);
    value(&w, 1, 1, 0, "v");
    expect_value(&w, 1, 1, 0, "v");
    rf_frame reply = {.kind = RF_REPLY, .id = id_of(1)};
    uint8_t bytes[64];
    size_t size = 0;
    CHECK(rf_frame_encode(&reply, 100, bytes, sizeof bytes, &size) == RF_OK);
    put(&w.a, bytes, size);
    CHECK(step(&w.a, 1, w.scratch, &w.event) == RF_OK && w.event.kind == RF_EV_REPLY);
    CHECK(rf_abandon(w.a.peer, id_of(1)) == RF_OK);
    value(&w, 1, 2, 0, "w");
    expect_value(&w, 1, 2, 0, "w");
    close_end(&w.a);
}

int main(void) {
    test_the_memory_grows_with_the_watches();
    test_watch_header();
    test_bad_keys_are_not_recorded();
    test_too_many_watches();
    test_a_watch_is_sent_once_on_a_connection();
    test_values_go_up();
    test_the_first_value_can_be_version_zero();
    test_a_value_goes_to_its_watch();
    test_a_value_of_no_watch_is_dropped();
    test_values_in_pieces();
    test_unwatch();
    test_unwatch_sends_nothing_for_a_watch_not_sent_here();
    test_a_refused_watch_is_over();
    test_watches_are_sent_again();
    test_a_watch_sent_early_is_not_asked_for();
    test_a_watch_started_offline();
    test_the_first_value_of_a_connection_is_taken();
    test_no_watch_to_a_side_that_holds_no_values();
    test_watch_waits_for_the_bytes_of_the_core();
    test_unwatch_waits_for_the_bytes_of_the_core();
    test_watch_to_this_side_is_a_protocol_error();
    test_a_watch_outlives_a_protocol_error();
    test_a_watch_and_a_request_share_an_id();
    puts("watch: ok");
    return 0;
}
