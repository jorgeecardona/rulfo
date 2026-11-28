"""Model of the link check: two sides send PINGs, and each reports a silent other side.

The rules are in ``docs/operations.md``. ``Rules()`` is the design. Every other value of a field
switches one rule off or adds a fault, and a test shows which property then fails.

Time is a tick, and one tick is one step of rule 6. Reading, sending a due PING and closing a
silent connection all happen before the next tick, in any order. What the model leaves out is
listed in ``docs/model.md``.

Run: python models/link_check.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from musil import Action, LivenessResult, Model, Result, check, check_liveness

type Gone = Literal["silent", "closed"] | None

FACTOR = 3  # rule 4 of the design: 3 times the ping time of the other side
SIDES = (0, 1)  # A and B


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the settings of both sides and the faults of a run.

    Settings, in ticks: ``ping_a``, ``silence_a``, ``ping_b``, ``silence_b``. ``checked`` is
    false when B is an old peer, without the capability bit.

    Fault budgets: ``crashes`` (a side dies and sends no close), ``cuts`` (nothing arrives any
    more, in both directions), ``stops`` (a side does not run for any number of ticks, then runs
    again), ``data`` (large frames, which take any number of ticks to arrive).
    """

    ping_a: int = 2
    silence_a: int = 4
    ping_b: int = 2
    silence_b: int = 4
    checked: bool = True
    crashes: int = 1
    cuts: int = 1
    stops: int = 0
    data: int = 0
    # The rules. Defaults are the design.
    pings: bool = True  # rule 2: a PING each ping time (the first one is always sent)
    any_byte: bool = True  # rule 3: every byte counts as hearing, not only a PING
    uses_their_ping: bool = True  # rule 4: the limit includes the announced ping time
    factor: int = FACTOR  # rule 4
    checks: bool = True  # rule 5: close a silent connection
    closes_early: bool = False  # rule 5 broken: close at the limit, not past it
    gaps_count: bool = False  # rule 6 broken: a gap of the side counts in full
    queues_every_ping: bool = False  # rule 8 broken
    ignores_bit: bool = False  # rule 1 broken: A checks although B has no bit
    sending_counts: bool = False  # rule 3 broken: sending a PING resets the silence count

    def ping(self, side: int) -> int:
        return (self.ping_a, self.ping_b)[side]

    def silence(self, side: int) -> int:
        return (self.silence_a, self.silence_b)[side]

    @property
    def cap(self) -> int:
        """Where a counter stops growing. Above every limit and every bound of a property."""
        longest = max(self.silence_a, self.silence_b, FACTOR * self.ping_a, FACTOR * self.ping_b)
        return longest + 2 + self.stops

    def acts(self, side: int) -> bool:
        """Whether ``side`` sends PINGs and checks for silence on this connection."""
        return self.checked or (self.ignores_bit and side == 0)


@dataclass(frozen=True)
class Side:
    """One side of the connection.

    ``count`` is the silence count of the side. It grows by one in each tick in which the side
    runs, and by one for a whole gap. ``missed`` is true after a tick of the current gap.
    ``knows_ping`` is true after the side read a PING.

    Three fields are ghosts, which no rule reads. ``unheard`` counts the ticks in which the side
    ran since the last byte that it read. ``away`` counts the ticks in which it did not run since
    it last sent a PING. ``stopped_long`` is true after ``away`` was above its ping time.
    """

    running: bool = True
    crashed: bool = False
    gone: Gone = None
    count: int = 0
    since_ping: int = 0
    missed: bool = False
    knows_ping: bool = False
    unheard: int = 0
    away: int = 0
    stopped_long: bool = False

    @property
    def alive(self) -> bool:
        return not self.crashed and self.gone is None

    @property
    def active(self) -> bool:
        return self.alive and self.running


@dataclass(frozen=True)
class Wire:
    """What is on the way in one direction.

    ``busy``: a large frame is being sent. ``pings``: 1 when a PING was sent and not yet read. The
    receiver reads several as one. While a large frame is sent, a PING waits behind it, and rule 8
    allows one. ``piece``: a part of the large frame arrived and is not yet read.
    """

    pings: int = 0
    busy: bool = False
    piece: bool = False


@dataclass(frozen=True)
class World:
    """Both sides, and ``wires[i]`` from side ``i`` to the other side."""

    sides: tuple[Side, Side]
    wires: tuple[Wire, Wire]
    cut: bool = False
    crashes: int = 0
    stops: int = 0
    data: int = 0


def limit(world: World, rules: Rules, side: int) -> int:
    """The silence limit that the design gives ``side``. The properties use this one."""
    theirs = FACTOR * rules.ping(1 - side) if world.sides[side].knows_ping else 0
    return max(rules.silence(side), theirs)


def _rule_limit(world: World, rules: Rules, side: int) -> int:
    """The limit that ``side`` uses, under the rules that are switched on."""
    knows = rules.uses_their_ping and world.sides[side].knows_ping
    theirs = rules.factor * rules.ping(1 - side) if knows else 0
    return max(rules.silence(side), theirs)


def _put_side(world: World, i: int, side: Side) -> World:
    a, b = world.sides
    return replace(world, sides=(side, b) if i == 0 else (a, side))


def _put_wire(world: World, i: int, wire: Wire) -> World:
    a, b = world.wires
    return replace(world, wires=(wire, b) if i == 0 else (a, wire))


# --- what happens before the next tick -------------------------------------


def _send_ping(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        side = w.sides[i]
        wire = w.wires[i]
        waits = wire.busy and wire.pings > 0 and not rules.queues_every_ping
        return (
            rules.pings
            and rules.acts(i)
            and side.active
            and side.since_ping >= rules.ping(i)
            and not waits
        )

    def apply(w: World) -> World:
        side = replace(w.sides[i], since_ping=0, away=0)
        if rules.sending_counts:
            side = replace(side, count=0)
        w = _put_side(w, i, side)
        if w.cut:
            return w  # the bytes leave this side and never arrive
        wire = w.wires[i]
        # Behind a large frame the PINGs queue up. Otherwise the transport takes each at once.
        pings = min(wire.pings + 1, 2) if wire.busy else max(wire.pings, 1)
        return _put_wire(w, i, replace(wire, pings=pings))

    return Action(f"send_ping_{i}", guard, apply, fair="weak")


def _read_ping(_: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        wire = w.wires[1 - i]
        return w.sides[i].active and wire.pings > 0 and not wire.busy

    def apply(w: World) -> World:
        side = replace(w.sides[i], count=0, unheard=0, knows_ping=True)
        wire = w.wires[1 - i]
        return _put_wire(_put_side(w, i, side), 1 - i, replace(wire, pings=wire.pings - 1))

    return Action(f"read_ping_{i}", guard, apply, fair="weak")


def _read_data(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.sides[i].active and w.wires[1 - i].piece

    def apply(w: World) -> World:
        side = replace(w.sides[i], unheard=0)
        if rules.any_byte:
            side = replace(side, count=0)
        return _put_wire(_put_side(w, i, side), 1 - i, replace(w.wires[1 - i], piece=False))

    return Action(f"read_data_{i}", guard, apply, fair="weak")


def _close_silent(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        side = w.sides[i]
        if not (rules.checks and rules.acts(i) and side.active):
            return False
        edge = _rule_limit(w, rules, i) - (1 if rules.closes_early else 0)
        return side.count > edge

    def apply(w: World) -> World:
        w = _put_side(w, i, replace(w.sides[i], gone="silent"))
        other = w.sides[1 - i]
        if not w.cut and other.alive:
            # The transport tells the other side that the connection ended.
            w = _put_side(w, 1 - i, replace(other, gone="closed"))
        return w

    return Action(f"close_silent_{i}", guard, apply, fair="weak")


# --- time and faults --------------------------------------------------------


def _tick(rules: Rules, first: list[Action[World]]) -> Action[World]:
    def guard(w: World) -> bool:
        return not any(action.enabled(w) for action in first)

    def apply(w: World) -> World:
        for i in SIDES:
            side = w.sides[i]
            if not side.alive:
                continue
            ran = side.running
            away = side.away if ran else min(side.away + 1, rules.ping(i) + 1)
            count = side.count + (1 if ran or rules.gaps_count else 0)
            w = _put_side(
                w,
                i,
                replace(
                    side,
                    count=min(count, rules.cap),
                    since_ping=min(side.since_ping + 1, rules.ping(i)),
                    unheard=min(side.unheard + (1 if ran else 0), rules.cap),
                    missed=not ran,
                    away=away,
                    stopped_long=side.stopped_long or away > rules.ping(i),
                ),
            )
        for i in SIDES:
            if w.wires[i].busy and w.sides[i].active and not w.cut:
                w = _put_wire(w, i, replace(w.wires[i], piece=True))
        return w

    return Action("tick", guard, apply, fair="weak")


def _start_data(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        wire = w.wires[i]
        return (
            w.data < rules.data
            and w.sides[i].active
            and not w.cut
            and not wire.busy
            and wire.pings == 0
        )

    def apply(w: World) -> World:
        return replace(_put_wire(w, i, replace(w.wires[i], busy=True, piece=True)), data=w.data + 1)

    return Action(f"start_data_{i}", guard, apply)


def _end_data(i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.wires[i].busy and w.sides[i].active

    def apply(w: World) -> World:
        return _put_wire(w, i, replace(w.wires[i], busy=False))

    return Action(f"end_data_{i}", guard, apply)


def _crash(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.crashes < rules.crashes and w.sides[i].alive

    def apply(w: World) -> World:
        w = _put_side(w, i, replace(w.sides[i], crashed=True, running=False))
        w = _put_wire(w, i, replace(w.wires[i], busy=False))
        return replace(w, crashes=w.crashes + 1)

    return Action(f"crash_{i}", guard, apply)


def _cut(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return rules.cuts > 0 and not w.cut

    def apply(w: World) -> World:
        return replace(w, cut=True, wires=(Wire(), Wire()))

    return Action("cut", guard, apply)


def _stop(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.stops < rules.stops and w.sides[i].active

    def apply(w: World) -> World:
        w = _put_side(w, i, replace(w.sides[i], running=False))
        return replace(w, stops=w.stops + 1)

    return Action(f"stop_{i}", guard, apply)


def _resume(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.sides[i].alive and not w.sides[i].running

    def apply(w: World) -> World:
        side = w.sides[i]
        if side.missed and not rules.gaps_count:  # rule 6: a gap adds one step
            side = replace(side, count=min(side.count + 1, rules.cap))
        return _put_side(w, i, replace(side, running=True, missed=False))

    return Action(f"resume_{i}", guard, apply)


# --- properties -------------------------------------------------------------


def _invariants(rules: Rules) -> dict[str, Callable[[World], bool]]:
    def no_false_gone(w: World) -> bool:
        """A side reports silence only after a cut, or a crash or long pause of the other."""
        return all(
            w.sides[i].gone != "silent"
            or w.cut
            or w.sides[1 - i].crashed
            or w.sides[1 - i].stopped_long
            for i in SIDES
        )

    def silent_only_after_the_limit(w: World) -> bool:
        """A side reports silence only after it ran without a byte for longer than its limit.

        Each gap of the side can take one tick off.
        """
        return all(
            w.sides[i].gone != "silent" or w.sides[i].unheard > limit(w, rules, i) - rules.stops
            for i in SIDES
        )

    def gone_is_not_late(w: World) -> bool:
        """A side that ran without a byte for longer than its limit is not still waiting."""
        return all(
            not (rules.checked and w.sides[i].active)
            or w.sides[i].unheard <= limit(w, rules, i) + 1
            for i in SIDES
        )

    def unchecked_is_never_silent(w: World) -> bool:
        """Without the bit on both sides there is no PING and no report of silence."""
        return rules.checked or all(
            w.sides[i].gone != "silent" and w.wires[i].pings == 0 for i in SIDES
        )

    def one_ping_waits(w: World) -> bool:
        """No two PINGs wait behind a large frame."""
        return all(wire.pings <= 1 for wire in w.wires)

    return {
        "unchecked-is-never-silent": unchecked_is_never_silent,
        "no-false-gone": no_false_gone,
        "silent-only-after-the-limit": silent_only_after_the_limit,
        "gone-is-not-late": gone_is_not_late,
        "one-ping-waits": one_ping_waits,
    }


def link_check_model(rules: Rules | None = None) -> Model[World]:
    """Two sides with a link check under ``rules``."""
    rules = rules or Rules()
    # Rule 2: the first PING is sent at the start of the connection.
    first_a, first_b = (Wire(pings=1 if rules.acts(i) else 0) for i in SIDES)
    before_tick = [
        make(rules, i)
        for make in (_send_ping, _read_ping, _read_data, _close_silent)
        for i in SIDES
    ]
    actions = [*before_tick, _tick(rules, before_tick), _cut(rules)]
    for i in SIDES:
        actions += [
            _start_data(rules, i),
            _end_data(i),
            _crash(rules, i),
            _stop(rules, i),
            _resume(rules, i),
        ]
    return Model(
        init=World(sides=(Side(), Side()), wires=(first_a, first_b)),
        actions=actions,
        invariants=_invariants(rules),
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(link_check_model(rules))


def check_detection(rules: Rules | None = None) -> LivenessResult[World]:
    """After a crash or a cut, each side that is alive ends the connection in the end."""
    return check_liveness(
        link_check_model(rules),
        goal=lambda w: all(not side.alive for side in w.sides),
        goal_name="no side waits on the connection",
        leadsto_from=lambda w: w.cut or any(side.crashed for side in w.sides),
    )


def main() -> int:
    print("=== the design: one crash, one cut ===")
    print(check_safety())
    print(check_detection())

    print("\n=== a large frame, two gaps ===")
    print(check_safety(Rules(data=1, stops=2, crashes=0, cuts=0)))

    print("\n=== different settings on the two sides ===")
    print(check_safety(Rules(ping_a=1, silence_a=2, ping_b=3, silence_b=9, stops=1)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
