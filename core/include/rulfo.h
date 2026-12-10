/* rulfo: wire format version 1 (docs/wire-format.md) and the rules of docs/operations.md.
 *
 * Two parts: the frame codec, and rf_peer, which holds the state for one remote party.
 * The functions do no I/O, read no clock and allocate no memory. The caller moves the bytes,
 * passes the time and gives the memory.
 */
#ifndef RULFO_H
#define RULFO_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define RF_VERSION 1
#define RF_PREFACE_SIZE 8
#define RF_HEADER_SIZE 32

/* The default for the largest `length` (key plus body) a peer accepts. */
#define RF_DEFAULT_MAX_LENGTH (16u * 1024u * 1024u)

/* Capability bit of the preface: this peer drops repeated request ids. */
#define RF_CAP_DROPS_REPEATS 0x0001u
/* Capability bit of the preface: this peer sends PING frames and accepts them. */
#define RF_CAP_LINK_CHECK 0x0002u
/* Capability bit of the preface: this peer holds values: it accepts WATCH and UNWATCH. */
#define RF_CAP_VALUES 0x0004u
/* Capability bit of the preface: this peer accepts STOP. */
#define RF_CAP_STOP 0x0008u

#define RF_REQUEST_REPEAT 0x01u
#define RF_REPLY_ERROR 0x01u
#define RF_END_NO_HANDLER 0x01u
#define RF_END_BUSY 0x02u
#define RF_VALUE_NONE 0x01u    /* the key has no value */
#define RF_VALUE_REFUSED 0x02u /* the watch is over */
#define RF_VALUE_CURRENT 0x04u /* datagrams only: the watcher has this version, no body */

/* Chunks: see "Large bodies in chunks" below. A peer announces the capability bit only with
 * max_bodies above 0, which is not the default. */
#define RF_CAP_CHUNKS 0x0010u
#define RF_REQUEST_CHUNKED 0x02u /* the body is an offer: the whole body follows in DATA */
#define RF_REPLY_CHUNKED 0x02u   /* the same for a reply */
#define RF_END_TOO_LARGE 0x04u   /* refused: the offered body is above the limit */
#define RF_BODY_REPLY 0x01u      /* DATA and ACK: of a reply body, not of the request body */
/* The body of an offer: the total length and the tag of the body, 8 bytes each. */
#define RF_OFFER_SIZE 16
/* The longest body of one DATA. */
#define RF_CHUNK_MAX (256u * 1024u)
/* How many bytes of a body can be sent beyond the last ACK. */
#define RF_WINDOW (1024u * 1024u)
/* RF_EV_BODY_DATA: these are the last bytes of the body. */
#define RF_BODY_LAST 0x01u
/* Streams: a body whose length is not known when it starts, such as live audio. The offer has
 * RF_TOTAL_UNKNOWN as its total. A peer announces RF_CAP_STREAMS whenever it announces
 * RF_CAP_CHUNKS. See "Bodies of unknown length" below. */
#define RF_CAP_STREAMS 0x0040u
#define RF_TOTAL_UNKNOWN UINT64_MAX
#define RF_DATA_LAST 0x02u /* DATA: the end of a body of unknown length. The frame may be empty */
#define RF_ACK_DONE 0x02u  /* ACK: the whole body of unknown length was taken */

typedef enum {
    RF_OK = 0,
    RF_NEED_MORE,      /* not an error: call again with more bytes */
    RF_ERR_SPACE,      /* the output buffer is too small */
    RF_ERR_MAGIC,      /* the preface does not start with RULF */
    RF_ERR_VERSION,    /* a version this library does not implement */
    RF_ERR_RESERVED,   /* a non-zero reserved byte */
    RF_ERR_LENGTH,     /* key plus body is above the largest accepted */
    RF_ERR_KEY_LENGTH, /* the key length is above `length` or above 65535 */
    RF_ERR_KIND,       /* unknown kind */
    RF_ERR_FLAGS,      /* unknown flag, or flags that exclude each other */
    RF_ERR_KEY,        /* a key that is not UTF-8, or is on a kind without one, or is missing */
    RF_ERR_BODY,       /* a body on a kind without one, or on a VALUE with a flag */
    RF_ERR_ARGUMENT,   /* an argument that the kind and its flags do not allow */
    RF_ERR_ID,         /* CLOCK with an id that is not zero */
    RF_WOULD_BLOCK,    /* not an error: take the bytes of rf_output, then call again */
    RF_ERR_HANDSHAKE,  /* the CLOCK is late, repeated, or another frame came before it */
    RF_ERR_STATE,      /* the call is not valid now */
    RF_ERR_CONFIG,     /* a setting that is out of range */
    RF_ERR_MEMORY,     /* the memory is too small or not aligned */
    RF_ERR_NOT_READY,  /* no connection, or its handshake is not done */
    RF_ERR_FULL,       /* too many open requests, or too many open watches */
    RF_ERR_EXPIRED,    /* the deadline has passed */
    RF_ERR_UNKNOWN_ID, /* no request with this id was taken, or it is forgotten */
    RF_OFFLINE,        /* not an error: recorded; keep the body, send nothing */
    RF_DROPPED,        /* not an error: send nothing. A refusal that is not sent, or a frame of a
                          request that the other side stopped */
    RF_ERR_SILENT,     /* the other side sent nothing for longer than the limit */
    RF_ERR_WATCH,      /* a WATCH with an id that is watched on this connection */
    RF_ERR_CHUNK,      /* a DATA or an ACK that does not fit the body and its ACKs */
    RF_BODY_WAIT       /* not an error: no chunk can be sent before another ACK */
} rf_status;

typedef enum {
    RF_REQUEST = 0x01,
    RF_REPLY = 0x02,
    RF_END = 0x03,
    RF_CLOCK = 0x04,
    RF_PING = 0x05,
    RF_STOP = 0x06,
    RF_WATCH = 0x10,
    RF_VALUE = 0x11,
    RF_UNWATCH = 0x12,
    RF_DATA = 0x13,
    RF_ACK = 0x14
} rf_kind;

/* Bytes the caller owns. `ptr` may be NULL when `len` is 0. */
typedef struct {
    const uint8_t *ptr;
    size_t len;
} rf_bytes;

typedef struct {
    uint8_t bytes[16];
} rf_id;

typedef struct {
    uint8_t kind; /* an rf_kind */
    uint8_t flags;
    rf_id id;
    /* REQUEST: the deadline, in milliseconds on the requester's clock. REPLY: its number.
     * END: replies sent. CLOCK: the sender's clock in milliseconds. PING: the sender's ping time
     * in milliseconds. VALUE: the version. STOP, WATCH and UNWATCH: 0. DATA: where its bytes start
     * in the body. ACK: how many bytes of the body are held, from the first one. */
    uint64_t argument;
    rf_bytes key;
    rf_bytes body;
} rf_frame;

/* The 32 bytes before the key and the body. */
typedef struct {
    uint8_t kind; /* an rf_kind */
    uint8_t flags;
    rf_id id;
    uint64_t argument; /* as in rf_frame */
    size_t key_len;
    size_t body_len;
} rf_header;

/* Writes the 8 bytes each side sends before its first frame. */
void rf_preface_encode(uint16_t capabilities, uint8_t out[RF_PREFACE_SIZE]);

/* Reads the preface of the other side from the first RF_PREFACE_SIZE bytes of `in`.
 * Returns RF_NEED_MORE when `len` is smaller. `capabilities` is set only on RF_OK and keeps
 * the bits this library does not know. */
rf_status rf_preface_decode(const uint8_t *in, size_t len, uint16_t *capabilities);

/* Reads a header from the start of `in`, for a caller that streams or skips the key and body.
 *
 * RF_OK: `header` is set. The key and the body are the next `key_len` and `body_len` bytes. The
 * key is not checked: pass it to rf_key_check.
 * RF_NEED_MORE: `len` is below RF_HEADER_SIZE. `header` is not changed.
 * Any other status is a protocol error. `header` is not changed. A `length` above `max_length`
 * is refused after 4 bytes. */
rf_status rf_header_decode(const uint8_t *in, size_t len, uint32_t max_length, rf_header *header);

/* Writes the RF_HEADER_SIZE bytes of `header`. The caller sends the key and the body after them.
 * The key is not checked. On any status other than RF_OK nothing is written. */
rf_status rf_header_encode(const rf_header *header, uint32_t max_length,
                           uint8_t out[RF_HEADER_SIZE]);

/* RF_OK when `key` is well-formed UTF-8, an empty key included. RF_ERR_KEY otherwise. */
rf_status rf_key_check(rf_bytes key);

/* Reads one frame from the start of `in`. `max_length` is the largest key plus body accepted.
 *
 * RF_OK: `frame` is set, its key and body point into `in`, and `size` is the bytes it used. The
 * key and the body are valid while the caller does not change `in`.
 * RF_NEED_MORE: `size` is the number of bytes needed, as far as the input tells: the header
 * size, then the size of the whole frame. `frame` is not changed.
 * Any other status is a protocol error: close the connection. `frame` and `size` are not changed.
 * A `length` above `max_length` is refused after 4 bytes, a bad header after RF_HEADER_SIZE
 * bytes, and a bad key as soon as the whole key arrived: none of them waits for the body. */
rf_status rf_frame_decode(const uint8_t *in, size_t len, uint32_t max_length, rf_frame *frame,
                          size_t *size);

/* Writes one frame to `out`, which must not overlap the key or the body.
 *
 * RF_OK: `size` is the bytes written. RF_ERR_SPACE: `size` is the bytes needed.
 * A frame that rf_frame_decode would refuse is refused with the same status.
 * On any status other than RF_OK nothing is written to `out`. */
rf_status rf_frame_encode(const rf_frame *frame, uint32_t max_length, uint8_t *out, size_t cap,
                          size_t *size);

/* ---- Datagrams ----------------------------------------------------------------------------
 *
 * The bytes of `latest` over UDP (docs/wire-format.md, "Datagrams"): 16 bytes of preface, then one
 * frame of 32 bytes, a key and a body. The functions hold no state: they read no clock and send
 * nothing. Any status other than RF_OK means that the datagram is dropped, with no reply. */

#define RF_DGRAM_PREFACE_SIZE 16
#define RF_DGRAM_MAX_SIZE 1200
/* The most that a key and a body use together. */
#define RF_DGRAM_MAX_LENGTH (RF_DGRAM_MAX_SIZE - RF_DGRAM_PREFACE_SIZE - RF_HEADER_SIZE)

/* The version of a value: the holder's start, then the count within that start. A later start is
 * newer, whatever the count. Both 0 means that no value was taken. */
typedef struct {
    uint64_t epoch;
    uint64_t count;
} rf_version;

typedef struct {
    uint8_t kind; /* RF_WATCH, RF_VALUE or RF_UNWATCH */
    uint8_t flags;
    rf_id id; /* the watch id */
    /* VALUE: the holder's start. WATCH and UNWATCH: the watcher's session. Never 0. */
    uint64_t epoch;
    uint64_t count;  /* VALUE: the count of the version */
    rf_version have; /* WATCH: the version that the watcher has */
    rf_bytes key;    /* WATCH only */
    rf_bytes body;   /* VALUE only: the value */
} rf_dgram;

/* Reads one datagram. `key` and `body` of `out` point into `in`. `out` is set only on RF_OK.
 * RF_ERR_LENGTH: shorter than 48 bytes, longer than RF_DGRAM_MAX_SIZE, or `length` is not the
 * rest of the datagram. RF_ERR_MAGIC, RF_ERR_VERSION, RF_ERR_RESERVED: the preface. RF_ERR_ARGUMENT:
 * epoch 0, or an argument that the kind does not allow. The other statuses are as for frames. */
rf_status rf_dgram_decode(const uint8_t *in, size_t len, rf_dgram *out);

/* Writes one datagram to `out`. RF_OK: `size` is the bytes written. RF_ERR_SPACE: `size` is the
 * bytes needed. RF_ERR_LENGTH: key and body are above RF_DGRAM_MAX_LENGTH. A WATCH has no `body`
 * and no `count`, a VALUE has no `key`, an UNWATCH has none of the three: any of them is refused,
 * not ignored. `have` is read for a WATCH only. A datagram that
 * rf_dgram_decode would refuse is refused with the same status. Nothing is written otherwise. */
rf_status rf_dgram_encode(const rf_dgram *datagram, uint8_t *out, size_t cap, size_t *size);

typedef enum {
    RF_TAKE_DROP,    /* not newer: drop it */
    RF_TAKE_NEW,     /* a newer version: take it and answer with it */
    RF_TAKE_CURRENT, /* the holder says that the watcher is up to date */
    RF_TAKE_REFUSED  /* the holder ended the watch */
} rf_take;

/* What a watcher does with a decoded VALUE (rules N1 and N3). `have` is the version that it took
 * last. `newest` is the newest start that it read in any datagram of the watch, taken or not: the
 * caller raises it to `value->epoch` after each call. A VALUE with an older start is dropped. A
 * refused VALUE has count 0: only its start is compared. */
rf_take rf_dgram_take(rf_version have, uint64_t newest, const rf_dgram *value);

/* ---- One remote party ------------------------------------------------------------------
 *
 * An rf_peer holds what outlives a connection, and at most one connection at a time. Every
 * `now` is milliseconds on one clock that never goes back, does not jump and counts the time
 * the machine is suspended (rule 14 in docs/operations.md).
 *
 * Use, for each connection:
 *   1. rf_connected.
 *   2. Send what rf_output gives, now and after every other call. Send it before the bytes of
 *      a header that a later call gives. See "Frames of the core" below.
 *   3. Pass received bytes to rf_input until it returns RF_NEED_MORE.
 *   4. Call rf_poll until it gives RF_EV_NONE, again at rf_next_time. Also without a
 *      connection: requests expire there.
 *   5. On RF_EV_CLOSE, or when the transport ends: rf_disconnected. Read nothing more from it.
 *
 * With the link check (ping_ms above 0), rf_poll gives RF_EV_CLOSE with RF_ERR_SILENT when the
 * other side is silent. Every byte passed to rf_input counts as heard: call it again with the
 * same bytes only after RF_WOULD_BLOCK or when new bytes follow them. A pause of the caller
 * adds at most one step to the silence count, so call rf_poll at rf_next_time.
 *
 * The core keeps no key and no body. A call that fails changes nothing.
 *
 * Frames of the core. rf_connected, rf_input and rf_poll can queue bytes that the core made:
 * the preface, the CLOCK, a PING, a STOP that waited for a connection, a busy END, and the VALUE
 * that refuses a watch. No event and no status says so. After every call of these three, call rf_output until it returns 0 and
 * give the bytes to the transport, also when the host has nothing of its own to send. A host
 * that takes them only before its next header leaves the other side without its refusal or its
 * PING: a refused watcher then waits for a value for ever. rf_output can be called with any
 * `cap`: a frame taken in pieces is still one frame on the wire, so send the pieces in order
 * and put nothing between them. While bytes wait, a call that writes a header returns
 * RF_WOULD_BLOCK.
 *
 * Frames must not interleave on the wire. Hold one write lock from the call that writes a header
 * until the last byte of its key and body is written, and send what rf_output gives only under
 * that lock: rf_input can queue a frame while another is half written.
 *
 * Read rf_next_time again after every call: a call can move it earlier.
 *
 * One rf_peer stands for one remote party and holds the ids that party sent. Every copy of an
 * id must reach the same store of ids, over all connections and all processes of that party: a
 * copy that reaches another store runs again. An accepting side therefore finds the rf_peer of
 * a new connection by its own means, for example the authenticated name of the caller. A party
 * with several connections at a time has one rf_peer for each, and one rf_ids that they share
 * (see "A store of ids for several peers").
 */

typedef struct rf_peer rf_peer;
typedef struct rf_ids rf_ids;

typedef struct {
    uint32_t max_length;      /* largest key plus body accepted */
    uint32_t max_out;         /* bytes of core-made frames that can wait, at least 40, and 72
                                 with the link check */
    uint32_t handshake_ms;    /* longest wait for the other CLOCK */
    uint32_t keep_ms;         /* how long an id is kept after its deadline, >= handshake_ms */
    uint32_t max_requests;    /* open requests this side can have */
    /* Request ids this side can keep as the replier. An id stays until its deadline plus
     * keep_ms, so new requests above max_ids / (deadline + keep_ms) per second are refused as
     * busy: 4096 ids, 10 s deadlines and 60 s keep allow 58 per second. At most 2^30. A slot is
     * at most 56 bytes and its index at most 20 more. The time of a call does not grow with
     * max_ids, except for rf_peer_init. */
    uint32_t max_ids;
    uint32_t max_deadline_ms; /* a request with a deadline further away is refused */
    /* Link check (docs/operations.md): 0 disables it. When > 0, silent_ms must also be > 0. */
    uint32_t ping_ms;         /* how often to send a PING. 0, the default: no link check */
    uint32_t silent_ms;       /* silence limit; must be >= 1 when ping_ms > 0 */
    /* latest (docs/operations.md). A slot is at most 56 bytes, and calls take time in
     * proportion to the two numbers. */
    uint32_t max_watches;     /* watches this side can have open. 64 by default. 0: none */
    /* Watches this side keeps for the other party, on one connection. 64 by default. 0: the
     * preface has no RF_CAP_VALUES, and a WATCH or an UNWATCH is a protocol error. */
    uint32_t max_watched;
    /* Bodies in chunks that this side can receive at a time. 0, the default: no chunks, the
     * preface has no RF_CAP_CHUNKS, and every frame of chunks is a protocol error. Above 0 this
     * side also sends them. A slot is at most 96 bytes, and calls take time in proportion to
     * the number. */
    uint32_t max_bodies;
} rf_config;

typedef enum {
    RF_EV_NONE = 0,
    RF_EV_READY,   /* the other CLOCK arrived: the connection can be used */
    RF_EV_CLOSE,   /* close the transport and call rf_disconnected; `status` says why */
    RF_EV_REPLY,   /* a reply to a request: `id`, `number`, `flags`, `body` */
    RF_EV_OUTCOME, /* a request ended: `id`, `outcome`, `number` replies arrived */
    RF_EV_RESEND,  /* send this open request again: rf_request with `id`, `deadline`, repeat 1 */
    /* Run this: `id`, `key`, `body`, `deadline`, `flags`. Every one needs rf_end or rf_refuse,
     * also after the deadline or a failed handler: until then the id holds a slot. */
    RF_EV_REQUEST,
    /* `id` came again, marked, on a new connection: see rf_reply_again. `number` replies and
     * `ended` say what was sent when the copy was read. Given once for each connection. */
    RF_EV_REPEAT,
    RF_EV_FORGOT,  /* `id` is forgotten: the stored replies can be freed */
    /* Watcher: send the open watch `id` on this connection: rf_watch with `id` and its key.
     * Given once for each connection, and only when the other side holds values. */
    RF_EV_WATCH_SEND,
    /* Watcher: a value of the watch `id`. `number` is the version, `flags` is RF_VALUE_NONE or
     * 0, `body` is the value. The first one of a connection can have any version. After it,
     * each one has a higher version than the one before. */
    RF_EV_VALUE,
    /* Watcher: the holder refused the watch `id`. Its slot is free. Do not call rf_watch with
     * `id` again, on this connection or on a later one (rule 13). */
    RF_EV_WATCH_ENDED,
    /* Holder: the other side watches `key` with `id`. Mark the watch as due and answer it
     * with rf_value, also when nothing changed (rule 5), or end it with rf_watch_refuse. */
    RF_EV_WATCH,
    RF_EV_UNWATCH, /* Holder: the watch `id` is over. Its slot is free */
    /* The requester of `id` stopped waiting: cancel the handler, then call rf_end. From now on
     * rf_reply and rf_end return RF_DROPPED for `id` and nothing of it is sent (rule 18). The id
     * stays kept. Given once, and only for a request that was taken and has no end. */
    RF_EV_STOP,
    /* Replier: a request whose body comes in chunks: `id`, `key`, `deadline`, `flags`, `total`
     * bytes of body, of which the caller has `number` already. With `number` 0 start the body
     * anew and drop what an earlier event of `id` gave. Given again on each connection that
     * offers it, until the body is complete. Refuse it with rf_refuse, or wait for its bytes. */
    RF_EV_BODY_START,
    /* Replier: bytes of that body: `id`, `body`, which starts at `number` of `total`. With
     * RF_BODY_LAST in `flags` the body is complete: from then on the id is a taken request like
     * one of RF_EV_REQUEST, and needs rf_end or rf_refuse. Call rf_body_taken for the bytes. */
    RF_EV_BODY_DATA,
    /* Requester: the other side has taken `number` of the `total` bytes of the open request
     * `id`. Call rf_body_next until it returns RF_BODY_WAIT. */
    RF_EV_BODY_ACK,
    /* Replier: the body of `id` is over before it was complete: its deadline passed, or its
     * requester stopped. Drop its bytes. Call nothing for the id. */
    RF_EV_BODY_DROPPED
} rf_event_kind;

typedef enum {
    RF_COMPLETED = 0,
    RF_BUSY,      /* refused: it did not run */
    RF_EXPIRED,   /* the deadline passed first: it may have run */
    RF_UNROUTABLE /* no handler for the key: it did not run */
} rf_outcome;

/* What happened. Only the fields named at the kind are set. `key` and `body` point into the
 * `in` of rf_input and are valid until the caller changes those bytes. */
typedef struct {
    uint8_t kind;    /* an rf_event_kind */
    /* REPLY: RF_REPLY_ERROR or 0. REQUEST and BODY_START: RF_REQUEST_REPEAT or 0. VALUE:
     * RF_VALUE_NONE or 0. BODY_DATA: RF_BODY_LAST or 0. OUTCOME: RF_END_TOO_LARGE when the
     * other side refused the body as too large (the outcome is then RF_BUSY), or 0 */
    uint8_t flags;
    uint8_t outcome; /* an rf_outcome */
    uint8_t ended;   /* REPEAT: not 0 when the end was sent */
    rf_status status;
    rf_id id;
    uint64_t number;
    uint64_t deadline; /* on the caller's clock */
    rf_bytes key;
    rf_bytes body;
    uint64_t total; /* BODY_START, BODY_DATA and BODY_ACK: the length of the whole body */
} rf_event;

/* The default settings: 16 MiB, 1024 bytes, 5 s, 60 s, 64 requests, 4096 ids, 1 hour, no link
 * check, 64 watches and 64 watches kept for the other party. */
void rf_config_default(rf_config *config);

/* The bytes of memory a peer with `config` needs. 0 when a setting is out of range. */
size_t rf_peer_size(const rf_config *config);

/* Makes a peer in `memory`, which must be aligned as malloc aligns and stay valid while the
 * peer is used. RF_ERR_CONFIG or RF_ERR_MEMORY: `peer` is not set. */
rf_status rf_peer_init(void *memory, size_t len, const rf_config *config, rf_peer **peer);

/* ---- A store of ids for several peers -----------------------------------------------------
 *
 * For one remote party with several connections at a time, for example several processes with one
 * name. Every peer of the store knows the ids that any of them took: a copy that comes to
 * another connection does not run again, and a marked one gives RF_EV_REPEAT there.
 *
 * Share a store only between peers of one party. A party that sends an id of another one, marked,
 * gets the stored replies of that request, can stop its handler with a STOP, and, when it sends
 * the id first, makes the real request be dropped.
 *
 *   - Use one thread, or one lock, for all peers of a store and the store.
 *   - Call rf_reply, rf_end and rf_refuse on the peer that brought the newest copy of the id: the
 *     one that gave its RF_EV_REQUEST, or its last RF_EV_REPEAT. The requester reads nothing
 *     from the older connection.
 *   - RF_EV_FORGOT and RF_EV_REPEAT can come from any peer of the store: keep the stored replies
 *     next to the store, not next to a peer.
 *   - Dropping a peer keeps the ids. The store must stay valid while a peer uses it. A handler
 *     of a dropped peer can end through another one.
 */

/* The bytes of memory a store with config->max_ids ids and config->max_bodies bodies needs.
 * Only those two, keep_ms and handshake_ms are read. 0 when one is out of range. */
size_t rf_ids_size(const rf_config *config);

/* Makes an empty store in `memory`, as rf_peer_init makes a peer. */
rf_status rf_ids_init(void *memory, size_t len, const rf_config *config, rf_ids **ids);

/* rf_peer_init for a peer that keeps its ids in `ids`. config->max_ids and config->max_bodies
 * must be 0 (the store has both), and config->keep_ms the one of the store: RF_ERR_CONFIG
 * otherwise. RF_ERR_MEMORY also for no store. */
rf_status rf_peer_init_shared(void *memory, size_t len, const rf_config *config, rf_ids *ids,
                              rf_peer **peer);

/* Starts a connection. A connection that was open is forgotten, with the watches that were kept
 * for the other party. */
void rf_connected(rf_peer *peer, uint64_t now);

/* Ends the connection. Bytes not yet taken from rf_output are dropped. The watches that were
 * kept for the other party are forgotten (rule 4 of latest), also after RF_EV_CLOSE. The open
 * watches of this side stay: mark their values as not live (rule 11). */
void rf_disconnected(rf_peer *peer);

/* Reads at most one frame (or the preface) from `in`.
 *
 * RF_OK: `used` bytes are consumed and `event` says what happened, often RF_EV_NONE. Pass the
 * remaining bytes again.
 * RF_NEED_MORE: nothing is consumed. Add bytes after these and call again.
 * RF_WOULD_BLOCK: nothing is consumed. Take the bytes of rf_output and call again.
 * A request that this side cannot accept is refused as busy by the core, without an event.
 * A WATCH above max_watched is refused in the same way, with a VALUE marked refused (rule 13
 * of latest). Both are bytes for rf_output, and both can give RF_WOULD_BLOCK.
 * RF_ERR_STATE: there is no open connection.
 * Any other status is a protocol error: `event` is RF_EV_CLOSE and the connection is over. */
rf_status rf_input(rf_peer *peer, const uint8_t *in, size_t len, uint64_t now, size_t *used,
                   rf_event *event);

/* Starts a request, or sends an open one again. Writes its header: the caller sends the header,
 * then `key.len` bytes of the key and `body_len` bytes of the body. The outcome comes later as
 * RF_EV_OUTCOME, once.
 *
 * `deadline` is on the caller's clock. `repeat` is not 0 when an earlier copy of `id` was sent
 * and has no end: for an RF_EV_RESEND, and for a copy that another process sent. `id` is 16
 * bytes that no other request uses.
 *
 * RF_ERR_NOT_READY: no connection that can be used. With no earlier copy, the caller can report
 * the request as unroutable.
 * RF_WOULD_BLOCK: take the bytes of rf_output first.
 * RF_ERR_EXPIRED, RF_ERR_FULL, and a codec status for a bad key or length.
 * RF_ERR_STATE: `id` already has a copy without an end on this connection; or it is open and
 * `repeat` is 0 or the deadline differs; or `repeat` is set and the other side does not drop
 * repeated ids; or `id` was stopped and its STOP still waits for a connection (see rf_stop). */
rf_status rf_request(rf_peer *peer, rf_id id, rf_bytes key, size_t body_len, uint64_t deadline,
                     int repeat, uint64_t now, uint8_t header[RF_HEADER_SIZE]);

/* Stops waiting for an open request: its slot is free, and no outcome and no reply is given for
 * it. Nothing is sent, so the replier may run it to its end, and `id` must not be used again.
 * Valid with and without a connection. RF_OK, or RF_ERR_UNKNOWN_ID when `id` is not open. */
rf_status rf_abandon(rf_peer *peer, rf_id id);

/* rf_abandon, and tells the replier, which cancels the handler (rules 17 and 18). Call it only
 * for an id that no other process sends, now or later: a process that hands a request over to
 * another one calls rf_abandon. A STOP has no answer, and it can be lost with its connection.
 *
 * RF_OK: the wait is over. `header` is a STOP: send it. It is written also when the copy went
 * on an earlier connection: the replier can still run it.
 * RF_OFFLINE: the wait is over, send nothing now. Without a connection that can be used, the
 * core keeps the id and rf_poll queues the STOP on a later connection, when that one is before
 * the deadline and its side accepts STOP. The slot is free after that, and rf_request takes it
 * sooner when it needs one. A side that does not accept STOP (no RF_CAP_STOP in its preface)
 * gets none.
 * RF_WOULD_BLOCK: the request is still open; take the bytes of rf_output and call again.
 * RF_ERR_UNKNOWN_ID: `id` is not open. */
rf_status rf_stop(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]);

/* The replier side. After RF_EV_REQUEST, the caller sends any number of replies and then one
 * end, or refuses. Each call writes a header; the caller sends it, then `body_len` bytes.
 *
 * rf_reply and rf_end return RF_OFFLINE without a connection that can be used: the core counted
 * the frame, the caller keeps the body for rf_reply_again and sends nothing now.
 * RF_ERR_UNKNOWN_ID, RF_ERR_STATE after the end, RF_WOULD_BLOCK (take the bytes of rf_output
 * first; nothing is counted), and a codec status for a bad flag or length.
 *
 * After RF_EV_STOP both return RF_DROPPED: send nothing. rf_reply counts nothing. rf_end ends
 * the request, so the id can be forgotten after its keep time. */
rf_status rf_reply(rf_peer *peer, rf_id id, size_t body_len, uint8_t flags,
                   uint8_t header[RF_HEADER_SIZE]);
rf_status rf_end(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]);

/* Refuses a request instead of running it, with RF_END_BUSY or RF_END_NO_HANDLER, before any
 * reply, and with RF_END_TOO_LARGE for a body in chunks that is not complete. The core forgets
 * the id, and the bytes of its body that come later are dropped.
 * RF_OK: send the header.
 * RF_DROPPED: send nothing. The copy was marked as sent again, or the connection that brought
 * it has ended (rule 11). Also after RF_EV_STOP: then the core does not forget the id. It ends
 * the request and keeps the id, as rf_end does (rule 18).
 * RF_ERR_UNKNOWN_ID, RF_ERR_STATE after a reply or the end, RF_ERR_FLAGS, RF_WOULD_BLOCK. */
rf_status rf_refuse(rf_peer *peer, rf_id id, uint8_t end_flag, uint8_t header[RF_HEADER_SIZE]);

/* After RF_EV_REPEAT, to send stored replies again, or send nothing. Keep each body when
 * rf_reply is called. To replay: take the write lock; call rf_reply_again for number 0, 1, 2 and
 * so on until it returns RF_ERR_STATE; then call rf_end_again, which returns RF_ERR_STATE when
 * there is no end yet. Do not stop at the `number` of the event: a reply or the end can be sent
 * between the event and the replay, and the requester drops it then.
 * RF_ERR_NOT_READY, RF_ERR_UNKNOWN_ID, RF_ERR_STATE for a number or an end that was never sent
 * and for a request that was stopped, RF_WOULD_BLOCK, and a codec status. RF_EV_REPEAT is not
 * given for a request that was stopped. */
rf_status rf_reply_again(rf_peer *peer, rf_id id, uint64_t number, size_t body_len,
                         uint8_t flags, uint8_t header[RF_HEADER_SIZE]);
rf_status rf_end_again(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]);

/* ---- Large bodies in chunks -------------------------------------------------------------
 *
 * With max_bodies above 0 on both sides, a requester can send a body of any length in DATA
 * frames of at most RF_CHUNK_MAX bytes, so other frames go between them, and the transfer goes
 * on after a reconnect (docs/model.md, chunks). Replies are not sent in chunks yet: a REPLY with
 * RF_REPLY_CHUNKED, and a DATA or an ACK of a reply, are protocol errors.
 *
 * The requester:
 *   1. rf_request_chunked offers the body. It is a request like any other: its outcome comes as
 *      RF_EV_OUTCOME, and rf_stop and rf_abandon work on it.
 *   2. At RF_EV_BODY_ACK, call rf_body_next until it returns RF_BODY_WAIT. Send each header and
 *      the bytes it names. Keep the whole body until the outcome: a replier that restarted asks
 *      for it from the first byte.
 *   3. At RF_EV_RESEND, call rf_request_chunked again with the same total and tag.
 *
 * The replier:
 *   1. RF_EV_BODY_START: get room for `total` bytes, or refuse.
 *   2. RF_EV_BODY_DATA: copy the bytes. When they are stored, call rf_body_taken. The requester
 *      sends at most RF_WINDOW bytes beyond what was taken.
 *   3. After rf_body_taken, call rf_output: the core writes the ACK there.
 *   4. After RF_BODY_LAST, answer as for RF_EV_REQUEST. The key is the one of
 *      RF_EV_BODY_START.
 */

/* rf_request for a body of `total` bytes, above 0, that goes in chunks. `tag` names the body:
 * use another one for another body under the same id, as after a restart of this process.
 *
 * RF_OK: send `header`, then the key, then the RF_OFFER_SIZE bytes of `offer`.
 * RF_ERR_STATE: also when the other side takes no chunks (check rf_capabilities for
 * RF_CAP_CHUNKS and this side's max_bodies), or `id` is open with another total or tag, or
 * with an inline body. RF_ERR_BODY: `total` is 0. Otherwise as rf_request. */
rf_status rf_request_chunked(rf_peer *peer, rf_id id, rf_bytes key, uint64_t total, uint64_t tag,
                             uint64_t deadline, int repeat, uint64_t now,
                             uint8_t header[RF_HEADER_SIZE], uint8_t offer[RF_OFFER_SIZE]);

/* Writes the header of the next DATA of the open request `id`. The caller sends it, then the
 * `len` bytes of the body that start at `offset`. `len` is at most `cap`, RF_CHUNK_MAX and
 * max_length.
 *
 * RF_BODY_WAIT: nothing can be sent now. All bytes were sent, or RF_WINDOW bytes are not yet
 * acknowledged, or no RF_EV_BODY_ACK came on this connection.
 * RF_ERR_NOT_READY, RF_ERR_UNKNOWN_ID, RF_ERR_STATE for a request with an inline body,
 * RF_ERR_EXPIRED, RF_ERR_SPACE for a `cap` of 0, RF_WOULD_BLOCK. */
rf_status rf_body_next(rf_peer *peer, rf_id id, size_t cap, uint64_t now, uint64_t *offset,
                       size_t *len, uint8_t header[RF_HEADER_SIZE]);

/* The replier has stored the first `upto` bytes of the body of `id`. The ACK is written by
 * rf_output of the peer that gave the newest RF_EV_BODY_START or RF_EV_BODY_DATA of the id.
 * RF_OK. RF_ERR_UNKNOWN_ID: no body of `id` is held: it was acknowledged in full, or is over.
 * RF_ERR_STATE: `upto` is below an earlier call, or above the bytes given. */
rf_status rf_body_taken(rf_peer *peer, rf_id id, uint64_t upto);

/* ---- Bodies of unknown length ----------------------------------------------------------------
 *
 * A body that is still being produced, such as live audio, goes in the same DATA frames as a body
 * in chunks, with no resume: a connection that ends fails the body. The handler of the replier
 * starts at the offer and reads the pieces as they arrive. Both sides need max_bodies above 0.
 *
 * The requester:
 *   1. rf_request_chunked with total RF_TOTAL_UNKNOWN. The request is never sent again: repeat
 *      must be 0, and no RF_EV_RESEND comes for it. The tag is not used.
 *   2. At RF_EV_BODY_ACK, drop the bytes below `number`, then call rf_body_next, with `cap` the
 *      bytes that you hold and have not sent, until it returns RF_BODY_WAIT. Send each header and
 *      the bytes it names. When you hold nothing, send nothing: new bytes need a new call.
 *   3. When the body ends, call rf_body_end once every byte is sent. Send the header it writes.
 *   4. RF_EV_BODY_ACK with RF_ACK_DONE in `flags`: the replier took the whole body. The outcome
 *      comes with RF_EV_OUTCOME as for any request. A replier that ends the request early gives
 *      the outcome before RF_ACK_DONE, and later DATA is dropped.
 *   5. To give up, call rf_stop or rf_abandon. A connection that ends fails the body: call
 *      rf_abandon with the stop.
 *
 * The replier: RF_EV_BODY_START has `total` RF_TOTAL_UNKNOWN: run the handler now, and answer as
 * for RF_EV_REQUEST (rf_reply, rf_end or rf_refuse). RF_EV_BODY_DATA gives the pieces, the last
 * one with RF_BODY_LAST, possibly empty. Call rf_body_taken when the handler took them: the ACK
 * waits for it, so a handler that reads slowly makes the sender wait. rf_end and rf_refuse free
 * the body: the bytes that come later are dropped. */

/* The end of the body of the open request `id`, a body of unknown length. Writes a DATA header
 * with RF_DATA_LAST and no bytes: the caller sends it. The caller has sent every byte first.
 * RF_BODY_WAIT: no ACK came on this connection yet. RF_ERR_STATE: the request has no body of
 * unknown length, or its end was written. RF_ERR_NOT_READY, RF_ERR_UNKNOWN_ID, RF_ERR_EXPIRED,
 * RF_WOULD_BLOCK. */
rf_status rf_body_end(rf_peer *peer, rf_id id, uint64_t now, uint8_t header[RF_HEADER_SIZE]);

/* ---- latest: the watcher side -------------------------------------------------------------
 *
 * A watch outlives a connection, like an open request. The core keeps its id and the version of
 * the last value. The caller keeps the key and the value.
 */

/* Starts a watch, or sends an open one again after RF_EV_WATCH_SEND. `id` is 16 bytes that no
 * other watch uses or used (rule 3): take a new id after rf_unwatch.
 *
 * RF_OK: `header` is written. Send it, then the key.
 * RF_OFFLINE: recorded, send nothing. There is no connection that can be used, or the other
 * side does not hold values (its preface has no RF_CAP_VALUES). RF_EV_WATCH_SEND comes on a
 * connection to a side that does.
 * RF_ERR_STATE: `id` was sent on this connection.
 * RF_ERR_FULL: max_watches watches are open. RF_ERR_KEY: the key is empty or not UTF-8.
 * RF_ERR_KEY_LENGTH, RF_ERR_LENGTH: the key is too long.
 * RF_WOULD_BLOCK: take the bytes of rf_output first. Nothing is recorded: call again, also for
 * an RF_EV_WATCH_SEND, which is not given a second time. */
rf_status rf_watch(rf_peer *peer, rf_id id, rf_bytes key, uint8_t header[RF_HEADER_SIZE]);

/* Ends a watch and frees its slot. No RF_EV_VALUE is given for `id` after it (rule 14).
 * RF_OK: send the header. RF_OFFLINE: the watch is over, send nothing: its WATCH was not sent
 * on this connection. RF_ERR_UNKNOWN_ID: no open watch. RF_WOULD_BLOCK: the watch is still
 * open; take the bytes of rf_output and call again. */
rf_status rf_unwatch(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]);

/* ---- latest: the holder side --------------------------------------------------------------
 *
 * The core keeps, for one connection, the ids that the other side watches and the last version
 * sent for each. It keeps no key, no value and no "due" mark: those are the caller's.
 *
 * What the caller does (docs/operations.md, rules 5 to 8):
 *   - After RF_EV_WATCH and after each change of the key, mark the watch as due.
 *   - Serve a due watch only when the transport has room: the bytes that it has not sent are
 *     below a limit of the caller. The core does not know that number.
 *   - Then read the store and call rf_value in one step, with no wait between the two.
 *   - RF_ERR_STATE and RF_ERR_UNKNOWN_ID from rf_value are normal there: remove the mark.
 */

/* Writes the header of a VALUE for the watch `id`. The caller sends it, then `body_len` bytes.
 * `flags` is 0, or RF_VALUE_NONE for a key with no value (then `body_len` is 0).
 *
 * The first call for `id` after its RF_EV_WATCH takes any version. After it, `version` must be
 * higher than the one before (rule 8).
 * RF_ERR_UNKNOWN_ID: `id` is not watched on this connection.
 * RF_ERR_STATE: `version` is not higher than the last one sent for `id`. Send nothing.
 * RF_ERR_FLAGS, RF_ERR_BODY, RF_ERR_LENGTH. RF_WOULD_BLOCK: take the bytes of rf_output first. */
rf_status rf_value(rf_peer *peer, rf_id id, uint64_t version, size_t body_len, uint8_t flags,
                   uint8_t header[RF_HEADER_SIZE]);

/* Ends a watch that the caller does not serve, at any time (rule 13). Writes the header of a
 * VALUE marked refused and frees the slot.
 * RF_OK: send the header. RF_ERR_UNKNOWN_ID: `id` is not watched on this connection.
 * RF_WOULD_BLOCK: the watch is still kept; take the bytes of rf_output and call again. */
rf_status rf_watch_refuse(rf_peer *peer, rf_id id, uint8_t header[RF_HEADER_SIZE]);

/* Moves up to `cap` bytes that the core wants sent into `out`. Returns how many. Call it until
 * it returns 0 after rf_connected, rf_input and rf_poll: see "Frames of the core". */
size_t rf_output(rf_peer *peer, uint8_t *out, size_t cap);

/* Gives one event that is due at `now`, or RF_EV_NONE. */
void rf_poll(rf_peer *peer, uint64_t now, rf_event *event);

/* When to call rf_poll next: a time that has passed means now. UINT64_MAX: not until another
 * call changes something. */
uint64_t rf_next_time(const rf_peer *peer);

/* How many STOPs wait for a connection (see rf_stop). A peer with one is not idle: dropping
 * it loses the STOP. */
uint32_t rf_stops_waiting(const rf_peer *peer);

/* The capabilities the other side announced in its preface. 0 before the preface is read, or
 * when there is no connection. */
uint16_t rf_capabilities(const rf_peer *peer);

#ifdef __cplusplus
}
#endif

#endif /* RULFO_H */
