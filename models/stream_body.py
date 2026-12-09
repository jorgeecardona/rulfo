"""Model of a body that is still being produced, such as live audio, sent piece by piece.

The rules here are checked before the code. ``Rules()`` is the design. Every other value of a field switches one rule off, and a test shows
which property then fails.

The length is not known at the start, the program that produces cannot wait (a microphone), and
the receiver answers with text while the body is on the way. The receiver's program starts at the
first piece, and can end the request before the body ends. There is no resume: the sender keeps
only what the receiver did not take yet, and a cut fails the body, also when the connection comes
back. The rules are in ``docs/designs.md``.

Run: python models/stream_body.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from musil import Action, LivenessResult, Model, Result, check, check_liveness

END = -1  # on the way to the receiver: the end of the body
ABORT = -2  # on the way to the receiver: the sender gave up
DONE = -3  # on the way to the sender: the receiver has the whole body. Else: pieces taken.
ENDED = -4  # on the way to the sender: the receiver's program ended the request early

type Over = Literal["failed", "done", "ended"]


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the sizes and the faults of a run.

    - ``fails_on_overflow``: a program that produces into a full window fails the body (S4).
      False keeps the piece.
    - ``ends_on_end``: the receiver takes the body for whole only at its end (S2). False takes
      a cut for the end.
    - ``done_on_answer``: the sender takes the body for delivered only on the answer to its end
      (S6). False when every piece was taken.
    - ``takes_while_text_waits``: the receiver takes pieces while the sender did not read its
      text (S7).
    - ``drops_after_end``: after the receiver's program ended the request, the receiver takes no
      more pieces (S9). False takes them.
    - ``resumes``: after a cut the sender goes on from the last number it read (S10). False: the
      body is failed for good.
    - ``cuts``, ``aborts``, ``ends_early``, ``reconnects``: how often each can happen.
      ``deadline``: whether it passes.
    """

    pieces: int = 3
    window: int = 2
    fails_on_overflow: bool = True
    ends_on_end: bool = True
    done_on_answer: bool = True
    takes_while_text_waits: bool = True
    drops_after_end: bool = True
    resumes: bool = False
    cuts: int = 1
    aborts: int = 1
    ends_early: int = 1
    reconnects: int = 1
    deadline: bool = True


@dataclass(frozen=True)
class World:
    """The sender, the receiver and the one connection."""

    up: bool = True
    forward: tuple[int, ...] = ()  # numbers of pieces, END or ABORT
    back: tuple[int, ...] = ()  # numbers of pieces taken, or DONE
    # the sender
    produced: int = 0
    taken: int = 0  # pieces that the sender knows were taken: it dropped them
    sent: int = 0
    finished: bool = False  # the program ended the body
    end_sent: bool = False
    sender: Over | None = None
    # the receiver
    got: int = 0
    whole: bool = False
    failed: bool = False
    started: bool = False  # the program of the receiver runs: it started at the first frame
    ended: bool = False  # the program of the receiver ended the request before the body ended
    late: bool = False  # a piece was taken after that
    text: bool = False  # a reply that the sender did not read yet
    # faults
    cuts: int = 0
    aborts: int = 0
    early: int = 0
    reconnects: int = 0


def _give_up(w: World) -> World:
    """The sender's body fails, and it tells the receiver when it can (S5)."""
    forward = (*w.forward, ABORT) if w.up else w.forward
    return replace(w, sender="failed", forward=forward)


def _produce(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return w.sender is None and not w.finished and w.produced < rules.pieces

    def apply(w: World) -> World:
        if w.produced - w.taken >= rules.window and rules.fails_on_overflow:
            return _give_up(w)
        return replace(w, produced=w.produced + 1)

    return Action("produce", guard, apply, fair="weak")


def _finish() -> Action[World]:
    def guard(w: World) -> bool:
        return w.sender is None and not w.finished

    return Action("finish", guard, lambda w: replace(w, finished=True), fair="weak")


def _send() -> Action[World]:
    def guard(w: World) -> bool:
        return w.up and w.sender is None and w.sent < w.produced

    def apply(w: World) -> World:
        return replace(w, forward=(*w.forward, w.sent), sent=w.sent + 1)

    return Action("send", guard, apply, fair="weak")


def _send_end() -> Action[World]:
    def guard(w: World) -> bool:
        ready = w.finished and w.sent == w.produced and not w.end_sent
        return w.up and w.sender is None and ready

    def apply(w: World) -> World:
        return replace(w, forward=(*w.forward, END), end_sent=True)

    return Action("send_end", guard, apply, fair="weak")


def _take(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        ready = rules.takes_while_text_waits or not w.text
        return w.up and bool(w.forward) and ready

    def apply(w: World) -> World:
        frame, rest = w.forward[0], w.forward[1:]
        w = replace(w, forward=rest)
        if w.failed:
            return w
        if w.ended:
            if rules.drops_after_end:
                return w
            w = replace(w, late=True)
        if frame == ABORT:
            return replace(w, failed=True)
        w = replace(w, started=True)
        if frame == END:
            return replace(w, whole=True, back=(*w.back, DONE))
        return replace(w, got=w.got + 1, text=True, back=(*w.back, w.got + 1))

    return Action("take", guard, apply, fair="weak")


def _read(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        number, rest = w.back[0], w.back[1:]
        w = replace(w, back=rest)
        if w.sender is not None:
            return w
        if number == ENDED:
            return replace(w, sender="ended")
        if number == DONE:
            return replace(w, sender="done")
        w = replace(w, taken=number)
        every = w.finished and w.taken == w.produced
        return replace(w, sender="done") if every and not rules.done_on_answer else w

    return Action("read", lambda w: w.up and bool(w.back), apply, fair="weak")


def _read_text() -> Action[World]:
    """The program of the sender reads the text. It can take any time: not fair."""
    return Action("read_text", lambda w: w.up and w.text, lambda w: replace(w, text=False))


def _cut(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        whole = w.whole or (not rules.ends_on_end and w.got > 0)
        if rules.resumes:  # the broken design: both sides go on, the sender from what it read
            return replace(w, up=False, forward=(), back=(), cuts=w.cuts + 1, sent=w.taken)
        return replace(
            w,
            up=False,
            forward=(),
            back=(),
            cuts=w.cuts + 1,
            sender=w.sender or "failed",
            whole=whole,
            failed=w.failed or not whole,
        )

    return Action("cut", lambda w: w.up and w.cuts < rules.cuts, apply)


def _reconnect(rules: Rules) -> Action[World]:
    """The connection comes back. The body is not on it (S10): a stream never resumes."""
    return Action(
        "reconnect",
        lambda w: not w.up and w.reconnects < rules.reconnects,
        lambda w: replace(w, up=True, reconnects=w.reconnects + 1),
    )


def _receiver_ends(rules: Rules) -> Action[World]:
    """The program of the receiver ends the request before the body ends (S9)."""

    def guard(w: World) -> bool:
        over = w.whole or w.failed or w.ended
        return w.started and not over and w.early < rules.ends_early

    def apply(w: World) -> World:
        back = (*w.back, ENDED) if w.up else w.back
        return replace(w, ended=True, early=w.early + 1, back=back)

    return Action("receiver_ends", guard, apply)


def _abort(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return w.sender is None and w.aborts < rules.aborts

    return Action("abort", guard, lambda w: replace(_give_up(w), aborts=w.aborts + 1))


def _sender_deadline(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return rules.deadline and w.sender is None

    return Action("sender_deadline", guard, lambda w: replace(w, sender="failed"))


def _receiver_deadline(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return rules.deadline and not w.whole and not w.failed

    return Action("receiver_deadline", guard, lambda w: replace(w, failed=True))


def _wait() -> Action[World]:
    """Nothing happens. A run can do this for ever, unless a fair action can happen.

    Without it the liveness check passes a state in which only unfair actions can happen: it
    has no cycle there to report.
    """
    return Action("wait", lambda _: True, lambda w: w)


def _invariants(rules: Rules) -> dict[str, Callable[[World], bool]]:
    def bounded(w: World) -> bool:
        """The sender keeps at most a window of pieces."""
        return w.produced - w.taken <= rules.window

    def whole_is_whole(w: World) -> bool:
        """A body that the receiver takes for whole has every piece of an ended body."""
        return not w.whole or (w.finished and w.got == w.produced)

    def done_is_true(w: World) -> bool:
        """A body that the sender takes for delivered is whole at the receiver."""
        return w.sender != "done" or w.whole

    def ended_takes_none(w: World) -> bool:
        """After the receiver's program ended the request, no piece is taken."""
        return not w.late

    return {
        "bounded": bounded,
        "whole-is-whole": whole_is_whole,
        "done-is-true": done_is_true,
        "ended-takes-none": ended_takes_none,
    }


def stream_body_model(rules: Rules | None = None) -> Model[World]:
    """One body, one sender, one receiver and one connection under ``rules``."""
    rules = rules or Rules()
    return Model(
        init=World(),
        actions=[
            _produce(rules),
            _finish(),
            _send(),
            _send_end(),
            _take(rules),
            _read(rules),
            _read_text(),
            _cut(rules),
            _reconnect(rules),
            _receiver_ends(rules),
            _abort(rules),
            _sender_deadline(rules),
            _receiver_deadline(rules),
            _wait(),
        ],
        invariants=_invariants(rules),
        terminal=lambda w: w.sender is not None or w.whole or w.failed or w.ended,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(stream_body_model(rules))


def check_arrives(rules: Rules | None = None) -> LivenessResult[World]:
    """The whole body arrives, when nothing fails or ends it and the window holds all of it.

    The sender's program never has to read the text for that.
    """
    rules = rules or Rules()
    rules = replace(rules, window=rules.pieces, cuts=0, aborts=0, ends_early=0, deadline=False)
    own = ["produce", "finish", "send", "send_end", "take", "read"]
    return check_liveness(stream_body_model(rules), goal=lambda w: w.whole, fair=own)


def check_receiver_ends(rules: Rules | None = None) -> LivenessResult[World]:
    """The receiver does not wait for ever: its body ends whole or failed."""
    return check_liveness(
        stream_body_model(rules),
        goal=lambda w: w.whole or w.failed,
        fair=["receiver_deadline"],
    )


def main() -> int:
    print("=== safety: 3 pieces, window 2 ===")
    print(check_safety())

    print("\n=== the whole body arrives ===")
    print(check_arrives())

    print("\n=== the receiver ends ===")
    print(check_receiver_ends())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
