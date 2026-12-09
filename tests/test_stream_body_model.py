"""The streamed body model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, witness

from stream_body import (
    Rules,
    World,
    check_arrives,
    check_receiver_ends,
    check_safety,
    stream_body_model,
)


@pytest.mark.parametrize(
    "rules",
    [Rules(), Rules(pieces=1, window=1), Rules(window=1), Rules(pieces=4, window=2)],
    ids=["design", "one-piece", "window-of-one", "larger"],
)
def test_the_design_keeps_every_invariant_and_ends(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_arrives(rules))
    assert_ok(check_receiver_ends(rules))


# States that the design reaches, by name.
REACHED: dict[str, Callable[[World], bool]] = {
    "delivered": lambda w: w.sender == "done" and w.whole and w.got == 3,
    "text-while-sending": lambda w: w.text and not w.finished,
    "overflow": lambda w: w.sender == "failed" and w.produced - w.taken == 2 and not w.aborts,
    "failed-after-a-cut": lambda w: w.cuts == 1 and w.failed,
    "whole-but-the-sender-does-not-know": lambda w: w.whole and w.sender == "failed",
    "starts-before-the-end": lambda w: w.started and not w.finished and not w.whole,
    "ended-early": lambda w: w.sender == "ended" and not w.whole and w.got > 0,
    "ended-while-pieces-are-on-the-way": lambda w: w.ended and bool(w.forward),
    "back-and-still-failed": lambda w: w.cuts == 1 and w.reconnects == 1 and w.up and w.failed,
}


@pytest.mark.parametrize("name", REACHED)
def test_the_design_reaches(name: str) -> None:
    assert witness(explore(stream_body_model(Rules())), REACHED[name]) is not None


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        (Rules(fails_on_overflow=False), "bounded"),
        (Rules(ends_on_end=False), "whole-is-whole"),
        (Rules(done_on_answer=False), "done-is-true"),
        (Rules(drops_after_end=False), "ended-takes-none"),
        (Rules(resumes=True), "whole-is-whole"),
    ],
    ids=["keeps-everything", "cut-is-the-end", "done-too-early", "takes-after-end", "resumes"],
)
def test_without_a_rule_its_property_fails(rules: Rules, invariant: str) -> None:
    model = stream_body_model(rules)
    only = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(only), invariant=invariant)


def test_a_receiver_that_waits_for_the_text_to_be_read_gets_no_whole_body() -> None:
    assert not check_arrives(Rules(takes_while_text_waits=False)).ok


def test_without_a_deadline_a_receiver_can_wait_for_ever() -> None:
    assert not check_receiver_ends(Rules(deadline=False)).ok
