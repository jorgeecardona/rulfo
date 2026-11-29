---
title: "A request that is stopped without a connection runs to its end"
status: done
area: core
fixed_in: 0.1.34
filed: 2026-11-28
scope: S
verify: test
needs: [RF-16]
---

Source: the review of STOP (rules 17 and 18 in `docs/operations.md`).

`rf_stop` returns `RF_OFFLINE` when there is no connection that can be used, and frees the
request. No STOP is sent on the next connection, so a handler that runs on the other side goes
on to its end or to its deadline.

To fix it, the core keeps the ids to stop until their deadline, and gives an event for each on
the next connection. That costs one slot for each id, in `max_requests` or in a table of its own.

Do it when a program reconnects often and has handlers that run long.

Fixed in 0.1.34: the core keeps the request and sends the STOP on a later connection.
