"""The chunks model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, witness

from chunks import Rules, World, check_arrives, check_safety, chunks_model


@pytest.mark.parametrize(
    "rules",
    [Rules(), Rules(chunks=1, window=1), Rules(window=1), Rules(chunks=4, window=3, cuts=3)],
    ids=["design", "one-chunk", "window-of-one", "larger"],
)
def test_the_design_keeps_every_invariant_and_arrives(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_arrives(rules))


def _reachable(predicate: Callable[[World], bool]) -> bool:
    return witness(explore(chunks_model(Rules())), predicate) is not None


def test_a_transfer_goes_on_in_the_middle_after_a_cut() -> None:
    assert _reachable(lambda w: w.cuts == 1 and w.next == 2 and w.have == 2 and w.restarts == 0)


def test_a_restart_starts_the_transfer_again_and_gives_the_body_twice() -> None:
    assert _reachable(lambda w: w.restarts == 1 and w.highest > 0 and w.next == 0)
    assert _reachable(lambda w: w.given == 2)


def _only(rules: Rules, invariant: str) -> None:
    model = chunks_model(rules)
    one = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(one), invariant=invariant)


def test_sending_without_the_receivers_number_leaves_a_gap() -> None:
    _only(Rules(waits_for_offset=False), "no-gap")


def test_reading_an_old_connection_breaks_the_order() -> None:
    _only(Rules(reads_old=True), "no-gap")


def test_a_receiver_that_drops_the_chunks_makes_the_sender_start_again() -> None:
    _only(Rules(keeps_partial=False), "goes-on")


def test_a_receiver_that_forgets_a_given_body_gives_it_twice() -> None:
    _only(Rules(remembers_done=False, restarts=0), "given-once")
