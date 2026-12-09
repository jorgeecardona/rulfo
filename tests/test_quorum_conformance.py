"""``request_quorum`` decides as the quorum model does, in every state that the model reaches.

For each reachable state the answers that the call has read are turned into ``Result`` objects.
``decide`` must give the outcome of the model, and what the call knows of each party must match
the report of the model. The deadline is the one action the code takes from its requests: when
every request ended, ``over`` is true.
"""

from __future__ import annotations

import pytest
from musil import explore

from quorum import Answer, Rules, World, quorum_model
from quorum import Known as ModelKnown
from rulfo import Known, Outcome, QuorumOutcome, Result
from rulfo._quorum import decide, known_of

OUTCOME = {
    "completed": Outcome.COMPLETED,
    "busy": Outcome.BUSY,
    "unroutable": Outcome.UNROUTABLE,
}
KNOWN: dict[ModelKnown, Known] = {
    "completed": Known.COMPLETED,
    "refused": Known.REFUSED,
    "unknown": Known.UNKNOWN,
}


def result(answer: Answer | None) -> Result | None:
    return None if answer is None else Result(OUTCOME[answer], ())


@pytest.mark.parametrize(
    "rules",
    [Rules(), Rules(need=1), Rules(need=3), Rules(parties=4, need=2, losses=2)],
    ids=["two-of-three", "any", "all", "two-of-four"],
)
def test_the_code_decides_as_the_model_does(rules: Rules) -> None:
    graph = explore(quorum_model(rules))
    checked = 0
    for world in graph.states:
        assert isinstance(world, World)
        results = [result(answer) for answer in world.seen]
        decided = decide(rules.need, results)
        if world.outcome in (None, "expired"):
            assert decided is None, world
        else:
            assert decided is QuorumOutcome(world.outcome), world
        if world.outcome == "expired":
            assert decide(rules.need, results, over=True) is QuorumOutcome.EXPIRED, world
        if world.report is not None:
            assert tuple(known_of(r) for r in results) == tuple(KNOWN[k] for k in world.report)
        checked += 1
    assert checked > 100
