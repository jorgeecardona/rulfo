"""``PeerState`` replays runs of the request model on the C core.

Each walk takes random actions of the model and makes the matching calls on two ``PeerState``
objects for each replier. After every action they agree on the outcome, the replies received from
each replier, the requests given to each handler and the replies delivered after the outcome. Half
of the walks store replies and send them again, and half store none.

A takeover is replayed: the requester gets a new ``PeerState`` with nothing open, the replier
keeps its own, and after ``connect`` the new one sends the request with ``sent_before=True``.
While the new requester has no connection, ``PeerState`` has no request: at the deadline the test
sets ``expired`` itself, as ``Peer`` does for a call that waits.

A requester that stops waiting is replayed with ``abandon(stop=True)``. The STOP waits in the
same queue as the copies, so the replier reads it in the order it was sent. When the replier
gives ``StopReceived``, the test calls ``reply`` once more, as a handler that ignores its
cancellation, and then ``give_up``: nothing may go on the wire.

A requester that stops waiting without a connection gets the next one at once, as the repliers of
the model do. The STOP that ``PeerState`` sends in that handshake is held back until the model's
``stop_later``.

Not replayed, because one clock and one ``PeerState`` per replier cannot produce them:

- a copy read from a closed connection;
- a deadline that passes on one side only: before ``deadline`` no connection expires and no id
  is forgotten, and after it no copy is read;
- a first send without a connection (``may_start_unconnected``): ``PeerState.request`` raises,
  and ``Peer`` turns that into ``unroutable``.

``LatestState`` replays runs of ``models/network.py`` at the end of this file. Each datagram that
it sends is kept under the message of the model that it is, and a delivery of the model is
replayed only for a message that the code sent: a datagram that was never sent is a lost one.
Where the model allows a send that the design makes certain (a resend, a repeated WATCH, a VALUE
after a change), the code must make it.
"""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass, field
from typing import cast

import pytest

from links import frames
from network import Rules as NetworkRules
from network import World as NetworkWorld
from network import network_model
from request_reply import Replier, Rules, Stop, World, request_model
from rulfo import (
    Config,
    Ended,
    Event,
    LatestState,
    PeerState,
    Ready,
    ReplyReceived,
    RequestReceived,
    StopReceived,
    Store,
    ValueReceived,
)
from rulfo._core import ffi, lib

DEADLINE = 1000
KEEP = 60000
WALKS = 4000
REQUEST_ID = bytes(range(16))
KEY = "op"
BODY = b"ask"
STOP = 0x06  # the kind of a STOP frame, at offset 4


@dataclass
class Pair:
    """The two ``PeerState`` between the requester and one replier, and what is in flight."""

    requester: PeerState
    replier: PeerState
    copies: deque[bytes] = field(default_factory=deque[bytes])
    frames: deque[bytes] = field(default_factory=deque[bytes])
    received: int = 0
    requests: int = 0  # RequestReceived events of the replier
    refused: int = 0  # calls of refuse
    outcome: str | None = None
    waiting: bool = False  # after a takeover, until the new requester has a connection
    held: list[bytes] = field(default_factory=list[bytes])  # a STOP until ``stop_later``


class Run:
    """The ``PeerState`` side of one walk. ``seen`` collects the situations it went through."""

    def __init__(self, repliers: int, seen: set[str], *, replay: bool) -> None:
        self.now = 0
        self.outcome: str | None = None
        self.late = 0
        self.abandoned = False
        self.seen = seen
        # The link check is off: the request model has no PING.
        replay_bytes = 1024 if replay else 0
        self.config = Config(keep=KEEP / 1000, max_ids=4, replay_bytes=replay_bytes, ping=0)
        self.pairs = [Pair(PeerState(self.config), PeerState(self.config)) for _ in range(repliers)]
        for pair in self.pairs:
            assert self._join(pair) == []

    def _join(self, pair: Pair) -> list[bytes]:
        """Connects the pair and returns the copies the requester sends again by itself."""
        peers = (pair.requester, pair.replier)
        for peer in peers:
            peer.connected(self.now)
        first = [peer.data_to_send() for peer in peers]
        for peer, preface in zip(peers, reversed(first), strict=True):
            assert peer.receive(preface, self.now) == []
        second = [peer.data_to_send() for peer in peers]
        assert pair.replier.receive(second[0], self.now) == [Ready()]
        events = pair.requester.receive(second[1], self.now)
        assert events[0] == Ready()
        self._take(pair, events[1:])
        return frames(pair.requester.data_to_send())

    def _take(self, pair: Pair, events: list[Event]) -> None:
        """Count what the requester of ``pair`` was told."""
        if self.abandoned:
            # Rule 15: no outcome and no reply after the requester stopped waiting.
            assert events == []
            return
        for event in events:
            if isinstance(event, ReplyReceived):
                assert (event.number, event.body) == (pair.received, bytes([pair.received]))
                pair.received += 1
                self.late += self.outcome is not None
            else:
                assert isinstance(event, Ended)
                assert pair.outcome is None
                pair.outcome = event.outcome.value
                assert event.replies == pair.received

    def _combine(self) -> None:
        """One outcome for all repliers. ``PeerState`` gives one for each."""
        if self.outcome is not None:
            return
        outcomes = [pair.outcome for pair in self.pairs]
        if "expired" in outcomes:
            self.outcome = "expired"
        elif all(outcomes):
            self.outcome = "busy" if "busy" in outcomes else "completed"

    def _send(self, pair: Pair, *, sent_before: bool = False) -> None:
        pair.requester.request(REQUEST_ID, KEY, BODY, DEADLINE, self.now, sent_before=sent_before)
        pair.copies.append(pair.requester.data_to_send())

    def _takeover(self, pair: Pair) -> None:
        """The requester process is gone. A new one starts, with no connection."""
        pair.replier.disconnected()
        pair.copies.clear()
        pair.frames.clear()
        pair.requester = PeerState(self.config)
        pair.received, pair.outcome, pair.waiting = 0, None, True

    def apply(self, name: str, before: World, after: World) -> None:  # noqa: C901 -- one branch each
        """Do on ``PeerState`` what the model action ``name`` did from ``before`` to ``after``."""
        if name == "send":
            for pair in self.pairs:
                self._send(pair)
        elif name == "retry":
            self.outcome = None
            for pair in self.pairs:
                pair.received, pair.outcome = 0, None
                self._send(pair)
        elif name == "takeover":
            for pair in self.pairs:
                self._takeover(pair)
            self.seen.add("a takeover")
        elif name == "abandon":
            self._abandon(before, after)
        elif name == "abandon_offline":
            self._abandon_offline()
        elif name == "stop_later":
            self._stop_later(before, after)
        elif name == "deadline":
            self._deadline()
        else:
            replier, action = name.split("_", 1)
            self._apply_replier(int(replier[1:]), action, before, after)
        self._combine()

    def _deadline(self) -> None:
        self.now = max(self.now, DEADLINE)
        for pair in self.pairs:
            self._take(pair, pair.requester.poll(self.now))
            if self.abandoned:
                continue
            if pair.waiting:
                assert pair.requester.open_requests == 0
                pair.outcome = "expired"
                self.seen.add("expired while a takeover waits for a connection")
            assert pair.outcome is not None

    def _abandon(self, before: World, after: World) -> None:
        """The requester stops waiting, and tells each replier that the model tells."""
        self.abandoned = True
        pairs = zip(self.pairs, before.repliers, after.repliers, strict=True)
        for pair, old, new in pairs:
            pair.requester.abandon(REQUEST_ID, stop=True)
            assert pair.requester.idle
            sent = frames(pair.requester.data_to_send())
            if len(new.inbox) == len(old.inbox):
                # No connection after a takeover, or this replier has sent its end.
                assert sent == []
                self.seen.add("no stop for a replier that is not waited for")
                continue
            assert isinstance(new.inbox[-1], Stop)
            assert len(sent) == 1 and sent[0][4] == STOP
            pair.copies.append(sent[0])

    def _abandon_offline(self) -> None:
        """The connections end, and then the requester stops waiting."""
        self.abandoned = True
        for pair in self.pairs:
            pair.requester.disconnected()
            pair.replier.disconnected()
            pair.copies.clear()
            pair.frames.clear()
            pair.requester.abandon(REQUEST_ID, stop=True)
            assert pair.requester.data_to_send() == b""
            if not pair.waiting:
                pair.held = self._join(pair)
            assert pair.requester.idle
        self.seen.add("a stop without a connection")

    def _stop_later(self, before: World, after: World) -> None:
        """Each replier that the model tells now gets the STOP of the new connection."""
        pairs = zip(self.pairs, before.repliers, after.repliers, strict=True)
        for pair, old, new in pairs:
            if len(new.inbox) == len(old.inbox):
                assert pair.held == []
                continue
            assert isinstance(new.inbox[-1], Stop)
            assert len(pair.held) == 1
            assert pair.held[0][4] == STOP
            pair.copies.append(pair.held.pop())
            self.seen.add("a stop sent later")

    def _apply_replier(self, i: int, action: str, before: World, after: World) -> None:
        pair = self.pairs[i]
        old, new = before.repliers[i], after.repliers[i]
        if action in ("reply", "end", "refuse"):
            self._answer(pair, action, old, new)
        elif action == "receive":
            self._receive(pair, old, new)
        elif action == "replay":
            self._replay(pair, old.sent, ended=old.phase == "ended")
        elif action == "deliver":
            self._take(pair, pair.requester.receive(pair.frames.popleft(), self.now))
        elif action == "disconnect":
            self._reconnect(pair, resend=new.inbox == (True,))
        elif action == "connect":
            assert self._join(pair) == []
            pair.waiting = False
            assert new.inbox == (True,)
            self._send(pair, sent_before=True)
        elif action == "forget":
            self._forget(pair)
        elif action.startswith("expire"):
            if int(action.removeprefix("expire")) == new.conn:
                self._drop_copies(pair, stops=False)
        else:
            assert action in ("start", "hang", "crash")

    def _answer(self, pair: Pair, action: str, old: Replier, new: Replier) -> None:
        """A call of the handler: a reply, the end or a refusal."""
        if action == "reply":
            pair.replier.reply(REQUEST_ID, bytes([old.sent]))
        elif action == "end":
            pair.replier.end(REQUEST_ID)
        else:
            pair.refused += 1
            pair.replier.refuse(REQUEST_ID)
        sent = frames(pair.replier.data_to_send())
        if len(new.outbox) == len(old.outbox):
            assert sent == []
            assert action == "refuse" or old.waiting
            self.seen.add("a refusal that is not sent" if action == "refuse" else "a lost frame")
            return
        assert len(sent) == 1
        pair.frames.append(sent[0])

    def _receive(self, pair: Pair, old: Replier, new: Replier) -> None:
        events = pair.replier.receive(pair.copies.popleft(), self.now)
        marked = old.inbox[0]
        if isinstance(marked, Stop):
            self._stop(pair, events, old, new)
            return
        taken = old.phase not in ("taken", "running") and new.phase in ("taken", "running")
        if taken:
            assert events == [RequestReceived(REQUEST_ID, KEY, BODY, DEADLINE, repeat=marked)]
            pair.requests += 1
        else:
            assert events == []
        assert pair.replier.data_to_send() == b""

    def _stop(self, pair: Pair, events: list[Event], old: Replier, new: Replier) -> None:
        """The replier read a STOP: the handler is cancelled, and nothing more is sent."""
        if not new.stopped:
            assert events == []
            assert pair.replier.data_to_send() == b""
            known = "that has ended" if old.phase == "ended" else "that is not known"
            self.seen.add(f"a stop for an id {known}")
            return
        assert events == [StopReceived(REQUEST_ID)]
        # A handler that ignores its cancellation: its reply is not sent (rule 18).
        pair.replier.reply(REQUEST_ID, b"late")
        assert pair.replier.stored_bytes == 0
        pair.replier.give_up(REQUEST_ID)
        assert pair.replier.data_to_send() == b""
        if old.phase == "taken":
            self.seen.add("a stop before the handler started")
        else:
            self.seen.add("a stop after a reply" if old.sent else "a stop before the first reply")

    def _replay(self, pair: Pair, sent: int, *, ended: bool) -> None:
        assert pair.replier.receive(pair.copies.popleft(), self.now) == []
        again = frames(pair.replier.data_to_send())
        assert len(again) == sent + ended
        pair.frames.extend(again)
        self.seen.add("replies sent again")

    def _reconnect(self, pair: Pair, *, resend: bool) -> None:
        pair.requester.disconnected()
        pair.replier.disconnected()
        pair.copies.clear()
        pair.frames.clear()
        copies = self._join(pair)
        assert len(copies) == resend
        pair.copies.extend(copies)

    def _drop_copies(self, pair: Pair, *, stops: bool) -> None:
        """Past the deadline each copy is read and nothing happens.

        A STOP is not a copy: it stays in the queue unless ``stops`` is true.
        """
        kept = [frame for frame in pair.copies if frame[4] == STOP and not stops]
        for frame in pair.copies:
            if frame not in kept:
                assert pair.replier.receive(frame, self.now) == []
                assert pair.replier.data_to_send() == b""
        pair.copies = deque(kept)

    def _forget(self, pair: Pair) -> None:
        self.now = max(self.now, DEADLINE + KEEP)
        assert pair.replier.poll(self.now) == []
        assert pair.replier.idle
        # The id is gone: a STOP that is read now is for an id that is not known.
        self._drop_copies(pair, stops=True)
        self.seen.add("a forgotten id")

    def agrees_with(self, s: World) -> None:
        assert self.outcome == s.outcome
        assert [p.received for p in self.pairs] == [st.received for st in s.streams]
        # Each request the handler got was started, refused, or still waits for that decision.
        assert [p.requests - p.refused for p in self.pairs] == [
            r.runs + (r.taken is not None) for r in s.repliers
        ]
        assert [p.outcome in ("completed", "busy") for p in self.pairs] == [
            st.ended for st in s.streams
        ]
        assert self.late == s.late
        # Before the first id can be forgotten, both keep the same ids.
        if self.now < DEADLINE + KEEP:
            assert [p.replier.idle for p in self.pairs] == [not r.remembers for r in s.repliers]


def _replayable(s: World, name: str, *, replay: bool) -> bool:
    """Whether ``PeerState`` can be driven through the action ``name`` from ``s``."""
    if name.endswith("_old"):
        return False
    if "_expire" in name:
        return s.past_deadline
    if name.endswith("_forget"):
        phase = s.repliers[int(name[1 : name.index("_")])].phase
        return s.past_deadline and phase in ("ended", "stopped")
    if name.endswith("_replay") and not replay:
        return False
    if name.endswith("_receive") and replay:
        # PeerState with stored replies sends them again: it never ignores such a copy.
        # After a STOP it stores none, and ignores the copy.
        r = s.repliers[int(name[1 : name.index("_")])]
        again = r.inbox[0] is True and r.remembers and not r.stopped
        if again and (r.sent > 0 or r.phase == "ended"):
            return False
    return not (s.past_deadline and name.endswith(("_receive", "_replay")))


def _walk(rules: Rules, seed: int, seen: set[str]) -> None:
    choose = random.Random(seed)  # noqa: S311
    model = request_model(rules)
    assert isinstance(model.init, World)
    state: World = model.init
    replay = seed % 2 == 0
    run = Run(rules.repliers, seen, replay=replay)
    trace: list[str] = []
    while True:
        enabled = [
            a
            for a in model.actions
            if a.enabled(state) and _replayable(state, a.name, replay=replay)
        ]
        if not enabled:
            return
        # Faults and the deadline are rarer, so that walks reach the ends of a request.
        rare = ("deadline", "_hang", "_crash")
        weights = [0.15 if a.name.endswith(rare) else 1.0 for a in enabled]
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
        if state.abandoned and state.past_deadline:
            seen.add("no outcome for a requester that stopped waiting")
        if state.outcome is not None:
            seen.add(state.outcome)
            if state.retries:
                seen.add(f"{state.outcome} after a retry")
            if state.outcome == "completed" and any(r.lost_end for r in state.repliers):
                seen.add("completed after a lost end")
            if state.takeovers:
                seen.add(f"{state.outcome} after a takeover")


ALWAYS = {
    "completed",
    "busy",
    "expired",
    "completed after a retry",
    "completed after a lost end",
    "a refusal that is not sent",
    "replies sent again",
    "a forgotten id",
}
TAKEOVER = {
    "a takeover",
    "completed after a takeover",
    "expired after a takeover",
    "expired while a takeover waits for a connection",
    "a lost frame",
}


STOPPED = {
    "a stop before the handler started",
    "a stop before the first reply",
    "a stop after a reply",
    "a stop for an id that has ended",
    "a stop for an id that is not known",
    "no outcome for a requester that stopped waiting",
    "a stop without a connection",
    "a stop sent later",
}


# With two repliers and two takeovers, the walks do not reach a retry that completes.
@pytest.mark.parametrize(
    ("rules", "always"),
    [
        (Rules(), ALWAYS),
        (Rules(refusals=2, disconnects=2, redeliveries=2), ALWAYS),
        (Rules(repliers=2, max_replies=1, refusals=2), ALWAYS),
        (Rules(takeovers=1), ALWAYS | TAKEOVER),
        (
            Rules(repliers=2, max_replies=1, refusals=2, takeovers=2),
            (ALWAYS | TAKEOVER) - {"completed after a retry"},
        ),
        (Rules(abandons=True), ALWAYS | STOPPED),
        (
            Rules(abandons=True, repliers=2, max_replies=1, refusals=2, takeovers=1),
            (ALWAYS | TAKEOVER | STOPPED | {"no stop for a replier that is not waited for"})
            - {"completed after a retry", "completed after a lost end"},
        ),
    ],
    ids=[
        "one-replier",
        "more-faults",
        "two-repliers",
        "takeover",
        "two-repliers-takeovers",
        "stop",
        "stop-two-repliers-takeover",
    ],
)
def test_peer_state_replays_the_model(rules: Rules, always: set[str]) -> None:
    seen: set[str] = set()
    for seed in range(WALKS):
        _walk(rules, seed, seen)
    assert seen >= always, always - seen
    assert not {"busy after a takeover", "unroutable after a takeover"} & seen


HOLDER = ("holder",)
WATCHER = ("watcher",)
WATCH_ID = bytes(range(16))
CLOCK = 1_000_000  # the start of the holder's first run, microseconds
NETWORK_WALKS = 1500
NETWORK_STEPS = 60
# No watch is forgotten and no value stops being live during a walk: the model has no time.
QUIET = Config(silence=1_000_000)


@dataclass(frozen=True)
class Datagram:
    """The fields of one datagram that the test compares."""

    kind: int
    flags: int
    epoch: int
    count: int
    have: tuple[int, int]
    body: bytes


def _decode(data: bytes) -> Datagram:
    made = ffi.new("rf_dgram *")
    source = ffi.from_buffer("uint8_t[]", data)
    assert lib.rf_dgram_decode(source, len(data), made) == lib.RF_OK
    body = bytes(ffi.buffer(made.body.ptr, made.body.len)) if made.body.len else b""
    return Datagram(
        made.kind,
        made.flags,
        made.epoch,
        made.count,
        (made.have.epoch, made.have.count),
        body,
    )


class NetworkRun:
    """One holder and one watcher, driven by the actions of the network model."""

    def __init__(self, seen: set[str]) -> None:
        self.seen = seen
        self.now = 0
        self.starts: dict[int, int] = {0: 0}  # a start of the code to the start of the model
        self.values: dict[object, bytes] = {}  # holder to watcher, by the message of the model
        self.answers: dict[object, bytes] = {}
        self.restarts = 0
        self.session = 0
        self._new_holder(CLOCK, 0)
        self._new_watcher()

    def _new_holder(self, clock: int, model_start: int) -> None:
        self.store = Store(max_value=1152)
        self.holder = LatestState(clock, QUIET, store=self.store)
        self.starts[clock] = model_start
        self.known = False  # the holder has the watch
        self.proved = False  # a WATCH named the current start
        self.resends = 0

    def _new_watcher(self) -> None:
        self.watcher = LatestState(CLOCK, QUIET)
        self.watcher.watch(WATCH_ID, "k", HOLDER, self.now, session=self.session + 1)
        self.watcher.datagrams_to_send()  # lost: the model sends it with ``refresh``

    def _version(self, epoch: int, count: int) -> tuple[int, int]:
        return (self.starts[epoch], count)

    def _sent_by_holder(self) -> list[Datagram]:
        sent: list[Datagram] = []
        for data, address in self.holder.datagrams_to_send():
            assert address == WATCHER
            datagram = _decode(data)
            assert datagram.kind == lib.RF_VALUE
            if datagram.flags != lib.RF_VALUE_CURRENT:
                version = self._version(datagram.epoch, datagram.count)
                body = b"" if datagram.flags else f"{version[0]}-{version[1]}".encode()
                assert datagram.body == body
                self.values[version] = data
            sent.append(datagram)
        return sent

    def _sent_by_watcher(self) -> tuple[int, tuple[int, int]]:
        """The one WATCH that the watcher sent, as the answer of the model."""
        sent = self.watcher.datagrams_to_send()
        assert len(sent) == 1, sent
        data, address = sent[0]
        assert address == HOLDER
        datagram = _decode(data)
        assert datagram.kind == lib.RF_WATCH
        have = (0, 0) if datagram.have == (0, 0) else self._version(*datagram.have)
        answer = (datagram.epoch - 1, have)
        self.answers[answer] = data
        return answer

    def _later(self, state: LatestState) -> None:
        """Lets time pass to the next thing that ``state`` does by itself, within 1 s."""
        due = state.next_time()
        assert due is not None
        assert due <= self.now + 1000, "nothing is sent again"
        self.now = max(self.now, due)
        state.poll(self.now)

    def can(self, name: str, s: NetworkWorld, message: object) -> bool:
        """Whether the code can do the action: it has the datagram, or is bound to send one."""
        if name.startswith("value:deliver"):
            return message in self.values
        if name.startswith("answer:deliver"):
            return message in self.answers
        if name == "resend":
            return self.proved and self.resends < 8
        return True

    def apply(self, name: str, before: NetworkWorld, after: NetworkWorld, message: object) -> None:
        if name == "change":
            self.store.put("k", f"{after.start}-{after.count}".encode())
            self.holder.poll(self.now)
            sent = self._sent_by_holder()
            assert len(sent) == (1 if self.known else 0)
            self.resends = 0
        elif name == "restart":
            self.restarts += 1
            self._new_holder(CLOCK + 1000 * self.restarts, after.start)
            self.seen.add("a restart of the holder")
        elif name == "watcher_restart":
            self.session = after.session
            self._new_watcher()
            self.seen.add("a restart of the watcher")
        elif name == "refresh":
            self._later(self.watcher)
            assert self._sent_by_watcher() == (after.session, after.got)
        elif name == "resend":
            self._later(self.holder)
            sent = self._sent_by_holder()
            assert [(d.flags != lib.RF_VALUE_CURRENT) for d in sent] == [True]
            assert self._version(sent[0].epoch, sent[0].count) == (after.start, after.count)
            self.resends += 1
            self.seen.add("a resend")
        elif name.startswith("value:deliver"):
            self._deliver_value(before, after, message)
        elif name.startswith("answer:deliver"):
            self._deliver_answer(before, after, message)

    def _deliver_value(self, before: NetworkWorld, after: NetworkWorld, message: object) -> None:
        events = self.watcher.receive(self.values[message], HOLDER, self.now)
        assert self._sent_by_watcher() == (after.session, after.got)
        if after.got == before.got:
            # The same for the first "no value": the code takes it, the model has it already.
            if after.got == (0, 0):
                assert all(isinstance(e, ValueReceived) and e.value.body is None for e in events)
                return
            assert events == []
            self.seen.add("a value that is not taken")
            return
        [event] = events
        assert isinstance(event, ValueReceived)
        start, count = after.got
        assert event.value.version == count
        assert event.value.body == (f"{start}-{count}".encode() if count else None)

    def _deliver_answer(self, before: NetworkWorld, after: NetworkWorld, message: object) -> None:
        session = cast("tuple[int, tuple[int, int]]", message)[0]
        self.holder.receive(self.answers[message], WATCHER, self.now)
        sent = self._sent_by_holder()
        if before.wsession is not None and session < before.wsession:
            assert sent == []
            self.seen.add("an old answer that is dropped")
            return
        self.known = True
        # The code's version: the model has one for "nothing" and for start 0 without a change.
        self.proved = self.proved or _decode(self.answers[message]).have[0] == self.holder.start
        self.resends = 0
        newest = (after.start, after.count)
        assert after.answered is not None
        [datagram] = sent
        assert self._version(datagram.epoch, datagram.count) == newest
        current = datagram.flags == lib.RF_VALUE_CURRENT
        # Before the first change of the first run the model has one version for "nothing" and
        # for "no value of start 0". The code has two, so either answer is right there.
        if newest != (0, 0):
            assert current == (after.answered >= newest)
        if current:
            self.seen.add("a current value")
            if self.watcher.watch_state(WATCH_ID) is not None and after.got == newest:
                # It changes nothing: the watcher has this version.
                data = self.holder_current(datagram)
                assert self.watcher.receive(data, HOLDER, self.now) == []
                assert self.watcher.datagrams_to_send() == []

    def holder_current(self, datagram: Datagram) -> bytes:
        made = ffi.new(
            "rf_dgram *",
            {
                "kind": lib.RF_VALUE,
                "flags": datagram.flags,
                "id": {"bytes": WATCH_ID},
                "epoch": datagram.epoch,
                "count": datagram.count,
            },
        )
        out = ffi.new("uint8_t[]", lib.RF_DGRAM_MAX_SIZE)
        size = ffi.new("size_t *")
        assert lib.rf_dgram_encode(made, out, lib.RF_DGRAM_MAX_SIZE, size) == lib.RF_OK
        return bytes(ffi.buffer(out, size[0]))


def _message(name: str, state: NetworkWorld) -> object:
    """The message of a delivery: the name of the action ends with it."""
    for kind, messages in (("value", state.values), ("answer", state.answers)):
        for message in messages:
            if name == f"{kind}:deliver:{message!r}":
                return message
    return None


def _network_walk(rules: NetworkRules, seed: int, seen: set[str]) -> None:
    choose = random.Random(seed)  # noqa: S311
    model = network_model(rules)
    assert isinstance(model.init, NetworkWorld)
    state: NetworkWorld = model.init
    run = NetworkRun(seen)
    trace: list[str] = []
    for _ in range(NETWORK_STEPS):
        enabled = [(a, _message(a.name, state)) for a in model.actions if a.enabled(state)]
        enabled = [(a, m) for a, m in enabled if run.can(a.name, state, m)]
        if not enabled:
            return
        rare = ("restart", "watcher_restart")
        weights = [0.15 if a.name in rare or ":drop" in a.name else 1.0 for a, _ in enabled]
        action, message = choose.choices(enabled, weights)[0]
        after = action.apply(state)
        trace.append(action.name)
        try:
            run.apply(action.name, state, after, message)
        except AssertionError as error:
            msg = f"seed {seed}, actions {trace}"
            raise AssertionError(msg) from error
        state = after


@pytest.mark.parametrize(
    "rules",
    [
        NetworkRules(),
        NetworkRules(versions=2, restarts=2),
        NetworkRules(versions=3, watcher_restarts=2),
    ],
    ids=["one-version", "two-holder-restarts", "two-watcher-restarts"],
)
def test_latest_state_replays_the_network_model(rules: NetworkRules) -> None:
    seen: set[str] = set()
    for seed in range(NETWORK_WALKS):
        _network_walk(rules, seed, seen)
    always = {
        "a restart of the holder",
        "a restart of the watcher",
        "a resend",
        "a current value",
        "a value that is not taken",
        "an old answer that is dropped",
    }
    assert seen >= always, always - seen


def test_a_holder_whose_clock_went_back_passes_the_start_of_the_watcher() -> None:
    """Rule N6: the holder takes a higher start than the one that a WATCH names."""
    watcher = LatestState(CLOCK, QUIET)
    store = Store(max_value=1152)
    holder = LatestState(CLOCK, QUIET, store=store)
    store.put("k", b"old")
    watcher.watch(WATCH_ID, "k", HOLDER, 0, session=1)

    def exchange() -> list[Event]:
        events: list[Event] = []
        for _ in range(10):
            asks = watcher.datagrams_to_send()
            for data, _ in asks:
                holder.receive(data, WATCHER, 0)
            for data, _ in holder.datagrams_to_send():
                events += watcher.receive(data, HOLDER, 0)
        return events

    exchange()
    store = Store(max_value=1152)
    holder = LatestState(CLOCK - 500, QUIET, store=store)
    store.put("k", b"new")
    watcher.poll(1000)
    [event] = exchange()
    assert isinstance(event, ValueReceived)
    assert event.value.body == b"new"
    assert holder.start == CLOCK + 1
