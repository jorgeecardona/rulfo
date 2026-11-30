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
    - ``resends``: an event that the publisher does not know to have arrived is sent again on a
      new connection (rule P4 is on when False).
    - ``says_newest``: on a new connection the publisher says its newest number (P5).
    - ``cuts``: how often a connection can end.
    """

    events: int = 4
    queue: int = 2
    waits: bool = False
    drops_oldest: bool = True
    resends: bool = False
    says_newest: bool = True
    cuts: int = 1


@dataclass(frozen=True)
class Subscriber:
    """One subscriber, with the queue that the publisher keeps for it."""

    up: bool = True
    queue: tuple[int, ...] = ()
    newest: int | None = None  # the newest number, on the way before any event
    wire: int | None = None
    unsure: int | None = None  # the last event sent, until the publisher knows that it arrived
    got: tuple[int, ...] = ()  # the numbers that its program got
    last: int = 0  # up to this number every event was received or counted
    missed: int = 0  # how many its program was told that it missed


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
    return replace(s, queue=queue[1:] if over else queue)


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
        return s.up and bool(s.queue) and s.wire is None and s.newest is None

    def apply(w: World) -> World:
        s = w.subscribers[i]
        return _put(w, i, replace(s, wire=s.queue[0], unsure=s.queue[0], queue=s.queue[1:]))

    return Action(f"send_{i}", guard, apply)


def _take(i: int) -> Action[World]:
    def apply(w: World) -> World:
        s = w.subscribers[i]
        number = s.wire or 0  # the guard: there is one
        missed = s.missed + max(0, number - s.last - 1)
        s = replace(s, wire=None, got=(*s.got, number), last=max(s.last, number), missed=missed)
        return _put(w, i, s)

    return Action(f"take_{i}", lambda w: w.subscribers[i].wire is not None, apply)


def _take_newest(i: int) -> Action[World]:
    def apply(w: World) -> World:
        s = w.subscribers[i]
        newest = s.newest or 0  # the guard: there is one
        missed = s.missed + max(0, newest - s.last)
        return _put(w, i, replace(s, newest=None, last=max(s.last, newest), missed=missed))

    return Action(f"newest_{i}", lambda w: w.subscribers[i].newest is not None, apply)


def _confirm(i: int) -> Action[World]:
    """The publisher learns that the last event arrived."""

    def guard(w: World) -> bool:
        s = w.subscribers[i]
        return s.up and s.unsure is not None and s.wire is None

    def apply(w: World) -> World:
        return _put(w, i, replace(w.subscribers[i], unsure=None))

    return Action(f"confirm_{i}", guard, apply)


def _cut(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.subscribers[i].up and w.cuts < rules.cuts

    def apply(w: World) -> World:
        s = w.subscribers[i]
        kept = (s.unsure,) if rules.resends and s.unsure is not None else ()
        s = replace(s, up=False, newest=None, wire=None, unsure=None, queue=kept)
        return replace(_put(w, i, s), cuts=w.cuts + 1)

    return Action(f"cut_{i}", guard, apply)


def _connect(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        newest = w.published if rules.says_newest and w.published else None
        return _put(w, i, replace(w.subscribers[i], up=True, newest=newest))

    return Action(f"connect_{i}", lambda w: not w.subscribers[i].up, apply)


def _invariants(rules: Rules) -> dict[str, Callable[[World], bool]]:
    def bounded(w: World) -> bool:
        """The publisher keeps at most a queue of events for each subscriber."""
        return all(len(s.queue) <= rules.queue for s in w.subscribers)

    def no_number_twice(w: World) -> bool:
        """A subscriber's program gets no event twice."""
        return all(len(s.got) == len(set(s.got)) for s in w.subscribers)

    def told(w: World) -> bool:
        """When nothing is left to send, each connected subscriber knows of every event."""
        quiet = w.published == rules.events
        return all(
            not (quiet and s.up and not s.queue and s.wire is None and s.newest is None)
            or len(s.got) + s.missed == w.published
            for s in w.subscribers
        )

    return {"bounded": bounded, "no-number-twice": no_number_twice, "told": told}


def publish_model(rules: Rules | None = None) -> Model[World]:
    """One publisher and two subscribers under ``rules``."""
    rules = rules or Rules()
    wait: Action[World] = Action("wait", lambda _: True, lambda w: w)
    actions = [_publish(rules), wait]
    for i in range(2):
        actions += [
            _send(i),
            _take(i),
            _take_newest(i),
            _confirm(i),
            _cut(rules, i),
            _connect(rules, i),
        ]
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
        fair=["publish", "send_0", "take_0", "newest_0", "connect_0", "connect_1"],
    )


def main() -> int:
    print("=== safety: 4 events, queues of 2 ===")
    print(check_safety())

    print("\n=== the publisher goes on ===")
    print(check_publishes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
