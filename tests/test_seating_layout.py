"""Pure unit tests for floor matrices, the compatibility graph and recommendations (no database)."""

from __future__ import annotations

import itertools
import random

import pytest

from app.services.seating_layout import (
    CombinationPolicy,
    FloorMatrix,
    MatrixPositionError,
    SeatingTable,
    build_compatibility_graph,
    build_floor_matrices,
    build_table_map,
    connected_components,
    fewest_tables_for,
    recommend_table_combinations,
    recommendation_score,
)


def table(
    table_id: str,
    capacity: int = 4,
    row: int | None = None,
    col: int | None = None,
    *,
    floor: str = "F1",
    shape: str = "square",
    zone: str | None = None,
    status: str = "available",
    fee: int = 100,
) -> SeatingTable:
    return SeatingTable(
        id=table_id,
        floor_id=floor,
        table_number=table_id,
        capacity=capacity,
        table_type=shape,
        zone_id=zone,
        grid_row=row,
        grid_col=col,
        status=status,
        fee=fee,  # type: ignore[arg-type]
    )


POLICY = CombinationPolicy()


# --------------------------------------------------------------------------- matrix


def test_matrix_matches_configured_positions_and_reports_empty_cells():
    matrix = FloorMatrix.from_tables(
        "F1",
        [
            table("T01", row=0, col=0),
            table("T02", row=0, col=1),
            table("T03", row=0, col=3),
            table("T04", row=1, col=1),
        ],
    )
    assert matrix.as_rows() == [["T01", "T02", None, "T03"], [None, "T04", None, None]]
    assert matrix.table_at(0, 3) == "T03"
    assert matrix.table_at(5, 5) is None and matrix.table_at(-1, 0) is None
    assert matrix.position_of("T04") == (1, 1)
    assert matrix.empty_positions() == [(0, 2), (1, 0), (1, 2), (1, 3)]
    assert sorted(matrix.neighboring_tables("T02")) == ["T01", "T04"]
    assert matrix.neighboring_tables("T03") == []


def test_empty_floor_builds_an_empty_matrix():
    matrix = FloorMatrix.from_tables("F1", [])
    assert matrix.as_rows() == [] and matrix.empty_positions() == []
    assert matrix.table_at(0, 0) is None
    assert build_floor_matrices([]) == {}


def test_tables_without_coordinates_are_laid_out_below_the_plan():
    matrix = FloorMatrix.from_tables(
        "F1", [table("A", row=2, col=1)] + [table(f"Z{i}") for i in range(5)] + [table("BAD", row=-3, col=1)]
    )
    assert matrix.position_of("A") == (2, 1)
    automatic = {table_id: matrix.position_of(table_id) for table_id in matrix.automatic}
    assert set(automatic) == {"BAD", "Z0", "Z1", "Z2", "Z3", "Z4"}
    assert all(row >= 3 for row, _ in automatic.values())
    assert len(set(automatic.values())) == len(automatic)  # no overlaps


def test_duplicate_coordinates_never_share_a_cell():
    matrix = FloorMatrix.from_tables("F1", [table("T2", row=0, col=0), table("T1", row=0, col=0)])
    assert matrix.table_at(0, 0) == "T1"  # deterministic winner (table number order)
    assert matrix.conflicts == ["T2"] and "T2" in matrix.automatic
    assert matrix.position_of("T2") != (0, 0)


def test_multiple_floors_get_independent_matrices():
    matrices = build_floor_matrices(
        [
            table("A", row=0, col=0, floor="F1"),
            table("B", row=0, col=0, floor="F2"),
            table("C", row=3, col=4, floor="F2"),
        ]
    )
    assert matrices["F1"].as_rows() == [["A"]]
    assert matrices["F2"].row_count == 4 and matrices["F2"].col_count == 5
    assert matrices["F2"].table_at(0, 0) == "B"


def test_place_move_and_remove_keep_the_matrix_consistent():
    matrix = FloorMatrix.from_tables("F1", [table("A", row=0, col=0), table("B", row=0, col=1)])
    with pytest.raises(MatrixPositionError):
        matrix.place("C", 0, 1)  # occupied
    with pytest.raises(MatrixPositionError):
        matrix.place("C", 101, 0)  # out of range
    with pytest.raises(MatrixPositionError):
        matrix.place("A", 4, 4)  # already placed
    with pytest.raises(MatrixPositionError):
        matrix.move("A", 0, 1)  # onto another table
    assert matrix.position_of("A") == (0, 0)  # failed move changed nothing

    matrix.move("A", 2, 3)
    assert matrix.table_at(0, 0) is None and matrix.table_at(2, 3) == "A"
    assert matrix.row_count == 3 and matrix.col_count == 4

    matrix.remove("A")
    assert matrix.position_of("A") is None
    assert matrix.as_rows() == [[None, "B"]]  # trailing empty rows/columns trimmed
    with pytest.raises(MatrixPositionError):
        matrix.move("A", 0, 0)


def test_moving_an_automatic_table_makes_its_position_configured():
    matrix = FloorMatrix.from_tables("F1", [table("A")])
    assert "A" in matrix.automatic
    matrix.move("A", 3, 3)
    assert "A" not in matrix.automatic and matrix.position_of("A") == (3, 3)


def test_diagonal_neighbours_are_optional():
    matrix = FloorMatrix.from_tables("F1", [table("A", row=0, col=0), table("B", row=1, col=1)])
    assert matrix.neighboring_tables("A") == []
    assert matrix.neighboring_tables("A", diagonal=True) == ["B"]


# --------------------------------------------------------------------------- hash map + graph


def test_table_map_gives_direct_lookup():
    tables = [table(f"T{i}", capacity=i + 1) for i in range(50)]
    table_map = build_table_map(tables)
    assert table_map["T42"].capacity == 43 and len(table_map) == 50


def test_graph_connects_only_adjacent_compatible_tables():
    tables = [
        table("A", row=0, col=0),
        table("B", row=0, col=1),
        table("C", row=0, col=3),  # gap at (0, 2): not adjacent to B
        table("R", row=1, col=0, shape="round"),  # round tables are not joinable by default
        table("W", row=1, col=1, zone="window"),  # different zone from B above it
    ]
    graph = build_compatibility_graph(build_floor_matrices(tables), build_table_map(tables), POLICY)
    assert graph["A"] == {"B"} and graph["B"] == {"A"}
    assert graph["C"] == set() and graph["R"] == set() and graph["W"] == set()


def test_policy_is_configurable():
    tables = [table("A", row=0, col=0, shape="round"), table("B", row=1, col=1, shape="round", zone="z")]
    permissive = CombinationPolicy(allow_diagonal=True, same_zone_only=False, joinable_shapes=frozenset({"round"}))
    graph = build_compatibility_graph(build_floor_matrices(tables), build_table_map(tables), permissive)
    assert graph["A"] == {"B"}


def test_automatically_placed_tables_are_never_combined():
    tables = [table("A"), table("B")]  # no coordinates: laid out side by side, but not really adjacent
    matrices = build_floor_matrices(tables)
    assert matrices["F1"].neighboring_tables("A") == ["B"]
    assert build_compatibility_graph(matrices, build_table_map(tables), POLICY) == {"A": set(), "B": set()}


def test_connected_components_respect_the_node_filter():
    graph = {"A": {"B"}, "B": {"A", "C"}, "C": {"B"}, "D": set()}
    components = connected_components(graph, {"A", "C", "D"})  # B (the bridge) is not free
    assert sorted(sorted(c) for c in components) == [["A"], ["C"], ["D"]]


# --------------------------------------------------------------------------- dynamic programming


def brute_force_best(capacities, guests, max_tables):
    best = None
    for size in range(1, max_tables + 1):
        for combo in itertools.combinations(capacities, size):
            if sum(combo) >= guests:
                option = (size, sum(combo) - guests)
                best = option if best is None or option < best else best
    return best


def test_knapsack_matches_brute_force():
    rng = random.Random(7)
    for _ in range(300):
        capacities = [rng.choice([2, 2, 4, 4, 6, 8]) for _ in range(rng.randint(1, 8))]
        guests = rng.randint(1, 20)
        max_tables = rng.randint(1, 4)
        assert fewest_tables_for(capacities, guests, max_tables) == brute_force_best(capacities, guests, max_tables)


def test_knapsack_edge_cases():
    assert fewest_tables_for([2, 4, 4, 6, 2], 6, 3) == (1, 0)
    assert fewest_tables_for([2, 2], 6, 3) is None  # not enough seats
    assert fewest_tables_for([4, 4, 4], 12, 2) is None  # needs more tables than allowed
    assert fewest_tables_for([], 2, 3) is None
    assert fewest_tables_for([4], 0, 3) == (0, 0)


# --------------------------------------------------------------------------- recommendations

SPEC_FLOOR = [
    table("T01", 2, 0, 0),
    table("T02", 4, 0, 1),
    table("T03", 4, 0, 3),
    table("T04", 6, 1, 1),
    table("T05", 2, 1, 2),
]


def test_single_exact_table_ranks_first():
    ranked = recommend_table_combinations(SPEC_FLOOR, 6, POLICY)
    assert ranked[0].table_ids == ("T04",) and ranked[0].excess_capacity == 0 and ranked[0].score == 100
    assert ("T01", "T02") in [r.table_ids for r in ranked]
    # T02 + T03 seat 8 but are separated by an empty cell: never suggested.
    assert all(set(r.table_ids) != {"T02", "T03"} for r in ranked)


def test_minimum_tables_then_minimum_excess():
    ranked = recommend_table_combinations(SPEC_FLOOR, 8, POLICY)
    assert [r.table_ids for r in ranked] == [("T04", "T05"), ("T02", "T04")]
    assert [(r.table_count, r.excess_capacity) for r in ranked] == [(2, 0), (2, 2)]


def test_combinations_never_contain_a_redundant_table():
    ranked = recommend_table_combinations([table("A", 2, 0, 0), table("B", 6, 0, 1)], 6, POLICY)
    assert [r.table_ids for r in ranked] == [("B",)]


def test_bridge_table_is_kept_when_it_connects_the_group():
    tables = [table("A", 4, 0, 0), table("B", 2, 0, 1), table("C", 4, 0, 2)]
    ranked = recommend_table_combinations(tables, 8, POLICY)
    assert [r.table_ids for r in ranked] == [("A", "B", "C")]


def test_unavailable_tables_are_excluded():
    tables = [table("A", 4, 0, 0, status="reserved"), table("B", 4, 0, 1), table("C", 4, 0, 2, status="maintenance")]
    assert [r.table_ids for r in recommend_table_combinations(tables, 4, POLICY)] == [("B",)]
    assert recommend_table_combinations(tables, 8, POLICY) == []  # B's neighbours are taken


def test_incompatible_tables_are_not_combined():
    tables = [table("A", 4, 0, 0, shape="round"), table("B", 4, 0, 1, shape="round")]
    assert recommend_table_combinations(tables, 8, POLICY) == []
    tables = [table("A", 4, 0, 0, zone="terrace"), table("B", 4, 0, 1, zone="indoor")]
    assert recommend_table_combinations(tables, 8, POLICY) == []
    tables = [table("A", 4, 0, 0, floor="F1"), table("B", 4, 0, 1, floor="F2")]
    assert recommend_table_combinations(tables, 8, POLICY) == []


def test_no_valid_combination_returns_empty():
    assert recommend_table_combinations([table("A", 2, 0, 0)], 6, POLICY) == []
    assert recommend_table_combinations([], 2, POLICY) == []
    assert recommend_table_combinations(SPEC_FLOOR, 0, POLICY) == []


def test_large_party_respects_max_tables():
    row = [table(f"T{i:02d}", 4, 0, i) for i in range(6)]
    assert recommend_table_combinations(row, 16, POLICY) == []  # needs 4 tables, policy allows 3
    ranked = recommend_table_combinations(row, 16, CombinationPolicy(max_tables=4))
    assert ranked and all(r.table_count == 4 and r.excess_capacity == 0 for r in ranked)
    assert all(_contiguous(r.table_ids) for r in ranked)


def _contiguous(ids):
    cols = sorted(int(i[1:]) for i in ids)
    return cols == list(range(cols[0], cols[0] + len(cols)))


def test_ties_break_on_fee_then_table_number_and_limit_applies():
    tables = [table("B", 4, 0, 0, fee=300), table("A", 4, 2, 0, fee=300), table("C", 4, 4, 0, fee=100)]
    ranked = recommend_table_combinations(tables, 4, POLICY, limit=2)
    assert [r.table_ids for r in ranked] == [("C",), ("A",)]


def test_recommendations_are_unique_sets():
    grid = [table(f"R{r}C{c}", 2, r, c) for r in range(4) for c in range(4)]
    ranked = recommend_table_combinations(grid, 6, POLICY, limit=50)
    sets = [frozenset(r.table_ids) for r in ranked]
    assert len(sets) == len(set(sets))
    assert all(r.table_count == 3 and r.excess_capacity == 0 for r in ranked)


def test_large_floor_stays_fast():
    import time

    grid = [
        table(f"R{r:02d}C{c:02d}", random.Random(r * 50 + c).choice([2, 4, 6]), r, c)
        for r in range(30)
        for c in range(30)
    ]
    started = time.perf_counter()
    ranked = recommend_table_combinations(grid, 14, POLICY)
    assert ranked and time.perf_counter() - started < 3


def test_score_summarises_rank():
    assert recommendation_score(1, 0, 4) == 100
    assert recommendation_score(2, 0, 4) == 80
    assert recommendation_score(1, 2, 4) == 80
    assert recommendation_score(3, 50, 2) == 0
