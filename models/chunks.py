"""Model of a large body sent in chunks, which goes on after a reconnect.

The rules here are checked before the code. ``Rules()`` is the design. Every other value of a field switches one rule off, and a test shows
which property then fails.

One sender has a body of ``chunks`` chunks for one id. One receiver puts them together and gives
the whole body to its program. A connection is an ordered stream in each direction, and what is on
it is lost when it ends. The receiver can restart, and then it has nothing. The sender can restart
too, and then offers another body under the same id.

On each connection the sender first offers the body, with a tag that names this body (rules C1 and
C7). The receiver answers with the number of chunks that it has (C2), and the sender goes on from
there (C3). The rules are in ``docs/model.md``.

Run: python models/chunks.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal, cast

from musil import Action, LivenessResult, Model, Result, check, check_liveness

REFUSE = -1  # on the way to the sender. Every other number counts chunks.

type Kind = Literal["offer", "chunk", "stop"]


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the sizes and the faults of a run.

    - ``waits_for_offset``: on a new connection the sender sends no chunk before it read the
      receiver's number (rule C3). False sends from the last number it read on any connection.
    - ``keeps_partial``: the receiver keeps the chunks when a connection ends (rule C4).
    - ``remembers_done``: the receiver keeps the fact that it gave the body to its program (C5).
    - ``checks_tag``: an offer with another tag drops the chunks of the earlier body (C7).
    - ``frees``: the receiver keeps no chunk of a body that is over for it (C8, C9).
    - ``reserves``: the receiver reserves the whole body at the offer, and refuses an offer above
      its ``budget`` of chunks (C10). False takes any offer.
    - ``sender_ends``: the sender sends nothing after its deadline, a stop or a refusal (C8, C9).
    - ``reads_old``: what was on the way when a connection ended arrives on the next one.
    - ``window``: how many chunks can be sent beyond the last number the sender read (C6).
    - ``cuts``, ``restarts`` (receiver), ``new_bodies`` (sender restarts), ``refusals``,
      ``stops``: how often each can happen. ``deadline``: whether the deadline passes.
    """

    chunks: int = 3
    window: int = 2
    waits_for_offset: bool = True
    keeps_partial: bool = True
    remembers_done: bool = True
    checks_tag: bool = True
    frees: bool = True
    reserves: bool = True
    budget: int = 3
    sender_ends: bool = True
    reads_old: bool = False
    cuts: int = 2
    restarts: int = 1
    new_bodies: int = 1
    refusals: int = 1
    stops: int = 1
    deadline: bool = True


@dataclass(frozen=True)
class Frame:
    """A frame to the receiver.

    ``tag`` names the body, ``offset`` the chunk. ``marked``: an offer was sent for the id before.
    """

    kind: Kind
    tag: int = 0
    offset: int = 0
    marked: bool = False


@dataclass(frozen=True)
class World:
    """The sender, the receiver and the connection."""

    up: bool = False
    forward: tuple[Frame, ...] = ()  # on the way to the receiver
    back: tuple[int, ...] = ()  # numbers of chunks, or REFUSE, on the way to the sender
    # the sender
    tag: int = 0  # of the body that it has now
    offered: bool = False  # on this connection
    asked: bool = False  # on some connection
    ever: bool = False  # by this sender or one before it
    next: int | None = None  # the next chunk to send. None: not known on this connection
    read: int = 0  # the last number it read
    sender_over: bool = False  # deadline, stop or refusal
    # the receiver
    parts: tuple[int, ...] = ()  # the tag of each chunk it holds, from the first one
    kept: int | None = None  # the tag of the body that the chunks are of
    done: bool = False  # it gave a body to its program
    receiver_over: bool = False  # deadline, stop or refusal
    given: int = 0
    peak: int = 0  # the most chunks it held at once, the last one of a body included
    # what happened, and what the properties look at
    highest: int = 0  # the highest number this sender read from this receiver
    cuts: int = 0
    restarts: int = 0
    new_bodies: int = 0
    refusals: int = 0
    stops: int = 0
    gap: bool = False  # a chunk arrived that was not the next one
    mixed: bool = False  # chunks of two bodies were joined
    sent_again: bool = False  # a chunk that the sender knew had arrived
    sent_late: bool = False  # a chunk sent after the sender's end


def _ended(rules: Rules, w: World) -> World:
    """The connection ends. Rules C4 and C5 say what the receiver keeps."""
    return replace(
        w,
        up=False,
        forward=w.forward if rules.reads_old else (),
        back=w.back if rules.reads_old else (),
        offered=False,
        next=None,
        parts=w.parts if rules.keeps_partial else (),
        done=w.done and rules.remembers_done,
    )


def _cut(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return w.up and w.cuts < rules.cuts

    return Action("cut", guard, lambda w: replace(_ended(rules, w), cuts=w.cuts + 1))


def _restart(rules: Rules) -> Action[World]:
    """The receiver restarts: it has nothing."""

    def apply(w: World) -> World:
        return replace(
            _ended(rules, w),
            parts=(),
            kept=None,
            done=False,
            receiver_over=False,
            highest=0,
            restarts=w.restarts + 1,
        )

    return Action("restart", lambda w: w.restarts < rules.restarts, apply)


def _new_body(rules: Rules) -> Action[World]:
    """The sender restarts, or its handler runs again: another body under the same id."""

    def apply(w: World) -> World:
        return replace(
            _ended(rules, w),
            tag=w.tag + 1,
            asked=False,
            read=0,
            highest=0,
            sender_over=False,
            new_bodies=w.new_bodies + 1,
        )

    return Action("new_body", lambda w: w.new_bodies < rules.new_bodies, apply)


def _offer(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return w.up and not w.offered and not w.sender_over

    def apply(w: World) -> World:
        start = None if rules.waits_for_offset else w.read
        offer = Frame("offer", w.tag, marked=w.ever)
        forward = (*w.forward, offer)
        return replace(w, offered=True, asked=True, ever=True, next=start, forward=forward)

    return Action("offer", guard, apply, fair="weak")


def _send(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return (
            w.up
            and w.offered
            and not (w.sender_over and rules.sender_ends)
            and w.next is not None
            and w.next < rules.chunks
            and w.next - w.read < rules.window
        )

    def apply(w: World) -> World:
        offset = cast("int", w.next)  # the guard: it is known
        return replace(
            w,
            forward=(*w.forward, Frame("chunk", w.tag, offset)),
            next=offset + 1,
            sent_again=w.sent_again or offset < w.highest,
            sent_late=w.sent_late or w.sender_over,
        )

    return Action("send", guard, apply, fair="weak")


def _refused(rules: Rules, w: World, *, marked: bool) -> World:
    """The receiver refuses the offer, and the body is over for it (C9)."""
    w = _over(rules, w)
    # Rule 11 of ``request``: a copy that is marked is not answered with a refusal.
    return w if marked else replace(w, back=(*w.back, REFUSE))


def _take_offer(rules: Rules, w: World, frame: Frame) -> World:
    """Rule C10: an offer above the budget is refused. Rule C7: another tag is another body."""
    if rules.reserves and rules.chunks > rules.budget:
        return _refused(rules, w, marked=frame.marked)
    tag = frame.tag
    if rules.checks_tag and tag != w.kept:
        w = replace(w, parts=())
    w = replace(w, kept=tag)
    return replace(w, back=(*w.back, rules.chunks if w.done else len(w.parts)))


def _take_chunk(rules: Rules, w: World, frame: Frame) -> World:
    if w.done or frame.offset != len(w.parts):
        w = replace(w, gap=True)
    else:
        mixed = w.mixed or any(tag != frame.tag for tag in w.parts)
        w = replace(w, parts=(*w.parts, frame.tag), mixed=mixed)
        w = replace(w, peak=max(w.peak, len(w.parts)))
        if len(w.parts) == rules.chunks:  # rule C5: the program has it, the chunks go
            w = replace(w, parts=(), done=True, given=w.given + 1)
    return replace(w, back=(*w.back, rules.chunks if w.done else len(w.parts)))


def _over(rules: Rules, w: World) -> World:
    """The body is over for the receiver: rules C8 and C9."""
    return replace(w, receiver_over=True, parts=() if rules.frees else w.parts)


def _receive(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        frame, rest = w.forward[0], w.forward[1:]
        w = replace(w, forward=rest)
        if w.receiver_over:  # it drops what comes for the body
            return w
        if frame.kind == "stop":  # of a body that it knows nothing of: dropped
            return _over(rules, w) if w.kept is not None or w.done else w
        if frame.kind == "offer":
            return _take_offer(rules, w, frame)
        return _take_chunk(rules, w, frame)

    return Action("receive", lambda w: w.up and bool(w.forward), apply, fair="weak")


def _refuse(rules: Rules) -> Action[World]:
    """The receiver refuses an offered body: too large, or no room for it."""

    def guard(w: World) -> bool:
        head = w.forward[0] if w.up and w.forward else None
        free = not w.done and not w.receiver_over
        return head is not None and head.kind == "offer" and free and w.refusals < rules.refusals

    def apply(w: World) -> World:
        marked = w.forward[0].marked
        return _refused(
            rules, replace(w, forward=w.forward[1:], refusals=w.refusals + 1), marked=marked
        )

    return Action("refuse", guard, apply)


def _read(w: World) -> World:
    number, rest = w.back[0], w.back[1:]
    if number == REFUSE:
        return replace(w, back=rest, sender_over=True)
    # The first number on a connection says where to go on.
    start = number if w.next is None and w.offered else w.next
    return replace(w, back=rest, next=start, read=number, highest=max(w.highest, number))


def _stop(rules: Rules) -> Action[World]:
    """The program of the sender stops waiting.

    The STOP can be lost. Without a connection none is sent here.
    """

    def guard(w: World) -> bool:
        return w.stops < rules.stops and not w.sender_over

    def apply(w: World) -> World:
        forward = (*w.forward, Frame("stop", w.tag)) if w.up and w.asked else w.forward
        return replace(w, sender_over=True, forward=forward, stops=w.stops + 1)

    return Action("stop", guard, apply)


def _sender_deadline(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return rules.deadline and not w.sender_over

    return Action("sender_deadline", guard, lambda w: replace(w, sender_over=True))


def _receiver_deadline(rules: Rules) -> Action[World]:
    """The deadline passes for a receiver that holds a part of a body."""

    def guard(w: World) -> bool:
        return rules.deadline and w.kept is not None and not w.done and not w.receiver_over

    return Action("receiver_deadline", guard, lambda w: _over(rules, w))


def _invariants(rules: Rules) -> dict[str, Callable[[World], bool]]:
    def no_gap(w: World) -> bool:
        """Each chunk that arrives for a body that goes on is the one needed next."""
        return not w.gap

    def one_body(w: World) -> bool:
        """The chunks that are joined are of one body."""
        return not w.mixed

    def given_once(w: World) -> bool:
        """The program gets a body once for an id, and once more after each restart at most."""
        return w.given <= 1 + w.restarts

    def goes_on(w: World) -> bool:
        """After a reconnect, no chunk that the sender knows had arrived is sent again."""
        return not w.sent_again

    def freed(w: World) -> bool:
        """A receiver for which the body is over holds no chunk of it."""
        return not w.receiver_over or not w.parts

    def ends(w: World) -> bool:
        """A sender whose body is over sends no chunk."""
        return not w.sent_late

    def bounded(w: World) -> bool:
        """The receiver holds at most its budget of chunks."""
        return w.peak <= rules.budget

    return {
        "bounded": bounded,
        "no-gap": no_gap,
        "one-body": one_body,
        "given-once": given_once,
        "goes-on": goes_on,
        "freed": freed,
        "ends": ends,
    }


def chunks_model(rules: Rules | None = None) -> Model[World]:
    """One id, one sender and one receiver under ``rules``."""
    rules = rules or Rules()
    return Model(
        init=World(),
        actions=[
            Action("connect", lambda w: not w.up, lambda w: replace(w, up=True), fair="weak"),
            _cut(rules),
            _restart(rules),
            _new_body(rules),
            _offer(rules),
            _send(rules),
            _receive(rules),
            _refuse(rules),
            Action("read", lambda w: w.up and bool(w.back), _read, fair="weak"),
            _stop(rules),
            _sender_deadline(rules),
            _receiver_deadline(rules),
        ],
        invariants=_invariants(rules),
        terminal=lambda w: w.done or w.sender_over or w.receiver_over,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(chunks_model(rules))


def check_arrives(rules: Rules | None = None) -> LivenessResult[World]:
    """The program gets a body, when nothing ends it before.

    Cuts and restarts are limited. Refusals, stops and deadlines are left out: each of them ends
    a body for good.
    """
    rules = replace(rules or Rules(), refusals=0, stops=0, deadline=False)
    own = ["connect", "offer", "send", "receive", "read"]
    return check_liveness(chunks_model(rules), goal=lambda w: w.given >= 1, fair=own)


def main() -> int:
    print("=== safety: 3 chunks, every fault ===")
    print(check_safety())

    print("\n=== the program gets a body ===")
    print(check_arrives())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
