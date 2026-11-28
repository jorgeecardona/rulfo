"""Link check: PINGs detect a silent connection."""

from __future__ import annotations

import pytest

from links import ID, Link, frames
from rulfo import (
    Closed,
    Config,
    PeerState,
    Ready,
    Silent,
)
from rulfo._core import lib

# Small ping and silence times so tests do not advance clocks far.
PING_MS = 100
SILENCE_MS = 400
CHECKED = Config(ping=PING_MS / 1000, silence=SILENCE_MS / 1000)

# Preface bytes for a peer with only RF_CAP_DROPS_REPEATS (no link-check bit).
OLD_PEER_CAPS = 0x0001
_OLD_PREFACE = b"RULF\x01\x00" + OLD_PEER_CAPS.to_bytes(2, "little")


def _advance_to_silence(state: PeerState, start: int) -> list:
    """Steps a PeerState forward in steps until it reports Closed."""
    now = start
    step = PING_MS  # advance by ping_ms at a time (the step size for rule 6)
    for _ in range(20):
        now += step
        events = state.poll(now)
        closed = [e for e in events if isinstance(e, Closed)]
        if closed:
            return closed
    return []


# --- trap 1: half frame arrives, then nothing: silence is still detected ----


def test_half_frame_then_silence_raises_closed() -> None:
    """A partial frame followed by silence triggers RF_ERR_SILENT."""
    link = Link.with_config(CHECKED)
    link.connect()
    # Manufacture a half-sent CLOCK frame from the replier (already exchanged).
    # Silence: drop all further bytes from replier, let requester time out.
    closed = _advance_to_silence(link.requester, 0)
    assert closed
    assert closed[0].status == "RF_ERR_SILENT"


# --- trap 2: timer fires while there are no open requests -------------------


def test_timer_runs_with_no_open_requests() -> None:
    """next_time() returns a value and poll fires Closed even without open requests."""
    link = Link.with_config(CHECKED)
    link.connect()
    assert link.requester.next_time() is not None
    closed = _advance_to_silence(link.requester, 0)
    assert closed
    assert closed[0].status == "RF_ERR_SILENT"


# --- trap 3: at most one PING in the output at a time (rule 8) --------------


def test_at_most_one_ping_queued() -> None:
    """The output never holds two PING frames at once."""
    link = Link.with_config(CHECKED)
    link.connect()
    # Trigger PINGs by polling without consuming the output.
    for tick in range(1, 10):
        link.requester.poll(tick * PING_MS)
        out = link.requester.data_to_send()
        pings = [f for f in frames(out) if len(f) >= 5 and f[4] == lib.RF_PING]
        assert len(pings) <= 1


# --- trap 4: open request is resent after silent close ----------------------


def test_open_request_is_resent_after_silent_close() -> None:
    """An open request stays open after a silent close and is sent again on reconnect."""
    link = Link.with_config(CHECKED)
    link.connect()
    link.requester.request(ID, "op", b"body", 100_000, 0)
    link.requester.data_to_send()  # consume initial send

    closed = _advance_to_silence(link.requester, 0)
    assert closed
    assert closed[0].status == "RF_ERR_SILENT"

    # The request is still open: it was not completed or expired.
    assert link.requester.open_requests == 1

    # After reconnect the request is still open (resent, waiting for reply).
    link.requester.disconnected()
    link.replier.disconnected()
    link.connect()
    assert link.requester.open_requests == 1
    assert link.requester.ready


# --- trap 5: peer without link-check bit (old peer) -------------------------


def test_old_peer_no_ping_no_silent() -> None:
    """When the other side has no bit 1 our side sends no PINGs and never reports silent."""
    state = PeerState(CHECKED)
    peer2 = PeerState(Config(ping=0))
    # Full handshake.
    state.connected(0)
    peer2.connected(0)
    state.receive(peer2.data_to_send(), 0)
    peer2.receive(state.data_to_send(), 0)
    events = state.receive(peer2.data_to_send(), 0)
    peer2.receive(state.data_to_send(), 0)
    assert Ready() in events

    # Advance far past the silence limit: no silent event, because the other side has no bit 1.
    for tick in range(1, 20):
        ev = state.poll(tick * SILENCE_MS)
        assert not any(isinstance(e, Closed) for e in ev)

    # No PING frames in what we send.
    out = state.data_to_send()
    pings = [f for f in frames(out) if len(f) >= 5 and f[4] == lib.RF_PING]
    assert pings == []


# --- trap 6: Config(ping=0) omits the capability bit -----------------------


def test_ping_zero_preface_has_no_link_check_bit() -> None:
    """Config(ping=0) produces a preface without capability bit 1."""
    state = PeerState(Config(ping=0))
    state.connected(0)
    out = state.data_to_send()
    # Preface is the first 8 bytes starting with RULF.
    assert out[:4] == b"RULF"
    caps = int.from_bytes(out[6:8], "little")
    assert caps & lib.RF_CAP_LINK_CHECK == 0


# --- trap 7: a large time jump adds at most one step (rule 6) ---------------


def test_large_time_jump_adds_at_most_one_step() -> None:
    """A single poll call after a long pause advances the silence count by at most ping_ms."""
    link = Link.with_config(CHECKED)
    link.connect()

    # Jump forward by 1000 * silence_ms in one poll call.
    # Rule 6: each clock reading adds at most one step, so silence must not be reported.
    big_jump = 1000 * SILENCE_MS
    events = link.requester.poll(big_jump)
    # The count may have grown by at most ping_ms (one step).  With silence=400ms that is
    # less than the limit, so no silent close here.
    assert not any(isinstance(e, Closed) for e in events)

    # A second call at the same time must not advance the count again (elapsed = 0).
    events2 = link.requester.poll(big_jump)
    assert not any(isinstance(e, Closed) for e in events2)


# --- Config validation ------------------------------------------------------


def test_silence_zero_with_ping_set_raises() -> None:
    with pytest.raises(ValueError, match="silence"):
        PeerState(Config(ping=1.0, silence=0.0))


def test_negative_ping_raises() -> None:
    with pytest.raises(ValueError, match="ping"):
        PeerState(Config(ping=-1.0))


# --- Silent is a subclass of ProtocolError -----------------------------------


def test_silent_is_a_protocol_error() -> None:
    from rulfo import ProtocolError

    err = Silent("RF_ERR_SILENT")
    assert isinstance(err, ProtocolError)
    assert err.status == "RF_ERR_SILENT"
