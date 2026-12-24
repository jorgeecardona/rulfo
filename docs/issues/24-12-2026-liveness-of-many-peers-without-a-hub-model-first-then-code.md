---
title: "Liveness of many peers without a hub: model first, then code"
status: open
area: core
owner: null
filed: 2026-12-24
needs:
  - RF-27
scope: L
verify: test
---

Serves RF-27: many peers learn which of them are alive, with no server that all depend on. Jorge's case: 3 laptops on one network. cabildo CONNECT-6 depends on it.

State today: RF-28 is built (`LatestState`, `udp_hold`, `udp_watch`, pipeline 3243372980 passed). A peer can hold the newest value of a key and others can watch it over UDP. `Server` has `presence_key` for who is connected to one server only (`docs/server.md#who-is-connected`). Nothing says who is alive across peers with no central server.

Do, in this order, one commit each:

1. Model first: `models/liveness.py` (musil), with `docs/designs.md` section and rules written before code. Each peer holds one `latest` key (its own heartbeat) and watches the keys of the others. Properties: a peer that stopped is reported not alive within a bound; a live peer is never reported dead for good (it comes back after a lost packet); a restarted peer is alive again. Each property needs a test where it fails with a rule off (see AGENTS.md, Gotchas). Use the network of `models/network.py`: messages can be lost, repeated or reordered. Decide in the design page how a peer finds the others (a list of addresses, or a broadcast), and say what it does not prove.
2. `LivenessState` in `src/rulfo/_state.py` on top of `LatestState`, no I/O, and a conformance test replaying the model runs.
3. The asyncio layer in `_udp.py` style: join a group of peers, `alive()` and a way to wait for a change. Fake-clock tests for the times.
4. Example in `examples/`, page `docs/liveness.md`, and the RF-27 test proof in `product/needs/release-0.2.yaml`.

Done: `make check` passes, the model fails when any rule is removed, and the RF-27 proof is listed.

Not in this issue: encryption (RF-29), a hub or any single server. Ask the pm role for acceptance and the cabildo lead for how CONNECT-6 will call it.