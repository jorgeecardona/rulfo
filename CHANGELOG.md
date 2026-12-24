# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `latest` over UDP: `udp_hold(address, store)` serves the values of a `Store` and
  `udp_watch(address, key)` gets the newest one, with no open connection. A value is at most
  1152 bytes. The datagrams are not encrypted and not authenticated.
- `LatestState` is the same without I/O and without a clock.
- `Server(name_stores=rulfo.NameStores())` holds a value for one name:
  `server.put(key, body, name=...)`. A name reads only its own values.
  `server.remove(key, name=...)` removes one value, `server.remove_all(name)` removes every
  value of a name, and `server.names_with_values` lists the names that have one.

## [0.1.45] - 2026-12-09

### Added

- `request_quorum` sends one task to several parties and returns when enough of them completed
  it (`REACHED`), when that can no longer happen (`UNREACHABLE`) or at the deadline (`EXPIRED`).
  It says of each party `completed`, `refused` or `unknown`. A party without an answer gets a
  STOP. A list with one party twice is refused. `Peer.same_party` tells whether two `Peer`
  objects are one party.

## [0.1.44] - 2026-12-09

### Added

- Streamed bodies: `Peer.open` sends a request whose body is written while it is sent, such as
  live audio. The handler reads each piece as it arrives with `Request.pieces`, and replies while
  it reads. The sender holds only the bytes that the handler did not take. A cut fails the body
  (`BodyCut`, `BodyFailed`) and it is never sent again. The C core has the same, with
  `rf_body_end` and `RF_TOTAL_UNKNOWN`, and `examples/stream_poll.c` sends one with `poll()`. The
  wire format has capability bit 6.
- `PeerState.request_stream`, `stream_write`, `stream_end`, `take_piece` and `take_cut`, the
  events `PieceReceived` and `BodyAcked`, and `Config.stream_buffer`.

## [0.1.43] - 2026-12-09

### Added

- Large bodies: `rulfo.Body` goes in chunks as the body of `Peer.request`, `Peer.stream`,
  `Server.request`, `Server.request_one` and `Server.stream`. Other messages go between the chunks,
  and after a reconnect the transfer goes on where it stopped. `Body.file` reads one chunk at a
  time. Turn it on with `Config.max_bodies` above 0 on both sides. The receiver reserves room
  for the whole body (`Config.body_bytes`) and refuses one above `Config.max_body`, then
  `Result.too_large` is true. The guide is Large bodies. Replies are not sent in chunks.
- `PeerState.send_chunk` and `take_failed`, `Ended.too_large`, and the event `Failed` for a
  request that cannot go on and has no outcome.
- `rulfo.BodyChanged`: the file of a `Body` changed while it was sent.

## [0.1.41] - 2026-11-29

### Added

- C core (not callable from Python): large request bodies are sent and received in chunks, which
  go on after a reconnect: `rf_request_chunked`, `rf_body_next`, `rf_body_taken`, the
  `max_bodies` setting and the `RF_DATA` and `RF_ACK` frames. With the setting at 0, the default,
  a peer that gets such a frame closes the connection, as before. Replies are not sent in chunks
  yet.

## [0.1.39] - 2026-11-29

### Changed

- Requests use less CPU: about 18% less per request with 100 byte bodies in one measurement (both
  sides in one process). A `Peer` sets a timer only when the one it has fires too late.

## [0.1.38] - 2026-11-29

### Added

- In the C core, a store of ids that several peers of one party share: `rf_ids_size`,
  `rf_ids_init` and `rf_peer_init_shared`. A copy that comes to another connection of the party
  does not run again.
- `Server(party_of=...)`: several names can be one party, for example several processes of one
  client. A request that a second one sends again does not run twice, and the answer goes to it.
- `request_copy(..., stop=True)`, on `Peer` and `Server`: cancelling the call cancels the handler
  on the other side, as for `request`. Pass it only when no other process sends the id.

### Changed

- A caller that stops waiting while there is no connection now stops the work too: the STOP is
  sent on the next connection, when that one is before the deadline. Before, the handler ran on.
  Until then the request keeps one of `max_requests`; a new request that needs the place takes it.
  In the C core, `rf_request` with the id of a STOP that waits returns `RF_ERR_STATE`.
- In the C core: `rf_stops_waiting`. A `Peer` or `PeerState` with a STOP that waits is not idle.
- An idle `Peer` with the link check on uses 11 microseconds of CPU each second instead of 67:
  it wakes about half as often. A side that is silent is now reported after at most the silence
  time and one step of 2.5 s with the defaults, 1 s before. A step is a quarter of the ping time
  and at most an eighth of the silence time.
- The time a call takes no longer grows with `max_ids`. Each message and each idle step of the
  link check read every id slot before: 16 microseconds with the default, 374 with 65536 ids.
  Both are under 2 now.
- A `Peer` uses 48 KB more memory with the default `max_ids` (about 290 KB in total).
- `max_ids` above 2^30 is refused.
- In the C core, `RF_EV_FORGOT` comes in the order of the deadlines.

## [0.1.31] - 2026-11-29

### Added

- One task for one of several workers: `Server.request_one(names, key, body, timeout=)`. The
  workers take turns. A worker that is busy or has no handler passes the task on. The task runs
  on at most one worker, and after `expired` no other one gets it.
- A caller that stops waiting stops the work. When the task that awaits `request` is cancelled,
  when the block of `stream` is left early, and after `StreamStalled`, the other side cancels the
  handler of that request. Before, the handler ran to its end or to its deadline.
- `Server(presence_key=...)`: the server keeps the names that have a connection under that key, as
  a JSON list. A client watches it to see who is connected.
- Without asyncio: `PeerState.abandon(id, stop=True)` tells the other side, which gets the event
  `rulfo.StopReceived`. `PeerState.accepts_stop` says whether the other side takes it.
- In the C core: `rf_stop`, the event `RF_EV_STOP`, the capability bit `RF_CAP_STOP` and the frame
  kind `0x06`.

### Changed

- A handler that catches its cancellation and goes on, after the caller stopped waiting, sends
  nothing more: `Request.reply` returns and the reply is dropped.
- `request_copy` is as before. Cancelling it tells the other side nothing, because a second
  process may wait for the same id.
- Nothing is sent to the other side when there is no connection at that moment, and when a `Peer`
  is closed with `aclose`. Nothing says whether the handler was cancelled.
- With rulfo 0.1.26 or earlier on the other side, no new frame is sent: a request whose caller
  stopped waiting runs to its end, as before.

## [0.1.26] - 2026-11-28

### Added

- `latest`, the newest value of a key. A `Peer` or `Server` with `store=rulfo.Store()` holds
  values: `put` and `remove` change them and never wait. The other side calls `watch(key)` and
  gets a `rulfo.Watch`: the value of now, then each newer one. A slow watcher skips values and
  ends on the newest. Guide: [Latest value](https://cardona-oss.gitlab.io/rulfo/latest/).
- `Server.watch(name, key)` watches a key that a client holds.
- A watch stays open across reconnects. `Watch.live` says whether the value arrived on the
  connection of now.
- `Config.max_watches`, `Config.max_watched` and `Config.max_value` are the limits of a
  connection. `Store(max_keys, max_bytes, max_value)` are the limits of a store.
- `latest` without asyncio: `PeerState.watch` asks the other side for a key, and
  `PeerState(store=...)` with `send_due` answers. `PeerState.holds_values` says whether the
  other side answers a WATCH.

### Changed

- A `Peer` allocates about 3.5 KB more for its watches: about 238 KB with the default `max_ids`,
  and 240 KB with a store.
- With rulfo 0.1.21 or earlier on the other side, `Watch.get` raises `rulfo.CallError`, and no
  new frame is sent.

## [0.1.21] - 2026-11-28

### Added

- `Peer.stream` and `Server.stream`: the replies of a request one at a time, as they arrive, with a
  limited queue (`Config.stream_queue`, `Config.stream_stall`). A program that does not keep
  up gets `rulfo.StreamStalled`.

## [0.1.19] - 2026-11-28

### Added

- Link check: each side sends a PING every `Config.ping` seconds (10 by default) and closes a
  connection on which nothing arrives for `Config.silence` seconds (30 by default).
  `serve` then raises `rulfo.Silent`, a `ProtocolError`.
- `Peer.checked` and `PeerState.checked`: whether the current connection is checked.
- C core: `ping_ms` and `silent_ms` in `rf_config`, `RF_PING`, `RF_ERR_SILENT` and
  `rf_capabilities`. The check is off in the C core until `ping_ms` is set. `rf_config` grew, so
  a C program must be built again.

### Changed

- A connection that is silent for 30 seconds is now closed. A name whose connection is closed
  leaves `Server.connected`, and a request to it is `unroutable`, where it waited until its
  deadline before.
- A side that sends nothing for 20 seconds, for example because a handler blocks its event loop,
  can be closed by the other side.
- The check needs both sides: with rulfo 0.1.14 or earlier on one side, nothing changes.

## [0.1.14] - 2026-11-28

### Fixed

- `Server.aclose` closes every connection and cancels every handler before it waits. A handler
  that was slow to stop kept the other clients connected.

### Changed

- API reference: the fields of `Result` and `Reply` are listed.
- Docs say when to use `Peer` and when `Server`, and that the package does not contain the
  example files.

## [0.1.12] - 2026-11-28

### Added

- Quickstart page: a server and a client as two processes, and what the client prints when you
  stop the server during a request.
- Server page: a token check before rulfo starts, TLS, memory for each client, the order to shut
  down, and what `Server` does not have.
- Transports page: the rules for a transport of your own, a Litestar server and a websockets
  client that run together, and one WebSocket for text messages and rulfo.
- Errors page: every exception, when it is raised and what to do.
- Testing page: a pytest file that tests a handler in memory, also across a reconnect.
- `examples/`: 11 programs. The guide shows them, and a test runs each one and compares its
  output with the page.

### Changed

- The guide is now six pages: Quickstart, Peer, Server, Transports, Errors, Testing.
- The reconnect loop of the guide also catches `Overloaded`, and the page says how to end it
  after `aclose`.
- The `request_copy` example is a program that runs, with a clock that two processes share.
- The API reference lists `Peer` and `Server` first, in groups, without the source code.
- `CONTRIBUTING.md` names the five CI jobs.

### Fixed

- The example for a WebSocket with text messages: it ran only with a fake socket. It now runs
  with the websockets library.

## [0.1.11] - 2026-11-28

### Added

- A wheel for Linux aarch64.

## [0.1.10] - 2026-11-27

### Added

- A macOS wheel (macOS 11 or later, Apple silicon and Intel). Sources also build on macOS.
- CPython 3.15 in the tested versions: the tests run on 3.12, 3.13, 3.14 and 3.15.

## [0.1.9] - 2026-11-27

### Added

- `rulfo.Server`: one `Peer` for each client, found by name; `Request.caller` is that name.
- `Peer.request_copy` and `Server.request_copy`: send a request with an id and a deadline you
  chose, so a second process can take it over.

### Changed

- Docs: which messaging needs rulfo covers, plans to cover, and will not build.

## [0.1.8] - 2026-11-27

### Changed

- README: overview, outcomes, comparison with HTTP and ZeroMQ, and limits.

## [0.1.7] - 2026-11-27

First release on PyPI.

### Added

- Wire format version 1 and the `request` operation, documented in `docs/`.
- Outcome `busy` for a refused request; the completed outcome is now named `completed`;
  16 capability bits in the handshake.
- Deadlines are times on the requester's clock; a CLOCK frame lets a replier convert them, so
  a copy that waits in a buffer cannot run twice.
- A replier stores its replies and sends them again when the requester reconnects, so replies
  lost in a reconnect no longer force `expired`.
- C frame codec for wire format version 1, with a libFuzzer target, in `core/`.
- Model of request and replies with a deadline and faults, in `models/`.
- C core: handshake, requests, ordered replies, one outcome per request, resend after a
  reconnect, a store of ids, busy refusal. A conformance test replays model runs against it.
- Python package: `Peer` on asyncio with handlers, outcomes and deadlines, `PeerState` without
  I/O, TCP and unix socket transport, and a memory transport for tests.
- A wheel for CPython 3.12 and later on Linux x86_64.
- Cancelling the task that awaits `request` stops the wait without sending anything.
