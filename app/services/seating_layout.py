"""Floor matrices, table lookup, adjacency graph and table-combination recommendations.

This module is pure (no database access) so every algorithm can be unit-tested in
isolation. ``app/services/table_recommendation.py`` feeds it real floor and table
rows; the booking path (``reservation_booking.lock_tables``) stays the source of
truth for whether a table can actually be booked.

Data structures
---------------
* ``FloorMatrix`` — one 2D grid per floor. ``cells[row][col]`` holds a table id or
  ``None`` (an empty floor position). ``positions`` is the inverse index
  (table id → (row, col)), so both "what is at (r, c)?" and "where is table t?"
  are O(1).
* ``table_map`` — ``dict[table_id, SeatingTable]`` built once per request; every
  later step looks tables up by id instead of scanning the table list.
* Compatibility graph — ``dict[table_id, set[table_id]]`` adjacency sets. An edge
  means "these two tables physically touch on the floor plan *and* the
  restaurant's policy allows pushing them together".

Recommendation algorithm (``recommend_table_combinations``)
----------------------------------------------------------
Goal, in priority order: seat everyone, use the fewest tables, waste the fewest
seats, and only ever combine tables that are physically joinable.

1. Filter to tables that are free for the slot (set membership, O(1) each).
2. **Knapsack DP** (``fewest_tables_for``) over the free capacities computes the
   best (table count, excess seats) achievable *ignoring* adjacency. It is exact
   and pseudo-polynomial: O(n · S) time, O(S) space, S = guests + largest table.
   It answers "is this party seatable at all with ≤ k tables?" before any search
   and gives a lower bound used to skip graph components that cannot do better.
3. **Graph search** — split the compatibility graph (restricted to free tables)
   into connected components with BFS (O(V + E)); inside each component that can
   seat the party, enumerate connected table sets of size ≤ k by growing sets one
   neighbour at a time. Each set is canonicalised as a ``frozenset`` and memoised
   in a ``seen`` set so the same combination reached in different orders is
   evaluated once. Growth stops as soon as a set seats the party — any superset
   uses more tables and wastes more seats, so it can never rank higher.
4. **Sort** candidates by (tables, excess seats, fee, labels) and return the top N.

Why not a plain DP for step 3? Knapsack DP cannot express "the chosen tables must
form a connected group on the floor plan". The exact problem (minimum connected
cover) is NP-hard in general, but k (max tables joined) is a small constant (3 by
default, at most 6), so the bounded enumeration is O(n · d^(k-1)) for a floor
with n free tables and maximum degree d (4 on a grid without diagonals) — linear
in the floor size, and tiny in practice.
"""

from __future__ import annotations

import heapq
from collections import deque
from collections.abc import Hashable, Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal

TableId = Hashable
Position = tuple[int, int]

MAX_GRID_INDEX = 100  # Mirrors the manager API's grid_row/grid_col limits.
FALLBACK_COLUMNS = 4  # Tables without coordinates are laid out four per row.
AVAILABLE = "available"

ORTHOGONAL_STEPS: tuple[Position, ...] = ((-1, 0), (1, 0), (0, -1), (0, 1))
DIAGONAL_STEPS: tuple[Position, ...] = ((-1, -1), (-1, 1), (1, -1), (1, 1))


class MatrixPositionError(ValueError):
    """A table cannot be placed at the requested matrix cell."""


@dataclass(frozen=True, slots=True)
class SeatingTable:
    """The subset of a dining table that seating algorithms need."""

    id: TableId
    floor_id: Hashable
    table_number: str
    capacity: int
    table_type: str = "round"
    zone_id: Hashable | None = None
    grid_row: int | None = None
    grid_col: int | None = None
    status: str = AVAILABLE
    fee: Decimal = Decimal("0")

    @property
    def has_position(self) -> bool:
        """Return whether the table has a valid grid position."""
        return valid_position(self.grid_row, self.grid_col)


@dataclass(frozen=True, slots=True)
class CombinationPolicy:
    """Rules deciding which physically adjacent tables may be pushed together.

    Adjacent matrix cells alone are not enough: tables must also share a zone
    (when ``same_zone_only``) and both be of a joinable shape. Tables whose
    position was assigned automatically (no configured coordinates) are never
    combined, because their on-screen neighbours are not real neighbours.
    """

    max_tables: int = 3
    allow_diagonal: bool = False
    same_zone_only: bool = True
    joinable_shapes: frozenset[str] = frozenset({"square", "rectangle"})

    def can_join(self, first: SeatingTable, second: SeatingTable) -> bool:
        """Return whether two tables may be joined for one party."""
        if first.floor_id != second.floor_id:
            return False
        if self.same_zone_only and first.zone_id != second.zone_id:
            return False
        return first.table_type in self.joinable_shapes and second.table_type in self.joinable_shapes


@dataclass(frozen=True, slots=True)
class Recommendation:
    """One ranked table combination."""

    table_ids: tuple[TableId, ...]
    total_capacity: int
    excess_capacity: int
    fee: Decimal
    score: int

    @property
    def table_count(self) -> int:
        """Return how many tables the recommendation uses."""
        return len(self.table_ids)


def valid_position(row: int | None, col: int | None) -> bool:
    """Return whether ``(row, col)`` is a configured, in-range matrix position."""
    return isinstance(row, int) and isinstance(col, int) and 0 <= row <= MAX_GRID_INDEX and 0 <= col <= MAX_GRID_INDEX


@dataclass
class FloorMatrix:
    """A floor plan as a 2D matrix of table ids (``None`` = empty position).

    Dimensions are derived from the floor's own tables, so restaurants with
    different floor sizes need no configuration. ``automatic`` holds tables that
    had no (or an invalid/duplicate) configured position and were laid out on the
    rows below the configured plan; ``conflicts`` lists tables that lost a
    duplicate-position clash (the database forbids this, but legacy data or a
    mid-edit snapshot must not crash the picker or silently hide a table).
    """

    floor_id: Hashable
    cells: list[list[TableId | None]] = field(default_factory=list)
    positions: dict[TableId, Position] = field(default_factory=dict)
    automatic: set[TableId] = field(default_factory=set)
    conflicts: list[TableId] = field(default_factory=list)

    # ------------------------------------------------------------ construction
    @classmethod
    def from_tables(cls, floor_id: Hashable, tables: Iterable[SeatingTable]) -> FloorMatrix:
        """Build the matrix for one floor in O(n log n + R·C).

        Configured tables keep their ``grid_row``/``grid_col``; the rest are
        placed ``FALLBACK_COLUMNS`` per row starting one row below the last
        configured row, ordered by table number (the legacy layout rule).
        """
        matrix = cls(floor_id=floor_id)
        pending: list[SeatingTable] = []
        # Deterministic order so a duplicate-position clash always resolves the same way.
        for table in sorted(tables, key=_table_sort_key):
            if table.has_position and matrix.is_free(table.grid_row, table.grid_col):  # type: ignore[arg-type]
                matrix.place(table.id, table.grid_row, table.grid_col)  # type: ignore[arg-type]
            else:
                if table.has_position:
                    matrix.conflicts.append(table.id)
                pending.append(table)
        first_row = matrix.row_count
        for index, table in enumerate(sorted(pending, key=_table_sort_key)):
            matrix.place(table.id, first_row + index // FALLBACK_COLUMNS, index % FALLBACK_COLUMNS)
            matrix.automatic.add(table.id)
        return matrix

    # ------------------------------------------------------------ queries
    @property
    def row_count(self) -> int:
        """Return the number of rows in the floor grid."""
        return len(self.cells)

    @property
    def col_count(self) -> int:
        """Return the number of columns in the floor grid."""
        return max((len(row) for row in self.cells), default=0)

    def in_bounds(self, row: int, col: int) -> bool:
        """Return whether a cell lies inside the grid."""
        return 0 <= row < self.row_count and 0 <= col < self.col_count

    def table_at(self, row: int, col: int) -> TableId | None:
        """Return the table id at a cell, or ``None`` for empty/out-of-range cells. O(1)."""
        if not self.in_bounds(row, col) or col >= len(self.cells[row]):
            return None
        return self.cells[row][col]

    def position_of(self, table_id: TableId) -> Position | None:
        """Return a table's (row, col) via the inverse index. O(1)."""
        return self.positions.get(table_id)

    def is_free(self, row: int, col: int) -> bool:
        """Return whether a cell is inside the grid and has no table."""
        return valid_position(row, col) and self.table_at(row, col) is None

    def neighbor_positions(self, row: int, col: int, *, diagonal: bool = False) -> list[Position]:
        """Return in-bounds cells around ``(row, col)`` (4- or 8-neighbourhood)."""
        steps = ORTHOGONAL_STEPS + (DIAGONAL_STEPS if diagonal else ())
        return [(row + dr, col + dc) for dr, dc in steps if self.in_bounds(row + dr, col + dc)]

    def neighboring_tables(self, table_id: TableId, *, diagonal: bool = False) -> list[TableId]:
        """Return ids of tables in the cells touching ``table_id``."""
        position = self.positions.get(table_id)
        if position is None:
            return []
        found = (self.table_at(r, c) for r, c in self.neighbor_positions(*position, diagonal=diagonal))
        return [other for other in found if other is not None]

    def empty_positions(self) -> list[Position]:
        """Return every empty cell inside the floor's bounding box, row-major."""
        return [(r, c) for r in range(self.row_count) for c in range(self.col_count) if self.table_at(r, c) is None]

    def as_rows(self) -> list[list[TableId | None]]:
        """Return a rectangular copy of the matrix (ragged rows padded with ``None``)."""
        width = self.col_count
        return [row + [None] * (width - len(row)) for row in self.cells]

    # ------------------------------------------------------------ updates
    def place(self, table_id: TableId, row: int, col: int) -> None:
        """Put a new table at an empty cell, growing the matrix as needed."""
        if table_id in self.positions:
            raise MatrixPositionError("This table is already on the floor plan.")
        if not valid_position(row, col):
            raise MatrixPositionError(f"Grid positions must be between 0 and {MAX_GRID_INDEX}.")
        if self.table_at(row, col) is not None:
            raise MatrixPositionError("Another table already uses this grid position.")
        while len(self.cells) <= row:
            self.cells.append([])
        target = self.cells[row]
        if len(target) <= col:
            target.extend([None] * (col + 1 - len(target)))
        target[col] = table_id
        self.positions[table_id] = (row, col)

    def remove(self, table_id: TableId) -> None:
        """Take a table off the floor plan and trim trailing empty rows/columns."""
        position = self.positions.pop(table_id, None)
        if position is None:
            return
        row, col = position
        self.cells[row][col] = None
        self.automatic.discard(table_id)
        for cells in self.cells:
            while cells and cells[-1] is None:
                cells.pop()
        while self.cells and not self.cells[-1]:
            self.cells.pop()

    def move(self, table_id: TableId, row: int, col: int) -> None:
        """Move a table to an empty cell; the matrix is unchanged if the move is invalid."""
        current = self.positions.get(table_id)
        if current is None:
            raise MatrixPositionError("This table is not on the floor plan.")
        if current == (row, col):
            return
        # Validate before mutating so a failed move never loses the table.
        if not self.is_free(row, col):
            if not valid_position(row, col):
                raise MatrixPositionError(f"Grid positions must be between 0 and {MAX_GRID_INDEX}.")
            raise MatrixPositionError("Another table already uses this grid position.")
        was_automatic = table_id in self.automatic
        self.remove(table_id)
        self.place(table_id, row, col)
        if was_automatic:
            # A manual move gives the table a real, configured position.
            self.automatic.discard(table_id)


def _table_sort_key(table: SeatingTable) -> tuple[str, str]:
    return (table.table_number, str(table.id))


def build_floor_matrices(tables: Iterable[SeatingTable]) -> dict[Hashable, FloorMatrix]:
    """Group tables by floor (hash map, O(n)) and build one matrix per floor."""
    by_floor: dict[Hashable, list[SeatingTable]] = {}
    for table in tables:
        by_floor.setdefault(table.floor_id, []).append(table)
    return {floor_id: FloorMatrix.from_tables(floor_id, floor_tables) for floor_id, floor_tables in by_floor.items()}


def build_table_map(tables: Iterable[SeatingTable]) -> dict[TableId, SeatingTable]:
    """Index tables by id for O(1) lookups."""
    return {table.id: table for table in tables}


def build_compatibility_graph(
    matrices: dict[Hashable, FloorMatrix],
    table_map: dict[TableId, SeatingTable],
    policy: CombinationPolicy,
) -> dict[TableId, set[TableId]]:
    """Return an undirected adjacency-set graph of tables that may be joined.

    Edges connect tables in touching matrix cells (4- or 8-neighbourhood per
    policy) that both have configured positions and satisfy ``policy.can_join``.
    O(n · d) for n tables and neighbourhood size d (4 or 8).
    """
    graph: dict[TableId, set[TableId]] = {table_id: set() for table_id in table_map}
    for matrix in matrices.values():
        for table_id in matrix.positions:
            if table_id in matrix.automatic or table_id not in table_map:
                continue
            table = table_map[table_id]
            for other_id in matrix.neighboring_tables(table_id, diagonal=policy.allow_diagonal):
                if other_id in matrix.automatic or other_id not in table_map:
                    continue
                if policy.can_join(table, table_map[other_id]):
                    graph[table_id].add(other_id)
                    graph[other_id].add(table_id)
    return graph


def connected_components(graph: dict[TableId, set[TableId]], nodes: set[TableId]) -> list[set[TableId]]:
    """Return connected components of the subgraph induced by ``nodes`` (BFS, O(V + E))."""
    unvisited = set(nodes)
    components: list[set[TableId]] = []
    while unvisited:
        start = unvisited.pop()
        component = {start}
        queue = deque([start])
        while queue:
            for neighbor in graph.get(queue.popleft(), ()):
                if neighbor in unvisited:
                    unvisited.remove(neighbor)
                    component.add(neighbor)
                    queue.append(neighbor)
        components.append(component)
    return components


def fewest_tables_for(capacities: Iterable[int], guests: int, max_tables: int) -> tuple[int, int] | None:
    """Return the best ``(table_count, excess_seats)`` able to seat ``guests``, ignoring adjacency.

    0/1 knapsack DP: ``best[s]`` is the fewest tables whose capacities sum to
    exactly ``s``. Sums are only tracked up to ``guests + largest - 1`` because a
    set that already seats everyone is never extended (that only adds tables and
    waste). Among sums ≥ guests the answer minimises tables, then excess seats.
    Returns ``None`` when no set of at most ``max_tables`` tables seats the party.
    Time O(n · S), space O(S), S = guests + largest capacity.
    """
    sizes = [capacity for capacity in capacities if capacity > 0]
    if guests <= 0:
        return (0, 0)
    if not sizes:
        return None
    limit = guests + max(sizes) - 1
    unreachable = max_tables + 1
    best = [unreachable] * (limit + 1)
    best[0] = 0
    for capacity in sizes:
        # Iterate sums downwards so each table is used at most once (0/1 knapsack).
        for total in range(limit, capacity - 1, -1):
            previous = total - capacity
            # Only extend sets that do not already seat the party.
            if previous < guests and best[previous] + 1 < best[total]:
                best[total] = best[previous] + 1
    options = [(best[total], total - guests) for total in range(guests, limit + 1) if best[total] <= max_tables]
    return min(options) if options else None


def _is_connected(graph: dict[TableId, set[TableId]], nodes: frozenset[TableId]) -> bool:
    """Return whether ``nodes`` form one connected group in ``graph`` (BFS on ≤ k nodes)."""
    if not nodes:
        return False
    start = next(iter(nodes))
    reached = {start}
    queue = deque([start])
    while queue:
        for neighbor in graph.get(queue.popleft(), ()):
            if neighbor in nodes and neighbor not in reached:
                reached.add(neighbor)
                queue.append(neighbor)
    return len(reached) == len(nodes)


def _connected_sets(
    graph: dict[TableId, set[TableId]],
    component: set[TableId],
    capacity_of: dict[TableId, int],
    guests: int,
    max_tables: int,
) -> Iterator[frozenset[TableId]]:
    """Yield connected table sets of ≤ ``max_tables`` that seat ``guests``.

    Sets grow one adjacent table at a time from every start table; ``seen``
    memoises each canonical ``frozenset`` so a combination reached in several
    orders is expanded once. Growth stops when a set seats the party.
    """
    seen: set[frozenset[TableId]] = set()
    stack: list[tuple[frozenset[TableId], int]] = []
    for start in component:
        first = frozenset((start,))
        if first not in seen:
            seen.add(first)
            stack.append((first, capacity_of[start]))
    while stack:
        tables, seats = stack.pop()
        if seats >= guests:
            # Skip sets with a redundant table (e.g. a 2-top next to a 6-top for 6
            # guests): the smaller connected set is already a candidate and ranks
            # higher. A "bridge" table that keeps the group connected is not redundant.
            if not any(
                seats - capacity_of[table] >= guests and _is_connected(graph, tables - {table}) for table in tables
            ):
                yield tables
            continue
        if len(tables) >= max_tables:
            continue
        frontier = {neighbor for table in tables for neighbor in graph[table] if neighbor in component} - tables
        for neighbor in frontier:
            grown = tables | {neighbor}
            if grown not in seen:
                seen.add(grown)
                stack.append((grown, seats + capacity_of[neighbor]))


def recommendation_score(table_count: int, excess: int, guests: int) -> int:
    """Return a 0–100 display score: 100 = one table with no empty seats.

    Ranking uses the exact sort key; the score only summarises it for people.
    """
    table_penalty = 20 * (table_count - 1)
    waste_penalty = round(40 * excess / max(guests, 1))
    return max(0, min(100, 100 - table_penalty - waste_penalty))


def recommend_table_combinations(
    tables: Iterable[SeatingTable],
    guests: int,
    policy: CombinationPolicy,
    *,
    limit: int = 5,
    matrices: dict[Hashable, FloorMatrix] | None = None,
) -> list[Recommendation]:
    """Rank the best free single tables and joinable table groups for a party.

    ``tables`` should be every non-inactive table of the restaurant with its
    status *for the requested slot*; only ``status == "available"`` tables are
    used. Ordering: fewest tables, then fewest empty seats, then lowest fee,
    then table numbers (stable, deterministic output).
    """
    all_tables = list(tables)
    if guests <= 0 or limit <= 0:
        return []
    table_map = build_table_map(all_tables)
    free = {table.id for table in all_tables if table.status == AVAILABLE and table.capacity > 0}
    if not free:
        return []
    capacity_of = {table_id: table_map[table_id].capacity for table_id in free}

    # DP feasibility/lower bound over all free tables (adjacency ignored).
    global_bound = fewest_tables_for(capacity_of.values(), guests, policy.max_tables)
    if global_bound is None:
        return []

    matrices = matrices if matrices is not None else build_floor_matrices(all_tables)
    graph = build_compatibility_graph(matrices, table_map, policy)

    candidates: set[frozenset[TableId]] = set()
    # Single tables are always physically valid, whatever the policy says about joining.
    candidates.update(frozenset((table_id,)) for table_id in free if capacity_of[table_id] >= guests)
    if policy.max_tables > 1:
        for component in connected_components(graph, free):
            if len(component) < 2:
                continue
            component_bound = fewest_tables_for((capacity_of[t] for t in component), guests, policy.max_tables)
            if component_bound is None:
                continue  # This group of joinable tables cannot seat the party.
            candidates.update(_connected_sets(graph, component, capacity_of, guests, policy.max_tables))

    def rank(combo: frozenset[TableId]) -> tuple[int, int, Decimal, tuple[str, ...]]:
        seats = sum(capacity_of[t] for t in combo)
        fee = sum((table_map[t].fee for t in combo), Decimal("0"))
        labels = tuple(sorted(table_map[t].table_number for t in combo))
        return (len(combo), seats - guests, fee, labels)

    # heapq.nsmallest keeps this O(m log limit) for m candidates.
    best = heapq.nsmallest(limit, candidates, key=rank)
    results = []
    for combo in best:
        count, excess, fee, _ = rank(combo)
        ordered = tuple(sorted(combo, key=lambda t: _table_sort_key(table_map[t])))
        results.append(
            Recommendation(
                table_ids=ordered,
                total_capacity=guests + excess,
                excess_capacity=excess,
                fee=fee,
                score=recommendation_score(count, excess, guests),
            )
        )
    return results
