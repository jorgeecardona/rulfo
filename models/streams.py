"""Model of one request over two ordered streams of one connection.

``rulfo`` has one stream for each connection: the rules here are what several streams need (QUIC),
checked before any code. ``Rules()`` is the design. Every other value of a field switches one rule
off, and a test shows which property then fails.

Each direction has a stream for control frames and one for large ones. A stream keeps its order.
Between two streams, frames arrive in any order. The requester sends CLOCK on the control stream
and the request on the large one. The replier sends two replies on the large stream and the end on
the control stream. Cuts and reconnects are in ``request_reply.py``. The rules are in
``docs/model.md``.

Run: python models/streams.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from musil import Action, LivenessResult, Model, Result, check, check_liveness

REPLIES = 2


@dataclass(frozen=True)
class Rules:
    """Which rules are on.

    - ``waits_for_clock``: a request is read only after the CLOCK of the connection (R1).
    - ``stop_follows``: a STOP goes on the stream of its request (R2). False uses the control
      stream.
    - ``end_counts``: the request is completed only with every reply that the END counts (R3).
    - ``keeps_early_end``: an END that arrives before its replies is kept (R4). False drops it,
      which is what one stream allows.
    """

    waits_for_clock: bool = True
    stop_follows: bool = True
    end_counts: bool = True
    keeps_early_end: bool = True
    stops: int = 1


@dataclass(frozen=True)
class World:
    """The two sides and the four streams, as the frames on the way."""

    control: tuple[str, ...] = ()  # to the replier
    large: tuple[str, ...] = ()
    answers: tuple[str, ...] = ()  # to the requester, the large stream
    ends: tuple[str, ...] = ()  # to the requester, the control stream
    # the requester
    sent: bool = False
    stopped: bool = False
    got: int = 0
    early_end: bool = False
    completed: bool = False
    # the replier
    clock: bool = False
    running: bool = False
    replies: int = 0
    stop_read: bool = False
    # what the properties look at
    without_clock: bool = False
    ran_after_stop: bool = False


def _send() -> Action[World]:
    def apply(w: World) -> World:
        return replace(w, sent=True, control=(*w.control, "clock"), large=(*w.large, "request"))

    return Action("send", lambda w: not w.sent, apply)


def _stop(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return rules.stops > 0 and w.sent and not w.stopped and not w.completed

    def apply(w: World) -> World:
        if rules.stop_follows:
            return replace(w, stopped=True, large=(*w.large, "stop"))
        return replace(w, stopped=True, control=(*w.control, "stop"))

    return Action("stop", guard, apply)


def _read(w: World, frame: str) -> World:
    """The replier reads one frame."""
    if frame == "clock":
        return replace(w, clock=True)
    if frame == "stop":  # for an id that it does not know: dropped
        return replace(w, stop_read=True, running=False)
    return replace(
        w,
        running=True,
        without_clock=not w.clock,
        ran_after_stop=w.stop_read,
    )


def _from_control() -> Action[World]:
    def apply(w: World) -> World:
        return _read(replace(w, control=w.control[1:]), w.control[0])

    return Action("control", lambda w: bool(w.control), apply)


def _from_large(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        if not w.large:
            return False
        waits = rules.waits_for_clock and w.large[0] == "request"
        return w.clock or not waits

    def apply(w: World) -> World:
        return _read(replace(w, large=w.large[1:]), w.large[0])

    return Action("large", guard, apply)


def _reply() -> Action[World]:
    def apply(w: World) -> World:
        return replace(w, replies=w.replies + 1, answers=(*w.answers, "reply"))

    return Action("reply", lambda w: w.running and w.replies < REPLIES, apply)


def _end() -> Action[World]:
    def apply(w: World) -> World:
        return replace(w, running=False, ends=(*w.ends, "end"))

    return Action("end", lambda w: w.running and w.replies == REPLIES, apply)


def _answer(w: World) -> World:
    got = w.got + 1
    done = w.completed or (w.early_end and got == REPLIES)
    return replace(w, answers=w.answers[1:], got=got, completed=done and not w.stopped)


def _ended(rules: Rules, w: World) -> World:
    w = replace(w, ends=w.ends[1:])
    if w.stopped:
        return w
    if w.got == REPLIES or not rules.end_counts:
        return replace(w, completed=True)
    return replace(w, early_end=rules.keeps_early_end)


def _invariants() -> dict[str, Callable[[World], bool]]:
    def clock_first(w: World) -> bool:
        """The replier reads a request only when it can convert its deadline."""
        return not w.without_clock

    def stop_holds(w: World) -> bool:
        """No handler starts after the replier read the STOP of its request."""
        return not w.ran_after_stop

    def completed_is_whole(w: World) -> bool:
        """A completed request has every reply."""
        return not w.completed or w.got == REPLIES

    return {
        "clock-first": clock_first,
        "stop-holds": stop_holds,
        "completed-is-whole": completed_is_whole,
    }


def streams_model(rules: Rules | None = None) -> Model[World]:
    """One request over two streams in each direction under ``rules``."""
    rules = rules or Rules()
    return Model(
        init=World(),
        actions=[
            _send(),
            _stop(rules),
            _from_control(),
            _from_large(rules),
            _reply(),
            _end(),
            Action("answer", lambda w: bool(w.answers), _answer),
            Action("ended", lambda w: bool(w.ends), lambda w: _ended(rules, w)),
        ],
        invariants=_invariants(),
        terminal=lambda _: True,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(streams_model(rules))


def check_completes(rules: Rules | None = None) -> LivenessResult[World]:
    """A request that nobody stops is completed, when every frame on the way is read."""
    rules = replace(rules or Rules(), stops=0)
    own = ["send", "control", "large", "reply", "end", "answer", "ended"]
    return check_liveness(streams_model(rules), goal=lambda w: w.completed, fair=own)


def main() -> int:
    print("=== safety: one request, two streams ===")
    print(check_safety())

    print("\n=== the request completes ===")
    print(check_completes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
