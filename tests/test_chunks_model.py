"""The chunks model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, states_where, witness

from chunks import Rules, World, check_arrives, check_safety, chunks_model


@pytest.mark.parametrize(
    "rules",
    [
        Rules(),
        Rules(chunks=1, window=1),
        Rules(window=1),
        Rules(chunks=4, window=3, stops=0, budget=4),
    ],
    ids=["design", "one-chunk", "window-of-one", "larger"],
)
def test_the_design_keeps_every_invariant_and_arrives(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_arrives(rules))


def test_a_body_above_the_budget_is_refused_and_never_held() -> None:
    rules = Rules(chunks=4, budget=3)
    assert_ok(check_safety(rules))
    graph = explore(chunks_model(rules))
    assert witness(graph, lambda w: w.sender_over and w.receiver_over) is not None
    assert not states_where(graph, lambda w: w.given > 0 or bool(w.parts))


@pytest.fixture(scope="module")
def reached() -> Callable[[Callable[[World], bool]], bool]:
    graph = explore(chunks_model(Rules()))
    return lambda predicate: witness(graph, predicate) is not None


# States that the design reaches, by name.
REACHED: dict[str, Callable[[World], bool]] = {
    "goes-on": lambda w: w.cuts == 1 and w.next == 2 and len(w.parts) == 2 and not w.restarts,
    "given-twice": lambda w: w.restarts == 1 and w.given == 2,
    "second-body": lambda w: w.new_bodies == 1 and w.kept == 1 and w.parts == (1,),
    "refused": lambda w: w.refusals == 1 and w.sender_over,
    "stopped": lambda w: w.stops == 1 and w.receiver_over and w.sender_over,
    "stop-lost": lambda w: w.stops == 1 and not w.up and not w.receiver_over and bool(w.parts),
}


@pytest.mark.parametrize("name", REACHED)
def test_the_design_reaches(reached: Callable[[Callable[[World], bool]], bool], name: str) -> None:
    assert reached(REACHED[name])


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        (Rules(waits_for_offset=False), "no-gap"),
        (Rules(reads_old=True), "no-gap"),
        (Rules(keeps_partial=False), "goes-on"),
        (Rules(remembers_done=False, restarts=0), "given-once"),
        (Rules(checks_tag=False), "one-body"),
        (Rules(frees=False), "freed"),
        (Rules(reserves=False, chunks=4, budget=3), "bounded"),
        (Rules(sender_ends=False), "ends"),
    ],
    ids=[
        "no-wait",
        "old-connection",
        "drops-partial",
        "forgets-done",
        "no-tag",
        "keeps",
        "no-reserve",
        "goes",
    ],
)
def test_without_a_rule_its_property_fails(rules: Rules, invariant: str) -> None:
    model = chunks_model(rules)
    only = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(only), invariant=invariant)
