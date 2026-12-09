#include "rulfo.h"

#include <stdalign.h>
#include <stdbool.h>
#include <string.h>

#define PREFACE_AND_CLOCK (RF_PREFACE_SIZE + RF_HEADER_SIZE)
#define PREFACE_CLOCK_PING (RF_PREFACE_SIZE + RF_HEADER_SIZE + RF_HEADER_SIZE)
#define MOST_IDS (UINT32_C(1) << 30) /* the hash table of the ids is indexed by a uint32_t */

typedef enum {
    LINK_DOWN,    /* no connection, or one that a protocol error ended */
    LINK_PREFACE, /* waiting for the other preface */
    LINK_CLOCK,   /* waiting for the other CLOCK */
    LINK_READY
} link_state;

/* A request this side sent that has no outcome yet. */
typedef struct {
    rf_id id;
    uint64_t deadline;
    uint64_t replies;  /* received so far, and the number of the next one */
    uint64_t sent_on;  /* the connection that carried the last copy */
    uint64_t asked_on; /* the connection that RF_EV_RESEND was given for */
    bool used;
    bool marked;   /* the last copy was marked as sent again */
    bool stopping; /* not open any more: its STOP waits for a connection (rule 17) */
    /* A body that goes in chunks. */
    uint64_t total; /* its length, or 0: the body went with the request */
    uint64_t tag;
    uint64_t next;        /* the offset of the next DATA */
    uint64_t acked;       /* the number of the newest ACK */
    uint64_t answered_on; /* the connection whose first ACK was read: `next` is for it */
    bool stream;          /* its body has no known length: it is never sent again */
    bool last_sent;       /* the end of that body was written */
} request;

/* A request this side took as the replier and still remembers. */
typedef struct {
    rf_id id;
    uint64_t deadline;   /* of the copy that was taken, on our clock */
    uint64_t replies;    /* sent so far, and the number of the next one */
    uint64_t brought_on; /* the connection that brought that copy */
    uint64_t repeated_on; /* the connection that RF_EV_REPEAT was given for */
    uint32_t next_free;   /* of a free slot: the next free one plus 1, or 0 */
    bool ended;
    bool marked;  /* that copy was marked as sent again */
    bool stopped; /* a STOP was read: nothing more is sent for this id (rule 18) */
    bool arriving; /* its body comes in chunks and is not complete: it has a `body` slot */
} taken;

/* A body that comes in chunks, kept next to its id until the ACK of its last byte is written.
 * It outlives a connection. */
typedef struct {
    rf_id id;
    uint64_t total;
    uint64_t tag;
    uint64_t have;        /* bytes given to the caller, from the first one */
    uint64_t taken;       /* bytes the caller stored: what an ACK says */
    uint64_t told;        /* the number of the newest ACK written */
    uint64_t on;          /* the connection that brought the newest offer */
    uint64_t answered_on; /* the connection that an ACK was written for */
    uint64_t deadline;    /* of the id */
    bool used;
    bool owes;   /* an ACK is due on `on` */
    bool stream; /* a body of unknown length: its handler runs from the offer */
    bool last;   /* ... and its last DATA came: `total` is then its length */
} body;

/* The ids kept as the replier, of one peer or of several. A slot is free, or in `table`. */
struct rf_ids {
    uint64_t connections; /* counts rf_connected of the peers of the store, the first is 1 */
    uint32_t keep_ms;
    taken *slots;    /* `capacity` of them */
    uint32_t *table; /* `mask` + 1 entries, at least twice the slots: a slot plus 1, or 0 */
    uint32_t *times; /* the slots of the ended ids, a binary heap: the earliest deadline first */
    uint32_t capacity;
    uint32_t mask;
    uint32_t free;  /* the first free slot plus 1, or 0 */
    uint32_t timed; /* entries of `times` */
    body *bodies;   /* `body_capacity` of them */
    uint32_t body_capacity;
};

/* A watch this side opened. It outlives a connection. */
typedef struct {
    rf_id id;
    uint64_t last_version; /* of the newest VALUE taken on `seen_on` */
    uint64_t sent_on;      /* the connection that carried its WATCH */
    uint64_t asked_on;     /* the connection that RF_EV_WATCH_SEND was given for */
    uint64_t seen_on;      /* the connection of the newest VALUE taken */
    bool used;
} watch;

/* A watch of the other side. It is kept for one connection (rule 4 of latest). */
typedef struct {
    rf_id id;
    uint64_t last_version; /* of the newest VALUE sent, when `answered` */
    bool used;
    bool answered; /* a VALUE was sent on this connection */
} watched;

struct rf_peer {
    rf_config config;
    request *requests; /* config.max_requests slots */
    rf_ids *ids;       /* `own`, or a store that other peers use too */
    rf_ids own;        /* of config.max_ids slots */
    watch *watches;    /* config.max_watches slots */
    watched *held;     /* config.max_watched slots, emptied when a connection starts or ends */
    uint64_t connection; /* the number of the current connection, unique in `ids` */

    /* The current connection. Everything here is reset by rf_connected. */
    link_state link;
    uint64_t connected_at;
    uint16_t capabilities; /* of the other side */
    uint64_t their_clock;  /* the argument of their CLOCK */
    uint64_t read_at;      /* our clock when we read it */
    size_t skip;           /* bytes of a dropped frame still to come */

    uint8_t *out; /* config.max_out bytes */
    size_t out_len;

    /* Link check state (zeroed by reset_link). */
    uint64_t last_now;      /* clock at last advance_count call */
    uint64_t silent_count;  /* accumulated silence in ms */
    uint64_t their_ping_ms; /* ping time from newest PING read */
    bool link_check;        /* both prefaces have RF_CAP_LINK_CHECK */
    size_t ping_end;        /* bytes of out[] up to the end of a PING not yet taken, or 0 */
    uint64_t ping_due_at;   /* clock time of the next PING */
};

static uint64_t add(uint64_t a, uint64_t b) { return a > UINT64_MAX - b ? UINT64_MAX : a + b; }

static uint64_t since(uint64_t now, uint64_t then) { return now > then ? now - then : 0; }

/* The entries of the hash table: a power of two, at least twice `capacity`. 0 without ids. */
static uint64_t table_entries(uint32_t capacity) {
    if (capacity == 0) {
        return 0;
    }
    uint64_t entries = 2;
    while (entries < 2 * (uint64_t)capacity) {
        entries *= 2;
    }
    return entries;
}

void rf_config_default(rf_config *config) {
    *config = (rf_config){.max_length = RF_DEFAULT_MAX_LENGTH,
                          .max_out = 1024,
                          .handshake_ms = 5000,
                          .keep_ms = 60000,
                          .max_requests = 64,
                          .max_ids = 4096,
                          .max_deadline_ms = 3600000,
                          .ping_ms = 0,
                          .silent_ms = 30000,
                          .max_watches = 64,
                          .max_watched = 64};
}

/* `size` as a size_t, or 0 when it does not fit. */
static size_t fits(uint64_t size) {
#if SIZE_MAX <= UINT32_MAX
    if (size > SIZE_MAX) {
        return 0;
    }
#endif
    return (size_t)size;
}

size_t rf_peer_size(const rf_config *config) {
    /* A keep time below the handshake limit lets a request run twice (docs/operations.md). */
    size_t min_out = config->ping_ms > 0 ? PREFACE_CLOCK_PING : PREFACE_AND_CLOCK;
    if (config->max_out < min_out || config->handshake_ms == 0 ||
        config->keep_ms < config->handshake_ms) {
        return 0;
    }
    if (config->ping_ms > 0 && config->silent_ms == 0) {
        return 0;
    }
    if (config->max_ids > MOST_IDS) {
        return 0;
    }
    uint64_t size = sizeof(struct rf_peer);
    size += (uint64_t)config->max_requests * sizeof(request);
    size += (uint64_t)config->max_ids * sizeof(taken);
    size += (uint64_t)config->max_watches * sizeof(watch);
    size += (uint64_t)config->max_watched * sizeof(watched);
    size += (uint64_t)config->max_bodies * sizeof(body);
    size += (table_entries(config->max_ids) + config->max_ids) * sizeof(uint32_t);
    size += config->max_out;
    return fits(size);
}

/* Empties a store whose four arrays are in place. */
static void empty_ids(rf_ids *ids, const rf_config *config, taken *slots, body *bodies,
                      uint32_t *table) {
    uint32_t entries = (uint32_t)table_entries(config->max_ids);
    *ids = (rf_ids){.keep_ms = config->keep_ms,
                    .slots = slots,
                    .table = table,
                    .times = table + entries,
                    .capacity = config->max_ids,
                    .mask = entries > 0 ? entries - 1 : 0,
                    .free = config->max_ids > 0 ? 1 : 0,
                    .bodies = bodies,
                    .body_capacity = config->max_bodies};
    for (uint32_t i = 0; i < config->max_bodies; i++) {
        bodies[i] = (body){.used = false};
    }
    for (uint32_t i = 0; i < config->max_ids; i++) {
        slots[i] = (taken){.next_free = i + 1 < config->max_ids ? i + 2 : 0};
    }
    for (uint32_t i = 0; i < entries; i++) {
        table[i] = 0;
    }
}

size_t rf_ids_size(const rf_config *config) {
    if (config->max_ids > MOST_IDS || config->handshake_ms == 0 ||
        config->keep_ms < config->handshake_ms) {
        return 0;
    }
    uint64_t size = sizeof(rf_ids);
    size += (uint64_t)config->max_ids * sizeof(taken);
    size += (uint64_t)config->max_bodies * sizeof(body);
    size += (table_entries(config->max_ids) + config->max_ids) * sizeof(uint32_t);
    return fits(size);
}

static bool usable(const void *memory) {
    return memory != NULL && (uintptr_t)memory % alignof(max_align_t) == 0;
}

rf_status rf_ids_init(void *memory, size_t len, const rf_config *config, rf_ids **ids) {
    size_t size = rf_ids_size(config);
    if (size == 0) {
        return RF_ERR_CONFIG;
    }
    if (!usable(memory) || len < size) {
        return RF_ERR_MEMORY;
    }
    rf_ids *made = memory;
    taken *slots = (taken *)(void *)(made + 1);
    body *bodies = (body *)(void *)(slots + config->max_ids);
    empty_ids(made, config, slots, bodies, (uint32_t *)(void *)(bodies + config->max_bodies));
    *ids = made;
    return RF_OK;
}

rf_status rf_peer_init(void *memory, size_t len, const rf_config *config, rf_peer **peer) {
    size_t size = rf_peer_size(config);
    if (size == 0) {
        return RF_ERR_CONFIG;
    }
    if (!usable(memory) || len < size) {
        return RF_ERR_MEMORY;
    }
    rf_peer *made = memory;
    *made = (rf_peer){.config = *config, .link = LINK_DOWN};
    /* The arrays follow the struct, the widest alignment first. */
    made->requests = (request *)(void *)(made + 1);
    for (uint32_t i = 0; i < config->max_requests; i++) {
        made->requests[i] = (request){.used = false};
    }
    taken *slots = (taken *)(void *)(made->requests + config->max_requests);
    body *bodies = (body *)(void *)(slots + config->max_ids);
    made->watches = (watch *)(void *)(bodies + config->max_bodies);
    for (uint32_t i = 0; i < config->max_watches; i++) {
        made->watches[i] = (watch){.used = false};
    }
    made->held = (watched *)(void *)(made->watches + config->max_watches);
    for (uint32_t i = 0; i < config->max_watched; i++) {
        made->held[i] = (watched){.used = false};
    }
    uint32_t *table = (uint32_t *)(void *)(made->held + config->max_watched);
    empty_ids(&made->own, config, slots, bodies, table);
    made->ids = &made->own;
    made->out = (uint8_t *)(table + table_entries(config->max_ids) + config->max_ids);
    *peer = made;
    return RF_OK;
}

rf_status rf_peer_init_shared(void *memory, size_t len, const rf_config *config, rf_ids *ids,
                              rf_peer **peer) {
    if (ids == NULL) {
        return RF_ERR_MEMORY;
    }
    if (config->max_ids != 0 || config->max_bodies != 0 || config->keep_ms != ids->keep_ms) {
        return RF_ERR_CONFIG;
    }
    rf_status status = rf_peer_init(memory, len, config, peer);
    if (status == RF_OK) {
        (*peer)->ids = ids;
    }
    return status;
}

static void reset_link(rf_peer *peer, link_state link) {
    peer->link = link;
    peer->connected_at = 0;
    peer->capabilities = 0;
    peer->their_clock = 0;
    peer->read_at = 0;
    peer->skip = 0;
    peer->out_len = 0;
    peer->last_now = 0;
    peer->silent_count = 0;
    peer->their_ping_ms = 0;
    peer->link_check = false;
    peer->ping_end = 0;
    peer->ping_due_at = 0;
    for (uint32_t i = 0; i < peer->config.max_watched; i++) {
        peer->held[i].used = false;
    }
}

void rf_connected(rf_peer *peer, uint64_t now) {
    reset_link(peer, LINK_PREFACE);
    peer->connection = ++peer->ids->connections;
    peer->connected_at = now;
    /* This core always drops repeated ids and accepts STOP. Announce link check when ping_ms is
     * set. */
    uint16_t caps = RF_CAP_DROPS_REPEATS | RF_CAP_STOP;
    if (peer->config.ping_ms > 0) {
        caps |= RF_CAP_LINK_CHECK;
    }
    if (peer->config.max_watched > 0) {
        caps |= RF_CAP_VALUES;
    }
    if (peer->ids->body_capacity > 0) {
        caps |= RF_CAP_CHUNKS | RF_CAP_STREAMS;
    }
    rf_preface_encode(caps, peer->out);
    peer->out_len = RF_PREFACE_SIZE;
}

void rf_disconnected(rf_peer *peer) { reset_link(peer, LINK_DOWN); }

/* Queues a frame without key or body. False when there is no room for it. */
static bool queue(rf_peer *peer, const rf_header *header) {
    if (peer->config.max_out - peer->out_len < RF_HEADER_SIZE) {
        return false;
    }
    if (rf_header_encode(header, peer->config.max_length, peer->out + peer->out_len) != RF_OK) {
        return false;
    }
    peer->out_len += RF_HEADER_SIZE;
    return true;
}

/* Queues the ACKs that are due on this connection. Without room, a later call goes on. */
static void queue_acks(rf_peer *peer) {
    if (peer->link != LINK_READY) {
        return;
    }
    for (uint32_t i = 0; i < peer->ids->body_capacity; i++) {
        body *b = &peer->ids->bodies[i];
        if (!b->used || !b->owes || b->on != peer->connection) {
            continue;
        }
        /* The first ACK of a connection says where to go on: it waits until the caller stored
         * every byte it was given. */
        if (b->answered_on != peer->connection && b->taken != b->have) {
            continue;
        }
        /* The whole body of unknown length was taken: the ACK says so. */
        bool done = b->stream && b->last && b->taken == b->have;
        rf_header frame = {
            .kind = RF_ACK, .flags = done ? RF_ACK_DONE : 0, .id = b->id, .argument = b->taken};
        if (!queue(peer, &frame)) {
            return;
        }
        b->told = b->taken;
        b->answered_on = peer->connection;
        b->owes = false;
        if (b->taken == b->total) {
            b->used = false; /* a later offer of the id gets its ACK from the id */
        }
    }
}

size_t rf_output(rf_peer *peer, uint8_t *out, size_t cap) {
    queue_acks(peer);
    size_t n = peer->out_len < cap ? peer->out_len : cap;
    if (n > 0) {
        memcpy(out, peer->out, n);
        memmove(peer->out, peer->out + n, peer->out_len - n);
        peer->out_len -= n;
        peer->ping_end = n >= peer->ping_end ? 0 : peer->ping_end - n;
    }
    return n;
}

static rf_status close_link(rf_peer *peer, rf_status status, rf_event *event) {
    reset_link(peer, LINK_DOWN);
    event->kind = RF_EV_CLOSE;
    event->status = status;
    return status;
}

static bool handshake_is_late(const rf_peer *peer, uint64_t now) {
    return (peer->link == LINK_PREFACE || peer->link == LINK_CLOCK) &&
           since(now, peer->connected_at) > peer->config.handshake_ms;
}

static request *find_request(rf_peer *peer, const rf_id *id) {
    for (uint32_t i = 0; i < peer->config.max_requests; i++) {
        request *r = &peer->requests[i];
        if (r->used && memcmp(r->id.bytes, id->bytes, sizeof id->bytes) == 0) {
            return r;
        }
    }
    return NULL;
}

/* The open request `id`: not one that only waits to send its STOP. */
static request *find_open(rf_peer *peer, const rf_id *id) {
    request *r = find_request(peer, id);
    return r != NULL && !r->stopping ? r : NULL;
}

/* A free slot, or else the waiting STOP with the nearest deadline: it promises nothing. */
static request *free_request(rf_peer *peer) {
    request *waiting = NULL;
    for (uint32_t i = 0; i < peer->config.max_requests; i++) {
        request *r = &peer->requests[i];
        if (!r->used) {
            return r;
        }
        if (r->stopping && (waiting == NULL || r->deadline < waiting->deadline)) {
            waiting = r;
        }
    }
    return waiting;
}

static bool drops_repeats(const rf_peer *peer) {
    return (peer->capabilities & RF_CAP_DROPS_REPEATS) != 0;
}

static void store_u64(uint8_t *out, uint64_t value) {
    for (size_t i = 0; i < 8; i++) {
        out[i] = (uint8_t)(value >> (8 * i));
    }
}

static uint64_t load_u64(const uint8_t *in) {
    uint64_t value = 0;
    for (size_t i = 8; i > 0; i--) {
        value = (value << 8) | in[i - 1];
    }
    return value;
}

/* Whether frames of chunks go both ways on this connection. */
static bool takes_chunks(const rf_peer *peer) {
    return peer->ids->body_capacity > 0 && (peer->capabilities & RF_CAP_CHUNKS) != 0;
}

/* Whether bodies of unknown length can go both ways on this connection. */
static bool takes_streams(const rf_peer *peer) {
    return takes_chunks(peer) && (peer->capabilities & RF_CAP_STREAMS) != 0;
}

/* rf_request and rf_request_chunked: `total` is 0 for a body that goes with the request. */
static rf_status send_request(rf_peer *peer, rf_id id, rf_bytes key, size_t body_len,
                              uint64_t total, uint64_t tag, uint64_t deadline, int repeat,
                              uint64_t now, uint8_t header[RF_HEADER_SIZE]) {
    if (peer->link != LINK_READY) {
        return RF_ERR_NOT_READY;
    }
    if (peer->out_len > 0) {
        return RF_WOULD_BLOCK;
    }
    if (now >= deadline) {
        return RF_ERR_EXPIRED;
    }
    request *open = find_request(peer, &id);
    if (open != NULL && (open->stopping || open->sent_on == peer->connection ||
                         open->deadline != deadline || repeat == 0 || open->total != total ||
                         open->tag != tag)) {
        return RF_ERR_STATE;
    }
    if (total != 0 && !takes_chunks(peer)) {
        return RF_ERR_STATE;
    }
    /* A body of unknown length is never sent again: nothing is kept of it for a second copy. */
    bool stream = total == RF_TOTAL_UNKNOWN;
    if (stream && (repeat != 0 || !takes_streams(peer))) {
        return RF_ERR_STATE;
    }
    if (repeat != 0 && !drops_repeats(peer)) {
        return RF_ERR_STATE;
    }
    request *slot = open != NULL ? open : free_request(peer);
    if (slot == NULL) {
        return RF_ERR_FULL;
    }
    if (rf_key_check(key) != RF_OK) {
        return RF_ERR_KEY;
    }
    uint8_t flags = repeat != 0 ? RF_REQUEST_REPEAT : 0;
    if (total != 0) {
        flags |= RF_REQUEST_CHUNKED;
    }
    rf_header frame = {.kind = RF_REQUEST,
                       .flags = flags,
                       .id = id,
                       .argument = deadline,
                       .key_len = key.len,
                       .body_len = body_len};
    rf_status status = rf_header_encode(&frame, peer->config.max_length, header);
    if (status != RF_OK) {
        return status;
    }
    if (open == NULL) {
        *slot = (request){.id = id,
                          .deadline = deadline,
                          .used = true,
                          .total = total,
                          .tag = tag,
                          .stream = stream};
    }
    slot->sent_on = peer->connection;
    slot->marked = repeat != 0;
    return RF_OK;
}

rf_status rf_request(rf_peer *peer, rf_id id, rf_bytes key, size_t body_len, uint64_t deadline,
                     int repeat, uint64_t now, uint8_t header[RF_HEADER_SIZE]) {
    return send_request(peer, id, key, body_len, 0, 0, deadline, repeat, now, header);
}

rf_status rf_request_chunked(rf_peer *peer, rf_id id, rf_bytes key, uint64_t total, uint64_t tag,
                             uint64_t deadline, int repeat, uint64_t now,
                             uint8_t header[RF_HEADER_SIZE], uint8_t offer[RF_OFFER_SIZE]) {
    if (total == 0) {
        return RF_ERR_BODY;
    }
    rf_status status = send_request(peer, id, key, RF_OFFER_SIZE, total, tag, deadline, repeat,
                                    now, header);
    if (status == RF_OK) {
        store_u64(offer, total);
        store_u64(offer + 8, tag);
    }
    return status;
}

rf_status rf_body_next(rf_peer *peer, rf_id id, size_t cap, uint64_t now, uint64_t *offset,
                       size_t *len, uint8_t header[RF_HEADER_SIZE]) {
    if (peer->link != LINK_READY) {
        return RF_ERR_NOT_READY;
    }
    request *r = find_open(peer, &id);
    if (r == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    if (r->total == 0) {
        return RF_ERR_STATE;
    }
    if (now >= r->deadline) {
        return RF_ERR_EXPIRED;
    }
    if (cap == 0) {
        return RF_ERR_SPACE;
    }
    if (r->answered_on != peer->connection || r->last_sent ||
        (!r->stream && r->next >= r->total) || r->next - r->acked >= RF_WINDOW) {
        return RF_BODY_WAIT;
    }
    if (peer->out_len > 0) {
        return RF_WOULD_BLOCK;
    }
    uint64_t most = RF_WINDOW - (r->next - r->acked);
    if (!r->stream) {
        most = most < r->total - r->next ? most : r->total - r->next;
    }
    size_t n = cap < RF_CHUNK_MAX ? cap : RF_CHUNK_MAX;
    n = n < peer->config.max_length ? n : peer->config.max_length;
    n = n < most ? n : (size_t)most;
    rf_header frame = {.kind = RF_DATA, .id = id, .argument = r->next, .body_len = n};
    /* A max_length of 0 leaves no room: the codec refuses the empty DATA. */
    rf_status status = rf_header_encode(&frame, peer->config.max_length, header);
    if (status != RF_OK) {
        return status;
    }
    *offset = r->next;
    *len = n;
    r->next += n;
    return RF_OK;
}

rf_status rf_body_end(rf_peer *peer, rf_id id, uint64_t now, uint8_t header[RF_HEADER_SIZE]) {
    if (peer->link != LINK_READY) {
        return RF_ERR_NOT_READY;
    }
    request *r = find_open(peer, &id);
    if (r == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    if (!r->stream || r->last_sent) {
        return RF_ERR_STATE;
    }
    if (now >= r->deadline) {
        return RF_ERR_EXPIRED;
    }
    if (r->answered_on != peer->connection) {
        return RF_BODY_WAIT;
    }
    if (peer->out_len > 0) {
        return RF_WOULD_BLOCK;
    }
    rf_header frame = {.kind = RF_DATA, .flags = RF_DATA_LAST, .id = id, .argument = r->next};
    rf_status status = rf_header_encode(&frame, peer->config.max_length, header);
    if (status == RF_OK) {
        r->last_sent = true;
    }
    return status;
}

rf_status rf_abandon(rf_peer *peer, rf_id id) {
    request *r = find_open(peer, &id);
    if (r == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    r->used = false;
    return RF_OK;
}

rf_status rf_stop(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]) {
    request *r = find_open(peer, &id);
    if (r == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    if (peer->link != LINK_READY) {
        r->stopping = true; /* rf_poll sends it on a later connection */
        return RF_OFFLINE;
    }
    /* A STOP goes only to a side that accepts it (rule 17). */
    if ((peer->capabilities & RF_CAP_STOP) == 0) {
        r->used = false;
        return RF_OFFLINE;
    }
    if (peer->out_len > 0) {
        return RF_WOULD_BLOCK;
    }
    rf_header frame = {.kind = RF_STOP, .id = id};
    rf_status status = rf_header_encode(&frame, peer->config.max_length, header);
    if (status == RF_OK) {
        r->used = false;
    }
    return status;
}

/* Reports the outcome and frees the slot. */
static void finish(request *r, rf_outcome outcome, rf_event *event) {
    event->kind = RF_EV_OUTCOME;
    event->id = r->id;
    event->outcome = (uint8_t)outcome;
    event->number = r->replies;
    r->used = false;
}

/* Consumes the header of a frame that gives no event, and the rest of the frame as it comes. */
static rf_status drop(rf_peer *peer, const rf_header *header, size_t len, size_t *used) {
    size_t rest = header->key_len + header->body_len;
    size_t here = len - RF_HEADER_SIZE < rest ? len - RF_HEADER_SIZE : rest;
    *used = RF_HEADER_SIZE + here;
    peer->skip = rest - here;
    return RF_OK;
}

static rf_status read_reply(rf_peer *peer, const rf_header *header, const uint8_t *in, size_t len,
                            uint64_t now, size_t *used, rf_event *event) {
    request *r = find_open(peer, &header->id);
    /* Past the deadline nothing is delivered: rf_poll reports the outcome. */
    if (r == NULL || now >= r->deadline || header->argument != r->replies) {
        return drop(peer, header, len, used);
    }
    size_t total = (size_t)RF_HEADER_SIZE + header->body_len;
    if (len < total) {
        return RF_NEED_MORE;
    }
    event->kind = RF_EV_REPLY;
    event->id = r->id;
    event->flags = header->flags;
    event->number = r->replies++;
    event->body = (rf_bytes){.ptr = in + RF_HEADER_SIZE, .len = header->body_len};
    *used = total;
    return RF_OK;
}

static rf_status read_end(rf_peer *peer, const rf_header *header, uint64_t now, size_t *used,
                          rf_event *event) {
    *used = RF_HEADER_SIZE;
    request *r = find_open(peer, &header->id);
    if (r == NULL || now >= r->deadline) {
        return RF_OK;
    }
    if (header->flags == RF_END_TOO_LARGE && r->total == 0) {
        return RF_OK; /* it answers no body that this side offered */
    }
    if (header->flags == 0) {
        /* An end counts only when every reply it counts arrived (rule 5). */
        if (header->argument == r->replies) {
            finish(r, RF_COMPLETED, event);
        }
    } else if (r->sent_on == peer->connection && !r->marked) {
        /* A refusal answers only a copy of this connection that is not marked (rule 11). */
        finish(r, header->flags == RF_END_NO_HANDLER ? RF_UNROUTABLE : RF_BUSY, event);
        if (header->flags == RF_END_TOO_LARGE) {
            event->flags = RF_END_TOO_LARGE;
        }
    }
    return RF_OK;
}

/* Where the probe for `id` starts. All 16 bytes count, so ids that are a counter spread too. */
static uint32_t home_of(const rf_ids *ids, const rf_id *id) {
    uint64_t low = 0;
    uint64_t high = 0;
    memcpy(&low, id->bytes, sizeof low);
    memcpy(&high, id->bytes + sizeof low, sizeof high);
    uint64_t mixed = (low ^ (high * UINT64_C(0x9E3779B97F4A7C15))) * UINT64_C(0xC2B2AE3D27D4EB4F);
    return (uint32_t)(mixed >> 32) & ids->mask;
}

static taken *find_taken(rf_peer *peer, const rf_id *id) {
    const rf_ids *ids = peer->ids;
    if (ids->capacity == 0) {
        return NULL;
    }
    /* The table is at most half full, so an empty entry ends every probe. */
    for (uint32_t i = home_of(ids, id); ids->table[i] != 0; i = (i + 1) & ids->mask) {
        taken *t = &ids->slots[ids->table[i] - 1];
        if (memcmp(t->id.bytes, id->bytes, sizeof id->bytes) == 0) {
            return t;
        }
    }
    return NULL;
}

/* Keeps `value`, whose id is not known, in a free slot: `ids->free` is not 0. */
static void keep_id(rf_ids *ids, const taken *value) {
    uint32_t number = ids->free - 1;
    taken *slot = &ids->slots[number];
    ids->free = slot->next_free;
    *slot = *value;
    uint32_t i = home_of(ids, &slot->id);
    while (ids->table[i] != 0) {
        i = (i + 1) & ids->mask;
    }
    ids->table[i] = number + 1;
}

static body *find_body(const rf_ids *ids, const rf_id *id) {
    for (uint32_t i = 0; i < ids->body_capacity; i++) {
        body *b = &ids->bodies[i];
        if (b->used && memcmp(b->id.bytes, id->bytes, sizeof id->bytes) == 0) {
            return b;
        }
    }
    return NULL;
}

static body *free_body(const rf_ids *ids) {
    for (uint32_t i = 0; i < ids->body_capacity; i++) {
        if (!ids->bodies[i].used) {
            return &ids->bodies[i];
        }
    }
    return NULL;
}

static void drop_body(const rf_ids *ids, const rf_id *id) {
    body *b = find_body(ids, id);
    if (b != NULL) {
        b->used = false;
    }
}

/* Frees the slot of `t`, and its body. It must not be in `times`. */
static void free_id(rf_ids *ids, taken *t) {
    drop_body(ids, &t->id);
    uint32_t number = (uint32_t)(t - ids->slots);
    uint32_t hole = home_of(ids, &t->id);
    while (ids->table[hole] != number + 1) {
        hole = (hole + 1) & ids->mask;
    }
    /* Each later entry of the run moves back into the hole, unless its home is after it. */
    for (uint32_t i = (hole + 1) & ids->mask; ids->table[i] != 0; i = (i + 1) & ids->mask) {
        uint32_t home = home_of(ids, &ids->slots[ids->table[i] - 1].id);
        if (((i - home) & ids->mask) >= ((i - hole) & ids->mask)) {
            ids->table[hole] = ids->table[i];
            hole = i;
        }
    }
    ids->table[hole] = 0;
    t->next_free = ids->free;
    ids->free = number + 1;
}

static bool before(const rf_ids *ids, uint32_t a, uint32_t b) {
    return ids->slots[a].deadline < ids->slots[b].deadline;
}

/* Ends `t`: from now on it has a time at which it is forgotten. */
static void end_id(rf_ids *ids, taken *t) {
    t->ended = true;
    uint32_t number = (uint32_t)(t - ids->slots);
    uint32_t at = ids->timed++;
    while (at > 0 && before(ids, number, ids->times[(at - 1) / 2])) {
        ids->times[at] = ids->times[(at - 1) / 2];
        at = (at - 1) / 2;
    }
    ids->times[at] = number;
}

/* Ends an id whose body did not arrive in full: nothing is sent for it, and it stays kept, so
 * that no later copy of it runs. */
static void give_up_body(rf_ids *ids, taken *t) {
    drop_body(ids, &t->id);
    t->arriving = false;
    t->stopped = true;
    end_id(ids, t);
}

/* Forgets the ended id with the earliest deadline: `ids->timed` is not 0. */
static void forget_first(rf_ids *ids) {
    taken *first = &ids->slots[ids->times[0]];
    uint32_t last = ids->times[--ids->timed];
    uint32_t at = 0;
    for (;;) {
        /* `timed` is at most MOST_IDS, so the number of a child fits. */
        uint32_t child = 2 * at + 1;
        if (child >= ids->timed) {
            break;
        }
        if (child + 1 < ids->timed && before(ids, ids->times[child + 1], ids->times[child])) {
            child++;
        }
        if (!before(ids, ids->times[child], last)) {
            break;
        }
        ids->times[at] = ids->times[child];
        at = child;
    }
    if (ids->timed > 0) {
        ids->times[at] = last;
    }
    free_id(ids, first);
}

/* The deadline of a request on our clock (docs/wire-format.md, clocks and deadlines). */
static uint64_t local_deadline(const rf_peer *peer, uint64_t theirs) {
    if (theirs >= peer->their_clock) {
        return add(peer->read_at, theirs - peer->their_clock);
    }
    return since(peer->read_at, peer->their_clock - theirs);
}

/* A known id never runs again (rule 9). A marked copy of it asks for its replies, once on a
 * connection (rule 12). */
static void ask_repeat(const rf_peer *peer, taken *known, rf_event *event) {
    if (!known->stopped && known->brought_on != peer->connection &&
        known->repeated_on != peer->connection) {
        known->repeated_on = peer->connection;
        event->kind = RF_EV_REPEAT;
        event->id = known->id;
        event->number = known->replies;
        event->ended = known->ended;
    }
}

static void start_body(rf_event *event, const body *b, uint8_t flags, rf_bytes key) {
    event->kind = RF_EV_BODY_START;
    event->id = b->id;
    event->flags = flags & RF_REQUEST_REPEAT;
    event->deadline = b->deadline;
    event->number = b->have;
    event->total = b->total;
    event->key = key;
}

/* A marked offer of a body that this side knows: an id that is kept. */
static rf_status read_offer_again(rf_peer *peer, const rf_header *header, taken *known,
                                  uint64_t total, uint64_t tag, rf_bytes key, rf_event *event) {
    body *b = find_body(peer->ids, &header->id);
    if (b != NULL && b->stream) {
        return RF_OK; /* a stream does not start again on another connection */
    }
    if (known->arriving) {
        if (b == NULL || b->on == peer->connection) {
            return RF_OK; /* a connection carries one copy (rule 12) */
        }
        if (b->tag == tag && b->total != total) {
            return close_link(peer, RF_ERR_BODY, event);
        }
        if (b->tag != tag) {
            /* Rule C7: another body under the same id. The bytes held are of the earlier one. */
            b->tag = tag;
            b->total = total;
            b->have = 0;
            b->taken = 0;
        }
        b->on = peer->connection;
        b->owes = true;
        start_body(event, b, header->flags, key);
        return RF_OK;
    }
    if (known->stopped) {
        return RF_OK; /* rule 18 */
    }
    if (b != NULL && b->tag == tag && b->total == total) {
        /* Complete, and the caller still stores it: the ACK goes to this connection. */
        b->on = peer->connection;
        b->owes = true;
    } else {
        /* The request has its body. The ACK of the whole offer says: send nothing. */
        rf_header ack = {.kind = RF_ACK, .id = header->id, .argument = total};
        if (!queue(peer, &ack)) {
            return RF_WOULD_BLOCK;
        }
        drop_body(peer->ids, &header->id);
    }
    ask_repeat(peer, known, event);
    return RF_OK;
}

/* A REQUEST whose body comes in chunks: its body is the offer. */
static rf_status read_offer(rf_peer *peer, const rf_header *header, const uint8_t *in, size_t len,
                            uint64_t now, size_t *used, rf_event *event) {
    size_t size = (size_t)RF_HEADER_SIZE + header->key_len + RF_OFFER_SIZE;
    if (len - RF_HEADER_SIZE < header->key_len) {
        return RF_NEED_MORE;
    }
    rf_bytes key = {.ptr = in + RF_HEADER_SIZE, .len = header->key_len};
    if (rf_key_check(key) != RF_OK) {
        return close_link(peer, RF_ERR_KEY, event);
    }
    if (len < size) {
        return RF_NEED_MORE;
    }
    uint64_t total = load_u64(key.ptr + key.len);
    uint64_t tag = load_u64(key.ptr + key.len + 8);
    if (total == 0) {
        return close_link(peer, RF_ERR_BODY, event);
    }
    bool stream = total == RF_TOTAL_UNKNOWN;
    if (stream && (peer->capabilities & RF_CAP_STREAMS) == 0) {
        return close_link(peer, RF_ERR_BODY, event);
    }
    uint64_t deadline = local_deadline(peer, header->argument);
    bool marked = (header->flags & RF_REQUEST_REPEAT) != 0;
    if (stream && marked) {
        return close_link(peer, RF_ERR_FLAGS, event); /* a stream is never sent again */
    }
    taken *known = find_taken(peer, &header->id);
    if (now >= deadline || (known != NULL && !marked)) {
        *used = size;
        return RF_OK;
    }
    if (known != NULL) {
        rf_status status = read_offer_again(peer, header, known, total, tag, key, event);
        if (status == RF_OK) {
            *used = size;
        }
        return status;
    }
    body *b = free_body(peer->ids);
    if (peer->ids->free == 0 || b == NULL || deadline - now > peer->config.max_deadline_ms) {
        /* A copy marked as sent again is never refused (rule 11). */
        rf_header busy = {.kind = RF_END, .flags = RF_END_BUSY, .id = header->id};
        if (!marked && !queue(peer, &busy)) {
            return RF_WOULD_BLOCK;
        }
        *used = size;
        return RF_OK;
    }
    taken made = {.id = header->id,
                  .deadline = deadline,
                  .brought_on = peer->connection,
                  .marked = marked,
                  .arriving = !stream}; /* the handler of a stream runs from the offer */
    keep_id(peer->ids, &made);
    *b = (body){.id = header->id,
                .total = total,
                .tag = tag,
                .on = peer->connection,
                .deadline = deadline,
                .used = true,
                .owes = true,
                .stream = stream};
    start_body(event, b, header->flags, key);
    *used = size;
    return RF_OK;
}

static rf_status read_data(rf_peer *peer, const rf_header *header, const uint8_t *in, size_t len,
                           uint64_t now, size_t *used, rf_event *event) {
    body *b = find_body(peer->ids, &header->id);
    /* A body that is over, or that another connection offered since: dropped. */
    if (b == NULL || b->on != peer->connection || now >= b->deadline) {
        return drop(peer, header, len, used);
    }
    bool last = (header->flags & RF_DATA_LAST) != 0;
    if ((last && !b->stream) || b->last) {
        return close_link(peer, RF_ERR_CHUNK, event); /* no end for a known length; none after it */
    }
    /* Rules C3 and C6: after the first ACK, from the next byte, within the window. */
    if (b->answered_on != peer->connection || header->argument != b->have ||
        header->body_len > b->total - b->have ||
        b->have - b->told > RF_WINDOW - header->body_len) {
        return close_link(peer, RF_ERR_CHUNK, event);
    }
    size_t size = (size_t)RF_HEADER_SIZE + header->body_len;
    if (len < size) {
        return RF_NEED_MORE;
    }
    b->have += header->body_len;
    event->kind = RF_EV_BODY_DATA;
    event->id = b->id;
    event->number = header->argument;
    event->total = b->total;
    event->body = (rf_bytes){.ptr = in + RF_HEADER_SIZE, .len = header->body_len};
    if (last) {
        b->last = true;
        b->total = b->have;
        b->owes = true; /* the ACK that says "done" is due once the caller took every byte */
        event->total = b->total;
        event->flags = RF_BODY_LAST;
    } else if (b->have == b->total) {
        event->flags = RF_BODY_LAST;
        taken *t = find_taken(peer, &header->id);
        if (t != NULL) {
            t->arriving = false;
        }
    }
    *used = size;
    return RF_OK;
}

static rf_status read_ack(rf_peer *peer, const rf_header *header, uint64_t now, size_t *used,
                          rf_event *event) {
    *used = RF_HEADER_SIZE;
    request *r = find_open(peer, &header->id);
    /* An ACK answers a copy of this connection. Any other one is dropped. */
    if (r == NULL || r->total == 0 || r->sent_on != peer->connection || now >= r->deadline) {
        return RF_OK;
    }
    uint64_t number = header->argument;
    bool first = r->answered_on != peer->connection;
    bool done = (header->flags & RF_ACK_DONE) != 0;
    if (number > r->total || (!first && (number < r->acked || number > r->next)) ||
        (done && !(r->stream && r->last_sent && number == r->next))) {
        *used = 0;
        return close_link(peer, RF_ERR_CHUNK, event);
    }
    if (first) {
        r->answered_on = peer->connection;
        r->next = number; /* rule C3: go on from what the other side has */
    }
    r->acked = number;
    event->kind = RF_EV_BODY_ACK;
    event->id = r->id;
    event->number = number;
    event->flags = done ? RF_ACK_DONE : 0;
    event->total = r->total;
    return RF_OK;
}

static rf_status read_request(rf_peer *peer, const rf_header *header, const uint8_t *in,
                              size_t len, uint64_t now, size_t *used, rf_event *event) {
    if (len - RF_HEADER_SIZE < header->key_len) {
        return RF_NEED_MORE;
    }
    rf_bytes key = {.ptr = in + RF_HEADER_SIZE, .len = header->key_len};
    if (rf_key_check(key) != RF_OK) {
        return close_link(peer, RF_ERR_KEY, event);
    }
    uint64_t deadline = local_deadline(peer, header->argument);
    if (now >= deadline) {
        return drop(peer, header, len, used);
    }
    bool marked = (header->flags & RF_REQUEST_REPEAT) != 0;
    taken *known = find_taken(peer, &header->id);
    if (known != NULL) {
        /* A copy with an inline body asks for nothing while the body comes in chunks. */
        if (marked && !known->arriving) {
            ask_repeat(peer, known, event);
        }
        return drop(peer, header, len, used);
    }
    if (peer->ids->free == 0 || deadline - now > peer->config.max_deadline_ms) {
        /* A copy marked as sent again is never refused (rule 11). */
        rf_header busy = {.kind = RF_END, .flags = RF_END_BUSY, .id = header->id};
        if (!marked && !queue(peer, &busy)) {
            return RF_WOULD_BLOCK;
        }
        return drop(peer, header, len, used);
    }
    size_t total = (size_t)RF_HEADER_SIZE + header->key_len + header->body_len;
    if (len < total) {
        return RF_NEED_MORE;
    }
    taken made = {.id = header->id,
                  .deadline = deadline,
                  .brought_on = peer->connection,
                  .marked = marked};
    keep_id(peer->ids, &made);
    event->kind = RF_EV_REQUEST;
    event->id = header->id;
    event->flags = header->flags;
    event->deadline = deadline;
    event->key = key;
    event->body = (rf_bytes){.ptr = key.ptr + key.len, .len = header->body_len};
    *used = total;
    return RF_OK;
}

static rf_status read_stop(rf_peer *peer, const rf_header *header, size_t *used,
                           rf_event *event) {
    *used = RF_HEADER_SIZE;
    taken *t = find_taken(peer, &header->id);
    /* A STOP for an id that is not known, or has ended, is dropped. The id stays (rule 18). */
    if (t != NULL && !t->ended && !t->stopped) {
        event->id = header->id;
        if (t->arriving) {
            event->kind = RF_EV_BODY_DROPPED; /* no handler runs: the core ends the id */
            give_up_body(peer->ids, t);
        } else {
            event->kind = RF_EV_STOP;
            t->stopped = true;
            drop_body(peer->ids, &t->id); /* nothing more is acknowledged */
        }
    }
    return RF_OK;
}

/* Writes the header of a frame that answers the other side: a REPLY, an END or a VALUE. */
static rf_status answer_header(const rf_peer *peer, uint8_t kind, uint8_t flags, rf_id id,
                               uint64_t argument, size_t body_len,
                               uint8_t header[RF_HEADER_SIZE]) {
    rf_header frame = {.kind = kind,
                       .flags = flags,
                       .id = id,
                       .argument = argument,
                       .body_len = body_len};
    return rf_header_encode(&frame, peer->config.max_length, header);
}

/* Whether a header of the caller would come before bytes of the core on the wire. */
static bool core_bytes_wait(const rf_peer *peer) {
    return peer->link == LINK_READY && peer->out_len > 0;
}

rf_status rf_reply(rf_peer *peer, rf_id id, size_t body_len, uint8_t flags,
                   uint8_t header[RF_HEADER_SIZE]) {
    taken *t = find_taken(peer, &id);
    if (t == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    if (t->ended || t->arriving) {
        return RF_ERR_STATE;
    }
    if (t->stopped) {
        return RF_DROPPED;
    }
    if (core_bytes_wait(peer)) {
        return RF_WOULD_BLOCK;
    }
    if ((flags & ~RF_REPLY_ERROR) != 0) {
        return RF_ERR_FLAGS;
    }
    rf_status status = answer_header(peer, RF_REPLY, flags, id, t->replies, body_len, header);
    if (status != RF_OK) {
        return status;
    }
    t->replies++;
    return peer->link == LINK_READY ? RF_OK : RF_OFFLINE;
}

rf_status rf_end(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]) {
    taken *t = find_taken(peer, &id);
    if (t == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    if (t->ended || t->arriving) {
        return RF_ERR_STATE;
    }
    if (t->stopped) {
        end_id(peer->ids, t);
        return RF_DROPPED;
    }
    if (core_bytes_wait(peer)) {
        return RF_WOULD_BLOCK;
    }
    rf_status status = answer_header(peer, RF_END, 0, id, t->replies, 0, header);
    if (status != RF_OK) {
        return status;
    }
    end_id(peer->ids, t);
    drop_body(peer->ids, &id); /* a body of unknown length that was still coming */
    return peer->link == LINK_READY ? RF_OK : RF_OFFLINE;
}

rf_status rf_refuse(rf_peer *peer, rf_id id, uint8_t end_flag, uint8_t header[RF_HEADER_SIZE]) {
    if (end_flag != RF_END_BUSY && end_flag != RF_END_NO_HANDLER &&
        end_flag != RF_END_TOO_LARGE) {
        return RF_ERR_FLAGS;
    }
    taken *t = find_taken(peer, &id);
    if (t == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    if (t->ended || t->replies > 0) {
        return RF_ERR_STATE;
    }
    if (end_flag == RF_END_TOO_LARGE && !t->arriving) {
        return RF_ERR_FLAGS;
    }
    if (t->stopped) {
        /* Rule 18: nothing is sent and the id is kept, so a later copy does not run. */
        end_id(peer->ids, t);
        return RF_DROPPED;
    }
    if (t->marked || t->brought_on != peer->connection || peer->link != LINK_READY) {
        free_id(peer->ids, t);
        return RF_DROPPED;
    }
    if (peer->out_len > 0) {
        return RF_WOULD_BLOCK;
    }
    rf_status status = answer_header(peer, RF_END, end_flag, id, 0, 0, header);
    if (status == RF_OK) {
        free_id(peer->ids, t);
    }
    return status;
}

/* Finds the taken request that stored frames can be sent again for. */
static rf_status again(rf_peer *peer, const rf_id *id, const taken **found) {
    if (peer->link != LINK_READY) {
        return RF_ERR_NOT_READY;
    }
    *found = find_taken(peer, id);
    if (*found == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    if ((*found)->stopped || (*found)->arriving) {
        return RF_ERR_STATE;
    }
    return peer->out_len > 0 ? RF_WOULD_BLOCK : RF_OK;
}

rf_status rf_reply_again(rf_peer *peer, rf_id id, uint64_t number, size_t body_len,
                         uint8_t flags, uint8_t header[RF_HEADER_SIZE]) {
    const taken *t = NULL;
    rf_status status = again(peer, &id, &t);
    if (status != RF_OK) {
        return status;
    }
    if (number >= t->replies) {
        return RF_ERR_STATE;
    }
    if ((flags & ~RF_REPLY_ERROR) != 0) {
        return RF_ERR_FLAGS;
    }
    return answer_header(peer, RF_REPLY, flags, id, number, body_len, header);
}

rf_status rf_end_again(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]) {
    const taken *t = NULL;
    rf_status status = again(peer, &id, &t);
    if (status != RF_OK) {
        return status;
    }
    if (!t->ended) {
        return RF_ERR_STATE;
    }
    return answer_header(peer, RF_END, 0, id, t->replies, 0, header);
}

rf_status rf_body_taken(rf_peer *peer, rf_id id, uint64_t upto) {
    body *b = find_body(peer->ids, &id);
    if (b == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    if (upto < b->taken || upto > b->have) {
        return RF_ERR_STATE;
    }
    if (upto != b->taken) {
        b->taken = upto;
        b->owes = true;
    }
    return RF_OK;
}

static watch *find_watch(rf_peer *peer, const rf_id *id) {
    for (uint32_t i = 0; i < peer->config.max_watches; i++) {
        watch *w = &peer->watches[i];
        if (w->used && memcmp(w->id.bytes, id->bytes, sizeof id->bytes) == 0) {
            return w;
        }
    }
    return NULL;
}

static watch *free_watch(rf_peer *peer) {
    for (uint32_t i = 0; i < peer->config.max_watches; i++) {
        if (!peer->watches[i].used) {
            return &peer->watches[i];
        }
    }
    return NULL;
}

/* Whether a WATCH can be sent now: a WATCH goes only to a side that holds values (rule 3). */
static bool can_watch(const rf_peer *peer) {
    return peer->link == LINK_READY && (peer->capabilities & RF_CAP_VALUES) != 0;
}

rf_status rf_watch(rf_peer *peer, rf_id id, rf_bytes key, uint8_t header[RF_HEADER_SIZE]) {
    watch *open = find_watch(peer, &id);
    bool sends = can_watch(peer);
    if (sends && open != NULL && open->sent_on == peer->connection) {
        return RF_ERR_STATE;
    }
    watch *slot = open != NULL ? open : free_watch(peer);
    if (slot == NULL) {
        return RF_ERR_FULL;
    }
    if (rf_key_check(key) != RF_OK) {
        return RF_ERR_KEY;
    }
    /* Also without a connection: a key that cannot be sent is not recorded. */
    rf_header frame = {.kind = RF_WATCH, .id = id, .key_len = key.len};
    uint8_t bytes[RF_HEADER_SIZE];
    rf_status status = rf_header_encode(&frame, peer->config.max_length, bytes);
    if (status != RF_OK) {
        return status;
    }
    if (sends && peer->out_len > 0) {
        return RF_WOULD_BLOCK;
    }
    if (open == NULL) {
        *slot = (watch){.id = id, .used = true};
    }
    if (!sends) {
        return RF_OFFLINE;
    }
    memcpy(header, bytes, sizeof bytes);
    slot->sent_on = peer->connection;
    return RF_OK;
}

rf_status rf_unwatch(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]) {
    watch *w = find_watch(peer, &id);
    if (w == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    /* An UNWATCH is sent only when the WATCH was sent on this connection (rule 14). */
    if (peer->link != LINK_READY || w->sent_on != peer->connection) {
        w->used = false;
        return RF_OFFLINE;
    }
    if (peer->out_len > 0) {
        return RF_WOULD_BLOCK;
    }
    rf_header frame = {.kind = RF_UNWATCH, .id = id};
    rf_status status = rf_header_encode(&frame, peer->config.max_length, header);
    if (status == RF_OK) {
        w->used = false;
    }
    return status;
}

static rf_status read_value(rf_peer *peer, const rf_header *header, const uint8_t *in, size_t len,
                            size_t *used, rf_event *event) {
    watch *w = find_watch(peer, &header->id);
    /* A VALUE answers a WATCH of this connection. Any other one is dropped. */
    if (w == NULL || w->sent_on != peer->connection) {
        return drop(peer, header, len, used);
    }
    if (header->flags == RF_VALUE_REFUSED) {
        /* The watch is over, and is not sent again (rule 13). */
        w->used = false;
        event->kind = RF_EV_WATCH_ENDED;
        event->id = header->id;
        *used = RF_HEADER_SIZE;
        return RF_OK;
    }
    /* The first VALUE of a connection is taken whatever its version (rule 9). */
    bool first = w->seen_on != peer->connection;
    if (!first && header->argument <= w->last_version) {
        return drop(peer, header, len, used);
    }
    size_t total = (size_t)RF_HEADER_SIZE + header->body_len;
    if (len < total) {
        return RF_NEED_MORE;
    }
    w->last_version = header->argument;
    w->seen_on = peer->connection;
    event->kind = RF_EV_VALUE;
    event->id = header->id;
    event->flags = header->flags;
    event->number = header->argument;
    event->body = (rf_bytes){.ptr = in + RF_HEADER_SIZE, .len = header->body_len};
    *used = total;
    return RF_OK;
}

static watched *find_watched(rf_peer *peer, const rf_id *id) {
    for (uint32_t i = 0; i < peer->config.max_watched; i++) {
        watched *h = &peer->held[i];
        if (h->used && memcmp(h->id.bytes, id->bytes, sizeof id->bytes) == 0) {
            return h;
        }
    }
    return NULL;
}

static watched *free_watched(rf_peer *peer) {
    for (uint32_t i = 0; i < peer->config.max_watched; i++) {
        if (!peer->held[i].used) {
            return &peer->held[i];
        }
    }
    return NULL;
}

static rf_status read_watch(rf_peer *peer, const rf_header *header, const uint8_t *in, size_t len,
                            size_t *used, rf_event *event) {
    if (find_watched(peer, &header->id) != NULL) {
        return close_link(peer, RF_ERR_WATCH, event);
    }
    if (len - RF_HEADER_SIZE < header->key_len) {
        return RF_NEED_MORE;
    }
    rf_bytes key = {.ptr = in + RF_HEADER_SIZE, .len = header->key_len};
    if (rf_key_check(key) != RF_OK) {
        return close_link(peer, RF_ERR_KEY, event);
    }
    watched *slot = free_watched(peer);
    if (slot == NULL) {
        /* A watch that is not kept is ended (rule 13). The watcher does not send it again. */
        rf_header refusal = {.kind = RF_VALUE, .flags = RF_VALUE_REFUSED, .id = header->id};
        if (!queue(peer, &refusal)) {
            return RF_WOULD_BLOCK;
        }
        return drop(peer, header, len, used);
    }
    *slot = (watched){.id = header->id, .used = true};
    event->kind = RF_EV_WATCH;
    event->id = header->id;
    event->key = key;
    *used = RF_HEADER_SIZE + header->key_len;
    return RF_OK;
}

static rf_status read_unwatch(rf_peer *peer, const rf_header *header, size_t *used,
                              rf_event *event) {
    *used = RF_HEADER_SIZE;
    watched *h = find_watched(peer, &header->id);
    /* The UNWATCH of a watch that was refused, or never kept, is dropped. */
    if (h != NULL) {
        h->used = false;
        event->kind = RF_EV_UNWATCH;
        event->id = header->id;
    }
    return RF_OK;
}

rf_status rf_value(rf_peer *peer, rf_id id, uint64_t version, size_t body_len, uint8_t flags,
                   uint8_t header[RF_HEADER_SIZE]) {
    /* A refusal is rf_watch_refuse: it frees the slot. */
    if (flags != 0 && flags != RF_VALUE_NONE) {
        return RF_ERR_FLAGS;
    }
    /* A slot exists only on the connection that brought its WATCH. */
    watched *h = find_watched(peer, &id);
    if (h == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    /* The answer to a WATCH has any version (rule 5). After it, only a higher one (rule 8). */
    if (h->answered && version <= h->last_version) {
        return RF_ERR_STATE;
    }
    if (peer->out_len > 0) {
        return RF_WOULD_BLOCK;
    }
    rf_status status = answer_header(peer, RF_VALUE, flags, id, version, body_len, header);
    if (status == RF_OK) {
        h->answered = true;
        h->last_version = version;
    }
    return status;
}

rf_status rf_watch_refuse(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]) {
    watched *h = find_watched(peer, &id);
    if (h == NULL) {
        return RF_ERR_UNKNOWN_ID;
    }
    if (peer->out_len > 0) {
        return RF_WOULD_BLOCK;
    }
    rf_status status = answer_header(peer, RF_VALUE, RF_VALUE_REFUSED, id, 0, 0, header);
    if (status == RF_OK) {
        h->used = false;
    }
    return status;
}

/* At most one PING waits in out[]. Without room, rf_poll tries again. */
static void queue_ping(rf_peer *peer, uint64_t now) {
    rf_header ping = {.kind = RF_PING, .argument = peer->config.ping_ms};
    if (peer->ping_end == 0 && queue(peer, &ping)) {
        peer->ping_end = peer->out_len;
        peer->ping_due_at = add(now, peer->config.ping_ms);
    }
}

static rf_status read_preface(rf_peer *peer, const uint8_t *in, size_t len, uint64_t now,
                              size_t *used, rf_event *event) {
    uint16_t capabilities = 0;
    rf_status status = rf_preface_decode(in, len, &capabilities);
    if (status == RF_NEED_MORE) {
        return status;
    }
    if (status != RF_OK) {
        return close_link(peer, status, event);
    }
    /* Our CLOCK is sent after their preface was read: their wait for it bounds its delay. */
    rf_header clock = {.kind = RF_CLOCK, .argument = now};
    if (!queue(peer, &clock)) {
        return RF_WOULD_BLOCK;
    }
    peer->capabilities = capabilities;
    peer->link = LINK_CLOCK;
    peer->link_check = peer->config.ping_ms > 0 && (capabilities & RF_CAP_LINK_CHECK) != 0;
    peer->last_now = now;
    peer->silent_count = 0;
    if (peer->link_check) {
        queue_ping(peer, now); /* the first frame after the CLOCK; max_out has room for it */
    }
    *used = RF_PREFACE_SIZE;
    return RF_OK;
}

static uint64_t step_ms(const rf_peer *peer) {
    uint64_t quarter = peer->config.ping_ms / 4;
    uint64_t eighth = peer->config.silent_ms / 8; /* a pause stays a small part of the limit */
    uint64_t step = quarter < eighth ? quarter : eighth;
    return step < 1 ? 1 : step;
}

static uint64_t limit_ms(const rf_peer *peer) {
    uint64_t lim = peer->config.silent_ms;
    if (peer->their_ping_ms > 0) {
        uint64_t three = peer->their_ping_ms > UINT64_MAX / 3 ? UINT64_MAX
                                                               : 3 * peer->their_ping_ms;
        if (three > lim) {
            lim = three;
        }
    }
    return lim;
}

static void advance_count(rf_peer *peer, uint64_t now) {
    if (!peer->link_check) {
        return;
    }
    if (peer->link != LINK_CLOCK && peer->link != LINK_READY) {
        return;
    }
    uint64_t step = step_ms(peer);
    uint64_t elapsed = now > peer->last_now ? now - peer->last_now : 0;
    if (elapsed > step) {
        elapsed = step;
    }
    peer->silent_count = add(peer->silent_count, elapsed);
    peer->last_now = now;
}

/* Whether a frame of an older kind has a flag of chunks. */
static bool of_chunks(const rf_header *header) {
    if (header->kind == RF_REQUEST) {
        return (header->flags & RF_REQUEST_CHUNKED) != 0;
    }
    if (header->kind == RF_REPLY) {
        return (header->flags & RF_REPLY_CHUNKED) != 0;
    }
    return header->kind == RF_END && header->flags == RF_END_TOO_LARGE;
}

rf_status rf_input(rf_peer *peer, const uint8_t *in, size_t len, uint64_t now, size_t *used,
                   rf_event *event) {
    *used = 0;
    *event = (rf_event){.kind = RF_EV_NONE};
    if (peer->link == LINK_DOWN) {
        return RF_ERR_STATE;
    }
    if (handshake_is_late(peer, now)) {
        return close_link(peer, RF_ERR_HANDSHAKE, event);
    }
    advance_count(peer, now);
    if (len == 0) {
        return RF_NEED_MORE;
    }
    /* Any byte received resets the silence count. */
    if (peer->link_check && (peer->link == LINK_CLOCK || peer->link == LINK_READY)) {
        peer->silent_count = 0;
    }
    if (peer->skip > 0) {
        *used = len < peer->skip ? len : peer->skip;
        peer->skip -= *used;
        return RF_OK;
    }
    if (peer->link == LINK_PREFACE) {
        return read_preface(peer, in, len, now, used, event);
    }

    rf_header header;
    rf_status status = rf_header_decode(in, len, peer->config.max_length, &header);
    if (status == RF_NEED_MORE) {
        return status;
    }
    if (status != RF_OK) {
        return close_link(peer, status, event);
    }
    if ((peer->link == LINK_CLOCK) != (header.kind == RF_CLOCK)) {
        return close_link(peer, RF_ERR_HANDSHAKE, event);
    }
    /* Frames of chunks need the bit on both prefaces. Replies do not come in chunks yet. */
    bool chunk = header.kind == RF_DATA || header.kind == RF_ACK;
    if (chunk && !takes_chunks(peer)) {
        return close_link(peer, RF_ERR_KIND, event);
    }
    if ((of_chunks(&header) && (!takes_chunks(peer) || header.kind == RF_REPLY)) ||
        (chunk && (header.flags & RF_BODY_REPLY) != 0)) {
        return close_link(peer, RF_ERR_FLAGS, event);
    }
    if (header.kind == RF_CLOCK) {
        peer->their_clock = header.argument;
        peer->read_at = now;
        peer->link = LINK_READY;
        *used = RF_HEADER_SIZE;
        event->kind = RF_EV_READY;
        return RF_OK;
    }
    if (header.kind == RF_REPLY) {
        return read_reply(peer, &header, in, len, now, used, event);
    }
    if (header.kind == RF_END) {
        return read_end(peer, &header, now, used, event);
    }
    if (header.kind == RF_PING) {
        /* PING to a side that did not announce the capability is a protocol error. */
        if (!peer->link_check) {
            return close_link(peer, RF_ERR_KIND, event);
        }
        peer->their_ping_ms = header.argument;
        *used = RF_HEADER_SIZE;
        return RF_OK;
    }
    if (header.kind == RF_STOP) {
        return read_stop(peer, &header, used, event);
    }
    if (header.kind == RF_DATA) {
        return read_data(peer, &header, in, len, now, used, event);
    }
    if (header.kind == RF_ACK) {
        return read_ack(peer, &header, now, used, event);
    }
    if (header.kind == RF_VALUE) {
        return read_value(peer, &header, in, len, used, event);
    }
    if (header.kind == RF_WATCH || header.kind == RF_UNWATCH) {
        /* To a side whose preface has no RF_CAP_VALUES, the two are protocol errors. */
        if (peer->config.max_watched == 0) {
            return close_link(peer, RF_ERR_KIND, event);
        }
        if (header.kind == RF_UNWATCH) {
            return read_unwatch(peer, &header, used, event);
        }
        return read_watch(peer, &header, in, len, used, event);
    }
    if ((header.flags & RF_REQUEST_CHUNKED) != 0) {
        return read_offer(peer, &header, in, len, now, used, event);
    }
    return read_request(peer, &header, in, len, now, used, event);
}

/* Whether an open watch waits for RF_EV_WATCH_SEND on this connection (rule 4). */
static bool to_watch_again(const rf_peer *peer, const watch *w) {
    return can_watch(peer) && w->used && w->sent_on != peer->connection &&
           w->asked_on != peer->connection;
}

/* Whether an open request waits for RF_EV_RESEND on this connection. */
static bool to_resend(const rf_peer *peer, const request *r) {
    return peer->link == LINK_READY && drops_repeats(peer) && r->used && !r->stopping &&
           r->sent_on != peer->connection && r->asked_on != peer->connection &&
           (r->total == 0 || (takes_chunks(peer) && !r->stream));
}

/* Queues the STOPs that waited for this connection. Without room, a later call goes on. */
static void send_stops(rf_peer *peer) {
    if (peer->link != LINK_READY) {
        return;
    }
    bool accepts = (peer->capabilities & RF_CAP_STOP) != 0;
    for (uint32_t i = 0; i < peer->config.max_requests; i++) {
        request *r = &peer->requests[i];
        if (!r->used || !r->stopping) {
            continue;
        }
        rf_header frame = {.kind = RF_STOP, .id = r->id};
        if (accepts && !queue(peer, &frame)) {
            return;
        }
        r->used = false;
    }
}

static uint64_t forget_at(const rf_ids *ids, const taken *t) {
    return add(t->deadline, ids->keep_ms);
}

void rf_poll(rf_peer *peer, uint64_t now, rf_event *event) {
    *event = (rf_event){.kind = RF_EV_NONE};
    if (handshake_is_late(peer, now)) {
        (void)close_link(peer, RF_ERR_HANDSHAKE, event);
        return;
    }
    advance_count(peer, now);
    if (peer->link_check && peer->link == LINK_READY && peer->silent_count > limit_ms(peer)) {
        (void)close_link(peer, RF_ERR_SILENT, event);
        return;
    }
    /* PINGs start with the CLOCK: the other side can be ready before this one is (rule 2). */
    if (peer->link_check && (peer->link == LINK_CLOCK || peer->link == LINK_READY) &&
        now >= peer->ping_due_at) {
        queue_ping(peer, now);
    }
    for (uint32_t i = 0; i < peer->config.max_requests; i++) {
        request *r = &peer->requests[i];
        if (r->used && now >= r->deadline) {
            if (r->stopping) {
                r->used = false; /* the replier cancelled it at the deadline */
                continue;
            }
            finish(r, RF_EXPIRED, event);
            return;
        }
    }
    send_stops(peer);
    for (uint32_t i = 0; i < peer->config.max_requests; i++) {
        request *r = &peer->requests[i];
        if (to_resend(peer, r)) {
            r->asked_on = peer->connection;
            event->kind = RF_EV_RESEND;
            event->id = r->id;
            event->deadline = r->deadline;
            return;
        }
    }
    for (uint32_t i = 0; i < peer->config.max_watches; i++) {
        watch *w = &peer->watches[i];
        if (to_watch_again(peer, w)) {
            w->asked_on = peer->connection;
            event->kind = RF_EV_WATCH_SEND;
            event->id = w->id;
            return;
        }
    }
    /* Rule C8: at the deadline the bytes of a body are dropped. */
    for (uint32_t i = 0; i < peer->ids->body_capacity; i++) {
        body *b = &peer->ids->bodies[i];
        if (!b->used || now < b->deadline) {
            continue;
        }
        taken *t = find_taken(peer, &b->id);
        if (t != NULL && t->arriving) {
            event->kind = RF_EV_BODY_DROPPED;
            event->id = b->id;
            give_up_body(peer->ids, t);
            return;
        }
        b->used = false; /* complete: only its last ACK was still due */
    }
    /* Only ended ids are in the heap: a handler that never ends keeps its id (rule 7). */
    if (peer->ids->timed > 0) {
        const taken *first = &peer->ids->slots[peer->ids->times[0]];
        if (now >= forget_at(peer->ids, first)) {
            event->kind = RF_EV_FORGOT;
            event->id = first->id;
            forget_first(peer->ids);
            return;
        }
    }
}

static uint64_t earlier(uint64_t a, uint64_t b) { return a < b ? a : b; }

uint64_t rf_next_time(const rf_peer *peer) {
    uint64_t next = UINT64_MAX;
    if (peer->link == LINK_PREFACE || peer->link == LINK_CLOCK) {
        next = add(peer->connected_at, add(peer->config.handshake_ms, 1));
    }
    if (peer->link_check && (peer->link == LINK_CLOCK || peer->link == LINK_READY)) {
        /* Wake at least once per step to advance the silence count. */
        next = earlier(next, add(peer->last_now, step_ms(peer)));
    }
    if (peer->link_check && (peer->link == LINK_CLOCK || peer->link == LINK_READY) &&
        peer->ping_due_at > peer->last_now) {
        /* Wake when the next PING is due. One that is overdue waits for the next step. */
        next = earlier(next, peer->ping_due_at);
    }
    for (uint32_t i = 0; i < peer->config.max_requests; i++) {
        const request *r = &peer->requests[i];
        if (r->used) {
            bool now = to_resend(peer, r) || (r->stopping && peer->link == LINK_READY);
            next = earlier(next, now ? 0 : r->deadline);
        }
    }
    if (peer->ids->timed > 0) {
        next = earlier(next, forget_at(peer->ids, &peer->ids->slots[peer->ids->times[0]]));
    }
    for (uint32_t i = 0; i < peer->config.max_watches; i++) {
        if (to_watch_again(peer, &peer->watches[i])) {
            next = 0;
        }
    }
    for (uint32_t i = 0; i < peer->ids->body_capacity; i++) {
        if (peer->ids->bodies[i].used) {
            next = earlier(next, peer->ids->bodies[i].deadline);
        }
    }
    return next;
}

uint16_t rf_capabilities(const rf_peer *peer) { return peer->capabilities; }

uint32_t rf_stops_waiting(const rf_peer *peer) {
    uint32_t waiting = 0;
    for (uint32_t i = 0; i < peer->config.max_requests; i++) {
        waiting += peer->requests[i].used && peer->requests[i].stopping;
    }
    return waiting;
}
