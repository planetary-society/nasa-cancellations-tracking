"""accept_award scans an award's history and returns its operative termination."""

from datetime import date

import pytest

from nasatrack.criteria import (
    Txn,
    accept_award,
    detected_by,
    exclusion_reason,
    is_explicit_termination,
    mod_sort_key,
    termination_evidence,
)
from tests.test_descope import DESCOPE_NOTICE


def txn(
    day,
    *,
    action_type="",
    description="",
    sort_key="",
    award_type="contract",
    award_id="80NSSC25C0001",
    source="mirror",
):
    return Txn(
        award_key=f"CONT_AWD_{award_id}",
        award_id=award_id,
        generated_award_id=f"CONT_AWD_{award_id}",
        award_type=award_type,
        recipient_name="ACME AEROSPACE",
        action_date=date.fromisoformat(day),
        action_type=action_type,
        description=description,
        source=source,
        sort_key=sort_key,
    )


def test_action_code_alone_is_accepted():
    row = txn("2025-06-01", action_type="F", description="ADMINISTRATIVE MODIFICATION")
    assert accept_award([row]) is row
    assert detected_by(row) == "action_code"


def test_description_alone_is_accepted():
    row = txn("2025-06-01", description="TERMINATION FOR CONVENIENCE OF THE GOVERNMENT")
    assert accept_award([row]) is row
    assert detected_by(row) == "description"


def test_grant_action_code_is_ignored_language_is_not():
    # FABS has no reason-for-modification field; grants terminate in prose.
    coded = txn("2025-06-01", action_type="F", award_type="grant", description="AMENDMENT")
    assert not is_explicit_termination(coded)
    worded = txn(
        "2025-06-01", award_type="grant", description="TERMINATION FOR CONVENIENCE AGREEMENT"
    )
    assert accept_award([worded]) is worded


def test_code_and_language_together():
    row = txn("2025-06-01", action_type="N", description="LEGAL CONTRACT CANCELLATION")
    assert detected_by(row) == "both"
    assert accept_award([row]) is row


def test_a_bare_n_code_is_not_a_termination():
    # NASA applies N to routine admin actions (80JSC026F0015, 80JSC026P0010),
    # so N only ever confirms language; F stands alone.
    bare_n = txn("2025-06-01", action_type="N", description="EXERCISE OPTION PERIOD 2")
    assert not is_explicit_termination(bare_n)
    assert accept_award([bare_n]) is None
    bare_f = txn("2025-06-01", action_type="F", description="MODIFICATION")
    assert accept_award([bare_f]) is bare_f


def test_cause_is_rejected_even_with_an_f_code():
    row = txn("2025-06-01", action_type="F", description="TERMINATED FOR CAUSE")
    assert accept_award([row]) is None
    assert exclusion_reason(row) == "code_conflict"


@pytest.mark.parametrize("action_type", ["E", "X"])
def test_cause_code_clears_prior_stop_work_even_with_convenience_prose(action_type):
    notice = txn("2025-03-01", description="STOP WORK NOTICE ISSUED")
    conflict = txn("2025-04-08", action_type=action_type, description="TERMINATION FOR CONVENIENCE")
    assert not is_explicit_termination(conflict)
    assert exclusion_reason(conflict) == "code_conflict"
    assert termination_evidence([conflict, notice]) == (None, conflict)

    reissued = txn("2025-07-01", action_type="F", description="TERMINATE FOR CONVENIENCE")
    assert termination_evidence([reissued, conflict, notice]) == (reissued, conflict)
    grant = txn("2025-06-01", award_type="grant", action_type=action_type, description="T4C")
    assert termination_evidence([grant]) == (grant, None)


def test_default_converted_to_convenience_is_a_convenience_termination():
    # FAR 49.401(g): the conversion is the convenience termination itself.
    row = txn(
        "2025-06-01",
        action_type="F",
        description="CONVERT TERMINATION FOR DEFAULT TO A TERMINATION FOR CONVENIENCE",
    )
    assert exclusion_reason(row) == ""
    assert accept_award([row]) is row


def test_consistent_cause_evidence_is_not_a_code_conflict():
    cause = txn("2025-04-08", action_type="X", description="TERMINATION NOTICE ISSUED FOR CAUSE")
    assert exclusion_reason(cause) == "cause_default"
    assert termination_evidence([cause]) == (None, cause)


@pytest.mark.parametrize(
    "description",
    [
        "FINAL SETTLEMENT BETWEEN THE PARTIES RESULTING FROM THE TERMINATION FOR CONVENIENCE "
        "OF CONTRACT NO. 80MSFC21CA001 ISSUED ON AUGUST 8, 2024.",
        "FINALIZE THE PARTIAL TERMINATION SETTLEMENT AND REDUCE THE CONTRACT VALUE ACCORDINGLY",
        "T4C SETTLEMENT (MOD 41)",
        "PROVIDE A SETTLEMENT FOR THE TERMINATION FOR CONVENIENCE OF THE TASK ORDER",
    ],
)
def test_settlement_does_not_create_or_redate_a_termination(description):
    settlement = txn("2026-04-03", action_type="F", description=description)
    assert accept_award([settlement]) is None
    notice = txn("2025-03-01", description="TERMINATION NOTICE ISSUED")
    assert accept_award([settlement, notice]) is notice
    pre_window = txn("2024-08-08", action_type="F", description="TERMINATE FOR CONVENIENCE")
    assert accept_award([pre_window, settlement]) is None
    assert accept_award([pre_window, settlement], window_start=date(2009, 10, 1)) is pre_window


def test_instrument_that_terminates_and_settles_the_award_is_operative():
    both = txn(
        "2025-05-01",
        action_type="F",
        description="THIS MODIFICATION HEREBY TERMINATES THE CONTRACT WITH A FINAL SETTLEMENT",
    )
    assert accept_award([both]) is both


def test_partial_termination_is_dated_to_its_operative_descope():
    descope = txn(
        "2025-04-09",
        description="THIS UNILATERAL MODIFICATION DE-SCOPES AND TERMINATES THE DEI WORK",
    )
    settlement = txn(
        "2026-08-03", action_type="F", description="FINALIZE THE PARTIAL TERMINATION SETTLEMENT"
    )
    assert accept_award([descope, settlement]) is descope


def test_terminate_then_rescind_drops_out():
    rows = [
        txn("2025-06-01", action_type="F", description="STOP WORK ORDER"),
        txn("2025-07-01", description="RESCISSION OF THE STOP WORK ORDER"),
    ]
    assert accept_award(rows) is None


def test_terminate_rescind_terminate_keeps_the_second_termination():
    first = txn("2025-06-01", action_type="F", description="STOP WORK ORDER")
    rescind = txn("2025-07-01", description="RESCISSION OF THE STOP WORK ORDER")
    second = txn("2025-09-15", action_type="F", description="TERMINATION FOR CONVENIENCE")
    assert accept_award([second, rescind, first]) is second
    assert termination_evidence([second, rescind, first]) == (second, rescind)


def test_repeated_terminations_without_a_reversal_report_the_first():
    # The date of record is when the termination was ISSUED. 80GSFC23CA001's
    # mod 00009 carried the F code on 2025-05-01; a year of settlement mods
    # followed, and reporting the last of them pushed the published date to
    # 2026-07-30. The anchor is the first explicit termination still standing.
    issued = txn("2025-05-01", action_type="F", description="TERMINATE FOR CONVENIENCE")
    settled = txn("2026-07-30", action_type="F", description="PARTIAL TERMINATION SETTLEMENT")
    assert accept_award([settled, issued]) is issued


def test_first_coded_action_supersedes_earlier_stop_work_language():
    # The reason-for-modification code is the unambiguous signal: a stop-work
    # notice can precede the formal termination act (80GSFC23CA001's notice
    # came 2025-03-18, its F code 2025-05-01), and the coded action is the
    # date of record. Language anchors only awards no code ever confirms.
    notice = txn("2025-03-18", action_type="M", description="STOP WORK NOTICE ISSUED")
    coded = txn("2025-05-01", action_type="F", description="TERMINATE FOR CONVENIENCE")
    assert accept_award([coded, notice]) is coded
    # No coded action anywhere: the earliest language stands.
    assert accept_award([notice]) is notice
    # Grants have no codes at all; a stray code on a grant confirms nothing.
    grant_notice = txn(
        "2025-03-18", award_type="grant", description="TERMINATION FOR CONVENIENCE AGREEMENT"
    )
    grant_coded = txn(
        "2025-05-01",
        action_type="F",
        award_type="grant",
        description="TERMINATION FOR CONVENIENCE AGREEMENT",
    )
    assert accept_award([grant_coded, grant_notice]) is grant_notice


def test_a_later_full_termination_supersedes_a_descope_anchor():
    # The de-scope notice matches the termination vocabulary through its
    # stop-work alternative, so it would otherwise anchor the award at a
    # partial pull-back and hide the full termination that followed. Neither
    # row carries a code, so nothing else would move the anchor.
    notice = txn("2025-03-18", action_type="M", description=DESCOPE_NOTICE)
    full = txn("2025-09-15", description="TERMINATION FOR CONVENIENCE")
    assert accept_award([full, notice]) is full


def test_a_descope_only_history_still_anchors_on_the_notice():
    # Acceptance is unchanged by the de-scope vocabulary: the award is still a
    # detected termination action. Routing de-scopes out of the headline count
    # happens at publication, not here.
    notice = txn("2025-03-18", action_type="M", description=DESCOPE_NOTICE)
    assert accept_award([notice]) is notice


def test_a_coded_descope_anchor_is_not_superseded_by_later_language():
    # An F code is the reported termination act whatever prose rides along -
    # the code itself reads "TERMINATE FOR CONVENIENCE (COMPLETE OR PARTIAL)".
    # A coded anchor never moves for language alone, de-scope or not.
    coded = txn("2025-05-01", action_type="F", description=DESCOPE_NOTICE)
    later = txn("2025-09-15", description="TERMINATION FOR CONVENIENCE")
    assert accept_award([later, coded]) is coded


def test_vacatur_clears_the_termination():
    rows = [
        txn("2025-06-01", action_type="F", description="TERMINATE FOR CONVENIENCE"),
        txn("2025-08-01", description="TERMINATION VACATED BY COURT ORDER"),
    ]
    assert accept_award(rows) is None


def test_pre_window_termination_is_not_accepted():
    row = txn("2025-01-19", action_type="F", description="TERMINATE FOR CONVENIENCE")
    assert accept_award([row]) is None


def test_the_window_is_a_parameter_for_the_historical_report():
    # The fiscal-year report adjudicates back to FY2010 with the SAME verdict;
    # only the bound moves. The default stays the tracking window, so no door
    # can accept a pre-window award by accident.
    row = txn("2010-03-15", action_type="F", description="TERMINATE FOR CONVENIENCE")
    assert accept_award([row]) is None
    assert accept_award([row], window_start=date(2009, 10, 1)) is row


def test_reversal_before_the_termination_does_not_clear_it():
    rows = [
        txn("2025-03-01", description="RESCISSION OF THE STOP WORK ORDER"),
        txn("2025-06-01", action_type="F", description="ADMIN MOD"),
    ]
    assert accept_award(rows) is rows[1]


def test_same_day_actions_order_by_sort_key():
    terminate = txn("2025-06-01", action_type="F", description="STOP WORK", sort_key="0001")
    rescind = txn("2025-06-01", description="RESCIND THE STOP WORK ORDER", sort_key="0002")
    assert accept_award([rescind, terminate]) is None
    # Same two actions, opposite sort keys: the termination now lands last.
    terminate_last = txn("2025-06-01", action_type="F", description="STOP WORK", sort_key="0003")
    assert accept_award([terminate_last, rescind]) is terminate_last


def test_mod_numbers_sort_in_issue_order_not_alphabetically():
    # Raw text puts mod 10 before mod 9, which reverses the verdict when a
    # termination and its rescission share an action_date.
    assert mod_sort_key("9") < mod_sort_key("10")
    assert mod_sort_key("P00009") < mod_sort_key("P00010")
    assert mod_sort_key("2") < mod_sort_key("10") < mod_sort_key("11")
    assert mod_sort_key(None) == ""


def test_same_day_mods_9_and_10_order_by_number():
    # Padded through mod_sort_key, so the rescission lands after the
    # termination it undoes. Unpadded, the award would publish as terminated.
    terminate = txn(
        "2025-06-01", action_type="F", description="STOP WORK", sort_key=mod_sort_key("9")
    )
    rescind = txn(
        "2025-06-01", description="RESCIND THE STOP WORK ORDER", sort_key=mod_sort_key("10")
    )
    assert accept_award([rescind, terminate]) is None


def test_no_termination_at_all():
    assert accept_award([txn("2025-06-01", description="ADMINISTRATIVE MODIFICATION")]) is None
    assert accept_award([]) is None
