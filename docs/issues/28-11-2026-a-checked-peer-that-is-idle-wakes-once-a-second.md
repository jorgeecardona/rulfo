---
title: "A checked Peer that is idle wakes once a second"
status: done
area: python
fixed_in: 0.1.35
filed: 2026-11-28
scope: S
verify: probe
---

Source: Fable review of the link check.

With the link check on, each connected `Peer` calls `rf_poll` once in each step (1 s with the
defaults). Fable measured 44 microseconds of CPU for each `Peer` each second on a loaded machine,
against 0.2 before: about half a core for 10000 connections. `rf_poll` and `rf_next_time` read all
`max_ids` slots on each call.

Do it when a user has that many connections: a longer step, or the ordered list of times of the
issue about ids.

Fixed in 0.1.35: the ids have an index, a step has no 1 s limit, and a `Peer` with no open
request sleeps until the core asks. Measured with 1000 connected idle `Peer` objects in one
process, in CPU microseconds for each `Peer` each second:

| | Wakes each second | CPU |
|---|---|---|
| 0.1.31 | 1.10 | 67 |
| with the index | 1.10 | 24 |
| with the longer step and sleep | 0.49 | 11 |
