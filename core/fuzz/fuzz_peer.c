/* libFuzzer target for rf_peer: the input is a list of calls and received frames. The target
 * keeps its own list of open requests, remembered ids and watches and aborts when the core
 * breaks a rule of docs/operations.md. */
#include "rulfo.h"

#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#define REQUIRE(condition) \
    do {                   \
        if (!(condition)) { \
            abort();       \
        }                  \
    } while (0)

#define IDS 4
#define BUFFER 512
#define PING_MS 8 /* with the link check: a step of 2 ms */
#define SILENT_MS 20
#define WATCHES 2

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size);

typedef struct {
    const uint8_t *data;
    size_t len;
} source;

static uint8_t take(source *s) {
    if (s->len == 0) {
        return 0;
    }
    s->len--;
    return *s->data++;
}

typedef struct {
    rf_peer *peer;
    uint64_t now;
    uint8_t in[BUFFER];
    size_t in_len;
    bool open[IDS];       /* requests we sent that have no outcome */
    uint64_t replies[IDS];
    uint64_t deadline[IDS];
    bool known[IDS];      /* ids the core remembers as replier */
    bool marked[IDS];     /* the copy that was taken was marked as sent again */
    uint64_t brought[IDS]; /* the connection that brought it */
    uint64_t connection;
    bool greeted;
    uint8_t sent[256]; /* bytes taken from rf_output and not checked yet */
    size_t sent_len;
    bool preface_sent;
    size_t unmarked[IDS]; /* unmarked requests received since the connect, less busy ends */
    bool clean; /* only a greeting and then whole well-formed frames since the connect */
    bool link_check;  /* this peer was made with the link check */
    bool linked;      /* the greeting of this connection offered it too */
    uint64_t fed_at;  /* when bytes were last passed to rf_input */
    bool watching[IDS];        /* watches the core has open */
    uint64_t watch_sent[IDS];  /* the connection that carried the WATCH, 0 after it ended */
    uint64_t watch_asked[IDS]; /* the connection that RF_EV_WATCH_SEND was given for */
    bool seen[IDS];            /* a VALUE was taken since that WATCH */
    uint64_t version[IDS];     /* of the newest VALUE taken */
    size_t values;             /* RF_EV_VALUE events so far */
    size_t ends;               /* RF_EV_WATCH_ENDED events so far */
    bool holder;               /* this peer was made with max_watched above 0 */
    bool served[IDS];          /* watches of the other side that the core keeps */
    bool answered[IDS];        /* a VALUE was sent for it */
    uint64_t sent_version[IDS]; /* the version of the newest VALUE sent */
    size_t others;             /* kept watches with an id outside our range */
    size_t asked[IDS];         /* WATCH frames passed in, less RF_EV_WATCH and refusals */
    size_t watch_events;       /* RF_EV_WATCH events so far */
    bool ready;                /* RF_EV_READY came on this connection, and no end of it */
    size_t refused[IDS];       /* refusals that the core made, seen in its output */
    bool ended[IDS];           /* a known id whose end was made */
    bool stopped[IDS];         /* a known id that got RF_EV_STOP */
    size_t stops;              /* RF_EV_STOP events so far */
    bool stopping[IDS];        /* stopped without a connection: the core may send its STOP */
    bool bodies;               /* this peer was made with max_bodies above 0 */
    bool arriving[IDS];        /* a known id whose body comes in chunks and is not complete */
    uint64_t total[IDS];       /* of that body */
    uint64_t have[IDS];        /* bytes of it given in events */
    uint64_t chunked[IDS];     /* of an open request: the length of its body, 0: inline */
    uint64_t next[IDS];        /* the offset of its next DATA */
    uint64_t acked[IDS];       /* the number of its newest ACK */
    uint64_t chunk_on[IDS];    /* the connection whose first ACK was read */
} world;

static rf_id id_of(uint8_t n) {
    rf_id id = {{0}};
    id.bytes[0] = n;
    return id;
}

static bool same_id(const rf_id *a, uint8_t n) {
    rf_id b = id_of(n);
    return memcmp(a->bytes, b.bytes, sizeof b.bytes) == 0;
}

/* Whether the core sent the WATCH of `n` on the connection that is open now. */
static bool watched_here(const world *w, uint8_t n) {
    return w->watching[n] && w->watch_sent[n] == w->connection;
}

static size_t open_watches(const world *w) {
    size_t count = 0;
    for (size_t n = 0; n < IDS; n++) {
        count += w->watching[n] ? 1 : 0;
    }
    return count;
}

static size_t kept_watches(const world *w) {
    size_t count = w->others;
    for (size_t n = 0; n < IDS; n++) {
        count += w->served[n] ? 1 : 0;
    }
    return count;
}

/* The connection is over: no WATCH counts as sent on it, and the holder side keeps nothing
 * (rule 4). */
static void link_ended(world *w) {
    w->in_len = 0;
    memset(w->watch_sent, 0, sizeof w->watch_sent);
    memset(w->served, 0, sizeof w->served);
    w->others = 0;
    w->ready = false;
}

static bool holds_values(const world *w) {
    return (rf_capabilities(w->peer) & RF_CAP_VALUES) != 0;
}

/* Whether a STOP can go out now: on a connection that can be used, to a side that accepts it
 * (rule 17). */
static bool takes_stops(const world *w) {
    return w->ready && (rf_capabilities(w->peer) & RF_CAP_STOP) != 0;
}

/* Whether a STOP for `n` must give RF_EV_STOP: the id was taken and has no end (rule 18). */
static bool can_be_stopped(const world *w, uint8_t n) {
    return n < IDS && w->known[n] && !w->ended[n] && !w->stopped[n] && !w->arriving[n];
}

static void check_event(world *w, const rf_event *e) {
    uint8_t n = e->id.bytes[0];
    switch (e->kind) {
    case RF_EV_WATCH_SEND:
        /* Rule 4: each open watch once on a connection. Rule 3: only to a holder. */
        REQUIRE(n < IDS && same_id(&e->id, n) && w->watching[n]);
        REQUIRE(w->watch_sent[n] != w->connection && w->watch_asked[n] != w->connection);
        REQUIRE(holds_values(w));
        w->watch_asked[n] = w->connection;
        break;
    case RF_EV_VALUE:
        /* Only for a watch whose WATCH went out on this connection, and not after its end
         * (rules 13 and 14). */
        REQUIRE(n < IDS && same_id(&e->id, n) && watched_here(w, n));
        REQUIRE(e->flags == 0 || (e->flags == RF_VALUE_NONE && e->body.len == 0));
        /* Rule 9: the first one whatever its version, then only a higher one. */
        REQUIRE(!w->seen[n] || e->number > w->version[n]);
        REQUIRE(!w->clean || e->body.len == 0 || e->body.ptr[0] == (uint8_t)e->number);
        w->seen[n] = true;
        w->version[n] = e->number;
        w->values++;
        break;
    case RF_EV_WATCH_ENDED:
        REQUIRE(n < IDS && same_id(&e->id, n) && watched_here(w, n));
        w->watching[n] = false;
        w->ends++;
        break;
    case RF_EV_READY:
        w->ready = true;
        break;
    case RF_EV_WATCH:
        REQUIRE(w->holder && w->ready && e->key.len > 0);
        if (n < IDS && same_id(&e->id, n)) {
            /* A watched id never comes twice: the second WATCH is a protocol error. */
            REQUIRE(!w->served[n]);
            REQUIRE(!w->clean || w->asked[n] > 0);
            w->asked[n] -= w->clean ? 1 : 0;
            w->served[n] = true;
            w->answered[n] = false;
        } else {
            w->others++;
        }
        REQUIRE(kept_watches(w) <= WATCHES);
        w->watch_events++;
        break;
    case RF_EV_UNWATCH:
        REQUIRE(w->holder);
        if (n < IDS && same_id(&e->id, n)) {
            REQUIRE(w->served[n]);
            w->served[n] = false;
        } else {
            REQUIRE(w->others > 0);
            w->others--;
        }
        break;
    case RF_EV_REPLY:
        REQUIRE(n < IDS && w->open[n] && e->number == w->replies[n]);
        REQUIRE(w->now < w->deadline[n]); /* nothing arrives after the deadline */
        /* The frames that frame_from makes say their number in the first body byte. */
        REQUIRE(!w->clean || e->body.len == 0 || e->body.ptr[0] == (uint8_t)e->number);
        w->replies[n]++;
        break;
    case RF_EV_OUTCOME:
        REQUIRE(n < IDS && w->open[n] && e->number == w->replies[n]);
        w->open[n] = false;
        break;
    case RF_EV_RESEND:
        REQUIRE(n < IDS && w->open[n]);
        break;
    case RF_EV_REQUEST:
        /* A remembered id never runs again. Ids outside our range are not tracked. */
        if (n < IDS) {
            REQUIRE(!w->known[n]);
            w->known[n] = true;
            w->marked[n] = (e->flags & RF_REQUEST_REPEAT) != 0;
            w->brought[n] = w->connection;
            w->ended[n] = false;
            w->stopped[n] = false;
        }
        REQUIRE(e->deadline > w->now);
        break;
    case RF_EV_REPEAT:
        /* Rule 18: nothing is sent again for a stopped id, so the core does not ask. */
        REQUIRE(n >= IDS || (w->known[n] && !w->stopped[n]));
        break;
    case RF_EV_FORGOT:
        if (n < IDS) {
            /* Rule 7: never while the handler runs, stopped or not. */
            REQUIRE(w->known[n] && w->ended[n]);
            w->known[n] = false;
        }
        break;
    case RF_EV_STOP:
        /* Once, and only for an id that was taken and has no end. */
        REQUIRE(n >= IDS || can_be_stopped(w, n));
        if (n < IDS) {
            w->stopped[n] = true;
        }
        w->stops++;
        break;
    case RF_EV_BODY_START:
        REQUIRE(w->bodies && w->ready && e->key.len > 0 && e->number < e->total);
        REQUIRE(e->deadline > w->now || (n < IDS && w->arriving[n]));
        if (n < IDS) {
            if (!w->arriving[n]) {
                /* A new body: a remembered id never starts one. */
                REQUIRE(!w->known[n] && e->number == 0);
                w->known[n] = true;
                w->arriving[n] = true;
                w->marked[n] = (e->flags & RF_REQUEST_REPEAT) != 0;
                w->brought[n] = w->connection;
                w->ended[n] = false;
                w->stopped[n] = false;
            } else {
                /* It goes on, or another body starts from 0. */
                REQUIRE(e->number == 0 || (e->number == w->have[n] && e->total == w->total[n]));
            }
            w->have[n] = e->number;
            w->total[n] = e->total;
        }
        break;
    case RF_EV_BODY_DATA:
        REQUIRE(w->bodies && w->ready && e->body.len > 0);
        if (n < IDS) {
            REQUIRE(w->arriving[n] && e->number == w->have[n] && e->total == w->total[n]);
            w->have[n] += e->body.len;
            REQUIRE(w->have[n] <= w->total[n]);
            REQUIRE((e->flags == RF_BODY_LAST) == (w->have[n] == w->total[n]));
            w->arriving[n] = w->have[n] < w->total[n];
        }
        break;
    case RF_EV_BODY_DROPPED:
        REQUIRE(w->bodies);
        if (n < IDS) {
            REQUIRE(w->arriving[n]);
            w->arriving[n] = false;
            w->ended[n] = true;
            w->stopped[n] = true;
        }
        break;
    case RF_EV_BODY_ACK:
        REQUIRE(w->bodies && n < IDS && w->open[n] && w->chunked[n] > 0);
        REQUIRE(e->total == w->chunked[n] && e->number <= e->total && w->now < w->deadline[n]);
        if (w->chunk_on[n] != w->connection) {
            w->chunk_on[n] = w->connection;
            w->next[n] = e->number; /* rule C3 */
        } else {
            REQUIRE(e->number >= w->acked[n] && e->number <= w->next[n]);
        }
        w->acked[n] = e->number;
        break;
    default:
        break;
    }
}

static void read_input(world *w) {
    for (;;) {
        /* A copy of exactly the waiting bytes, so the sanitizer sees a read past them. */
        uint8_t *in = malloc(w->in_len == 0 ? 1 : w->in_len);
        REQUIRE(in != NULL);
        memcpy(in, w->in, w->in_len);
        size_t used = 0;
        rf_event event;
        if (w->in_len > 0) {
            w->fed_at = w->now;
        }
        rf_status status = rf_input(w->peer, in, w->in_len, w->now, &used, &event);
        REQUIRE(used <= w->in_len);
        REQUIRE(status == RF_OK || used == 0);
        if (event.kind == RF_EV_REQUEST) {
            REQUIRE(event.key.ptr >= in && event.body.ptr + event.body.len <= in + used);
        }
        if (event.kind == RF_EV_WATCH) {
            REQUIRE(event.key.ptr >= in && event.key.ptr + event.key.len <= in + used);
        }
        if (event.kind == RF_EV_BODY_START) {
            REQUIRE(event.key.ptr >= in && event.key.ptr + event.key.len <= in + used);
        }
        if (event.kind == RF_EV_REPLY || event.kind == RF_EV_VALUE ||
            event.kind == RF_EV_BODY_DATA) {
            REQUIRE(event.body.ptr >= in && event.body.ptr + event.body.len <= in + used);
        }
        check_event(w, &event);
        free(in);
        memmove(w->in, w->in + used, w->in_len - used);
        w->in_len -= used;
        if (status != RF_OK) {
            if (status != RF_NEED_MORE && status != RF_WOULD_BLOCK) {
                /* A well-formed stream is never a protocol error, apart from a late CLOCK. */
                REQUIRE(!w->clean || status == RF_ERR_STATE || status == RF_ERR_HANDSHAKE ||
                        status == RF_ERR_SILENT);
                link_ended(w);
            }
            return;
        }
    }
}

/* Adds all of `bytes`, or nothing. */
static bool put(world *w, const uint8_t *bytes, size_t len) {
    if (len > BUFFER - w->in_len) {
        return false;
    }
    if (len > 0) {
        memcpy(w->in + w->in_len, bytes, len);
        w->in_len += len;
    }
    return true;
}

/* Checks what the core wants sent: after the preface, only the CLOCK, PINGs, busy ends and
 * refusals of a watch. A busy end answers an unmarked request (rule 11). A refusal answers a
 * WATCH that gave no event (rule 13). */
static void check_output(world *w, size_t cap) {
    size_t room = sizeof w->sent - w->sent_len;
    w->sent_len += rf_output(w->peer, w->sent + w->sent_len, cap < room ? cap : room);
    for (;;) {
        size_t size = w->preface_sent ? RF_HEADER_SIZE : RF_PREFACE_SIZE;
        if (w->sent_len < size) {
            return;
        }
        if (!w->preface_sent) {
            uint16_t capabilities = 0;
            REQUIRE(rf_preface_decode(w->sent, size, &capabilities) == RF_OK);
            REQUIRE(((capabilities & RF_CAP_VALUES) != 0) == w->holder);
            REQUIRE((capabilities & RF_CAP_STOP) != 0);
            REQUIRE(((capabilities & RF_CAP_CHUNKS) != 0) == w->bodies);
            w->preface_sent = true;
        } else {
            rf_header header;
            REQUIRE(rf_header_decode(w->sent, size, 0, &header) == RF_OK);
            REQUIRE(header.kind != RF_PING || w->link_check);
            uint8_t n = header.id.bytes[0];
            if (header.kind == RF_VALUE) {
                REQUIRE(w->holder && header.flags == RF_VALUE_REFUSED);
                if (n < IDS) {
                    w->refused[n]++;
                }
                if (w->clean && n < IDS) {
                    REQUIRE(w->asked[n] > 0);
                    w->asked[n]--;
                }
            } else if (header.kind == RF_STOP) {
                /* Rule 17: one STOP for each, on a connection that can be used. */
                REQUIRE(n < IDS && w->stopping[n] && takes_stops(w));
                w->stopping[n] = false;
            } else if (header.kind == RF_ACK) {
                REQUIRE(w->bodies && header.flags == 0 && header.body_len == 0);
            } else if (header.kind != RF_CLOCK && header.kind != RF_PING) {
                REQUIRE(header.kind == RF_END && header.flags == RF_END_BUSY);
                if (w->clean && n < IDS) {
                    REQUIRE(w->unmarked[n] > 0);
                    w->unmarked[n]--;
                }
            }
        }
        memmove(w->sent, w->sent + size, w->sent_len - size);
        w->sent_len -= size;
    }
}

static void frame_from(world *w, source *s) {
    uint8_t body[16] = {0};
    rf_frame frame = {0};
    static const uint8_t kinds[] = {RF_REQUEST, RF_REPLY, RF_END,     RF_CLOCK, RF_PING,
                                    RF_WATCH,   RF_VALUE, RF_UNWATCH, RF_STOP,
                                    RF_DATA,    RF_ACK};
    frame.kind = kinds[take(s) % sizeof kinds];
    frame.flags = (uint8_t)(take(s) % 4);
    frame.id = id_of((uint8_t)(take(s) % IDS));
    frame.argument = take(s) % 2 ? take(s) % 4 : w->now + take(s);
    if (frame.kind == RF_REQUEST) {
        frame.flags &= RF_REQUEST_REPEAT | RF_REQUEST_CHUNKED;
        frame.key = (rf_bytes){.ptr = (const uint8_t *)"k", .len = 1};
    } else if (frame.kind == RF_REPLY) {
        frame.flags &= RF_REPLY_ERROR;
    }
    if (frame.kind == RF_WATCH) {
        frame.key = (rf_bytes){.ptr = (const uint8_t *)"k", .len = 1};
    }
    if (frame.kind == RF_WATCH || frame.kind == RF_UNWATCH || frame.kind == RF_STOP) {
        frame.flags = 0;
        frame.argument = 0;
    }
    if (frame.kind == RF_VALUE && frame.flags == 3) {
        frame.flags = RF_VALUE_REFUSED;
    }
    if (frame.kind == RF_REQUEST || frame.kind == RF_REPLY ||
        (frame.kind == RF_VALUE && frame.flags == 0)) {
        body[0] = (uint8_t)frame.argument;
        frame.body = (rf_bytes){.ptr = body, .len = take(s) % sizeof body};
    } else if (frame.flags != 0 && frame.kind != RF_VALUE) {
        frame.argument = 0;
    } else if (frame.flags == RF_VALUE_REFUSED) {
        frame.argument = 0;
    }
    if (frame.kind == RF_CLOCK || frame.kind == RF_PING) {
        frame.flags = 0;
        frame.id = id_of(0);
    }
    if (frame.kind == RF_PING) {
        frame.argument = 1 + frame.argument % 16;
    }
    if (frame.kind == RF_REQUEST && (frame.flags & RF_REQUEST_CHUNKED) != 0) {
        memset(body, 0, sizeof body);
        body[0] = (uint8_t)(take(s) % 24);  /* the length, 0 included */
        body[8] = (uint8_t)(take(s) % 2);   /* the tag */
        frame.body = (rf_bytes){.ptr = body, .len = sizeof body};
    }
    if (frame.kind == RF_DATA || frame.kind == RF_ACK) {
        frame.flags = take(s) % 8 == 0 ? RF_BODY_REPLY : 0;
        frame.argument = take(s) % 24;
        frame.body = (rf_bytes){0};
        if (frame.kind == RF_DATA) {
            frame.body = (rf_bytes){.ptr = body, .len = 1 + take(s) % sizeof body};
        }
    }
    if (frame.kind == RF_END && take(s) % 8 == 0) {
        frame.flags = RF_END_TOO_LARGE;
        frame.argument = 0;
    }
    uint8_t out[128];
    size_t written = 0;
    if (rf_frame_encode(&frame, 64, out, sizeof out, &written) != RF_OK) {
        return;
    }
    if (!w->greeted || frame.kind == RF_CLOCK || (frame.kind == RF_PING && !w->linked)) {
        w->clean = false;
    }
    /* Chunks that no peer sent can be a protocol error. */
    if (frame.kind == RF_DATA || frame.kind == RF_ACK ||
        (frame.kind == RF_REQUEST && (frame.flags & RF_REQUEST_CHUNKED) != 0) ||
        (frame.kind == RF_END && frame.flags == RF_END_TOO_LARGE)) {
        w->clean = false;
    }
    uint8_t watch = frame.id.bytes[0];
    /* A WATCH or an UNWATCH to a side that holds no values is a protocol error. So is a WATCH
     * with an id that is watched, or can be when the core reads this frame. */
    if ((frame.kind == RF_WATCH || frame.kind == RF_UNWATCH) && !w->holder) {
        w->clean = false;
    }
    if (frame.kind == RF_WATCH && (w->served[watch] || w->asked[watch] > 0)) {
        w->clean = false;
    }
    /* In two pieces: the first can end inside the header, the key or the body. */
    size_t first = take(s) % (written + 1);
    if (first > BUFFER - w->in_len || written > BUFFER - w->in_len) {
        return;
    }
    /* A VALUE that the core reads now, with nothing before it: what must come of it. */
    bool lone = frame.kind == RF_VALUE && w->clean && w->in_len == 0;
    bool answers = lone && watched_here(w, watch);
    bool ends = answers && frame.flags == RF_VALUE_REFUSED;
    /* Rule 9: the first VALUE after a WATCH whatever its version, then only a higher one. */
    bool taken = answers && !ends && (!w->seen[watch] || frame.argument > w->version[watch]);
    size_t values = w->values;
    size_t ended = w->ends;
    /* A WATCH that the core reads now, with room for it: rule 5 needs its event. */
    bool asks = frame.kind == RF_WATCH && w->clean && w->ready && w->in_len == 0;
    bool room = kept_watches(w) < WATCHES;
    size_t watch_events = w->watch_events;
    size_t refused = w->refused[watch];
    /* A STOP that the core reads now: rule 18 says whether it gives an event. */
    bool stops = frame.kind == RF_STOP && w->clean && w->ready && w->in_len == 0;
    bool stoppable = can_be_stopped(w, watch);
    size_t stop_events = w->stops;
    if (frame.kind == RF_REQUEST && (frame.flags & RF_REQUEST_REPEAT) == 0) {
        w->unmarked[frame.id.bytes[0]]++;
    }
    if (frame.kind == RF_WATCH && w->clean) {
        w->asked[watch]++;
    }
    REQUIRE(put(w, out, first));
    read_input(w);
    REQUIRE(put(w, out + first, written - first) || !w->clean);
    if (lone) {
        read_input(w);
        REQUIRE(w->in_len == 0);
        REQUIRE(w->values - values == (taken ? 1u : 0u));
        REQUIRE(w->ends - ended == (ends ? 1u : 0u)); /* rule 13 */
    }
    if (stops) {
        read_input(w);
        REQUIRE(w->in_len == 0);
        REQUIRE(w->stops - stop_events == (stoppable ? 1u : 0u));
        REQUIRE(!stoppable || w->stopped[watch]);
    }
    if (asks) {
        read_input(w);
        /* With room the watch is kept and the caller is told. Without room it is refused: the
         * frame is consumed with no event, or waits for room in the output. */
        REQUIRE(w->watch_events - watch_events == (room ? 1u : 0u));
        REQUIRE(room ? w->served[watch] && w->in_len == 0 : !w->served[watch]);
        if (!room && w->in_len == 0 && w->ready) {
            /* Rule 13: a watch that is not kept is ended, with one VALUE marked refused. */
            check_output(w, sizeof w->sent);
            REQUIRE(w->refused[watch] - refused == 1);
        }
    }
}

static void connect(world *w) {
    w->connection++;
    link_ended(w);
    w->greeted = false;
    w->clean = true;
    w->sent_len = 0;
    w->preface_sent = false;
    w->linked = false;
    memset(w->unmarked, 0, sizeof w->unmarked);
    memset(w->asked, 0, sizeof w->asked);
}

static void poll_all(world *w) {
    rf_event event;
    do {
        rf_poll(w->peer, w->now, &event);
        check_event(w, &event);
        if (event.kind == RF_EV_CLOSE && event.status == RF_ERR_SILENT) {
            /* Never within the silence time of the last byte. */
            REQUIRE(w->link_check && w->now - w->fed_at > SILENT_MS);
        }
        if (event.kind == RF_EV_CLOSE) {
            link_ended(w);
        }
    } while (event.kind != RF_EV_NONE);
}

/* A header that the core wrote goes on the wire now: nothing of the core may wait before it. */
static void expect_header(world *w, const uint8_t *header, uint8_t kind, uint8_t n,
                          rf_header *read) {
    if (!w->bodies) { /* with bodies, rf_output can make an ACK now: it goes after the header */
        uint8_t byte;
        REQUIRE(rf_output(w->peer, &byte, 1) == 0);
    }
    REQUIRE(rf_header_decode(header, RF_HEADER_SIZE, 64, read) == RF_OK);
    REQUIRE(read->kind == kind && same_id(&read->id, n));
}

static bool untouched(const uint8_t *header) {
    for (size_t i = 0; i < RF_HEADER_SIZE; i++) {
        if (header[i] != 0xAA) {
            return false;
        }
    }
    return true;
}

static void call_watch(world *w, source *s, uint8_t n) {
    static const uint8_t not_utf8[] = {0xFF};
    uint8_t pick = (uint8_t)(take(s) % 8);
    rf_bytes key = {.ptr = (const uint8_t *)"k", .len = 1};
    if (pick == 0) {
        key = (rf_bytes){.ptr = NULL, .len = 0};
    } else if (pick == 1) {
        key = (rf_bytes){.ptr = not_utf8, .len = 1};
    }
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    bool known = w->watching[n];
    bool room = known || open_watches(w) < WATCHES;
    rf_status status = rf_watch(w->peer, id_of(n), key, header);
    rf_header read;
    switch (status) {
    case RF_OK:
        /* Rule 3: only to a holder. Rule 4: once on a connection. */
        REQUIRE(pick > 1 && room && holds_values(w) && !watched_here(w, n));
        expect_header(w, header, RF_WATCH, n, &read);
        REQUIRE(read.key_len == 1 && read.body_len == 0 && read.argument == 0);
        w->watching[n] = true;
        w->watch_sent[n] = w->connection;
        w->seen[n] = false;
        break;
    case RF_OFFLINE:
        REQUIRE(pick > 1 && room && !watched_here(w, n) && untouched(header));
        if (!known) {
            w->watching[n] = true;
            w->watch_sent[n] = 0;
            w->watch_asked[n] = 0;
        }
        break;
    case RF_ERR_STATE:
        REQUIRE(watched_here(w, n) && untouched(header));
        break;
    case RF_ERR_FULL:
        REQUIRE(!room && untouched(header));
        break;
    case RF_ERR_KEY:
        REQUIRE(pick <= 1 && untouched(header));
        break;
    default:
        REQUIRE(status == RF_WOULD_BLOCK && holds_values(w) && untouched(header));
        break;
    }
}

static void call_value(world *w, source *s, uint8_t n) {
    uint64_t version = take(s) % 8;
    uint8_t flags = (uint8_t)(take(s) % 4);
    size_t body_len = take(s) % 2 ? 0 : take(s) % 80;
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    rf_status status = rf_value(w->peer, id_of(n), version, body_len, flags, header);
    rf_header read;
    switch (status) {
    case RF_OK:
        REQUIRE(w->holder && w->served[n] && flags <= RF_VALUE_NONE);
        /* Rule 8: after the first VALUE of a watch, only a higher version. */
        REQUIRE(!w->answered[n] || version > w->sent_version[n]);
        expect_header(w, header, RF_VALUE, n, &read);
        REQUIRE(read.flags == flags && read.argument == version && read.body_len == body_len);
        w->answered[n] = true;
        w->sent_version[n] = version;
        break;
    case RF_ERR_STATE:
        REQUIRE(w->served[n] && w->answered[n] && version <= w->sent_version[n]);
        break;
    case RF_ERR_UNKNOWN_ID:
        /* Rule 4: nothing is kept of a watch after its connection, its UNWATCH or a refusal. */
        REQUIRE(!w->served[n]);
        break;
    case RF_ERR_FLAGS:
        REQUIRE(flags > RF_VALUE_NONE);
        break;
    case RF_ERR_BODY:
        REQUIRE(flags == RF_VALUE_NONE && body_len > 0);
        break;
    case RF_ERR_LENGTH:
        REQUIRE(body_len > 64);
        break;
    default:
        REQUIRE(status == RF_WOULD_BLOCK && w->served[n]);
        break;
    }
    REQUIRE(status == RF_OK || untouched(header));
}

static void call_refuse(world *w, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    rf_status status = rf_watch_refuse(w->peer, id_of(n), header);
    rf_header read;
    switch (status) {
    case RF_OK:
        REQUIRE(w->served[n]);
        expect_header(w, header, RF_VALUE, n, &read);
        REQUIRE(read.flags == RF_VALUE_REFUSED && read.argument == 0 && read.body_len == 0);
        w->served[n] = false;
        break;
    case RF_WOULD_BLOCK:
        REQUIRE(w->served[n] && untouched(header));
        break;
    default:
        REQUIRE(status == RF_ERR_UNKNOWN_ID && !w->served[n] && untouched(header));
        break;
    }
}

static void call_unwatch(world *w, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    rf_status status = rf_unwatch(w->peer, id_of(n), header);
    rf_header read;
    switch (status) {
    case RF_OK:
        /* Rule 14: an UNWATCH only when the WATCH was sent on this connection. */
        REQUIRE(watched_here(w, n));
        expect_header(w, header, RF_UNWATCH, n, &read);
        w->watching[n] = false;
        break;
    case RF_OFFLINE:
        REQUIRE(w->watching[n] && !watched_here(w, n) && untouched(header));
        w->watching[n] = false;
        break;
    case RF_WOULD_BLOCK:
        REQUIRE(watched_here(w, n) && untouched(header));
        break;
    default:
        REQUIRE(status == RF_ERR_UNKNOWN_ID && !w->watching[n] && untouched(header));
        break;
    }
}

/* Rule 17: a STOP only on a connection that can be used, to a side that accepts it. With or
 * without one the wait is over. */
static void call_stop(world *w, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    rf_status status = rf_stop(w->peer, id_of(n), header);
    rf_header read;
    switch (status) {
    case RF_OK:
        REQUIRE(w->open[n] && takes_stops(w));
        expect_header(w, header, RF_STOP, n, &read);
        REQUIRE(read.flags == 0 && read.argument == 0 && read.key_len == 0 && read.body_len == 0);
        w->open[n] = false;
        break;
    case RF_OFFLINE:
        REQUIRE(w->open[n] && !takes_stops(w) && untouched(header));
        w->open[n] = false;
        w->stopping[n] = !w->ready;
        break;
    case RF_WOULD_BLOCK:
        REQUIRE(w->open[n] && takes_stops(w) && untouched(header));
        break;
    default:
        REQUIRE(status == RF_ERR_UNKNOWN_ID && !w->open[n] && untouched(header));
        break;
    }
}

static void call_reply(world *w, source *s, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    rf_status status = rf_reply(w->peer, id_of(n), take(s) % 80, take(s) % 3, header);
    REQUIRE(w->known[n] || status == RF_ERR_UNKNOWN_ID);
    if (w->known[n] && (w->ended[n] || w->arriving[n])) {
        REQUIRE(status == RF_ERR_STATE);
    } else if (w->known[n] && w->stopped[n]) {
        /* Rule 18: no reply after the STOP. */
        REQUIRE(status == RF_DROPPED && untouched(header));
    } else {
        REQUIRE(status != RF_DROPPED);
    }
}

static void call_end(world *w, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    bool silent = w->known[n] && w->stopped[n] && !w->ended[n];
    rf_status status = rf_end(w->peer, id_of(n), header);
    REQUIRE(w->known[n] || status == RF_ERR_UNKNOWN_ID);
    /* Rule 18: no end after the STOP. The request ends all the same. */
    REQUIRE((status == RF_DROPPED) == silent);
    REQUIRE(status == RF_OK || untouched(header) || status == RF_OFFLINE);
    if (status == RF_OK || status == RF_OFFLINE || status == RF_DROPPED) {
        REQUIRE(w->known[n] && !w->ended[n]);
        w->ended[n] = true;
    }
}

static void call_again(world *w, source *s, uint8_t n, bool end) {
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    rf_status status = end ? rf_end_again(w->peer, id_of(n), header)
                           : rf_reply_again(w->peer, id_of(n), take(s) % 4, take(s) % 80,
                                            take(s) % 3, header);
    /* Rule 18: nothing is sent again for a stopped id. */
    REQUIRE(status != RF_OK || (w->known[n] && !w->stopped[n] && !w->arriving[n]));
    REQUIRE(status == RF_OK || untouched(header));
}

static void call_chunked(world *w, source *s, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    uint8_t offer[RF_OFFER_SIZE];
    rf_bytes key = {.ptr = (const uint8_t *)"k", .len = 1};
    uint64_t total = take(s) % 24;
    uint64_t tag = take(s) % 2;
    uint64_t deadline = w->now + take(s) % 16;
    int repeat = take(s) % 2;
    if (rf_request_chunked(w->peer, id_of(n), key, total, tag, deadline, repeat, w->now, header,
                           offer) != RF_OK) {
        return;
    }
    REQUIRE(w->bodies && deadline > w->now && total > 0 && w->ready);
    REQUIRE(offer[0] == total && offer[8] == tag);
    w->stopping[n] = false;
    if (!w->open[n]) {
        w->open[n] = true;
        w->replies[n] = 0;
        w->deadline[n] = deadline;
        w->chunked[n] = total;
    }
    REQUIRE(w->chunked[n] == total);
}

static void call_body_next(world *w, source *s, uint8_t n) {
    uint8_t header[RF_HEADER_SIZE];
    memset(header, 0xAA, sizeof header);
    size_t cap = take(s) % 80;
    uint64_t offset = 0;
    size_t len = 0;
    rf_status status = rf_body_next(w->peer, id_of(n), cap, w->now, &offset, &len, header);
    if (status != RF_OK) {
        REQUIRE(untouched(header));
        return;
    }
    /* Rules C3 and C6: after an ACK of this connection, from it, within the window. */
    REQUIRE(w->open[n] && w->chunked[n] > 0 && w->chunk_on[n] == w->connection);
    REQUIRE(offset == w->next[n] && len > 0 && len <= cap && len <= 64);
    REQUIRE(offset + len <= w->chunked[n] && offset + len - w->acked[n] <= RF_WINDOW);
    rf_header read;
    expect_header(w, header, RF_DATA, n, &read);
    REQUIRE(read.argument == offset && read.body_len == len && read.flags == 0);
    w->next[n] += len;
}

static void call_body_taken(world *w, source *s, uint8_t n) {
    uint64_t upto = take(s) % 24;
    rf_status status = rf_body_taken(w->peer, id_of(n), upto);
    REQUIRE(status == RF_OK || status == RF_ERR_STATE || status == RF_ERR_UNKNOWN_ID);
    REQUIRE(status != RF_OK || (w->bodies && upto <= w->have[n]));
    /* A body that is not complete has its slot. */
    REQUIRE(!w->arriving[n] || status != RF_ERR_UNKNOWN_ID);
}

/* A connection with a whole handshake, to a side that takes everything: random greetings and
 * frames alone rarely come this far. */
static void join(world *w) {
    rf_connected(w->peer, w->now);
    connect(w);
    uint8_t bytes[RF_PREFACE_SIZE + RF_HEADER_SIZE];
    rf_preface_encode(RF_CAP_DROPS_REPEATS | RF_CAP_VALUES | RF_CAP_STOP | RF_CAP_CHUNKS, bytes);
    rf_header clock = {.kind = RF_CLOCK, .argument = w->now};
    REQUIRE(rf_header_encode(&clock, 0, bytes + RF_PREFACE_SIZE) == RF_OK);
    w->greeted = true;
    REQUIRE(put(w, bytes, sizeof bytes));
    check_output(w, sizeof w->sent);
    read_input(w);
    check_output(w, sizeof w->sent);
}

/* The other side goes on with a body: the next DATA of one that arrives, or an ACK of one that
 * this side sends. */
static void go_on(world *w, source *s, uint8_t n) {
    static const uint8_t bytes[16] = {0};
    rf_frame frame = {.id = id_of(n)};
    if (w->arriving[n]) {
        check_output(w, sizeof w->sent); /* the ACK that says where to go on */
        uint64_t rest = w->total[n] - w->have[n];
        size_t len = 1 + take(s) % sizeof bytes;
        frame.kind = RF_DATA;
        frame.argument = w->have[n];
        frame.body = (rf_bytes){.ptr = bytes, .len = len < rest ? len : (size_t)rest};
    } else if (w->open[n] && w->chunked[n] > 0) {
        frame.kind = RF_ACK;
        frame.argument = w->chunk_on[n] == w->connection ? w->next[n]
                                                          : take(s) % (w->chunked[n] + 1);
    } else {
        return;
    }
    uint8_t out[128];
    size_t written = 0;
    REQUIRE(rf_frame_encode(&frame, 64, out, sizeof out, &written) == RF_OK);
    w->clean = false;
    (void)put(w, out, written);
    read_input(w);
}

static void call(world *w, source *s) {
    uint8_t header[RF_HEADER_SIZE];
    uint8_t op = (uint8_t)(take(s) % 25);
    uint8_t n = (uint8_t)(take(s) % IDS);
    switch (op) {
    case 0:
        rf_connected(w->peer, w->now);
        connect(w);
        break;
    case 1:
        rf_disconnected(w->peer);
        connect(w);
        break;
    case 2: { /* the greeting of the other side */
        uint8_t bytes[RF_PREFACE_SIZE + RF_HEADER_SIZE];
        uint16_t offered = (uint16_t)(take(s) % 32);
        rf_preface_encode(offered, bytes);
        rf_header clock = {.kind = RF_CLOCK, .argument = w->now};
        REQUIRE(rf_header_encode(&clock, 0, bytes + RF_PREFACE_SIZE) == RF_OK);
        if (w->greeted || w->in_len > 0) {
            w->clean = false;
        }
        if (put(w, bytes, sizeof bytes)) {
            if (!w->greeted) {
                w->linked = w->link_check && (offered & RF_CAP_LINK_CHECK) != 0;
            }
            w->greeted = true;
        }
        read_input(w);
        break;
    }
    case 3:
        frame_from(w, s);
        read_input(w);
        break;
    case 4: { /* raw bytes */
        uint8_t length = (uint8_t)(take(s) % 48);
        for (uint8_t i = 0; i < length; i++) {
            uint8_t byte = take(s);
            w->clean = false;
            (void)put(w, &byte, 1);
        }
        read_input(w);
        break;
    }
    case 5:
        check_output(w, take(s) % 64);
        read_input(w);
        break;
    case 6:
        w->now += take(s) % 2 ? take(s) : (uint64_t)take(s) * 1000;
        break;
    case 7:
        poll_all(w);
        break;
    case 14: { /* time passes and the caller keeps polling: how silence is noticed */
        uint8_t times = (uint8_t)(take(s) % 40);
        for (uint8_t i = 0; i < times; i++) {
            w->now += PING_MS / 4;
            poll_all(w);
        }
        break;
    }
    case 8: {
        rf_bytes key = {.ptr = (const uint8_t *)"k", .len = 1};
        uint64_t deadline = w->now + take(s) % 4;
        int repeat = take(s) % 2;
        if (rf_request(w->peer, id_of(n), key, take(s) % 80, deadline, repeat, w->now, header) ==
            RF_OK) {
            REQUIRE(deadline > w->now);
            w->stopping[n] = false; /* its slot is free, or was taken for this one */
            if (!w->open[n]) {
                w->open[n] = true;
                w->replies[n] = 0;
                w->deadline[n] = deadline;
                w->chunked[n] = 0;
            }
            REQUIRE(w->chunked[n] == 0);
        }
        break;
    }
    case 9:
        call_reply(w, s, n);
        break;
    case 10:
        call_end(w, n);
        break;
    case 11: {
        uint8_t flag = (uint8_t)(take(s) % 8);
        rf_status status = rf_refuse(w->peer, id_of(n), flag, header);
        if (status == RF_OK || status == RF_DROPPED) {
            REQUIRE(w->known[n]);
            REQUIRE(flag != RF_END_TOO_LARGE || w->arriving[n]);
            w->arriving[n] = false;
            if (w->stopped[n]) {
                /* Rule 18: a stopped id is kept. */
                REQUIRE(status == RF_DROPPED && !w->ended[n]);
                w->ended[n] = true;
            } else {
                w->known[n] = false;
            }
        }
        /* A refusal is sent only for an unmarked copy, on the connection that brought it. */
        if (status == RF_OK) {
            REQUIRE(!w->marked[n] && w->brought[n] == w->connection && !w->stopped[n]);
        }
        break;
    }
    case 12:
        call_again(w, s, n, false);
        break;
    case 13: {
        rf_status status = rf_abandon(w->peer, id_of(n));
        REQUIRE((status == RF_OK) == w->open[n]);
        w->open[n] = false;
        break;
    }
    case 16:
        call_watch(w, s, n);
        break;
    case 17:
        call_unwatch(w, n);
        break;
    case 18:
        call_value(w, s, n);
        break;
    case 19:
        call_refuse(w, n);
        break;
    case 20:
        call_chunked(w, s, n);
        break;
    case 21:
        call_body_next(w, s, n);
        break;
    case 22:
        call_body_taken(w, s, n);
        break;
    case 23:
        join(w);
        break;
    case 24:
        go_on(w, s, n);
        break;
    default: /* 15 */
        if (take(s) % 2 != 0) {
            call_stop(w, n);
        } else {
            call_again(w, s, n, true);
            (void)rf_next_time(w->peer);
        }
        break;
    }
}

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
    rf_config config;
    rf_config_default(&config);
    /* Small tables and buffers, so the full cases are reached often. */
    config.max_length = 64;
    /* The first byte chooses a peer with or without the link check, one that holds values or
     * not, and one that takes chunks or not. */
    source s = {.data = data, .len = size};
    uint8_t choice = take(&s);
    bool link_check = choice % 2 != 0;
    bool holder = (choice & 2) == 0;
    config.ping_ms = link_check ? PING_MS : 0;
    config.silent_ms = SILENT_MS;
    config.max_out = link_check ? 72 : 40;
    config.max_requests = 2;
    config.max_ids = 2;
    config.max_watches = WATCHES;
    config.max_watched = holder ? WATCHES : 0;
    bool bodies = (choice & 4) == 0;
    config.max_bodies = bodies ? 1 : 0;
    config.max_deadline_ms = 200;
    config.handshake_ms = 100;
    config.keep_ms = 100;
    size_t memory_size = rf_peer_size(&config);
    void *memory = malloc(memory_size);
    REQUIRE(memory != NULL);
    /* Connections count from 1: 0 in `watch_sent` says "not sent". */
    world w = {.now = 1000,
               .link_check = link_check,
               .holder = holder,
               .bodies = bodies,
               .connection = 1};
    REQUIRE(rf_peer_init(memory, memory_size, &config, &w.peer) == RF_OK);
    while (s.len > 0) {
        call(&w, &s);
        uint32_t waiting = 0;
        for (size_t n = 0; n < IDS; n++) {
            waiting += w.stopping[n] ? 1u : 0u;
        }
        REQUIRE(rf_stops_waiting(w.peer) <= waiting);
    }
    /* At the end of time every open request has had its one outcome. */
    w.now = UINT64_MAX;
    rf_event event;
    do {
        rf_poll(w.peer, w.now, &event);
        check_event(&w, &event);
        if (event.kind == RF_EV_CLOSE) {
            link_ended(&w);
        }
    } while (event.kind != RF_EV_NONE);
    for (size_t n = 0; n < IDS; n++) {
        REQUIRE(!w.open[n]);
    }
    free(memory);
    return 0;
}
