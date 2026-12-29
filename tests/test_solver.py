# -*- coding: utf-8 -*-
"""solver.py 两阶段求解端到端测试(小样本)。

覆盖:全员分配、两阶段词序(便利优先于成本)、成本最小化、软偏好满足与违反、
VIP 降舱语义、不可行时的最小冲突集诊断、候选阻断摘要、solve_from_session 往返。

语义要点(与历史 132 测试套件验证结论一致):
- 两阶段词序优化下,阶段一先把便利惩罚压到最小,阶段二才压成本;
  因此头等舱 VIP 在没有 cabin_min 规则时可能被分到经济舱,这是正确语义。
- 撤掉引发不可行的那条规则后,模型必须恢复可行(最小冲突集的定义性检查)。
"""

from pipeline.constraints import load_constraints, save_constraints
from pipeline.resources import load_resources, save_resources
from pipeline.solver import (
    InfeasibilityReport,
    Solution,
    solve,
    solve_from_session,
)

from factories import (
    demo_constraints,
    demo_resources,
    make_connection,
    make_constraint,
    make_person,
    make_resources,
    make_two_leg_pair,
)

SOLVE_SEC = 15


def _solve(constraints, resources):
    return solve(constraints, resources, time_limit_sec=SOLVE_SEC)


def _by_person(result):
    return {a.person_id: a for a in result.assignments}


# ── 全员分配与结构语义 ───────────────────────────────────────────────────────


def test_all_active_persons_assigned():
    """4 名活跃人员全部分配,不出席的 P005 不在结果中。"""
    result = _solve(demo_constraints(), demo_resources())
    assert isinstance(result, Solution)
    assert result.status == "OPTIMAL"
    assert set(_by_person(result)) == {"P001", "P002", "P003", "P004"}


def test_same_household_same_pair():
    """同户籍号成员必须落在同一航班对(结构层约束)。"""
    result = _solve(demo_constraints(), demo_resources())
    by_person = _by_person(result)
    assert by_person["P001"].flight_pair_id == by_person["P002"].flight_pair_id
    assert by_person["P003"].flight_pair_id == by_person["P004"].flight_pair_id


# ── 两阶段词序:便利优先,成本其次 ────────────────────────────────────────────


def test_stage1_convenience_dominates_cost():
    """阶段一优先:全体选不晚到的 PAIR-CA,即使 PAIR-MU 更便宜。

    时间窗 [00:00,18:00]:CA 抵达 11:45 无惩罚,MU 抵达 21:40 每单元罚 80。
    便利惩罚 0 唯一可达方式是所有人都在 CA。
    """
    result = _solve(demo_constraints(), demo_resources())
    assert result.convenience_score == 0
    assert all(a.flight_pair_id == "PAIR-CA" for a in result.assignments)


def test_stage2_cost_minimized_within_convenience():
    """阶段二:惩罚不增的前提下,成本压到最低。

    全员锁在 CA 后,每人都取自己允许的最便宜舱位(全部 Y):
    4 人 × 2 程 × (1200 票价 + 90 税费) = 10320。
    """
    result = _solve(demo_constraints(), demo_resources())
    assert result.cost_score == 4 * 2 * (1200 + 90)
    assert all(a.cabin == "Y" for a in result.assignments)


def test_vip_downgrade_to_economy_is_valid_semantics():
    """头等舱 VIP 被分到经济舱:可降舱 + 成本最小化的正确结果(无 cabin_min 时)。"""
    result = _solve(demo_constraints(), demo_resources())
    assert _by_person(result)["P001"].cabin == "Y"


def test_cabin_min_keeps_vip_at_business():
    """加 cabin_min(VIP1 最低 C)后,陈伟取满足下限的最便宜舱位 C。

    成本 = 陈伟 C 2×(3100+90) + 其余 3 人 Y 2×(1200+90)。
    """
    constraints = demo_constraints() + [
        make_constraint("R-MIN", "hard", "cabin_min",
                        params={"if": {"职级": ["VIP1"]}, "min_cabin": "C"})]
    result = _solve(constraints, demo_resources())
    assert isinstance(result, Solution)
    assert _by_person(result)["P001"].cabin == "C"
    assert result.cost_score == 2 * (3100 + 90) + 3 * 2 * (1200 + 90)


# ── 软偏好:满足与违反都如实反映在分数里 ──────────────────────────────────────


def test_soft_window_violation_adds_penalty():
    """两个航班对都在时间窗外时,每个单元各罚 80(共 160),仍取最便宜的 MU。"""
    constraints = demo_constraints(window=["00:00", "10:00"])
    result = _solve(constraints, demo_resources())
    assert isinstance(result, Solution)
    assert result.convenience_score == 2 * 80
    # 惩罚无法避免时,阶段二选成本更低的 MU(全员 Y)
    assert all(a.flight_pair_id == "PAIR-MU" for a in result.assignments)
    assert result.cost_score == 4 * 2 * (950 + 90)


def test_prefer_match_satisfied_zero_penalty():
    """口岸=属地城市的偏好可满足时,惩罚为 0 且全部落在本地口岸。"""
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-001", city="北京"),
        make_person("P002", cabin="经济舱", household="HJ-002", city="北京"),
    ]
    flights_a, pair_a = make_two_leg_pair("PAIR-A", "CA", seats={"Y": 2},
                                          prices={"Y": 1000}, port="北京")
    flights_b, pair_b = make_two_leg_pair("PAIR-B", "MU", seats={"Y": 2},
                                          prices={"Y": 1000}, port="上海", airline="MU")
    resources = make_resources(persons, flights_a + flights_b, [pair_a, pair_b])
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-PREF", "soft", "prefer_match",
                        params={"prefer": "口岸城市=属地城市", "weight": 100}),
    ]
    result = _solve(constraints, resources)
    assert result.convenience_score == 0
    assert all(a.flight_pair_id == "PAIR-A" for a in result.assignments)


def test_prefer_match_violation_counts_per_unit():
    """本地口岸机位只够一个单元时,被迫外迁的单元各罚 100。"""
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-001", city="北京"),
        make_person("P002", cabin="经济舱", household="HJ-002", city="北京"),
    ]
    flights_a, pair_a = make_two_leg_pair("PAIR-A", "CA", seats={"Y": 1},
                                          prices={"Y": 1000}, port="北京")
    flights_b, pair_b = make_two_leg_pair("PAIR-B", "MU", seats={"Y": 2},
                                          prices={"Y": 1000}, port="上海", airline="MU")
    resources = make_resources(persons, flights_a + flights_b, [pair_a, pair_b])
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-CAP", "hard", "capacity"),
        make_constraint("R-PREF", "soft", "prefer_match",
                        params={"prefer": "口岸城市=属地城市", "weight": 100}),
    ]
    result = _solve(constraints, resources)
    assert isinstance(result, Solution)
    assert result.convenience_score == 100
    pairs = {a.flight_pair_id for a in result.assignments}
    assert pairs == {"PAIR-A", "PAIR-B"}


def test_nearest_port_prefers_cheapest_connection():
    """nearest_port(价格):选国内联程最便宜的口岸,差价即惩罚。"""
    persons = [make_person("P001", cabin="经济舱", household="HJ-001", city="北京")]
    flights_s, pair_s = make_two_leg_pair("PAIR-S", "CA", seats={"Y": 5},
                                          prices={"Y": 1000}, port="深圳")
    flights_g, pair_g = make_two_leg_pair("PAIR-G", "MU", seats={"Y": 5},
                                          prices={"Y": 1000}, port="广州", airline="MU")
    connections = [
        make_connection("CONN-0", origin="北京", port="深圳", price=100),
        make_connection("CONN-1", origin="北京", port="广州", price=300),
    ]
    resources = make_resources(persons, flights_s + flights_g, [pair_s, pair_g],
                               connections)
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-NEAR", "soft", "nearest_port",
                        params={"metric": "价格", "weight": 1}),
    ]
    result = _solve(constraints, resources)
    assert result.convenience_score == 0
    assert result.assignments[0].flight_pair_id == "PAIR-S"
    assert result.assignments[0].port == "深圳"


def test_linked_assignment_staff_follows_abo():
    """员工跟随同城 ABO:ABO 落在哪,员工必须在同一航班对。

    PAIR-A 只 1 个机位(容不下两人),唯一可行解是两人都上 PAIR-B。
    """
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-A", city="北京",
                    identity="ABO"),
        make_person("P002", cabin="经济舱", household="HJ-S", city="北京",
                    identity="员工"),
    ]
    flights_a, pair_a = make_two_leg_pair("PAIR-A", "CA", seats={"Y": 1},
                                          prices={"Y": 1000})
    flights_b, pair_b = make_two_leg_pair("PAIR-B", "MU", seats={"Y": 2},
                                          prices={"Y": 1000}, airline="MU")
    resources = make_resources(persons, flights_a + flights_b, [pair_a, pair_b])
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-CAP", "hard", "capacity"),
        make_constraint("R-LINK", "hard", "linked_assignment"),
    ]
    result = _solve(constraints, resources)
    assert isinstance(result, Solution)
    by_person = _by_person(result)
    assert by_person["P001"].flight_pair_id == "PAIR-B"
    assert by_person["P002"].flight_pair_id == "PAIR-B"


# ── 不可行:最小冲突集诊断 ────────────────────────────────────────────────────


def test_infeasible_minimal_conflict_set():
    """客座率 10% 时全部机位取整为 0:完全无人可分,保留不可行提示。

    尽量分配口径(2026-12-30)下模型恒可行,不再做最小冲突集删除诊断;
    语义要点变为:撤掉引发容量归零的规则(R4)后,全员恢复分配。
    """
    bad = _solve(demo_constraints(max_ratio=0.1), demo_resources())
    assert isinstance(bad, InfeasibilityReport)
    assert "没有可分配" in bad.message
    assert set(bad.violated_constraints) >= {"R4"}
    assert bad.core_constraints == []
    assert bad.core_diagnosis_complete is False

    # 定义性检查:撤掉 R4 后全员恢复分配
    recovered = _solve([c for c in demo_constraints(max_ratio=0.1) if c.id != "R4"],
                       demo_resources())
    assert isinstance(recovered, Solution)
    assert len(recovered.assignments) == 4
    assert not recovered.unassigned

    # 只留 R4 仍完全无人可分
    still_bad = _solve([c for c in demo_constraints(max_ratio=0.1) if c.id == "R4"],
                       demo_resources())
    assert isinstance(still_bad, InfeasibilityReport)


def test_infeasible_report_reasons_and_candidate_conflicts():
    """候选全部被阻断时,报告包含按单元记录的阻断明细与规则统计。"""
    constraints = [make_constraint("R-CONN", "hard", "connection_required")]
    bad = _solve(constraints, demo_resources())
    assert isinstance(bad, InfeasibilityReport)
    # demo 资源没有联程数据,且属地城市(北京)≠ 口岸(深圳)→ 全部候选被阻断
    assert bad.candidate_conflicts
    assert set(bad.candidate_conflict_details) == {"HJ-001", "HJ-002"}
    detail = bad.candidate_conflict_details["HJ-001"]
    assert "R-CONN" in detail
    assert "航班对均被阻断" in detail
    assert bad.violated_constraints == ["R-CONN"]
    # 汇总原因里点名了硬规则
    assert any("R-CONN" in reason for reason in bad.reasons)


# ── solve_from_session 往返 ──────────────────────────────────────────────────


def test_solve_from_session_roundtrip(tmp_path):
    """constraints.json + resources.json 落盘后,solve_from_session 完整跑通。"""
    save_constraints(demo_constraints(), tmp_path / "constraints.json")
    save_resources(demo_resources(), tmp_path / "resources.json")
    result = solve_from_session(tmp_path)
    assert result["status"] == "OPTIMAL"
    assert result["num_assigned"] == 4
    first = result["assignments"][0]
    assert set(first) == {"person_id", "flight_pair", "outbound", "return",
                          "cabin", "port"}


def test_session_files_pass_schema_validation(tmp_path):
    """落盘的会话文件本身能通过 load_* 的 schema 校验(与线上一致)。"""
    save_constraints(demo_constraints(), tmp_path / "constraints.json")
    save_resources(demo_resources(), tmp_path / "resources.json")
    constraints = load_constraints(tmp_path / "constraints.json")
    resources = load_resources(tmp_path / "resources.json")
    assert [c.id for c in constraints] == ["R1", "R2", "R3", "R4", "R5"]
    assert len(resources.persons) == 5
    # CP-SAT 可直接编译,确保落盘数据没有语义损耗
    from pipeline.compiler import compile_model
    ctx = compile_model(constraints, resources)
    assert len(ctx.units) == 2
    assert len(ctx.flight_pairs) == 2
