"""A task sent to several parties, done when enough of them completed it."""

from __future__ import annotations

import asyncio
import enum
from collections.abc import Sequence
from dataclasses import dataclass

from rulfo._body import Body
from rulfo._peer import Peer, check_request
from rulfo._types import Outcome, Result


class QuorumOutcome(enum.Enum):
    """How a quorum call ended."""

    REACHED = "reached"
    """The number needed of parties completed the task."""
    UNREACHABLE = "unreachable"
    """So many parties refused the task that the number needed can never complete it."""
    EXPIRED = "expired"
    """The deadline passed with neither."""


class Known(enum.Enum):
    """What a quorum call knows of one party."""

    COMPLETED = "completed"
    """The party completed the task."""
    REFUSED = "refused"
    """The party did nothing of the task and never will."""
    UNKNOWN = "unknown"
    """No answer arrived: the party may have done the task."""


@dataclass(frozen=True, slots=True)
class Quorum:
    """The outcome of a quorum call and the result of each party."""

    outcome: QuorumOutcome
    """How the call ended. It never changes."""
    results: tuple[Result | None, ...]
    """The result of each party, in the order of the call. ``None`` for a party that gave none
    before the outcome."""

    @property
    def known(self) -> tuple[Known, ...]:
        """What the call knows of each party, in the order of the call."""
        return tuple(known_of(result) for result in self.results)


def _refused(result: Result | None) -> bool:
    return result is not None and result.outcome in (Outcome.BUSY, Outcome.UNROUTABLE)


def known_of(result: Result | None) -> Known:
    if result is None or result.outcome is Outcome.EXPIRED:
        return Known.UNKNOWN
    return Known.REFUSED if _refused(result) else Known.COMPLETED


def decide(
    need: int, results: Sequence[Result | None], *, over: bool = False
) -> QuorumOutcome | None:
    """The outcome that these results give, or ``None`` while the call must wait.

    ``over`` is true when no more results can come: the deadline passed.
    """
    completed = sum(known_of(result) is Known.COMPLETED for result in results)
    if completed >= need:
        return QuorumOutcome.REACHED
    if sum(_refused(result) for result in results) > len(results) - need:
        return QuorumOutcome.UNREACHABLE
    return QuorumOutcome.EXPIRED if over else None


async def request_quorum(
    peers: Sequence[Peer],
    key: str,
    body: bytes = b"",
    *,
    need: int,
    timeout: float,  # noqa: ASYNC109 -- the deadline that goes on the wire
) -> Quorum:
    """Sends one task to several parties and returns when enough of them completed it.

    Each party gets its own request with the same ``timeout``. The call ends ``REACHED`` when
    ``need`` parties completed the task, and ``UNREACHABLE`` as soon as so many refused it that
    ``need`` can never complete it. At the deadline, with neither, it ends ``EXPIRED``. The
    outcome does not change: a later answer is dropped.

    With the outcome, each party without an answer gets a STOP. A party that reads it before it
    runs the task never runs it. One that already runs may finish. Such a party is ``UNKNOWN``.

    Args:
        peers: One ``Peer`` for each party.
        key: Which handler runs the task.
        body: The bytes for the handlers.
        need: How many parties must complete the task.
        timeout: Seconds until each request expires.

    Raises:
        ValueError: ``need`` is not from 1 to the number of parties, one party is in the list
            twice (the same ``Peer``, or names of one ``party_of``), or the key and body cannot
            be sent. Nothing is sent.
        TypeError: ``body`` is a ``Body``.
        PeerClosed: A ``Peer`` was closed.
    """
    if isinstance(body, Body):
        msg = "a quorum call takes bytes, not a Body"
        raise TypeError(msg)
    if not 1 <= need <= len(peers):
        msg = f"need must be from 1 to {len(peers)}, got {need}"
        raise ValueError(msg)
    if any(a.same_party(b) for i, a in enumerate(peers) for b in peers[i + 1 :]):
        msg = "one party is in the list twice"
        raise ValueError(msg)
    for peer in peers:
        check_request(key, body, peer.config.max_length)

    tasks = [asyncio.ensure_future(peer.request(key, body, timeout=timeout)) for peer in peers]
    results: list[Result | None] = [None] * len(peers)
    waiting = set(tasks)
    try:
        while True:
            done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                results[tasks.index(task)] = task.result()
            outcome = decide(need, results, over=not waiting)
            if outcome is not None:
                return Quorum(outcome, tuple(results))
    finally:
        # Cancelling a request tells its party, which is the STOP. Wait for it, or it is not queued.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
