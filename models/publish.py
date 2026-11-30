"""Model of publish and subscribe: events that are not stored, sent to every subscriber.

``rulfo`` does not publish events yet: the rules here are the design, checked before the code.
``Rules()`` is the design. Every other value of a field switches one rule off, and a test shows
which property then fails.

One publisher of one topic, and two subscribers with their own connections. The first one reads.
The second one can stop reading at any time. The rules are in ``docs/model.md``.

Run: python models/publish.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from musil import Action, LivenessResult, Model, Result, check, check_liveness


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the number of events and the faults of a run.

    - ``waits``: the publisher waits until every queue has room (rule P1 is on when False).
    - ``drops_oldest``: a full queue drops its oldest event (P2). False keeps every event.
    - ``counts_numbers``: a subscriber counts what it missed from the numbers of the events (P3).
      False counts what the publisher dropped from the queue.
    - ``empties_on_cut``: nothing of the old connection is sent on the new one (P4). False puts
      the event that was on the way at the end of the queue.
    - ``cuts``: how often a connection can end.
    """

    events: int = 4
    queue: int = 2
    waits: bool = False
    drops_oldest: bool = True
    counts_numbers: bool = True
    empties_on_cut: bool = True
    cuts: int = 1


@dataclass(frozen=True)
class Subscriber:
    """One subscriber, with the queue that the publisher keeps for it."""

    up: bool = True
    queue: tuple[int, ...] = ()
    wire: int | None = None
    got: tuple[int, ...] = ()  # the numbers that its program got
    missed: int = 0  # how many its program was told that it missed
    dropped: int = 0  # dropped from the queue


@dataclass(frozen=True)
class World:
    """The publisher and its subscribers. Events are numbered from 1."""

    subscribers: tuple[Subscriber, ...] = (Subscriber(), Subscriber())
    published: int = 0
    cuts: int = 0


def _put(w: World, i: int, subscriber: Subscriber) -> World:
    subscribers = (*w.subscribers[:i], subscriber, *w.subscribers[i + 1 :])
    return replace(w, subscribers=subscribers)


def _queued(rules: Rules, s: Subscriber, number: int) -> Subscriber:
    """``s`` with event ``number`` in its queue, when it has a connection (rule P2)."""
    if not s.up:
        return s
    queue = (*s.queue, number)
    over = len(queue) > rules.queue and rules.drops_oldest
    return replace(s, queue=queue[1:] if over else queue, dropped=s.dropped + over)


def _publish(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        room = all(len(s.queue) < rules.queue for s in w.subscribers if s.up)
        return w.published < rules.events and (room or not rules.waits)

    def apply(w: World) -> World:
        number = w.published + 1
        subscribers = tuple(_queued(rules, s, number) for s in w.subscribers)
        return replace(w, subscribers=subscribers, published=number)

    return Action("publish", guard, apply)


def _send(i: int) -> Action[World]:
    def guard(w: World) -> bool:
        s = w.subscribers[i]
        return s.up and bool(s.queue) and s.wire is None

    def apply(w: World) -> World:
        s = w.subscribers[i]
        return _put(w, i, replace(s, wire=s.queue[0], queue=s.queue[1:]))

    return Action(f"send_{i}", guard, apply)


def _take(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        s = w.subscribers[i]
        number = s.wire or 0  # the guard: there is one
        last = s.got[-1] if s.got else 0
        missed = s.missed + number - last - 1 if rules.counts_numbers else s.dropped
        return _put(w, i, replace(s, wire=None, got=(*s.got, number), missed=missed))

    return Action(f"take_{i}", lambda w: w.subscribers[i].wire is not None, apply)


def _cut(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.subscribers[i].up and w.cuts < rules.cuts

    def apply(w: World) -> World:
        s = w.subscribers[i]
        kept: tuple[int, ...] = ()
        if not rules.empties_on_cut and s.wire is not None:
            kept = (*s.queue, s.wire)
        w = _put(w, i, replace(s, up=False, wire=None, queue=kept))
        return replace(w, cuts=w.cuts + 1)

    return Action(f"cut_{i}", guard, apply)


def _connect(i: int) -> Action[World]:
    def apply(w: World) -> World:
        return _put(w, i, replace(w.subscribers[i], up=True))

    return Action(f"connect_{i}", lambda w: not w.subscribers[i].up, apply)


def _invariants(rules: Rules) -> dict[str, Callable[[World], bool]]:
    def bounded(w: World) -> bool:
        """The publisher keeps at most a queue of events for each subscriber."""
        return all(len(s.queue) <= rules.queue for s in w.subscribers)

    def in_order(w: World) -> bool:
        """A subscriber's program gets numbers that only go up."""
        return all(list(s.got) == sorted(set(s.got)) for s in w.subscribers)

    def accounted(w: World) -> bool:
        """Every event up to the last one received was received or counted as missed."""
        return all(not s.got or len(s.got) + s.missed == s.got[-1] for s in w.subscribers)

    return {"bounded": bounded, "in-order": in_order, "accounted": accounted}


def publish_model(rules: Rules | None = None) -> Model[World]:
    """One publisher and two subscribers under ``rules``."""
    rules = rules or Rules()
    wait: Action[World] = Action("wait", lambda _: True, lambda w: w)
    actions = [_publish(rules), wait]
    for i in range(2):
        actions += [_send(i), _take(rules, i), _cut(rules, i), _connect(i)]
    return Model(
        init=World(),
        actions=actions,
        invariants=_invariants(rules),
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(publish_model(rules))


def check_publishes(rules: Rules | None = None) -> LivenessResult[World]:
    """Every event is published, also when the second subscriber stops reading for ever."""
    return check_liveness(
        publish_model(rules),
        goal=lambda w: w.published == (rules or Rules()).events,
        fair=["publish", "send_0", "take_0", "connect_0", "connect_1"],
    )


def main() -> int:
    print("=== safety: 4 events, queues of 2 ===")
    print(check_safety())

    print("\n=== the publisher goes on ===")
    print(check_publishes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
