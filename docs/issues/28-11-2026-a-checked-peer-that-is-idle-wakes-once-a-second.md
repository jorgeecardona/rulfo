---
title: "A checked Peer that is idle wakes once a second"
status: open
area: python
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
