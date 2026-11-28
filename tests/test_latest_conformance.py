"""``PeerState`` and ``Store`` replay runs of the ``latest`` model on the C core.

Each walk takes random actions of the model and makes the matching calls on one ``Store`` and,
for each watcher, two ``PeerState``: the watcher, and the holder's object for that party. All
holder objects share the store, as the parties of a ``Server`` do. The test keeps the wire as
whole frames for each direction. After every action the model and the code agree on:

- the store: its version, and whether the key has a value;
- the holder: whether it keeps the watch, and whether the watch is marked as due;
- the frames on the way in both directions: their kind, version and flags;
- the watcher: whether the watch is open, its value (version, or "no value"), the live mark,
  and whether the holder refused it.

The calls are those of the table in ``docs/model.md``. ``pump_N`` is ``PeerState.send_due``,
which reads the store, sends and removes the mark in one call: the order ``at_once`` of the
model. The order ``mark_first`` is not replayed, because ``PeerState`` has no call for it.

Where the model and the code differ by design:

- The model sends the WATCH of a new connection in a step of its own (``watch_again_N``).
  ``PeerState`` writes it when the handshake ends. The test holds those bytes back until
  ``watch_again_N``, as a transport that has not taken them. For this the test finishes the
  handshake of a new connection also for a watcher that does not read.
- For the same reason, a watch that the program closes before ``watch_again_N`` gives a WATCH
  and an UNWATCH in the code and no frame in the model. The test gives both frames to the
  holder in that step, and checks that the holder then keeps no watch and has sent nothing.
- After a refusal the model's watcher keeps its last value. ``PeerState`` keeps nothing of a
  watch that is over: the program has the value from its last ``ValueReceived``, and the test
  compares that one.
- ``conn`` and ``store`` of a model ``Value``, ``went_back`` and ``late`` are ghosts. The test
  checks what they stand for with its own asserts: no ``ValueReceived`` after the close.

Not replayed: the actions of the broken variants (``deliver_old``, ``holder_reads_old``,
``put_lower``, ``take``), bytes cut inside a frame, and more than one key or watch. Those are in
``tests/test_peer_state_latest.py``.
"""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass, field

import pytest

from latest import Other, Rules, World, is_newest, latest_model
from latest import Value as ModelValue
from links import HEADER, Link, frames
from rulfo import (
    Config,
    Event,
    PeerState,
    Ready,
    Store,
    Value,
    ValueReceived,
    WatchClosed,
    WatchEnded,
    WatchReceived,
)

KEY = "the/key"
WALKS = 1500
STEPS = 70
CONFIG = Config(ping=0, max_ids=4)  # the model has no PING; few ids make the walks fast
REPLY, WATCH, VALUE, UNWATCH = 0x02, 0x10, 0x11, 0x12
NONE, REFUSED = 0x01, 0x02

type Shape = tuple[int, bool, bool] | str


def _watch_id(i: int) -> bytes:
    return bytes([i + 1]) * 16


def _body(version: int) -> bytes:
    return b"value %d" % version


def _other_frame() -> bytes:
    """A REPLY to a request that the watcher does not have: a frame of another operation."""
    link = Link.with_config(CONFIG)
    link.connect()
    link.request()
    link.replier.reply(bytes(range(16)), b"other")
    (reply,) = frames(link.replier.data_to_send())
    assert reply[4] == REPLY
    return reply


OTHER = _other_frame()


def _shape(frame: bytes) -> Shape:
    """What the model knows of a frame toward the watcher."""
    if frame[4] != VALUE:
        return "other"
    version = int.from_bytes(frame[24:32], "little")
    if not frame[5] & (NONE | REFUSED):
        assert frame[HEADER:] == _body(version)
    return (version, bool(frame[5] & NONE), bool(frame[5] & REFUSED))


def _model_shape(frame: ModelValue | Other) -> Shape:
    if isinstance(frame, Other):
        return "other"
    return (frame.version, frame.none, frame.refused)


@dataclass
class Side:
    """One watcher, the holder's object for it, and the frames between them."""

    watcher: PeerState
    holder: PeerState
    watch_id: bytes
    asks: deque[bytes] = field(default_factory=deque[bytes])  # toward the holder
    values: deque[bytes] = field(default_factory=deque[bytes])  # toward the watcher
    held: list[bytes] = field(default_factory=list[bytes])  # written, not taken by the wire
    told: Value | None = None  # the newest value that the program was told
    here: int | None = None  # the newest version told on this connection
    ended: bool = False
    closed: bool = False


class Run:
    """The code side of one walk. ``seen`` collects the situations it went through."""

    def __init__(self, rules: Rules, seen: set[str]) -> None:
        self.rules = rules
        self.seen = seen
        self.store = Store()
        self.sides = [
            Side(PeerState(CONFIG), self._holder(), _watch_id(i)) for i in range(rules.watchers)
        ]
        for side in self.sides:
            assert self._join(side) == []
            # The model starts with the first WATCH sent, when the holder has the values bit.
            side.watcher.watch(side.watch_id, KEY)
            sent = frames(side.watcher.data_to_send())
            assert [frame[4] for frame in sent] == ([WATCH] if rules.has_bit else [])
            side.asks.extend(sent)

    def _holder(self) -> PeerState:
        """The holder's object for one party. Without the bit: a peer that has no store."""
        return PeerState(CONFIG, store=self.store) if self.rules.has_bit else PeerState(CONFIG)

    def _join(self, side: Side) -> list[bytes]:
        """Connects the two, and returns the frames that the watcher wrote by itself."""
        watcher, holder = side.watcher, side.holder
        watcher.connected(0)
        holder.connected(0)
        prefaces = watcher.data_to_send(), holder.data_to_send()
        assert holder.receive(prefaces[0], 0) == []
        assert watcher.receive(prefaces[1], 0) == []
        clocks = watcher.data_to_send(), holder.data_to_send()
        assert holder.receive(clocks[0], 0) == [Ready()]
        assert holder.data_to_send() == b""
        assert watcher.receive(clocks[1], 0) == [Ready()]
        return frames(watcher.data_to_send())

    def _reconnect(self, side: Side) -> None:
        """The connection ends and the next one starts: ``drop_N``, and a part of ``restart``."""
        side.watcher.disconnected()
        side.holder.disconnected()
        side.asks.clear()
        side.values.clear()
        side.held.clear()
        side.here = None
        written = self._join(side)
        # Rules 4 and 13: an open watch is sent again, once. One that is over is not.
        again = self.rules.has_bit and not side.closed and not side.ended
        assert [frame[4] for frame in written] == ([WATCH] if again else [])
        side.held = written
        if side.ended:
            self.seen.add("a refused watch that is not sent again")

    def apply(self, name: str, before: World, after: World) -> None:
        """Do on the code what the model action ``name`` did from ``before`` to ``after``."""
        if name == "put":
            self.store.put(KEY, _body(self.store.version + 1))
            self._holders_sent_nothing()
        elif name == "remove":
            self.store.remove(KEY)
            self._holders_sent_nothing()
        elif name == "restart":
            self.store = Store()
            for side in self.sides:
                side.holder.disconnected()
                side.holder = self._holder()
                self._reconnect(side)
            self.seen.add("a restart")
        else:
            action, _, number = name.rpartition("_")
            i = int(number)
            self._apply_side(self.sides[i], action, before, after, i)

    def _holders_sent_nothing(self) -> None:
        """Rule 7: a change of the store sends no frame and waits for nobody."""
        for side in self.sides:
            assert side.holder.unsent == 0

    def _apply_side(self, side: Side, action: str, before: World, after: World, i: int) -> None:  # noqa: C901, PLR0912
        old, new = before.sides[i], after.sides[i]
        if action == "watch_again":
            assert [frame[4] for frame in side.held] == [WATCH]
            side.asks.extend(side.held)
            side.held.clear()
        elif action == "holder_reads":
            frame = side.asks.popleft()
            events = side.holder.receive(frame, 0)
            if frame[4] == WATCH:
                assert events == [WatchReceived(side.watch_id, KEY)]
            elif old.slot.watched:
                assert events == [WatchClosed(side.watch_id)]
            else:
                assert events == []
                self.seen.add("an UNWATCH for a watch that is not kept")
            assert side.holder.unsent == 0  # rule 5: a WATCH makes a mark, not a frame
        elif action == "pump":
            assert side.holder.send_due()
            sent = frames(side.holder.data_to_send())
            assert len(sent) == len(new.link.values) - len(old.link.values)
            side.values.extend(sent)
        elif action == "refuse":
            side.holder.refuse_watch(side.watch_id)
            sent = frames(side.holder.data_to_send())
            assert len(sent) == 1
            side.values.extend(sent)
        elif action == "send_other":
            side.values.append(OTHER)
        elif action == "deliver":
            frame = side.values.popleft()
            if frame[4] == VALUE and side.closed:
                self.seen.add("a VALUE that arrives after the close")
            if frame[4] != VALUE:
                self.seen.add("a frame of another operation")
            self._told(side, side.watcher.receive(frame, 0))
            assert side.watcher.unsent == 0
        elif action == "close":
            self._close(side, grew=len(new.link.asks) - len(old.link.asks))
        elif action == "drop":
            self._reconnect(side)
        else:
            assert action in ("stall", "resume")  # the test feeds the watcher, or does not

    def _close(self, side: Side, *, grew: int) -> None:
        side.watcher.unwatch(side.watch_id)
        side.closed = True
        side.told = None
        sent = frames(side.watcher.data_to_send())
        if not side.held:
            assert [frame[4] for frame in sent] == [UNWATCH] * grew
            side.asks.extend(sent)
            return
        # The WATCH of this connection was written and not taken yet: see the docstring.
        assert grew == 0
        assert [frame[4] for frame in sent] == [UNWATCH]
        assert not side.asks
        events = side.holder.receive(side.held[0] + sent[0], 0)
        assert events == [WatchReceived(side.watch_id, KEY), WatchClosed(side.watch_id)]
        assert side.holder.unsent == 0
        side.held.clear()
        self.seen.add("a WATCH and an UNWATCH that the model does not send")

    def _told(self, side: Side, events: list[Event]) -> None:
        """Take what the watcher's program is told."""
        for event in events:
            assert not side.closed  # rule 14: nothing after the close
            assert not side.ended
            if isinstance(event, WatchEnded):
                assert event.id == side.watch_id
                side.ended = True
                continue
            assert isinstance(event, ValueReceived)
            assert event.id == side.watch_id
            value, before = event.value, side.told
            assert value.key == KEY
            assert value.body in (None, _body(value.version))
            if side.here is not None:
                assert value.version > side.here  # rule 9, on one connection
                if value.version > side.here + 1:
                    self.seen.add("a version that was skipped")
            elif before is not None:
                if value.version == before.version:
                    self.seen.add("the same version again on a new connection")
                if value.version < before.version:
                    self.seen.add("a lower version after a restart")
            if before is not None and before.body is not None and value.body is None:
                self.seen.add("no value after a value")
            if before is not None and before.body is None and value.body is not None:
                self.seen.add("a value after no value")
            side.told = value
            side.here = value.version

    def agrees_with(self, world: World) -> None:
        now = self.store.get(KEY)
        assert (now.version, now.body is not None) == (world.store.version, world.store.has_value)
        assert self.store.version == world.store.top
        for i, (side, model) in enumerate(zip(self.sides, world.sides, strict=True)):
            assert side.holder.watched == int(model.slot.watched)
            assert side.holder.due == int(model.slot.due)
            assert [frame[4] for frame in side.asks] == [
                WATCH if ask == "watch" else UNWATCH for ask in model.link.asks
            ]
            assert [_shape(frame) for frame in side.values] == [
                _model_shape(frame) for frame in model.link.values
            ]
            self._watcher_agrees(side, world, i)
            if model.slot.due and len(model.link.values) >= self.rules.room:
                self.seen.add("a mark that waits for room")

    def _watcher_agrees(self, side: Side, world: World, i: int) -> None:
        watcher = world.sides[i].watcher
        state = side.watcher.watch_state(side.watch_id)
        assert (side.closed, side.ended) == (watcher.closed, watcher.ended)
        assert side.watcher.open_watches == int(watcher.open)
        assert side.watcher.idle == (not watcher.open)
        told = None if side.told is None else (side.told.version, side.told.body is None)
        value = None if watcher.value is None else (watcher.value.version, watcher.value.none)
        assert told == value
        if not watcher.open:
            assert state is None
            assert not watcher.live
            if watcher.ended and side.told is not None:
                self.seen.add("a refused watch whose program keeps its last value")
            return
        assert state is not None
        assert state.key == KEY
        assert state.value == side.told
        assert state.live == watcher.live
        if state.value is not None and not state.live:
            self.seen.add("a value that is not live")
        if is_newest(world, i) and world.store.top > 0:
            self.seen.add("live with the newest value")
            if i == 1 and world.sides[0].watcher.stalled and world.sides[0].slot.due:
                self.seen.add("newest for one watcher while the other does not read")


RARE = {"stall": 0.3, "drop": 0.3, "restart": 0.2, "refuse": 0.15, "close": 0.08}


def _walk(rules: Rules, seed: int, seen: set[str]) -> None:
    choose = random.Random(seed)  # noqa: S311
    model = latest_model(rules)
    state = model.init
    assert isinstance(state, World)
    run = Run(rules, seen)
    run.agrees_with(state)
    trace: list[str] = []
    for _ in range(STEPS):
        enabled = [action for action in model.actions if action.enabled(state)]
        if not enabled:
            return
        weights = [RARE.get(action.name.rpartition("_")[0], 1.0) for action in enabled]
        action = choose.choices(enabled, weights)[0]
        after = action.apply(state)
        trace.append(action.name)
        try:
            run.apply(action.name, state, after)
            run.agrees_with(after)
        except AssertionError as error:
            msg = f"seed {seed}, actions {trace}"
            raise AssertionError(msg) from error
        state = after


ALWAYS = {
    "live with the newest value",
    "a version that was skipped",
    "no value after a value",
    "a value after no value",
    "a value that is not live",
    "the same version again on a new connection",
    "a mark that waits for room",
    "a VALUE that arrives after the close",
    "a WATCH and an UNWATCH that the model does not send",
}
REFUSAL = {
    "a refused watch whose program keeps its last value",
    "a refused watch that is not sent again",
    "an UNWATCH for a watch that is not kept",
}


@pytest.mark.parametrize(
    ("rules", "always"),
    [
        (Rules(changes=4, drops=2), ALWAYS),
        (Rules(room=2, other=2, changes=4), ALWAYS | {"a frame of another operation"}),
        (
            Rules(changes=4, restarts=1, refusals=1),
            ALWAYS | REFUSAL | {"a restart", "a lower version after a restart"},
        ),
        (
            Rules(watchers=2, changes=3, refusals=1),
            ALWAYS | REFUSAL | {"newest for one watcher while the other does not read"},
        ),
    ],
    ids=["one-watcher", "room-for-two-and-other-frames", "restart-and-refusal", "two-watchers"],
)
def test_peer_state_and_store_replay_the_latest_model(rules: Rules, always: set[str]) -> None:
    seen: set[str] = set()
    for seed in range(WALKS):
        _walk(rules, seed, seen)
    assert seen >= always, always - seen


def test_a_holder_without_the_values_bit_gets_no_frame_in_any_walk() -> None:
    seen: set[str] = set()
    for seed in range(300):
        _walk(Rules(has_bit=False, changes=4, drops=2), seed, seen)
    # No walk has a value, a mark or a held WATCH: none of the situations above.
    assert seen == set()
