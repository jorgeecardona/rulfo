"""``latest`` over UDP: rules N7 and N8 with a fake clock, then real sockets on localhost."""

from __future__ import annotations

import asyncio

import pytest

from rulfo import (
    CallError,
    Config,
    LatestState,
    Store,
    udp_hold,
    udp_watch,
)

HOLDER = ("holder",)
WATCHER = ("watcher",)
ID = bytes(range(16))


def _pair(config: Config | None = None) -> tuple[LatestState, LatestState, Store]:
    """A holder and a watcher that proved its address, both up to date at time 0."""
    store = Store(max_value=1152)
    holder = LatestState(100, config, store=store)
    watcher = LatestState(100, config)
    store.put("k", b"1")
    watcher.watch(ID, "k", HOLDER, 0, session=1)
    for _ in range(3):
        for data, _address in watcher.datagrams_to_send():
            holder.receive(data, WATCHER, 0)
        for data, _address in holder.datagrams_to_send():
            watcher.receive(data, HOLDER, 0)
    return holder, watcher, store


def _sends(state: LatestState, now: int) -> int:
    state.poll(now)
    return len(state.datagrams_to_send())


def test_a_lost_value_is_sent_again_after_50_ms_doubling_to_1_s_at_most_8_times() -> None:
    holder, _watcher, store = _pair()
    store.put("k", b"2")
    assert holder.next_time() == 0
    assert _sends(holder, 0) == 1
    times: list[int] = []
    while (due := holder.next_time()) is not None and due < 30_000:
        assert _sends(holder, due - 1) == 0
        assert _sends(holder, due) == 1
        times.append(due)
    assert times == [50, 150, 350, 750, 1550, 2550, 3550, 4550]


def test_the_watcher_sends_its_watch_every_second() -> None:
    _holder, watcher, _store = _pair()
    assert _sends(watcher, 999) == 0
    assert _sends(watcher, 1000) == 1
    assert _sends(watcher, 1999) == 0
    assert _sends(watcher, 2000) == 1


def test_a_value_is_live_while_the_holder_spoke_within_silence() -> None:
    _holder, watcher, _store = _pair(Config(silence=3))
    watcher.poll(2999)
    state = watcher.watch_state(ID)
    assert state is not None
    assert state.live
    watcher.poll(3000)
    state = watcher.watch_state(ID)
    assert state is not None
    assert not state.live
    assert state.value is not None


def test_a_holder_forgets_a_watch_that_sent_nothing_for_silence() -> None:
    holder, _watcher, store = _pair(Config(silence=3))
    holder.poll(3000)
    store.put("k", b"2")
    assert _sends(holder, 3001) == 0
    assert holder.next_time() is None


def test_a_holder_refuses_a_watch_above_max_watched() -> None:
    holder, watcher, _store = _pair(Config(max_watched=1))
    other = LatestState(100)
    other.watch(bytes(16), "k", HOLDER, 0, session=1)
    [(data, _)] = other.datagrams_to_send()
    holder.receive(data, ("other",), 0)
    [(answer, address)] = holder.datagrams_to_send()
    assert address == ("other",)
    other.receive(answer, HOLDER, 0)
    assert other.watch_state(bytes(16)) is None
    assert watcher.watch_state(ID) is not None


def test_a_watcher_over_udp_gets_the_value_and_each_newer_one() -> None:
    asyncio.run(_a_watcher_over_udp_gets_the_value_and_each_newer_one())


async def _a_watcher_over_udp_gets_the_value_and_each_newer_one() -> None:
    store = Store(max_value=1152)
    store.put("k", b"1")
    async with asyncio.timeout(10), await udp_hold(("127.0.0.1", 0), store) as holder:
        async with await udp_watch(("127.0.0.1", holder.address[1]), "k") as watch:
            assert (await watch.get()).body == b"1"
            assert (await anext(watch)).body == b"1"
            store.put("k", b"2")
            assert (await anext(watch)).body == b"2"
            store.remove("k")
            assert (await anext(watch)).body is None
            assert watch.live
        with pytest.raises(StopAsyncIteration):
            await anext(watch)
        with pytest.raises(CallError):
            await watch.get()


class _Lossy(asyncio.DatagramProtocol):
    """A relay between a watcher and a holder that drops the first ``drop`` datagrams each way."""

    def __init__(self, holder: tuple[str, int], drop: int) -> None:
        self.holder = holder
        self.drop = {True: drop, False: drop}
        self.watcher: tuple[str, int] | None = None
        self.transport: asyncio.DatagramTransport

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:  # type: ignore[override]
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        from_holder = addr == self.holder
        if not from_holder:
            self.watcher = addr
        if self.drop[from_holder]:
            self.drop[from_holder] -= 1
            return
        target = self.watcher if from_holder else self.holder
        assert target is not None
        self.transport.sendto(data, target)


def test_a_value_arrives_over_udp_that_loses_datagrams() -> None:
    asyncio.run(_a_value_arrives_over_udp_that_loses_datagrams())


async def _a_value_arrives_over_udp_that_loses_datagrams() -> None:
    store = Store(max_value=1152)
    store.put("k", b"1")
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(20), await udp_hold(("127.0.0.1", 0), store) as holder:
        address = ("127.0.0.1", holder.address[1])
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _Lossy(address, 2), local_addr=("127.0.0.1", 0)
        )
        try:
            relay = transport.get_extra_info("sockname")
            async with await udp_watch(relay, "k") as watch:
                assert (await watch.get()).body == b"1"
        finally:
            transport.close()


def test_a_store_for_udp_holds_values_of_one_datagram() -> None:
    asyncio.run(_a_store_for_udp_holds_values_of_one_datagram())


async def _a_store_for_udp_holds_values_of_one_datagram() -> None:
    with pytest.raises(ValueError, match="1152"):
        await udp_hold(("127.0.0.1", 0), Store())
