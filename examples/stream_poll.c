/* A C program sends a streamed body over a unix socket with poll(), and reads text while it sends.
 *
 * It needs no Python: it uses the C core in core/. The other side is a Python Peer with
 * Config(max_bodies=1) and a handler that reads Request.pieces().
 *
 * Build: cc -std=c11 -Icore/include examples/stream_poll.c core/src/frame.c core/src/peer.c
 *           -o stream_poll
 * Run:   ./stream_poll /path/of/the/socket 40
 *
 * The program sends 40 pieces of 1600 bytes, as a microphone would, then the end of the body. It
 * holds only the bytes that the other side did not take yet. It prints each text reply and the
 * outcome. Exit status: 0 for the outcome `completed`.
 */

#define _POSIX_C_SOURCE 200809L

#include "rulfo.h"

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define PIECE 1600u          /* bytes that the microphone gives each time */
#define HELD (2u * RF_WINDOW) /* the most bytes held: the window, and the same again */
#define OUT (RF_CHUNK_MAX + 2 * RF_HEADER_SIZE)
#define TIMEOUT_MS 60000u

static uint64_t now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000u + (uint64_t)t.tv_nsec / 1000000u;
}

/* The bytes that the other side did not take yet: audio[0] is the byte number `base`. */
static uint8_t audio[HELD];
static uint64_t base, produced, sent;

static uint8_t out[OUT]; /* what waits to be written to the socket */
static size_t out_len, out_at;

static void put(const uint8_t *bytes, size_t len) {
    if (len > OUT - out_len) {
        fprintf(stderr, "no room to write\n");
        exit(2);
    }
    memcpy(out + out_len, bytes, len);
    out_len += len;
}

/* Moves what the core wants sent behind what waits. */
static void drain_core(rf_peer *peer) {
    uint8_t piece[256];
    size_t n;
    while (OUT - out_len >= sizeof piece && (n = rf_output(peer, piece, sizeof piece)) > 0) {
        put(piece, n);
    }
}

static void produce(void) {
    /* A real program reads its microphone here. If audio is full, the body is failed. */
    if (produced - base + PIECE > HELD) {
        fprintf(stderr, "the other side is too slow: the body fails\n");
        exit(2);
    }
    memset(audio + (produced - base), (int)(produced / PIECE % 251), PIECE);
    produced += PIECE;
}

int main(int argc, char **argv) {
    if (argc != 3) {
        fprintf(stderr, "usage: %s socket pieces\n", argv[0]);
        return 2;
    }
    unsigned pieces = (unsigned)atoi(argv[2]);

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    strncpy(address.sun_path, argv[1], sizeof address.sun_path - 1);
    if (fd < 0 || connect(fd, (struct sockaddr *)&address, sizeof address) != 0) {
        perror("connect");
        return 2;
    }
    fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);

    rf_config config;
    rf_config_default(&config);
    config.max_bodies = 1;
    config.max_deadline_ms = 2u * TIMEOUT_MS;
    size_t size = rf_peer_size(&config);
    void *memory = malloc(size);
    rf_peer *peer = NULL;
    if (memory == NULL || rf_peer_init(memory, size, &config, &peer) != RF_OK) {
        return 2;
    }
    rf_connected(peer, now_ms());

    static uint8_t in[2 * OUT];
    size_t in_len = 0;
    rf_id id = {{1}};
    rf_bytes key = {.ptr = (const uint8_t *)"listen", .len = 6};
    int ended = 0;      /* rf_body_end was called */
    int finished = -1;  /* the outcome: -1 while there is none */
    int ready = 0;     /* the request was sent */
    int connected = 0; /* the other side is ready: the request can go */

    while (finished < 0) {
        drain_core(peer);

        /* The request waits until the core has no bytes of its own to send. */
        if (connected && !ready && out_len == 0) {
            uint8_t header[RF_HEADER_SIZE];
            uint8_t offer[RF_OFFER_SIZE];
            rf_status status = rf_request_chunked(peer, id, key, RF_TOTAL_UNKNOWN, 0,
                                                  now_ms() + TIMEOUT_MS, 0, now_ms(), header, offer);
            if (status == RF_OK) {
                put(header, sizeof header);
                put(key.ptr, key.len);
                put(offer, sizeof offer);
                ready = 1;
            } else if (status != RF_WOULD_BLOCK) {
                fprintf(stderr, "the request cannot be sent: %d (does the other side take streams?)\n",
                        (int)status);
                return 2;
            }
        }

        /* Send a piece when nothing else waits, and the other side can take one. */
        if (ready && out_len == 0) {
            uint8_t header[RF_HEADER_SIZE];
            uint64_t offset = 0;
            size_t len = 0;
            if (produced > sent) {
                size_t cap = (size_t)(produced - sent);
                if (rf_body_next(peer, id, cap, now_ms(), &offset, &len, header) == RF_OK) {
                    put(header, sizeof header);
                    put(audio + (offset - base), len);
                    sent += len;
                }
            } else if (ended == 0 && produced == (uint64_t)pieces * PIECE) {
                if (rf_body_end(peer, id, now_ms(), header) == RF_OK) {
                    put(header, sizeof header);
                    ended = 1;
                }
            }
        }

        struct pollfd wait = {.fd = fd, .events = POLLIN};
        if (out_len > out_at) {
            wait.events |= POLLOUT; /* write only when the socket takes bytes */
        }
        /* The microphone gives a piece every 10 ms: poll() wakes up for it. */
        int timeout = ready && produced < (uint64_t)pieces * PIECE ? 10 : 1000;
        if (poll(&wait, 1, timeout) < 0 && errno != EINTR) {
            perror("poll");
            return 2;
        }
        if (ready && produced < (uint64_t)pieces * PIECE) {
            produce();
        }

        if ((wait.revents & POLLOUT) != 0) {
            ssize_t n = write(fd, out + out_at, out_len - out_at);
            if (n > 0) {
                out_at += (size_t)n;
                if (out_at == out_len) {
                    out_at = out_len = 0;
                }
            }
        }
        /* Always read, also when the socket takes no bytes: the other side may wait for it. */
        if ((wait.revents & (POLLIN | POLLHUP)) != 0) {
            ssize_t n = read(fd, in + in_len, sizeof in - in_len);
            if (n == 0) {
                fprintf(stderr, "the connection ended\n");
                return 2;
            }
            if (n > 0) {
                in_len += (size_t)n;
            }
        }

        size_t at = 0;
        for (;;) {
            size_t used = 0;
            rf_event event;
            rf_status status = rf_input(peer, in + at, in_len - at, now_ms(), &used, &event);
            at += used;
            if (event.kind == RF_EV_READY) {
                connected = 1;
            } else if (event.kind == RF_EV_BODY_ACK) {
                /* Drop the bytes that the other side took. */
                memmove(audio, audio + (event.number - base), (size_t)(produced - event.number));
                base = event.number;
            } else if (event.kind == RF_EV_REPLY) {
                printf("reply: %.*s\n", (int)event.body.len, (const char *)event.body.ptr);
            } else if (event.kind == RF_EV_OUTCOME) {
                printf("outcome: %s\n", event.outcome == RF_COMPLETED ? "completed" : "not completed");
                finished = event.outcome == RF_COMPLETED ? 0 : 1;
            } else if (event.kind == RF_EV_CLOSE) {
                fprintf(stderr, "protocol error %d\n", (int)event.status);
                return 2;
            }
            if (status == RF_NEED_MORE || status == RF_WOULD_BLOCK) {
                break; /* more bytes, or the core wants its own bytes sent first */
            }
            if (status != RF_OK) {
                fprintf(stderr, "rf_input failed: %d\n", (int)status);
                return 2;
            }
        }
        memmove(in, in + at, in_len - at);
        in_len -= at;
    }
    fflush(stdout);
    close(fd);
    free(memory);
    return finished;
}
