"""Load a restaurant's floor plan once per request and derive layouts and recommendations.

Bridges ORM rows and the pure algorithms in ``app/services/seating_layout.py``.
Nothing here locks rows or decides whether a booking succeeds: recommendations
are advisory, and ``POST /api/customer/reservations`` re-locks and re-checks the
chosen tables (``reservation_booking.lock_tables`` + ``unavailable_table_ids``),
so a table taken between "recommend" and "book" yields a 409, never a double booking.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session, contains_eager, selectinload

from app.core.config import settings
from app.models.dining import DiningTable, RestaurantFloor
from app.services.seating_layout import (
    AVAILABLE,
    CombinationPolicy,
    Position,
    Recommendation,
    SeatingTable,
    build_floor_matrices,
    recommend_table_combinations,
)
from app.services.table_availability import table_statuses


def combination_policy() -> CombinationPolicy:
    """Return the table-combination policy configured in settings."""
    shapes = frozenset(
        shape.strip().lower() for shape in settings.table_combination_joinable_shapes.split(",") if shape.strip()
    )
    return CombinationPolicy(
        max_tables=settings.table_combination_max_tables,
        allow_diagonal=settings.table_combination_allow_diagonal,
        same_zone_only=settings.table_combination_same_zone_only,
        joinable_shapes=shapes,
    )


def _shape(table: DiningTable) -> str:
    return str(getattr(table.table_type, "value", table.table_type) or "round")


def seating_table(table: DiningTable, status: str | None = None) -> SeatingTable:
    """Project an ORM table (and its status for a slot) onto the algorithm's model."""
    return SeatingTable(
        id=table.id,
        floor_id=table.floor_id,
        table_number=table.table_number,
        capacity=int(table.capacity or 0),
        table_type=_shape(table),
        zone_id=table.zone_id,
        grid_row=table.grid_row,
        grid_col=table.grid_col,
        status=status if status is not None else table.status,
        fee=Decimal(str(table.reservation_fee or 0)),
    )


def floor_table_positions(tables: Iterable[DiningTable]) -> dict[uuid.UUID, Position]:
    """Return each non-inactive table's matrix position, filling in missing coordinates.

    Uses one ``FloorMatrix`` per floor, so automatically placed tables can never
    land on a configured table's cell and duplicate coordinates are resolved.
    """
    seating = [seating_table(table) for table in tables if table.status != "inactive"]
    positions: dict[uuid.UUID, Position] = {}
    for matrix in build_floor_matrices(seating).values():
        positions.update(matrix.positions)  # type: ignore[arg-type]
    return positions


def load_layout_tables(db: Session, restaurant_id: uuid.UUID) -> list[DiningTable]:
    """Load every non-inactive table on the restaurant's active floors in one query.

    Floors are joined eagerly and zones selected in one extra query, so building
    layouts never triggers per-table lazy loads.
    """
    return (
        db.query(DiningTable)
        .join(RestaurantFloor, DiningTable.floor_id == RestaurantFloor.id)
        .options(contains_eager(DiningTable.floor), selectinload(DiningTable.zone))
        .filter(
            DiningTable.restaurant_id == restaurant_id,
            RestaurantFloor.is_active.is_(True),
            DiningTable.status != "inactive",
        )
        .order_by(
            RestaurantFloor.floor_number,
            DiningTable.grid_row,
            DiningTable.grid_col,
            DiningTable.table_number,
        )
        .all()
    )


def slot_end(day: date, start: time, duration_minutes: int) -> time:
    """Return the end time of a slot."""
    return (datetime.combine(day, start) + timedelta(minutes=duration_minutes)).time()


def slot_statuses(
    db: Session, tables: list[DiningTable], day: date, start: time, duration_minutes: int
) -> dict[uuid.UUID, str]:
    """Return each table's computed status for one slot (one reservation query).

    Customer-facing: active payment holds are reported as ``"held"``.
    """
    return table_statuses(db, tables, day, start, slot_end(day, start, duration_minutes), distinguish_holds=True)


def has_enough_free_seats(tables: list[DiningTable], statuses: dict[uuid.UUID, str], guests: int) -> bool:
    """Legacy ``available`` flag: free seats across the restaurant cover the party."""
    return sum(table.capacity for table in tables if statuses.get(table.id) == AVAILABLE) >= guests


def recommend_for_slot(
    tables: list[DiningTable],
    statuses: dict[uuid.UUID, str],
    guests: int,
    *,
    policy: CombinationPolicy | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Return ranked table recommendations (JSON-ready) for an already loaded slot."""
    if not tables:
        return []
    by_id = {table.id: table for table in tables}
    seating = [seating_table(table, statuses.get(table.id, table.status)) for table in tables]
    ranked = recommend_table_combinations(
        seating,
        guests,
        policy or combination_policy(),
        limit=limit or settings.table_recommendation_limit,
    )
    return [recommendation_data(item, by_id, guests, rank=index) for index, item in enumerate(ranked)]


def recommendation_reasons(item: Recommendation, guests: int, *, rank: int, zone_name: str | None) -> list[str]:
    """Plain-language reasons shown with a recommendation (mirrors the ranking key)."""
    reasons: list[str] = []
    if item.table_count == 1:
        reasons.append("One table seats everyone, so nothing has to be joined.")
    else:
        where = f"in {zone_name}" if zone_name else "on the same floor"
        reasons.append(f"{item.table_count} neighbouring tables {where} that the restaurant allows to be joined.")
    if item.excess_capacity == 0:
        reasons.append(f"Exact fit for {guests} guest{'s' if guests != 1 else ''}.")
    else:
        spare = item.excess_capacity
        reasons.append(f"Only {spare} spare seat{'s' if spare != 1 else ''}.")
    if rank == 0:
        reasons.append("Best match: fewest tables, fewest empty seats, then lowest fee.")
    return reasons


def recommendation_data(item: Recommendation, by_id: dict, guests: int, *, rank: int = 0) -> dict:
    """Serialise a table recommendation for the API."""
    group = [by_id[table_id] for table_id in item.table_ids]
    first = group[0]
    zone_name = first.zone.name if first.zone else None
    return {
        "id": ",".join(str(table.id) for table in group),
        "table_ids": [str(table.id) for table in group],
        "table_numbers": [table.table_number for table in group],
        "floor_id": str(first.floor_id),
        "floor_name": first.floor.floor_name,
        "zone_id": str(first.zone_id) if first.zone_id else None,
        "zone_name": first.zone.name if first.zone else None,
        "requested_guests": guests,
        "total_capacity": item.total_capacity,
        "excess_capacity": item.excess_capacity,
        "table_count": item.table_count,
        "score": item.score,
        "base_fee": float(item.fee),
        "reasons": recommendation_reasons(item, guests, rank=rank, zone_name=zone_name),
    }
