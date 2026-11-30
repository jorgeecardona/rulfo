"""The network model: each property holds under the design and fails without its rule."""

from __future__ import annotations

import pytest
from musil import assert_ok, assert_violates, explore, witness

from network import Rules, check_arrives, check_safety, network_model


@pytest.mark.parametrize(
    "rules",
    [
        Rules(),
        Rules(versions=1),
        Rules(versions=1, restarts=2),
        Rules(lossy=False),
        Rules(duplicating=False),
    ],
    ids=["all-faults", "one-version", "two-restarts", "no-loss", "no-repeats"],
)
def test_the_design_keeps_every_invariant_and_arrives(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_arrives(rules))


def test_a_lost_answer_is_reached() -> None:
    graph = explore(network_model(Rules()))
    behind = witness(graph, lambda w: w.got == (0, 2) and w.answered == (0, 0) and not w.answers)
    assert behind is not None


def test_a_watcher_that_ignores_the_start_misses_what_a_restarted_holder_says() -> None:
    assert not check_arrives(Rules(counts_starts=False)).ok


def test_taking_any_version_lets_the_value_go_back() -> None:
    assert_violates(check_safety(Rules(takes_only_higher=False)), invariant="never-goes-back")


def test_without_a_resend_the_last_version_can_be_lost_for_ever() -> None:
    assert_violates(check_arrives(Rules(resends=False)), kind="p-unreachable")


def test_without_loss_no_resend_is_needed() -> None:
    assert_ok(check_arrives(Rules(resends=False, lossy=False)))
