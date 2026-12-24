---
title: A test of latest over the memory pair with repeat and reorder
status: open
area: python
owner: null
filed: 2026-12-24
needs:
  - RF-28
scope: XS
verify: test
---

Serves RF-28. The pm accepted RF-28 and found a gap: the proofs show packet loss directly, but repeat and reorder only through the replay of `models/network.py` in `tests/test_conformance.py`.

Do: add one test in `tests/test_latest_udp.py` that runs `udp_hold` and `udp_watch` over the memory pair (the in-process datagram pair that the file already uses) with a network that delivers some datagrams twice and some in a different order. Done: the watcher ends with the newest value and its version never goes back. The test fails when rule N1 (a version is taken only when higher) is removed in `LatestState`. List it as a proof of RF-28 in `product/needs/release-0.2.yaml`.