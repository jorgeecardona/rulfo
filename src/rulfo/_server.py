"""``Server``: many remote parties, one ``Peer`` for each."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass

from rulfo._body import Body
from rulfo._peer import Handler, Party, Peer, Stream, Watch, check_request, ended_stream, timeout_ms
from rulfo._state import Room
from rulfo._store import Store
from rulfo._transport import Transport
from rulfo._types import Config, Outcome, PeerClosed, Result

_log = logging.getLogger("rulfo")
_ID_SIZE = 16  # bytes of a request id


@dataclass(eq=False)
class _Party:
    peer: Peer
    shared: str | None = None  # what ``party_of`` gave for the name
    serving: int = 0  # calls of serve that have not returned


class Server:
    """One ``Peer`` for each remote party, found by name.

    The program accepts the connections, checks who is calling, and passes each one to ``serve``
    with that name. The ``Peer`` of a name stays across reconnects, so a request that is sent
    again does not run twice. A ``Peer`` that is idle and has no connection is dropped when the
    next connection arrives. A ``Peer`` with an open ``Watch`` is not idle.

    Each ``Peer`` allocates memory (about 290 KB with the default ``max_ids``), and the limits of
    ``config`` count for each name separately. With ``party_of``, ``max_ids`` and
    ``replay_bytes`` count for each party.

    Use it from one event loop.

    Args:
        handlers: The handlers of every party. ``Request.caller`` is the name of the caller.
        config: The settings of every ``Peer``.
        clock: The clock of every ``Peer``.
        store: The values this side holds, one store for all parties. With it each party can
            watch a key.
        presence_key: A key under which the server keeps the names that have a connection now,
            as a JSON list, sorted. A party watches it to see who is connected. Makes a
            ``Store`` when ``store`` is not given.

        party_of: Gives for a name the party it belongs to. Names with the same result are one
            party with several processes: they share the ids it sent, so a request that a
            second process sends again does not run twice, and its answer goes to that one. It
            must give the same result for a name every time. Without it each name is a party of
            its own. A name of another party can read the stored replies of a request and stop
            it, so give one result only to processes that may.

    Raises:
        ValueError: A ``store`` whose ``max_value`` is above ``Config.max_length``, or a
            ``presence_key`` that the store does not take.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        handlers: Mapping[str, Handler] | None = None,
        config: Config | None = None,
        clock: Callable[[], int] | None = None,
        store: Store | None = None,
        presence_key: str | None = None,
        party_of: Callable[[str], str] | None = None,
    ) -> None:
        self.config = config or Config()
        if presence_key is not None and store is None:
            largest = Store().max_value
            store = Store(max_value=min(largest, self.config.max_length))
        if store is not None and store.max_value > self.config.max_length:
            msg = f"max_value of the store ({store.max_value}) is above max_length"
            raise ValueError(msg)
        self._store = store
        self._handlers = dict(handlers or {})
        self._clock = clock
        self._parties: dict[str, _Party] = {}
        self._party_of = party_of
        self._room = Room(self.config.body_bytes)  # for the bodies in chunks of every name
        self._shared: dict[str, Party] = {}  # for each result of ``party_of`` that has a Peer
        self._closed = False
        self._offered: dict[str, str] = {}  # for each key: who request_one offered to last
        self._presence_key = presence_key
        self._announced = b"[]"
        self._announcing = False  # _announce is due on the loop
        if presence_key is not None and store is not None:
            store.put(presence_key, self._announced)

    @property
    def store(self) -> Store | None:
        """The values this side holds. None: no party can watch."""
        return self._store

    @property
    def connected(self) -> tuple[str, ...]:
        """The names a request can be sent to now, sorted."""
        return tuple(sorted(n for n, party in self._parties.items() if party.peer.connected))

    async def serve(self, name: str, transport: Transport) -> None:
        """Uses one connection from ``name`` until it ends, and closes it.

        A second connection with the same name replaces the first, whose call returns. Pass a
        name that you checked: whoever gives a name gets its requests.

        Raises:
            PeerClosed: ``serve`` was called after ``aclose``.
            ProtocolError: The other side broke the wire format, or the handshake took too long.
            Silent: A ``ProtocolError``: nothing arrived for longer than the silence limit.
            Overloaded: The other side takes too little of what this side sends.
            Exception: What ``transport`` raises.
        """
        if self._closed:
            await transport.close()
            raise PeerClosed
        self._drop_idle()
        try:
            party = self._party(name)
        except BaseException:  # ``party_of`` raised, or there is no memory
            await transport.close()
            raise
        party.serving += 1
        try:
            await party.peer.serve(transport)
        finally:
            party.serving -= 1

    async def request(
        self,
        name: str,
        key: str,
        body: bytes | Body = b"",
        *,
        timeout: float,  # noqa: ASYNC109 -- the deadline that goes on the wire
    ) -> Result:
        """Sends a request to ``name``. See ``Peer.request``.

        The outcome is ``unroutable`` when ``name`` has no connection. During the handshake of a
        connection the call waits.

        Raises:
            ValueError: An empty key, a timeout out of range, or a key and body above the
                largest length.
            PeerClosed: ``aclose`` was called.
        """
        if self._closed:
            raise PeerClosed
        party = self._parties.get(name)
        if party is None:
            check_request(key, body, self.config.max_length)
            timeout_ms(timeout)
            return Result(Outcome.UNROUTABLE, ())
        return await party.peer.request(key, body, timeout=timeout)

    async def request_one(
        self,
        names: Sequence[str],
        key: str,
        body: bytes | Body = b"",
        *,
        timeout: float,  # noqa: ASYNC109 -- the deadline that goes on the wire
    ) -> Result:
        """Gives one task to one of ``names``: ``work`` in the operations page.

        The task is one request with one id and one deadline. It is offered to one name at a
        time, in the order of ``names``, starting after the name that the last offer for ``key``
        went to. A name without a connection is passed over. The next name is tried only after
        ``busy`` or ``unroutable``, which say that nothing ran. So the task runs at most once.

        The outcome is that of the worker that took the task: ``completed``, or ``expired``,
        after which nothing more is tried. ``busy``: no name took it and one of them refused it
        as busy. ``unroutable``: no name has a connection, or none has a handler for ``key``.

        Cancelling the call tells the worker that has the task, as ``Peer.request`` does.

        Args:
            names: The parties that can do the task, for example ``Server.connected``.
            key: Which handler runs it.
            body: The bytes for the handler.
            timeout: Seconds until the task expires, for all offers together.

        Raises:
            TypeError: ``names`` is one string.
            ValueError: As ``request``.
            PeerClosed: ``aclose`` was called.
        """
        if self._closed:
            raise PeerClosed
        if isinstance(names, str):
            msg = "names is a sequence of names, not one name"
            raise TypeError(msg)
        check_request(key, body, self.config.max_length)
        lasts = timeout_ms(timeout)
        request_id = os.urandom(_ID_SIZE)
        deadline: int | None = None
        busy = False
        for name in self._in_turn(key, names):
            if self._closed:
                raise PeerClosed
            party = self._parties.get(name)
            if party is None or not party.peer.connected:
                continue
            if deadline is None:  # nothing waited yet: this is the time of the call
                deadline = party.peer._clock() + lasts  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
            self._offered[key] = name
            result = await party.peer._offer(request_id, key, body, deadline)  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
            if result.outcome is Outcome.BUSY:
                busy = True
            elif result.outcome is not Outcome.UNROUTABLE:
                return result
        if busy:
            return Result(Outcome.BUSY, ())
        self._offered.pop(key, None)  # no turn to remember for a key that nothing handles
        return Result(Outcome.UNROUTABLE, ())

    def _in_turn(self, key: str, names: Sequence[str]) -> list[str]:
        """``names`` without repeats, starting after the one offered to last for ``key``."""
        order = list(dict.fromkeys(names))
        last = self._offered.get(key)
        if last not in order:
            return order
        start = order.index(last) + 1
        return order[start:] + order[:start]

    @contextlib.asynccontextmanager
    async def stream(
        self,
        name: str,
        key: str,
        body: bytes | Body = b"",
        *,
        timeout: float,  # noqa: ASYNC109 -- the deadline that goes on the wire
    ) -> AsyncGenerator[Stream]:
        """Sends a request to ``name`` and gives its replies as they arrive. See ``Peer.stream``.

        The outcome is ``unroutable`` when ``name`` has no connection.

        Raises:
            ValueError: As ``request``.
            PeerClosed: ``aclose`` was called.
        """
        if self._closed:
            raise PeerClosed
        party = self._parties.get(name)
        if party is None:
            check_request(key, body, self.config.max_length)
            timeout_ms(timeout)
            yield ended_stream(Outcome.UNROUTABLE)
            return
        async with party.peer.stream(key, body, timeout=timeout) as replies:
            yield replies

    async def request_copy(  # noqa: PLR0913
        self,
        name: str,
        request_id: bytes,
        key: str,
        body: bytes = b"",
        *,
        deadline_ms: int,
        sent_before: bool,
        stop: bool = False,
    ) -> Result:
        """Sends to ``name`` a request whose id and deadline the caller chose.

        See ``Peer.request_copy``. With ``sent_before`` true the call also waits for a name that
        has not connected yet.

        Raises:
            ValueError: As ``Peer.request_copy``.
            CallError: As ``Peer.request_copy``.
            PeerClosed: ``aclose`` was called.
        """
        if self._closed:
            raise PeerClosed
        party = self._party(name)
        try:
            return await party.peer.request_copy(
                request_id,
                key,
                body,
                deadline_ms=deadline_ms,
                sent_before=sent_before,
                stop=stop,
            )
        finally:
            if party.serving == 0 and party.peer.idle and self._parties.get(name) is party:
                self._forget(name)

    def put(self, key: str, body: bytes) -> int:
        """Sets the value of ``key`` for every party and returns its version. It never waits.

        Each party that watches the key gets the value when its connection has room, or a
        newer one. A party that does not read delays no other party. See ``Store.put``.

        Raises:
            ValueError: A bad key, or a value or a store above the limits of the ``Store``.
            RuntimeError: This ``Server`` has no store.
        """
        return self._held().put(key, body)

    def remove(self, key: str) -> int:
        """Removes the value of ``key``. It never waits. See ``Peer.remove``.

        Raises:
            ValueError: A bad key.
            RuntimeError: This ``Server`` has no store.
        """
        return self._held().remove(key)

    def watch(self, name: str, key: str) -> Watch:
        """Starts a watch of ``key`` on the party ``name``. See ``Peer.watch``.

        It does not wait, also for a name that has not connected yet. The ``Peer`` of ``name``
        is kept until ``Watch.close``.

        Raises:
            ValueError: A key that is not 1 to 65 535 bytes of UTF-8.
            CallError: ``Config.max_watches`` watches of ``name`` are open.
            PeerClosed: ``aclose`` was called.
        """
        if self._closed:
            raise PeerClosed
        known = name in self._parties
        try:
            return self._party(name).peer.watch(key)
        except BaseException:
            if not known:  # a Peer made for a watch that did not start is of no use
                self._forget(name)
            raise

    def _held(self) -> Store:
        if self._store is None:
            msg = "this Server has no store: pass store=rulfo.Store()"
            raise RuntimeError(msg)
        return self._store

    async def aclose(self) -> None:
        """Closes every ``Peer``. If this call is cancelled, call it again.

        Every connection is closed and every handler is cancelled before the first wait, so a
        handler that takes long to stop delays no other party.
        """
        self._closed = True
        # In this task, not one task for each party: a handler that calls this must not be
        # waited for.
        closing = [
            (name, party.peer, party.peer._close_now())  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
            for name, party in self._parties.items()
        ]
        for name, peer, waits in closing:
            await peer._wait_closed(waits)  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
            self._forget(name)

    def _party(self, name: str) -> _Party:
        party = self._parties.get(name)
        if party is None:
            of = None if self._party_of is None else self._party_of(name)
            shared = None if of is None else self._shared.get(of) or Party(self.config)
            peer = Peer(
                _party=shared,
                handlers=self._handlers,
                config=self.config,
                clock=self._clock,
                name=name,
                store=self._store,
                _room=self._room,
            )
            peer._connection_changed = self._changed_connection  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
            if of is not None and shared is not None:
                self._shared[of] = shared
            party = self._parties[name] = _Party(peer, of)
        return party

    def _forget(self, name: str) -> None:
        """Drops the ``Peer`` of ``name``, and what its party shares when it was the last one."""
        party = self._parties.pop(name, None)
        if party is None or party.shared is None:
            return
        shared = self._shared[party.shared]
        del shared.peers[party.peer._state]  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
        if not shared.peers:
            del self._shared[party.shared]

    def _changed_connection(self) -> None:
        """Calls ``_announce`` once for all connections that change in one turn of the loop.

        One call for each of them would take time with the square of their number.
        """
        if self._presence_key is not None and not self._announcing:
            self._announcing = True
            asyncio.get_running_loop().call_soon(self._announce)

    def _announce(self) -> None:
        """Puts the names with a connection under ``presence_key``, when they changed."""
        self._announcing = False
        if self._presence_key is None or self._store is None:
            return
        names = json.dumps(self.connected).encode()
        if names == self._announced:
            return
        try:
            self._store.put(self._presence_key, names)
        except ValueError:  # the list is above max_value, or the store is full
            _log.exception("the names under %r are out of date", self._presence_key)
            return
        self._announced = names

    def _drop_idle(self) -> None:
        for name, party in list(self._parties.items()):
            if party.serving == 0 and party.peer.idle:
                self._forget(name)
