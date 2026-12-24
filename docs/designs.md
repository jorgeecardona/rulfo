# Designs, not built

Nothing on this page can be called from Python. Each design has a model with its rules, written
before its code. The models of built code are in [Model](model.md).

| Design | What it would state | State |
|---|---|---|
| [Stored queue](#stored-queue) | A stored message runs at least once. | Designed. |
| [Publish](#publish) | A slow subscriber loses the oldest events and counts them. | Designed. |
| [Several streams in one connection](#streams) | The rules of a request hold when frames of two streams arrive in any order. | Designed. |
| [Newest value over a lossy network](#network) | The receiver ends with the last version when messages are sent again. | Designed. |
| [Private and authenticated](#private-and-authenticated) | A peer reads only messages that a holder of the key sent, and a recorded message cannot be read later by a quantum computer. | Proposed, not modelled. |

## network

!!! note "Built"
    `udp_hold` and `udp_watch` follow these rules: see the [guide](latest.md#over-udp).

The model is `models/network.py`: the newest value of a key over a connection that loses, reorders
and repeats messages, such as UDP.

### Run it

```bash
uv run python models/network.py
```

```bash
uv run pytest -q tests/test_network_model.py
```

### Rules

- N1. The watcher takes a version only when it is higher than the one it has. It answers each
  message with the version that it has.
- N2. The holder sends its newest version again until the watcher answered with it.
- N3. A version is the number of the holder's start, then the count within that start. A later
  start is newer, whatever the count.
- N4. Each answer carries the watcher's session: a number that is higher after each restart of the
  watcher. The holder keeps the answers of the newest session it has heard from, and drops an
  answer of an older one.
- N5. The watcher sends its answer again and again, also when it has no value yet. A lost answer
  and a restart are then noticed without any other message.
- N6. The number of the holder's start is higher after each restart: a clock that never goes back,
  not a count that starts again. A holder that reads a WATCH with a start above its own takes that
  start plus 1 as its own, because its clock went back.
- N7. The holder sends one VALUE for each WATCH that is behind its newest version, and one when
  the value changes. After a WATCH whose body names the holder's current start, which proves that
  the address reads the holder's datagrams, it also sends again after 50 ms, doubling up to 1 s,
  while the answer is behind, at most 8 times. A WATCH that is up to date gets a VALUE marked
  current, with no key and no body. A watch that sent nothing for `silence` is forgotten.
- N8. The watcher sends its WATCH every `refresh` (1 s), also with no value. A watch is live while
  the holder sent a VALUE for it within `silence`.

The bytes are in [Wire format](wire-format.md#datagrams). A datagram has at most 1152 bytes of key
and body. N7 and N8 are about time: the model does not check them.

### What it checks

The network is `musil.channels`: any message in flight can arrive next, can be lost, and can arrive
more than once. The holder changes the value once or twice in each start, and can restart. The
watcher can restart too, and then has no value.

| Property | Statement | Fails without |
|---|---|---|
| Never goes back | The watcher's version never gets lower. It says N1 again. | N1 |
| Versions are new | The holder never makes a version that it made before. | N6 |
| Arrives | After the last restart of either side, the watcher ends with the last version. | N2, N3, N4, N5 |

"Arrives" holds when a message that is sent again and again arrives at some point. On a network
that loses every message nothing arrives.

### What it does not prove

- Real time (N7, N8): the times, and how much traffic they make. There is no congestion control.
- The rule of N6 for a clock that went back, and the cap of 8 resends in N7. Tests of the code
  check both, and the times of N7 and N8.
- A network that changes bytes, and anyone who sends false messages.
- Where the number of a start comes from (N6). `udp_hold` takes the wall clock in microseconds.
- More than one key or watcher, and a value above one datagram.
- How often the watcher repeats its answer, and how much traffic that is.

## private and authenticated

!!! warning "Proposed"
    A proposal for need RF-29. It has no model yet and no code. The lead and Jorge decide the open
    points at the end before the first line of code.

Goal: messages that cross a network that the developer does not trust are private, and the
receiver knows that a holder of the key sent them. The keys must not depend only on elliptic
curves.

### The threat

- An attacker records traffic today and reads it when a quantum computer exists. This is the
  urgent one. It is about the **key exchange** and about the **cipher** that carries the data.
- An attacker sends, repeats, changes or reorders datagrams. This needs a **tag** on every
  message, and a rule against repeats.
- Forging a signature needs a quantum computer at the time of the attack, so signatures are less
  urgent than key exchange (Cloudflare, October 2025).

### What was checked (2026-12-24)

| Fact | Source | State |
|---|---|---|
| ML-KEM (FIPS 203) is final since 2024-08-13 | csrc.nist.gov/pubs/fips/203/final | Verified |
| X25519MLKEM768 for TLS 1.3 is RFC 10024, Proposed Standard, August 2026 | rfc-editor.org/info/rfc10024 | Verified |
| Python `ssl` takes the groups of the OpenSSL it is linked to. OpenSSL 3.5 or later has the hybrid as a default group | OpenSSL man pages, Tornado list | Secondary, not tested here |
| `SSLContext.set_ecdh_curve()` replaces the group list and turns the hybrid off | Tornado list | Secondary |
| `cryptography` 48 or later has ML-KEM and ML-DSA with OpenSSL 3.5 or later. 51.0.0 wheels bundle OpenSSL 4.1.1 | cryptography.io changelog | Verified in the changelog, wheels not tested |
| `liboqs-python` is a ctypes wrapper, and needs the `liboqs` C library installed apart | PyPI | Inferred |
| ML-KEM-768 public key is 1184 bytes and its ciphertext 1088 bytes | FIPS 203 | Not fetched, from memory |
| NSA CNSA 2.0 asks for ML-KEM-1024 and does not require a hybrid. Cloudflare and Google use the hybrid | Entrust, Cloudflare blog | Secondary. The NSA page gave 403 |
| No standard of DTLS 1.3 or Noise with ML-KEM exists for datagrams | search | Nothing found |

The key sizes are why one datagram cannot carry an ML-KEM handshake: the key and body of one
datagram are at most 1152 bytes, and the public key alone is 1184.

### Design

The core keeps no keys and no cipher. It reads and writes the bytes of a frame as today. The
protection is a layer in Python between the sockets and the core, in a new module `_secure.py`,
and `PeerState` does not change.

Three levels. Each one stands alone and a later one adds to the earlier.

**Level 1: a pre-shared key.** The developer gives every peer of a group the same 32 random
bytes. No public-key algorithm is used, so there is no elliptic curve and no lattice to break.
A 256-bit symmetric key keeps at least 128 bits of strength against a quantum computer.

- Cipher: AES-256-GCM or ChaCha20-Poly1305. The choice is made in the first issue and written in
  [Wire format](wire-format.md).
- A datagram is wrapped: a header with the sender's session id (16 random bytes, new at each
  start), a counter (8 bytes, from `0`, never reused) and a version, then the datagram as cipher
  text and a 16-byte tag. The header is authenticated and not hidden. The overhead is at most 48
  bytes, and the limit of 1200 bytes stays, so key and body get smaller by the overhead.
- The key of one sender is derived with HKDF-SHA-256 from the shared key and the session id of
  the sender. The nonce is the counter. A restart makes a new session id, so a nonce is never used
  twice with one key, even when the wall clock goes back.
- A receiver keeps a window of the last 64 counters of each session id, and drops a repeat. A
  repeated VALUE is harmless by rule N1, but a repeated WATCH would keep a dead watcher alive.
- A datagram with a wrong tag or an unknown version is dropped with no reply, like every other
  drop of [Datagrams](wire-format.md#datagrams), and it is counted.
- Limit: there is no forward secrecy. Whoever gets the shared key later reads the recorded
  traffic. Level 2 and 3 fix this for the connections that can use them.

**Level 2: a hybrid key exchange on streams.** A stream that uses TLS 1.3 gets X25519MLKEM768:
the data is safe if either X25519 or ML-KEM holds (RFC 10024).

- `ssl` needs OpenSSL 3.5 or later. At start the peer checks that the hybrid is offered and
  raises an error if it is not. It never falls back to a classical group in silence.
- The code never calls `set_ecdh_curve()`.
- Authentication of the peers: a certificate, or the shared key of Level 1 as a TLS PSK. A
  certificate signature is classical for now, which the threat above allows. Which one is open
  point 3.
- If TLS fails or the check fails, the connection closes and every request on it ends with an
  error, as in [Rules](operations.md). A request that was sent on a secure connection never goes
  out on a plain one.

**Level 3: a hybrid handshake for datagrams.** The ML-KEM public key does not fit in one
datagram, and no standard handshake exists for it (see the table). Two ways:

- The handshake is split in several datagrams and sent again until it is complete. This needs its
  own model, because it brings the loss, repeat and reorder problem back for the handshake.
- The two peers run Level 2 on a stream and take a fresh datagram key from it. The datagram
  layer needs a stream to the same peer.

Level 3 is a later release unless Jorge says otherwise. Until then datagrams have Level 1 only.

### Parameters

The default is ML-KEM-768 inside the hybrid, as Google and Cloudflare use. CNSA 2.0 asks for
ML-KEM-1024. The size is a setting and the first issue does not hard-code it.

### What the model must check

A new model, `models/secure.py`, with an attacker who can send, repeat, change and reorder any
datagram, and who does not have the key (the tag is an abstract value that only a holder can
make). Properties:

| Property | Statement | Fails without |
|---|---|---|
| No forgery | The receiver never takes a message that no holder sent. | the tag |
| No repeat | The receiver takes a counter of one session at most once. | the window |
| Never worse | With no attacker, the network model still holds: the watcher ends with the last version. | rules N1 to N6 |
| Restart is safe | A sender that restarts never uses a nonce twice with one key. | the session id |

### What it does not prove

- The strength of the cipher, of HKDF, of ML-KEM or of OpenSSL.
- Side channels, and how the developer keeps the key.
- Traffic analysis: sizes and times stay visible.
- Delay: an attacker can hold a datagram and send it later, inside the window. Rule N1 and the
  clock rules of `latest` limit the harm.
- Level 2 and 3: the model is for Level 1 first.

### Open points

1. **Dependency.** Level 1 needs an AEAD, so `cryptography` (48 or later) becomes a dependency of
   the package, or an optional extra. Jorge decides. The core stays free of crypto.
2. **Is Level 1 enough for rulfo-0.2?** The proposal: Level 1 on datagrams and Level 2 on
   streams are RF-29 for 0.2, and Level 3 is a later need.
3. **Authentication on streams:** a certificate, or the shared key as a TLS PSK. Check that
   Python 3.12 to 3.15 offer TLS PSK. This was not checked.
4. **Minimum OpenSSL.** Many Linux packages and some Python builds ship OpenSSL older than 3.5.
   The proposal is to refuse to start without the hybrid.
5. **ML-KEM-768 or 1024** as the default.

### Issues that follow

1. `models/secure.py` and the rules here, no code.
2. `_secure.py` with Level 1 on datagrams: wire format, tests, a proof for RF-29.
3. Level 2: the hybrid check and the TLS settings on streams, a proof for RF-29.
4. Level 3: a need of its own, with a model first.

## stored queue

!!! warning "Not built"
    There is no code for you to call.

The model is `models/stored_queue.py`: a message is stored by the sender and sent again until its
handler ran.

It is at least once: a handler of such a queue must accept the same message again.

### Run it

```bash
uv run python models/stored_queue.py
```

```bash
uv run pytest -q tests/test_stored_queue_model.py
```

### Rules

- U1. A message is queued when the sender has stored it.
- U2. It leaves the store only after the answer `ran`. `busy` does not remove it.
- U3. A message without that answer is sent again, each time as a request with the same id.
- U4. The receiver does not run an id that it remembers.
- U5. The receiver answers `ran` only after the handler finished.

### What it checks

The model has 1 or 2 messages. Connections can be cut, the sender can restart, the receiver can
crash while a handler runs, refuse a message as busy, and forget a finished id.

| Property | Statement | Fails without |
|---|---|---|
| Never lost | A queued message whose handler never finished is in the store. | U2, U5 |
| Runs once | A message runs once, and once more for each time the receiver forgot it at most. | U4 |
| Arrives | Every message runs, when the faults stop. | U3 |

Forgetting is the normal case, not a fault: a [request](model.md#request) keeps an id only until its
deadline and the keep time passed. A message that is sent again later runs again.

### What it does not prove

- Two receivers. With [workers](model.md#work), a message whose answer was lost can go to another
worker
  and run there too.
- Order. A second message can run before the first one.
- A limit of the store, and what happens to a message that fails every time.
- A store that loses what it said it wrote, and any code.

## publish

!!! warning "Not built"
    There is no code for you to call.

The model is `models/publish.py`: events that are not stored, sent to every subscriber.

### Run it

```bash
uv run python models/publish.py
```

```bash
uv run pytest -q tests/test_publish_model.py
```

### Rules

- P1. The publisher never waits for a subscriber.
- P2. Each subscriber has a queue of limited size. A full queue drops its oldest event.
- P3. Events have numbers, one after the other. A subscriber counts what it missed from them.
- P4. No event is sent twice. A queue lasts for one connection.
- P5. On each connection the publisher first says its newest number.

### What it checks

The model has 3 or 4 events and two subscribers. Connections can be cut, and a subscriber can stop
reading.

| Property | Statement | Fails without |
|---|---|---|
| Bounded | The publisher keeps at most a queue of events for each subscriber. | P2 |
| No number twice | A subscriber's program gets no event twice. | P4 |
| Told | When nothing is left to send, each connected subscriber knows of every event, received or missed. | P5 |
| Goes on | Every event is published, also when a subscriber stops reading. | P1 |

### What it does not prove

- A subscriber that never connects again learns nothing of what it missed.
- A publisher that restarts (its numbers start again) and a subscriber that joins late (it would
  count every earlier event as missed). Both need a rule before any code.
- Topics, patterns of topics, memory in bytes, and any code.

## streams

!!! warning "Not built"
    There is no code for you to call.

The model is `models/streams.py`: one request over two ordered streams of one connection, as QUIC
offers them.

### Run it

```bash
uv run python models/streams.py
```

```bash
uv run pytest -q tests/test_streams_model.py
```

### Rules

Today's rules take one ordered stream for granted. With several streams they need these:

- R1. No frame of another stream is read before the CLOCK of the connection.
- R2. All frames of one id in one direction go on one stream: the request and its STOP, the
  replies and the END.

### What it checks

The model has one request with two replies, and both sides read as today. The requester can stop.

| Property | Statement | Fails without |
|---|---|---|
| No protocol error | No connection is closed for a frame before the CLOCK. | R1 |
| Stop holds | No handler starts after the replier read the STOP of its request. | R2 |
| Completes | A request that nobody stops is completed. | R2 |

### What it does not prove

- Cuts and reconnects. A STOP sent on a later connection has no stream of its request there: it
  needs a rule.
- `latest`: an UNWATCH on another stream than its WATCH can arrive first and stop nothing.
- Chunks: DATA before its offer, or an ACK out of order, close the connection today.
- The link check, two requests, and any code.
