"""Reservation state machine and recommendation explanations (no database)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.models.reservation import ReservationStatus as S
from app.services.reservation_state import (
    CANCELLABLE_STATUSES,
    MANAGER_STATUS_TRANSITIONS,
    RESERVATION_TRANSITIONS,
    TERMINAL_STATUSES,
    InvalidReservationTransition,
    can_transition,
    ensure_transition,
    transition,
)
from app.services.seating_layout import Recommendation
from app.services.table_recommendation import recommendation_reasons


def test_every_status_has_an_entry():
    assert set(RESERVATION_TRANSITIONS) == set(S)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (S.PENDING_PAYMENT, S.CONFIRMED),  # paid within the hold
        (S.PENDING_PAYMENT, S.EXPIRED),  # hold lapsed
        (S.PENDING_PAYMENT, S.CANCELLED),  # released by the customer / payment failed
        (S.PENDING_PAYMENT, S.REJECTED),
        (S.EXPIRED, S.CONFIRMED),  # late payment, tables still free
        (S.EXPIRED, S.CANCELLED),  # late payment, tables rebooked → refund
        (S.CONFIRMED, S.SEATED),
        (S.CONFIRMED, S.NO_SHOW),
        (S.CONFIRMED, S.CANCELLED),
        (S.SEATED, S.COMPLETED),
    ],
)
def test_allowed_transitions(current, target):
    assert can_transition(current, target)
    ensure_transition(current.value, target.value)  # plain strings work too


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (S.CONFIRMED, S.PENDING_PAYMENT),
        (S.CONFIRMED, S.EXPIRED),
        (S.SEATED, S.CANCELLED),
        (S.COMPLETED, S.CONFIRMED),
        (S.CANCELLED, S.CONFIRMED),
        (S.NO_SHOW, S.SEATED),
        (S.REJECTED, S.CONFIRMED),
        (S.EXPIRED, S.SEATED),
    ],
)
def test_forbidden_transitions(current, target):
    assert not can_transition(current, target)
    with pytest.raises(InvalidReservationTransition, match=f"from {current.value} to {target.value}"):
        ensure_transition(current, target)


def test_unknown_status_is_never_allowed():
    assert not can_transition("HELD", S.CONFIRMED)
    assert not can_transition(S.CONFIRMED, "BOGUS")


def test_terminal_statuses_have_no_exit():
    assert TERMINAL_STATUSES == {S.COMPLETED, S.CANCELLED, S.REJECTED, S.NO_SHOW}


def test_manager_transitions_are_a_subset_of_the_lifecycle():
    for current, targets in MANAGER_STATUS_TRANSITIONS.items():
        assert targets <= RESERVATION_TRANSITIONS[current]
    assert not can_transition(S.PENDING_PAYMENT, S.CONFIRMED, MANAGER_STATUS_TRANSITIONS)


def test_cancellable_statuses_can_reach_cancelled():
    assert all(can_transition(status, S.CANCELLED) for status in CANCELLABLE_STATUSES)


class _Row:
    def __init__(self, status):
        self.status = status


def test_transition_applies_and_returns_previous():
    row = _Row(S.PENDING_PAYMENT)
    assert transition(row, S.CONFIRMED) == S.PENDING_PAYMENT
    assert row.status == S.CONFIRMED
    with pytest.raises(InvalidReservationTransition):
        transition(row, S.EXPIRED)
    assert row.status == S.CONFIRMED  # unchanged after a refused move


def _rec(table_ids, capacity, excess):
    return Recommendation(
        table_ids=tuple(table_ids), total_capacity=capacity, excess_capacity=excess, fee=Decimal("250"), score=90
    )


def test_reasons_explain_single_exact_fit_best_match():
    reasons = recommendation_reasons(_rec(["a"], 4, 0), 4, rank=0, zone_name=None)
    assert reasons[0].startswith("One table seats everyone")
    assert "Exact fit for 4 guests." in reasons
    assert reasons[-1].startswith("Best match")


def test_reasons_explain_joined_tables_and_spare_seats():
    reasons = recommendation_reasons(_rec(["a", "b"], 8, 1), 7, rank=2, zone_name="Terrace")
    assert reasons[0] == "2 neighbouring tables in Terrace that the restaurant allows to be joined."
    assert "Only 1 spare seat." in reasons
    assert not any(reason.startswith("Best match") for reason in reasons)
