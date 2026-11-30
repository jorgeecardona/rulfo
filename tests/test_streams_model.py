"""The streams model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, witness

from streams import Rules, World, check_completes, check_safety, streams_model


def test_the_design_keeps_every_invariant_and_completes() -> None:
    assert_ok(check_safety(Rules()))
    assert_ok(check_completes(Rules()))


# States that the design reaches, by name.
REACHED: dict[str, Callable[[World], bool]] = {
    "request-waits-for-the-clock": lambda w: bool(w.request) and not w.clock,
    "stopped-before-it-started": lambda w: w.stop_read and w.replies == 0 and not w.running,
    "completed": lambda w: w.completed,
}


@pytest.mark.parametrize("name", REACHED)
def test_the_design_reaches(name: str) -> None:
    assert witness(explore(streams_model(Rules())), REACHED[name]) is not None


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        (Rules(waits_for_clock=False), "no-protocol-error"),
        (Rules(stop_follows=False), "stop-holds"),
    ],
    ids=["no-clock", "stop-overtakes"],
)
def test_without_a_rule_its_property_fails(rules: Rules, invariant: str) -> None:
    model = streams_model(rules)
    only = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(only), invariant=invariant)


@pytest.mark.parametrize(
    "rules",
    [Rules(replies_follow=False), Rules(end_follows=False)],
    ids=["reply-overtakes", "end-overtakes"],
)
def test_frames_of_one_id_on_two_streams_leave_a_request_that_never_completes(
    rules: Rules,
) -> None:
    assert not check_completes(rules).ok
