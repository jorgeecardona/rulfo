"""``Peer``: one remote party on asyncio, over ``PeerState``."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from rulfo._body import Body
from rulfo._state import Ids, PeerState, Room
from rulfo._store import Store, Values
from rulfo._transport import Transport
from rulfo._types import (
    BodyAcked,
    BodyCut,
    BodyEnded,
    BodyFailed,
    BodyOverflow,
    Busy,
    CallError,
    Closed,
    Config,
    Ended,
    Event,
    Failed,
    Outcome,
    Overloaded,
    PeerClosed,
    PieceReceived,
    ProtocolError,
    Ready,
    Reply,
    ReplyReceived,
    RequestReceived,
    Result,
    RulfoError,
    Silent,
    StopReceived,
    StreamStalled,
    Value,
    ValueReceived,
    WatchClosed,
    WatchEnded,
    WatchReceived,
)

_log = logging.getLogger("rulfo")

_ID_SIZE = 16
_OFFER_SIZE = 16  # bytes of the offer of a body in chunks
# The most one call of Transport.send gets. Some transports refuse large messages: the
# websockets library closes a connection above 1 MiB.
_PIECE = 64 * 1024
_MAX_KEY = 0xFFFF
_LONGEST_TIMEOUT = 10**9  # seconds
# The loop's timers stop while the machine is suspended and the clock of rulfo does not. So a
# wait for the deadline of a request is no longer than the first of these, and the timer of a
# Peer with no open request, where nothing is urgent, no longer than the second.
_LONGEST_WAIT_MS = 1000
_LONGEST_IDLE_WAIT_MS = 10_000


def check_request(key: str, body: bytes | Body, max_length: int) -> None:
    """Raises ValueError for a key and body that cannot be sent.

    A ``Body`` has only its offer in the frame, of 16 bytes.
    """
    size = len(key.encode())
    length = _OFFER_SIZE if isinstance(body, Body) else len(body)
    if not 0 < size <= _MAX_KEY or size + length > max_length:
        msg = f"a key of {size} bytes with a body of {length} cannot be sent"
        raise ValueError(msg)


def timeout_ms(timeout: float) -> int:
    """``timeout`` in milliseconds. Raises ValueError outside the range."""
    if not 0 < timeout <= _LONGEST_TIMEOUT:
        msg = f"timeout must be above 0 and at most {_LONGEST_TIMEOUT} seconds"
        raise ValueError(msg)
    return max(1, round(timeout * 1000))


def _boot_clock() -> int:
    """Milliseconds that never go back and count the time the machine is suspended."""
    if sys.platform == "darwin":  # on macOS this one goes on while the machine sleeps
        clock = time.CLOCK_MONOTONIC_RAW
    else:
        clock = time.CLOCK_BOOTTIME
    return time.clock_gettime_ns(clock) // 1_000_000


@dataclass(eq=False)
class _Link:
    """One connection, from ``serve``."""

    transport: Transport
    wake: asyncio.Event = field(default_factory=asyncio.Event)  # bytes wait to be sent
    due: asyncio.Event = field(default_factory=asyncio.Event)  # a watch of the other side is due
    stop: asyncio.Event = field(default_factory=asyncio.Event)  # end this connection
    done: asyncio.Event = field(default_factory=asyncio.Event)  # nothing more is read from it
    bodies: asyncio.Event = field(default_factory=asyncio.Event)  # a chunk may be sent
    sending: int = 0  # bytes given to the transport and not yet sent
    error: RulfoError | None = None  # why this side ends the connection


@dataclass
class _Run:
    """What one call of a handler has done."""

    replies: int = 0
    done: bool = False
    stopped: bool = False  # the requester stopped waiting: nothing more is sent
    task: asyncio.Task[None] | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)  # a piece arrived, or it failed


@dataclass(eq=False)
class _Pending:
    """A request that waits for its outcome: of a call of ``request``, or of a ``Stream``."""

    future: asyncio.Future[Result]
    replies: deque[Reply] = field(default_factory=deque[Reply])
    stream: bool = False
    # Whether the other side is told when the wait ends early. False for an id that another
    # process can send (rule 17).
    stop: bool = True
    arrived: asyncio.Event = field(default_factory=asyncio.Event)  # a Stream looks again
    taken: int = 0  # replies that the Stream gave to the program
    behind: int | None = None  # replies that waited when a wait for room ran out
    stalled: bool = False
    left: bool = False  # the block of the Stream ended


class Party:
    """What the ``Peer`` objects of one party share: its ids and the handlers that run for them."""

    def __init__(self, config: Config) -> None:
        self.ids = Ids.shared(config)
        self.peers: dict[PeerState, Peer] = {}
        self.handling: dict[bytes, _Run] = {}


class Stream:
    """The replies of one request, one at a time as they arrive. Made by ``Peer.stream``.

    Iterate over it with ``async for``. The loop ends when the request has its outcome and
    every reply was given. Iterating raises ``StreamStalled`` when the program did not keep up
    with a full queue, and ``PeerClosed`` after ``aclose``.
    """

    def __init__(self, pending: _Pending, taken: Callable[[], None]) -> None:
        self._pending = pending
        self._taken = taken

    @property
    def outcome(self) -> Outcome | None:
        """How the request ended. None while it is open, and for a request that was dropped."""
        future = self._pending.future
        if not future.done() or future.exception() is not None:
            return None
        return future.result().outcome

    def __aiter__(self) -> Stream:
        return self

    async def __anext__(self) -> Reply:
        pending = self._pending
        while True:
            if pending.stalled:
                msg = "the replies were not taken fast enough: the request was dropped"
                raise StreamStalled(msg)
            if pending.left:
                msg = "the block of this stream has ended"
                raise RuntimeError(msg)
            if pending.replies:
                pending.taken += 1
                self._taken()
                return pending.replies.popleft()
            if pending.future.done():
                pending.future.result()  # raises PeerClosed
                raise StopAsyncIteration
            pending.arrived.clear()
            await pending.arrived.wait()


def ended_stream(outcome: Outcome) -> Stream:
    """A ``Stream`` of a request that was not sent."""
    pending = _Pending(asyncio.get_running_loop().create_future(), stream=True)
    pending.future.set_result(Result(outcome, ()))
    return Stream(pending, lambda: None)


@dataclass(eq=False)
class _Watching:
    """An open watch of this side: what its ``Watch`` and its ``Peer`` share."""

    key: str
    value: Value | None = None
    arrived: int = 0  # values that arrived
    wake: asyncio.Event = field(default_factory=asyncio.Event)  # a waiting call looks again
    closed: bool = False  # by the program
    refused: bool = False  # by the other side


class Watch:
    """The newest value of one key of the other side. Made by ``Peer.watch``.

    It keeps one value: a newer one replaces it, read or not. Iterate over it with
    ``async for`` to get each value that arrives, starting with the one it has. A loop that is
    slow gets the newest value next and none of those in between. After a reconnect the loop
    gets the value again, also when it did not change. Use one loop for one ``Watch``.

    The watch stays open across reconnects until ``close``. An open watch takes one of
    ``Config.max_watches``, and its ``Peer`` is not idle.

    Iterating ends after ``close``. It raises ``PeerClosed`` after ``aclose`` of the ``Peer``,
    and ``CallError`` as ``get`` does.
    """

    def __init__(
        self,
        watching: _Watching,
        live: Callable[[], bool],
        failure: Callable[[], RulfoError | None],
        close: Callable[[], None],
    ) -> None:
        self._watching = watching
        self._live = live
        self._failure = failure
        self._close = close
        self._given = 0  # ``arrived`` when the loop took its last value

    @property
    def key(self) -> str:
        """The key that is watched."""
        return self._watching.key

    @property
    def value(self) -> Value | None:
        """The newest value that arrived. None before the first one.

        A ``Value`` whose ``body`` is None says that the key has no value. The value stays
        after the connection ended, after a refusal and after ``close``.
        """
        return self._watching.value

    @property
    def live(self) -> bool:
        """Whether ``value`` arrived on the connection of now.

        False from the end of a connection until the first value on the next one, and for a
        watch that is over. True does not say that the other side has no newer value.
        """
        return self._live()

    async def get(self) -> Value:
        """Returns the value when it is live: at once, or after the next one arrived.

        Without a connection it waits for one. Limit the wait with ``asyncio.timeout``.

        Raises:
            CallError: The other side refused the watch, or it holds no values (a ``Peer``
                without a store, or rulfo 0.1.21 or earlier), or ``close`` was called.
            PeerClosed: ``aclose`` of the ``Peer`` was called.
        """
        watching = self._watching
        while True:
            if watching.value is not None and self._live():
                return watching.value
            await self._wait()

    def close(self) -> None:
        """Ends the watch. A second call does nothing.

        The other side is told when it got the watch on this connection. A ``get`` that waits
        raises ``CallError``, and a loop that waits ends.
        """
        self._close()

    def __aiter__(self) -> Watch:
        return self

    async def __anext__(self) -> Value:
        watching = self._watching
        while True:
            if watching.closed:
                raise StopAsyncIteration
            if watching.value is not None and watching.arrived != self._given:
                if isinstance(failure := self._failure(), PeerClosed):
                    raise failure
                # No await from here to the return: a cancelled wait takes no value.
                self._given = watching.arrived
                return watching.value
            await self._wait()

    async def _wait(self) -> None:
        """Waits until something changed. Raises when no value can arrive as things are."""
        failure = self._failure()
        if failure is not None:
            raise failure
        self._watching.wake.clear()
        await self._watching.wake.wait()


class Request:
    """A request that a handler runs.

    Attributes:
        key: The key this request was sent to.
        body: The bytes the requester sent.
        id: The 16-byte id chosen by the requester. The same across retries.
        caller: The ``name`` of the ``Peer`` it came to. With ``Server``, the authenticated
            name given to ``Server.serve``.
        repeat: True when the requester sent this id before and this peer does not know it.
            A process that ran earlier may have run the request. A handler that must not run
            twice across a restart checks its own record when ``repeat`` is true.
    """

    def __init__(
        self,
        event: RequestReceived,
        remaining: Callable[[], float],
        send: Callable[[bytes, bool], Awaitable[None]],
        caller: str,
        pieces: Callable[[], AsyncIterator[bytes]] | None = None,
    ) -> None:
        self.caller = caller
        self.id = event.id
        self.key = event.key
        self.body = event.body
        self.repeat = event.repeat
        self.streamed = event.stream
        self._remaining = remaining
        self._send = send
        self._pieces = pieces

    def pieces(self) -> AsyncIterator[bytes]:
        """The pieces of a streamed body, as they arrive.

        Use ``async for piece in request.pieces()``. The loop ends when the sender ended the body.
        The sender waits for the handler: a piece is acknowledged when the loop takes it.

        Raises:
            RuntimeError: The body is not a streamed body: ``body`` has it.
            BodyFailed: In the loop, when the connection ended or the sender gave up. The handler
                can keep what it read. Its replies are dropped.
        """
        if self._pieces is None:
            msg = "the body of this request is not streamed: read request.body"
            raise RuntimeError(msg)
        return self._pieces()

    def remaining(self) -> float:
        """Seconds until the deadline, 0 after it. The handler is cancelled then.

        It is also cancelled earlier, when the requester stops waiting and says so.
        """
        return self._remaining()

    async def reply(self, body: bytes, *, error: bool = False) -> None:
        """Sends one reply. Waits while too many bytes are not yet sent.

        Without a connection the reply is stored and sent when the requester asks again.
        After the requester stopped waiting, the handler is cancelled and a reply is not sent.

        Raises:
            ValueError: A body longer than ``max_length``.
            RuntimeError: The handler of this request has finished.
        """
        await self._send(body, error)


Handler = Callable[[Request], Awaitable[bytes | None]]


class Call:
    """A request whose body is written piece by piece, from ``Peer.open``.

    Write the body with ``write`` (or ``write_nowait``), end it with ``end``, read the replies
    with ``replies`` while you write, and get the outcome with ``result``. Leaving the
    ``async with`` block before the outcome gives up: the other side is told to stop.
    """

    def __init__(self, peer: Peer, request_id: bytes, pending: _Pending) -> None:
        self._peer = peer
        self._id = request_id
        self._pending = pending
        self._ended = False

    @property
    def replies(self) -> Stream:
        """The replies of the handler, as they arrive. See ``Peer.stream``."""
        return Stream(self._pending, self._peer._notify)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def _check(self) -> None:
        """Raises when the body cannot go on: the handler ended the request, or it failed."""
        future = self._pending.future
        if future.done():
            raise future.exception() or BodyEnded(future.result())
        if self._ended:
            msg = "the body was ended"
            raise RuntimeError(msg)

    async def write(self, data: bytes) -> None:
        """Adds bytes to the body. It waits while this side holds more than ``Config.stream_buffer``.

        Raises:
            BodyEnded: The handler ended the request before the body. Its ``result`` has the
                outcome.
            BodyCut: The connection ended: the body is failed for good. ``started`` says whether
                the handler ran.
            PeerClosed: ``aclose`` was called.
            RuntimeError: The body was ended.
        """
        peer = self._peer
        limit = peer.config.stream_buffer
        while True:
            self._check()
            held = peer._state.stream_held(self._id)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            if held == 0 or held + len(data) <= limit:
                break
            await peer._changed.wait()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        peer._state.stream_write(self._id, data)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        peer._after()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def write_nowait(self, data: bytes) -> None:
        """Adds bytes to the body, or fails it when there is no room. It never waits.

        A program that must not lose a piece, such as a microphone, calls this: a body with a
        gap is worse than a body that failed. A failed body is given up, and the other side is
        told to stop.

        Raises:
            BodyOverflow: The bytes held plus ``data`` are above ``Config.stream_buffer``.
            BodyEnded, BodyCut, PeerClosed, RuntimeError: As ``write``.
        """
        peer = self._peer
        self._check()
        held = peer._state.stream_held(self._id)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        if held and held + len(data) > peer.config.stream_buffer:
            error = BodyOverflow("the body does not fit: the other side takes it too slowly")
            if not self._pending.future.done():
                self._pending.future.set_exception(error)
            peer._leave(self._id, self._pending)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            raise error
        peer._state.stream_write(self._id, data)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        peer._after()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    async def end(self) -> None:
        """Ends the body. The end goes after the bytes that were written.

        Raises:
            BodyEnded, BodyCut, PeerClosed: As ``write``.
        """
        self._check()
        self._ended = True
        self._peer._state.stream_end(self._id)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        self._peer._after()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    async def result(self) -> Result:
        """Waits for the outcome, and returns it with the replies that nobody read.

        Raises:
            BodyCut: The connection ended, so the body failed for good.
            PeerClosed: ``aclose`` was called.
        """
        return await self._pending.future


class Peer:
    """The requests to and from one remote party, over one connection after another.

    Keep one ``Peer`` for each remote party, also across reconnects: it remembers the ids it ran.
    A second ``Peer`` for the same party runs a repeated request again. For many clients, use
    ``Server``, which keeps one ``Peer`` per authenticated name and drops idle ones.

    Use it from one event loop.

    Args:
        handlers: The handler for each key this side serves. It returns the one reply, or None
            after it sent its replies with ``Request.reply``. It raises ``Busy`` to refuse.
        config: The settings.
        clock: Milliseconds that never go back and count suspended time. Processes that send
            copies of one id need a shared clock (rule 14 in the operations page).
        name: A name for the remote party. Handlers read it as ``Request.caller``. With
            ``Server``, this is the authenticated name passed to ``Server.serve``.
        store: The values this side holds. With it the other side can watch a key. Several
            ``Peer`` can share one store.

    Raises:
        ValueError: A setting out of range, or a ``store`` whose ``max_value`` is above
            ``Config.max_length``.
    """

    def __init__(
        self,
        *,
        handlers: Mapping[str, Handler] | None = None,
        config: Config | None = None,
        clock: Callable[[], int] | None = None,
        name: str = "",
        store: Store | None = None,
        _party: Party | None = None,  # Server sets it, for names that are one party
        _room: Room | None = None,  # Server sets it: the memory for bodies in chunks of all names
        _values: Values | None = None,  # Server sets it: what the watches of this name read
    ) -> None:
        self.name = name
        self._store = store
        values = store if _values is None else _values
        self._largest_value = 0 if values is None else values.max_value
        self._calls = 0  # calls of request and request_copy that have not returned
        ids = None if _party is None else _party.ids
        self._state = PeerState(
            config, store=store, on_due=self._on_due, ids=ids, room=_room, _values=_values
        )
        # The other Peers of the party, found by their state.
        self._mates: dict[PeerState, Peer] = {} if _party is None else _party.peers
        if _party is not None:
            _party.peers[self._state] = self
        self._watches: dict[bytes, _Watching] = {}
        self.config = self._state.config
        self._handlers = dict(handlers or {})
        self._clock = clock or _boot_clock
        self._link: _Link | None = None
        self._replace = asyncio.Lock()
        self._changed = asyncio.Event()  # set, and replaced, when a waiting call must look again
        self._pending: dict[bytes, _Pending] = {}
        self._running: set[asyncio.Task[None]] = set()
        # The handler that runs for each request id, one dict for the Peers of a party.
        self._handling: dict[bytes, _Run] = {} if _party is None else _party.handling
        self._timer: asyncio.TimerHandle | None = None
        self._closed = False
        # Server sets it: called when the connection can be used, and when it is gone.
        self._connection_changed: Callable[[], None] = lambda: None

    @property
    def store(self) -> Store | None:
        """The values this side holds. None: the other side cannot watch."""
        return self._store

    @property
    def connected(self) -> bool:
        """Whether a request can be sent now."""
        return self._link is not None and self._state.ready

    @property
    def running(self) -> int:
        """Handlers that run now."""
        return len(self._running)

    @property
    def held_bytes(self) -> int:
        """Bytes counted for the bodies in chunks that arrive or wait for their handler.

        It is at most ``Config.body_bytes``, which a ``Server`` shares between its names.
        """
        return self._state.held_bytes

    def same_party(self, other: Peer) -> bool:
        """Whether ``other`` is this ``Peer`` or a name of the same party (``Server.party_of``)."""
        return self is other or self._mates is other._mates

    @property
    def idle(self) -> bool:
        """No open request, open watch, running handler, kept id or STOP that waits.

        Dropping an idle ``Peer`` loses nothing. A store does not count: the watches of the
        other side last for one connection.
        """
        return self._state.idle and not self._running and not self._calls

    @property
    def checked(self) -> bool:
        """Whether the current connection is checked for silence.

        False without a connection, before the other side's first bytes arrived, when ``ping``
        is 0 on one of the two sides, and with rulfo 0.1.14 or earlier on the other side.
        """
        return self._link is not None and self._state.checked

    async def wait_connected(self) -> None:
        """Returns when a request can be sent. Limit the wait with ``asyncio.timeout``.

        Raises:
            PeerClosed: ``aclose`` was called.
        """
        while not self.connected:
            if self._closed:
                raise PeerClosed
            await self._changed.wait()

    async def serve(self, transport: Transport) -> None:
        """Uses one connection until it ends, and closes it.

        A call replaces the connection of an earlier call, which then returns. The caller decides
        when to connect again.

        Raises:
            PeerClosed: ``serve`` was called after ``aclose``. A call that runs when ``aclose``
                is called returns.
            ProtocolError: The other side broke the wire format, or the handshake took too long.
            Silent: A ``ProtocolError``: nothing arrived for longer than the silence limit.
            Overloaded: The other side takes too little of what this side sends.
            Exception: What ``transport`` raises.
        """
        try:
            link = await self._start_link(transport)
        except BaseException:
            await transport.close()
            raise
        tasks: list[asyncio.Task[object]] = [
            asyncio.create_task(self._read(link)),
            asyncio.create_task(self._write(link)),
            asyncio.create_task(self._pump(link)),
            asyncio.create_task(self._chunks(link)),
            asyncio.create_task(link.stop.wait()),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if link.error is not None:
                raise link.error
            if not link.stop.is_set():
                for task in done:
                    task.result()
        finally:
            for task in tasks:
                task.cancel()
            # Before the first await: a second cancel must not leave the connection in place.
            self._drop(link)
            link.done.set()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await transport.close()

    async def _start_link(self, transport: Transport) -> _Link:
        """Ends the connection in place, and starts one on ``transport``."""
        async with self._replace:
            await self._end_link()
            if self._closed:
                raise PeerClosed
            link = _Link(transport)
            self._link = link
            self._state.connected(self._clock())
            self._after()
        return link

    async def request(
        self,
        key: str,
        body: bytes | Body = b"",
        *,
        timeout: float,  # noqa: ASYNC109 -- the deadline that goes on the wire
    ) -> Result:
        """Sends a request and returns its outcome with the replies.

        Without a connection the outcome is ``unroutable`` at once. A request that was sent
        stays open across reconnects until ``timeout``.

        Cancelling the call stops the wait and tells the other side, which cancels the handler.
        The other side is not told without a connection, or when it runs rulfo 0.1.26 or
        earlier: the request may then run to its end.

        Args:
            key: Which handler runs it.
            body: The bytes for the handler. A ``Body`` goes in chunks, so it can be larger
                than ``Config.max_length``: see "Large bodies" in the guide. The deadline
                covers the whole transfer and the handler.
            timeout: Seconds until the request expires. All replies are kept in memory: for
                many replies, use ``stream``.

        Raises:
            ValueError: An empty key, or a key and body above the largest length.
            CallError: ``body`` is a ``Body`` and one side takes no bodies in chunks
                (``Config.max_bodies``).
            BodyChanged: The file of a ``Body`` changed while it was sent.
            PeerClosed: ``aclose`` was called.
        """
        check_request(key, body, self.config.max_length)
        deadline = self._clock() + timeout_ms(timeout)
        pending = _Pending(asyncio.get_running_loop().create_future())
        return await self._call(os.urandom(_ID_SIZE), key, body, deadline, pending)

    async def _offer(
        self, request_id: bytes, key: str, body: bytes | Body, deadline: int
    ) -> Result:
        """``request`` with an id and deadline that ``Server.request_one`` chose.

        The first copy on this ``Peer``, so a wait that ends early sends a STOP (rule 17):
        the caller offers the id to nobody after that.
        """
        pending = _Pending(asyncio.get_running_loop().create_future())
        return await self._call(request_id, key, body, deadline, pending)

    async def request_copy(  # noqa: PLR0913
        self,
        request_id: bytes,
        key: str,
        body: bytes = b"",
        *,
        deadline_ms: int,
        sent_before: bool,
        stop: bool = False,
    ) -> Result:
        """Sends a request whose id and deadline the caller chose, and returns its outcome.

        Use it when more than one process may send the same request, for example when a second
        process takes over from one that stopped. All of them pass the same id, key, body and
        deadline, and read the same clock (rule 14 in the operations page).

        With ``sent_before`` false it behaves as ``request``. With ``sent_before`` true another
        copy may have run, so the outcome is never ``unroutable`` or ``busy``: without a
        connection the call waits for one. The replier runs the request only if it does not know
        the id. A replier that cannot take it (no handler for the key, or a limit reached) does
        not answer, and the call ends ``expired`` at the deadline.

        Cancelling the call stops the wait. With ``stop`` false it tells the other side
        nothing: another process may wait for this id, and a handler that is cancelled gives it
        ``expired``. The request may run to its end. With ``stop`` true the other side cancels
        the handler, as for ``request``. Do not send an id again from this ``Peer`` after you
        cancelled its call.

        Args:
            request_id: 16 random bytes, the same in every copy.
            key: Which handler runs it.
            body: The bytes for the handler.
            deadline_ms: When the request expires, in milliseconds on ``clock``.
            sent_before: Whether a copy may have been sent already. When in doubt, pass true.
            stop: Whether cancelling the call cancels the handler. Pass true only when no other
                process sends this id, now or later.

        Raises:
            ValueError: An id that is not 16 bytes, a deadline too far away, an empty key, or a
                key and body above the largest length.
            TypeError: A ``Body``. Two processes cannot share one: see "Large bodies" in the
                guide.
            CallError: This ``Peer`` already waits for this id, or ``sent_before`` is true and
                the other side does not drop repeated ids.
            PeerClosed: ``aclose`` was called.
        """
        if len(request_id) != _ID_SIZE:
            msg = f"a request id has {_ID_SIZE} bytes, not {len(request_id)}"
            raise ValueError(msg)
        if isinstance(body, Body):  # pyright: ignore[reportUnnecessaryIsInstance]
            msg = "request_copy takes bytes: a Body cannot be shared by two processes"
            raise TypeError(msg)
        check_request(key, body, self.config.max_length)
        if deadline_ms - self._clock() > _LONGEST_TIMEOUT * 1000:
            msg = f"the deadline is more than {_LONGEST_TIMEOUT} seconds away"
            raise ValueError(msg)
        pending = _Pending(asyncio.get_running_loop().create_future(), stop=stop)
        return await self._call(
            request_id, key, body, deadline_ms, pending, sent_before=sent_before
        )

    @contextlib.asynccontextmanager
    async def stream(
        self,
        key: str,
        body: bytes | Body = b"",
        *,
        timeout: float,  # noqa: ASYNC109 -- the deadline that goes on the wire
    ) -> AsyncGenerator[Stream]:
        """Sends a request, and gives its replies one at a time as they arrive.

        Use it for many replies, or to act on a reply before the request ends. Entering the
        block sends the request; the ``Stream`` has the outcome after the loop. Leaving the
        block earlier drops the request and tells the other side, which cancels the handler. So
        does ``StreamStalled``. See ``request`` for when the other side is not told.

        While ``Config.stream_queue`` replies or more wait, this ``Peer`` reads nothing, so
        every other request of it waits too. The program has to take the replies of one read
        in each ``Config.stream_stall`` seconds (at most half of ``silence`` with the link
        check). One that takes none, or falls further behind, gets ``StreamStalled``. So at
        most ``stream_queue`` replies wait, plus those of two reads from the transport. Do not
        wait inside the loop for another request of this ``Peer``.

        Args:
            key: Which handler runs it.
            body: The bytes for the handler.
            timeout: Seconds until the request expires.

        Raises:
            ValueError: An empty key, or a key and body above the largest length.
            PeerClosed: ``aclose`` was called.
        """
        check_request(key, body, self.config.max_length)
        deadline = self._clock() + timeout_ms(timeout)
        request_id = os.urandom(_ID_SIZE)
        pending = _Pending(asyncio.get_running_loop().create_future(), stream=True)
        pending.future.add_done_callback(lambda _: pending.arrived.set())
        self._calls += 1
        try:
            outcome = await self._send(request_id, key, body, deadline, pending, sent_before=False)
            if outcome is not None:
                pending.future.set_result(Result(outcome, ()))
            try:
                yield Stream(pending, self._notify)
            finally:
                pending.left = True
                self._leave(request_id, pending)
        finally:
            self._calls -= 1

    @contextlib.asynccontextmanager
    async def open(
        self,
        key: str,
        *,
        timeout: float,  # noqa: ASYNC109 -- the deadline that goes on the wire
    ) -> AsyncGenerator[Call]:
        """Sends a request whose body is written while it is sent, such as live audio.

        ``async with peer.open("listen", timeout=3600) as call:`` sends the request, and then
        ``await call.write(piece)`` sends pieces, ``await call.end()`` ends the body and
        ``call.replies`` gives the replies while you write. The handler reads the pieces with
        ``Request.pieces`` and starts at the first one. The body is never sent again: a cut
        fails it (``BodyCut``). The deadline covers the whole body: choose it for the longest
        recording, and raise ``Config.max_deadline`` on both sides when it is above an hour.

        Leaving the block before the outcome gives up: the other side is told to stop, and its
        handler is cancelled. Wait for ``call.result()`` inside the block.

        Both sides need ``Config.max_bodies`` above 0.

        Raises:
            ValueError: An empty key, or a timeout out of range.
            CallError: A side takes no streamed bodies.
            PeerClosed: ``aclose`` was called.
        """
        check_request(key, b"", self.config.max_length)
        deadline = self._clock() + timeout_ms(timeout)
        request_id = os.urandom(_ID_SIZE)
        pending = _Pending(asyncio.get_running_loop().create_future(), stream=True)
        pending.future.add_done_callback(lambda _: pending.arrived.set())
        self._calls += 1
        try:
            outcome = await self._send(
                request_id, key, b"", deadline, pending, sent_before=False, stream=True
            )
            if outcome is not None:
                pending.future.set_result(Result(outcome, ()))
            try:
                yield Call(self, request_id, pending)
            finally:
                pending.left = True
                self._leave(request_id, pending)
        finally:
            self._calls -= 1

    def put(self, key: str, body: bytes) -> int:
        """Sets the value of ``key`` in the store and returns its version. It never waits.

        Each watcher of the key gets the value when its connection has room, or a newer one.
        The same as ``Store.put`` on the store of this ``Peer``.

        Raises:
            ValueError: A bad key, or a value or a store above the limits of the ``Store``.
            RuntimeError: This ``Peer`` has no store.
        """
        return self._held().put(key, body)

    def remove(self, key: str) -> int:
        """Removes the value of ``key`` from the store. It never waits.

        Each watcher of the key gets "no value". Returns the new version, or the version of
        the store when the key had no value.

        Raises:
            ValueError: A bad key.
            RuntimeError: This ``Peer`` has no store.
        """
        return self._held().remove(key)

    def watch(self, key: str) -> Watch:
        """Starts a watch of ``key`` on the other side. It does not wait.

        The watch is sent now, or when there is a connection, and again on each new one.
        Call ``Watch.close`` when the program does not need it any more.

        Raises:
            ValueError: A key that is not 1 to 65 535 bytes of UTF-8.
            CallError: ``Config.max_watches`` watches are open.
            PeerClosed: ``aclose`` was called.
        """
        if self._closed:
            raise PeerClosed
        watch_id = os.urandom(_ID_SIZE)  # never used again: rule 3 of ``latest``
        self._state.watch(watch_id, key)
        watching = self._watches[watch_id] = _Watching(key)
        self._after()
        return Watch(
            watching,
            lambda: self._is_live(watch_id),
            lambda: self._watch_failure(watching),
            lambda: self._end_watch(watch_id, watching),
        )

    def _held(self) -> Store:
        if self._store is None:
            msg = "this Peer has no store: pass store=rulfo.Store()"
            raise RuntimeError(msg)
        return self._store

    def _is_live(self, watch_id: bytes) -> bool:
        state = self._state.watch_state(watch_id)
        return state is not None and state.live  # None: the watch is over

    def _watch_failure(self, watching: _Watching) -> RulfoError | None:
        """Why no value can arrive for a watch as things are now. None: one can."""
        if watching.closed:
            return CallError("the watch is closed")
        if self._closed:
            return PeerClosed()
        if watching.refused:
            return CallError("the other side refused the watch")
        if self.connected and not self._state.holds_values:
            return CallError("the other side holds no values")
        return None

    def _end_watch(self, watch_id: bytes, watching: _Watching) -> None:
        """Ends a watch that its program closes. Sends nothing for one that is over."""
        if watching.closed:
            return
        watching.closed = True
        watching.wake.set()
        if self._watches.get(watch_id) is watching:
            del self._watches[watch_id]
            self._state.unwatch(watch_id)
            self._after()

    def _on_due(self) -> None:
        # Called in the middle of a call of the state: it only wakes the task.
        if self._link is not None:
            self._link.due.set()

    async def _pump(self, link: _Link) -> None:
        """Sends the values that are due on this connection, one at a time (rule 7).

        It waits for room before each one, so the bytes that wait are at most the send buffer
        and one value. The state reads the store and queues the frame in one call: no value is
        held across a wait, and a change during the wait is in the frame (rule 6).

        A reply and a request that wait for the same room go first. Without that, values that
        change all the time would take every free place.
        """
        while True:
            await link.due.wait()
            link.due.clear()
            while self._state.due:
                await self._drain()
                await asyncio.sleep(0)  # the replies and requests that waited take the room
                if link is not self._link:
                    return
                if self._buffered() > self.config.send_buffer:
                    continue
                served = self._state.send_due()
                self._after()
                if not served:  # nothing to serve a mark with: do not spin
                    break

    async def _chunks(self, link: _Link) -> None:
        """Sends the chunks of the bodies in chunks, one at a time.

        A chunk is queued only when nothing else waits to be sent, so a PING, a reply or a request
        waits behind one chunk at most, and a slow link holds one chunk and not a whole body.
        Replies and requests that wait for room go first.
        """
        while True:
            await link.bodies.wait()
            link.bodies.clear()
            while self._state.sends_chunks:
                await self._drain()
                await asyncio.sleep(0)  # the replies and requests that waited take the room
                if link is not self._link:
                    return
                if self._buffered() > 0:
                    await self._changed.wait()
                    continue
                sent = self._state.send_chunk(self._clock())
                self._fail_bodies()
                self._after()
                if not sent:  # the next ACK wakes this task
                    break

    def _fail_cut(self) -> None:
        """Ends the calls of the streamed bodies that a connection that ended failed."""
        for request_id, started in self._state.take_cut():
            pending = self._pending.pop(request_id, None)
            if pending is not None and not pending.future.done():
                pending.future.set_exception(BodyCut(started))
            self._notify()

    def _fail_bodies(self) -> None:
        """Ends the calls whose ``Body`` cannot be read."""
        for request_id, error in self._state.take_failed():
            pending = self._pending.pop(request_id, None)
            if pending is not None and not pending.future.done():
                pending.future.set_exception(error)
            self._notify()

    async def _call(  # noqa: PLR0913
        self,
        request_id: bytes,
        key: str,
        body: bytes | Body,
        deadline: int,
        pending: _Pending,
        *,
        sent_before: bool = False,
    ) -> Result:
        """Waits until the request can be sent, sends it and waits for its outcome."""
        self._calls += 1
        try:
            outcome = await self._send(
                request_id, key, body, deadline, pending, sent_before=sent_before
            )
            if outcome is not None:
                return Result(outcome, ())
            try:
                return await pending.future
            finally:
                self._leave(request_id, pending)  # does something when this call was cancelled
        finally:
            self._calls -= 1

    async def _send(  # noqa: PLR0913
        self,
        request_id: bytes,
        key: str,
        body: bytes | Body,
        deadline: int,
        pending: _Pending,
        *,
        sent_before: bool,
        stream: bool = False,
    ) -> Outcome | None:
        """Sends the request when it can be sent. Returns the outcome of one that was not."""
        while True:
            if self._closed:
                raise PeerClosed
            now = self._clock()
            if now >= deadline:
                return Outcome.EXPIRED
            if self._link is None and not sent_before:
                return Outcome.UNROUTABLE
            if (
                self._link is not None
                and self._state.ready
                and self._state.open_requests < self.config.max_requests
                and self._buffered() <= self.config.send_buffer
            ):
                break
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(min(deadline - now, _LONGEST_WAIT_MS) / 1000):
                    await self._changed.wait()
        if stream:
            self._state.request_stream(request_id, key, deadline, now)
        else:
            self._state.request(request_id, key, body, deadline, now, sent_before=sent_before)
        self._pending[request_id] = pending
        self._after()
        return None

    def _leave(self, request_id: bytes, pending: _Pending) -> None:
        """Stops the wait for a request. Does nothing for one that has its outcome."""
        if self._pending.get(request_id) is pending:
            del self._pending[request_id]
            self._state.abandon(request_id, stop=pending.stop)
            self._after()
            self._notify()
        elif pending.future.done() and not pending.future.cancelled():
            pending.future.exception()  # seen: asyncio does not report it
        pending.arrived.set()

    async def aclose(self) -> None:
        """Closes the connection, fails the open requests and watches and cancels the handlers.

        Bytes that are not sent yet are dropped, also the end of a handler that just returned.
        """
        await self._wait_closed(self._close_now())

    def _close_now(self) -> tuple[_Link | None, list[asyncio.Task[None]]]:
        """The part of ``aclose`` that does not wait. Returns what ``_wait_closed`` waits for."""
        # Everything is done here, so a cancelled ``aclose`` leaves nothing waiting.
        self._closed = True
        link = self._link
        if link is not None:
            # The connection goes first: a cancelled handler must not send an end.
            link.stop.set()
            self._drop(link)
        pending, self._pending = self._pending, {}
        for request_id, waiting in pending.items():
            self._state.abandon(request_id)
            if not waiting.future.done():
                waiting.future.set_exception(PeerClosed())
        watches, self._watches = self._watches, {}
        for watch_id, watching in watches.items():
            self._state.unwatch(watch_id)
            watching.wake.set()
        handlers = [task for task in self._running if task is not asyncio.current_task()]
        for task in handlers:
            task.cancel()
        self._arm()
        self._notify()
        return link, handlers

    async def _wait_closed(self, closing: tuple[_Link | None, list[asyncio.Task[None]]]) -> None:
        link, handlers = closing
        if link is not None:
            await link.done.wait()
        await asyncio.gather(*handlers, return_exceptions=True)

    def _buffered(self) -> int:
        return self._state.unsent + (self._link.sending if self._link else 0)

    async def _drain(self) -> None:
        """Waits while the connection has too many bytes to send."""
        while self._link is not None and self._buffered() > self.config.send_buffer:
            await self._changed.wait()

    def _notify(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def _unsent_limit(self) -> int:
        """More unsent bytes than this end the connection.

        ``request``, ``reply`` and a value wait far below it. The refusals, the requests sent
        again and the replies sent again do not wait: a request sent again and the stored
        replies are counted here, and refusals reach the limit only when the other side stops
        reading.
        """
        config = self.config
        return (
            4 * config.send_buffer
            + config.max_length
            + config.replay_bytes
            + self._state.open_bytes
            + self._largest_value
        )

    def _after(self) -> None:
        """Runs after every call of the state: bytes may wait and the next time may differ."""
        link = self._link
        if link is not None and not link.stop.is_set():
            buffered = self._buffered()
            # The limit is above max_length, and it takes a walk over the open requests.
            if buffered > self.config.max_length and buffered > self._unsent_limit():
                link.error = Overloaded("the other side does not take what is sent to it")
                link.stop.set()
            elif self._state.unsent:
                link.wake.set()
            if self._state.sends_chunks:
                link.bodies.set()
        self._arm()

    def _arm(self) -> None:
        """Makes sure that the timer fires at the next time of the state, or before it.

        A timer that is set early enough stays: it fires, and the next one is set then. So most
        calls of the state set no timer.
        """
        due = self._state.next_time()
        if due is None or self._closed:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            return
        # At least 1 ms: a timer that fires a little early must not spin.
        longest = _LONGEST_WAIT_MS if self._pending else _LONGEST_IDLE_WAIT_MS
        wait = min(max(due - self._clock(), 1), longest)
        loop = asyncio.get_running_loop()
        when = loop.time() + wait / 1000
        if self._timer is not None:
            if self._timer.when() <= when:
                return
            self._timer.cancel()
        self._timer = loop.call_at(when, self._on_timer)

    def _on_timer(self) -> None:
        self._timer = None
        try:
            self._dispatch(self._state.poll(self._clock()))
        finally:
            self._after()  # or no deadline is looked at again

    async def _read(self, link: _Link) -> None:
        while not link.stop.is_set():
            data = await link.transport.recv()
            if not data or link is not self._link:
                return
            self._dispatch(self._state.receive(data, self._clock()))
            self._after()
            await self._make_room()
            await asyncio.sleep(0)  # a transport with data ready must not stop the other tasks

    def _full(self) -> list[tuple[bytes, _Pending]]:
        """The open streams that have no room for more replies."""
        limit = self.config.stream_queue
        return [(i, p) for i, p in self._pending.items() if p.stream and len(p.replies) >= limit]

    async def _make_room(self) -> None:
        """Waits, before the next read, while the queue of a stream is full.

        One wait is at most the stall time, so that the link check still hears the other side.
        A wait that runs out lets one more read happen for a stream whose program took replies.
        The stream is dropped when no reply was taken, or when as many replies wait as at the
        last wait that ran out: its program does not keep up, and its queue would grow.
        """
        full = self._full()
        if not full:
            return
        before = {request_id: pending.taken for request_id, pending in full}
        stall = self.config.stream_stall
        if self.config.ping > 0:
            stall = min(stall, self.config.silence / 2)
        try:
            async with asyncio.timeout(stall):
                while self._full():
                    await self._changed.wait()
        except TimeoutError:
            for request_id, pending in self._full():
                waiting, earlier = len(pending.replies), pending.behind
                grows = earlier is not None and waiting >= earlier
                if pending.taken == before[request_id] or grows:
                    pending.stalled = True
                    pending.replies.clear()
                    self._leave(request_id, pending)
                else:
                    pending.behind = waiting
        else:  # every stream has room again: its program caught up
            for pending in self._pending.values():
                pending.behind = None

    async def _write(self, link: _Link) -> None:
        while True:
            await link.wake.wait()
            link.wake.clear()
            if link is not self._link:
                return
            data = self._state.data_to_send()
            link.sending = len(data)
            for start in range(0, len(data), _PIECE):
                piece = data[start : start + _PIECE]
                await link.transport.send(piece)
                link.sending -= len(piece)
                self._notify()

    async def _end_link(self) -> None:
        if self._link is not None:
            self._link.stop.set()
            await self._link.done.wait()

    def _drop(self, link: _Link) -> None:
        if self._link is link:
            self._link = None
            self._state.disconnected()
            self._fail_cut()
            for run in self._handling.values():
                run.wake.set()  # a streamed body that this connection carried is failed
            self._after()
            self._notify()
            self._connection_changed()

    def _dispatch(self, events: list[Event]) -> None:  # noqa: C901, PLR0912
        for event in events:
            match event:
                case Ready():
                    self._connection_changed()
                    self._notify()
                    for watching in self._watches.values():  # it can see who it talks to
                        watching.wake.set()
                case Closed(status):
                    if self._link is not None:
                        err = Silent(status) if status == "RF_ERR_SILENT" else ProtocolError(status)
                        self._link.error = err
                        self._link.stop.set()
                case ReplyReceived(request_id, number, body, error):
                    if pending := self._pending.get(request_id):
                        pending.replies.append(Reply(number, body, error))
                        pending.arrived.set()
                case Ended(request_id, outcome, _, too_large):
                    pending = self._pending.pop(request_id, None)
                    if pending is not None and not pending.future.done():
                        pending.future.set_result(
                            Result(outcome, tuple(pending.replies), too_large=too_large)
                        )
                    self._notify()
                case Failed(request_id, reason):
                    pending = self._pending.pop(request_id, None)
                    if pending is not None and not pending.future.done():
                        pending.future.set_exception(CallError(reason))
                    self._notify()
                case PieceReceived(request_id):
                    if run := self._handling.get(request_id):
                        run.wake.set()
                case BodyAcked():
                    self._notify()  # a call of ``write`` waits for room
                case RequestReceived():
                    self._start(event)
                case StopReceived(request_id):
                    if run := self._handling.get(request_id):
                        self._stop(run)
                case ValueReceived(watch_id, value):
                    if watching := self._watches.get(watch_id):
                        watching.value = value
                        watching.arrived += 1
                        watching.wake.set()
                case WatchEnded(watch_id):
                    if watching := self._watches.pop(watch_id, None):
                        watching.refused = True
                        watching.wake.set()
                case WatchReceived() | WatchClosed():
                    pass  # the state keeps the watch and its mark, and calls ``_on_due``

    def _start(self, event: RequestReceived) -> None:
        handler = self._handlers.get(event.key)
        if handler is None:
            self._state.refuse(event.id, no_handler=True)
        elif len(self._running) >= self.config.max_running:
            self._state.refuse(event.id)
        else:
            run = _Run()
            task = run.task = asyncio.create_task(self._handle(handler, event, run))
            self._running.add(task)
            self._handling[event.id] = run
            task.add_done_callback(lambda task: self._handled(event.id, run, task))

    @staticmethod
    def _stop(run: _Run) -> None:
        """Cancels a handler whose requester stopped waiting (rule 18)."""
        run.stopped = True
        run.wake.set()
        if run.task is not None:
            run.task.cancel()

    async def _pieces(self, request_id: bytes, run: _Run) -> AsyncIterator[bytes]:
        """The pieces of the streamed body of a request, for its handler."""
        while True:
            run.wake.clear()  # no await until the wait: a piece that arrives later sets it
            piece = self._state.take_piece(request_id)
            if piece is not None:
                self._after()  # the ACK waits in the state
                yield piece
                continue
            over = self._state.stream_over(request_id)
            if over == "ended":
                self._after()
                return
            if over == "failed":
                msg = "the streamed body failed: the connection ended or the sender gave up"
                raise BodyFailed(msg)
            await run.wake.wait()

    def _handled(self, request_id: bytes, run: _Run, task: asyncio.Task[None]) -> None:
        self._running.discard(task)
        if self._handling.get(request_id) is run:
            del self._handling[request_id]
        if not run.done:
            # Cancelled before its first step, so ``_handle`` did not run: end the request here,
            # or its id is never forgotten.
            with contextlib.suppress(CallError):
                self._give_up(request_id)
            self._after()

    def _newest(self, request_id: bytes) -> Peer:
        """The ``Peer`` of this party that got the newest copy of a request: it answers it."""
        return self._mates.get(self._state.newest(request_id), self)

    def _answer(self, request_id: bytes, call: Callable[[PeerState], None]) -> None:
        """Makes ``call`` on the state of the ``Peer`` that answers a request, and sends."""
        answers = self._newest(request_id)
        call(answers._state)  # noqa: SLF001 -- a Peer of the same party
        answers._after()  # noqa: SLF001

    def _give_up(self, request_id: bytes) -> None:
        """Ends a request whose handler did not finish.

        The ``Peer`` that answers it makes the call, so its timer is set for the time at which the
        id is forgotten: this one may be dropped before.
        """
        self._answer(request_id, lambda state: state.give_up(request_id))

    def _answer_failure(self, request: Request, error: Exception, *, replied: bool) -> None:
        """Refuses a request whose handler raised ``Busy``, and reports any other error."""
        if isinstance(error, Busy) and not replied:
            self._answer(request.id, lambda state: state.refuse(request.id))
            return
        _log.error("the handler of %r failed", request.key, exc_info=error)
        message = f"{type(error).__name__}: {error}".encode(errors="replace")

        def tell(state: PeerState) -> None:
            state.reply(request.id, message[: self.config.max_length], error=True)
            state.end(request.id)

        self._answer(request.id, tell)

    async def _reply(self, request_id: bytes, run: _Run, body: bytes, *, error: bool) -> None:
        """Sends one reply of a handler: what ``Request.reply`` does."""
        while True:  # a second process can take the request over during the wait
            answers = self._newest(request_id)
            await answers._drain()  # noqa: SLF001
            if self._newest(request_id) is answers:
                break
        if run.done:
            msg = "the handler of this request has finished"
            raise RuntimeError(msg)
        if run.stopped:
            # The reply is dropped. A handler that goes on after its cancellation gives the
            # loop a turn here: a dropped reply waits for no room.
            await asyncio.sleep(0)
            return
        self._answer(request_id, lambda state: state.reply(request_id, body, error=error))
        run.replies += 1

    async def _handle(self, handler: Handler, event: RequestReceived, run: _Run) -> None:
        """Runs a handler, and ends its request in the way that matches how it finished."""

        def remaining() -> float:
            return max(0, event.deadline - self._clock()) / 1000

        def send(body: bytes, error: bool) -> Awaitable[None]:  # noqa: FBT001
            return self._reply(event.id, run, body, error=error)

        def pieces() -> AsyncIterator[bytes]:
            return self._pieces(event.id, run)

        request = Request(event, remaining, send, self.name, pieces if event.stream else None)
        limit = asyncio.timeout(remaining())
        try:
            async with limit:
                result = await handler(request)
                if result is not None:
                    await request.reply(result)
        except Exception as error:  # noqa: BLE001 -- every failure of a handler is answered
            if limit.expired():
                self._give_up(request.id)
            else:
                self._answer_failure(request, error, replied=run.replies > 0)
        except BaseException:  # cancelled: it did not finish
            self._give_up(request.id)
            raise
        else:
            if limit.expired():  # the handler kept running through its cancellation
                self._give_up(request.id)
            else:
                self._answer(request.id, lambda state: state.end(request.id))
        finally:
            run.done = True
            self._after()
