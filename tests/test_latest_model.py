"""The ``latest`` model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest
from musil import assert_ok, assert_violates, explore, witness

from latest import Other, Rules, Value, World, check_converges, check_safety, latest_model

# A watcher that always reads and never ends its watch: the smallest run for a broken rule.
PLAIN = Rules(stalls=False, closes=False)
STEADY = replace(PLAIN, drops=0)
TWO = Rules(watchers=2, changes=2, drops=0, closes=False)
# Two names, each with its own store. OTHER: watcher 0 watches the key of name 1.
NAMES = Rules(watchers=2, by_name=True, changes=2, stalls=False, closes=False)
OTHER = replace(NAMES, asks_other=True)

DESIGN = {
    "one-watcher": Rules(),
    "two-drops": Rules(drops=2),
    "room-for-two-frames": Rules(room=2),
    "other-frames": Rules(room=2, other=2),
    "restart-and-refusal": Rules(restarts=1, refusals=1),
    "mark-removed-first": Rules(pump="mark_first", refusals=1),
    "old-peer": Rules(has_bit=False),
    "two-watchers": Rules(watchers=2),
    "many-faults": Rules(changes=4, drops=2, restarts=1, refusals=1),
    "two-names": NAMES,
    "the-key-of-the-other-name": OTHER,
    "two-names-restart-and-refusal": replace(OTHER, restarts=1, refusals=1),
    "two-names-that-stop-reading": replace(OTHER, stalls=True, closes=True),
}


@pytest.mark.parametrize("rules", DESIGN.values(), ids=DESIGN)
def test_the_design_keeps_every_invariant(rules: Rules) -> None:
    assert_ok(check_safety(rules))


CONVERGES = {
    "one-watcher": Rules(resumes=False),
    "a-watcher-that-reads-again": Rules(),
    "restart-and-refusal": Rules(restarts=1, refusals=1, resumes=False),
    "other-frames": Rules(room=2, other=2, resumes=False),
    "mark-removed-first": Rules(pump="mark_first", resumes=False),
}


@pytest.mark.parametrize("rules", CONVERGES.values(), ids=CONVERGES)
def test_a_watcher_that_reads_gets_the_newest_value(rules: Rules) -> None:
    assert_ok(check_converges(rules))


def test_a_watcher_that_does_not_read_does_not_hold_back_another() -> None:
    stuck = replace(TWO, resumes=False)
    assert_ok(check_converges(stuck, watcher=1))
    assert not check_converges(replace(stuck, blocks_on_slow=True), watcher=1).ok


# --- values by name (rule 15) -----------------------------------------------


@pytest.mark.parametrize("watcher", [0, 1])
def test_each_name_gets_the_newest_value_of_its_own_store(watcher: int) -> None:
    assert_ok(check_converges(NAMES, watcher=watcher))


def test_a_name_gets_its_value_while_another_name_watches_its_key() -> None:
    assert_ok(check_converges(OTHER, watcher=1))


def _foreign(w: World) -> bool:
    """Watcher 0 has a value that the holder put for name 1."""
    value = w.sides[0].watcher.value
    return value is not None and not value.none and value.owner == 1


def test_a_watch_of_the_key_of_another_name_never_gets_a_value() -> None:
    def other_has_its_value(w: World) -> bool:
        mine = w.sides[0].watcher.value
        theirs = w.sides[1].watcher.value
        return mine is not None and mine.none and theirs is not None and not theirs.none

    assert not _reachable(replace(OTHER, restarts=1), _foreign)
    assert _reachable(OTHER, other_has_its_value)


def test_one_store_for_all_names_gives_a_value_to_another_name() -> None:
    assert _reachable(replace(OTHER, reads_own=False), _foreign)


def test_a_change_for_one_name_sends_nothing_to_another_name() -> None:
    # Watcher 0 watches the key of name 1. A put for name 1 marks no watch of name 0.
    def marked(w: World) -> bool:
        return w.others[0].top > 0 and w.sides[0].slot.due and w.sides[0].slot.last_sent is not None

    assert not _reachable(replace(OTHER, drops=0), marked)
    assert _reachable(replace(OTHER, drops=0, reads_own=False), marked)


# --- states that the design can reach ---------------------------------------


def _reachable(rules: Rules, predicate: Callable[[World], bool]) -> bool:
    return witness(explore(latest_model(rules)), predicate) is not None


def _waiting(w: World) -> list[Value]:
    return [frame for frame in w.sides[0].link.values if isinstance(frame, Value)]


def _has(w: World, version: int) -> bool:
    value = w.sides[0].watcher.value
    return value is not None and value.version == version


def test_a_watcher_skips_a_version_on_one_connection() -> None:
    def skips(w: World) -> bool:
        return _has(w, 1) and [value.version for value in _waiting(w)] == [3]

    assert _reachable(STEADY, skips)


def test_a_removed_key_is_no_value_and_then_has_a_value_again() -> None:
    def removed(w: World) -> bool:
        value = w.sides[0].watcher.value
        return value is not None and value.none and value.version == 2 and w.sides[0].watcher.live

    def set_again(w: World) -> bool:
        return removed(w) and [(v.version, v.none) for v in _waiting(w)] == [(3, False)]

    assert _reachable(STEADY, removed)
    assert _reachable(STEADY, set_again)


def test_a_watcher_keeps_its_last_value_while_it_is_not_live() -> None:
    def kept(w: World) -> bool:
        watcher = w.sides[0].watcher
        return watcher.value is not None and not watcher.live and watcher.open

    assert _reachable(PLAIN, kept)


def test_a_refused_watch_is_over_and_keeps_its_last_value() -> None:
    def over(w: World) -> bool:
        watcher = w.sides[0].watcher
        return watcher.ended and watcher.value is not None and not watcher.live

    assert _reachable(replace(STEADY, refusals=1), over)


def test_after_a_restart_a_watcher_takes_a_lower_version() -> None:
    def lower_is_on_the_way(w: World) -> bool:
        return _has(w, 3) and any(v.store == 1 and v.version < 3 for v in _waiting(w))

    def took_it(w: World) -> bool:
        value = w.sides[0].watcher.value
        return value is not None and value.store == 1 and w.sides[0].watcher.live

    restart = replace(STEADY, restarts=1)
    assert _reachable(restart, lower_is_on_the_way)
    assert _reachable(restart, took_it)


def test_a_change_waits_as_a_mark_while_the_connection_has_no_room() -> None:
    def waits(w: World) -> bool:
        side = w.sides[0]
        return side.slot.due and len(side.link.values) == 1

    def behind_another_operation(w: World) -> bool:
        return waits(w) and w.sides[0].link.values == (Other(),)

    assert _reachable(Rules(drops=0, closes=False), waits)
    assert _reachable(replace(PLAIN, other=1), behind_another_operation)


def test_every_change_is_made_while_a_watcher_does_not_read() -> None:
    def all_made(w: World) -> bool:
        side = w.sides[0]
        full = len(side.link.values) == 1
        return side.watcher.stalled and full and side.slot.due and w.store.version == 3

    stalled = Rules(drops=0, closes=False, resumes=False)
    assert _reachable(stalled, all_made)
    assert not _reachable(replace(stalled, put_waits=True), all_made)


def test_a_value_on_the_way_is_dropped_after_the_watch_is_closed() -> None:
    def dropped_next(w: World) -> bool:
        return w.sides[0].watcher.closed and bool(_waiting(w))

    assert _reachable(Rules(), dropped_next)


def test_a_closed_watch_is_served_until_the_holder_reads_the_unwatch() -> None:
    def still_served(w: World) -> bool:
        side = w.sides[0]
        return side.watcher.closed and side.slot.watched and side.link.asks == ("unwatch",)

    assert _reachable(Rules(), still_served)


def test_an_old_peer_gets_no_watch_and_the_watch_is_never_live() -> None:
    def asked_or_live(w: World) -> bool:
        side = w.sides[0]
        return side.watcher.asked or side.watcher.live or bool(side.link.asks)

    old_peer = Rules(has_bit=False)
    assert not _reachable(old_peer, asked_or_live)
    assert _reachable(old_peer, lambda w: w.store.version == 3)


def test_a_connection_can_end_while_its_watcher_does_not_read() -> None:
    # What the link check does to a watcher that is silent. The convergence check, with a
    # watcher that reads again, covers what follows.
    def ended_unread(w: World) -> bool:
        side = w.sides[0]
        return side.watcher.stalled and side.link.conn == 2 and not side.watcher.asked

    assert _reachable(Rules(closes=False), ended_unread)


# --- one rule off, one property fails ----------------------------------------


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        pytest.param(
            replace(STEADY, store_goes_back=True), "settled-is-newest", id="rule-2-store-goes-back"
        ),
        pytest.param(
            replace(STEADY, has_bit=False, checks_bit=False),
            "no-protocol-error",
            id="rule-3-ignores-the-bit",
        ),
        pytest.param(
            replace(STEADY, answers_watch=False, changes=0),
            "settled-is-newest",
            id="rule-5-no-answer-to-a-watch",
        ),
        pytest.param(
            replace(STEADY, pump="value_first"),
            "settled-is-newest",
            id="rule-6-reads-the-store-before-it-waits",
        ),
        pytest.param(
            Rules(drops=0, closes=False, queues=True),
            "bounded-wire",
            id="rule-7-a-frame-for-each-change",
        ),
        pytest.param(
            replace(STEADY, pump="mark_first", sends_any_version=True, takes_higher_only=False),
            "versions-go-up",
            id="rules-8-and-9-the-same-version-twice",
        ),
        pytest.param(
            replace(STEADY, store_goes_back=True, sends_any_version=True, takes_higher_only=False),
            "versions-go-up",
            id="rules-8-and-9-a-lower-version",
        ),
        pytest.param(
            replace(PLAIN, first_any_version=False),
            "settled-is-newest",
            id="rule-9-compares-with-the-last-connection",
        ),
        pytest.param(
            replace(STEADY, first_any_version=False, restarts=1),
            "settled-is-newest",
            id="rule-9-compares-with-the-last-store",
        ),
        pytest.param(
            replace(PLAIN, reads_old_connection=True),
            "live-is-current",
            id="rule-10-watcher-reads-the-old-connection",
        ),
        pytest.param(
            replace(STEADY, reads_old_connection=True, restarts=1),
            "settled-is-newest",
            id="rule-10-watcher-reads-the-old-store",
        ),
        pytest.param(
            replace(PLAIN, holder_reads_old=True),
            "both-sides-agree",
            id="rule-10-holder-reads-the-old-connection",
        ),
        pytest.param(
            replace(PLAIN, holder_reads_old=True),
            "no-protocol-error",
            id="rule-10-the-old-watch-and-the-new-one",
        ),
        pytest.param(
            replace(PLAIN, marks_not_live=False), "live-is-current", id="rule-11-stays-live"
        ),
        pytest.param(
            replace(STEADY, remove_gets_version=False),
            "settled-is-newest",
            id="rule-12-remove-without-a-version",
        ),
        pytest.param(
            replace(STEADY, refusals=1, heeds_refusal=False),
            "both-sides-agree",
            id="rule-13-ignores-the-refusal",
        ),
        pytest.param(
            Rules(drops=0, stalls=False, sends_unwatch=False),
            "both-sides-agree",
            id="rule-14-no-unwatch",
        ),
        pytest.param(
            Rules(drops=0, stalls=False, drops_after_unwatch=False),
            "nothing-after-close",
            id="rule-14-a-value-after-the-close",
        ),
        pytest.param(
            replace(OTHER, reads_own=False),
            "reads-own-store",
            id="rule-15-one-store-for-all-names",
        ),
    ],
)
def test_a_missing_rule_breaks_its_property(rules: Rules, invariant: str) -> None:
    assert_violates(check_safety(rules, only=invariant), invariant=invariant)


@pytest.mark.parametrize(
    "rules",
    [
        pytest.param(replace(PLAIN, rewatches=False), id="rule-4-no-watch-after-a-reconnect"),
        pytest.param(replace(STEADY, answers_watch=False, changes=0), id="rule-5-no-answer"),
        pytest.param(replace(STEADY, pump="value_first"), id="rule-6-reads-the-store-early"),
        pytest.param(
            replace(STEADY, first_any_version=False, restarts=1), id="rule-9-after-a-restart"
        ),
        pytest.param(
            replace(STEADY, reads_old_connection=True, restarts=1), id="rule-10-the-old-store"
        ),
    ],
)
def test_a_missing_rule_leaves_a_watcher_without_the_newest_value(rules: Rules) -> None:
    assert not check_converges(rules).ok


@pytest.mark.parametrize(
    "rules",
    [
        pytest.param(replace(STEADY, pump="mark_first", sends_any_version=True), id="rule-9-only"),
        pytest.param(replace(STEADY, pump="mark_first", takes_higher_only=False), id="rule-8-only"),
        pytest.param(
            replace(STEADY, store_goes_back=True, takes_higher_only=False), id="rule-8-lower"
        ),
    ],
)
def test_rule_8_or_rule_9_alone_keeps_the_versions_going_up(rules: Rules) -> None:
    assert_ok(check_safety(rules, only="versions-go-up"))


def test_a_mark_removed_before_the_send_loses_no_change() -> None:
    # The plan expected this order to lose a change after a drop. It does not: the next
    # connection starts with a WATCH, and rule 5 answers it.
    assert_ok(check_safety(Rules(pump="mark_first", drops=2)))
    assert_ok(check_converges(Rules(pump="mark_first", drops=2, resumes=False)))
