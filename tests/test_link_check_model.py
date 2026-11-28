"""The link check model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest
from musil import assert_ok, assert_violates, explore, witness

from link_check import Rules, World, check_detection, check_safety, link_check_model

HEALTHY = Rules(crashes=0, cuts=0)
# B sends a PING three times less often than A, and A's own silence setting is short.
UNEQUAL = replace(HEALTHY, ping_a=1, silence_a=2, ping_b=3, silence_b=9)

DESIGN = {
    "one-crash-one-cut": Rules(),
    "healthy": HEALTHY,
    "large-frame": replace(HEALTHY, data=1),
    "large-frame-and-faults": Rules(data=1),
    "one-gap": Rules(stops=1),
    "two-gaps": replace(HEALTHY, stops=2),
    "three-gaps": replace(HEALTHY, stops=3),
    "two-gaps-unequal": replace(HEALTHY, ping_b=3, silence_b=6, stops=2),
    "gap-and-large-frame": replace(HEALTHY, stops=1, data=1),
    "unequal": UNEQUAL,
    "unequal-with-a-gap": replace(UNEQUAL, stops=1),
    "old-peer": Rules(checked=False),
}


@pytest.mark.parametrize("rules", DESIGN.values(), ids=DESIGN)
def test_the_design_keeps_every_invariant(rules: Rules) -> None:
    assert_ok(check_safety(rules))


@pytest.mark.parametrize(
    "rules",
    [Rules(), Rules(data=1), replace(UNEQUAL, crashes=1, cuts=1)],
    ids=["one-crash-one-cut", "large-frame", "unequal"],
)
def test_a_crash_or_a_cut_is_noticed(rules: Rules) -> None:
    assert_ok(check_detection(rules))


# --- states that the design can reach ---------------------------------------


def _reachable(rules: Rules, predicate: Callable[[World], bool]) -> bool:
    return witness(explore(link_check_model(rules)), predicate) is not None


def test_a_cut_is_reported_as_silent() -> None:
    assert _reachable(
        Rules(crashes=0), lambda w: w.cut and any(side.gone == "silent" for side in w.sides)
    )


def test_a_crashed_side_is_reported_as_silent() -> None:
    assert _reachable(Rules(cuts=0), lambda w: w.sides[0].crashed and w.sides[1].gone == "silent")


def test_a_side_that_stops_for_long_is_reported_by_the_other() -> None:
    assert _reachable(
        replace(HEALTHY, stops=1),
        lambda w: w.sides[0].stopped_long and w.sides[1].gone == "silent",
    )


def test_two_sides_that_stop_together_can_both_go_on() -> None:
    assert _reachable(
        replace(HEALTHY, stops=2),
        lambda w: all(s.stopped_long and s.running and s.gone is None for s in w.sides),
    )


# --- one rule off, one property fails ----------------------------------------


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        pytest.param(replace(HEALTHY, pings=False), "no-false-gone", id="no-periodic-ping"),
        pytest.param(
            replace(HEALTHY, data=1, any_byte=False), "no-false-gone", id="only-a-ping-counts"
        ),
        pytest.param(replace(UNEQUAL, uses_their_ping=False), "no-false-gone", id="own-limit-only"),
        pytest.param(replace(HEALTHY, stops=1, gaps_count=True), "no-false-gone", id="gaps-count"),
        pytest.param(
            Rules(crashes=0, closes_early=True),
            "silent-only-after-the-limit",
            id="closes-at-the-limit",
        ),
        pytest.param(
            Rules(crashes=0, sending_counts=True), "gone-is-not-late", id="sending-counts"
        ),
        pytest.param(
            replace(HEALTHY, checked=False, ignores_bit=True),
            "unchecked-is-never-silent",
            id="ignores-the-bit",
        ),
        pytest.param(
            replace(HEALTHY, data=1, queues_every_ping=True),
            "one-ping-waits",
            id="queues-every-ping",
        ),
    ],
)
def test_a_missing_rule_breaks_its_property(rules: Rules, invariant: str) -> None:
    assert_violates(check_safety(rules), invariant=invariant)


def test_a_limit_of_one_ping_time_reports_a_side_after_a_short_gap() -> None:
    def false_report(w: World) -> bool:
        return w.sides[0].gone == "silent" and not w.sides[1].stopped_long

    one_ping_time = replace(UNEQUAL, stops=1, factor=1)
    assert _reachable(one_ping_time, false_report)
    assert not _reachable(replace(UNEQUAL, stops=1), false_report)


def test_a_pause_that_counts_in_full_reports_early() -> None:
    def early(w: World) -> bool:
        side = w.sides[1]
        return side.gone == "silent" and side.unheard == 0

    assert _reachable(replace(HEALTHY, stops=2, gaps_count=True), early)
    assert not _reachable(replace(HEALTHY, stops=2), early)


def test_without_the_check_a_crash_is_never_noticed() -> None:
    assert not check_detection(Rules(checks=False)).ok
