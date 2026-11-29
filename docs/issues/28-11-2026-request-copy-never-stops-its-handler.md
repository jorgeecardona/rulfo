---
title: "request_copy never stops its handler"
status: done
area: python
fixed_in: 0.1.38
filed: 2026-11-28
scope: S
verify: test
needs: [RF-16]
---

Source: the review of STOP (rule 17 in `docs/operations.md`).

Cancelling `Peer.request_copy` sends no STOP. A second process may send the same id, and a
handler that was cancelled gives that process `expired`. `Peer` cannot know whether such a
process exists.

A program that knows it is the only sender has no way to say so. One way: an argument of
`request_copy` that says "no other process sends this id", which makes a cancelled call send the
STOP as `request` does.

Do it when a program asks for it.

Fixed in 0.1.38: `request_copy(..., stop=True)`, also on `Server`.
