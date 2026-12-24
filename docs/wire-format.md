# Wire format

This page defines the bytes two rulfo peers exchange. Version 1. It covers the `request`
operation and the PING of the link check (see [Operations](operations.md)). The frames of
[`latest`](#latest), of [large bodies in chunks](#chunks) and of
[bodies of unknown length](#bodies-of-unknown-length) have sections of their own. The
[datagrams](#datagrams) of `latest` over UDP have a section of their own.

## Transport

rulfo needs an ordered, reliable byte stream: a unix socket, TCP or a WebSocket. Bytes are lost
only when the connection ends. rulfo does not encrypt. [Datagrams](#datagrams) are the one
exception to the stream: they are sent over UDP.

## Byte order

Every integer is unsigned and little-endian. This is fixed for all versions.

## Preface

Each side sends 8 bytes once, before any frame.

| Offset | Size | Field | Value |
|---|---|---|---|
| 0 | 4 | magic | `52 55 4C 46` (`RULF`) |
| 4 | 1 | version | `1` |
| 5 | 1 | reserved | `0` |
| 6 | 2 | capabilities | one bit for each optional behaviour |

| Capability bit | Meaning |
|---|---|
| 0 | this peer drops repeated request ids |
| 1 | this peer sends PING frames and accepts them ([link check](operations.md#link-check)) |
| 2 | this peer holds values ([latest](#latest)) |
| 3 | this peer accepts STOP ([stopping a request](operations.md#stopping-a-request)) |
| 4 | this peer takes and sends request bodies in [chunks](#chunks). It says nothing about replies |
| 5 | reserved: reply bodies in chunks. Bit 4 never covers them, because a peer that has bit 4 closes the connection on a chunked reply |
| 6 | this peer takes [bodies of unknown length](#bodies-of-unknown-length). A peer announces it whenever it announces bit 4 |
| 7 to 15 | not assigned |

A peer that reads a wrong magic, a version it does not implement or a non-zero reserved byte
closes the connection.

## Additions to version 1

A new kind or flag gets its own capability bit.

- A peer sends it only after it read a preface that has the bit.
- A peer ignores capability bits that it does not know.
- The preface, REQUEST, REPLY, END and CLOCK need no bit, the busy flag of END included.

## Frame

A frame is a 32-byte header, then the key, then the body.

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 4 | length | bytes after the header: key plus body |
| 4 | 1 | kind | see below |
| 5 | 1 | flags | per kind, unused bits are `0` |
| 6 | 2 | key length | bytes of the key, at most `length` |
| 8 | 16 | id | the request id |
| 24 | 8 | argument | per kind |

The key is UTF-8. The body is opaque bytes. END, CLOCK, PING and STOP have no body. The id of
CLOCK and of PING is 16 zero bytes. The largest `length` a peer accepts is a setting, 16 MiB by
default. A longer frame is a protocol error.

## Kinds

| Kind | Name | Sender | Key | Argument | Flags |
|---|---|---|---|---|---|
| `0x01` | REQUEST | requester | 1 byte or more | the deadline, a time on the requester's clock | bit 0: sent again, an earlier copy of this id has no end |
| `0x02` | REPLY | replier | no | number of this reply, from 0 | bit 0: the body is an error |
| `0x03` | END | replier | no | number of replies sent | bit 0: no handler for the key. bit 1: busy, the request was refused |
| `0x04` | CLOCK | both sides | no | the sender's clock now | none |
| `0x05` | PING | both sides | no | the sender's ping time in milliseconds, 1 or more | none |
| `0x06` | STOP | requester | no | `0` | none |

The id of STOP is the id of the request that the requester no longer waits for. A requester
sends a STOP only after it read a preface with bit 3. A peer of 0.1.26 or older has no bit 3 and
closes the connection on kind `0x06`, so it never gets one.

Kinds `0x10` to `0x14` are used by [`latest`](#latest) and [chunks](#chunks). `0x15` to `0x3F`
are reserved for the operations that are not designed yet. Every other value is unassigned.

## Clocks and deadlines

Each side sends one CLOCK on each connection. It is its first frame, and it sends it after it read
the other preface.

A clock value is milliseconds from any start point. The clock never goes back, does not jump and
counts the time the machine is suspended (on Linux, `CLOCK_BOOTTIME`; on macOS,
`CLOCK_MONOTONIC_RAW`).

The argument of REQUEST is a time on the requester's clock. The replier converts it:

```text
deadline here = own clock when it read the CLOCK + (argument - argument of that CLOCK)
```

A result below zero is zero. A result above the largest 64-bit number is that number.

A side measures the time from sending its preface to reading the other CLOCK. Above the handshake
limit (a setting, 5 s by default), it closes the connection. So a converted deadline is late by at
most that limit. [Operations](operations.md#clocks) says how long a replier keeps an id.

## Rules

- Protocol error, and the peer closes the connection:
    - `length` above the largest accepted
    - key length above `length`, or a key that is not valid UTF-8
    - unknown kind, or non-zero unused flag
    - a key on a kind that has no key, or a REQUEST with an empty key
    - END with a body
    - END with more than one flag
    - END with a flag and an argument other than `0`
    - CLOCK with a key, a body, a flag or a non-zero id
    - a second CLOCK, or another frame before the CLOCK
    - no CLOCK within the handshake limit
    - PING with a key, a body, a flag or a non-zero id, or with an argument of `0`
    - PING on a connection on which one of the two prefaces does not have capability bit 1
    - STOP with a key, a body, a flag or a non-zero argument
- A peer with capability bit 1 that sends no PING is not a protocol error. It is closed only
  when it sends nothing for longer than the limit ([link check](operations.md#link-check)).
- REPLY or END for an id with no open request: dropped. Not an error.
- REPLY with a number other than the next expected from that peer: dropped. Not an error.
- STOP for an id that the replier did not take, or that has its end: dropped. Not an error.
- A replier sends no REPLY and no END for an id after it read a STOP for it.
- A replier may send the REPLY and END frames of one id again, from number 0, after a REQUEST with
  bit 0.
- A replier sends END with a flag only for a REQUEST without bit 0.
- END with bit 0 from every peer: the outcome is `unroutable`.
- END from every peer, at least one with bit 1: the outcome is `busy`.

## latest

This section has the frames of [`latest`](operations.md#latest). A `Peer` or `Server` with a
store announces bit 2. One without a store announces no bit 2 and closes the connection on WATCH
and UNWATCH. A peer of 0.1.21 or older closes the connection on kind `0x10`, `0x11` or `0x12`.
Neither gets one of them: a watcher sends a WATCH only after it read a preface with bit 2.

The Python package has one more protocol error, which the core does not know: a VALUE whose body
is above `Config.max_value` of the watcher.

| Capability bit | Meaning |
|---|---|
| 2 | this peer holds values: it accepts WATCH and UNWATCH |

| Kind | Name | Sender | Key | Argument | Flags |
|---|---|---|---|---|---|
| `0x10` | WATCH | watcher | 1 byte or more | `0` | none |
| `0x11` | VALUE | holder | no | the version | bit 0: the key has no value. bit 1: refused, the watch is over |
| `0x12` | UNWATCH | watcher | no | `0` | none |

The id of all three is the watch id. WATCH and UNWATCH have no body. The body of VALUE is the
value.

A VALUE needs no capability bit of the watcher. A holder sends it only for an id that it read in a
WATCH on this connection, so a peer that never sends a WATCH never gets one.

Protocol errors, added:

- WATCH with an empty key, a body, a flag or a non-zero argument
- UNWATCH with a key, a body, a flag or a non-zero argument
- VALUE with a key, with a flag and a body, with both flags, or refused with an argument other
  than `0`
- WATCH or UNWATCH to a peer whose own preface has no bit 2
- a WATCH with an id that is watched on this connection

Dropped, not errors:

- VALUE for an id that is not watched, and UNWATCH for an id that is not watched
- VALUE with a version that is not higher than the last one of that watch on this connection

An id is no longer watched after its UNWATCH, after a refused VALUE and when the connection ends.

## chunks

A request body of any length goes in pieces, and the transfer goes on after a reconnect. Other
frames can go between the pieces. The rules are in the [model](model.md#chunks).

A peer announces bit 4 only when its `max_bodies` setting (`Config.max_bodies` in Python) is above
0. The default is 0. Replies are not sent in chunks: they get bit 5 when they are built.

Both prefaces need bit 4 before a side sends anything of this section.

| Kind | Name | Sender | Key | Argument | Flags |
|---|---|---|---|---|---|
| `0x13` | DATA | requester | no | where the bytes start in the body | bit 0: of a reply body |
| `0x14` | ACK | replier | no | bytes of the body held, from the first one | bit 0: of a reply body |

| Addition to a kind | Meaning |
|---|---|
| REQUEST, flag bit 1 | the body of the frame is an offer, and the request body follows in DATA |
| REPLY, flag bit 1 | the same for a reply. Not used yet |
| END, flag bit 2 | refused: the offered body is too large. The outcome is `busy` |

An offer is 16 bytes after the key: the total length of the body (8 bytes, 1 or more), then a tag
that names the body (8 bytes). The sender uses another tag for another body under the same id.

The body of DATA has 1 to 262144 bytes, and at most the largest `length`. ACK has no body.

How a body goes:

1. The requester sends the REQUEST with the offer, and again on each new connection, marked as
   sent again.
2. The replier answers with an ACK: the bytes that it holds. For a request that has its whole
   body, that is the total.
3. The requester sends DATA from that number, at most 1 MiB beyond the last ACK.
4. The replier sends an ACK as its program stores the bytes. After the last byte the request is
   taken, as one with the body in its frame.

Protocol errors, added:

- DATA, ACK, a chunked flag or END with flag bit 2 without bit 4 on both prefaces
- REPLY with flag bit 1, and DATA or ACK with flag bit 0, as long as replies are not sent in chunks
- an offer that is not 16 bytes or has a total of 0
- a marked offer with the same tag as before and another total
- DATA with a key, without a body, or with a body above 262144 bytes
- DATA for a body of this connection before the first ACK, from another offset than the next one,
  past the total or past the window
- ACK above the total. After the first ACK of a connection, an ACK below the last one or above
  what was sent

Dropped, not errors: DATA for a body that is not held, is over, or was offered again on another
connection. ACK for an id with no open request in chunks.

## Bodies of unknown length

A body that is still being produced, such as live audio, goes in the DATA and ACK frames of
[chunks](#chunks), with no resume. Both prefaces need bits 4 and 6.

| Addition | Meaning |
|---|---|
| Offer total `0xFFFFFFFFFFFFFFFF` | the length is not known. The tag is not used |
| DATA, flag bit 1 | the end of the body. The frame may have no bytes, and then only with this flag |
| ACK, flag bit 1 | done: the receiver took the whole body. Its number is the length of the body |

The handler of the replier starts at the offer, and answers as for any request. A REPLY, an END
and a STOP work as for a request with a body in its frame. An END ends the request and the body:
DATA that comes later is dropped.

How a body goes:

1. The requester sends the REQUEST with the offer, never marked as sent again.
2. The replier answers with an ACK of 0 bytes.
3. The requester sends DATA from byte 0, at most 1 MiB beyond the last ACK.
4. The replier sends an ACK as its program takes the bytes, not when they arrive.
5. The requester sends a DATA with the end flag, after the last byte.
6. The replier sends an ACK with the done flag, after its program took every byte.

A cut fails the body: nothing is sent again, and the requester sends a STOP on a later connection.

Protocol errors, added:

- an offer with the unknown length to a peer without bit 6, or marked as sent again
- DATA with the end flag for a body of known length, or DATA after the end
- an empty DATA without the end flag
- ACK with the done flag for a body of known length, before the end was sent, or with a number
  other than the length of the body

## Datagrams

The C core reads and writes these bytes (`rf_dgram_decode`, `rf_dgram_encode`,
`rf_dgram_take`). `LatestState` keeps the watches and the times, `udp_hold` and `udp_watch` own
the sockets: see the [guide](latest.md#over-udp).

This section has the bytes of [`latest`](designs.md#network) over UDP. A datagram is not a stream:
it can be lost, repeated and reordered, and nothing opens or closes a connection. Requests,
replies, STOP, chunks and streams stay on an ordered stream.

A datagram is not sent on a stream and a stream peer never reads one, so it needs no capability bit
and the preface of a stream does not change. An addition to the datagram bytes raises the datagram
version, because a peer drops a kind or flag that it does not know.

One datagram is one frame, at most 1200 bytes:

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 4 | magic | `52 55 4C 44` (`RULD`) |
| 4 | 1 | version | `1` |
| 5 | 3 | reserved | `0` |
| 8 | 8 | epoch | the holder's start (VALUE), or the watcher's session (WATCH, UNWATCH) |
| 16 | 32 | frame header | as in [Frame](#frame) |
| 48 | | key and body | as in [Frame](#frame) |

`length` in the frame header is the number of bytes after the header, so the datagram is
`48 + length` bytes long.

The epoch is a number that is higher after each restart of the sender, taken from the wall clock in
microseconds. It is never `0`. The holder's epoch is its start (rule N6). The watcher's epoch is
its session (rule N4): the time at which it began the watch.

Only the three kinds of [`latest`](#latest) are sent. The rules of `latest` about the watch id, the
body of WATCH and capability bit 2 do not apply. These do:

| Kind | Sender | Argument | Flags | Body |
|---|---|---|---|---|
| WATCH | watcher | `0` | none | 16 bytes: the start and then the count of the version the watcher has, 8 bytes each. Both `0` before any VALUE |
| VALUE | holder | the count within the holder's start | none, or exactly one of: bit 0, the key has no value. bit 1, refused, the watch is over, argument `0`. bit 2, current, the watcher has this version | the value, empty with any flag |
| UNWATCH | watcher | `0` | none | none |

The version of a value is the pair of the epoch and the argument of its VALUE. A later epoch is
newer, whatever the argument (rule N3). "Higher" always means the pair. A key with no value has the
version of its start and the count `0`: the watcher takes it and answers with it. A later change
of the key to no value (bit 0) has a higher count, like any other change. A VALUE has no key, as on
a stream: the watch id says which key it is for. Only WATCH has a key.

The id of the three is the watch id: 16 bytes from a cryptographic random generator, chosen by
the watcher for each watch when it begins it. A watcher that restarts chooses a new id. A WATCH
for an id that the holder knows is the watcher's answer (rule N5), not an error. The holder drops
a WATCH for a known id with another key.

The holder sends its VALUE to the address that the newest datagram of that watch came from. A
holder that has `max_watched` watches answers a new WATCH with a VALUE marked refused.

The key and body of one datagram are at most 1152 bytes together. A holder that is asked to
send a value above that raises `ValueError`, and sends nothing.

A peer drops a datagram, with no reply and no error, when:

- it is shorter than 48 bytes, or longer than 1200
- the magic is wrong, the version is not `1` or a reserved byte is not `0`
- `length` is not the rest of the datagram
- the kind is not WATCH, VALUE or UNWATCH, or the frame breaks a rule of [`latest`](#latest) or of
  the table above, a flag that the kind does not have included
- the epoch is `0`, or lower than the newest one that it read for that watch id, in a VALUE, a
  WATCH or an UNWATCH
- a VALUE has a version that is not higher than the one the watcher has, and is not the same one
  with bit 2 (rule N1)

## Open questions

- Sending replies again from a number other than 0.
