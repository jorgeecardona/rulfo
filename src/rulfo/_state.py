"""``PeerState`` and ``LatestState``, without I/O and without a clock, on the C core."""

from __future__ import annotations

import heapq
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from rulfo._body import Body, BodyChanged
from rulfo._core import ffi, lib
from rulfo._store import Store, Values, key_size
from rulfo._types import (
    BodyAcked,
    CallError,
    Closed,
    Config,
    Ended,
    Event,
    Failed,
    Outcome,
    PieceReceived,
    Ready,
    ReplyReceived,
    RequestReceived,
    RulfoError,
    StopReceived,
    Value,
    ValueReceived,
    WatchClosed,
    WatchEnded,
    WatchReceived,
    WatchState,
)

_CData = Any  # what cffi returns has no type
_TICK = 0.001  # seconds: the core counts in milliseconds
_ID_SIZE = 16
_NEVER = 2**64 - 1
_MAX_VALUE = lib.RF_DGRAM_MAX_LENGTH  # the largest value of one datagram
_REFRESH = 1000  # ms: how often a watcher sends its WATCH (rule N8)
_RESEND_FIRST = 50  # ms: rule N7, then doubling
_RESEND_MAX = 1000  # ms
_RESENDS = 8
_WINDOW = lib.RF_WINDOW  # the most bytes of a body that wait for the handler: room for a stream
_STATUS: dict[int, str] = dict(ffi.typeof("rf_status").elements)
_BAD_VALUES = {lib.RF_ERR_KEY, lib.RF_ERR_KEY_LENGTH, lib.RF_ERR_LENGTH}
_OUTCOMES = {
    lib.RF_COMPLETED: Outcome.COMPLETED,
    lib.RF_BUSY: Outcome.BUSY,
    lib.RF_EXPIRED: Outcome.EXPIRED,
    lib.RF_UNROUTABLE: Outcome.UNROUTABLE,
}


@dataclass(slots=True)
class _Writer:
    """The bytes of a body of unknown length that the other side did not take yet."""

    data: bytearray = field(default_factory=bytearray)
    base: int = 0  # where ``data`` starts in the body
    sent: int = 0  # bytes given to the core as DATA
    ended: bool = False  # the program ended the body
    end_sent: bool = False
    started: bool = False  # an ACK or a reply arrived: the handler runs

    @property
    def produced(self) -> int:
        return self.base + len(self.data)


@dataclass(frozen=True, slots=True)
class _Open:
    """A request of this side without an outcome, kept to send it again."""

    key: bytes
    body: bytes | Body | _Writer
    deadline: int


@dataclass(slots=True)
class Room:
    """Memory for bodies in chunks, shared by every ``PeerState`` that uses it.

    ``limit`` is ``Config.body_bytes``. ``Server`` makes one for all its clients.
    """

    limit: int
    used: int = 0

    def take(self, size: int) -> bool:
        """Takes ``size`` bytes if they fit."""
        if self.used + size > self.limit:
            return False
        self.used += size
        return True

    def give_back(self, size: int) -> None:
        """Gives back what ``take`` took."""
        self.used -= size


@dataclass(slots=True)
class _Held:
    """A body in chunks that this side takes as the replier, until the last byte arrives."""

    key: str
    deadline: int
    repeat: bool
    total: int
    room: Room
    data: bytearray = field(default_factory=bytearray)


@dataclass(slots=True)
class _Incoming:
    """A streamed body that this side reads: the pieces that the handler did not take yet."""

    owner: PeerState
    pieces: deque[bytes] = field(default_factory=deque[bytes])
    have: int = 0  # bytes that arrived
    taken: int = 0  # bytes that the handler took
    last: bool = False  # the end arrived
    failed: bool = False  # the connection ended, or the requester stopped


@dataclass(slots=True)
class _Taken:
    """A request this side took. ``replies`` is None when they cannot be sent again."""

    deadline: int
    replies: list[tuple[int, bytes]] | None
    size: int = 0
    stopped: bool = False  # a STOP was read: the core keeps the id also after a refusal
    room: Room | None = None  # where the body in chunks of this request is counted
    reserved: int = 0


@dataclass(eq=False)
class Ids:
    """The ids a replier keeps, with the stored replies: of one ``PeerState``, or of several.

    ``core`` is the store of the C core that they share. None: each ``PeerState`` has its ids
    inside its own memory, and this object is its alone.
    """

    core: _CData = None
    memory: _CData = None  # what ``core`` points into
    taken: dict[bytes, _Taken] = field(default_factory=dict[bytes, _Taken])
    # The bodies in chunks that arrive, with the bytes they have.
    held: dict[bytes, _Held] = field(default_factory=dict[bytes, _Held])
    streams: dict[bytes, _Incoming] = field(default_factory=dict[bytes, _Incoming])
    stored: int = 0  # bytes counted for replies kept to be sent again
    # A heap of (deadline, id) with stored replies.
    free_at: list[tuple[int, bytes]] = field(default_factory=list[tuple[int, bytes]])
    # The PeerState that got the newest copy of each id: it sends the rest of the answer.
    newest: dict[bytes, PeerState] = field(default_factory=dict[bytes, "PeerState"])

    @classmethod
    def shared(cls, config: Config) -> Ids:
        """A store for the ``PeerState`` objects of one party, with ``config.max_ids`` ids."""
        settings = _config(config, holds=False)
        size = lib.rf_ids_size(settings)
        if size == 0:
            msg = f"a setting is out of range: {config}"
            raise ValueError(msg)
        memory = _allocate(size)
        made = ffi.new("rf_ids **")
        status = lib.rf_ids_init(memory, size, settings, made)
        if status != lib.RF_OK:
            raise _fail(status)
        return cls(made[0], memory)


def _allocate(size: int) -> _CData:
    memory = lib.malloc(size)
    if memory == ffi.NULL:
        raise MemoryError
    return ffi.gc(memory, lib.free, size)


def _fail(status: int) -> Exception:
    name = _STATUS[status]
    return ValueError(name) if status in _BAD_VALUES else CallError(name)


def _id(request_id: bytes) -> _CData:
    if len(request_id) != _ID_SIZE:
        msg = f"an id is {_ID_SIZE} bytes, not {len(request_id)}"
        raise ValueError(msg)
    return ffi.new("rf_id *", {"bytes": request_id})


def _copy(body: bytes) -> bytes:
    """``body`` as bytes that nothing else can change. An int or a str raises ``TypeError``."""
    return body if type(body) is bytes else bytes(memoryview(body))


def _bytes(data: _CData) -> bytes:
    """A copy of an ``rf_bytes``."""
    return bytes(ffi.buffer(data.ptr, data.len)) if data.len else b""


def _config(config: Config, *, holds: bool) -> _CData:
    """The settings of the core. ``holds``: this side has a store, so it keeps watches."""
    made = ffi.new("rf_config *")
    lib.rf_config_default(made)
    if config.ping < 0 or 0 < config.ping < _TICK:
        msg = "ping is 0 (no link check) or at least 0.001 seconds"
        raise ValueError(msg)
    if config.ping > 0 and config.silence < _TICK:
        msg = "silence is at least 0.001 seconds when ping is set"
        raise ValueError(msg)
    if config.stream_queue < 1 or not config.stream_stall > 0:
        msg = "stream_queue is 1 or more and stream_stall is above 0"
        raise ValueError(msg)
    if min(config.replay_bytes, config.replay_bytes_per_request) < 0:
        msg = "a replay limit cannot be negative"
        raise ValueError(msg)
    if config.max_value < 0:
        msg = "max_value cannot be negative"
        raise ValueError(msg)
    if min(config.max_bodies, config.body_bytes) < 0 or config.max_body < 1:
        msg = "max_bodies and body_bytes are 0 or more, and max_body is 1 or more"
        raise ValueError(msg)
    if not 1 <= config.chunk <= lib.RF_CHUNK_MAX:
        msg = f"chunk is 1 to {lib.RF_CHUNK_MAX}"
        raise ValueError(msg)
    try:
        made.max_length = config.max_length
        made.handshake_ms = round(config.handshake * 1000)
        made.keep_ms = round(config.keep * 1000)
        made.max_requests = config.max_requests
        made.max_ids = config.max_ids
        made.max_deadline_ms = round(config.max_deadline * 1000)
        made.ping_ms = round(config.ping * 1000)
        made.silent_ms = round(config.silence * 1000)
        made.max_watches = config.max_watches
        # Without a store this side cannot answer a WATCH: its preface has no values bit.
        made.max_watched = config.max_watched if holds else 0
        made.max_bodies = config.max_bodies
    except OverflowError as error:
        msg = f"a setting is out of range: {config}"
        raise ValueError(msg) from error
    return made


class PeerState:
    """The state for one remote party: its open requests, the ids it sent and the bytes to send.

    It does no I/O and reads no clock. Every ``now`` and deadline is in milliseconds on one clock
    that never goes back, does not jump and counts the time the machine is suspended.

    For each connection call ``connected``, send what ``data_to_send`` returns after every call,
    pass what arrives to ``receive``, call ``poll`` at ``next_time``, and call ``disconnected``
    when the connection ends or after a ``Closed`` event. Keep the object for the next one: one
    ``PeerState`` stands for one remote party, and a second one for the same party would run a
    repeated request again.

    It sends open requests again after a reconnect, and sends stored replies again when the other
    side asks, without events.

    ``latest`` (see the operations page). As a watcher: ``watch``, ``unwatch`` and
    ``watch_state``. An open watch is sent again on each new connection, without an event. As a
    holder, with a ``store``: the object keeps the watches of the other side and a mark for each
    one that is due. Call ``send_due`` while ``due`` is not 0 and the transport has room. Without
    a ``store`` the preface has no values bit, and a WATCH of the other side is a protocol error.

    Args:
        config: The settings.
        store: The values this side holds for the other party. Many ``PeerState`` can share one.
        ids: Used by ``Server``: the ids that the ``PeerState`` objects of one party share.
        room: Used by ``Server``: the memory for bodies in chunks that its ``PeerState`` objects
            share. Without it the object has ``Config.body_bytes`` for itself.
        on_due: Called each time a watch is marked as due: inside ``Store.put`` and
            ``Store.remove``, and inside ``receive`` for a WATCH. It must not raise.

    Raises:
        ValueError: A setting out of range, or a ``store`` whose ``max_value`` is above
            ``Config.max_length``.
    """

    def __init__(
        self,
        config: Config | None = None,
        *,
        store: Store | None = None,
        on_due: Callable[[], None] | None = None,
        ids: Ids | None = None,
        room: Room | None = None,
        _values: Values | None = None,  # Server sets it, in place of ``store``: a NameView
    ) -> None:
        self.config = config or Config()
        values = store if _values is None else _values
        if values is not None and values.max_value > self.config.max_length:
            msg = f"max_value of the store ({values.max_value}) is above max_length"
            raise ValueError(msg)
        settings = _config(self.config, holds=values is not None)
        if ids is not None:
            settings.max_ids = 0  # they are in the shared store
        size = lib.rf_peer_size(settings)
        if size == 0:
            msg = f"a setting is out of range: {self.config}"
            raise ValueError(msg)
        self._memory = _allocate(size)
        made = ffi.new("rf_peer **")
        if ids is None:
            status = lib.rf_peer_init(self._memory, size, settings, made)
        else:
            status = lib.rf_peer_init_shared(self._memory, size, settings, ids.core, made)
        self._ids = ids or Ids()
        self._room = room or Room(self.config.body_bytes)
        self._sendable: dict[bytes, None] = {}  # open requests with a body that may send a chunk
        self._failed: list[tuple[bytes, RulfoError]] = []  # bodies that cannot be read
        self._cut: list[tuple[bytes, bool | None]] = []  # streamed bodies that a cut failed
        self._offset = ffi.new("uint64_t *")
        self._length = ffi.new("size_t *")
        self._answering = 0  # ids of which this state got the newest copy
        if status != lib.RF_OK:
            raise _fail(status)
        self._peer = made[0]
        self._header = ffi.new("uint8_t[]", lib.RF_HEADER_SIZE)
        self._event = ffi.new("rf_event *")
        self._used = ffi.new("size_t *")  # scratch memory of the core calls, made once
        self._chunk = ffi.new("uint8_t[]", 256)
        self._in = bytearray()
        self._out = bytearray()
        self._ready = False
        self._open: dict[bytes, _Open] = {}
        self._values = values
        self._on_due = on_due
        self._watches: dict[bytes, WatchState] = {}  # the open watches of this side
        # What this side keeps for the other party, for one connection: the key of each watch,
        # the watches of each key, and the marks in the order they were made.
        self._watched: dict[bytes, str] = {}
        self._by_key: dict[str, dict[bytes, None]] = {}
        self._due: dict[bytes, None] = {}

    @property
    def ready(self) -> bool:
        """Whether the connection can carry a request."""
        return self._ready

    @property
    def checked(self) -> bool:
        """Whether this connection is checked for silence: both sides have the link check on."""
        theirs = lib.rf_capabilities(self._peer)  # 0 before their preface and without one
        return self.config.ping > 0 and bool(theirs & lib.RF_CAP_LINK_CHECK)

    @property
    def holds_values(self) -> bool:
        """Whether the other side answers a WATCH: its preface has the values bit.

        False without a connection and before the other side's first bytes arrived.
        """
        return bool(lib.rf_capabilities(self._peer) & lib.RF_CAP_VALUES)

    @property
    def accepts_stop(self) -> bool:
        """Whether the other side takes a STOP: its preface has the stop bit.

        False without a connection, before the other side's first bytes arrived, and with
        rulfo 0.1.26 or earlier on the other side.
        """
        return bool(lib.rf_capabilities(self._peer) & lib.RF_CAP_STOP)

    @property
    def takes_chunks(self) -> bool:
        """Whether the other side takes bodies in chunks: its preface has the chunks bit.

        False without a connection, before the other side's first bytes arrived, and when the
        other side has ``Config.max_bodies`` 0.
        """
        return bool(lib.rf_capabilities(self._peer) & lib.RF_CAP_CHUNKS)

    @property
    def takes_streams(self) -> bool:
        """Whether the other side takes bodies of unknown length: its preface has the streams bit."""
        return bool(lib.rf_capabilities(self._peer) & lib.RF_CAP_STREAMS)

    @property
    def sends_chunks(self) -> bool:
        """Whether a call of ``send_chunk`` may queue a chunk now."""
        return any(self._has_work(request_id) for request_id in self._sendable)

    @property
    def held_bytes(self) -> int:
        """Bytes counted for the bodies in chunks that arrive or wait for their handler."""
        return self._room.used

    @property
    def open_requests(self) -> int:
        """Requests of this side without an outcome."""
        return len(self._open)

    @property
    def idle(self) -> bool:
        """No open request, kept id, open watch or STOP that waits for a connection.

        Dropping an idle object loses nothing.
        """
        held = self._open or self._answering or self._watches or self._ids.held or self._ids.streams
        return not held and not lib.rf_stops_waiting(self._peer)

    @property
    def open_watches(self) -> int:
        """Watches of this side that are open."""
        return len(self._watches)

    @property
    def watched(self) -> int:
        """Watches of the other side that this side keeps, on this connection."""
        return len(self._watched)

    @property
    def due(self) -> int:
        """Kept watches that are marked as due: ``send_due`` has something to do."""
        return len(self._due)

    @property
    def unsent(self) -> int:
        """Bytes that ``data_to_send`` would return."""
        return len(self._out)

    @property
    def open_bytes(self) -> int:
        """Bytes of the keys and bodies kept to send open requests again, with their headers."""
        return sum(
            lib.RF_HEADER_SIZE
            + len(kept.key)
            + (lib.RF_OFFER_SIZE if isinstance(kept.body, Body | _Writer) else len(kept.body))
            for kept in self._open.values()
        )

    @property
    def stored_bytes(self) -> int:
        """Memory counted for replies kept to be sent again."""
        return self._ids.stored

    def connected(self, now: int) -> None:
        """Starts a connection. Bytes of an earlier one are dropped."""
        self._reset()
        lib.rf_connected(self._peer, now)
        self._flush()

    def disconnected(self) -> None:
        """Ends the connection. Requests, ids, stored replies and the watches of this side stay.

        The values of those watches are marked as not live. The watches of the other side are
        forgotten.
        """
        lib.rf_disconnected(self._peer)
        self._reset()
        self._cut_streams()

    def receive(self, data: bytes, now: int) -> list[Event]:
        """Reads bytes from the other side, cut anywhere, and returns what happened."""
        if not data:
            return self.poll(now)  # the core counts bytes passed to it again as heard
        events: list[Event] = []
        self._in += data
        buffer = ffi.from_buffer("uint8_t[]", self._in)
        used = self._used
        offset = 0
        try:
            while True:
                length = len(self._in) - offset
                status = lib.rf_input(self._peer, buffer + offset, length, now, used, self._event)
                offset += used[0]
                self._handle(now, events)
                self._flush()
                if status not in (lib.RF_OK, lib.RF_WOULD_BLOCK):
                    break
        finally:
            ffi.release(buffer)
            del self._in[:offset]
        if status != lib.RF_NEED_MORE:
            self._in.clear()  # a protocol error, or no connection: nothing more is read
        events += self.poll(now)
        return events

    def poll(self, now: int) -> list[Event]:
        """Returns what is due at ``now``: expired requests and a handshake that took too long."""
        events: list[Event] = []
        while True:
            lib.rf_poll(self._peer, now, self._event)
            if self._event.kind == lib.RF_EV_NONE:
                break
            self._handle(now, events)
            self._flush()
        self._flush()  # a call that gives no event can still queue a PING
        # Past the deadline the requester drops every reply: the stored ones have no use.
        while self._ids.free_at and self._ids.free_at[0][0] <= now:
            _, request_id = heapq.heappop(self._ids.free_at)
            taken = self._ids.taken.get(request_id)
            if taken is not None and taken.deadline <= now:
                self._unstore(taken)
        return events

    def next_time(self) -> int | None:
        """When to call ``poll`` next. A time that has passed means now. None: nothing is due."""
        core = lib.rf_next_time(self._peer)
        while self._ids.free_at:
            deadline, request_id = self._ids.free_at[0]
            taken = self._ids.taken.get(request_id)
            if taken is not None and taken.replies is not None and taken.deadline == deadline:
                return min(core, deadline)
            heapq.heappop(self._ids.free_at)
        return None if core == _NEVER else core

    def data_to_send(self) -> bytes:
        """All bytes that wait, in the order they go on the wire."""
        data = bytes(self._out)
        self._out.clear()
        return data

    def request(  # noqa: PLR0913
        self,
        request_id: bytes,
        key: str,
        body: bytes | Body,
        deadline: int,
        now: int,
        *,
        sent_before: bool = False,
    ) -> None:
        """Sends a request. Its outcome comes later as ``Ended``, once.

        Args:
            request_id: 16 bytes that no other request uses.
            key: Which handler runs it. Not empty.
            body: The bytes for the handler. A ``Body`` goes in chunks: call ``send_chunk`` while
                ``sends_chunks`` is true. The call needs ``Config.max_bodies`` above 0, and the
                other side takes chunks (``takes_chunks``) once its preface arrived. Without a
                connection the call raises, as for any request.
            deadline: When the request expires.
            now: The time of this call.
            sent_before: An earlier copy of this id was sent, for example by another process,
                and no end arrived.

        Raises:
            ValueError: A key or a length that the wire format refuses.
            CallError: The connection cannot be used, the deadline has passed, too many requests
                are open, the id is open, or a ``Body`` cannot be sent to this other side.
        """
        if request_id in self._open:
            raise CallError(_STATUS[lib.RF_ERR_STATE])
        if isinstance(body, Body):
            self._check_chunks()
        kept = _Open(key.encode(), body if isinstance(body, Body) else _copy(body), deadline)
        status = self._send_request(request_id, kept, now, repeat=sent_before)
        if status != lib.RF_OK:
            raise _fail(status)
        self._open[request_id] = kept

    def abandon(self, request_id: bytes, *, stop: bool = False) -> None:
        """Stops waiting for a request: no event is given for it.

        Does nothing when the request is not open. Do not use the id again.

        Args:
            request_id: The id of the open request.
            stop: Whether to tell the other side, which then cancels the handler (rule 17).
                Pass true only when no other process sends this id, now or later: a process
                that hands a request over to another one passes false. The STOP is sent on the
                connection that can be used now, or else by ``poll`` on a later one before the
                deadline. It is sent only to a side that accepts it. Otherwise, and with false,
                nothing is sent and the request may run to its end.
        """
        ident = _id(request_id)
        if stop:
            status = self._write(lambda header: lib.rf_stop(self._peer, ident[0], header))
            if status not in (lib.RF_OK, lib.RF_OFFLINE, lib.RF_ERR_UNKNOWN_ID):
                raise _fail(status)
        else:
            lib.rf_abandon(self._peer, ident[0])
        self._open.pop(request_id, None)
        self._sendable.pop(request_id, None)

    def reply(self, request_id: bytes, body: bytes, *, error: bool = False) -> None:
        """Sends one reply to a received request, or only stores it when there is no connection.

        After ``StopReceived`` for the id it does nothing: nobody waits for the reply.

        Raises:
            ValueError: A body longer than the wire format or ``max_length`` allows.
            CallError: The id is not known, or the request has ended.
        """
        ident = _id(request_id)
        kept = _copy(body)
        flags = lib.RF_REPLY_ERROR if error else 0
        status = self._write(
            lambda header: lib.rf_reply(self._peer, ident[0], len(kept), flags, header), kept
        )
        if status == lib.RF_DROPPED:
            return
        if status not in (lib.RF_OK, lib.RF_OFFLINE):
            raise _fail(status)
        self._store(request_id, flags, kept)

    def end(self, request_id: bytes) -> None:
        """Ends a received request: the requester gets ``completed``.

        After ``StopReceived`` for the id the end is not sent. The request is over all the same.

        Raises:
            CallError: The id is not known, or the request has ended.
        """
        ident = _id(request_id)
        status = self._write(lambda header: lib.rf_end(self._peer, ident[0], header))
        if status not in (lib.RF_OK, lib.RF_OFFLINE, lib.RF_DROPPED):
            raise _fail(status)
        self._free_room(request_id)

    def give_up(self, request_id: bytes) -> None:
        """Closes a received request that did not finish. Nothing is sent, now or on a repeat.

        The requester gets ``expired``: the request may have run in part.

        Raises:
            CallError: The id is not known, or the request has ended.
        """
        self._flush()
        status = lib.rf_end(self._peer, _id(request_id)[0], self._header)
        if status not in (lib.RF_OK, lib.RF_OFFLINE, lib.RF_DROPPED):
            raise _fail(status)
        taken = self._ids.taken.get(request_id)
        if taken is not None:
            self._unstore(taken)
        self._free_room(request_id)

    def refuse(self, request_id: bytes, *, no_handler: bool = False) -> None:
        """Refuses a received request before its first reply, instead of running it.

        The refusal is not sent for a request that was sent again, or whose connection ended.
        After ``StopReceived`` it is not sent either, and the id stays kept.

        Raises:
            CallError: The id is not known, or a reply or the end was sent.
        """
        ident = _id(request_id)
        flag = lib.RF_END_NO_HANDLER if no_handler else lib.RF_END_BUSY
        status = self._write(lambda header: lib.rf_refuse(self._peer, ident[0], flag, header))
        if status not in (lib.RF_OK, lib.RF_DROPPED):
            raise _fail(status)
        taken = self._ids.taken.get(request_id)
        self._free_room(request_id)
        if taken is not None and taken.stopped:
            self._unstore(taken)
        else:
            self._drop_taken(request_id)

    def watch(self, watch_id: bytes, key: str) -> None:
        """Starts a watch of ``key``. Its values come later as ``ValueReceived``.

        Without a connection, and with another side that holds no values, the watch is
        recorded and nothing is sent: it is sent on a connection to a side that holds values.

        Args:
            watch_id: 16 bytes that no other watch uses or used. Take a new id for each watch,
                also for a key that was watched before (rule 3).
            key: 1 to 65 535 bytes of UTF-8.

        Raises:
            ValueError: A key that the wire format refuses.
            CallError: The id is open, or ``Config.max_watches`` watches are open.
        """
        if watch_id in self._watches:
            raise CallError(_STATUS[lib.RF_ERR_STATE])
        status = self._send_watch(watch_id, key.encode())
        if status not in (lib.RF_OK, lib.RF_OFFLINE):
            raise _fail(status)
        self._watches[watch_id] = WatchState(key, None, live=False)

    def unwatch(self, watch_id: bytes) -> None:
        """Ends a watch of this side. No ``ValueReceived`` is given for it after this call.

        The other side is told only when it got the watch on this connection (rule 14). Does
        nothing when the watch is not open. Do not use the id again.
        """
        ident = _id(watch_id)
        status = self._write(lambda header: lib.rf_unwatch(self._peer, ident[0], header))
        if status not in (lib.RF_OK, lib.RF_OFFLINE, lib.RF_ERR_UNKNOWN_ID):
            raise _fail(status)
        self._watches.pop(watch_id, None)

    def watch_state(self, watch_id: bytes) -> WatchState | None:
        """The key, the newest value and the live mark of an open watch of this side.

        None when the watch is not open: after ``unwatch`` and after ``WatchEnded``.
        """
        return self._watches.get(watch_id)

    def send_due(self) -> bool:
        """Serves one due watch: the one whose mark is the oldest. False when none is due.

        It removes the mark, reads the store and queues the VALUE in this one call (rule 6).
        For a watch that already got this version it queues nothing (rule 8). Call it only when
        the transport has room (rule 7): this object does not know how many bytes the transport
        holds.
        """
        if self._values is None or not self._due:
            return False
        watch_id = next(iter(self._due))
        del self._due[watch_id]
        value = self._values.get(self._watched[watch_id])
        body = b"" if value.body is None else value.body
        flags = lib.RF_VALUE_NONE if value.body is None else 0
        ident = _id(watch_id)
        status = self._write(
            lambda header: lib.rf_value(
                self._peer, ident[0], value.version, len(body), flags, header
            ),
            body,
        )
        # RF_ERR_STATE: no higher version than the last one sent. The mark is gone, as it must.
        if status not in (lib.RF_OK, lib.RF_ERR_STATE):
            raise _fail(status)
        return True

    def refuse_watch(self, watch_id: bytes) -> None:
        """Ends a watch of the other side, at any time (rule 13). Its mark is removed.

        The other side gets ``WatchEnded`` and does not send the watch again. Does nothing when
        the watch is not kept.
        """
        if watch_id not in self._watched:
            return
        ident = _id(watch_id)
        status = self._write(lambda header: lib.rf_watch_refuse(self._peer, ident[0], header))
        if status != lib.RF_OK:
            raise _fail(status)
        self._forget(watch_id)

    def _reset(self) -> None:
        self._ready = False
        self._sendable.clear()  # a chunk waits for the ACK of the next connection
        self._in.clear()
        self._out.clear()
        self._link_ended()

    def _link_ended(self) -> None:
        """Rule 11: the values are not live. Rule 4: nothing is kept of the other side's watches."""
        for watch_id, state in self._watches.items():
            if state.live:
                self._watches[watch_id] = replace(state, live=False)
        if self._values is not None:
            for key in self._by_key:
                self._values.unsubscribe(key, self._changed)
        self._watched.clear()
        self._by_key.clear()
        self._due.clear()

    def _closed(self, status: int, events: list[Event]) -> None:
        """The connection is over for the core. The caller still calls ``disconnected``."""
        self._ready = False
        self._sendable.clear()
        self._out.clear()
        self._link_ended()
        events.append(Closed(_STATUS[status]))

    def _keep(self, watch_id: bytes, key: str) -> None:
        """Keeps a watch of the other side and marks it as due (rule 5)."""
        self._watched[watch_id] = key
        self._due[watch_id] = None
        ids = self._by_key.get(key)
        if ids is None:
            ids = self._by_key[key] = {}
            if self._values is not None:  # always: the core gives a WATCH only with a store
                self._values.subscribe(key, self._changed)
        ids[watch_id] = None
        if self._on_due is not None:
            self._on_due()

    def _forget(self, watch_id: bytes) -> None:
        """Drops a watch of the other side, with its mark."""
        key = self._watched.pop(watch_id, None)
        if key is None:
            return
        self._due.pop(watch_id, None)
        ids = self._by_key[key]
        del ids[watch_id]
        if not ids and self._values is not None:
            del self._by_key[key]
            self._values.unsubscribe(key, self._changed)

    def _changed(self, key: str) -> None:
        """The store changed ``key``: rule 6 marks each watch of it. A mark that waits stays."""
        for watch_id in self._by_key.get(key, ()):
            self._due[watch_id] = None
        if self._on_due is not None:
            self._on_due()

    def _take_value(self, watch_id: bytes, events: list[Event]) -> None:
        """Keeps the value of the core's event as the newest of its watch."""
        event = self._event
        state = self._watches.get(watch_id)
        if state is None:  # the core gives no value for a watch that is over
            return
        if event.body.len > self.config.max_value:
            # A protocol error that the core does not know: end the connection here.
            lib.rf_disconnected(self._peer)
            self._closed(lib.RF_ERR_LENGTH, events)
            return
        body = None if event.flags & lib.RF_VALUE_NONE else _bytes(event.body)
        value = Value(state.key, body, event.number)
        self._watches[watch_id] = WatchState(state.key, value, live=True)
        events.append(ValueReceived(watch_id, value))

    def _flush(self) -> None:
        """Moves the frames the core made behind the bytes that already wait."""
        chunk = self._chunk
        while count := lib.rf_output(self._peer, chunk, len(chunk)):
            self._out += ffi.buffer(chunk, count)

    def _write(self, call: Callable[[_CData], int], *parts: bytes) -> int:
        """Makes a core call that writes a header, and queues the header and ``parts`` on OK."""
        self._flush()  # the core wants its own frames before this header
        status = call(self._header)
        if status == lib.RF_OK:
            self._out += ffi.buffer(self._header)
            for part in parts:
                self._out += part
        return status

    def _send_request(self, request_id: bytes, kept: _Open, now: int, *, repeat: bool) -> int:
        ident = _id(request_id)
        key = ffi.from_buffer("uint8_t[]", kept.key)
        wire_key = ffi.new("rf_bytes *", {"ptr": key, "len": len(kept.key)})
        if isinstance(kept.body, Body | _Writer):
            return self._send_offer(ident, wire_key, kept, kept.body, now, repeat=repeat)
        body = kept.body
        return self._write(
            lambda header: lib.rf_request(
                self._peer,
                ident[0],
                wire_key[0],
                len(body),
                kept.deadline,
                repeat,
                now,
                header,
            ),
            kept.key,
            body,
        )

    def _send_watch(self, watch_id: bytes, key: bytes) -> int:
        ident = _id(watch_id)
        buffer = ffi.from_buffer("uint8_t[]", key)
        wire_key = ffi.new("rf_bytes *", {"ptr": buffer, "len": len(key)})
        return self._write(
            lambda header: lib.rf_watch(self._peer, ident[0], wire_key[0], header), key
        )

    def _handle(self, now: int, events: list[Event]) -> None:  # noqa: C901, PLR0912, PLR0915
        """Acts on the event of the core: gives it to the caller, or answers it here."""
        event = self._event
        kind = event.kind
        if kind == lib.RF_EV_NONE:
            return
        request_id = bytes(event.id.bytes)
        if kind == lib.RF_EV_READY:
            self._ready = True
            self._fail_bodies(events)
            events.append(Ready())
        elif kind == lib.RF_EV_CLOSE:
            self._closed(event.status, events)
        elif kind == lib.RF_EV_REPLY:
            self._started(request_id)
            error = bool(event.flags & lib.RF_REPLY_ERROR)
            events.append(ReplyReceived(request_id, event.number, _bytes(event.body), error))
        elif kind == lib.RF_EV_OUTCOME:
            self._open.pop(request_id, None)
            self._sendable.pop(request_id, None)
            too_large = event.flags == lib.RF_END_TOO_LARGE
            events.append(Ended(request_id, _OUTCOMES[event.outcome], event.number, too_large))
        elif kind == lib.RF_EV_RESEND:
            self._resend(request_id, now)
        elif kind == lib.RF_EV_REQUEST:
            self._take(request_id, event.deadline)
            events.append(
                RequestReceived(
                    request_id,
                    _bytes(event.key).decode(),
                    _bytes(event.body),
                    event.deadline,
                    bool(event.flags & lib.RF_REQUEST_REPEAT),
                )
            )
        elif kind == lib.RF_EV_BODY_START:
            self._body_start(request_id, events)
        elif kind == lib.RF_EV_BODY_DATA:
            self._body_data(request_id, events)
        elif kind == lib.RF_EV_BODY_ACK:
            self._sendable[request_id] = None
            self._stream_acked(request_id, events)
        elif kind == lib.RF_EV_BODY_DROPPED:
            self._drop_held(request_id)
        elif kind == lib.RF_EV_REPEAT:
            self._send_again(request_id)
        elif kind == lib.RF_EV_FORGOT:
            self._drop_taken(request_id)
        elif kind == lib.RF_EV_STOP:
            self._stopped(request_id, events)
        elif kind == lib.RF_EV_WATCH_SEND:
            status = self._send_watch(request_id, self._watches[request_id].key.encode())
            if status != lib.RF_OK:
                raise _fail(status)
        elif kind == lib.RF_EV_VALUE:
            self._take_value(request_id, events)
        elif kind == lib.RF_EV_WATCH_ENDED:
            self._watches.pop(request_id, None)
            events.append(WatchEnded(request_id))
        elif kind == lib.RF_EV_WATCH:
            key = _bytes(event.key).decode()
            self._keep(request_id, key)
            events.append(WatchReceived(request_id, key))
        elif kind == lib.RF_EV_UNWATCH:
            self._forget(request_id)
            events.append(WatchClosed(request_id))
        else:  # a kind of a newer core: never taken for one of the above
            msg = f"the core gave an event that this layer does not know: {kind}"
            raise RuntimeError(msg)

    def _stopped(self, request_id: bytes, events: list[Event]) -> None:
        """The requester stopped waiting: nothing is sent again for the id (rule 18)."""
        taken = self._ids.taken.get(request_id)
        if taken is not None:
            taken.stopped = True
            self._unstore(taken)
        incoming = self._ids.streams.get(request_id)
        if incoming is not None:
            incoming.failed = True
            events.append(PieceReceived(request_id))  # the handler wakes, and is cancelled
        events.append(StopReceived(request_id))

    def newest(self, request_id: bytes) -> PeerState:
        """The ``PeerState`` that got the newest copy of a received request.

        It is this one, unless several share their ids: then ``reply``, ``end`` and ``refuse``
        are called on that one, because the requester reads nothing from the others.
        """
        return self._ids.newest.get(request_id, self)

    def _answers(self, request_id: bytes) -> None:
        """This state got the newest copy: the rest of the answer goes through it."""
        self._left(request_id)
        self._ids.newest[request_id] = self
        self._answering += 1

    def _left(self, request_id: bytes) -> None:
        """No state answers ``request_id``, until one gets a copy."""
        before = self._ids.newest.pop(request_id, None)
        if before is not None:
            before._answering -= 1  # noqa: SLF001 -- of the same party

    def _take(self, request_id: bytes, deadline: int) -> None:
        self._answers(request_id)
        storing = self.config.replay_bytes > 0
        self._ids.taken[request_id] = _Taken(deadline, [] if storing else None)

    def _store(self, request_id: bytes, flags: int, body: bytes) -> None:
        taken = self._ids.taken[request_id]
        if taken.replies is None:
            return
        cost = lib.RF_HEADER_SIZE + len(body)
        if (
            taken.size + cost > self.config.replay_bytes_per_request
            or self._ids.stored + cost > self.config.replay_bytes
        ):
            # A replay starts at reply 0, so a part of the replies is of no use.
            self._unstore(taken)
            return
        if not taken.replies:  # the first stored reply: there is something to free later
            heapq.heappush(self._ids.free_at, (taken.deadline, request_id))
        taken.replies.append((flags, body))
        taken.size += cost
        self._ids.stored += cost

    def _unstore(self, taken: _Taken) -> None:
        self._ids.stored -= taken.size
        taken.size = 0
        taken.replies = None

    def _drop_taken(self, request_id: bytes) -> None:
        self._left(request_id)
        self._ids.streams.pop(request_id, None)
        taken = self._ids.taken.pop(request_id, None)
        if taken is not None:
            self._unstore(taken)
            self._give_back(taken)

    def _send_again(self, request_id: bytes) -> None:
        """Sends every stored reply and the end, or nothing when they are not stored."""
        self._answers(request_id)  # a repeat: the requester is on this connection now
        taken = self._ids.taken.get(request_id)
        if taken is None or taken.replies is None:
            return
        ident = _id(request_id)
        for number, (flags, body) in enumerate(taken.replies):
            status = self._write(
                lambda header, number=number, flags=flags, body=body: lib.rf_reply_again(
                    self._peer, ident[0], number, len(body), flags, header
                ),
                body,
            )
            if status != lib.RF_OK:
                raise _fail(status)
        status = self._write(lambda header: lib.rf_end_again(self._peer, ident[0], header))
        if status not in (lib.RF_OK, lib.RF_ERR_STATE):  # ERR_STATE: not ended yet
            raise _fail(status)

    def _check_chunks(self) -> None:
        """A ``Body`` needs bodies in chunks on this side, and on the other side when it is known."""
        if self.config.max_bodies == 0:
            msg = "this side takes no bodies in chunks: set Config.max_bodies"
            raise CallError(msg)
        if self._ready and not self.takes_chunks:
            msg = "the other side takes no bodies in chunks"
            raise CallError(msg)

    def _send_offer(  # noqa: PLR0913
        self,
        ident: _CData,
        wire_key: _CData,
        kept: _Open,
        body: Body | _Writer,
        now: int,
        *,
        repeat: bool,
    ) -> int:
        """Queues the REQUEST that offers ``body``: the header, the key and the offer."""
        self._flush()
        offer = ffi.new("uint8_t[]", lib.RF_OFFER_SIZE)
        total, tag = (
            (lib.RF_TOTAL_UNKNOWN, 0) if isinstance(body, _Writer) else (body.size, body.tag)
        )
        status = lib.rf_request_chunked(
            self._peer,
            ident[0],
            wire_key[0],
            total,
            tag,
            kept.deadline,
            repeat,
            now,
            self._header,
            offer,
        )
        if status == lib.RF_OK:
            self._out += ffi.buffer(self._header)
            self._out += kept.key
            self._out += ffi.buffer(offer)
        return status

    def _resend(self, request_id: bytes, now: int) -> None:
        """A connection is ready: sends an open request again, as a copy marked as sent again."""
        status = self._send_request(request_id, self._open[request_id], now, repeat=True)
        if status not in (lib.RF_OK, lib.RF_ERR_EXPIRED):
            raise _fail(status)

    def _fail_bodies(self, events: list[Event]) -> None:
        """A connection is ready to a side that takes no chunks: closes the requests with a body."""
        if self.takes_chunks:
            return
        for request_id, kept in list(self._open.items()):
            if isinstance(kept.body, Body):
                del self._open[request_id]
                lib.rf_abandon(self._peer, _id(request_id)[0])
                events.append(Failed(request_id, "the other side takes no bodies in chunks"))

    def send_chunk(self, now: int) -> bool:
        """Queues the next chunk of one open request with a ``Body``. False: none can go now.

        Call it while ``sends_chunks`` is true and the transport has room for one chunk. One call
        queues one chunk of at most ``Config.chunk`` bytes, for the requests in turn. A chunk is
        sent only after the ACK of this connection, and at most a window of 1 MiB beyond the last
        ACK, so the call returns false until the other side takes more.

        A request whose ``Body`` cannot be read is closed, and ``take_failed`` gives its error.
        """
        while self._sendable:
            request_id = next(iter(self._sendable))
            del self._sendable[request_id]
            kept = self._open.get(request_id)
            if kept is not None and isinstance(kept.body, _Writer):
                if self._send_stream(request_id, kept.body, now):
                    return True
                continue
            if kept is None or not isinstance(kept.body, Body):
                continue
            self._flush()
            status = lib.rf_body_next(
                self._peer,
                _id(request_id)[0],
                self.config.chunk,
                now,
                self._offset,
                self._length,
                self._header,
            )
            if status == lib.RF_OK:
                try:
                    data = kept.body.read(self._offset[0], self._length[0])
                except BodyChanged as error:
                    self._failed.append((request_id, error))
                    self.abandon(request_id, stop=True)
                    return True
                self._out += ffi.buffer(self._header)
                self._out += data
                self._sendable[request_id] = None  # the next one of the others goes first
                return True
            if status not in (
                lib.RF_BODY_WAIT,
                lib.RF_ERR_NOT_READY,
                lib.RF_ERR_UNKNOWN_ID,
                lib.RF_ERR_EXPIRED,
            ):
                raise _fail(status)
        return False

    def take_failed(self) -> list[tuple[bytes, RulfoError]]:
        """The requests that ``send_chunk`` closed because their ``Body`` cannot be read.

        Each one has its id and a ``BodyChanged``. The list is emptied.
        """
        failed, self._failed = self._failed, []
        return failed

    def _body_start(self, request_id: bytes, events: list[Event]) -> None:
        """An offer of a body in chunks, on a new connection or the first time."""
        event = self._event
        total, number = event.total, event.number
        if total == lib.RF_TOTAL_UNKNOWN:
            self._stream_start(request_id, events)
            return
        held = self._ids.held.get(request_id)
        if number == 0 and held is not None:  # the body starts again: nothing of it is kept
            self._drop_held(request_id)
            held = None
        if held is None:
            if number != 0:  # the core has bytes that this side does not
                self._refuse_body(request_id, lib.RF_END_BUSY)
                return
            if total > self.config.max_body:
                self._refuse_body(request_id, lib.RF_END_TOO_LARGE)
                return
            if not self._room.take(total):
                self._refuse_body(request_id, lib.RF_END_BUSY)
                return
            held = _Held(
                _bytes(event.key).decode(),
                event.deadline,
                bool(event.flags & lib.RF_REQUEST_REPEAT),
                total,
                self._room,
            )
            self._ids.held[request_id] = held
        elif number != len(held.data):  # the core and this layer disagree: start over
            self._refuse_body(request_id, lib.RF_END_BUSY)
            return
        held.repeat = bool(event.flags & lib.RF_REQUEST_REPEAT)

    def _body_data(self, request_id: bytes, events: list[Event]) -> None:
        """Bytes of a body in chunks: keeps them, and gives the request when it is whole."""
        event = self._event
        incoming = self._ids.streams.get(request_id)
        if incoming is not None:
            self._stream_data(request_id, incoming, events)
            return
        held = self._ids.held.get(request_id)
        if held is None or event.number != len(held.data):
            self._refuse_body(request_id, lib.RF_END_BUSY)
            return
        held.data += ffi.buffer(event.body.ptr, event.body.len)
        status = lib.rf_body_taken(self._peer, _id(request_id)[0], len(held.data))
        if status != lib.RF_OK:
            raise _fail(status)
        if not event.flags & lib.RF_BODY_LAST:
            return
        del self._ids.held[request_id]
        self._take(request_id, held.deadline)
        taken = self._ids.taken[request_id]
        taken.room, taken.reserved = held.room, held.total  # until the handler ends
        events.append(
            RequestReceived(request_id, held.key, bytes(held.data), held.deadline, held.repeat)
        )

    def _refuse_body(self, request_id: bytes, flag: int) -> None:
        """Refuses a body in chunks that is not whole: the core forgets the id."""
        self._drop_held(request_id)
        ident = _id(request_id)
        status = self._write(lambda header: lib.rf_refuse(self._peer, ident[0], flag, header))
        if status not in (lib.RF_OK, lib.RF_DROPPED, lib.RF_ERR_UNKNOWN_ID):
            raise _fail(status)

    def _drop_held(self, request_id: bytes) -> None:
        """Drops the bytes of a body that is over before it was whole, and its room."""
        held = self._ids.held.pop(request_id, None)
        if held is not None:
            held.room.give_back(held.total)

    def _free_room(self, request_id: bytes) -> None:
        """The handler of a request with a body in chunks ended: its room is free."""
        self._ids.streams.pop(request_id, None)
        taken = self._ids.taken.get(request_id)
        if taken is not None:
            self._give_back(taken)

    @staticmethod
    def _give_back(taken: _Taken) -> None:
        if taken.room is not None:
            taken.room.give_back(taken.reserved)
            taken.room, taken.reserved = None, 0

    def request_stream(self, request_id: bytes, key: str, deadline: int, now: int) -> None:
        """Sends a request whose body has no known length, and that is written piece by piece.

        Write the body with ``stream_write``, end it with ``stream_end``, and call ``send_chunk``
        while ``sends_chunks`` is true. The request is never sent again: a connection that ends
        fails it, and ``take_cut`` says so. The outcome comes as ``Ended``, once.

        Raises:
            ValueError: A key that the wire format refuses.
            CallError: The connection cannot be used, the deadline has passed, too many requests
                are open, the id is open, or a side takes no streams.
        """
        if request_id in self._open:
            raise CallError(_STATUS[lib.RF_ERR_STATE])
        self._check_chunks()
        if self._ready and not self.takes_streams:
            msg = "the other side takes no streamed bodies"
            raise CallError(msg)
        kept = _Open(key.encode(), _Writer(), deadline)
        status = self._send_request(request_id, kept, now, repeat=False)
        if status != lib.RF_OK:
            raise _fail(status)
        self._open[request_id] = kept

    def _writer(self, request_id: bytes) -> _Writer:
        kept = self._open.get(request_id)
        if kept is None or not isinstance(kept.body, _Writer):
            msg = "the request has no streamed body that is open"
            raise CallError(msg)
        return kept.body

    def stream_write(self, request_id: bytes, data: bytes) -> None:
        """Adds bytes to the streamed body of an open request. They are sent by ``send_chunk``.

        Raises:
            CallError: The request is not open, or its body was ended.
        """
        writer = self._writer(request_id)
        if writer.ended:
            msg = "the body was ended"
            raise CallError(msg)
        writer.data += data
        self._sendable[request_id] = None

    def stream_end(self, request_id: bytes) -> None:
        """Ends the streamed body: the end goes after the bytes that were written.

        Raises:
            CallError: The request is not open.
        """
        writer = self._writer(request_id)
        writer.ended = True
        self._sendable[request_id] = None

    def stream_held(self, request_id: bytes) -> int:
        """Bytes of the streamed body that this side holds: not sent, or not taken yet."""
        kept = self._open.get(request_id)
        return len(kept.body.data) if kept is not None and isinstance(kept.body, _Writer) else 0

    def stream_started(self, request_id: bytes) -> bool:
        """Whether the handler of a streamed request runs: an ACK or a reply arrived."""
        kept = self._open.get(request_id)
        return kept is not None and isinstance(kept.body, _Writer) and kept.body.started

    def take_cut(self) -> list[tuple[bytes, bool | None]]:
        """The streamed requests that a connection that ended failed, and were closed.

        Each one has its id, and whether the handler ran: True after an ACK or a reply, None
        when none arrived, so the request may or may not have run. The list is emptied.
        """
        cut, self._cut = self._cut, []
        return cut

    def _has_work(self, request_id: bytes) -> bool:
        """Whether ``send_chunk`` may queue something for the request."""
        kept = self._open.get(request_id)
        if kept is None:
            return False
        body = kept.body
        if isinstance(body, _Writer):
            return body.produced > body.sent or (body.ended and not body.end_sent)
        return isinstance(body, Body)

    def _started(self, request_id: bytes) -> None:
        kept = self._open.get(request_id)
        if kept is not None and isinstance(kept.body, _Writer):
            kept.body.started = True

    def _stream_acked(self, request_id: bytes, events: list[Event]) -> None:
        """The other side took bytes of a streamed body: the sender can drop them."""
        kept = self._open.get(request_id)
        if kept is None or not isinstance(kept.body, _Writer):
            return
        writer = kept.body
        taken = self._event.number
        del writer.data[: taken - writer.base]
        writer.base = taken
        writer.started = True
        events.append(BodyAcked(request_id, done=bool(self._event.flags & lib.RF_ACK_DONE)))

    def _send_stream(self, request_id: bytes, writer: _Writer, now: int) -> bool:
        """Queues the next piece of a streamed body, or its end. False: nothing can go now."""
        ident = _id(request_id)
        self._flush()
        if writer.produced > writer.sent:
            status = lib.rf_body_next(
                self._peer,
                ident[0],
                min(writer.produced - writer.sent, self.config.chunk),
                now,
                self._offset,
                self._length,
                self._header,
            )
            if status == lib.RF_OK:
                start = self._offset[0] - writer.base
                self._out += ffi.buffer(self._header)
                self._out += writer.data[start : start + self._length[0]]
                writer.sent += self._length[0]
                self._sendable[request_id] = None
                return True
        elif writer.ended and not writer.end_sent:
            status = lib.rf_body_end(self._peer, ident[0], now, self._header)
            if status == lib.RF_OK:
                self._out += ffi.buffer(self._header)
                writer.end_sent = True
                return True
        else:
            return False
        if status not in (
            lib.RF_BODY_WAIT,
            lib.RF_ERR_NOT_READY,
            lib.RF_ERR_UNKNOWN_ID,
            lib.RF_ERR_EXPIRED,
        ):
            raise _fail(status)
        return False

    def _cut_streams(self) -> None:
        """A connection ended: the streamed bodies it carried are failed, and never sent again."""
        for request_id, kept in list(self._open.items()):
            if isinstance(kept.body, _Writer):
                self._cut.append((request_id, True if kept.body.started else None))
                self.abandon(request_id, stop=True)
        for incoming in self._ids.streams.values():
            if incoming.owner is self:
                incoming.failed = True

    def take_piece(self, request_id: bytes) -> bytes | None:
        """The next piece of a streamed body that the handler did not read, or None.

        The ACK of a piece goes out when the handler takes it, so a handler that reads slowly
        makes the sender wait. Call ``stream_over`` when this returns None.

        Raises:
            CallError: The request has no streamed body.
        """
        incoming = self._ids.streams.get(request_id)
        if incoming is None:
            msg = "the request has no streamed body"
            raise CallError(msg)
        if not incoming.pieces:
            return None
        piece = incoming.pieces.popleft()
        incoming.taken += len(piece)
        lib.rf_body_taken(self._peer, _id(request_id)[0], incoming.taken)
        self._flush()
        return piece

    def stream_over(self, request_id: bytes) -> str | None:
        """Whether a streamed body is over: None while pieces can still come.

        ``"ended"``: the body ended and every piece was taken. ``"failed"``: the connection
        ended, the sender gave up, or the request is over.
        """
        incoming = self._ids.streams.get(request_id)
        if incoming is None or incoming.failed:
            return "failed"
        return "ended" if incoming.last and not incoming.pieces else None

    def _stream_start(self, request_id: bytes, events: list[Event]) -> None:
        """The offer of a streamed body: the handler runs from now on."""
        event = self._event
        if not self._room.take(_WINDOW):
            self._refuse_body(request_id, lib.RF_END_BUSY)
            return
        key = _bytes(event.key).decode()
        self._ids.streams[request_id] = _Incoming(self)
        self._take(request_id, event.deadline)
        taken = self._ids.taken[request_id]
        taken.room, taken.reserved = self._room, _WINDOW  # until the handler ends
        events.append(
            RequestReceived(request_id, key, b"", event.deadline, repeat=False, stream=True)
        )

    def _stream_data(self, request_id: bytes, incoming: _Incoming, events: list[Event]) -> None:
        """A piece of a streamed body, or its end. It waits for the handler to take it."""
        event = self._event
        piece = _bytes(event.body)
        incoming.have += len(piece)
        if piece:
            incoming.pieces.append(piece)
        if event.flags & lib.RF_BODY_LAST:
            incoming.last = True
        events.append(PieceReceived(request_id))


Address = tuple[Any, ...]
"""Where a datagram goes or comes from. ``LatestState`` only compares it and hands it back."""


@dataclass(slots=True)
class _Watcher:
    """One watch that the other side has of a key of this side (the holder side)."""

    key: str
    address: Address
    session: int  # the newest session of the watcher that was read (rule N4)
    answered: tuple[int, int]  # the highest version that session answered with
    heard: int  # when the newest datagram of the watch arrived
    proved: bool = False  # a WATCH named the current start: the address reads our datagrams
    resend_at: int | None = None
    delay: int = 0
    resends: int = 0


@dataclass(slots=True)
class _Watching:
    """One watch of this side (the watcher side)."""

    key: str
    address: Address
    session: int
    next_at: int  # when the next WATCH is sent (rules N5 and N8)
    have: tuple[int, int] = (0, 0)  # the version taken last: the holder's start, then the count
    newest: int = 0  # the newest start read in any VALUE (rule N3)
    value: Value | None = None
    heard: int | None = None  # when the holder last said what the watcher has


class LatestState:
    """``latest`` over datagrams: the newest value of a key, without a connection.

    It does no I/O and reads no clock. Every ``now`` is in milliseconds on one clock that never
    goes back. ``epoch`` values are microseconds of the wall clock (rule N6).

    Pass each received datagram to ``receive``, call ``poll`` at ``next_time``, and send what
    ``datagrams_to_send`` returns after every call.

    As a holder (with a ``store``) it keeps the watches of others and sends each new value until
    the watcher answered with it. As a watcher it calls ``watch``, then reads ``ValueReceived``
    events or ``watch_state``.

    Args:
        start: The number of the holder's start: higher after each restart, never 0.
        config: ``max_watched`` watches are kept for others. After ``silence`` without a
            datagram a watch of another is forgotten, and a watch of this side is not live.
        store: The values this side holds. Its ``max_value`` is not above 1152 bytes.
        on_due: Called when a value changed and ``poll`` has something to send. Must not raise.

    Raises:
        ValueError: ``start`` is 0, or ``store.max_value`` is above one datagram.
    """

    def __init__(
        self,
        start: int,
        config: Config | None = None,
        *,
        store: Store | None = None,
        on_due: Callable[[], None] | None = None,
    ) -> None:
        self.config = config or Config()
        if not 0 < start < _NEVER:
            msg = f"start is 1 to {_NEVER - 1}, not {start}"
            raise ValueError(msg)
        if store is not None and store.max_value > _MAX_VALUE:
            msg = f"a store for datagrams has max_value of at most {_MAX_VALUE}"
            raise ValueError(msg)
        self._silence = round(self.config.silence * 1000)
        if self._silence <= 0:
            msg = "silence is at least 0.001 seconds"
            raise ValueError(msg)
        self._start = start
        self._values = store
        self._on_due = on_due
        self._watchers: dict[bytes, _Watcher] = {}
        self._watching: dict[bytes, _Watching] = {}
        self._by_key: dict[str, dict[bytes, None]] = {}
        self._due: dict[bytes, None] = {}
        self._out: list[tuple[bytes, Address]] = []

    @property
    def start(self) -> int:
        """The holder's start. It can rise when a watcher names a higher one (rule N6)."""
        return self._start

    def watch(
        self, watch_id: bytes, key: str, address: Address, now: int, *, session: int
    ) -> None:
        """Starts a watch of ``key`` at ``address`` and queues its first WATCH.

        Args:
            watch_id: 16 random bytes that no other watch uses or used.
            key: 1 to 1152 bytes of UTF-8.
            address: Where the holder is.
            now: Milliseconds.
            session: Higher after each restart of this watcher, never 0 (rule N4).

        Raises:
            ValueError: A bad id, key or session.
            CallError: The id is open, or ``Config.max_watches`` watches are open.
        """
        _id(watch_id)
        if not 0 < key_size(key) <= _MAX_VALUE:
            msg = f"a key in a datagram is at most {_MAX_VALUE} bytes"
            raise ValueError(msg)
        if not 0 < session < _NEVER:
            msg = f"session is 1 to {_NEVER - 1}, not {session}"
            raise ValueError(msg)
        if watch_id in self._watching:
            raise CallError(_STATUS[lib.RF_ERR_STATE])
        if len(self._watching) >= self.config.max_watches:
            raise CallError(_STATUS[lib.RF_ERR_FULL])
        watching = self._watching[watch_id] = _Watching(key, address, session, now)
        self._ask(watch_id, watching, now)

    def unwatch(self, watch_id: bytes) -> None:
        """Ends a watch of this side and queues one UNWATCH. Does nothing when not open.

        A lost UNWATCH is not sent again: the holder forgets the watch after ``silence``.
        """
        watching = self._watching.pop(watch_id, None)
        if watching is not None:
            self._send(lib.RF_UNWATCH, watch_id, watching.session, watching.address)

    def watch_state(self, watch_id: bytes) -> WatchState | None:
        """The key, newest value and live mark of a watch of this side. None when not open."""
        watching = self._watching.get(watch_id)
        if watching is None:
            return None
        return WatchState(watching.key, watching.value, live=watching.heard is not None)

    def datagrams_to_send(self) -> list[tuple[bytes, Address]]:
        """The datagrams queued since the last call, each with its address."""
        out, self._out = self._out, []
        return out

    def receive(self, data: bytes, address: Address, now: int) -> list[Event]:
        """Reads one datagram. A datagram that breaks a rule is dropped without an error."""
        datagram = ffi.new("rf_dgram *")
        source = ffi.from_buffer("uint8_t[]", data)
        if lib.rf_dgram_decode(source, len(data), datagram) != lib.RF_OK:
            return []
        watch_id = bytes(datagram.id.bytes)
        if datagram.kind == lib.RF_VALUE:
            return self._value(watch_id, datagram, now)
        if datagram.kind == lib.RF_WATCH:
            self._watched(watch_id, datagram, address, now)
        else:
            watcher = self._watchers.get(watch_id)
            if watcher is not None and datagram.epoch >= watcher.session:
                self._forget(watch_id)
        return []

    def poll(self, now: int) -> list[Event]:
        """Does what time asks for: WATCH, VALUE and resends. Forgets silent watches."""
        for watch_id, watching in self._watching.items():
            if watching.heard is not None and now - watching.heard >= self._silence:
                watching.heard = None
            if now >= watching.next_at:
                self._ask(watch_id, watching, now)
        for watch_id, watcher in list(self._watchers.items()):
            if now - watcher.heard >= self._silence:
                self._forget(watch_id)
            elif watch_id in self._due:
                self._tell(watch_id, watcher, now)
            elif watcher.resend_at is not None and now >= watcher.resend_at:
                self._resend(watch_id, watcher, now)
        return []

    def next_time(self) -> int | None:
        """When to call ``poll`` next. 0: now. None: nothing waits for time."""
        if self._due:
            return 0
        times: list[int] = []
        for watching in self._watching.values():
            times.append(watching.next_at)
            if watching.heard is not None:
                times.append(watching.heard + self._silence)
        for watcher in self._watchers.values():
            times.append(watcher.heard + self._silence)
            if watcher.resend_at is not None:
                times.append(watcher.resend_at)
        return min(times, default=None)

    # The watcher side.

    def _ask(self, watch_id: bytes, watching: _Watching, now: int) -> None:
        """Queues a WATCH with the version that the watcher has (rules N1 and N5)."""
        watching.next_at = now + _REFRESH
        self._send(
            lib.RF_WATCH,
            watch_id,
            watching.session,
            watching.address,
            have=watching.have,
            key=watching.key.encode(),
        )

    def _value(self, watch_id: bytes, datagram: _CData, now: int) -> list[Event]:
        watching = self._watching.get(watch_id)
        if watching is None:
            return []
        have = ffi.new("rf_version *", watching.have)
        take = lib.rf_dgram_take(have[0], watching.newest, datagram)
        watching.newest = max(watching.newest, datagram.epoch)
        if take == lib.RF_TAKE_REFUSED:
            del self._watching[watch_id]
            return [WatchEnded(watch_id)]
        events: list[Event] = []
        if take == lib.RF_TAKE_NEW:
            body = None if datagram.flags & lib.RF_VALUE_NONE else _bytes(datagram.body)
            watching.have = (datagram.epoch, datagram.count)
            watching.value = Value(watching.key, body, datagram.count)
            watching.heard = now
            events.append(ValueReceived(watch_id, watching.value))
        elif take == lib.RF_TAKE_CURRENT:
            watching.heard = now
        # Every VALUE is answered, also a dropped one: it tells a holder whose clock went back
        # which start to pass (rule N6). Never a "current" one, which answers a WATCH itself.
        if datagram.flags != lib.RF_VALUE_CURRENT:
            self._ask(watch_id, watching, now)
        return events

    # The holder side.

    def _watched(self, watch_id: bytes, datagram: _CData, address: Address, now: int) -> None:
        if self._values is None:
            return
        have = (datagram.have.epoch, datagram.have.count)
        if have[0] > self._start and have[0] < _NEVER - 1:  # rule N6: our clock went back
            self._start = have[0] + 1
            self._due.update(dict.fromkeys(self._watchers))
            for other in self._watchers.values():
                other.proved = False
        key = _bytes(datagram.key).decode()
        watcher = self._watchers.get(watch_id)
        if watcher is None:
            if len(self._watchers) >= self.config.max_watched:
                self._send(
                    lib.RF_VALUE,
                    watch_id,
                    self._start,
                    address,
                    flags=lib.RF_VALUE_REFUSED,
                )
                return
            watcher = _Watcher(key, address, datagram.epoch, have, now)
            self._keep(watch_id, watcher)
        elif datagram.epoch < watcher.session or key != watcher.key:
            return
        elif datagram.epoch > watcher.session:  # rule N4
            watcher.session, watcher.answered = datagram.epoch, have
        else:
            watcher.answered = max(watcher.answered, have)
        if address != watcher.address:
            watcher.address, watcher.proved = address, False
        watcher.proved = watcher.proved or have[0] == self._start
        watcher.heard = now
        self._tell(watch_id, watcher, now)

    def _keep(self, watch_id: bytes, watcher: _Watcher) -> None:
        self._watchers[watch_id] = watcher
        ids = self._by_key.get(watcher.key)
        if ids is None:
            ids = self._by_key[watcher.key] = {}
            if self._values is not None:
                self._values.subscribe(watcher.key, self._changed)
        ids[watch_id] = None

    def _forget(self, watch_id: bytes) -> None:
        watcher = self._watchers.pop(watch_id, None)
        if watcher is None:
            return
        self._due.pop(watch_id, None)
        ids = self._by_key[watcher.key]
        del ids[watch_id]
        if not ids and self._values is not None:
            del self._by_key[watcher.key]
            self._values.unsubscribe(watcher.key, self._changed)

    def _changed(self, key: str) -> None:
        for watch_id in self._by_key.get(key, ()):
            self._due[watch_id] = None
        if self._on_due is not None:
            self._on_due()

    def _tell(self, watch_id: bytes, watcher: _Watcher, now: int) -> None:
        """Sends the value of now, or "current" to a watcher that has it (rule N7)."""
        self._due.pop(watch_id, None)
        watcher.resends, watcher.delay = 0, _RESEND_FIRST
        self._send_value(watch_id, watcher)
        watcher.resend_at = now + watcher.delay if self._resends_to(watcher) else None

    def _resend(self, watch_id: bytes, watcher: _Watcher, now: int) -> None:
        """Rule N2: the newest version again, until the watcher answered with it."""
        watcher.resend_at = None
        if not self._resends_to(watcher):
            return
        self._send_value(watch_id, watcher)
        watcher.resends += 1
        if watcher.resends < _RESENDS:
            watcher.delay = min(watcher.delay * 2, _RESEND_MAX)
            watcher.resend_at = now + watcher.delay

    def _resends_to(self, watcher: _Watcher) -> bool:
        return watcher.proved and self._behind(watcher)

    def _behind(self, watcher: _Watcher) -> bool:
        assert self._values is not None  # noqa: S101 -- only a holder has watchers
        return watcher.answered < (self._start, self._values.get(watcher.key).version)

    def _send_value(self, watch_id: bytes, watcher: _Watcher) -> None:
        assert self._values is not None  # noqa: S101 -- only a holder has watchers
        value = self._values.get(watcher.key)
        body = b""
        if not self._behind(watcher):
            flags = lib.RF_VALUE_CURRENT
        elif value.body is None:
            flags = lib.RF_VALUE_NONE
        else:
            flags, body = 0, value.body
        self._send(
            lib.RF_VALUE,
            watch_id,
            self._start,
            watcher.address,
            flags=flags,
            count=value.version,
            body=body,
        )

    def _send(  # noqa: PLR0913
        self,
        kind: int,
        watch_id: bytes,
        epoch: int,
        address: Address,
        *,
        flags: int = 0,
        count: int = 0,
        have: tuple[int, int] = (0, 0),
        key: bytes = b"",
        body: bytes = b"",
    ) -> None:
        # The buffers live until the call returns: rf_dgram only points into them.
        key_buffer = ffi.from_buffer("uint8_t[]", key)
        body_buffer = ffi.from_buffer("uint8_t[]", body)
        datagram = ffi.new(
            "rf_dgram *",
            {
                "kind": kind,
                "flags": flags,
                "id": {"bytes": watch_id},
                "epoch": epoch,
                "count": count,
                "have": have,
                "key": {"ptr": key_buffer, "len": len(key)},
                "body": {"ptr": body_buffer, "len": len(body)},
            },
        )
        out = ffi.new("uint8_t[]", lib.RF_DGRAM_MAX_SIZE)
        size = ffi.new("size_t *")
        status = lib.rf_dgram_encode(datagram, out, lib.RF_DGRAM_MAX_SIZE, size)
        if status != lib.RF_OK:
            raise _fail(status)
        self._out.append((bytes(ffi.buffer(out, size[0])), address))
