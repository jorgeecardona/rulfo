"""The request model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest
from musil import assert_ok, assert_violates, explore, witness

from request_reply import Rules, World, check_ends, check_safety, request_model

NO_FAULTS = Rules(may_hang=False, crashes=0, disconnects=0)


def _reachable(rules: Rules, predicate: Callable[[World], bool]) -> bool:
    return witness(explore(request_model(rules)), predicate) is not None


@pytest.mark.parametrize(
    "rules",
    [
        Rules(),
        Rules(repliers=0),
        Rules(repliers=2, max_replies=1),
        Rules(refusals=2),
        Rules(repliers=2, max_replies=1, refusals=3),
    ],
    ids=["one-replier", "no-replier", "two-repliers", "two-refusals", "two-repliers-refusing"],
)
def test_the_design_keeps_every_invariant_and_always_ends(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_ends(rules))


def test_a_request_can_end_completed_with_zero_replies() -> None:
    assert _reachable(Rules(), lambda s: s.outcome == "completed" and s.streams[0].received == 0)


def test_a_request_can_end_completed_with_many_replies() -> None:
    assert _reachable(Rules(), lambda s: s.outcome == "completed" and s.streams[0].received == 2)


def test_two_repliers_can_both_reply() -> None:
    assert _reachable(
        Rules(repliers=2, max_replies=1),
        lambda s: s.outcome == "completed" and all(st.received == 1 for st in s.streams),
    )


def test_a_crashed_replier_gives_expired_and_keeps_the_replies_that_arrived() -> None:
    assert _reachable(
        Rules(),
        lambda s: (
            s.outcome == "expired"
            and s.repliers[0].phase == "crashed"
            and s.streams[0].received == 1
        ),
    )


def test_one_dead_replier_of_two_gives_expired_not_completed() -> None:
    rules = Rules(repliers=2, max_replies=1)
    dead_before_end = _reachable(
        rules,
        lambda s: (
            s.outcome == "completed"
            and any(
                r.phase in ("hung", "crashed") and not st.ended
                for r, st in zip(s.repliers, s.streams, strict=True)
            )
        ),
    )
    assert not dead_before_end


def test_no_replier_is_unroutable_and_never_waits_for_the_deadline() -> None:
    assert _reachable(Rules(repliers=0), lambda s: s.outcome == "unroutable")
    assert not _reachable(Rules(repliers=0), lambda s: s.outcome == "expired")
    assert_violates(
        check_safety(Rules(repliers=0, detects_no_replier=False)),
        invariant="unroutable-iff-no-replier",
    )


@pytest.mark.parametrize(
    "rules",
    [
        Rules(deadline=False, crashes=0, disconnects=0),
        Rules(deadline=False, may_hang=False, disconnects=0),
        Rules(deadline=False, may_hang=False, crashes=0),
    ],
    ids=["hung-handler", "crashed-replier", "lost-frame"],
)
def test_without_a_deadline_one_fault_leaves_the_request_open(rules: Rules) -> None:
    assert not check_ends(rules).ok


def test_without_a_deadline_and_without_faults_the_request_still_ends() -> None:
    assert_ok(check_ends(Rules(deadline=False, may_hang=False, crashes=0, disconnects=0)))


def test_a_repeated_request_runs_twice_on_a_replier_that_does_not_dedup() -> None:
    assert_violates(
        check_safety(Rules(dedup=False, redeliver="to_all")), invariant="runs-at-most-once"
    )


def test_a_replier_that_does_not_dedup_gets_no_repeat() -> None:
    assert_ok(check_safety(Rules(dedup=False)))


@pytest.mark.parametrize(
    "rules",
    [Rules(forget="when_not_running"), Rules(forget="any_time")],
    ids=["when-not-running", "any-time"],
)
def test_forgetting_the_id_before_the_deadline_runs_the_request_twice(rules: Rules) -> None:
    assert_violates(check_safety(rules), invariant="runs-at-most-once", via=["R0_forget"])


def test_an_end_without_the_reply_count_hides_a_lost_reply() -> None:
    assert_violates(
        check_safety(Rules(checks_reply_count=False)),
        invariant="completed-has-every-reply",
        via=["R0_disconnect"],
    )
    assert_ok(check_safety(Rules(checks_reply_count=False, disconnects=0)))


def test_a_reply_after_the_outcome_reaches_the_caller_unless_dropped() -> None:
    assert_violates(
        check_safety(Rules(drops_late_replies=False)), invariant="no-reply-after-the-end"
    )


def test_the_fault_free_model_is_a_strict_subset() -> None:
    assert_ok(check_safety(NO_FAULTS))
    assert not _reachable(NO_FAULTS, lambda s: s.outcome == "expired" and s.streams[0].ended)


def test_a_replier_that_refuses_gives_busy_and_runs_nothing() -> None:
    assert _reachable(Rules(), lambda s: s.outcome == "busy" and s.repliers[0].runs == 0)
    assert not _reachable(Rules(), lambda s: s.outcome == "busy" and s.repliers[0].runs > 0)


def test_without_a_refusal_there_is_no_busy() -> None:
    assert not _reachable(Rules(refusals=0), lambda s: s.outcome == "busy")


def test_a_second_copy_on_the_same_connection_makes_busy_wrong() -> None:
    assert_violates(
        check_safety(Rules(repeat="any_time")),
        invariant="refused-did-not-run",
        via=["R0_refuse", "redeliver"],
    )


def test_refusing_a_repeat_makes_busy_wrong_when_the_old_copy_is_read_late() -> None:
    assert_violates(
        check_safety(Rules(refuses_repeats=True)),
        invariant="refused-did-not-run",
        via=["R0_disconnect", "R0_refuse", "R0_receive_old"],
    )


def test_reading_the_old_connection_makes_busy_wrong() -> None:
    assert_violates(
        check_safety(Rules(reads_old_connection=True)),
        invariant="refused-did-not-run",
        via=["R0_refuse", "R0_disconnect"],
    )


def test_a_second_copy_at_any_time_still_runs_at_most_once() -> None:
    assert_ok(check_safety(Rules(repeat="any_time", refusals=0)))


def test_a_retry_after_busy_can_complete() -> None:
    assert _reachable(Rules(), lambda s: s.retries == 1 and s.outcome == "completed")


def test_a_second_busy_after_a_retry_can_happen_and_still_means_nothing_ran() -> None:
    rules = Rules(refusals=2)
    assert _reachable(rules, lambda s: s.retries == 1 and s.outcome == "busy")
    assert not _reachable(rules, lambda s: s.outcome == "busy" and s.repliers[0].runs > 0)


def test_two_repliers_that_both_refused_can_complete_after_a_retry() -> None:
    assert _reachable(
        Rules(repliers=2, max_replies=1, refusals=2),
        lambda s: s.retries == 1 and s.outcome == "completed",
    )


TWO_NO_FAULTS = Rules(
    repliers=2, max_replies=1, may_hang=False, crashes=0, disconnects=0, retry="any_refused"
)


def test_a_retry_when_one_replier_ran_can_never_complete() -> None:
    assert not _reachable(TWO_NO_FAULTS, lambda s: s.retries == 1 and s.outcome == "completed")


def test_without_a_deadline_such_a_retry_stays_open() -> None:
    assert not check_ends(replace(TWO_NO_FAULTS, deadline=False)).ok
    assert_ok(check_ends(replace(TWO_NO_FAULTS, deadline=False, retry="all_refused")))


def test_such_a_retry_without_dedup_runs_twice() -> None:
    assert_violates(
        check_safety(replace(TWO_NO_FAULTS, dedup=False)),
        invariant="runs-at-most-once",
        via=["retry"],
    )


def test_a_retry_when_every_replier_refused_needs_no_dedup() -> None:
    assert_ok(check_safety(Rules(repliers=2, max_replies=1, dedup=False, refusals=2)))


@pytest.mark.parametrize("last_run_on", [0, 1], ids=["old-copy-read-late", "late-repeat"])
def test_an_id_kept_only_until_its_own_deadline_runs_twice(last_run_on: int) -> None:
    def twice(s: World) -> bool:
        r = s.repliers[0]
        return r.runs == 2 and r.taken is not None and r.taken.conn == last_run_on

    rules = Rules(forget="after_own_deadline", refusals=0)
    assert _reachable(rules, twice)
    design = replace(rules, forget="after_every_deadline")
    assert not _reachable(design, lambda s: s.repliers[0].runs == 2)


def test_a_replier_can_run_a_request_after_the_requester_expired() -> None:
    assert _reachable(Rules(), lambda s: s.outcome == "expired" and s.repliers[0].phase == "taken")


def test_an_id_forgotten_after_every_deadline_never_runs_again() -> None:
    assert_ok(check_safety(Rules(forget="after_every_deadline", refusals=0, disconnects=2)))


def test_a_refusal_after_the_connection_closed_sends_nothing() -> None:
    # Completed after a refusal and without a retry: the requester never heard of the refusal,
    # and the copy sent again ran.
    assert _reachable(
        Rules(), lambda s: s.refusals == 1 and s.retries == 0 and s.outcome == "completed"
    )


def test_answering_a_refusal_on_the_new_connection_makes_busy_wrong() -> None:
    assert_violates(
        check_safety(Rules(refuses_on_closed=True)),
        invariant="refused-did-not-run",
        via=["R0_disconnect", "R0_refuse"],
    )


def _completed_after_a_lost_end(s: World) -> bool:
    return s.outcome == "completed" and s.repliers[0].lost_end


def test_a_lost_end_can_still_end_completed_when_replies_are_sent_again() -> None:
    assert _reachable(Rules(), _completed_after_a_lost_end)


def test_a_lost_end_gives_no_completed_without_sending_again() -> None:
    assert not _reachable(Rules(replays=False), _completed_after_a_lost_end)


def test_taking_any_reply_number_delivers_a_reply_twice() -> None:
    assert_violates(
        check_safety(Rules(takes_next_only=False)),
        invariant="no-reply-twice",
        via=["R0_disconnect", "R0_replay"],
    )


def test_without_sending_again_no_reply_arrives_twice_anyway() -> None:
    assert_ok(check_safety(Rules(takes_next_only=False, replays=False)))


TAKEOVER = Rules(takeovers=1)


TWO_TAKEOVER = Rules(repliers=2, max_replies=1, takeovers=1, disconnects=0)


@pytest.mark.parametrize(
    "rules",
    [TAKEOVER, replace(TWO_TAKEOVER, crashes=0, may_hang=False)],
    ids=["one-replier", "two-repliers"],
)
def test_a_takeover_keeps_every_invariant_and_always_ends(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_ends(rules))


@pytest.mark.parametrize(
    "rules",
    [
        Rules(takeovers=2, refusals=2),
        Rules(takeovers=1, disconnects=2, redeliveries=2),
        TWO_TAKEOVER,
    ],
    ids=["two-takeovers", "two-drops", "two-repliers-crash-and-hang"],
)
def test_a_takeover_with_more_faults_keeps_every_invariant(rules: Rules) -> None:
    assert_ok(check_safety(rules))


def test_a_takeover_can_happen_after_the_request_ran_and_then_complete() -> None:
    assert _reachable(TAKEOVER, lambda s: s.repliers[0].waiting and s.repliers[0].runs == 1)
    assert _reachable(
        TAKEOVER,
        lambda s: (
            s.takeovers == 1
            and s.outcome == "completed"
            and s.repliers[0].lost_end
            and s.streams[0].received == 2
        ),
    )


def test_a_takeover_copy_can_be_the_one_that_runs() -> None:
    def ran_the_new_copy(s: World) -> bool:
        r = s.repliers[0]
        return r.runs == 1 and r.conn == 1 and bool(r.old) and s.outcome == "completed"

    assert _reachable(Rules(takeovers=1, disconnects=0), ran_the_new_copy)


def test_after_a_takeover_the_outcome_is_never_busy_or_unroutable() -> None:
    def wrong(s: World) -> bool:
        return s.takeovers > 0 and s.outcome in ("busy", "unroutable")

    assert not _reachable(Rules(takeovers=2, refusals=2), wrong)
    # A refusal can still happen after a takeover: it is not sent, and the new copy runs.
    assert _reachable(
        TAKEOVER, lambda s: s.takeovers == 1 and s.refusals == 1 and s.outcome == "completed"
    )


def test_a_takeover_copy_that_is_not_marked_makes_busy_wrong() -> None:
    assert_violates(
        check_safety(Rules(takeovers=1, marks_takeover=False)),
        invariant="refused-did-not-run",
        via=["takeover", "R0_connect", "R0_refuse", "R0_receive_old"],
    )


def test_a_takeover_that_does_not_wait_for_a_connection_makes_unroutable_wrong() -> None:
    assert_violates(
        check_safety(Rules(takeovers=1, takeover_waits=False)),
        invariant="unroutable-did-not-run",
        via=["takeover", "R0_no_connection"],
        where=lambda s: s.repliers[0].runs == 1,
    )


def test_a_takeover_without_a_connection_waits_and_expires_at_the_deadline() -> None:
    assert _reachable(TAKEOVER, lambda s: s.outcome == "expired" and s.repliers[0].waiting)
    assert_ok(check_ends(replace(TAKEOVER, crashes=0, may_hang=False, disconnects=0)))


def test_there_is_no_takeover_for_a_replier_that_does_not_dedup() -> None:
    rules = Rules(dedup=False, takeovers=1, disconnects=0)
    assert_ok(check_safety(rules))
    assert not _reachable(rules, lambda s: s.takeovers > 0)
    assert_violates(
        check_safety(replace(rules, redeliver="to_all")),
        invariant="runs-at-most-once",
        via=["takeover", "R0_connect"],
    )


UNCONNECTED = Rules(may_start_unconnected=True, takeovers=1)


def test_a_first_send_without_a_connection_is_unroutable_and_nothing_runs() -> None:
    def unroutable_with_a_replier(s: World) -> bool:
        return s.outcome == "unroutable" and len(s.repliers) == 1

    assert_ok(check_safety(UNCONNECTED))
    assert_ok(check_ends(UNCONNECTED))
    assert _reachable(UNCONNECTED, unroutable_with_a_replier)
    assert not _reachable(UNCONNECTED, lambda s: s.unconnected and s.outcome == "expired")
    assert_violates(
        check_safety(replace(UNCONNECTED, detects_no_replier=False)),
        invariant="unroutable-iff-no-replier",
        via=["send_unconnected"],
    )


STOP = Rules(abandons=True)


@pytest.mark.parametrize(
    "rules",
    [
        STOP,
        replace(STOP, sends_stop=False),
        replace(STOP, takeovers=1),
        replace(STOP, refusals=2, disconnects=2, redeliveries=2),
        replace(STOP, repliers=2, max_replies=1, crashes=0),
    ],
    ids=["one-replier", "no-stop-bit", "takeover", "more-faults", "two-repliers"],
)
def test_a_requester_that_stops_waiting_keeps_every_invariant(rules: Rules) -> None:
    assert_ok(check_safety(rules))


def test_a_requester_that_stops_waiting_is_done_without_an_outcome() -> None:
    assert_ok(check_ends(STOP))
    assert _reachable(STOP, lambda s: s.abandoned and s.past_deadline and s.outcome is None)
    assert not _reachable(STOP, lambda s: s.abandoned and s.outcome is not None)


def test_a_stop_cancels_a_handler_that_runs_and_one_that_did_not_start() -> None:
    def stopped_after_a_reply(s: World) -> bool:
        r = s.repliers[0]
        return r.phase == "stopped" and r.runs == 1 and r.sent == 1

    assert _reachable(STOP, stopped_after_a_reply)
    assert _reachable(STOP, lambda s: s.repliers[0].phase == "stopped" and s.repliers[0].runs == 0)


def test_a_stopped_handler_never_ends() -> None:
    assert not _reachable(STOP, lambda s: s.repliers[0].stopped and s.repliers[0].phase == "ended")


def test_a_stop_for_an_ended_request_changes_nothing() -> None:
    def ended_and_read_the_stop(s: World) -> bool:
        r = s.repliers[0]
        return s.abandoned and r.phase == "ended" and not r.inbox and not r.old and r.conn == 0

    rules = replace(STOP, disconnects=0, crashes=0, may_hang=False)
    assert _reachable(rules, ended_and_read_the_stop)
    assert not _reachable(rules, lambda s: s.repliers[0].stopped and s.streams[0].ended)


def test_without_a_stop_the_handler_runs_to_its_end() -> None:
    rules = replace(STOP, sends_stop=False)
    assert not _reachable(rules, lambda s: s.repliers[0].stopped)
    assert _reachable(rules, lambda s: s.abandoned and s.repliers[0].phase == "ended")


def test_a_stop_lost_with_its_connection_stops_nothing() -> None:
    def ended_after_the_drop(s: World) -> bool:
        r = s.repliers[0]
        return s.abandoned and s.disconnects == 1 and r.phase == "ended" and not r.stopped

    assert _reachable(replace(STOP, redeliveries=0), ended_after_the_drop)


def test_a_requester_without_a_connection_stops_the_handler_on_the_next_one() -> None:
    def stopped_later(s: World) -> bool:
        return s.offline and s.repliers[0].stopped and not s.stop_waits

    assert _reachable(STOP, stopped_later)
    # rulfo 0.1.31 sends none.
    assert not _reachable(
        replace(STOP, stops_later=False), lambda s: s.offline and s.repliers[0].stopped
    )


def test_a_copy_read_after_the_stop_does_not_run_again() -> None:
    def late_copy_dropped(s: World) -> bool:
        r = s.repliers[0]
        return r.stopped and r.runs == 1 and s.disconnects == 1 and not r.old and r.conn == 1

    assert _reachable(STOP, late_copy_dropped)
    assert not _reachable(STOP, lambda s: s.repliers[0].runs == 2)


def test_forgetting_the_id_at_the_stop_runs_a_late_copy_again() -> None:
    assert_violates(
        check_safety(replace(STOP, forgets_at_stop=True)),
        invariant="runs-at-most-once",
        via=["R0_disconnect", "abandon", "R0_receive_old"],
    )
    assert_ok(check_safety(replace(STOP, forgets_at_stop=True, disconnects=0)))


def test_a_replier_that_goes_on_after_the_stop_sends_frames_for_nobody() -> None:
    assert_violates(
        check_safety(replace(STOP, stop_silences=False)),
        invariant="no-frame-after-stop",
        via=["abandon"],
    )


def test_a_process_that_sends_a_stop_when_it_is_replaced_stops_the_new_one() -> None:
    def waits_for_a_stopped_handler(s: World) -> bool:
        return s.takeovers == 1 and s.repliers[0].stopped and s.outcome is None

    assert_violates(
        check_safety(Rules(takeovers=1, stops_at_takeover=True)),
        invariant="stopped-has-no-waiter",
        via=["takeover", "R0_receive_old"],
        where=waits_for_a_stopped_handler,
    )
    # With rule 17 no handler is stopped while a process waits, also when the new one stops.
    assert _reachable(replace(STOP, takeovers=1), lambda s: s.takeovers == 1 and s.abandoned)
    assert not _reachable(Rules(takeovers=1), lambda s: s.repliers[0].stopped)


def test_a_requester_that_reads_on_after_it_stopped_gets_an_outcome() -> None:
    assert_violates(
        check_safety(replace(STOP, abandon_drops=False)),
        invariant="abandoned-gets-nothing",
        via=["abandon", "R0_deliver"],
    )
