"""Pure tests for the allocation planner and Table Queue ordering (no database)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, time
from decimal import Decimal

import pytest

from app.models.seating import QueueEntryStatus
from app.services.seating_allocation import (
    FLEXI_SEATING,
    FULLY_BOOKED,
    TABLE_CONFIRMED,
    PolicyView,
    plan_allocation,
    slot_window,
)
from app.services.seating_layout import CombinationPolicy
from app.services.table_queue import can_move, order_key, waiting_positions, windows_overlap

JOIN_ALL = CombinationPolicy(max_tables=3, same_zone_only=False, joinable_shapes=frozenset({"square", "round"}))


@dataclass
class Table:
    table_number: str
    capacity: int
    reserved_for_flexi: bool = False
    grid_row: int | None = 0
    grid_col: int | None = 0
    floor_id: str = "F1"
    zone_id: str | None = None
    table_type: str = "square"
    status: str = "available"
    reservation_fee: Decimal = Decimal("100")
    id: uuid.UUID = field(default_factory=uuid.uuid4)


def plan(tables, guests, policy, *, taken=(), committed=0, for_allocation=False):
    statuses = {t.id: ("reserved" if t.table_number in taken else "available") for t in tables}
    return plan_allocation(
        tables,
        statuses,
        guests,
        policy,
        flexi_committed_guests=committed,
        combination=JOIN_ALL,
        for_allocation=for_allocation,
    )


FLEXI_ON = PolicyView(flexi_enabled=True, flexi_max_guests=6)


def test_smallest_suitable_public_table_wins():
    tables = [Table("T6", 6, grid_col=0), Table("T2", 2, grid_col=2), Table("T4", 4, grid_col=4)]
    result = plan(tables, 2, PolicyView())
    assert result.outcome == TABLE_CONFIRMED
    assert [t.table_number for t in tables if t.id in result.table_ids] == ["T2"]
    assert result.capacity == 2


def test_adjacent_tables_are_joined_for_a_larger_party():
    tables = [Table("A", 2, grid_col=0), Table("B", 2, grid_col=1), Table("C", 2, grid_col=5)]
    result = plan(tables, 4, PolicyView())
    assert result.outcome == TABLE_CONFIRMED
    assert {t.table_number for t in tables if t.id in result.table_ids} == {"A", "B"}


def test_held_tables_are_never_offered_as_table_confirmed():
    tables = [Table("T1", 2, grid_col=0, reserved_for_flexi=True)]
    assert plan(tables, 2, PolicyView()).outcome == TABLE_CONFIRMED  # flexi off: an ordinary table
    result = plan(tables, 2, FLEXI_ON)
    assert result.outcome == FLEXI_SEATING
    assert result.allocation_type == "FLEXI"


def test_flexi_respects_committed_capacity_limit():
    tables = [Table("F1", 4, reserved_for_flexi=True)]
    assert plan(tables, 4, FLEXI_ON, committed=3).outcome == FULLY_BOOKED
    assert plan(tables, 4, FLEXI_ON, committed=3).reasons == [
        "Flexi Seating capacity for this time is fully committed."
    ]
    assert plan(tables, 4, FLEXI_ON, committed=2).outcome == FLEXI_SEATING  # 2 + 4 = limit 6


def test_flexi_never_promises_seats_without_a_physical_table():
    tables = [Table("F1", 2, reserved_for_flexi=True)]
    result = plan(tables, 4, PolicyView(flexi_enabled=True, flexi_max_guests=50))
    assert result.outcome == FULLY_BOOKED
    assert result.table_ids == ()


def test_flexi_disabled_means_no_flexi():
    tables = [Table("T1", 4, reserved_for_flexi=True)]
    result = plan(tables, 2, PolicyView(flexi_enabled=False, flexi_max_guests=10), taken=("T1",))
    assert result.outcome == FULLY_BOOKED


def test_scattered_public_tables_allow_manual_choice_but_not_auto_allocation():
    tables = [Table("A", 2, grid_col=0), Table("B", 2, grid_col=9)]
    assert plan(tables, 4, PolicyView()).outcome == TABLE_CONFIRMED
    assert plan(tables, 4, PolicyView()).table_ids == ()
    assert plan(tables, 4, PolicyView(), for_allocation=True).outcome == FULLY_BOOKED


def test_public_tables_are_preferred_over_flexi_tables():
    tables = [Table("F1", 2, reserved_for_flexi=True, grid_col=0), Table("T1", 4, grid_col=5)]
    result = plan(tables, 2, FLEXI_ON)
    assert result.outcome == TABLE_CONFIRMED
    assert {t.table_number for t in tables if t.id in result.table_ids} == {"T1"}


@dataclass
class Entry:
    sequence: int
    priority: int = 0
    status: str = QueueEntryStatus.WAITING.value
    id: uuid.UUID = field(default_factory=uuid.uuid4)


def test_fifo_positions_ignore_priority():
    entries = [Entry(3, priority=9), Entry(1), Entry(2, status="OFFERED"), Entry(5)]
    positions = waiting_positions(entries, "FIFO")
    assert [positions.get(e.id) for e in entries] == [2, 1, None, 3]


def test_priority_mode_orders_by_priority_then_arrival():
    entries = [Entry(3, priority=9), Entry(1), Entry(4, priority=9)]
    positions = waiting_positions(entries, "PRIORITY")
    assert [positions[e.id] for e in entries] == [1, 3, 2]
    assert order_key(entries[0], "PRIORITY") < order_key(entries[1], "PRIORITY")


@pytest.mark.parametrize(
    ("current", "target", "allowed"),
    [
        ("WAITING", "OFFERED", True),
        ("WAITING", "WITHDRAWN", True),
        ("OFFERED", "ACCEPTED", True),
        ("OFFERED", "DECLINED", True),
        ("EXPIRED", "ACCEPTED", True),
        ("ACCEPTED", "WAITING", False),
        ("WITHDRAWN", "OFFERED", False),
        ("DECLINED", "OFFERED", False),
        ("WAITING", "ACCEPTED", False),
    ],
)
def test_queue_state_machine(current, target, allowed):
    assert can_move(current, target) is allowed


def test_window_overlap_is_half_open_and_crosses_midnight():
    day = date(2030, 1, 1)
    assert not windows_overlap(slot_window(day, time(19, 0), 90), slot_window(day, time(20, 30), 90))
    assert windows_overlap(slot_window(day, time(19, 0), 90), slot_window(day, time(20, 0), 90))
    late = slot_window(day, time(23, 30), 90)
    assert late.finishes.date() == date(2030, 1, 2)
