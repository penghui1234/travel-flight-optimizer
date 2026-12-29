# -*- coding: utf-8 -*-
"""尽量分配 + 未分配名单(2026-12-30 客户确认口径)。

模型从「每人必须分配(全或无)」改为「尽量分配,分不出的人进未分配名单」:
- 容量不足时部分分配,未分配人员显性出现在 solution.csv / solve_result;
- 未分配罚分按 unit 人数计,分配人数优先于一切便利度;
- 已分配者之间仍按便利度、成本优化;
- 完全无人可分的极端情形才保留不可行提示。
"""

import csv

from pipeline.csv_writer import write_solution_csv, write_stats_csv
from pipeline.solver import InfeasibilityReport, Solution, solve

from factories import (
    make_constraint,
    make_person,
    make_resources,
    make_two_leg_pair,
)

SOLVE_SEC = 15


def _solve(constraints, resources):
    return solve(constraints, resources, time_limit_sec=SOLVE_SEC)


def _tight_capacity_case(person_count, seats_y):
    """单口岸单航班对,Y 舱 seats_y 个机位,person_count 个单人组。"""
    persons = [
        make_person(f"P{i:03d}", cabin="经济舱", household=f"H{i:03d}")
        for i in range(person_count)
    ]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": seats_y}, prices={"Y": 1000}, port="北京"
    )
    resources = make_resources(persons, flights, [pair])
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-CAP", "hard", "capacity"),
    ]
    return constraints, resources


# ── 容量不足:部分分配 + 未分配名单 ───────────────────────────────────────────


def test_partial_assignment_when_capacity_short():
    """3 人抢 2 机位:2 人分配、1 人进未分配名单,不再全模型不可行。"""
    constraints, resources = _tight_capacity_case(3, 2)
    result = _solve(constraints, resources)
    assert isinstance(result, Solution)
    assert len(result.assignments) == 2
    assert len(result.unassigned) == 1
    unassigned_ids = {u.person_id for u in result.unassigned}
    assigned_ids = {a.person_id for a in result.assignments}
    assert unassigned_ids.isdisjoint(assigned_ids)
    assert len(unassigned_ids | assigned_ids) == 3


def test_unassigned_penalty_counts_unit_headcount():
    """未分配罚分按 unit 人数计:2 人组比 1 人组优先留下(2 机位)。"""
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-A"),
        make_person("P002", cabin="经济舱", household="HJ-A"),
        make_person("P003", cabin="经济舱", household="HJ-B"),
    ]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": 2}, prices={"Y": 1000}, port="北京"
    )
    resources = make_resources(persons, flights, [pair])
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-CAP", "hard", "capacity"),
        make_constraint("R-HH", "hard", "same_group_same_assignment"),
    ]
    result = _solve(constraints, resources)
    assert isinstance(result, Solution)
    assert {a.person_id for a in result.assignments} == {"P001", "P002"}
    assert [u.person_id for u in result.unassigned] == ["P003"]


def test_assignment_count_dominates_convenience():
    """人数优先于便利度:宁可吃下超窗罚分也要多分配 1 人。

    1 个机位、抵达 21:40 超窗:便利优先会只分 0 人保 0 罚分;
    人数优先必须分 1 人、罚 80,另 1 人进未分配名单。
    """
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-A"),
        make_person("P002", cabin="经济舱", household="HJ-B"),
    ]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": 1}, prices={"Y": 1000},
        port="北京", arrive="21:40",
    )
    resources = make_resources(persons, flights, [pair])
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-CAP", "hard", "capacity"),
        make_constraint("R-WIN", "soft", "prefer_attr_window",
                        params={"direction": "去程", "field": "抵达",
                                "window": ["00:00", "18:00"], "weight": 80}),
    ]
    result = _solve(constraints, resources)
    assert isinstance(result, Solution)
    assert len(result.assignments) == 1
    assert len(result.unassigned) == 1
    assert result.convenience_score == 80


def test_full_assignment_still_optimizes_convenience():
    """容量充足时仍全员分配且便利度仍优化(选时间窗内的航班对)。"""
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-A"),
        make_person("P002", cabin="经济舱", household="HJ-B"),
    ]
    flights_a, pair_a = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": 2}, prices={"Y": 1200},
        port="北京", arrive="11:45",
    )
    flights_b, pair_b = make_two_leg_pair(
        "PAIR-B", "MU", seats={"Y": 2}, prices={"Y": 950},
        port="上海", arrive="21:40", airline="MU",
    )
    resources = make_resources(persons, flights_a + flights_b, [pair_a, pair_b])
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-WIN", "soft", "prefer_attr_window",
                        params={"direction": "去程", "field": "抵达",
                                "window": ["00:00", "18:00"], "weight": 80}),
    ]
    result = _solve(constraints, resources)
    assert isinstance(result, Solution)
    assert len(result.assignments) == 2
    assert not result.unassigned
    assert result.convenience_score == 0
    assert all(a.flight_pair_id == "PAIR-A" for a in result.assignments)


# ── 极端情形:完全无人可分才保留不可行提示 ────────────────────────────────────


def test_zero_assignable_keeps_infeasible_report():
    """机位为 0,完全无人可分:保留不可行提示而不是空结果页。"""
    constraints, resources = _tight_capacity_case(2, 0)
    result = _solve(constraints, resources)
    assert isinstance(result, InfeasibilityReport)
    assert "没有可分配" in result.message


def test_zero_assignable_candidates_blocked_keeps_candidate_diagnosis():
    """候选全部被硬规则阻断时,不可行报告仍带逐组候选阻断明细。"""
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-A", batch=1),
    ]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": 5}, prices={"Y": 1000}, batch=2
    )
    resources = make_resources(persons, flights, [pair])
    constraints = [make_constraint("R-ELIG", "hard", "cabin_eligibility")]
    from pipeline.compiler import EffectiveConfig
    result = solve(constraints, resources, time_limit_sec=SOLVE_SEC,
                   effective_config=EffectiveConfig(batch_rule_enabled=True,
                                                    batch_default=1))
    assert isinstance(result, InfeasibilityReport)
    assert "没有可分配" in result.message
    assert result.candidate_conflicts
    assert "HJ-A" in result.candidate_conflict_details


# ── 结果层:未分配名单显性落盘 ────────────────────────────────────────────────


def test_solution_csv_lists_unassigned_persons(tmp_path):
    """solution.csv 显性列出未分配人员:求解状态=未分配,航班/舱位列留空。"""
    constraints, resources = _tight_capacity_case(3, 2)
    result = _solve(constraints, resources)
    assert isinstance(result, Solution)
    path = tmp_path / "solution.csv"
    write_solution_csv(result, resources, path, constraints=constraints,
                       constraints_source="核对后的启用规则")
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 3
    un = [r for r in rows if r["求解状态"] == "未分配"]
    assert len(un) == 1
    assert un[0]["去程航班"] == "" and un[0]["舱位"] == "" and un[0]["口岸"] == ""
    assert un[0]["未分配原因"]
    assigned = [r for r in rows if r["求解状态"] == "已分配"]
    assert len(assigned) == 2
    # 已分配行排序在前,未分配行按人员ID排在末尾。
    assert [r["求解状态"] for r in rows] == ["已分配", "已分配", "未分配"]


def test_stats_csv_excludes_unassigned_from_usage(tmp_path):
    """stats 运力消耗只含已分配者,不含未分配人员。"""
    constraints, resources = _tight_capacity_case(3, 2)
    result = _solve(constraints, resources)
    assert isinstance(result, Solution)
    stats_path = tmp_path / "stats.csv"
    write_stats_csv(result, resources, stats_path)
    with open(stats_path, newline="", encoding="utf-8-sig") as handle:
        stats_rows = list(csv.DictReader(handle))
    ca_out = next(r for r in stats_rows if r["航班号"] == "CA-OUT")
    assert ca_out["Y舱已分配"] == "2"
    assert ca_out["Y舱总机位"] == "2"
