# Wire format

This page defines the bytes two rulfo peers exchange. Version 1. It covers the `request`
operation and the PING of the link check (see [Operations](operations.md)). The frames of
`latest` have [a section of their own](#latest).

## Transport

rulfo needs an ordered, reliable byte stream: a unix socket, TCP or a WebSocket. Bytes are lost
only when the connection ends. rulfo does not encrypt.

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
| 4 to 15 | not assigned |

A peer that reads a wrong magic, a version it does not implement or a non-zero reserved byte
closes the connection.

## Additions to version 1

A new kind or flag gets its own capability bit.

- A peer sends it only after it read a preface that has the bit.
- A peer ignores capability bits that it does not know.
- Everything on this page is part of version 1 and needs no bit, the busy flag of END included.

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
sends a STOP only after it read a preface with bit 3. A peer of 0.1.27 or older has no bit 3 and
closes the connection on kind `0x06`, so it never gets one.

Kinds `0x10` to `0x3F` are reserved for the operations that are not designed yet. Every other
value is unassigned.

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
    - END with both flags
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
value. The reserved kinds become `0x13` to `0x3F`.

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

## Open questions

- Sending replies again from a number other than 0.
