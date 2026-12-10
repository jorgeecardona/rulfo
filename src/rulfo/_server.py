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
from rulfo._store import NameStores, NameView, Store, key_size
from rulfo._transport import Transport
from rulfo._types import Config, Outcome, PeerClosed, Result

_log = logging.getLogger("rulfo")
_ID_SIZE = 16  # bytes of a request id
_NO_NAMES = "this Server has no values by name: pass name_stores=rulfo.NameStores()"


def _check_name(name: object) -> None:
    """Raises ``TypeError`` for a name that is not a ``str``.

    ``serve`` looks a name up as a ``str``, so a value under ``b"node-1"`` or ``0`` is never read.
    """
    if not isinstance(name, str):
        msg = f"a name is a str, not {type(name).__name__}: {name!r}"
        raise TypeError(msg)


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

    Values (``latest``): with ``store`` every name reads one store. With ``name_stores`` each
    name has a store of its own, and a watch reads only the store of the name that the program
    passed to ``serve``. No key reaches the store of another name. The ``Server`` does not
    check a name: that is the work of the program, before ``serve``.

    Use it from one event loop.

    Args:
        handlers: The handlers of every party. ``Request.caller`` is the name of the caller.
        config: The settings of every ``Peer``.
        clock: The clock of every ``Peer``.
        store: The values this side holds, one store for all parties. With it each party can
            watch a key. With ``name_stores`` it holds only the shared keys.
        presence_key: A key under which the server keeps the names that have a connection now,
            as a JSON list, sorted. A party watches it to see who is connected. Makes a
            ``Store`` when ``store`` is not given.
        name_stores: Gives each name a store of its own, with these limits. ``put`` and
            ``remove`` then take ``name``. A key is by name, unless it is the ``presence_key``
            or one of ``NameStores.shared_keys``. Makes a ``Store`` for the shared keys when
            there are some and ``store`` is not given.

        party_of: Gives for a name the party it belongs to. Names with the same result are one
            party with several processes: they share the ids it sent, so a request that a
            second process sends again does not run twice, and its answer goes to that one. It
            must give the same result for a name every time. Without it each name is a party of
            its own. A name of another party can read the stored replies of a request and stop
            it, so give one result only to processes that may.

    Raises:
        ValueError: A ``store`` or ``name_stores`` whose ``max_value`` is above
            ``Config.max_length``, or a ``presence_key`` that the store does not take.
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
        name_stores: NameStores | None = None,
    ) -> None:
        self.config = config or Config()
        shared: frozenset[str] = frozenset()  # with name_stores: the keys that every name reads
        if name_stores is not None:
            shared = name_stores.shared_keys
            if presence_key is not None:
                shared |= {presence_key}
            if name_stores.max_value > self.config.max_length:
                msg = f"max_value of name_stores ({name_stores.max_value}) is above max_length"
                raise ValueError(msg)
        if store is None and (presence_key is not None or shared):
            largest = Store().max_value
            store = Store(max_value=min(largest, self.config.max_length))
        if store is not None and store.max_value > self.config.max_length:
            msg = f"max_value of the store ({store.max_value}) is above max_length"
            raise ValueError(msg)
        self._store = store
        self._names = name_stores
        self._shared_keys = shared
        # With name_stores: the store of each name that has a Peer or a value.
        self._own: dict[str, Store] = {}
        self._valued = 0  # the stores of _own that have a value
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
        """The store that all parties read. None: there is none.

        Without ``name_stores``, None says that no party can watch. With ``name_stores`` it is
        the store of the shared keys, and each name also reads its own store.
        """
        return self._store

    @property
    def names_with_values(self) -> tuple[str, ...]:
        """The names that have a value of their own now, sorted. Connected or not."""
        return tuple(sorted(name for name, store in self._own.items() if len(store)))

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

    def put(self, key: str, body: bytes, *, name: str | None = None) -> int:
        """Sets the value of ``key`` and returns its version. It never waits.

        Without ``name`` the value is for every party. With ``name`` it is for that name only,
        in the store of the name: no other name can read it. The name does not need a
        connection. The value stays until ``remove`` or ``remove_all``.

        Each party that watches the key gets the value when its connection has room, or a
        newer one. A party that does not read delays no other party. See ``Store.put``.

        Each store has its own versions: the shared one, and the one of each name.

        Args:
            key: 1 to 65 535 bytes of UTF-8.
            body: The value. It is copied.
            name: The name that the value is for, as passed to ``serve``. Needs ``name_stores``.

        Raises:
            ValueError: A bad key, or a value or a store above its limits. With ``name``: a
                shared key, or ``NameStores.max_names`` names have a value. Without ``name``
                on a ``Server`` with ``name_stores``: a key that is not shared.
            RuntimeError: This ``Server`` has no store. With ``name``: it has no
                ``name_stores``.
            TypeError: A ``name`` that is not a ``str``.
        """
        if name is None:
            return self._shared_store(key).put(key, body)
        _check_name(name)
        limits = self._by_name(key)
        store = self._own.get(name)
        empty = store is None or not len(store)
        if empty and self._valued >= limits.max_names:
            msg = f"max_names ({limits.max_names}) names have a value"
            raise ValueError(msg)
        # Not ``store or``: an empty store is false, and the Peer of the name reads it.
        held = limits.store() if store is None else store
        version = held.put(key, body)  # a call that raises keeps nothing, also no new store
        self._own[name] = held
        if empty:
            self._valued += 1
        return version

    def remove(self, key: str, *, name: str | None = None) -> int:
        """Removes the value of ``key``. It never waits. See ``Peer.remove``.

        Without ``name`` it removes the value that every party reads. With ``name`` it removes
        the value of that name, whose watchers get "no value". For a name with no value it
        changes nothing.

        Returns:
            The version of the store after the call. With ``name`` it is the version of the
            store of that name, and 0 for a name that has no store.

        Raises:
            ValueError: A bad key. With ``name``: a shared key. Without ``name`` on a
                ``Server`` with ``name_stores``: a key that is not shared.
            RuntimeError: This ``Server`` has no store. With ``name``: it has no
                ``name_stores``.
            TypeError: A ``name`` that is not a ``str``.
        """
        if name is None:
            return self._shared_store(key).remove(key)
        _check_name(name)
        self._by_name(key)
        store = self._own.get(name)
        if store is None:
            key_size(key)
            return 0
        had = len(store)
        version = store.remove(key)
        if had and not len(store):
            self._valued -= 1
            self._release(name)
        return version

    def remove_all(self, name: str) -> int:
        """Removes every value of ``name`` and returns how many there were. It never waits.

        Call it for a name that will not come back: its values take memory until then, also
        without a connection. A watcher of that name gets "no value" for each key.

        Raises:
            RuntimeError: This ``Server`` has no ``name_stores``.
            TypeError: A ``name`` that is not a ``str``.
        """
        _check_name(name)
        if self._names is None:
            raise RuntimeError(_NO_NAMES)
        store = self._own.get(name)
        if store is None or not len(store):
            return 0
        keys = store.keys()
        for key in keys:
            store.remove(key)
        self._valued -= 1
        self._release(name)
        return len(keys)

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

    def _shared_store(self, key: str) -> Store:
        """The store that every party reads, for a ``put`` or ``remove`` without a name."""
        if self._names is not None and key not in self._shared_keys:
            key_size(key)
            msg = f"{key!r} is a key by name: pass name=, or list it in NameStores.shared_keys"
            raise ValueError(msg)
        return self._held()

    def _by_name(self, key: str) -> NameStores:
        """The limits of the name stores, for a ``put`` or ``remove`` of ``key`` with a name."""
        if self._names is None:
            raise RuntimeError(_NO_NAMES)
        if key in self._shared_keys:
            msg = f"{key!r} is a shared key: every name reads it, so it takes no name"
            raise ValueError(msg)
        return self._names

    def _release(self, name: str) -> None:
        """Drops the store of ``name`` when it has no value and no ``Peer`` reads it."""
        store = self._own.get(name)
        if store is not None and not len(store) and name not in self._parties:
            del self._own[name]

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
            peer = self._peer(name, shared)
            peer._connection_changed = self._changed_connection  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
            if of is not None and shared is not None:
                self._shared[of] = shared
            party = self._parties[name] = _Party(peer, of)
        return party

    def _peer(self, name: str, shared: Party | None) -> Peer:
        """A ``Peer`` for ``name``. With name stores its watches read the store of ``name``."""
        if self._names is None:
            return Peer(
                _party=shared,
                handlers=self._handlers,
                config=self.config,
                clock=self._clock,
                name=name,
                store=self._store,
                _room=self._room,
            )
        own = self._own.get(name)
        if own is None:
            own = self._own[name] = self._names.store()
        try:
            return Peer(
                _party=shared,
                handlers=self._handlers,
                config=self.config,
                clock=self._clock,
                name=name,
                _room=self._room,
                _values=NameView(own, self._store, self._shared_keys),
            )
        except BaseException:
            self._release(name)
            raise

    def _forget(self, name: str) -> None:
        """Drops the ``Peer`` of ``name``, and what its party shares when it was the last one."""
        party = self._parties.pop(name, None)
        self._release(name)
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
