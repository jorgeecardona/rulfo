"""``udp_hold`` and ``udp_watch``: ``LatestState`` on an asyncio UDP socket."""

from __future__ import annotations

import asyncio
import os
import socket
import time
from typing import Self

from rulfo._peer import boot_clock
from rulfo._state import Address, LatestState
from rulfo._store import Store
from rulfo._types import CallError, Config, Event, Value, ValueReceived, WatchEnded

_ID_SIZE = 16


def _wall_clock() -> int:
    """Microseconds of the wall clock: the start of a holder and the session of a watcher."""
    return time.time_ns() // 1000


class _Endpoint(asyncio.DatagramProtocol):
    """Moves datagrams between a socket and a ``LatestState``, and calls ``poll`` in time."""

    def __init__(self) -> None:
        self.state: LatestState
        self._transport: asyncio.DatagramTransport | None = None
        self._loop = asyncio.get_running_loop()
        self._timer: asyncio.TimerHandle | None = None
        self.changed = asyncio.Event()

    async def open(self, local: Address, family: int) -> None:
        transport, _ = await self._loop.create_datagram_endpoint(
            lambda: self, local_addr=local[:2], family=family
        )
        self._transport = transport

    @property
    def address(self) -> Address:
        """The address the socket is bound to."""
        assert self._transport is not None  # noqa: S101
        return self._transport.get_extra_info("sockname")

    def datagram_received(self, data: bytes, addr: Address) -> None:
        self._take(self.state.receive(data, addr, boot_clock()))
        self.step()

    def error_received(self, exc: Exception) -> None:
        """An ICMP error or a full buffer: a lost datagram, which the protocol sends again."""

    def step(self) -> None:
        """Does what is due, sends what waits and sets the timer for the next call."""
        transport = self._transport
        if transport is None:
            return
        now = boot_clock()
        self._take(self.state.poll(now))
        for data, address in self.state.datagrams_to_send():
            transport.sendto(data, address)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        due = self.state.next_time()
        if due is not None:
            self._timer = self._loop.call_later(max(due - now, 1) / 1000, self.step)

    def due(self) -> None:
        """``on_due`` of the state: a value of the store changed."""
        self._loop.call_soon(self.step)

    def _take(self, events: list[Event]) -> None:
        if events:
            for event in events:
                self.on_event(event)
            self.changed.set()
            self.changed = asyncio.Event()

    def on_event(self, event: Event) -> None:
        """An event of the state. The holder side has none."""

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        if self._transport is not None:
            self._transport.close()
            self._transport = None


class UdpHolder:
    """The values of a ``Store``, served over UDP. Made by ``udp_hold``."""

    def __init__(self, endpoint: _Endpoint) -> None:
        self._endpoint = endpoint

    @property
    def address(self) -> Address:
        """The address the socket is bound to. With port 0 it names the port that was taken."""
        return self._endpoint.address

    async def aclose(self) -> None:
        """Closes the socket. Watchers see the values stop being live."""
        self._endpoint.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()


async def udp_hold(
    address: tuple[str, int], store: Store, config: Config | None = None
) -> UdpHolder:
    """Serves the values of ``store`` on the UDP ``address``.

    Call ``store.put`` and ``store.remove`` as usual: each change is sent to the watchers.
    The datagrams are not encrypted and not authenticated: use a network that you trust.

    Args:
        address: Host and port to bind. Port 0 takes a free port.
        store: The values. Its ``max_value`` is at most 1152 bytes.
        config: ``max_watched`` and ``silence``.

    Raises:
        ValueError: ``store.max_value`` is above one datagram.
        OSError: The address cannot be bound.
    """
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(address[0], address[1], type=socket.SOCK_DGRAM)
    family, *_, local = found[0]
    endpoint = _Endpoint()
    endpoint.state = LatestState(_wall_clock(), config, store=store, on_due=endpoint.due)
    await endpoint.open(local, family)
    return UdpHolder(endpoint)


class _Watching(_Endpoint):
    def __init__(self) -> None:
        super().__init__()
        self.value: Value | None = None
        self.arrived = 0
        self.failure: CallError | None = None

    def on_event(self, event: Event) -> None:
        if isinstance(event, ValueReceived):
            self.value = event.value
            self.arrived += 1
        elif isinstance(event, WatchEnded):
            self.failure = CallError("the other side refused the watch")


class UdpWatch:
    """The newest value of one key of a holder. Made by ``udp_watch``.

    It keeps one value: a newer one replaces it, read or not. ``async for`` gives each value
    that arrives, starting with the one it has. A loop that is slow gets the newest value next
    and none of those in between. Use one loop for one ``UdpWatch``.
    """

    def __init__(self, endpoint: _Watching, watch_id: bytes, key: str) -> None:
        self._endpoint = endpoint
        self._id = watch_id
        self._key = key
        self._given = 0

    @property
    def key(self) -> str:
        """The key that is watched."""
        return self._key

    @property
    def value(self) -> Value | None:
        """The newest value that arrived. None before the first one. It stays after ``aclose``."""
        return self._endpoint.value

    @property
    def live(self) -> bool:
        """Whether the holder said within ``Config.silence`` what this watcher has.

        True does not say that the holder has no newer value.
        """
        state = self._endpoint.state.watch_state(self._id)
        return state is not None and state.live

    async def get(self) -> Value:
        """Returns the value when it is live: at once, or after the next one arrived.

        It has no timeout: limit the wait with ``asyncio.timeout``.

        Raises:
            CallError: The holder refused the watch, or ``aclose`` was called.
        """
        while True:
            if self.value is not None and self.live:
                return self.value
            await self._wait()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Value:
        while True:
            if (
                self._endpoint.state.watch_state(self._id) is None
                and self._endpoint.failure is None
            ):
                raise StopAsyncIteration
            if self.value is not None and self._endpoint.arrived != self._given:
                self._given = self._endpoint.arrived
                return self.value
            await self._wait()

    async def _wait(self) -> None:
        endpoint = self._endpoint
        if endpoint.failure is not None:
            raise endpoint.failure
        if endpoint.state.watch_state(self._id) is None:
            msg = "the watch is closed"
            raise CallError(msg)
        await endpoint.changed.wait()

    async def aclose(self) -> None:
        """Ends the watch, sends one UNWATCH and closes the socket. A second call does nothing."""
        endpoint = self._endpoint
        if endpoint.state.watch_state(self._id) is not None:
            endpoint.state.unwatch(self._id)
            endpoint.step()
        endpoint.close()
        endpoint.changed.set()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()


async def udp_watch(address: tuple[str, int], key: str, config: Config | None = None) -> UdpWatch:
    """Watches ``key`` of the holder at the UDP ``address``. It does not wait for a value.

    The first datagram goes now, and one more each second (rules N5 and N8), so the holder can
    start later or restart. The datagrams are not encrypted and not authenticated.

    Args:
        address: Host and port of the holder. The host is resolved once, here.
        key: 1 to 1152 bytes of UTF-8.
        config: ``silence``: how long a value stays live without a word from the holder.

    Raises:
        ValueError: A key that does not fit in one datagram.
        OSError: The host cannot be resolved, or no socket can be opened.
    """
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(address[0], address[1], type=socket.SOCK_DGRAM)
    family, *_, remote = found[0]
    endpoint = _Watching()
    endpoint.state = LatestState(_wall_clock(), config, on_due=endpoint.due)
    await endpoint.open(("::" if family == socket.AF_INET6 else "0.0.0.0", 0), family)  # noqa: S104
    watch_id = os.urandom(_ID_SIZE)  # never used again
    try:
        endpoint.state.watch(watch_id, key, remote, boot_clock(), session=_wall_clock())
    except Exception:
        endpoint.close()
        raise
    endpoint.step()
    return UdpWatch(endpoint, watch_id, key)
