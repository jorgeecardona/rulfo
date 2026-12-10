"""Model of ``latest``: a holder has one key, and each watcher gets its newest value.

With ``Rules(by_name=True)`` the holder has a store for each name (rule 15): each watcher is a
name, and key ``n`` has a value only in the store of name ``n``.

The rules are in ``docs/operations.md``. ``Rules()`` is the design. Every other value of a field
switches one rule off or adds a fault, and a test shows which property then fails.

The transport takes a frame at once, up to ``room`` frames, and gives the frames in the order
they were sent. One action reads one frame. What the model leaves out is listed in
``docs/model.md``.

Run: python models/latest.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from musil import Action, LivenessResult, Model, Result, check, check_liveness

type Ask = Literal["watch", "unwatch"]
type Pump = Literal["at_once", "mark_first", "value_first"]


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the size of a run and its faults.

    ``room`` is the number of frames that the connection takes toward one watcher before the
    holder has to wait. ``has_bit`` is false when the holder is a peer without the values bit.

    Budgets: ``changes`` (puts and removes together), ``drops`` (a connection ends and a new one
    starts), ``restarts`` (the holder process starts again with an empty store, and every
    connection ends), ``refusals`` (the holder ends a watch), ``other`` (frames of another
    operation that take room on the connection).

    Only watcher 0 stops reading (``stalls``) and ends its watch (``closes``). With ``resumes``
    it can read again.

    ``pump`` is the order in which the holder serves a due watch. ``at_once``: it reads the
    store, sends and removes the mark in one step. ``mark_first``: it removes the mark, and reads
    the store when it sends. ``value_first``: it reads the store, and removes the mark when it
    sends. The first two are the design (rule 6). The third is broken.

    ``by_name``: the holder keeps values by name (rule 15). Watcher ``n`` is the name ``n``, and
    the holder puts the value of name ``n`` under key ``n``. ``asks_other``: watcher 0 watches
    key 1, the key of the other name. ``reads_own`` false is the broken holder: it has one store
    for all names, and the key of the WATCH selects the value.
    """

    watchers: int = 1
    room: int = 1
    has_bit: bool = True
    changes: int = 3
    drops: int = 1
    restarts: int = 0
    refusals: int = 0
    other: int = 0
    stalls: bool = True
    resumes: bool = True
    closes: bool = True
    # The rules. Defaults are the design.
    store_goes_back: bool = False  # rule 2 broken: a put can take a lower version
    checks_bit: bool = True  # rule 3: a WATCH only to a holder with the values bit
    rewatches: bool = True  # rule 4: each open watch is sent again on a new connection
    answers_watch: bool = True  # rule 5: a WATCH gets the value of now
    pump: Pump = "at_once"  # rule 6
    queues: bool = False  # rule 7 broken: each change makes a frame for each watch
    blocks_on_slow: bool = False  # rule 7 broken: the holder serves the watchers in turn
    put_waits: bool = False  # rule 7 broken: a put waits for room toward every watcher
    sends_any_version: bool = False  # rule 8 broken
    first_any_version: bool = True  # rule 9: the first VALUE of a connection is taken
    takes_higher_only: bool = True  # rule 9: after it, only a higher version
    reads_old_connection: bool = False  # rule 10 broken, on the watcher
    holder_reads_old: bool = False  # rule 10 broken, on the holder
    marks_not_live: bool = True  # rule 11
    remove_gets_version: bool = True  # rule 12
    heeds_refusal: bool = True  # rule 13
    sends_unwatch: bool = True  # rule 14: the holder is told
    drops_after_unwatch: bool = True  # rule 14: nothing reaches the program after the end
    by_name: bool = False  # rule 15: a store for each name
    reads_own: bool = True  # rule 15: a watch reads the store of the name of its connection
    asks_other: bool = False  # watcher 0 watches the key of name 1

    @property
    def asks(self) -> bool:
        """Whether a watcher sends a WATCH to this holder."""
        return self.has_bit or not self.checks_bit


@dataclass(frozen=True)
class Value:
    """One VALUE frame.

    ``none``: the key has no value. ``refused``: the watch is over. ``conn``, ``store`` and
    ``owner`` are ghosts, which no rule reads: the connection that carried the frame, the store
    it is from (the count of restarts), and the name whose store the holder read.
    """

    version: int
    none: bool = False
    refused: bool = False
    conn: int = 0
    store: int = 0
    owner: int = 0


@dataclass(frozen=True)
class Other:
    """A frame of another operation on the same connection, for example a REPLY."""


type Frame = Value | Other


@dataclass(frozen=True)
class Store:
    """The key in the store of the holder.

    ``top`` is the highest version that the store gave. ``number`` counts the restarts of the
    holder: each restart is a new store.
    """

    version: int = 0
    has_value: bool = False
    top: int = 0
    number: int = 0


@dataclass(frozen=True)
class Slot:
    """What the holder keeps for one watch on one connection.

    ``taking`` and ``read`` exist only when ``pump`` is not ``at_once``: the holder took the
    watch and has not sent yet, and the value that it read when it took the watch.
    """

    watched: bool = False
    due: bool = False
    last_sent: int | None = None
    taking: bool = False
    read: Value | None = None


@dataclass(frozen=True)
class Watcher:
    """One watch on the side of the watcher.

    ``asked``: the WATCH was sent on this connection. ``value``: the newest VALUE that the
    watcher took. ``here``: it took a VALUE on this connection (rule 9). ``live`` is what the
    program is told. ``ended``: the holder refused the watch. ``closed``: the program ended it.

    Two fields are ghosts. ``went_back``: the watcher took a version that is not higher than the
    one before, from the same connection and store. ``late``: a VALUE reached the program after
    it closed the watch.
    """

    asked: bool = False
    value: Value | None = None
    here: bool = False
    live: bool = False
    stalled: bool = False
    closed: bool = False
    ended: bool = False
    went_back: bool = False
    late: bool = False

    @property
    def open(self) -> bool:
        return not self.closed and not self.ended


@dataclass(frozen=True)
class Link:
    """The connection between the holder and one watcher.

    ``values`` are the frames toward the watcher that it has not read, in order. ``asks`` are the
    WATCH and UNWATCH frames toward the holder. ``old_values`` and ``old_asks`` are the unread
    frames of closed connections. They are kept only when a rule that reads them is switched on.
    """

    conn: int = 1
    values: tuple[Frame, ...] = ()
    asks: tuple[Ask, ...] = ()
    old_values: tuple[Value, ...] = ()
    old_asks: tuple[Ask, ...] = ()


@dataclass(frozen=True)
class Side:
    """One watcher, its connection and the slot that the holder has for it."""

    slot: Slot = Slot()
    watcher: Watcher = Watcher()
    link: Link = Link()


@dataclass(frozen=True)
class World:
    """The holder and its watchers. ``protocol_error``: a side read a frame that it must refuse.

    ``store`` is the one store, or with ``by_name`` the store of name 0. ``others`` are the
    stores of the names 1 and up.
    """

    store: Store
    sides: tuple[Side, ...]
    others: tuple[Store, ...] = ()
    changes: int = 0
    drops: int = 0
    restarts: int = 0
    refusals: int = 0
    other: int = 0
    protocol_error: bool = False


def _put(world: World, i: int, side: Side) -> World:
    return replace(world, sides=(*world.sides[:i], side, *world.sides[i + 1 :]))


def _room(rules: Rules, link: Link) -> bool:
    return len(link.values) < rules.room


def _store_of(world: World, name: int) -> Store:
    return world.store if name == 0 else world.others[name - 1]


def _with_store(world: World, name: int, store: Store) -> World:
    if name == 0:
        return replace(world, store=store)
    others = (*world.others[: name - 1], store, *world.others[name:])
    return replace(world, others=others)


def _source(rules: Rules, i: int) -> tuple[int, bool]:
    """The store that the holder reads for watcher ``i``, and whether its key is put there.

    Rule 15: the store of the name of the connection. Only key ``i`` is put in the store of name
    ``i``, so another key has no value there. The broken holder reads the store that the key
    names.
    """
    if not rules.by_name:
        return 0, True
    key = 1 if i == 0 and rules.asks_other else i
    if rules.reads_own:
        return i, key == i
    return key, True


def _newest(rules: Rules, world: World, i: int) -> Value:
    """What the holder reads for watcher ``i`` now. Rule 12 for a key that was never put."""
    name, is_put = _source(rules, i)
    store = _store_of(world, name)
    conn = world.sides[i].link.conn
    if not is_put:
        return Value(store.top, none=True, conn=conn, store=store.number, owner=name)
    return Value(store.version, none=not store.has_value, conn=conn, store=store.number, owner=name)


def is_newest(world: World, i: int, rules: Rules | None = None) -> bool:
    """Whether watcher ``i`` is live and has the value that the store has now."""
    name, is_put = _source(rules or Rules(), i)
    store = _store_of(world, name)
    watcher = world.sides[i].watcher
    value = watcher.value
    if not watcher.live or value is None or value.store != store.number:
        return False
    if not is_put:  # no change of another key reaches this watch: only "no value" is checked
        return value.none
    return value.version == store.version and value.none == (not store.has_value)


# --- the holder ---------------------------------------------------------------


def _send(rules: Rules, side: Side, value: Value) -> Side:
    """Rule 8: the holder sends ``value`` only when its version is higher than the last one."""
    last = side.slot.last_sent
    if last is not None and value.version <= last and not rules.sends_any_version:
        return side
    link = replace(side.link, values=(*side.link.values, value))
    return replace(side, link=link, slot=replace(side.slot, last_sent=value.version))


def _changed(rules: Rules, world: World, name: int, store: Store) -> World:
    """The key of the store of ``name`` changed: rule 6 marks every watch of it as due."""
    world = _with_store(world, name, store)
    sides: list[Side] = []
    for i, side in enumerate(world.sides):
        if not side.slot.watched or _source(rules, i) != (name, True):
            sides.append(side)
        elif rules.queues:
            sides.append(_send(rules, side, _newest(rules, world, i)))
        else:
            sides.append(replace(side, slot=replace(side.slot, due=True)))
    return replace(world, sides=tuple(sides), changes=world.changes + 1)


def _may_change(rules: Rules, world: World) -> bool:
    if world.changes >= rules.changes:
        return False
    waits = rules.put_waits and any(
        side.slot.watched and not _room(rules, side.link) for side in world.sides
    )
    return not waits


def _change_actions(rules: Rules, name: int = 0) -> list[Action[World]]:
    """The changes of the store of ``name``. The actions of name 0 have no number."""

    def put(w: World) -> World:
        store = _store_of(w, name)
        top = store.top + 1
        return _changed(rules, w, name, replace(store, version=top, top=top, has_value=True))

    def remove(w: World) -> World:
        store = _store_of(w, name)
        top = store.top + (1 if rules.remove_gets_version else 0)
        version = top if rules.remove_gets_version else store.version
        return _changed(rules, w, name, replace(store, version=version, top=top, has_value=False))

    def put_lower(w: World) -> World:
        store = _store_of(w, name)
        return _changed(rules, w, name, replace(store, version=store.version - 1, has_value=True))

    def has_value(w: World) -> bool:
        return _may_change(rules, w) and _store_of(w, name).has_value

    def can_go_back(w: World) -> bool:
        return _may_change(rules, w) and _store_of(w, name).version > 1

    end = "" if name == 0 else f"_{name}"
    actions = [
        Action(f"put{end}", lambda w: _may_change(rules, w), put),
        Action(f"remove{end}", has_value, remove),
    ]
    if rules.store_goes_back:
        actions.append(Action(f"put_lower{end}", can_go_back, put_lower))
    return actions


def _read_ask(rules: Rules, world: World, i: int, ask: Ask) -> World:
    side = world.sides[i]
    if ask == "unwatch":
        # An UNWATCH for an id that is not watched is dropped.
        return _put(world, i, replace(side, slot=Slot()))
    if not rules.has_bit or side.slot.watched:
        return replace(world, protocol_error=True)
    return _put(world, i, replace(side, slot=Slot(watched=True, due=rules.answers_watch)))


def _holder_reads(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        side = w.sides[i]
        ask, *rest = side.link.asks
        w = _put(w, i, replace(side, link=replace(side.link, asks=tuple(rest))))
        return _read_ask(rules, w, i, ask)

    return Action(f"holder_reads_{i}", lambda w: bool(w.sides[i].link.asks), apply, fair="weak")


def _holder_reads_old(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        side = w.sides[i]
        ask, *rest = side.link.old_asks
        w = _put(w, i, replace(side, link=replace(side.link, old_asks=tuple(rest))))
        return _read_ask(rules, w, i, ask)

    return Action(f"holder_reads_old_{i}", lambda w: bool(w.sides[i].link.old_asks), apply)


def _blocked(rules: Rules, world: World, i: int) -> bool:
    """Broken rule 7: the holder waits for an earlier watcher that has no room."""
    return rules.blocks_on_slow and any(
        (side.slot.due or side.slot.taking) and not _room(rules, side.link)
        for side in world.sides[:i]
    )


def _take(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        slot = w.sides[i].slot
        return slot.watched and slot.due and not slot.taking

    def apply(w: World) -> World:
        side = w.sides[i]
        if rules.pump == "mark_first":
            slot = replace(side.slot, taking=True, due=False)
        else:
            slot = replace(side.slot, taking=True, read=_newest(rules, w, i))
        return _put(w, i, replace(side, slot=slot))

    return Action(f"take_{i}", guard, apply, fair="weak")


def _pump(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        side = w.sides[i]
        ready = side.slot.due if rules.pump == "at_once" else side.slot.taking
        return side.slot.watched and ready and _room(rules, side.link) and not _blocked(rules, w, i)

    def apply(w: World) -> World:
        side = w.sides[i]
        side = _send(rules, side, side.slot.read or _newest(rules, w, i))
        due = side.slot.due and rules.pump == "mark_first"
        slot = replace(side.slot, due=due, taking=False, read=None)
        return _put(w, i, replace(side, slot=slot))

    return Action(f"pump_{i}", guard, apply, fair="weak")


def _refuse(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        side = w.sides[i]
        return w.refusals < rules.refusals and side.slot.watched and _room(rules, side.link)

    def apply(w: World) -> World:
        side = w.sides[i]
        refusal = Value(0, refused=True, conn=side.link.conn, store=w.store.number, owner=i)
        link = replace(side.link, values=(*side.link.values, refusal))
        return replace(_put(w, i, replace(side, slot=Slot(), link=link)), refusals=w.refusals + 1)

    return Action(f"refuse_{i}", guard, apply)


def _send_other(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.other < rules.other and _room(rules, w.sides[i].link)

    def apply(w: World) -> World:
        side = w.sides[i]
        link = replace(side.link, values=(*side.link.values, Other()))
        return replace(_put(w, i, replace(side, link=link)), other=w.other + 1)

    return Action(f"send_other_{i}", guard, apply)


# --- the watcher --------------------------------------------------------------


def _read_value(rules: Rules, watcher: Watcher, frame: Value) -> Watcher:
    if watcher.closed:
        return watcher if rules.drops_after_unwatch else replace(watcher, late=True)
    if watcher.ended:
        return watcher
    if frame.refused:
        if not rules.heeds_refusal:
            return watcher
        return replace(watcher, ended=True, live=False)
    before = watcher.value
    first = rules.first_any_version and not watcher.here
    higher = before is None or frame.version > before.version
    if not (first or higher or not rules.takes_higher_only):
        return watcher
    same_source = before is not None and (before.conn, before.store) == (frame.conn, frame.store)
    return replace(
        watcher,
        value=frame,
        here=True,
        live=True,
        went_back=watcher.went_back or (same_source and not higher),
    )


def _deliver(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        side = w.sides[i]
        return bool(side.link.values) and not side.watcher.stalled

    def apply(w: World) -> World:
        side = w.sides[i]
        frame, *rest = side.link.values
        side = replace(side, link=replace(side.link, values=tuple(rest)))
        if isinstance(frame, Value):
            side = replace(side, watcher=_read_value(rules, side.watcher, frame))
        return _put(w, i, side)

    return Action(f"deliver_{i}", guard, apply, fair="weak")


def _deliver_old(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        side = w.sides[i]
        return bool(side.link.old_values) and not side.watcher.stalled

    def apply(w: World) -> World:
        side = w.sides[i]
        frame, *rest = side.link.old_values
        link = replace(side.link, old_values=tuple(rest))
        return _put(w, i, replace(side, link=link, watcher=_read_value(rules, side.watcher, frame)))

    return Action(f"deliver_old_{i}", guard, apply)


def _watch_again(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        watcher = w.sides[i].watcher
        return (
            rules.rewatches
            and rules.asks
            and watcher.open
            and not watcher.asked
            and not watcher.stalled
        )

    def apply(w: World) -> World:
        side = w.sides[i]
        link = replace(side.link, asks=(*side.link.asks, "watch"))
        return _put(w, i, replace(side, link=link, watcher=replace(side.watcher, asked=True)))

    return Action(f"watch_again_{i}", guard, apply, fair="weak")


def _close(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        watcher = w.sides[i].watcher
        return rules.closes and watcher.open and not watcher.stalled

    def apply(w: World) -> World:
        side = w.sides[i]
        asks = side.link.asks
        if side.watcher.asked and rules.sends_unwatch:
            asks = (*asks, "unwatch")
        watcher = replace(side.watcher, closed=True, live=False, value=None, here=False)
        return _put(w, i, replace(side, link=replace(side.link, asks=asks), watcher=watcher))

    return Action(f"close_{i}", guard, apply)


def _stall(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        side = w.sides[i]
        return _put(w, i, replace(side, watcher=replace(side.watcher, stalled=True)))

    return Action(f"stall_{i}", lambda w: rules.stalls and not w.sides[i].watcher.stalled, apply)


def _resume(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        side = w.sides[i]
        return _put(w, i, replace(side, watcher=replace(side.watcher, stalled=False)))

    return Action(f"resume_{i}", lambda w: rules.resumes and w.sides[i].watcher.stalled, apply)


# --- connections --------------------------------------------------------------


def _ended(rules: Rules, side: Side) -> Side:
    """The connection of ``side`` ended and a new one started. Slots are for one connection."""
    link = side.link
    old_values = link.old_values
    old_asks = link.old_asks
    if rules.reads_old_connection:
        old_values = (*old_values, *(f for f in link.values if isinstance(f, Value)))
    if rules.holder_reads_old:
        old_asks = (*old_asks, *link.asks)
    watcher = replace(
        side.watcher,
        asked=False,
        here=False,
        live=side.watcher.live and not rules.marks_not_live,
    )
    return Side(
        slot=Slot(),
        watcher=watcher,
        link=Link(conn=link.conn + 1, old_values=old_values, old_asks=old_asks),
    )


def _drop(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        return replace(_put(w, i, _ended(rules, w.sides[i])), drops=w.drops + 1)

    return Action(f"drop_{i}", lambda w: w.drops < rules.drops, apply)


def _restart(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        return replace(
            w,
            store=Store(number=w.store.number + 1),
            others=tuple(Store(number=w.store.number + 1) for _ in w.others),
            sides=tuple(_ended(rules, side) for side in w.sides),
            restarts=w.restarts + 1,
        )

    return Action("restart", lambda w: w.restarts < rules.restarts, apply)


# --- properties -------------------------------------------------------------


def _values(link: Link) -> list[Value]:
    return [frame for frame in link.values if isinstance(frame, Value)]


def _settled(side: Side) -> bool:
    """A served watch with no mark, and no WATCH, UNWATCH or VALUE on the way."""
    return (
        side.slot.watched
        and not side.slot.due
        and not side.slot.taking
        and not side.link.asks
        and not _values(side.link)
        and side.watcher.open
        and side.watcher.asked
    )


def _agrees(side: Side) -> bool:
    """The holder serves the watch exactly when the watcher has it open on this connection."""
    on_the_way = side.link.asks or any(value.refused for value in _values(side.link))
    wanted = side.watcher.open and side.watcher.asked
    return bool(on_the_way) or side.slot.watched == wanted


def _current(side: Side) -> bool:
    value = side.watcher.value
    return not side.watcher.live or (value is not None and value.conn == side.link.conn)


def _own(name: int, side: Side) -> bool:
    """Every VALUE toward ``name``, on the way and taken, is from the store of ``name``."""
    frames = [*_values(side.link), *side.link.old_values]
    if side.watcher.value is not None:
        frames.append(side.watcher.value)
    return all(frame.owner == name for frame in frames)


def _invariants(rules: Rules) -> dict[str, Callable[[World], bool]]:
    def settled_is_newest(w: World) -> bool:
        """A settled watch is live and has the value that the store has now."""
        return all(is_newest(w, i, rules) for i, side in enumerate(w.sides) if _settled(side))

    def both_sides_agree(w: World) -> bool:
        """With no WATCH, UNWATCH or refusal on the way, the holder serves what is open.

        After a protocol error the connection is closed, and "no-protocol-error" reports it.
        """
        return w.protocol_error or all(_agrees(side) for side in w.sides)

    def live_is_current(w: World) -> bool:
        """A live value was sent on the connection that the watcher has now."""
        return all(_current(side) for side in w.sides)

    def versions_go_up(w: World) -> bool:
        """On one connection a watcher takes only a version higher than the one before."""
        return not any(side.watcher.went_back for side in w.sides)

    def nothing_after_close(w: World) -> bool:
        """No VALUE reaches the program after it closed the watch."""
        return not any(side.watcher.late for side in w.sides)

    def bounded_wire(w: World) -> bool:
        """The frames that wait for one watcher are at most the room of the connection."""
        return all(len(side.link.values) <= rules.room for side in w.sides)

    def no_protocol_error(w: World) -> bool:
        """No side reads a frame that the wire format makes a protocol error."""
        return not w.protocol_error

    def reads_own_store(w: World) -> bool:
        """With values by name, every VALUE toward a name is read from the store of that name.

        This counts a value, "no value" and its version, on the way and taken.
        """
        return not rules.by_name or all(_own(i, side) for i, side in enumerate(w.sides))

    return {
        "reads-own-store": reads_own_store,
        "no-protocol-error": no_protocol_error,
        "both-sides-agree": both_sides_agree,
        "settled-is-newest": settled_is_newest,
        "live-is-current": live_is_current,
        "versions-go-up": versions_go_up,
        "nothing-after-close": nothing_after_close,
        "bounded-wire": bounded_wire,
    }


def latest_model(rules: Rules | None = None, *, only: str | None = None) -> Model[World]:
    """One holder with one key and its watchers, under ``rules``.

    With ``rules.by_name`` the holder has one store for each watcher.

    ``only`` keeps one invariant, for a test that names the property a broken rule fails.
    """
    rules = rules or Rules()
    names = rules.watchers if rules.by_name else 1
    actions = [_restart(rules)]
    for name in range(names):
        actions += _change_actions(rules, name)
    for i in range(rules.watchers):
        actions += [
            _holder_reads(rules, i),
            _pump(rules, i),
            _refuse(rules, i),
            _send_other(rules, i),
            _deliver(rules, i),
            _watch_again(rules, i),
            _drop(rules, i),
        ]
        if rules.pump != "at_once":
            actions.append(_take(rules, i))
        if rules.holder_reads_old:
            actions.append(_holder_reads_old(rules, i))
        if rules.reads_old_connection:
            actions.append(_deliver_old(rules, i))
    actions += [_stall(rules, 0), _resume(rules, 0), _close(rules, 0)]
    # Rule 3: each watcher starts with its WATCH sent, when the holder has the values bit.
    first = Side(
        watcher=Watcher(asked=rules.asks), link=Link(asks=("watch",) if rules.asks else ())
    )
    invariants = _invariants(rules)
    return Model(
        init=World(store=Store(), sides=(first,) * rules.watchers, others=(Store(),) * (names - 1)),
        actions=actions,
        invariants=invariants if only is None else {only: invariants[only]},
        terminal=lambda _: True,
    )


def check_safety(rules: Rules | None = None, *, only: str | None = None) -> Result[World]:
    """Check every invariant, or the one named ``only``, in every reachable state."""
    return check(latest_model(rules, only=only))


def check_converges(rules: Rules | None = None, *, watcher: int = 0) -> LivenessResult[World]:
    """A watcher that reads and keeps its watch gets the newest value, again and again.

    A watcher is excused while it does not read, after it closed the watch and after a refusal.
    The check assumes that each side does the work that is due: it reads, sends a WATCH again,
    and serves a due watch when the connection has room.
    """
    rules = rules or Rules()

    def goal(w: World) -> bool:
        side = w.sides[watcher].watcher
        return side.stalled or not side.open or is_newest(w, watcher, rules)

    return check_liveness(
        latest_model(rules),
        goal=goal,
        goal_name=f"watcher {watcher} is live with the newest value",
        everywhere=True,
    )


def main() -> int:
    print("=== the design: one watcher, three changes, one drop ===")
    print(check_safety())
    print(check_converges(Rules(resumes=False)))

    print("\n=== a holder that restarts, and a refusal ===")
    print(check_safety(Rules(restarts=1, refusals=1, closes=False)))

    print("\n=== two watchers, one of them does not read ===")
    two = Rules(watchers=2, changes=2, drops=0, resumes=False, closes=False)
    print(check_safety(two))
    print(check_converges(two, watcher=1))

    print("\n=== values by name: watcher 0 watches the key of name 1 ===")
    names = Rules(watchers=2, by_name=True, asks_other=True, changes=2, stalls=False, closes=False)
    print(check_safety(names))
    print(check_converges(names, watcher=1))

    print("\n=== broken: the holder reads the store before it waits for room ===")
    print(check_safety(Rules(pump="value_first", drops=0, stalls=False, closes=False)))

    print("\n=== broken: one store for all names, and the key selects the value ===")
    print(check_safety(replace(names, reads_own=False), only="reads-own-store"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
