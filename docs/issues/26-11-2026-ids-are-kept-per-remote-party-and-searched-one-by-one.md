---
title: "Ids are kept for one remote party and searched one by one"
status: done
area: core
fixed_in: 0.1.37
filed: 2026-11-26
scope: M
verify: test
---

Source: Fable review of commits `d3cd3c4` to `6adcdee`.

The id store is part of `rf_peer`. A copy that reaches another `rf_peer` runs again. A replier
that takes one request id from several remote parties needs a store that its peers share.

Every call that looks up an id or a time reads all `max_ids` slots. A store of many thousand ids
needs a hash table and an ordered list of times.

Do both when a user of rulfo needs one of them.

Fixed in 0.1.37: the ids have a hash table and a heap of times (0.1.32), and the peers of one
party can share a store, `rf_ids` in C and `Server(party_of=...)` in Python. A store is never
shared between parties, and stays in one process.
