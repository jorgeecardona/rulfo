---
title: "Streams: a lost packet or a large body delays only its own message"
status: open
area: core
owner: null
filed: 2026-12-24
needs:
  - RF-21
scope: L
verify: test
---

Serves RF-21: on one connection with many messages, a lost packet or a large body delays only the message it belongs to.

State today: one ordered stream for each connection. A large body or a lost packet delays every message behind it. `docs/designs.md#streams` is marked "Not built". The model `models/streams.py` is checked: one control stream and one stream for each request id, a stream keeps its order, frames of two streams arrive in any order. `docs/model.md` holds the rules.

Do, in this order, one commit each:

1. Close the design: read `docs/designs.md#streams` and `models/streams.py`, write what is missing so that a wire change can follow (how a stream is opened and ended, what a lost stream does to the others, how the transports carry it). Change the model and `docs/operations.md` before any code.
2. The wire format and the C core: stream ids in the frames, in `core/`, with `docs/wire-format.md`, `core/tests/` and `make fuzz`.
3. The transport: map streams onto a transport that has them (QUIC) or onto several connections; say which in the design page. `docs/transports.md` changes with it.
4. Tests that show the property: a lost or slow stream of one request, and the others finish on time (a measured bound, with a fake clock where possible). Page and the RF-21 proof in `product/needs/release-0.2.yaml`.

Done: `make check`, `make fuzz` and `sh scripts/test-python` pass, and the RF-21 proof is listed.

Not in this issue: encryption (RF-29). If the transport choice needs a library, ask the lead role before adding a dependency.