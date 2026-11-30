"""The publish model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, witness

from publish import Rules, World, check_publishes, check_safety, publish_model


@pytest.mark.parametrize(
    "rules",
    [Rules(), Rules(queue=1), Rules(events=3, cuts=2)],
    ids=["design", "queue-of-one", "two-cuts"],
)
def test_the_design_keeps_every_invariant_and_goes_on(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_publishes(rules))


# States that the design reaches, by name.
REACHED: dict[str, Callable[[World], bool]] = {
    "one-reads-all-one-none": lambda w: (
        w.subscribers[0].got == (1, 2, 3, 4) and not w.subscribers[1].got
    ),
    "told-of-a-gap": lambda w: w.subscribers[0].missed > 0,
    "lost-on-a-cut": lambda w: w.cuts == 1 and w.subscribers[0].missed == 1,
    "told-of-the-last-events": lambda w: (
        w.published == 4 and w.cuts == 1 and w.subscribers[0].missed == 4
    ),
}


@pytest.mark.parametrize("name", REACHED)
def test_the_design_reaches(name: str) -> None:
    assert witness(explore(publish_model(Rules())), REACHED[name]) is not None


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        (Rules(drops_oldest=False), "bounded"),
        (Rules(resends=True), "no-number-twice"),
        (Rules(says_newest=False), "told"),
    ],
    ids=["keeps-everything", "sends-old-again", "says-nothing"],
)
def test_without_a_rule_its_property_fails(rules: Rules, invariant: str) -> None:
    model = publish_model(rules)
    only = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(only), invariant=invariant)


def test_a_publisher_that_waits_stops_for_a_subscriber_that_does_not_read() -> None:
    assert not check_publishes(Rules(waits=True)).ok
