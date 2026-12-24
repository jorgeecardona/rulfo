---
title: "LatestState in Python: the newest value of a key over UDP"
status: done
area: python
owner: null
filed: 2026-12-24
fixed_in: c11779e0ae96c244c0af59d8c3379025ffda6731
needs:
  - RF-28
scope: L
verify: test
---

Serves RF-28: the newest value of a key reaches another machine over UDP, with no open connection.

State today (commit 8eb0cfe): the C core has `rf_dgram_decode`, `rf_dgram_encode` and `rf_dgram_take` (`core/src/dgram.c`, `core/include/rulfo.h`). They hold the stateless rules and the watcher's rules N1 and N3. Nothing sends a datagram yet. The specification is `docs/designs.md#network`, `docs/wire-format.md#datagrams` and `models/network.py`.

Do, in this order, one commit each:

1. `LatestState` in `src/rulfo/_state.py` (the only Python code that calls the core): the holder side (rules N2, N6, N7) and the watcher side (N1, N3, N4, N5, N8). No socket and no clock inside: time comes in as an argument, like `PeerState`.
2. A conformance test in `tests/test_conformance.py` that replays runs of `models/network.py` on `LatestState`. It must fail when N1, N2, N3, N4, N5 or N6 is removed from the code.
3. `udp_hold` and `udp_watch` in a new module that owns the asyncio UDP socket and reads the clock. Real time rules N7 and N8 get tests with a fake clock.
4. An example in `examples/` and the page `docs/latest.md`. `tests/test_examples.py` compares the output with the `text` block of the page.

Done: `make check` passes and `product/needs/release-0.2.yaml` lists a passing test proof for RF-28 (run `prodc` lint). A change to the bytes needs `docs/wire-format.md`, `core/tests/` and `make fuzz`. A change to the rules needs the model and `docs/designs.md` first.

Not in this issue: encryption and authentication (RF-29), more than one key or watcher, a value above one datagram. The pm role (dapper-chappie-55515) holds acceptance.