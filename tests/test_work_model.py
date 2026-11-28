"""The work model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, witness

from work import Rules, World, check_safety, work_model


@pytest.mark.parametrize(
    "rules",
    [Rules(), Rules(workers=1), Rules(workers=3, losses=2), Rules(losses=0, offline=False)],
    ids=["two-workers", "one-worker", "three-workers", "no-faults"],
)
def test_the_design_keeps_every_invariant(rules: Rules) -> None:
    assert_ok(check_safety(rules))


def _reachable(predicate: Callable[[World], bool], rules: Rules | None = None) -> bool:
    return witness(explore(work_model(rules or Rules())), predicate) is not None


def test_the_second_worker_runs_after_the_first_refused() -> None:
    assert _reachable(lambda w: w.outcome == "completed" and w.busy_seen and w.workers[1].ran)


def test_every_outcome_is_reached() -> None:
    for outcome in ("completed", "busy", "expired", "unroutable"):
        assert _reachable(lambda w, wanted=outcome: w.outcome == wanted), outcome


def test_an_expired_call_can_have_run_the_task() -> None:
    assert _reachable(lambda w: w.outcome == "expired" and w.workers[0].ran)


def test_trying_the_next_worker_after_expired_runs_the_task_twice() -> None:
    rules = Rules(next_after=frozenset({"busy", "unroutable", "expired"}))
    assert_violates(check_safety(rules), invariant="at-most-one-ran")


@pytest.mark.parametrize("invariant", ["at-most-one-ran", "refused-means-nothing-ran"])
def test_a_busy_after_a_part_of_the_task_breaks_what_busy_says(invariant: str) -> None:
    model = work_model(Rules(refuses_before_work=False))
    only = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(only), invariant=invariant)
