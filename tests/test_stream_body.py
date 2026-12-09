"""``PeerState`` sends a streamed body and reads it: pieces, pace, early end, cut, stop, limits."""

from __future__ import annotations

import pytest

from links import ID, Link
from rulfo import (
    BodyAcked,
    CallError,
    Config,
    Ended,
    Event,
    Outcome,
    PeerState,
    PieceReceived,
    RequestReceived,
    StopReceived,
)

CHUNK = 4096
MIB = 1024 * 1024
ON = Config(ping=0, max_bodies=2, chunk=CHUNK, body_bytes=4 * MIB)


def link_of(sender: Config = ON, receiver: Config = ON) -> Link:
    return Link(PeerState(sender), PeerState(receiver))


def drive(link: Link) -> int:
    """Sends what can go and moves the bytes, until nothing goes on. Returns the chunks sent."""
    sent = 0
    while True:
        link.pump()
        progress = False
        while link.requester.send_chunk(link.now):
            sent += 1
            progress = True
        if not progress:
            return sent


def read_all(link: Link) -> bytes:
    """What the handler takes now."""
    data = b""
    while (piece := link.replier.take_piece(ID)) is not None:
        data += piece
    link.pump()
    return data


def started(link: Link) -> None:
    link.connect()
    link.requester.request_stream(ID, "listen", 1000, 0)
    link.pump()


def events_of(events: list[Event], kind: type) -> list[Event]:
    return [event for event in events if isinstance(event, kind)]


def test_the_handler_runs_from_the_offer_and_reads_the_pieces_in_order() -> None:
    link = link_of()
    started(link)
    assert events_of(link.ran, RequestReceived) == [
        RequestReceived(ID, "listen", b"", 1000, repeat=False, stream=True)
    ]
    assert link.replier.stream_over(ID) is None
    for number in range(3):
        link.requester.stream_write(ID, bytes([number]) * 100)
    drive(link)
    assert read_all(link) == b"\x00" * 100 + b"\x01" * 100 + b"\x02" * 100
    assert link.replier.stream_over(ID) is None  # it did not end yet
    link.requester.stream_write(ID, b"tail")
    link.requester.stream_end(ID)
    drive(link)
    assert read_all(link) == b"tail"
    assert link.replier.stream_over(ID) == "ended"
    done = [event for event in events_of(link.got, BodyAcked) if event.done]  # type: ignore[attr-defined]
    assert len(done) == 1
    assert link.requester.stream_held(ID) == 0
    link.replier.end(ID)
    link.pump()
    assert link.got[-1] == Ended(ID, Outcome.COMPLETED, 0)
    assert link.replier.held_bytes == 0


def test_the_sender_keeps_only_what_the_handler_did_not_take() -> None:
    link = link_of()
    started(link)
    link.requester.stream_write(ID, bytes(3 * MIB))
    drive(link)
    # A window of 1 MiB is in flight, and the handler took none of it.
    assert link.requester.stream_held(ID) == 3 * MIB
    assert not link.requester.sends_chunks
    taken = 0
    while (piece := link.replier.take_piece(ID)) is not None:
        taken += len(piece)
    link.pump()
    assert taken == MIB
    drive(link)
    assert link.requester.stream_held(ID) == 3 * MIB - MIB  # the first MiB was dropped


def test_the_handler_can_reply_while_the_body_comes() -> None:
    link = link_of()
    started(link)
    link.requester.stream_write(ID, b"first")
    drive(link)
    link.replier.reply(ID, b"text")
    link.pump()
    assert link.requester.stream_started(ID)
    link.requester.stream_write(ID, b"second")
    drive(link)
    assert read_all(link) == b"firstsecond"


def test_a_handler_that_ends_the_request_early_ends_the_body() -> None:
    link = link_of()
    started(link)
    link.requester.stream_write(ID, b"abc")
    drive(link)
    link.replier.end(ID)
    link.pump()
    assert link.got[-1] == Ended(ID, Outcome.COMPLETED, 0)
    assert link.replier.stream_over(ID) == "failed"
    with pytest.raises(CallError):
        link.requester.stream_write(ID, b"more")
    assert link.replier.held_bytes == 0


def test_a_cut_fails_the_body_on_both_sides_and_says_if_it_started() -> None:
    link = link_of()
    started(link)
    link.requester.stream_write(ID, b"abc")
    drive(link)
    link.disconnect()
    assert link.requester.take_cut() == [(ID, True)]
    assert link.requester.open_requests == 0
    assert link.replier.stream_over(ID) == "failed"
    link.connect()  # nothing is sent again
    assert link.requester.unsent == 0
    assert link.replier.stream_over(ID) == "failed"
    link.replier.give_up(ID)
    assert link.replier.held_bytes == 0


def test_a_cut_before_the_first_answer_does_not_say_that_it_started() -> None:
    link = link_of()
    link.connect()
    link.requester.request_stream(ID, "listen", 1000, 0)
    link.disconnect()  # the offer was never read
    assert link.requester.take_cut() == [(ID, None)]


def test_a_stop_fails_the_body_and_cancels_the_handler() -> None:
    link = link_of()
    started(link)
    link.requester.stream_write(ID, b"abc")
    drive(link)
    link.requester.abandon(ID, stop=True)
    link.pump()
    assert StopReceived(ID) in link.ran
    assert PieceReceived(ID) in link.ran
    assert link.replier.stream_over(ID) == "failed"


def test_an_offer_that_does_not_fit_the_room_is_refused_as_busy() -> None:
    link = link_of(receiver=Config(ping=0, max_bodies=2, body_bytes=MIB - 1))
    link.connect()
    link.requester.request_stream(ID, "listen", 1000, 0)
    link.pump()
    assert link.got[-1] == Ended(ID, Outcome.BUSY, 0)
    assert not events_of(link.ran, RequestReceived)
    assert link.replier.held_bytes == 0


def test_a_side_without_chunks_takes_no_stream() -> None:
    link = link_of(receiver=Config(ping=0))
    link.connect()
    with pytest.raises(CallError, match="takes no bodies in chunks"):
        link.requester.request_stream(ID, "listen", 1000, 0)
    link = link_of(sender=Config(ping=0))
    link.connect()
    with pytest.raises(CallError, match="max_bodies"):
        link.requester.request_stream(ID, "listen", 1000, 0)


def test_the_writer_is_only_for_an_open_stream() -> None:
    link = link_of()
    link.connect()
    with pytest.raises(CallError, match="no streamed body"):
        link.requester.stream_write(ID, b"x")
    link.requester.request(ID, "op", b"ask", 1000, 0)
    with pytest.raises(CallError, match="no streamed body"):
        link.requester.stream_end(ID)
    link.requester.abandon(ID)
    link.requester.request_stream(ID, "listen", 1000, 0)
    link.requester.stream_end(ID)
    with pytest.raises(CallError, match="ended"):
        link.requester.stream_write(ID, b"x")


def test_many_small_pieces_arrive_in_order_whatever_the_window() -> None:
    link = link_of()
    started(link)
    expected = b""
    got = b""
    for number in range(200):
        piece = bytes([number % 256]) * (number + 1)
        expected += piece
        link.requester.stream_write(ID, piece)
        if number % 7 == 0:
            drive(link)
            got += link.replier.take_piece(ID) or b""  # a slow handler: one piece at a time
    link.requester.stream_end(ID)
    for _ in range(1000):
        drive(link)
        got += read_all(link)
        if link.replier.stream_over(ID) == "ended":
            break
    assert link.replier.stream_over(ID) == "ended"
    assert got == expected
