---
title: Blocking calls for programs that do not use asyncio
status: open
area: python
owner: null
filed: 2026-12-24
needs:
  - RF-23
scope: M
verify: test
---

Serves RF-23: a program with no asyncio, such as a training loop, sends and answers requests with calls that block.

State today: `Peer` and `Server` are asyncio only (`src/rulfo/_peer.py`, `_server.py`). The core and `PeerState` (`_state.py`) have no I/O, so a blocking layer needs no change in them.

Do, one commit each:

1. A short design note in `docs/designs.md` (the choice and why): a blocking `Peer` that runs the asyncio `Peer` on one background thread with its own event loop, and calls that wait on a `concurrent.futures.Future`; versus a second implementation on sockets. Take the first unless a test shows a reason not to. State what happens when a call is made from inside a running event loop (refuse with a clear error), on a deadline, and when the process stops (every request still ends, rulfo's contract).
2. The blocking API: `request`, `request_stream` (an iterator of replies, ends when the request ends), `serve` with a handler that is a plain function, and `close`. Typed, in `src/rulfo/`, exported in `__init__.py`.
3. Tests: a blocking client against a blocking server, against the asyncio one, a deadline, a call from a running loop, and a handler that raises. Each request ends: add a test that closes the peer during a request.
4. Example in `examples/` (a training loop asks a worker), page `docs/blocking.md`, and the RF-23 proof in `product/needs/release-0.2.yaml`.

Done: `make check` passes on CPython 3.12 to 3.15 (`sh scripts/test-python`) and the RF-23 proof is listed.

Not in this issue: free-threaded builds, Windows.