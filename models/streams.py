"""Model of one request over two ordered streams of one connection.

``rulfo`` has one stream for each connection: the rules here are what several streams need (QUIC),
checked before any code. ``Rules()`` is the design. Every other value of a field switches one rule
off, and a test shows which property then fails.

Each direction has a control stream and a stream for the request's id. A stream keeps its order.
Between two streams, frames arrive in any order. The requester sends CLOCK on the control stream.
Everything of the id goes on its stream: the request and a STOP one way, two replies and the end
the other way. Both sides read as today: a reply with another number than the next one is dropped
(rule 3), and an END counts only with every reply that it counts (rule 5). Cuts and reconnects are
in ``request_reply.py``. The rules are in ``docs/model.md``.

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

    - ``waits_for_clock``: no frame of another stream is read before the CLOCK (rule R1).
    - ``stop_follows``, ``replies_follow``, ``end_follows``: a STOP, the second reply and the end
      go on the stream of the id (R2). False puts that one on the control stream.
    """

    waits_for_clock: bool = True
    stop_follows: bool = True
    replies_follow: bool = True
    end_follows: bool = True
    stops: int = 1


@dataclass(frozen=True)
class World:
    """The two sides and the four streams, as the frames on the way."""

    control: tuple[str, ...] = ()  # to the replier
    request: tuple[str, ...] = ()  # to the replier, the stream of the id
    back_control: tuple[str, ...] = ()  # to the requester
    reply: tuple[str, ...] = ()  # to the requester, the stream of the id
    # the requester
    sent: bool = False
    stopped: bool = False
    got: int = 0  # the number of the next reply it takes
    completed: bool = False
    # the replier
    clock: bool = False
    running: bool = False
    replies: int = 0
    stop_read: bool = False
    # what the properties look at
    closed: bool = False  # a protocol error: a request before the CLOCK
    ran_after_stop: bool = False


def _send() -> Action[World]:
    def apply(w: World) -> World:
        return replace(w, sent=True, control=(*w.control, "clock"), request=(*w.request, "request"))

    return Action("send", lambda w: not w.sent, apply)


def _to_replier(w: World, frame: str, *, follows: bool) -> World:
    if follows:
        return replace(w, request=(*w.request, frame))
    return replace(w, control=(*w.control, frame))


def _to_requester(w: World, frame: str, *, follows: bool) -> World:
    if follows:
        return replace(w, reply=(*w.reply, frame))
    return replace(w, back_control=(*w.back_control, frame))


def _stop(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return rules.stops > 0 and w.sent and not w.stopped and not w.completed

    def apply(w: World) -> World:
        return _to_replier(replace(w, stopped=True), "stop", follows=rules.stop_follows)

    return Action("stop", guard, apply)


def _read(w: World, frame: str) -> World:
    """The replier reads one frame."""
    if frame == "clock":
        return replace(w, clock=True)
    if frame == "stop":  # for an id that it does not know: dropped
        return replace(w, stop_read=True, running=False)
    if not w.clock:  # another frame before the CLOCK: the connection is closed
        return replace(w, closed=True)
    return replace(w, running=True, ran_after_stop=w.stop_read)


def _from_control() -> Action[World]:
    def apply(w: World) -> World:
        return _read(replace(w, control=w.control[1:]), w.control[0])

    return Action("control", lambda w: bool(w.control) and not w.closed, apply)


def _from_request(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        ready = w.clock or not rules.waits_for_clock
        return bool(w.request) and not w.closed and ready

    def apply(w: World) -> World:
        return _read(replace(w, request=w.request[1:]), w.request[0])

    return Action("request", guard, apply)


def _reply(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        number = w.replies
        follows = number == 0 or rules.replies_follow
        return _to_requester(replace(w, replies=number + 1), str(number), follows=follows)

    return Action("answer", lambda w: w.running and w.replies < REPLIES, apply)


def _end(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        return _to_requester(replace(w, running=False), "end", follows=rules.end_follows)

    return Action("end", lambda w: w.running and w.replies == REPLIES, apply)


def _take(w: World, frame: str) -> World:
    """The requester reads one frame, by the rules 3 and 5 of today."""
    if frame == "end":
        return replace(w, completed=w.completed or (w.got == REPLIES and not w.stopped))
    return replace(w, got=w.got + 1) if int(frame) == w.got else w


def _from_reply() -> Action[World]:
    def apply(w: World) -> World:
        return _take(replace(w, reply=w.reply[1:]), w.reply[0])

    return Action("reply", lambda w: bool(w.reply), apply)


def _from_back_control() -> Action[World]:
    def apply(w: World) -> World:
        return _take(replace(w, back_control=w.back_control[1:]), w.back_control[0])

    return Action("back_control", lambda w: bool(w.back_control), apply)


def _invariants() -> dict[str, Callable[[World], bool]]:
    def no_protocol_error(w: World) -> bool:
        """No connection is closed for a frame that came before the CLOCK."""
        return not w.closed

    def stop_holds(w: World) -> bool:
        """No handler starts after the replier read the STOP of its request."""
        return not w.ran_after_stop

    return {"no-protocol-error": no_protocol_error, "stop-holds": stop_holds}


def streams_model(rules: Rules | None = None) -> Model[World]:
    """One request over two streams in each direction under ``rules``."""
    rules = rules or Rules()
    return Model(
        init=World(),
        actions=[
            _send(),
            _stop(rules),
            _from_control(),
            _from_request(rules),
            _reply(rules),
            _end(rules),
            _from_reply(),
            _from_back_control(),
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
    own = ["send", "control", "request", "answer", "end", "reply", "back_control"]
    return check_liveness(streams_model(rules), goal=lambda w: w.completed, fair=own)


def main() -> int:
    print("=== safety: one request, two streams ===")
    print(check_safety())

    print("\n=== the request completes ===")
    print(check_completes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
