"""Model of a body that is still being produced, such as live audio, sent piece by piece.

``rulfo`` does not send such a body yet: the rules here are the design, checked before the code.
``Rules()`` is the design. Every other value of a field switches one rule off, and a test shows
which property then fails.

The length is not known at the start. The receiver gives each piece to its program as it arrives,
and the sender keeps a piece only until the receiver took it. So a receiver that restarts cannot
always get the body from the start again: the body then fails. The rules are in
``docs/model.md``.

Run: python models/stream_body.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import cast

from musil import Action, LivenessResult, Model, Result, check, check_liveness

REFUSE = -1  # on the way to the sender. Every other number counts pieces.


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the sizes and the faults of a run.

    - ``keeps_until_taken``: the sender keeps a piece until the receiver answered that it has it
      (rule S4). False drops it when it is sent.
    - ``waits_for_offset``: on a new connection the sender sends nothing before it read the
      receiver's number (S5). False goes on after the last piece it sent.
    - ``refuses_hole``: a receiver that lacks a piece the sender dropped refuses the body (S6).
    - ``ends_on_last``: the body is whole when the piece marked as last arrived (S2). False takes
      the end of a connection for the end of the body.
    """

    pieces: int = 3
    window: int = 2
    keeps_until_taken: bool = True
    waits_for_offset: bool = True
    refuses_hole: bool = True
    ends_on_last: bool = True
    cuts: int = 2
    restarts: int = 1


@dataclass(frozen=True)
class Frame:
    """A frame to the receiver: an offer, or a piece. ``number`` is its place in the body."""

    offer: bool
    number: int  # of an offer: the first piece that the sender still has


@dataclass(frozen=True)
class World:
    """The sender, the receiver and the connection."""

    up: bool = False
    forward: tuple[Frame, ...] = ()
    back: tuple[int, ...] = ()
    # the sender
    produced: int = 0
    first: int = 0  # the first piece it still has
    offered: bool = False  # on this connection
    next: int | None = None  # the next piece to send. None: not known on this connection
    sent: int = 0  # pieces it ever sent
    failed: bool = False
    # the receiver
    got: int = 0  # pieces its program has, from the first one
    whole: bool = False  # its program was told that the body is complete
    # what happened
    cuts: int = 0
    restarts: int = 0
    hole: bool = False  # a piece arrived that was not the next one


def _ended(rules: Rules, w: World) -> World:
    whole = w.whole or (not rules.ends_on_last and w.got > 0)
    return replace(w, up=False, forward=(), back=(), offered=False, next=None, whole=whole)


def _cut(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return w.up and w.cuts < rules.cuts

    return Action("cut", guard, lambda w: replace(_ended(rules, w), cuts=w.cuts + 1))


def _restart(rules: Rules) -> Action[World]:
    """The receiver restarts: its program starts again with nothing."""

    def apply(w: World) -> World:
        return replace(_ended(rules, w), got=0, whole=False, restarts=w.restarts + 1)

    return Action("restart", lambda w: w.restarts < rules.restarts, apply)


def _produce(rules: Rules) -> Action[World]:
    """The program produces a piece. It waits while the window is full (rule S7)."""

    def guard(w: World) -> bool:
        return not w.failed and w.produced < rules.pieces and w.produced - w.first < rules.window

    return Action("produce", guard, lambda w: replace(w, produced=w.produced + 1), fair="weak")


def _offer(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        start = None if rules.waits_for_offset else w.sent
        offer = Frame(offer=True, number=w.first)
        return replace(w, offered=True, next=start, forward=(*w.forward, offer))

    def guard(w: World) -> bool:
        return w.up and not w.offered and not w.failed

    return Action("offer", guard, apply, fair="weak")


def _send(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return w.up and not w.failed and w.next is not None and w.next < w.produced

    def apply(w: World) -> World:
        number = cast("int", w.next)  # the guard: it is known
        first = w.first if rules.keeps_until_taken else max(w.first, number + 1)
        return replace(
            w,
            forward=(*w.forward, Frame(offer=False, number=number)),
            next=number + 1,
            sent=max(w.sent, number + 1),
            first=first,
        )

    return Action("send", guard, apply, fair="weak")


def _receive(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        frame, rest = w.forward[0], w.forward[1:]
        w = replace(w, forward=rest)
        if frame.offer:
            if rules.refuses_hole and w.got < frame.number:
                return replace(w, back=(*w.back, REFUSE))
        elif frame.number == w.got:
            got = w.got + 1
            w = replace(w, got=got, whole=w.whole or got == rules.pieces)
        else:
            w = replace(w, hole=True)
        return replace(w, back=(*w.back, w.got))

    return Action("receive", lambda w: w.up and bool(w.forward), apply, fair="weak")


def _read(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        number, rest = w.back[0], w.back[1:]
        if number == REFUSE:
            return replace(w, back=rest, failed=True)
        # The first number on a connection says where to go on, and the sender has no piece
        # before ``first``.
        start = max(number, w.first) if w.next is None and w.offered else w.next
        first = max(w.first, number) if rules.keeps_until_taken else w.first
        return replace(w, back=rest, next=start, first=first)

    return Action("read", lambda w: w.up and bool(w.back), apply, fair="weak")


def _invariants(rules: Rules) -> dict[str, Callable[[World], bool]]:
    def no_hole(w: World) -> bool:
        """Each piece that arrives is the next one for the receiver's program."""
        return not w.hole

    def whole_is_whole(w: World) -> bool:
        """A body that the program takes for complete has every piece."""
        return not w.whole or w.got == rules.pieces

    def fails_only_after_restart(w: World) -> bool:
        """A body fails only when a receiver restarted."""
        return not w.failed or w.restarts > 0

    return {
        "no-hole": no_hole,
        "whole-is-whole": whole_is_whole,
        "fails-only-after-restart": fails_only_after_restart,
    }


def stream_body_model(rules: Rules | None = None) -> Model[World]:
    """One body, one sender and one receiver under ``rules``."""
    rules = rules or Rules()
    return Model(
        init=World(),
        actions=[
            Action("connect", lambda w: not w.up, lambda w: replace(w, up=True), fair="weak"),
            _cut(rules),
            _restart(rules),
            _produce(rules),
            _offer(rules),
            _send(rules),
            _receive(rules),
            _read(rules),
        ],
        invariants=_invariants(rules),
        terminal=lambda w: w.whole or w.failed,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(stream_body_model(rules))


def check_arrives(rules: Rules | None = None) -> LivenessResult[World]:
    """The program gets the whole body, when the receiver does not restart and cuts stop."""
    rules = replace(rules or Rules(), restarts=0)
    own = ["connect", "produce", "offer", "send", "receive", "read"]
    return check_liveness(stream_body_model(rules), goal=lambda w: w.whole, fair=own)


def main() -> int:
    print("=== safety: 3 pieces, window 2 ===")
    print(check_safety())

    print("\n=== the program gets the whole body ===")
    print(check_arrives())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
