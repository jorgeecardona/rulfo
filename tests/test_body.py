"""``PeerState`` sends a ``Body`` in chunks and takes one: resume, limits, stop, deadline."""

from __future__ import annotations

from pathlib import Path

import pytest

from links import ID, Link
from rulfo import (
    Body,
    BodyChanged,
    CallError,
    Config,
    Ended,
    Event,
    Failed,
    Outcome,
    PeerState,
    RequestReceived,
)

CHUNK = 4096
SIZE = 10 * CHUNK + 17
BODY = bytes(index % 251 for index in range(SIZE))
ON = Config(ping=0, max_bodies=2, chunk=CHUNK, max_body=SIZE, body_bytes=2 * SIZE)


def link_of(sender: Config = ON, receiver: Config = ON) -> Link:
    return Link(PeerState(sender), PeerState(receiver))


def drive(link: Link, stop_after: int | None = None) -> int:
    """Sends chunks and moves bytes until nothing goes on. Returns the chunks sent."""
    sent = 0
    while True:
        link.pump()
        assert link.replier.held_bytes <= link.replier.config.body_bytes
        progress = False
        while link.requester.send_chunk(link.now):
            sent += 1
            progress = True
            if stop_after is not None and sent >= stop_after:
                link.pump()
                return sent
        if not progress:
            return sent


def requests(events: list[Event]) -> list[RequestReceived]:
    return [event for event in events if isinstance(event, RequestReceived)]


def test_a_body_in_chunks_arrives_whole_and_once() -> None:
    link = link_of()
    link.connect()
    link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    assert drive(link) == 11
    assert requests(link.ran) == [RequestReceived(ID, "op", BODY, 1000, repeat=False)]
    assert link.replier.held_bytes == SIZE  # until the handler ends
    link.replier.end(ID)
    link.pump()
    assert link.got[-1] == Ended(ID, Outcome.COMPLETED, 0)
    assert link.replier.held_bytes == 0
    assert link.requester.open_bytes == 0


def test_an_open_request_counts_its_offer_and_not_its_body() -> None:
    link = link_of()
    link.connect()
    link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    assert link.requester.open_bytes == 32 + 2 + 16


def test_after_a_cut_the_body_goes_on_from_what_the_other_side_holds() -> None:
    link = link_of()
    link.connect()
    link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    assert drive(link, stop_after=4) == 4
    assert not requests(link.ran)
    link.disconnect()
    link.connect()
    assert drive(link) == 7  # 11 chunks, 4 of them were taken
    assert len(requests(link.ran)) == 1
    assert requests(link.ran)[0].body == BODY
    assert requests(link.ran)[0].repeat


def test_a_receiver_that_restarted_asks_for_the_body_from_its_first_byte() -> None:
    link = link_of()
    link.connect()
    link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    assert drive(link, stop_after=4) == 4
    link.requester.disconnected()
    link.replier = PeerState(ON)
    link.connect()
    assert drive(link) == 11
    assert requests(link.ran)[-1].body == BODY


def test_two_bodies_take_turns() -> None:
    link = link_of()
    link.connect()
    other = bytes(reversed(BODY))
    link.requester.request(ID, "one", Body.of(BODY), 1000, 0)
    link.requester.request(b"\x01" * 16, "two", Body.of(other), 1000, 0)
    assert drive(link, stop_after=4) == 4
    held = link.replier._ids.held  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    assert sorted(len(part.data) for part in held.values()) == [2 * CHUNK, 2 * CHUNK]
    drive(link)
    assert {event.key: event.body for event in requests(link.ran)} == {"one": BODY, "two": other}


def test_a_body_above_max_body_is_refused_as_too_large() -> None:
    link = link_of(receiver=Config(ping=0, max_bodies=2, max_body=SIZE - 1))
    link.connect()
    link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    assert drive(link) == 0
    assert link.got[-1] == Ended(ID, Outcome.BUSY, 0, too_large=True)
    assert not requests(link.ran)
    assert link.replier.held_bytes == 0


def test_a_body_that_does_not_fit_the_room_is_refused_as_busy_and_takes_none() -> None:
    link = link_of(receiver=Config(ping=0, max_bodies=2, body_bytes=SIZE + 5))
    link.connect()
    link.requester.request(ID, "one", Body.of(BODY), 1000, 0)
    link.requester.request(b"\x01" * 16, "two", Body.of(BODY), 1000, 0)
    drive(link)
    assert [event.key for event in requests(link.ran)] == ["one"]
    assert link.got[-1] == Ended(b"\x01" * 16, Outcome.BUSY, 0, too_large=False)
    assert link.replier.held_bytes == SIZE
    link.replier.end(ID)
    assert link.replier.held_bytes == 0
    link.requester.request(b"\x02" * 16, "three", Body.of(BODY), 1000, 0)
    drive(link)
    assert [event.key for event in requests(link.ran)] == ["one", "three"]


def test_the_handler_that_refuses_gives_the_room_back() -> None:
    link = link_of()
    link.connect()
    link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    drive(link)
    link.replier.refuse(ID, no_handler=True)
    link.pump()
    assert link.got[-1] == Ended(ID, Outcome.UNROUTABLE, 0)
    assert link.replier.held_bytes == 0


def test_a_stop_before_the_last_byte_drops_what_was_held() -> None:
    link = link_of()
    link.connect()
    link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    assert drive(link, stop_after=3) == 3
    assert link.replier.held_bytes == SIZE
    link.requester.abandon(ID, stop=True)
    link.pump()
    assert link.replier.held_bytes == 0
    assert not requests(link.ran)
    assert link.replier.idle


def test_the_deadline_drops_what_was_held_without_a_connection() -> None:
    link = link_of()
    link.connect()
    link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    drive(link, stop_after=3)
    link.disconnect()
    assert not link.replier.idle
    link.now = 1001
    link.replier.poll(link.now)
    assert link.replier.held_bytes == 0
    assert link.replier.idle


def test_a_body_needs_max_bodies_on_the_sending_side() -> None:
    link = link_of(sender=Config(ping=0))
    with pytest.raises(CallError, match="max_bodies"):
        link.requester.request(ID, "op", Body.of(BODY), 1000, 0)


def test_a_connected_side_that_takes_no_chunks_fails_the_call() -> None:
    link = link_of(receiver=Config(ping=0))
    link.connect()
    with pytest.raises(CallError, match="takes no bodies in chunks"):
        link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    assert link.requester.open_requests == 0


def test_a_reconnect_to_a_side_that_takes_no_chunks_closes_the_request() -> None:
    link = link_of()
    link.connect()
    link.requester.request(ID, "op", Body.of(BODY), 1000, 0)
    drive(link, stop_after=2)
    link.disconnect()
    link.replier = PeerState(Config(ping=0))
    link.connect()
    assert Failed(ID, "the other side takes no bodies in chunks") in link.got
    assert link.requester.open_requests == 0


def test_a_file_body_is_read_one_chunk_at_a_time(tmp_path: Path) -> None:
    path = tmp_path / "weights"
    path.write_bytes(BODY)
    link = link_of()
    link.connect()
    link.requester.request(ID, "op", Body.file(path), 1000, 0)
    assert drive(link) == 11
    assert requests(link.ran)[0].body == BODY


def test_a_file_that_changes_fails_with_body_changed(tmp_path: Path) -> None:
    path = tmp_path / "weights"
    path.write_bytes(BODY)
    body = Body.file(path)
    path.write_bytes(BODY + b"!")
    with pytest.raises(BodyChanged):
        body.read(0, 10)


def test_a_body_is_not_empty_and_a_memoryview_is_read_only() -> None:
    with pytest.raises(ValueError, match="at least one byte"):
        Body.of(b"")
    with pytest.raises(ValueError, match="read-only"):
        Body.of(memoryview(bytearray(b"abc")))
    assert Body.of(memoryview(b"abc")).read(1, 2) == b"bc"
    assert Body.of(b"abc").tag != Body.of(b"abc").tag


def test_a_config_out_of_range_is_refused() -> None:
    with pytest.raises(ValueError, match="chunk"):
        PeerState(Config(chunk=0))
    with pytest.raises(ValueError, match="max_bodies"):
        PeerState(Config(max_bodies=-1))
