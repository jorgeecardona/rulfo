"""The settings, values, events and errors of the Python API."""

from __future__ import annotations

import enum
from dataclasses import dataclass

_MIB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class Config:
    """The settings of one peer. Times are in seconds.

    Args:
        max_length: Largest key plus body accepted.
        handshake: Longest wait for the other side after a connection starts.
        keep: How long a request id is kept after its deadline. Not below ``handshake``.
        max_requests: Open requests this side can have.
        max_ids: Request ids this side keeps as the replier. New requests above
            ``max_ids / (deadline + keep)`` per second are refused as busy.
        max_deadline: A request with a deadline further away is refused as busy.
        replay_bytes: Memory for sent replies, to send them again after a reconnect. 0 stores none.
        replay_bytes_per_request: The same for one request. A request that goes over stores none.
        max_running: Handlers that run at once. Above it a request is refused as busy.
        send_buffer: ``request`` and ``reply`` wait while more bytes than this are not yet sent.
        ping: A PING is sent this often. 0 turns the link check off.
        silence: A connection on which nothing arrives for longer is closed. The limit is 3
            times the other side's ``ping`` when that is longer. Not used when ``ping`` is 0.
        stream_queue: Replies of one ``Peer.stream`` that wait for the program, before the
            ``Peer`` stops reading.
        stream_stall: Longest time the ``Peer`` stops reading for a full ``Peer.stream``. A
            program that does not keep up gets ``StreamStalled``. With the link check it is at
            most half of ``silence``.
        max_watches: Watches this side can have open.
        max_watched: Watches this side keeps for the other party on one connection. A WATCH
            above it is refused. Used only with a ``Store``.
        max_value: Largest value this side accepts for a watch. A larger one is a protocol
            error: the connection is closed.
        max_bodies: Bodies in chunks that this side takes at a time, and the switch for them:
            above 0, this side also sends a ``Body``. 0 turns bodies in chunks off.
        max_body: Largest body in chunks this side takes. A larger offer is refused, and the
            requester gets ``busy`` with ``too_large``.
        body_bytes: Memory for bodies in chunks, for all the bodies that wait or run on this side.
            Room for the whole body is taken when the offer arrives, and given back when the
            handler ends. An offer that does not fit is refused as busy.
        chunk: The most bytes of one chunk this side sends, 1 to 262144.
        stream_buffer: The most bytes of a streamed body that this side holds: the bytes that are
            not sent yet and the bytes that the other side did not take yet. ``Call.write``
            waits above it, and ``write_nowait`` fails the body.
    """

    max_length: int = 16 * _MIB
    handshake: float = 5.0
    keep: float = 60.0
    max_requests: int = 64
    max_ids: int = 4096
    max_deadline: float = 3600.0
    replay_bytes: int = 16 * _MIB
    replay_bytes_per_request: int = _MIB
    max_running: int = 64
    send_buffer: int = _MIB
    ping: float = 10.0
    silence: float = 30.0
    stream_queue: int = 16
    stream_stall: float = 5.0
    max_watches: int = 64
    max_watched: int = 64
    max_value: int = _MIB
    max_bodies: int = 0
    max_body: int = 64 * _MIB
    body_bytes: int = 256 * _MIB
    chunk: int = 256 * 1024
    stream_buffer: int = 2 * _MIB


@dataclass(frozen=True, slots=True)
class Value:
    """What a store has for one key: a value, or "no value", with a version."""

    key: str
    """The key."""
    body: bytes | None
    """The value. None: the key has no value."""
    version: int
    """The version that the store gave. For "no value" of a key that never had one, the
    highest version the store gave so far."""


@dataclass(frozen=True, slots=True)
class WatchState:
    """An open watch of this side, as ``PeerState.watch_state`` returns it."""

    key: str
    """The key that is watched."""
    value: Value | None
    """The newest value that arrived. None before the first one."""
    live: bool
    """Whether ``value`` arrived on the connection of now. It does not say that the holder
    has no newer one."""


class Outcome(enum.Enum):
    """How a request ended."""

    COMPLETED = "completed"
    """The handler ran and every reply it sent arrived."""
    BUSY = "busy"
    """Refused. It did not run."""
    EXPIRED = "expired"
    """The deadline passed first. It may have run."""
    UNROUTABLE = "unroutable"
    """No handler for the key, or no connection to send it on. It did not run."""


class RulfoError(Exception):
    """The base of the errors of rulfo."""


@dataclass(frozen=True, slots=True)
class Reply:
    """One reply. ``error`` marks a reply that reports a failure of the handler."""

    number: int
    """The place of the reply in the replies of the request, from 0."""
    body: bytes
    """What the handler sent. For an error reply, the text of the failure."""
    error: bool
    """Whether the reply reports that the handler failed."""


@dataclass(frozen=True, slots=True)
class Result:
    """The outcome of a request and the replies that arrived."""

    outcome: Outcome
    """How the request ended."""
    replies: tuple[Reply, ...]
    """The replies that arrived, in order. Not complete unless ``outcome`` is ``completed``."""
    too_large: bool = False
    """The other side refused the body in chunks as too large, and the outcome is ``busy``. Do
    not send the same body again."""

    def one(self) -> bytes:
        """The body of the only reply of a completed request.

        Raises:
            NotCompleted: The outcome is not ``completed``.
            RemoteError: The reply is an error reply.
            ValueError: The request completed with no reply or with more than one.
        """
        if self.outcome is not Outcome.COMPLETED:
            raise NotCompleted(self)
        if len(self.replies) != 1:
            msg = f"expected one reply, got {len(self.replies)}"
            raise ValueError(msg)
        reply = self.replies[0]
        if reply.error:
            raise RemoteError(reply.body.decode(errors="replace"))
        return reply.body


class NotCompleted(RulfoError):  # noqa: N818
    """The request has another outcome than ``completed``."""

    def __init__(self, result: Result) -> None:
        super().__init__(result.outcome.value)
        self.result = result


class RemoteError(RulfoError):
    """The handler replied with an error."""


class Busy(RulfoError):  # noqa: N818
    """Raised by a handler, before its first reply, to refuse the request. It did not run."""


class PeerClosed(RulfoError):  # noqa: N818
    """The peer was closed."""


class Overloaded(RulfoError):  # noqa: N818
    """The other side takes too little of what is sent to it: the connection was ended."""


class ProtocolError(RulfoError):
    """The other side broke the wire format. ``status`` is the name of the core status."""

    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


class Silent(ProtocolError):  # noqa: N818
    """Nothing arrived from the other side for longer than the silence limit.

    The network drops the bytes, the other process died, or it did not run for that long:
    rulfo cannot tell which. Open requests stay open until their deadline.
    """


class BodyFailed(RulfoError):  # noqa: N818
    """The streamed body that a handler reads failed: the connection ended, or the body is over.

    The handler can still keep what it read. Its replies are dropped.
    """


class BodyCut(RulfoError):  # noqa: N818
    """The connection ended while a streamed body was sent. The body is failed for good.

    ``started`` says whether the handler ran: True after the first ACK or reply, None when the
    connection ended before any of them, so the request may or may not have run.
    """

    def __init__(self, started: bool | None) -> None:  # noqa: FBT001
        super().__init__("the connection ended while the body was sent")
        self.started = started


class BodyEnded(RulfoError):  # noqa: N818
    """The handler ended the request before the streamed body ended. ``result`` has the outcome."""

    def __init__(self, result: Result) -> None:
        super().__init__("the other side ended the request before the body")
        self.result = result


class BodyOverflow(RulfoError):  # noqa: N818
    """``Call.write_nowait`` found no room: the streamed body is failed."""


class StreamStalled(RulfoError):  # noqa: N818
    """The program did not keep up with a full ``Peer.stream``. The request was dropped."""


class CallError(RulfoError):
    """A call that is not valid now.

    ``status`` is the name of the core status. For a ``Watch`` that cannot give a value it is
    a sentence that says why.
    """

    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


@dataclass(frozen=True, slots=True)
class Ready:
    """The connection can be used."""


@dataclass(frozen=True, slots=True)
class Closed:
    """The core ends the connection: close the transport and call ``disconnected``."""

    status: str


@dataclass(frozen=True, slots=True)
class ReplyReceived:
    """A reply to a request of this side."""

    id: bytes
    number: int
    body: bytes
    error: bool


@dataclass(frozen=True, slots=True)
class Ended:
    """A request of this side ended with ``outcome`` after ``replies`` replies."""

    id: bytes
    outcome: Outcome
    replies: int
    too_large: bool = False
    """The other side refused the body in chunks as too large: do not send it again."""


@dataclass(frozen=True, slots=True)
class Failed:
    """A request of this side cannot go on, and has no outcome: ``reason`` says why.

    The request is closed. Do not use its id again.
    """

    id: bytes
    reason: str


@dataclass(frozen=True, slots=True)
class RequestReceived:
    """A request to run. Each one needs ``end``, ``refuse`` or ``give_up``.

    ``deadline`` is in milliseconds on this side's clock. ``repeat`` means that the requester
    sent it before and this side does not know the id: a process that ran earlier may have run it.
    """

    id: bytes
    key: str
    body: bytes
    deadline: int
    repeat: bool
    stream: bool = False
    """The body is not here: it is a streamed body, read piece by piece."""


@dataclass(frozen=True, slots=True)
class PieceReceived:
    """A piece of the streamed body of the received request ``id`` arrived, or the body ended."""

    id: bytes


@dataclass(frozen=True, slots=True)
class BodyAcked:
    """The other side took bytes of the streamed body of the request ``id``: there is room."""

    id: bytes
    done: bool
    """The other side took the whole body."""


@dataclass(frozen=True, slots=True)
class StopReceived:
    """The requester of the received request ``id`` stopped waiting.

    Cancel the handler, then call ``give_up``. From this event on ``reply`` and ``end`` send
    nothing for the id, and its stored replies are dropped. The id stays kept.
    """

    id: bytes


@dataclass(frozen=True, slots=True)
class ValueReceived:
    """A value of the watch ``id`` of this side.

    It is newer than the one before, or it is the first one of this connection, which can have
    any version.
    """

    id: bytes
    value: Value


@dataclass(frozen=True, slots=True)
class WatchEnded:
    """The other side refused the watch ``id`` of this side. The watch is over for good.

    Do not send the id again. The program keeps the last value it got, as not live.
    """

    id: bytes


@dataclass(frozen=True, slots=True)
class WatchReceived:
    """The other side watches ``key`` with ``id``. The watch is marked as due."""

    id: bytes
    key: str


@dataclass(frozen=True, slots=True)
class WatchClosed:
    """The other side ended its watch ``id``. Nothing is kept for it."""

    id: bytes


Event = (
    Ready
    | Closed
    | ReplyReceived
    | Ended
    | Failed
    | PieceReceived
    | BodyAcked
    | RequestReceived
    | StopReceived
    | ValueReceived
    | WatchEnded
    | WatchReceived
    | WatchClosed
)
