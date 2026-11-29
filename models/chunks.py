"""Model of a large body sent in chunks, which goes on after a reconnect.

``rulfo`` does not send chunks yet: the rules here are the design, checked before the code.
``Rules()`` is the design. Every other value of a field switches one rule off, and a test shows
which property then fails.

One sender has a body of ``chunks`` chunks. One receiver puts them together and gives the whole
body to its program. A connection is an ordered stream in each direction, and what is on it is
lost when it ends. The receiver can restart, and then it has nothing.

On each connection the sender first offers the body (rule C1). The receiver answers with the number
of chunks that it has (rule C2), and the sender goes on from there (rule C3).

Run: python models/chunks.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import cast

from musil import Action, LivenessResult, Model, Result, check, check_liveness

OFFER = -1  # on the way to the receiver: the offer. Every other number is a chunk.


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the sizes and the faults of a run.

    - ``waits_for_offset``: on a new connection the sender sends no chunk before it read the
      receiver's number (rule C3). False sends from the last number it read on any connection.
    - ``keeps_partial``: the receiver keeps the chunks when a connection ends (rule C4).
    - ``remembers_done``: the receiver keeps the fact that it gave the body to its program (C5).
    - ``reads_old``: what was on the way when a connection ended arrives on the next one.
    - ``window``: how many chunks can be sent beyond the last number the sender read (C6).
    """

    chunks: int = 3
    window: int = 2
    waits_for_offset: bool = True
    keeps_partial: bool = True
    remembers_done: bool = True
    reads_old: bool = False
    cuts: int = 2
    restarts: int = 1


@dataclass(frozen=True)
class World:
    """The sender, the receiver and the connection."""

    up: bool = False
    forward: tuple[int, ...] = ()  # on the way to the receiver
    back: tuple[int, ...] = ()  # numbers of chunks, on the way to the sender
    offered: bool = False  # on this connection
    next: int | None = None  # the next chunk to send. None: not known on this connection
    read: int = 0  # the last number the sender read
    highest: int = 0  # the highest number it ever read
    have: int = 0  # chunks the receiver has, from the first one without a gap
    given: int = 0  # how often the program got the body
    cuts: int = 0
    restarts: int = 0
    gap: bool = False  # a chunk arrived that was not the next one
    sent_again: bool = False  # a chunk that the sender knew had arrived, and no restart


def _connect(w: World) -> World:
    return replace(w, up=True)


def _ended(rules: Rules, w: World) -> World:
    """The connection ends. Rule C4 and rule C5 say what the receiver keeps."""
    done = w.have == rules.chunks
    forgets = (done and not rules.remembers_done) or (not done and not rules.keeps_partial)
    return replace(
        w,
        up=False,
        forward=w.forward if rules.reads_old else (),
        back=w.back if rules.reads_old else (),
        offered=False,
        next=None,
        have=0 if forgets else w.have,
    )


def _cut(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return w.up and w.cuts < rules.cuts

    return Action("cut", guard, lambda w: replace(_ended(rules, w), cuts=w.cuts + 1))


def _restart(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        return replace(_ended(rules, w), have=0, restarts=w.restarts + 1)

    return Action("restart", lambda w: w.restarts < rules.restarts, apply)


def _offer(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        start = None if rules.waits_for_offset else w.read
        return replace(w, offered=True, next=start, forward=(*w.forward, OFFER))

    return Action("offer", lambda w: w.up and not w.offered, apply, fair="weak")


def _send(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return (
            w.up
            and w.offered
            and w.next is not None
            and w.next < rules.chunks
            and w.next - w.read < rules.window
        )

    def apply(w: World) -> World:
        chunk = cast("int", w.next)  # the guard: it is known
        again = chunk < w.highest and w.restarts == 0
        return replace(
            w,
            forward=(*w.forward, chunk),
            next=chunk + 1,
            sent_again=w.sent_again or again,
        )

    return Action("send", guard, apply, fair="weak")


def _receive(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        message, rest = w.forward[0], w.forward[1:]
        have, given, gap = w.have, w.given, w.gap
        if message == have:
            have += 1
            if have == rules.chunks:
                given += 1
        elif message != OFFER:
            gap = True
        return replace(w, forward=rest, back=(*w.back, have), have=have, given=given, gap=gap)

    return Action("receive", lambda w: w.up and bool(w.forward), apply, fair="weak")


def _read(w: World) -> World:
    number, rest = w.back[0], w.back[1:]
    # The first number on a connection says where to go on.
    start = number if w.next is None and w.offered else w.next
    return replace(w, back=rest, next=start, read=number, highest=max(w.highest, number))


def _invariants(rules: Rules) -> dict[str, Callable[[World], bool]]:
    def no_gap(w: World) -> bool:
        """Each chunk that arrives is the one the receiver needs next."""
        return not w.gap

    def given_once(w: World) -> bool:
        """The program gets the body once, and once more after each restart at most."""
        return w.given <= 1 + w.restarts

    def goes_on(w: World) -> bool:
        """After a reconnect, no chunk that the sender knows had arrived is sent again."""
        return not w.sent_again

    def window(w: World) -> bool:
        """At most ``window`` chunks are on the way."""
        return sum(message != OFFER for message in w.forward) <= rules.window

    return {"no-gap": no_gap, "given-once": given_once, "goes-on": goes_on, "window": window}


def chunks_model(rules: Rules | None = None) -> Model[World]:
    """One body, one sender and one receiver under ``rules``."""
    rules = rules or Rules()
    return Model(
        init=World(),
        actions=[
            Action("connect", lambda w: not w.up, _connect, fair="weak"),
            _cut(rules),
            _restart(rules),
            _offer(rules),
            _send(rules),
            _receive(rules),
            Action("read", lambda w: w.up and bool(w.back), _read, fair="weak"),
        ],
        invariants=_invariants(rules),
        terminal=lambda w: w.have == rules.chunks,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(chunks_model(rules))


def check_arrives(rules: Rules | None = None) -> LivenessResult[World]:
    """The program gets the body: cuts and restarts are limited, every other action happens."""
    own = ["connect", "offer", "send", "receive", "read"]
    return check_liveness(chunks_model(rules), goal=lambda w: w.given >= 1, fair=own)


def main() -> int:
    print("=== safety: 3 chunks, 2 cuts, 1 restart ===")
    print(check_safety())

    print("\n=== the program gets the body ===")
    print(check_arrives())

    print("\n=== 4 chunks, window 3, 3 cuts, 2 restarts ===")
    print(check_safety(Rules(chunks=4, window=3, cuts=3, restarts=2)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
