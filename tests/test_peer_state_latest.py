"""``latest`` in ``PeerState``: a watcher and a holder with a ``Store``, bytes moved by the test.

This file has what the model of ``latest`` leaves out: more than one key and more than one
watch, the limits, bytes cut anywhere, a side that is holder and watcher, and a peer without the
values bit.
"""

from __future__ import annotations

import asyncio

import pytest

from links import HEADER, Link, frames
from rulfo import (
    CallError,
    Closed,
    Config,
    Peer,
    PeerState,
    ProtocolError,
    Ready,
    Store,
    Value,
    ValueReceived,
    WatchClosed,
    WatchEnded,
    WatchReceived,
    WatchState,
)
from rulfo.testing import memory_pair

NO_PING = Config(ping=0)
A = bytes([1]) * 16
B = bytes([2]) * 16
C = bytes([3]) * 16
WATCH, VALUE, UNWATCH = 0x10, 0x11, 0x12
LATEST = (WATCH, VALUE, UNWATCH)


def joined(store: Store, config: Config = NO_PING, watcher_config: Config = NO_PING) -> Link:
    """A watcher (``requester``) and a holder with ``store`` (``replier``), connected."""
    link = Link(PeerState(watcher_config), PeerState(config, store=store))
    link.connect()
    assert link.got == [Ready()]
    assert link.ran == [Ready()]
    link.got.clear()
    link.ran.clear()
    return link


def serve(link: Link, chunk: int = 1 << 20) -> None:
    """Moves the bytes, and lets the holder serve every due watch, as its host does."""
    link.pump(chunk)
    while link.replier.send_due():
        link.pump(chunk)


def kinds(data: bytes) -> list[int]:
    return [frame[4] for frame in frames(data) if not frame.startswith(b"RULF")]


def test_a_watch_gets_the_value_of_now_and_then_each_change() -> None:
    store = Store()
    store.put("a", b"one")
    link = joined(store)
    link.requester.watch(A, "a")
    assert link.requester.watch_state(A) == WatchState("a", None, live=False)
    link.pump()
    assert link.ran == [WatchReceived(A, "a")]
    assert (link.replier.watched, link.replier.due) == (1, 1)
    assert link.got == []  # rule 5: the WATCH makes a mark, the host sends
    serve(link)
    assert link.got == [ValueReceived(A, Value("a", b"one", 1))]
    assert link.requester.watch_state(A) == WatchState("a", Value("a", b"one", 1), live=True)
    assert link.replier.due == 0
    store.put("a", b"two")
    assert link.replier.due == 1
    assert link.replier.unsent == 0  # a put sends nothing
    serve(link)
    assert link.got[-1] == ValueReceived(A, Value("a", b"two", 2))


def test_a_key_that_never_had_a_value_is_no_value_with_the_version_of_the_store() -> None:
    store = Store()
    store.put("other", b"x")
    store.put("other", b"y")
    link = joined(store)
    link.requester.watch(A, "a")
    serve(link)
    assert link.got == [ValueReceived(A, Value("a", None, 2))]
    store.put("a", b"now")
    serve(link)
    assert link.got[-1] == ValueReceived(A, Value("a", b"now", 3))


def test_a_removed_key_is_no_value_with_a_new_version_and_the_watch_stays() -> None:
    store = Store()
    store.put("a", b"one")
    link = joined(store)
    link.requester.watch(A, "a")
    serve(link)
    store.remove("a")
    serve(link)
    store.put("a", b"again")
    serve(link)
    assert [event.value for event in link.got if isinstance(event, ValueReceived)] == [
        Value("a", b"one", 1),
        Value("a", None, 2),
        Value("a", b"again", 3),
    ]


@pytest.mark.parametrize("chunk", [1, 2, 3, 7, 31, 32, 33])
def test_a_value_arrives_however_the_bytes_are_cut(chunk: int) -> None:
    store = Store()
    body = bytes(range(256)) * 3
    store.put("a", body)
    link = joined(store)
    link.requester.watch(A, "a")
    link.requester.watch(B, "none")
    serve(link, chunk)
    assert link.ran == [WatchReceived(A, "a"), WatchReceived(B, "none")]
    assert link.got == [
        ValueReceived(A, Value("a", body, 1)),
        ValueReceived(B, Value("none", None, 1)),
    ]


def test_a_value_goes_to_the_watch_of_its_key() -> None:
    store = Store()
    link = joined(store)
    link.requester.watch(A, "a")
    link.requester.watch(B, "b")
    link.requester.watch(C, "a")  # a second watch of one key
    serve(link)
    link.got.clear()
    store.put("b", b"for b")
    assert link.replier.due == 1
    serve(link)
    assert link.got == [ValueReceived(B, Value("b", b"for b", 1))]
    store.put("a", b"for a")
    assert link.replier.due == 2
    serve(link)
    assert link.got[1:] == [
        ValueReceived(A, Value("a", b"for a", 2)),
        ValueReceived(C, Value("a", b"for a", 2)),
    ]
    store.put("unwatched", b"x")
    assert link.replier.due == 0


def test_one_mark_covers_any_number_of_changes_and_nothing_is_queued() -> None:
    store = Store()
    link = joined(store)
    link.requester.watch(A, "a")
    serve(link)
    link.got.clear()
    for number in range(1000):
        store.put("a", b"%d" % number)
        store.put("b", b"x" * 1000)
    assert link.replier.due == 1
    assert link.replier.unsent == 0
    assert link.replier.send_due()
    sent = frames(link.replier.data_to_send())
    assert [(frame[4], frame[HEADER:]) for frame in sent] == [(VALUE, b"999")]
    assert not link.replier.send_due()
    link.requester.receive(sent[0], 0)
    state = link.requester.watch_state(A)
    assert state is not None
    assert state.value == Value("a", b"999", 1999)  # the versions between were skipped


def test_marks_are_served_oldest_first_and_a_mark_that_waits_keeps_its_place() -> None:
    store = Store()
    link = joined(store)
    for watch_id, key in ((A, "a"), (B, "b"), (C, "c")):
        link.requester.watch(watch_id, key)
    serve(link)
    store.put("b", b"1")
    store.put("c", b"1")
    store.put("a", b"1")
    store.put("b", b"2")  # its mark waits already
    order: list[bytes] = []
    while link.replier.send_due():
        order += [frame[8:24] for frame in frames(link.replier.data_to_send())]
    assert order == [B, C, A]


def test_a_due_watch_with_no_higher_version_gets_no_frame_and_loses_its_mark() -> None:
    store = Store()
    store.put("a", b"one")
    link = joined(store)
    link.requester.watch(A, "a")
    serve(link)
    # A mark for a version that was sent: the store tells of the key again.
    link.replier._changed("a")  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    assert link.replier.due == 1
    assert link.replier.send_due()
    assert link.replier.unsent == 0
    assert link.replier.due == 0
    assert link.replier.watched == 1


def test_on_due_is_called_for_a_watch_and_for_a_change_of_a_watched_key() -> None:
    store = Store()
    calls: list[int] = []
    holder = PeerState(NO_PING, store=store, on_due=lambda: calls.append(holder.due))
    link = Link(PeerState(NO_PING), holder)
    link.connect()
    store.put("a", b"early")
    link.requester.watch(A, "a")
    link.pump()
    assert calls == [1]  # rule 5: the WATCH made a mark
    store.put("b", b"x")
    assert calls == [1]
    store.put("a", b"1")
    store.put("a", b"2")
    assert calls == [1, 1, 1]


def test_a_reconnect_sends_the_watch_again_and_the_value_is_not_live_until_it_comes() -> None:
    store = Store()
    store.put("a", b"one")
    link = joined(store)
    link.requester.watch(A, "a")
    serve(link)
    link.disconnect()
    kept = WatchState("a", Value("a", b"one", 1), live=False)
    assert link.requester.watch_state(A) == kept
    assert (link.replier.watched, link.replier.due) == (0, 0)
    store.put("a", b"missed")
    assert link.replier.due == 0  # rule 4: nothing is kept of a watch after its connection
    link.got.clear()
    link.ran.clear()
    link.connect()
    assert link.ran == [Ready(), WatchReceived(A, "a")]  # sent again, with no call
    assert link.got == [Ready()]
    assert link.requester.watch_state(A) == kept
    serve(link)
    assert link.got[-1] == ValueReceived(A, Value("a", b"missed", 2))
    assert link.requester.watch_state(A) == WatchState("a", Value("a", b"missed", 2), live=True)


def test_the_first_value_of_a_connection_is_taken_with_the_same_version() -> None:
    store = Store()
    store.put("a", b"one")
    link = joined(store)
    link.requester.watch(A, "a")
    serve(link)
    link.disconnect()
    link.got.clear()
    link.connect()
    serve(link)
    assert link.got == [Ready(), ValueReceived(A, Value("a", b"one", 1))]
    state = link.requester.watch_state(A)
    assert state is not None
    assert state.live


def test_a_new_holder_with_an_empty_store_gives_a_lower_version() -> None:
    store = Store()
    for _ in range(5):
        store.put("a", b"old")
    link = joined(store)
    link.requester.watch(A, "a")
    serve(link)
    link.disconnect()
    fresh = Store()
    fresh.put("a", b"new")
    link.replier = PeerState(NO_PING, store=fresh)
    link.connect()
    serve(link)
    assert link.requester.watch_state(A) == WatchState("a", Value("a", b"new", 1), live=True)


def test_a_watch_above_max_watched_is_refused_by_the_core_and_is_over_for_good() -> None:
    store = Store()
    link = joined(store, Config(ping=0, max_watched=1))
    link.requester.watch(A, "a")
    link.requester.watch(B, "b")
    wire = link.requester.data_to_send()
    assert link.replier.receive(wire, 0) == [WatchReceived(A, "a")]  # no event for B
    refusal = frames(link.replier.data_to_send())
    assert [(frame[4], frame[5], frame[8:24]) for frame in refusal] == [(VALUE, 0x02, B)]
    assert link.requester.receive(refusal[0], 0) == [WatchEnded(B)]
    assert link.requester.watch_state(B) is None
    assert link.requester.open_watches == 1
    link.disconnect()
    link.ran.clear()
    link.connect()
    assert link.ran == [Ready(), WatchReceived(A, "a")]  # rule 13: B is not sent again


def test_the_holder_can_refuse_a_watch_after_it_sent_values() -> None:
    store = Store()
    store.put("a", b"one")
    link = joined(store)
    link.requester.watch(A, "a")
    serve(link)
    store.put("a", b"two")
    link.replier.refuse_watch(A)
    assert (link.replier.watched, link.replier.due) == (0, 0)
    link.replier.refuse_watch(A)  # not kept: nothing
    link.replier.refuse_watch(B)
    serve(link)
    assert link.got == [ValueReceived(A, Value("a", b"one", 1)), WatchEnded(A)]
    assert link.requester.watch_state(A) is None
    assert link.requester.idle
    store.put("a", b"three")
    assert link.replier.due == 0


def test_unwatch_tells_the_holder_and_drops_a_value_that_is_on_the_way() -> None:
    store = Store()
    store.put("a", b"one")
    link = joined(store)
    link.requester.watch(A, "a")
    link.pump()
    assert link.replier.send_due()
    on_the_way = link.replier.data_to_send()
    link.requester.unwatch(A)
    assert link.requester.watch_state(A) is None
    assert kinds(link.requester.data_to_send()) == [UNWATCH]
    assert link.requester.receive(on_the_way, 0) == []  # rule 14
    link.requester.unwatch(A)  # not open: nothing
    assert link.requester.unsent == 0


def test_unwatch_frees_what_the_holder_kept() -> None:
    store = Store()
    link = joined(store)
    link.requester.watch(A, "a")
    link.requester.watch(B, "a")
    serve(link)
    link.ran.clear()
    link.requester.unwatch(A)
    serve(link)
    assert link.ran == [WatchClosed(A)]
    assert link.replier.watched == 1
    store.put("a", b"x")
    assert link.replier.due == 1  # B still watches the key
    link.requester.unwatch(B)
    serve(link)
    assert (link.replier.watched, link.replier.due) == (0, 0)
    store.put("a", b"y")
    assert link.replier.due == 0
    assert not store._listeners  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


def test_unwatch_without_a_connection_sends_nothing_now_or_later() -> None:
    store = Store()
    link = Link(PeerState(NO_PING), PeerState(NO_PING, store=store))
    link.requester.watch(A, "a")  # recorded
    assert link.requester.open_watches == 1
    assert not link.requester.idle
    link.requester.unwatch(A)
    assert link.requester.idle
    link.connect()
    assert link.ran == [Ready()]
    assert link.replier.watched == 0


def test_a_watch_made_without_a_connection_is_sent_on_the_first_one() -> None:
    store = Store()
    store.put("a", b"one")
    link = Link(PeerState(NO_PING), PeerState(NO_PING, store=store))
    link.requester.watch(A, "a")
    assert link.requester.unsent == 0
    link.connect()
    serve(link)
    assert link.got == [Ready(), ValueReceived(A, Value("a", b"one", 1))]


def test_the_limits_and_the_bad_calls_of_a_watcher() -> None:
    watcher = PeerState(Config(ping=0, max_watches=2))
    watcher.watch(A, "a")
    with pytest.raises(CallError, match="RF_ERR_STATE"):
        watcher.watch(A, "other")
    watcher.watch(B, "a")
    with pytest.raises(CallError, match="RF_ERR_FULL"):
        watcher.watch(C, "a")
    watcher.unwatch(B)
    for key in ("", "k" * 65536):
        with pytest.raises(ValueError, match="RF_ERR_KEY"):
            watcher.watch(C, key)
    with pytest.raises(ValueError, match="16 bytes"):
        watcher.watch(b"short", "a")
    assert watcher.open_watches == 1
    watcher.watch(C, "a")
    assert watcher.open_watches == 2


def test_64_watches_are_open_by_default_and_the_next_one_is_refused() -> None:
    store = Store()
    link = joined(store)
    for number in range(64):
        link.requester.watch(bytes([number]) * 16, f"key/{number}")
    with pytest.raises(CallError, match="RF_ERR_FULL"):
        link.requester.watch(bytes([64]) * 16, "one more")
    serve(link)
    assert link.replier.watched == 64
    assert len(link.got) == 64
    store.put("key/63", b"last")
    serve(link)
    assert link.got[-1] == ValueReceived(bytes([63]) * 16, Value("key/63", b"last", 1))


def test_a_side_without_a_store_has_no_values_bit_and_one_with_a_store_has_it() -> None:
    plain, holder, none_kept = (
        PeerState(),
        PeerState(store=Store()),
        PeerState(Config(max_watched=0), store=Store()),
    )
    for peer in (plain, holder, none_kept):
        peer.connected(0)
    # The capabilities are the 2 bytes at offset 6 of the preface. Bit 2: this peer holds values.
    assert plain.data_to_send()[6] & 0x04 == 0
    assert holder.data_to_send()[6] & 0x04 == 0x04
    assert none_kept.data_to_send()[6] & 0x04 == 0


def test_a_peer_without_the_values_bit_gets_no_watch_frame() -> None:
    """A 0.1.21 peer closes the connection on kinds 0x10 to 0x12: none is written to it."""
    link = Link(PeerState(NO_PING), PeerState(NO_PING))  # no store: as a peer of 0.1.21
    link.requester.connected(0)
    link.replier.connected(0)
    sent = bytearray()
    for _ in range(3):
        to_replier = link.requester.data_to_send()
        sent += to_replier
        link.ran += link.replier.receive(to_replier, 0)
        link.got += link.requester.receive(link.replier.data_to_send(), 0)
    link.requester.watch(A, "a")
    link.requester.poll(0)
    link.requester.unwatch(A)
    link.requester.watch(B, "b")
    sent += link.requester.data_to_send()
    assert link.requester.ready
    assert not set(kinds(bytes(sent))) & set(LATEST)
    assert link.requester.watch_state(B) == WatchState("b", None, live=False)
    link.disconnect()
    store = Store()
    store.put("b", b"here")
    link.replier = PeerState(NO_PING, store=store)  # the party came back with a newer version
    link.connect()
    serve(link)
    assert link.requester.watch_state(B) == WatchState("b", Value("b", b"here", 1), live=True)


def test_a_watch_frame_to_a_side_without_a_store_is_a_protocol_error() -> None:
    source = joined(Store())
    source.requester.watch(A, "a")
    watch_frame = source.requester.data_to_send()
    link = Link(PeerState(NO_PING), PeerState(NO_PING))
    link.connect()
    assert link.replier.receive(watch_frame, 0) == [Closed("RF_ERR_KIND")]
    assert not link.replier.ready


def test_a_side_can_hold_values_and_watch_at_once() -> None:
    left_store, right_store = Store(), Store()
    left_store.put("from/left", b"l")
    right_store.put("from/right", b"r")
    link = Link(PeerState(NO_PING, store=left_store), PeerState(NO_PING, store=right_store))
    link.connect()
    link.requester.watch(A, "from/right")
    link.replier.watch(A, "from/left")  # the same id in the other direction is another watch
    link.pump()
    while link.requester.send_due() or link.replier.send_due():
        link.pump()
    assert link.got[-1] == ValueReceived(A, Value("from/right", b"r", 1))
    assert link.ran[-1] == ValueReceived(A, Value("from/left", b"l", 1))
    assert (link.requester.watched, link.replier.watched) == (1, 1)


def test_a_value_above_max_value_closes_the_connection() -> None:
    store = Store()
    store.put("a", b"12345")
    link = joined(store, watcher_config=Config(ping=0, max_value=4))
    link.requester.watch(A, "a")
    link.pump()
    assert link.replier.send_due()
    value = link.replier.data_to_send()
    more = value  # bytes after the bad frame are not read
    assert link.requester.receive(value + more, 0) == [Closed("RF_ERR_LENGTH")]
    assert not link.requester.ready
    assert link.requester.receive(more, 0) == []
    assert link.requester.watch_state(A) == WatchState("a", None, live=False)
    link.disconnect()
    store.put("a", b"1234")
    link.got.clear()
    link.connect()
    serve(link)
    assert link.got[-1] == ValueReceived(A, Value("a", b"1234", 2))


def test_a_value_of_exactly_max_value_is_taken() -> None:
    store = Store()
    store.put("a", b"1234")
    link = joined(store, watcher_config=Config(ping=0, max_value=4))
    link.requester.watch(A, "a")
    serve(link)
    assert link.got == [ValueReceived(A, Value("a", b"1234", 1))]


def test_a_store_whose_values_do_not_fit_a_frame_is_refused() -> None:
    with pytest.raises(ValueError, match="max_value"):
        PeerState(Config(max_length=1024), store=Store(max_value=1025))
    PeerState(Config(max_length=1024), store=Store(max_value=1024))
    with pytest.raises(ValueError, match="max_value"):
        PeerState(Config(max_value=-1))
    with pytest.raises(ValueError, match="out of range"):
        PeerState(Config(max_watches=-1))


def test_a_protocol_error_marks_the_values_as_not_live_and_forgets_the_watches() -> None:
    left_store = Store()
    left_store.put("a", b"x")
    right_store = Store()
    link = Link(PeerState(NO_PING, store=right_store), PeerState(NO_PING, store=left_store))
    link.connect()
    link.requester.watch(A, "a")
    link.replier.watch(B, "b")
    link.pump()
    while link.requester.send_due() or link.replier.send_due():
        link.pump()
    state = link.requester.watch_state(A)
    assert state is not None
    assert state.live
    assert link.requester.watched == 1
    assert link.requester.receive(b"\xff" * 32, 0) == [Closed("RF_ERR_LENGTH")]
    assert link.requester.watch_state(A) == WatchState("a", Value("a", b"x", 1), live=False)
    assert (link.requester.watched, link.requester.due) == (0, 0)
    right_store.put("b", b"y")
    assert link.requester.due == 0
    assert not link.requester.send_due()


def test_a_second_watch_with_a_watched_id_closes_the_connection() -> None:
    source = joined(Store())
    source.requester.watch(A, "a")
    watch_frame = source.requester.data_to_send()
    link = joined(Store())
    assert link.replier.receive(watch_frame, 0) == [WatchReceived(A, "a")]
    assert link.replier.receive(watch_frame, 0) == [Closed("RF_ERR_WATCH")]
    assert link.replier.watched == 0


def test_a_dropped_object_with_a_connection_stays_in_the_store_until_disconnected() -> None:
    """The store keeps a ``PeerState`` that has watches: ``disconnected`` lets it go."""
    store = Store()
    link = joined(store)
    link.requester.watch(A, "a")
    link.pump()
    assert store._listeners  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    link.replier.disconnected()
    assert not store._listeners  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    link.replier.connected(0)  # a connection that replaces another does the same
    assert link.replier.watched == 0


def test_a_peer_has_no_latest_yet_it_announces_no_bit_and_refuses_a_watch() -> None:
    """Until ``Peer`` has ``put`` and ``watch``, it behaves as 0.1.21 toward a watcher."""
    source = joined(Store())
    source.requester.watch(B, "a")
    watch_frame = source.requester.data_to_send()

    async def scenario() -> None:
        mine, theirs = memory_pair()
        peer = Peer(config=NO_PING)
        serving = asyncio.create_task(peer.serve(mine))
        other = PeerState(NO_PING)
        other.connected(0)
        other.watch(A, "a")
        received, sent = bytearray(), bytearray()
        while not other.ready:
            if data := other.data_to_send():
                sent += data
                await theirs.send(data)
            data = await theirs.recv()
            received += data
            other.receive(data, 0)
        if data := other.data_to_send():  # its CLOCK, when both frames of the peer came at once
            sent += data
            await theirs.send(data)
        assert received[6] & 0x04 == 0
        assert not set(kinds(bytes(sent))) & set(LATEST)
        assert not set(kinds(bytes(received))) & set(LATEST)
        await theirs.send(watch_frame)
        with pytest.raises(ProtocolError, match="RF_ERR_KIND"):
            await serving
        await peer.aclose()

    async def limited() -> None:
        async with asyncio.timeout(10):
            await scenario()

    asyncio.run(limited())
