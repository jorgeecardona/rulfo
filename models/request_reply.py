"""Model of the ``request`` operation: one request, N repliers and a deadline.

The rules are in ``docs/operations.md``. ``Rules`` turns each rule on or off, so a test can show
that a property holds with the rule and fails without it.

What the model leaves out is listed in ``docs/model.md``.

Run: python models/request_reply.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from musil import Action, LivenessResult, Model, Result, check, check_liveness

type Outcome = Literal["completed", "busy", "expired", "unroutable"]
type Phase = Literal["idle", "taken", "running", "ended", "stopped", "hung", "crashed"]
type Redeliver = Literal["never", "to_dedup", "to_all"]
type Forget = Literal["after_every_deadline", "after_own_deadline", "when_not_running", "any_time"]
type Repeat = Literal["after_reconnect", "any_time"]
type Retry = Literal["never", "all_refused", "any_refused"]


@dataclass(frozen=True)
class Reply:
    """One reply frame. ``number`` counts the replies of one replier, from 0."""

    number: int


@dataclass(frozen=True)
class End:
    """The end frame of one replier. ``count`` is the number of replies it sent.

    ``busy`` means the replier refused the request.
    """

    count: int
    busy: bool = False


type Frame = Reply | End


@dataclass(frozen=True)
class Rules:
    """Which rules of ``request`` are on, and how many faults a run may have.

    The defaults are the design. Every other value exists for a test that shows a property fail.

    - ``redeliver``: who gets the request again. ``to_dedup`` sends it only when ``dedup`` is on.
    - ``repeat``: when a second copy can be sent. ``after_reconnect`` sends it only after the
      connection dropped. ``any_time`` also sends it on the same connection, while the first copy
      or its answer is still in flight.
    - ``refuses_repeats``: whether a replier may refuse a copy marked as sent again.
    - ``refuses_on_closed``: whether a replier that decides to refuse after the copy's connection
      closed still sends the busy end, on the new connection.
    - ``reads_old_connection``: whether the requester still reads the old connection after it sent
      the request again on a new one.
    - ``retry``: when a requester that got ``busy`` sends the request again: only when every
      replier refused, or when any replier did.

    - ``replays``: whether the program may send the replies again after a copy marked as sent
      again with a known id: all of them, then the end if it was sent. It can also do nothing.
    - ``takes_next_only``: whether the requester takes only the next reply number of a replier.

    - ``takeovers``: how many times a new requester process takes the request over. The process
      before it is gone, with its connections. The new one sends a copy to each replier when it
      has a connection to it. There is no takeover when ``redeliver`` sends no repeat: a
      replier that does not drop repeated ids must not get a second copy.
    - ``marks_takeover``: whether that copy is marked as sent again.
    - ``takeover_waits``: whether the new process waits for a connection until the deadline.
      When false, it can answer ``unroutable`` while it has no connection.
    - ``may_start_unconnected``: whether the first process can have no connection when it sends.
      It sends no copy then, and the outcome is ``unroutable``.

    - ``abandons``: whether the requester may stop waiting (rule 15). It then gets no outcome.
    - ``abandon_drops``: whether it drops every frame that arrives after that.
    - ``sends_stop``: whether it then sends a STOP to each replier that it has a connection to
      and that has no end yet (rule 17). False is a replier without the capability bit.
    - ``stops_later``: whether a requester that stopped waiting without a connection sends the
      STOP on the next one. False is rulfo 0.1.31.
    - ``stops_at_takeover``: whether a process that another one replaces sends a STOP on its
      connections before it goes. Rule 17 says that it does not.
    - ``stop_silences``: whether a replier that read a STOP sends nothing more for the id
      (rule 18). When false, the handler goes on and its frames go on the wire.
    - ``forgets_at_stop``: whether a replier drops the id from its store when it reads a STOP.
      Rule 18 says that it keeps it.

    A replier always looks up the id first: a copy with a known id never runs and is never
    refused.
    - ``forget``: when a replier may drop the id from its store. ``after_every_deadline`` is the
      design: the keep time ended, so every copy, also one read later, is past its deadline.
      ``after_own_deadline`` waits only for the deadline of the copy that ran.

    Each connection gives a copy its own deadline on the replier's clock: it can pass before or
    after the requester's deadline, and before or after the one of another connection. The model
    takes as given that the keep time covers the difference. The arithmetic is not modelled.
    """

    repliers: int = 1
    max_replies: int = 2
    deadline: bool = True
    detects_no_replier: bool = True
    dedup: bool = True
    redeliver: Redeliver = "to_dedup"
    forget: Forget = "after_every_deadline"
    checks_reply_count: bool = True
    drops_late_replies: bool = True
    may_hang: bool = True
    crashes: int = 1
    disconnects: int = 1
    redeliveries: int = 1
    repeat: Repeat = "after_reconnect"
    refusals: int = 1
    retry: Retry = "all_refused"
    refuses_repeats: bool = False
    refuses_on_closed: bool = False
    reads_old_connection: bool = False
    replays: bool = True
    takes_next_only: bool = True
    takeovers: int = 0
    marks_takeover: bool = True
    takeover_waits: bool = True
    may_start_unconnected: bool = False
    abandons: bool = False
    abandon_drops: bool = True
    sends_stop: bool = True
    stops_later: bool = True
    stops_at_takeover: bool = False
    stop_silences: bool = True
    forgets_at_stop: bool = False


@dataclass(frozen=True)
class Copy:
    """One copy of the request: whether it is marked as sent again, and its connection."""

    marked: bool
    conn: int


@dataclass(frozen=True)
class Stop:
    """One STOP frame, and the connection it was sent on."""

    conn: int


type Sent = bool | Stop
type Unread = Copy | Stop


@dataclass(frozen=True)
class Replier:
    """One replier and the frames in flight on its connections.

    ``runs`` counts handler starts. ``conn`` numbers the current connection. ``inbox`` holds what
    the requester sent on it and the replier has not read, in send order: a copy of the request
    is ``True`` when it is marked as sent again, and a ``Stop`` is a STOP. ``old`` holds the
    unread frames of closed connections: a replier can still read them. ``outbox`` holds frames
    not yet received by the requester, in send order.

    In the phase ``taken`` the replier read a copy, may still refuse it, and has not started the
    handler. ``taken`` is that copy. ``all_past`` means that the keep time ended: every deadline
    passed. ``lost_end`` records that a connection drop lost the end of the handler. ``past`` holds the connections whose deadline passed. Only ``after_own_deadline``
    needs ``past`` and keeps ``taken`` after the start: the design drops the unread copies of a
    connection when its deadline passes, which is all that the deadline does there.

    ``waiting`` means that the requester process that took over has no connection to this replier
    yet. It sent no copy to it, and every frame that the replier sends is lost.

    ``stopped`` means that the replier read a STOP for a request that it had taken and that had
    no end. In the phase ``stopped`` the handler is cancelled. ``after_stop`` counts the frames
    that the replier sent after that. It must stay 0.
    """

    phase: Phase = "idle"
    remembers: bool = False
    runs: int = 0
    sent: int = 0
    conn: int = 0
    inbox: tuple[Sent, ...] = ()
    old: tuple[Unread, ...] = ()
    outbox: tuple[Frame, ...] = ()
    taken: Copy | None = None
    past: frozenset[int] = frozenset()
    all_past: bool = False
    lost_end: bool = False
    waiting: bool = False
    stopped: bool = False
    after_stop: int = 0


@dataclass(frozen=True)
class Stream:
    """What the requester has from one replier."""

    received: int = 0
    ended: bool = False
    refused: bool = False


@dataclass(frozen=True)
class World:
    """The requester, the repliers and the fault counters.

    ``late`` counts replies handed to the caller after the outcome. It must stay 0.
    ``streams`` and ``outcome`` belong to the requester process that lives now. ``unconnected``
    records that a process answered ``unroutable``, or would have, for lack of a connection.

    ``abandoned`` means that the requester stopped waiting (rule 15). ``after_abandon`` counts
    the frames that it took after that. It must stay 0.

    ``offline`` means that it had no connection when it stopped waiting. ``stop_waits`` means
    that its STOP is not sent yet.
    """

    repliers: tuple[Replier, ...]
    streams: tuple[Stream, ...]
    sent: bool = False
    outcome: Outcome | None = None
    past_deadline: bool = False
    late: int = 0
    crashes: int = 0
    disconnects: int = 0
    redeliveries: int = 0
    refusals: int = 0
    retries: int = 0
    takeovers: int = 0
    unconnected: bool = False
    abandoned: bool = False
    after_abandon: int = 0
    offline: bool = False
    stop_waits: bool = False


def _waits(s: World) -> bool:
    """Whether the requester still waits for the outcome."""
    return s.outcome is None and not s.abandoned


def _with_replier(s: World, i: int, r: Replier) -> World:
    return replace(s, repliers=(*s.repliers[:i], r, *s.repliers[i + 1 :]))


def _with_stream(s: World, i: int, st: Stream) -> World:
    return replace(s, streams=(*s.streams[:i], st, *s.streams[i + 1 :]))


def _send(rules: Rules) -> Callable[[World], World]:
    def apply(s: World) -> World:
        if not s.repliers:
            return replace(s, sent=True, outcome="unroutable" if rules.detects_no_replier else None)
        return replace(s, sent=True, repliers=tuple(replace(r, inbox=(False,)) for r in s.repliers))

    return apply


def _send_unconnected(rules: Rules) -> Callable[[World], World]:
    def apply(s: World) -> World:
        outcome = "unroutable" if rules.detects_no_replier else None
        return replace(s, sent=True, unconnected=True, outcome=outcome)

    return apply


def _queued(r: Replier, *sent: Frame) -> tuple[Frame, ...]:
    """The outbox of ``r`` after it sent the frames. Without a connection they are lost."""
    return r.outbox if r.waiting else (*r.outbox, *sent)


def _sending(r: Replier, *sent: Frame) -> Replier:
    """``r`` after it sent the frames. After a STOP they are counted."""
    after_stop = r.after_stop + len(sent) if r.stopped else r.after_stop
    return replace(r, outbox=_queued(r, *sent), after_stop=after_stop)


def _unread(item: Sent, conn: int) -> Unread:
    return item if isinstance(item, Stop) else Copy(item, conn)


def _copies(r: Replier, conn: int) -> bool:
    """Whether ``r`` has an unread copy of the request that came on ``conn``."""
    here = conn == r.conn and any(not isinstance(item, Stop) for item in r.inbox)
    return here or any(isinstance(item, Copy) and item.conn == conn for item in r.old)


def _closed(r: Replier, *, readable: bool) -> Replier:
    """``r`` after its connection closed. ``readable``: the requester still reads the old one."""
    lost = not readable and any(isinstance(f, End) and not f.busy for f in r.outbox)
    return replace(
        r,
        lost_end=r.lost_end or lost,
        conn=r.conn + 1,
        old=(*r.old, *(_unread(item, r.conn) for item in r.inbox)),
        inbox=(),
        outbox=r.outbox if readable else (),
    )


def _takeover(s: World) -> World:
    """A new requester process has the request. It received nothing and has no connection.

    A takeover after the old process got its outcome needs no action of its own: the repliers are
    in the same state as in a run where the frames that gave the outcome were still in flight.
    """
    repliers = tuple(replace(_closed(r, readable=False), waiting=True) for r in s.repliers)
    return replace(
        s, repliers=repliers, streams=(Stream(),) * len(s.streams), takeovers=s.takeovers + 1
    )


def _with_stops(s: World) -> World:
    """``s`` after the requester sent a STOP to each replier that it still waits for."""
    repliers = tuple(
        r if r.waiting or st.ended else replace(r, inbox=(*r.inbox, Stop(r.conn)))
        for r, st in zip(s.repliers, s.streams, strict=True)
    )
    return replace(s, repliers=repliers)


def _abandon(rules: Rules) -> Callable[[World], World]:
    def apply(s: World) -> World:
        return replace(_with_stops(s) if rules.sends_stop else s, abandoned=True)

    return apply


def _abandon_offline(rules: Rules) -> Callable[[World], World]:
    """The connections are gone when the requester stops waiting: no STOP can be sent."""

    def apply(s: World) -> World:
        repliers = tuple(_closed(r, readable=False) for r in s.repliers)
        return replace(
            s,
            repliers=repliers,
            disconnects=s.disconnects + 1,
            abandoned=True,
            offline=True,
            stop_waits=rules.sends_stop and rules.stops_later,
        )

    return apply


def _stop_later(s: World) -> World:
    """The next connection can be used: the requester sends the STOPs that waited."""
    return replace(_with_stops(s), stop_waits=False)


def _read_stop(rules: Rules, r: Replier) -> Replier:
    """``r`` after it read a STOP. One for an id that is not known, or has ended, is dropped."""
    if not r.remembers or r.phase not in ("taken", "running"):
        return r
    r = replace(r, stopped=True, remembers=not rules.forgets_at_stop)
    return replace(r, phase="stopped") if rules.stop_silences else r


def _connect(rules: Rules, i: int) -> Callable[[World], World]:
    def apply(s: World) -> World:
        copy = (rules.marks_takeover,)
        return _with_replier(s, i, replace(s.repliers[i], waiting=False, inbox=copy))

    return apply


def _redeliver(s: World) -> World:
    repliers = tuple(
        r if st.ended or r.waiting else replace(r, inbox=(*r.inbox, True))
        for r, st in zip(s.repliers, s.streams, strict=True)
    )
    return replace(s, repliers=repliers, redeliveries=s.redeliveries + 1)


def _is_past(r: Replier, conn: int) -> bool:
    return r.all_past or conn in r.past


def _started(rules: Rules, r: Replier, copy: Copy) -> Replier:
    """``r`` after it started the handler for ``copy``."""
    ran = copy if rules.forget == "after_own_deadline" else None
    return replace(r, phase="running", remembers=True, runs=r.runs + 1, taken=ran)


def _receive(rules: Rules, i: int, *, old: bool = False) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = s.repliers[i]
        if old:
            copy, r = r.old[0], replace(r, old=r.old[1:])
        else:
            copy, r = _unread(r.inbox[0], r.conn), replace(r, inbox=r.inbox[1:])
        if isinstance(copy, Stop):
            return _with_replier(s, i, _read_stop(rules, r))
        repeated = rules.dedup and r.remembers
        if _is_past(r, copy.conn) or repeated:
            return _with_replier(s, i, r)
        if r.phase in ("taken", "running"):
            # Only a replier that does not drop repeats gets here: it starts a second handler.
            return _with_replier(s, i, replace(r, runs=r.runs + 1))
        # Without a refusal left, taking and starting in one step reaches the same outcomes.
        if s.refusals < rules.refusals and (rules.refuses_repeats or not copy.marked):
            return _with_replier(s, i, replace(r, phase="taken", remembers=True, taken=copy))
        return _with_replier(s, i, _started(rules, r, copy))

    return apply


def _start(rules: Rules, i: int) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = s.repliers[i]
        return _with_replier(s, i, _started(rules, r, _taken(r)))

    return apply


def _may_replay(rules: Rules, r: Replier, copy: Unread) -> bool:
    """Whether the program can send replies again for ``copy``, and there is something to send."""
    if isinstance(copy, Stop) or (r.stopped and rules.stop_silences):
        return False
    has_sent = r.sent > 0 or r.phase == "ended"
    known = rules.dedup and r.remembers and not _is_past(r, copy.conn)
    return rules.replays and copy.marked and known and has_sent


def _replay(i: int, *, old: bool = False) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = s.repliers[i]
        r = replace(r, old=r.old[1:]) if old else replace(r, inbox=r.inbox[1:])
        again: tuple[Frame, ...] = tuple(Reply(number) for number in range(r.sent))
        if r.phase == "ended":
            again = (*again, End(r.sent))
        return _with_replier(s, i, _sending(r, *again))

    return apply


def _refuse(rules: Rules, i: int) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = s.repliers[i]
        answers = _taken(r).conn == r.conn or rules.refuses_on_closed
        outbox = _queued(r, End(0, busy=True)) if answers else r.outbox
        refused = replace(r, phase="idle", remembers=False, taken=None, outbox=outbox)
        return replace(_with_replier(s, i, refused), refusals=s.refusals + 1)

    return apply


def _resends(rules: Rules) -> bool:
    return rules.redeliver == "to_all" or (rules.redeliver == "to_dedup" and rules.dedup)


def _disconnect(rules: Rules, i: int) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = s.repliers[i]
        again = (
            rules.repeat == "after_reconnect"
            and _resends(rules)
            and _waits(s)
            and not s.streams[i].ended
            and s.redeliveries < rules.redeliveries
        )
        r = _closed(r, readable=rules.reads_old_connection)
        r = replace(r, inbox=(True,) if again else ())
        return replace(
            _with_replier(s, i, r),
            disconnects=s.disconnects + 1,
            redeliveries=s.redeliveries + 1 if again else s.redeliveries,
        )

    return apply


def _retry(s: World) -> World:
    """The requester sends a refused request again, with the time that is left."""
    return replace(
        s,
        outcome=None,
        retries=s.retries + 1,
        repliers=tuple(r if r.waiting else replace(r, inbox=(*r.inbox, False)) for r in s.repliers),
        streams=(Stream(),) * len(s.streams),
    )


def _may_retry(rules: Rules, s: World) -> bool:
    if s.outcome != "busy" or s.past_deadline or s.retries >= 1:
        return False
    return rules.retry == "any_refused" or all(st.refused for st in s.streams)


def _taken(r: Replier) -> Copy:
    if r.taken is None:
        msg = "this replier took no copy"
        raise ValueError(msg)
    return r.taken


def _reply(i: int) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = s.repliers[i]
        return _with_replier(s, i, replace(_sending(r, Reply(r.sent)), sent=r.sent + 1))

    return apply


def _end(i: int) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = s.repliers[i]
        ended = replace(_sending(r, End(r.sent)), phase="ended")
        return _with_replier(s, i, replace(ended, lost_end=r.lost_end or r.waiting))

    return apply


def _took(rules: Rules, s: World, i: int, head: Frame) -> World:
    """``s`` after the requester took ``head`` from replier ``i``."""
    st = s.streams[i]
    if s.outcome is not None:
        counts_late = isinstance(head, Reply) and not rules.drops_late_replies
        return replace(s, late=s.late + 1) if counts_late else s
    if isinstance(head, End):
        if rules.checks_reply_count and not head.busy and head.count != st.received:
            return s
        s = _with_stream(s, i, replace(st, ended=True, refused=head.busy))
        if not all(x.ended for x in s.streams):
            return s
        refused = any(x.refused for x in s.streams)
        return replace(s, outcome="busy" if refused else "completed")
    if rules.takes_next_only and head.number != st.received:
        return s
    return _with_stream(s, i, replace(st, received=st.received + 1))


def _deliver(rules: Rules, i: int) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = s.repliers[i]
        head = r.outbox[0]
        s = _with_replier(s, i, replace(r, outbox=r.outbox[1:]))
        if s.abandoned and rules.abandon_drops:
            return s  # rule 15: no outcome and no more replies
        return _took(rules, replace(s, after_abandon=s.after_abandon + s.abandoned), i, head)

    return apply


def _may_forget(rules: Rules, r: Replier) -> bool:
    if not r.remembers or rules.forget == "any_time":
        return r.remembers
    if r.phase in ("taken", "running", "hung"):
        return False
    if rules.forget == "when_not_running":
        return True
    if rules.forget == "after_own_deadline":
        return r.taken is not None and _is_past(r, r.taken.conn)
    return rules.deadline


def _forget(rules: Rules, i: int) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = replace(s.repliers[i], remembers=False)
        if rules.forget == "after_every_deadline":
            r = replace(r, all_past=True, inbox=(), old=())
        return _with_replier(s, i, r)

    return apply


def _may_expire(rules: Rules, r: Replier, conn: int) -> bool:
    """Whether the deadline of ``conn`` can pass now and change what the replier does."""
    if not rules.deadline or _is_past(r, conn):
        return False
    unread = _copies(r, conn)
    ran = r.remembers and r.taken is not None and r.taken.conn == conn
    return unread or (rules.forget == "after_own_deadline" and ran)


def _expire(rules: Rules, i: int, conn: int) -> Callable[[World], World]:
    def apply(s: World) -> World:
        r = s.repliers[i]
        # The deadline is for the copies. A STOP is read at any time.
        r = replace(
            r,
            inbox=tuple(x for x in r.inbox if isinstance(x, Stop)) if conn == r.conn else r.inbox,
            old=tuple(c for c in r.old if isinstance(c, Stop) or c.conn != conn),
        )
        if rules.forget == "after_own_deadline":
            r = replace(r, past=r.past | {conn})
        return _with_replier(s, i, r)

    return apply


def _replier_actions(rules: Rules, i: int) -> list[Action[World]]:
    def at(s: World) -> Replier:
        return s.repliers[i]

    actions: list[Action[World]] = [
        Action(
            f"R{i}_receive",
            lambda s: bool(at(s).inbox) and at(s).phase not in ("hung", "crashed"),
            _receive(rules, i),
            fair="weak",
        ),
        Action(
            f"R{i}_receive_old",
            lambda s: bool(at(s).old) and at(s).phase not in ("hung", "crashed"),
            _receive(rules, i, old=True),
        ),
        # The program sends its replies again instead of doing nothing with the copy.
        Action(
            f"R{i}_replay",
            lambda s: (
                bool(at(s).inbox)
                and at(s).phase not in ("hung", "crashed")
                and _may_replay(rules, at(s), _unread(at(s).inbox[0], at(s).conn))
            ),
            _replay(i),
        ),
        Action(
            f"R{i}_replay_old",
            lambda s: (
                bool(at(s).old)
                and at(s).phase not in ("hung", "crashed")
                and _may_replay(rules, at(s), at(s).old[0])
            ),
            _replay(i, old=True),
        ),
        Action(f"R{i}_start", lambda s: at(s).phase == "taken", _start(rules, i), fair="weak"),
        # The store of ids is full, or the deadline is longer than the replier accepts.
        Action(
            f"R{i}_refuse",
            lambda s: (
                s.refusals < rules.refusals
                and at(s).phase == "taken"
                and (rules.refuses_repeats or not _taken(at(s)).marked)
            ),
            _refuse(rules, i),
        ),
        Action(
            f"R{i}_reply",
            lambda s: at(s).phase == "running" and at(s).sent < rules.max_replies,
            _reply(i),
        ),
        Action(f"R{i}_end", lambda s: at(s).phase == "running", _end(i), fair="weak"),
        Action(f"R{i}_deliver", lambda s: bool(at(s).outbox), _deliver(rules, i), fair="weak"),
        Action(f"R{i}_forget", lambda s: _may_forget(rules, at(s)), _forget(rules, i)),
        Action(
            f"R{i}_crash",
            lambda s: s.crashes < rules.crashes and at(s).phase != "crashed",
            lambda s: replace(
                _with_replier(s, i, replace(at(s), phase="crashed")), crashes=s.crashes + 1
            ),
        ),
        # The connection drops and comes back: every frame in flight on it is lost.
        Action(
            f"R{i}_disconnect",
            lambda s: (
                s.disconnects < rules.disconnects
                and s.sent
                and not at(s).waiting
                and (_waits(s) or bool(at(s).inbox) or bool(at(s).outbox))
            ),
            _disconnect(rules, i),
        ),
    ]
    actions.extend(
        Action(
            f"R{i}_expire{conn}",
            lambda s, conn=conn: _may_expire(rules, at(s), conn),
            _expire(rules, i, conn),
        )
        for conn in range(rules.disconnects + rules.takeovers + 1)
    )
    if rules.takeovers:
        # The new process gets its connection to this replier and sends its copy.
        actions.append(
            Action(
                f"R{i}_connect",
                lambda s: at(s).waiting and _waits(s),
                _connect(rules, i),
            )
        )
        if not rules.takeover_waits:
            actions.append(
                Action(
                    f"R{i}_no_connection",
                    lambda s: at(s).waiting and _waits(s),
                    lambda s: replace(s, outcome="unroutable", unconnected=True),
                )
            )
    if rules.may_hang:
        # A handler that never ends. A dead state, because a run with an enabled action goes on.
        actions.append(
            Action(
                f"R{i}_hang",
                lambda s: at(s).phase == "running",
                lambda s: _with_replier(s, i, replace(at(s), phase="hung")),
            )
        )
    return actions


def _runs_at_most_once(s: World) -> bool:
    return all(r.runs <= 1 for r in s.repliers)


def _completed_has_every_reply(s: World) -> bool:
    if s.outcome != "completed":
        return True
    pairs = zip(s.repliers, s.streams, strict=True)
    return all(st.ended and st.received == r.sent for r, st in pairs)


def _refused_did_not_run(s: World) -> bool:
    if s.outcome != "busy":
        return True
    pairs = zip(s.repliers, s.streams, strict=True)
    return all(r.runs == 0 for r, st in pairs if st.refused)


def _no_reply_twice(s: World) -> bool:
    return all(st.received <= r.sent for r, st in zip(s.repliers, s.streams, strict=True))


def _no_reply_after_the_end(s: World) -> bool:
    return s.late == 0


def _unroutable_iff_no_replier(s: World) -> bool:
    """``unroutable`` is the outcome of a requester without a replier, and its only outcome.

    Without a replier: the model has none, or the requester had no connection and did not wait.
    """
    if s.outcome is None:
        return True
    return (s.outcome == "unroutable") == (not s.repliers or s.unconnected)


def _unroutable_did_not_run(s: World) -> bool:
    """Checked in every state after the outcome too: no replier runs the request later."""
    return s.outcome != "unroutable" or all(r.runs == 0 for r in s.repliers)


def _abandoned_gets_nothing(s: World) -> bool:
    """Rule 15: a requester that stopped waiting gets no outcome and takes no frame."""
    return not s.abandoned or (s.outcome is None and s.after_abandon == 0)


def _no_frame_after_stop(s: World) -> bool:
    """Rule 18: a replier that read a STOP sends no reply and no end for the id."""
    return all(r.after_stop == 0 for r in s.repliers)


def _stopped_has_no_waiter(s: World) -> bool:
    """Rule 17: a handler is stopped only when the requester that lives now stopped waiting."""
    return s.abandoned or not any(r.stopped for r in s.repliers)


def request_model(rules: Rules | None = None) -> Model[World]:
    """One request under ``rules``. ``Rules()`` is the design in ``docs/operations.md``."""
    rules = rules or Rules()
    actions: list[Action[World]] = [
        Action("send", lambda s: not s.sent, _send(rules), fair="weak"),
    ]
    if rules.repeat == "any_time" and _resends(rules):
        actions.append(
            Action(
                "redeliver",
                lambda s: s.sent and _waits(s) and s.redeliveries < rules.redeliveries,
                _redeliver,
            )
        )
    if rules.may_start_unconnected:
        actions.append(
            Action(
                "send_unconnected",
                lambda s: not s.sent and bool(s.repliers),
                _send_unconnected(rules),
            )
        )
    if rules.takeovers and _resends(rules):
        actions.append(
            Action(
                "takeover",
                lambda s: s.sent and _waits(s) and s.takeovers < rules.takeovers,
                lambda s: _takeover(_with_stops(s) if rules.stops_at_takeover else s),
            )
        )
    if rules.abandons:
        # After it the requester sends nothing for this id: no copy, no retry and no takeover.
        actions.append(Action("abandon", lambda s: s.sent and _waits(s), _abandon(rules)))
        actions.append(
            Action(
                "abandon_offline",
                lambda s: s.sent and _waits(s) and s.disconnects < rules.disconnects,
                _abandon_offline(rules),
            )
        )
        actions.append(Action("stop_later", lambda s: s.stop_waits, _stop_later))
    if rules.retry != "never":
        actions.append(Action("retry", lambda s: _may_retry(rules, s), _retry))
    if rules.deadline:
        actions.append(
            Action(
                "deadline",
                lambda s: s.sent and not s.past_deadline,
                lambda s: replace(
                    s,
                    past_deadline=True,
                    stop_waits=False,
                    outcome=s.outcome or (None if s.abandoned else "expired"),
                ),
                fair="weak",
            )
        )
    takeovers = rules.takeovers if _resends(rules) else 0
    for i in range(rules.repliers):
        actions += _replier_actions(replace(rules, takeovers=takeovers), i)
    return Model(
        init=World(
            repliers=(Replier(),) * rules.repliers,
            streams=(Stream(),) * rules.repliers,
        ),
        actions=actions,
        invariants={
            "runs-at-most-once": _runs_at_most_once,
            "completed-has-every-reply": _completed_has_every_reply,
            "refused-did-not-run": _refused_did_not_run,
            "no-reply-twice": _no_reply_twice,
            "no-reply-after-the-end": _no_reply_after_the_end,
            "unroutable-iff-no-replier": _unroutable_iff_no_replier,
            "unroutable-did-not-run": _unroutable_did_not_run,
            "abandoned-gets-nothing": _abandoned_gets_nothing,
            "no-frame-after-stop": _no_frame_after_stop,
            "stopped-has-no-waiter": _stopped_has_no_waiter,
        },
        terminal=lambda s: not _waits(s),
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check the invariants in every reachable state."""
    return check(request_model(rules))


def check_ends(rules: Rules | None = None) -> LivenessResult[World]:
    """Check that every sent request gets an outcome, the first time and after a retry.

    A requester that stopped waiting (rule 15) gets none, and counts as done.
    """
    return check_liveness(
        request_model(rules),
        goal=lambda s: not _waits(s),
        goal_name="the request has an outcome",
        leadsto_from=lambda s: s.sent and _waits(s),
    )


def main() -> int:
    print("=== the design, one replier ===")
    print(check_safety())
    print(check_ends())

    print("\n=== no replier ===")
    print(check_safety(Rules(repliers=0)))

    print("\n=== no deadline: a hung handler ===")
    print(check_ends(Rules(deadline=False, crashes=0, disconnects=0)))

    print("\n=== a replier that forgets the id when its handler is done ===")
    print(check_safety(Rules(forget="when_not_running")))

    print("\n=== a second process takes the request over ===")
    print(check_safety(Rules(takeovers=1)))
    print(check_ends(Rules(takeovers=1)))

    print("\n=== a takeover copy that is not marked as sent again ===")
    print(check_safety(Rules(takeovers=1, marks_takeover=False)))

    print("\n=== a takeover that does not wait for a connection ===")
    print(check_safety(Rules(takeovers=1, takeover_waits=False)))

    print("\n=== a requester that stops waiting and sends a STOP ===")
    print(check_safety(Rules(abandons=True)))
    print(check_ends(Rules(abandons=True)))

    print("\n=== a replier that forgets the id when it reads a STOP ===")
    print(check_safety(Rules(abandons=True, forgets_at_stop=True)))

    print("\n=== a process that sends a STOP when another one takes over ===")
    print(check_safety(Rules(takeovers=1, stops_at_takeover=True)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
