"""The quorum model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, witness

from quorum import Rules, World, check_ends, check_safety, quorum_model


@pytest.mark.parametrize(
    "rules",
    [
        Rules(),
        Rules(need=1),
        Rules(need=3),
        Rules(parties=4, need=2, losses=2),
        Rules(lost_stops=0),
        Rules(twins=True),
    ],
    ids=["two-of-three", "any", "all", "two-of-four", "no-stop-lost", "one-party-twice"],
)
def test_the_design_keeps_every_invariant_and_ends(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_ends(rules))


# States that the design reaches, by name.
REACHED: dict[str, Callable[[World], bool]] = {
    "reached": lambda w: w.outcome == "reached",
    "unreachable": lambda w: w.outcome == "unreachable",
    "expired": lambda w: w.outcome == "expired",
    "reached-while-one-runs": lambda w: (
        w.outcome == "reached" and any(p.running for p in w.parties)
    ),
    "unreachable-after-work": lambda w: (
        w.outcome == "unreachable" and any(p.finished for p in w.parties)
    ),
    "expired-although-enough-finished": lambda w: (
        w.outcome == "expired" and sum(p.finished for p in w.parties) >= 2
    ),
    "stopped-before-run": lambda w: w.outcome is not None and any(p.cancelled for p in w.parties),
    "finished-after-stop-was-lost": lambda w: any(
        p.stop == "lost" and p.finished for p in w.parties
    ),
    "finished-after-stop": lambda w: any(p.stop == "read" and p.finished for p in w.parties),
}


@pytest.mark.parametrize("name", REACHED)
def test_the_design_reaches(name: str) -> None:
    assert witness(explore(quorum_model(Rules())), REACHED[name]) is not None


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        (Rules(counts_completed_only=False), "reached-is-true"),
        (Rules(gives_up="early"), "unreachable-is-true"),
        (Rules(gives_up="late"), "decided"),
        (Rules(says_unknown=False), "refused-did-nothing"),
        (Rules(ends_once=False), "final"),
        (Rules(stops=False), "stopped"),
        (Rules(twins=True, refuses_repeats=False), "reached-is-true"),
    ],
    ids=[
        "counts-refusals",
        "gives-up-early",
        "gives-up-late",
        "guesses",
        "late-answers",
        "no-stop",
        "repeats",
    ],
)
def test_without_a_rule_its_property_fails(rules: Rules, invariant: str) -> None:
    model = quorum_model(rules)
    only = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(only), invariant=invariant)


def test_a_call_that_names_one_party_twice_sends_nothing() -> None:
    """The design raises before it sends, so no request is ever read."""
    graph = explore(quorum_model(Rules(twins=True)))
    assert len(graph.edges) == 1
    assert all(world.raised for world in graph.states)
