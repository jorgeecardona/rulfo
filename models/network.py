"""Model of the newest value over a network that loses, reorders and repeats messages.

It is the first model for a connection without one ordered stream (UDP, or QUIC datagrams). rulfo
has no such connection yet: the rules here are a design, not a description of the code.
``Rules()`` is the design. Every other value of a field switches one rule off, and a test shows
which property then fails.

The network is ``musil.channels``: any message in flight can arrive next, can be dropped, and can
arrive more than once. A message that is sent again while it is in flight is one message.

A holder changes a value ``versions`` times and sends each version. It can restart, and then
counts its versions from 0 again. A watcher keeps one version and answers each message with the
version it has. A version is the number of the holder's start and the count within it (rule N3).

Run: python models/network.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import cast

from musil import Action, LivenessResult, Model, Result, check, check_liveness
from musil.channels import channel_actions


@dataclass(frozen=True)
class Rules:
    """Which rules are on, and what the network does.

    - ``takes_only_higher``: the watcher takes a version only when it is higher (rule N1).
    - ``resends``: the holder sends its newest version again until the watcher answered with it
      (rule N2).
    - ``counts_starts``: the watcher compares the number of the holder's start before the count
      (rule N3). False compares the counts alone.
    - ``tracks_session``: the holder keeps the answers of the watcher's newest session only (rule
      N4). False keeps the highest version it ever read.
    - ``refreshes``: the watcher sends its session and its version again and again, so a lost
      answer is not the end (rule N5).
    - ``starts_rise``: the number of the holder's start is higher after each restart (rule N6).
    - ``restarts``: how often the holder can restart.
    - ``watcher_restarts``: how often the watcher can restart. It then has no value.
    - ``lossy``, ``duplicating``: what the network does besides reordering.
    """

    versions: int = 1
    takes_only_higher: bool = True
    resends: bool = True
    counts_starts: bool = True
    tracks_session: bool = True
    refreshes: bool = True
    starts_rise: bool = True
    restarts: int = 1
    watcher_restarts: int = 1
    lossy: bool = True
    duplicating: bool = True


# The holder's start, then the count within it. A later pair is a newer version.
type Version = tuple[int, int]


@dataclass(frozen=True)
class World:
    """The holder, the watcher and the messages in flight. A count of 0 is "no value yet"."""

    start: int = 0  # of the holder
    count: int = 0  # of its newest version
    answered: Version | None = (0, 0)  # the highest it read in an answer, in this start
    wsession: int | None = 0  # the newest session of the watcher that the holder heard from
    got: Version = (0, 0)  # the watcher's
    session: int = 0  # of the watcher: it counts its restarts
    holder_restarts: int = 0
    top: Version = (0, 0)  # the highest version that the holder made
    values: frozenset[object] = frozenset()  # holder to watcher: a version
    answers: frozenset[object] = frozenset()  # watcher to holder: a session and a version
    went_back: bool = False
    reused: bool = False  # the holder made a version that it made before


def _put_values(w: World, values: frozenset[object]) -> World:
    return replace(w, values=values)


def _put_answers(w: World, answers: frozenset[object]) -> World:
    return replace(w, answers=answers)


def _change(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        count = w.count + 1
        version = (w.start, count)
        return replace(
            w,
            count=count,
            top=max(w.top, version),
            reused=w.reused or version <= w.top,
            values=w.values | {version},
        )

    return Action("change", lambda w: w.count < rules.versions, apply, fair="weak")


def _restart(rules: Rules) -> Action[World]:
    """The holder restarts: it counts from 0 and knows nothing of the watcher."""

    def apply(w: World) -> World:
        start = w.start + 1 if rules.starts_rise else w.start
        return replace(
            w,
            start=start,
            count=0,
            answered=None,
            wsession=None,
            holder_restarts=w.holder_restarts + 1,
        )

    return Action("restart", lambda w: w.holder_restarts < rules.restarts, apply)


def _watcher_restart(rules: Rules) -> Action[World]:
    """The watcher restarts: it has no value, and a new session."""

    def apply(w: World) -> World:
        return replace(w, got=(0, 0), session=w.session + 1)

    return Action("watcher_restart", lambda w: w.session < rules.watcher_restarts, apply)


def _refresh(rules: Rules) -> Action[World]:
    """The watcher sends its session and version again, also when it has no value yet."""

    def guard(w: World) -> bool:
        return rules.refreshes and (w.session, w.got) not in w.answers

    def apply(w: World) -> World:
        return replace(w, answers=w.answers | {(w.session, w.got)})

    return Action("refresh", guard, apply, fair="weak")


def _resend(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        newest = (w.start, w.count)
        behind = w.answered is None or w.answered < newest
        return rules.resends and behind and newest not in w.values

    def apply(w: World) -> World:
        return replace(w, values=w.values | {(w.start, w.count)})

    return Action("resend", guard, apply, fair="weak")


def _take(rules: Rules) -> Callable[[World, object], World]:
    def deliver(w: World, message: object) -> World:
        version = cast("Version", message)
        newer = version > w.got if rules.counts_starts else version[1] > w.got[1]
        got = version if newer or not rules.takes_only_higher else w.got
        answer = (w.session, got)
        return replace(
            w,
            got=got,
            went_back=w.went_back or got < w.got,
            answers=w.answers | {answer},
        )

    return deliver


def _read_answer(rules: Rules) -> Callable[[World, object], World]:
    def read(w: World, message: object) -> World:
        session, version = cast("tuple[int, Version]", message)
        if rules.tracks_session and w.wsession is not None:
            if session < w.wsession:
                return w  # an answer of a watcher that restarted since
            if session > w.wsession:
                return replace(w, wsession=session, answered=version)
        highest = version if w.answered is None else max(w.answered, version)
        return replace(w, wsession=session if w.wsession is None else w.wsession, answered=highest)

    return read


def _invariants() -> dict[str, Callable[[World], bool]]:
    def never_goes_back(w: World) -> bool:
        """The watcher's version never gets lower."""
        return not w.went_back

    def versions_are_new(w: World) -> bool:
        """The holder never makes a version that it made before."""
        return not w.reused

    return {"never-goes-back": never_goes_back, "versions-are-new": versions_are_new}


def network_model(rules: Rules | None = None) -> Model[World]:
    """One holder and one watcher of one key under ``rules``."""
    rules = rules or Rules()
    messages = [
        (start, count) for start in range(rules.restarts + 1) for count in range(rules.versions + 1)
    ]
    answers = [
        (session, version)
        for session in range(rules.watcher_restarts + 1)
        for version in [(0, 0), *messages]
    ]
    actions = [
        _change(rules),
        _restart(rules),
        _watcher_restart(rules),
        _refresh(rules),
        _resend(rules),
    ]
    actions += channel_actions(
        messages=messages,
        get=lambda w: w.values,
        put=_put_values,
        deliver=_take(rules),
        lossy=rules.lossy,
        duplicating=rules.duplicating,
        name="value",
    )
    actions += channel_actions(
        messages=answers,
        get=lambda w: w.answers,
        put=_put_answers,
        deliver=_read_answer(rules),
        lossy=rules.lossy,
        duplicating=rules.duplicating,
        name="answer",
    )
    return Model(
        init=World(),
        actions=actions,
        invariants=_invariants(),
        terminal=lambda w: w.count == rules.versions,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(network_model(rules))


def check_arrives(rules: Rules | None = None) -> LivenessResult[World]:
    """After the last restart of either side the watcher ends with the last version.

    It does on a network that does not lose a message for ever. A message that is in flight again and again arrives at some point (strong fairness of each
    delivery). Without that, no protocol gets anything through.
    """
    rules = rules or Rules()
    model = network_model(rules)
    deliveries = [a.name for a in model.actions or () if ":deliver:" in a.name]
    return check_liveness(
        model,
        goal=lambda w: w.got == (w.start, rules.versions),
        leadsto_from=lambda w: (
            w.holder_restarts == rules.restarts and w.session == rules.watcher_restarts
        ),
        fair=["change", "resend", "refresh"],
        fair_strong=deliveries,
    )


def main() -> int:
    print("=== safety: loss, reordering, repeats ===")
    print(check_safety())

    print("\n=== the watcher ends with the last version ===")
    print(check_arrives())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
