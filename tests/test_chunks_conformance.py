"""Random runs of the chunks model, done again on two peers of the C core.

Each step of ``models/chunks.py`` is one or two calls of the core. After it, the frames on the way,
the bytes that the replier holds and what the requester can send are compared with the model. A
chunk of the model is one DATA of ``RF_CHUNK_MAX`` bytes, so the window of the core is 4 chunks.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any

from chunks import REFUSE, Rules, World, chunks_model
from rulfo._core import ffi, lib

if TYPE_CHECKING:
    from musil import Action

SIZE: int = lib.RF_CHUNK_MAX
# The budget of the model is a rule of the caller: the core refuses only when its caller says so.
RULES = Rules(chunks=5, window=lib.RF_WINDOW // SIZE, cuts=3, budget=5)
NOW = 1_000
DEADLINE = 61_000
WALKS = 400
STEPS = 60
ID = bytes(range(16))
KEY = b"load"
# How often a step is picked, among the steps that can happen. Faults are the rare ones.
OFTEN = {"connect": 8.0, "offer": 8.0, "send": 8.0, "receive": 8.0, "read": 8.0}


def _body(tag: int) -> bytes:
    return b"".join(bytes([tag * 16 + chunk + 1]) * SIZE for chunk in range(RULES.chunks))


BODIES = [_body(tag) for tag in range(RULES.new_bodies + 1)]


class Side:
    """One peer of the core, its clock and what it wrote since the last look."""

    def __init__(self) -> None:
        config = ffi.new("rf_config *")
        lib.rf_config_default(config)
        config.max_bodies = 1
        config.max_ids = 4
        size = lib.rf_peer_size(config)
        self._memory = ffi.gc(lib.malloc(size), lib.free)
        made = ffi.new("rf_peer **")
        assert lib.rf_peer_init(self._memory, size, config, made) == lib.RF_OK
        self.peer = made[0]
        self.now = NOW
        self.id = ffi.new("rf_id *", {"bytes": ID})
        self.header = ffi.new("uint8_t[]", lib.RF_HEADER_SIZE)

    def output(self) -> bytes:
        """Everything the core wants sent."""
        out = bytearray()
        piece = ffi.new("uint8_t[]", 256)
        while count := lib.rf_output(self.peer, piece, len(piece)):
            out += bytes(ffi.buffer(piece, count))
        return bytes(out)

    def feed(self, data: bytes) -> list[dict[str, Any]]:
        """Passes ``data``, whole frames, to the core and returns the events."""
        events: list[dict[str, Any]] = []
        buffer = ffi.new("uint8_t[]", data)
        used = ffi.new("size_t *")
        event = ffi.new("rf_event *")
        offset = 0
        while offset < len(data):
            status = lib.rf_input(
                self.peer, buffer + offset, len(data) - offset, self.now, used, event
            )
            assert status == lib.RF_OK, status
            offset += used[0]
            if event.kind != lib.RF_EV_NONE:
                body = bytes(ffi.buffer(event.body.ptr, event.body.len)) if event.body.len else b""
                events.append(
                    {
                        "kind": event.kind,
                        "number": event.number,
                        "flags": event.flags,
                        "body": body,
                    }
                )
        return events

    def poll(self) -> list[int]:
        event = ffi.new("rf_event *")
        kinds: list[int] = []
        while True:
            lib.rf_poll(self.peer, self.now, event)
            if event.kind == lib.RF_EV_NONE:
                return kinds
            kinds.append(event.kind)

    def written(self) -> bytes:
        return bytes(ffi.buffer(self.header))


def _frames(data: bytes) -> list[bytes]:
    """``data`` cut into frames."""
    frames: list[bytes] = []
    while data:
        size = lib.RF_HEADER_SIZE + int.from_bytes(data[:4], "little")
        frames.append(data[:size])
        data = data[size:]
    return frames


class Run:
    """The two peers, the frames on the way and what the replier's program holds."""

    def __init__(self) -> None:
        self.sender = Side()
        self.receiver = Side()
        self.forward: list[bytes] = []
        self.back: list[bytes] = []
        self.held = b""
        self.given = 0
        self.seen: set[str] = set()

    def _disconnect(self) -> None:
        lib.rf_disconnected(self.sender.peer)
        lib.rf_disconnected(self.receiver.peer)
        self.forward.clear()
        self.back.clear()

    def _connect(self) -> None:
        sides = (self.sender, self.receiver)
        for side in sides:
            lib.rf_connected(side.peer, side.now)
        for _ in range(2):  # the prefaces, then the CLOCKs
            sent = [side.output() for side in sides]
            for side, data in zip(reversed(sides), sent, strict=True):
                events = side.feed(data)
                assert all(event["kind"] == lib.RF_EV_READY for event in events), events
        assert self.sender.output() == b""
        assert self.receiver.output() == b""

    def _offer(self, after: World) -> None:
        sender = self.sender
        offer = ffi.new("uint8_t[]", lib.RF_OFFER_SIZE)
        text = ffi.from_buffer("uint8_t[]", KEY)
        key = ffi.new("rf_bytes *", {"ptr": text, "len": len(KEY)})
        status = lib.rf_request_chunked(
            sender.peer,
            sender.id[0],
            key[0],
            len(BODIES[after.tag]),
            after.tag,
            DEADLINE,
            after.forward[-1].marked,
            sender.now,
            sender.header,
            offer,
        )
        assert status == lib.RF_OK, status
        self.forward.append(sender.written() + KEY + bytes(ffi.buffer(offer)))

    def _next_chunk(self) -> tuple[int, int, int]:
        sender = self.sender
        offset = ffi.new("uint64_t *")
        length = ffi.new("size_t *")
        status = lib.rf_body_next(
            sender.peer, sender.id[0], SIZE, sender.now, offset, length, sender.header
        )
        return status, offset[0], length[0]

    def _send(self, before: World) -> None:
        status, offset, length = self._next_chunk()
        assert (status, offset, length) == (lib.RF_OK, (before.next or 0) * SIZE, SIZE)
        body = BODIES[before.tag][offset : offset + length]
        self.forward.append(self.sender.written() + body)

    def _refuse_now(self) -> int:
        receiver = self.receiver
        return lib.rf_refuse(receiver.peer, receiver.id[0], lib.RF_END_TOO_LARGE, receiver.header)

    def _receive(self, before: World, after: World) -> None:
        receiver = self.receiver
        for event in receiver.feed(self.forward.pop(0)):
            kind = event["kind"]
            if kind == lib.RF_EV_BODY_START:
                if before.receiver_over:  # refused before, and the core forgot the id
                    assert self._refuse_now() == lib.RF_DROPPED
                    self.seen.add("refused again")
                    continue
                assert event["number"] == len(after.parts) * SIZE
                if event["number"] == 0 and self.held:
                    self.seen.add("another body")
                if event["number"]:
                    self.seen.add("goes on")
                self.held = self.held[: event["number"]]
            elif kind == lib.RF_EV_BODY_DATA:
                assert event["number"] == len(self.held)
                self.held += event["body"]
                status = lib.rf_body_taken(receiver.peer, receiver.id[0], len(self.held))
                assert status == lib.RF_OK, status
                if event["flags"] == lib.RF_BODY_LAST:
                    assert self.held == BODIES[after.kept or 0]
                    self.held = b""
                    self.given += 1
                    self.seen.add("given")
            elif kind == lib.RF_EV_BODY_DROPPED:
                self.held = b""
                self.seen.add("stopped")
            else:
                assert kind in (lib.RF_EV_REPEAT, lib.RF_EV_STOP), kind
        self.back += _frames(receiver.output())

    def _refuse(self, before: World) -> None:
        events = self.receiver.feed(self.forward.pop(0))
        assert [event["kind"] for event in events] == [lib.RF_EV_BODY_START]
        marked = before.forward[0].marked
        assert self._refuse_now() == (lib.RF_DROPPED if marked else lib.RF_OK)
        if not marked:
            self.back.append(self.receiver.written())
            self.seen.add("refused")
        self.held = b""
        self.back += _frames(self.receiver.output())

    def _stop(self, before: World) -> None:
        if not before.asked:
            return
        sender = self.sender
        if before.up:
            assert lib.rf_stop(sender.peer, sender.id[0], sender.header) == lib.RF_OK
            self.forward.append(sender.written())
        else:  # the model sends no STOP: that is the one that was lost
            assert lib.rf_abandon(sender.peer, sender.id[0]) == lib.RF_OK

    def apply(self, name: str, before: World, after: World) -> None:  # noqa: C901, PLR0912
        """Does on the core what the model action ``name`` did from ``before`` to ``after``."""
        if name == "connect":
            self._connect()
        elif name == "cut":
            self._disconnect()
        elif name == "restart":
            self._disconnect()
            self.receiver = Side()
            self.held = b""
        elif name == "new_body":
            self._disconnect()
            self.sender = Side()
        elif name == "offer":
            self._offer(after)
        elif name == "send":
            self._send(before)
        elif name == "receive":
            self._receive(before, after)
        elif name == "refuse":
            self._refuse(before)
        elif name == "read":
            self.sender.feed(self.back.pop(0))
            assert self.sender.output() == b""
        elif name == "stop":
            self._stop(before)
        elif name == "sender_deadline":
            self.sender.now = DEADLINE
            self.sender.poll()
        else:
            assert name == "receiver_deadline", name
            self.receiver.now = DEADLINE
            if lib.RF_EV_BODY_DROPPED in self.receiver.poll():
                self.seen.add("dropped at the deadline")
            self.held = b""
            assert self.receiver.output() == b""

    def compare(self, world: World, *, can_send: bool) -> None:
        forward = [
            (frame[4], int.from_bytes(frame[24:32], "little"), frame[5]) for frame in self.forward
        ]
        expected: list[tuple[int, int, int]] = []
        for frame in world.forward:
            if frame.kind == "offer":
                repeat = lib.RF_REQUEST_REPEAT if frame.marked else 0
                expected.append((lib.RF_REQUEST, DEADLINE, lib.RF_REQUEST_CHUNKED | repeat))
            elif frame.kind == "chunk":
                expected.append((lib.RF_DATA, frame.offset * SIZE, 0))
            else:
                expected.append((lib.RF_STOP, 0, 0))
        assert forward == expected
        back = [(f[4], int.from_bytes(f[24:32], "little")) for f in self.back]
        assert back == [
            (lib.RF_END, 0) if number == REFUSE else (lib.RF_ACK, number * SIZE)
            for number in world.back
        ]
        assert self.given == world.given
        assert len(self.held) == len(world.parts) * SIZE
        # A number above the body changes nothing, and says whether the core holds a slot.
        receiver = self.receiver
        status = lib.rf_body_taken(receiver.peer, receiver.id[0], 2**63)
        if world.parts:
            assert status == lib.RF_ERR_STATE
        elif world.receiver_over or world.kept is None:
            assert status == lib.RF_ERR_UNKNOWN_ID
        if can_send:
            return
        status = self._next_chunk()[0]
        if world.sender_over or not world.asked:
            assert status in (lib.RF_ERR_UNKNOWN_ID, lib.RF_ERR_NOT_READY), status
        else:
            assert status == (lib.RF_BODY_WAIT if world.up else lib.RF_ERR_NOT_READY), status


def _walk(seed: int) -> set[str]:
    rng = random.Random(seed)  # noqa: S311 -- the same runs every time
    model = chunks_model(RULES)
    actions: list[Action[World]] = list(model.actions or ())
    send = next(action for action in actions if action.name == "send")
    world = next(iter([model.init]))
    assert isinstance(world, World)
    run = Run()
    for _ in range(STEPS):
        enabled = [action for action in actions if action.enabled(world)]
        if not enabled:
            break
        weights = [OFTEN.get(action.name, 1.0) for action in enabled]
        action = rng.choices(enabled, weights)[0]
        after = action.apply(world)
        run.apply(action.name, world, after)
        world = after
        run.compare(world, can_send=send.enabled(world))
    return run.seen


def test_the_core_replays_the_model() -> None:
    seen: set[str] = set()
    for seed in range(WALKS):
        seen |= _walk(seed)
    assert seen == {
        "given",
        "goes on",
        "another body",
        "refused",
        "refused again",
        "stopped",
        "dropped at the deadline",
    }
