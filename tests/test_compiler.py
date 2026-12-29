# -*- coding: utf-8 -*-
"""compiler.py 编译器测试。

覆盖:决策变量结构(每单元至多一个航班对 + 未分配指示变量、舱位变量只允许降舱)、
候选阻断与原因记录(_block_candidate 的规则级解释)、
以及各 _handle_* 处理器的模型级语义(直接对编译产物求解断言)。

尽量分配口径(2026-12-30)后模型恒可行:「候选被阻断/容量不足」的断言
一律用 solve_max_assigned/max_assigned_units 探针断言最多可分配单元数。
"""

from ortools.sat.python import cp_model

from pipeline.compiler import applicable_constraints, compile_model
from pipeline.effective import EffectiveConfig
from pipeline.resources import Resource, ResourceSet

from factories import (
    demo_constraints,
    demo_resources,
    direct_solve,
    make_connection,
    make_constraint,
    make_person,
    make_resources,
    make_two_leg_pair,
    max_assigned_units,
    solve_max_assigned,
)

FEASIBLE = (cp_model.OPTIMAL, cp_model.FEASIBLE)


# ── 变量结构 ─────────────────────────────────────────────────────────────────


def test_units_built_from_active_persons_only():
    """不出席的人不进入单元与变量表(must_attend 的结构层实现)。"""
    ctx = compile_model(demo_constraints(), demo_resources())
    assert {u.id for u in ctx.units} == {"HJ-001", "HJ-002"}
    assert set(ctx.person_unit_idx) == {"P001", "P002", "P003", "P004"}
    assert "P005" not in ctx.person_by_id


def test_every_unit_has_one_var_per_pair():
    """x[单元][航班对] 变量矩阵:2 个单元 × 2 个航班对。"""
    ctx = compile_model(demo_constraints(), demo_resources())
    assert len(ctx.x) == 2
    assert all(len(row) == 2 for row in ctx.x)


def test_cabin_vars_allow_downgrade_not_upgrade():
    """舱位变量只对允许舱位存在:头等舱有 F/C/Y,经济舱只有 Y(结构上不可升舱)。"""
    ctx = compile_model(demo_constraints(), demo_resources())
    # 陈伟(头等舱):F/C/Y 三个舱位变量都存在(允许降舱)
    for cabin in ("F", "C", "Y"):
        assert ("P001", 0, cabin) in ctx.cabin_x
    # 王强(经济舱):只有 Y,C/F 根本没有变量(不可升舱)
    assert ("P003", 0, "Y") in ctx.cabin_x
    assert ("P003", 0, "C") not in ctx.cabin_x
    assert ("P003", 0, "F") not in ctx.cabin_x


def test_pair_port_normalized_from_outbound_flight():
    """航班对口岸取去程航班口岸,并剥掉 (PEK) 这类代码后缀。"""
    ctx = compile_model(demo_constraints(), demo_resources())
    assert ctx.pair_port == {0: "深圳", 1: "深圳"}


# ── capacity:0 机位舱位不加约束 ──────────────────────────────────────────────


def _zero_f_seat_resources():
    """一个航班对:F 机位 0、C/Y 各 2;票价 F 极端便宜(1 元)。

    若 F 舱不受任何约束,成本最小化必然选 F(1 元),这是检测
    "capacity 是否对 0 机位舱位加了约束" 的最敏感探针。
    """
    persons = [make_person("P001", cabin="头等舱", household="HJ-001")]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"F": 0, "C": 2, "Y": 2},
        prices={"F": 1, "C": 5000, "Y": 4000}, tax=0)
    return make_resources(persons, flights, [pair])


def test_capacity_skips_zero_seat_cabin():
    """capacity 处理器对总机位=0 的舱位不加约束(语义要点:阻断由 cabin_eligibility 完成)。

    只有 capacity 一条规则时,F 机位为 0 的航班仍能分出 F 舱:
    成本最小化选中 1 元的 F 票,说明 seats_used[F] <= 0 这类约束不存在。
    """
    from pipeline.solver import Solution, solve

    result = solve([make_constraint("R-CAP", "hard", "capacity")],
                   _zero_f_seat_resources(), time_limit_sec=15)
    assert isinstance(result, Solution)
    assert result.assignments[0].cabin == "F"


def test_cabin_eligibility_blocks_zero_seat_cabin():
    """同样的资源,加上 cabin_eligibility 后 0 机位舱位被阻断。

    F(0 机位)不可选,成本最小的合法舱位是 Y(4000 < C 5000)。
    """
    from pipeline.solver import Solution, solve

    constraints = [
        make_constraint("R-CAP", "hard", "capacity"),
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
    ]
    result = solve(constraints, _zero_f_seat_resources(), time_limit_sec=15)
    assert isinstance(result, Solution)
    assert result.assignments[0].cabin == "Y"


# ── cabin_eligibility:候选阻断与原因记录 ─────────────────────────────────────


def test_eligibility_blocks_pair_and_records_reason():
    """经济舱乘客面对 Y 机位为 0 的航班对:整个候选被阻断并记录规则级原因。"""
    persons = [make_person("P001", cabin="经济舱", household="HJ-001")]
    flights_a, pair_a = make_two_leg_pair("PAIR-A", "CA", seats={"Y": 1})
    flights_b, pair_b = make_two_leg_pair("PAIR-B", "MU", seats={"Y": 0, "C": 1},
                                          prices={"C": 900}, airline="MU")
    resources = make_resources(persons, flights_a + flights_b, [pair_a, pair_b])
    ctx = compile_model([make_constraint("R-ELIG", "hard", "cabin_eligibility")],
                        resources)
    reasons = ctx.candidate_failures[("HJ-001", "PAIR-B")]
    assert any("[R-ELIG]" in reason and "无可用机位" in reason for reason in reasons)
    # PAIR-A 未被阻断:尽量分配口径下最多分 1 个单元,且只能选 PAIR-A
    solver, status = solve_max_assigned(ctx)
    assert status in FEASIBLE
    assert solver.value(ctx.x[0][ctx.pair_idx["PAIR-A"]]) == 1


# ── connection_required:候选阻断与原因记录 ───────────────────────────────────


def test_connection_required_blocks_all_pairs_without_connection():
    """属地城市到口岸没有国内联程时,全部候选被阻断,原因按单元记录。

    尽量分配口径:全部候选被阻断 = 最多可分配 0 个单元(未分配名单)。
    """
    ctx = compile_model(
        [make_constraint("R-CONN", "hard", "connection_required")], demo_resources())
    assert max_assigned_units(ctx) == 0
    for unit_id, pair_id in (("HJ-001", "PAIR-CA"), ("HJ-001", "PAIR-MU"),
                             ("HJ-002", "PAIR-CA"), ("HJ-002", "PAIR-MU")):
        reasons = ctx.candidate_failures[(unit_id, pair_id)]
        assert any("[R-CONN]" in r and "没有属地城市到口岸的国内联程" in r
                   for r in reasons)


def test_connection_required_same_city_port_exempt():
    """属地城市就是口岸城市时不需要国内联程,候选不被阻断。"""
    persons = [make_person("P001", cabin="经济舱", household="HJ-001", city="深圳")]
    flights, pair = make_two_leg_pair("PAIR-A", "CA", seats={"Y": 2},
                                      port="深圳(PEK)")
    resources = make_resources(persons, flights, [pair])
    _, _, status = direct_solve(
        [make_constraint("R-CONN", "hard", "connection_required")], resources)
    assert status in FEASIBLE


def test_connection_required_satisfied_by_connection():
    """存在匹配的国内联程(出发=属地城市,口岸=航班对口岸)时可行。"""
    persons = [make_person("P001", cabin="经济舱", household="HJ-001", city="北京")]
    flights, pair = make_two_leg_pair("PAIR-A", "CA", seats={"Y": 2},
                                      port="深圳(PEK)")
    connections = [make_connection("CONN-0", origin="北京", port="深圳")]
    resources = make_resources(persons, flights, [pair], connections)
    _, _, status = direct_solve(
        [make_constraint("R-CONN", "hard", "connection_required")], resources)
    assert status in FEASIBLE


def test_connection_skip_removes_candidate_blocks_and_restores_with_data():
    """缺联程数据时 C11 不得执行；配置恢复后仍按原规则阻断。"""
    constraints = [
        make_constraint("R-CONN", "hard", "connection_required"),
        make_constraint("R-BACK", "soft", "avoid_backtracking"),
        make_constraint("R-NEAR", "soft", "nearest_port", {"metric": "价格"}),
    ]
    resources = demo_resources()

    skipped = EffectiveConfig(connection_skipped=True)
    assert applicable_constraints(constraints, skipped) == []
    ctx = compile_model(constraints, resources, skipped)
    assert ctx.candidate_failures == {}
    solver = cp_model.CpSolver()
    assert solver.solve(ctx.model) in FEASIBLE

    restored = EffectiveConfig(
        connection_skipped=False,
        nearest_port_skipped=False,
    )
    assert [c.id for c in applicable_constraints(constraints, restored)] == [
        "R-CONN", "R-BACK", "R-NEAR",
    ]
    ctx = compile_model(constraints, resources, restored)
    assert any(
        "[R-CONN]" in reason
        for reasons in ctx.candidate_failures.values()
        for reason in reasons
    )


def test_direct_only_confirmation_controls_multileg_candidates():
    """provided_plan_only 保留转机；direct_only_no_transfer 才排除。"""
    persons = [make_person("P001", cabin="经济舱", household="HJ-001", city="北京")]
    legs = [
        Resource("L-CA-O", {
            "航班号": "CA1", "方向": "去程", "口岸": "北京",
            "总机位": {"F": 2, "C": 4, "Y": 8},
            "共享航段ID": "P-CA-O", "是否廉航": False,
        }),
        Resource("L-CA-R", {
            "航班号": "CA2", "方向": "回程", "口岸": "北京",
            "总机位": {"F": 2, "C": 4, "Y": 8},
            "共享航段ID": "P-CA-R", "是否廉航": False,
        }),
        Resource("L-MU-O1", {
            "航班号": "MU1", "方向": "去程", "口岸": "北京",
            "总机位": {"F": 2, "C": 4, "Y": 8},
            "共享航段ID": "P-MU-O1", "是否廉航": False,
        }),
        Resource("L-MU-O2", {
            "航班号": "MU2", "方向": "去程", "口岸": "北京",
            "总机位": {"F": 2, "C": 4, "Y": 8},
            "共享航段ID": "P-MU-O2", "是否廉航": False,
        }),
        Resource("L-MU-R", {
            "航班号": "MU3", "方向": "回程", "口岸": "北京",
            "总机位": {"F": 2, "C": 4, "Y": 8},
            "共享航段ID": "P-MU-R", "是否廉航": False,
        }),
    ]
    flights = [
        Resource("IT-CA-O", {
            "leg_ids": ["L-CA-O"], "口岸": "北京", "方向": "去程",
            "是否含廉航": False,
        }),
        Resource("IT-CA-R", {
            "leg_ids": ["L-CA-R"], "口岸": "北京", "方向": "回程",
            "是否含廉航": False,
        }),
        Resource("IT-MU-O", {
            "leg_ids": ["L-MU-O1", "L-MU-O2"], "口岸": "北京", "方向": "去程",
            "是否含廉航": False,
        }),
        Resource("IT-MU-R", {
            "leg_ids": ["L-MU-R"], "口岸": "北京", "方向": "回程",
            "是否含廉航": False,
        }),
    ]
    pairs = [
        Resource("PAIR-CA", {
            "outbound": "IT-CA-O", "return": "IT-CA-R", "口岸": "北京",
        }),
        Resource("PAIR-MU", {
            "outbound": "IT-MU-O", "return": "IT-MU-R", "口岸": "北京",
        }),
    ]
    resources = ResourceSet(
        persons=persons, legs=legs, flights=flights, flight_pairs=pairs,
    )
    constraints = [make_constraint("R-ATTEND", "hard", "must_attend")]

    provided = EffectiveConfig(direct_only_interpretation="provided_plan_only")
    ctx = compile_model(constraints, resources, provided)
    assert not any(
        "直航口径" in reason
        for reasons in ctx.candidate_failures.values()
        for reason in reasons
    )

    no_transfer = EffectiveConfig(
        direct_only_interpretation="direct_only_no_transfer"
    )
    ctx = compile_model(constraints, resources, no_transfer)
    for unit in ctx.units:
        assert any(
            "直航口径" in reason
            for reason in ctx.candidate_failures[(unit.id, "PAIR-MU")]
        )
        assert (unit.id, "PAIR-CA") not in ctx.candidate_failures
    solver, status = solve_max_assigned(ctx)
    assert status in FEASIBLE
    assert all(
        solver.value(ctx.x[ui][ctx.pair_idx["PAIR-CA"]]) == 1
        for ui in range(len(ctx.units))
    )


# ── forbidden_for_subset(廉航限制) ───────────────────────────────────────────


def _lcc_resources(exception=()):
    """同口岸两个航班对:廉航 PAIR-L + 非廉航 PAIR-N。"""
    persons = [make_person("P001", cabin="经济舱", household="HJ-001", city="北京")]
    flights_l, pair_l = make_two_leg_pair("PAIR-L", "9C", seats={"Y": 5},
                                          prices={"Y": 800}, is_lcc=True, airline="9C")
    flights_n, pair_n = make_two_leg_pair("PAIR-N", "CA", seats={"Y": 5},
                                          prices={"Y": 1000})
    flights = flights_l + flights_n
    for flight in flights:
        flight.attrs["口岸"] = "深圳(PEK)"
    resources = make_resources(persons, flights, [pair_l, pair_n])
    constraint = make_constraint(
        "R-LCC", "hard", "forbidden_for_subset",
        params={"exception": {"属地城市_in": list(exception)}})
    return resources, constraint


def test_forbidden_hard_blocks_lcc_when_alternative_exists():
    """口岸存在非廉航替代时,廉航候选被硬阻断并记录原因。"""
    resources, constraint = _lcc_resources()
    ctx = compile_model([constraint], resources)
    reasons = ctx.candidate_failures[("HJ-001", "PAIR-L")]
    assert any("[R-LCC]" in r and "廉航" in r and "替代航班" in r for r in reasons)
    solver, status = solve_max_assigned(ctx)
    assert status in FEASIBLE
    assert solver.value(ctx.x[0][ctx.pair_idx["PAIR-N"]]) == 1


def test_forbidden_hard_allows_lcc_without_alternative():
    """only_if_alternative:口岸没有非廉航替代时,廉航候选不被阻断。"""
    persons = [make_person("P001", cabin="经济舱", household="HJ-001", city="北京")]
    flights, pair = make_two_leg_pair("PAIR-L", "9C", seats={"Y": 5},
                                      prices={"Y": 800}, is_lcc=True, airline="9C")
    resources = make_resources(persons, flights, [pair])
    _, _, status = direct_solve(
        [make_constraint("R-LCC", "hard", "forbidden_for_subset")], resources)
    assert status in FEASIBLE


def test_forbidden_soft_penalizes_instead_of_blocking():
    """soft 廉航规则不阻断候选,而是把惩罚写进便利项。"""
    resources, hard_constraint = _lcc_resources()
    soft_constraint = make_constraint("R-LCC", "soft", "forbidden_for_subset",
                                      params={"weight": 200})
    ctx = compile_model([soft_constraint], resources)
    assert ("HJ-001", "PAIR-L") not in ctx.candidate_failures
    assert len(ctx.convenience_penalties) == 1


# ── avoid_backtracking(倒飞) ─────────────────────────────────────────────────


def test_avoid_backtracking_hard_blocks_and_records_reason():
    """唯一可选联程全部标记倒飞时,候选被硬阻断并记录原因(最多分 0 个单元)。"""
    persons = [make_person("P001", cabin="经济舱", household="HJ-001", city="北京")]
    flights, pair = make_two_leg_pair("PAIR-A", "CA", seats={"Y": 5})
    connections = [make_connection("CONN-0", origin="北京", port="深圳",
                                   backtracking=True)]
    resources = make_resources(persons, flights, [pair], connections)
    ctx = compile_model(
        [make_constraint("R-BT", "hard", "avoid_backtracking")], resources)
    assert max_assigned_units(ctx) == 0
    reasons = ctx.candidate_failures[("HJ-001", "PAIR-A")]
    assert any("[R-BT]" in r and "倒飞" in r for r in reasons)


# ── same_group_same_field(同城同口岸) ────────────────────────────────────────


def _two_port_resources(cap_a=1, cap_b=1):
    """两个同属北京的单元 + 两个不同口岸的航班对(各 Y 机位 cap)。"""
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-001", city="北京"),
        make_person("P002", cabin="经济舱", household="HJ-002", city="北京"),
    ]
    flights_a, pair_a = make_two_leg_pair("PAIR-A", "CA", seats={"Y": cap_a},
                                          port="上海")
    flights_b, pair_b = make_two_leg_pair("PAIR-B", "MU", seats={"Y": cap_b},
                                          port="广州", airline="MU")
    return make_resources(persons, flights_a + flights_b, [pair_a, pair_b])


def test_same_group_same_field_forces_same_port():
    """同城多单元必须选同一口岸:两口岸各只剩 1 个机位时,最多只能分 1 个单元。

    必须配合 capacity 规则,机位上限才进模型(机位约束由 capacity 负责,
    same_group_same_field 只负责同城同口岸)。尽量分配口径下另一个单元
    进入未分配名单,不再整模型不可行。
    """
    constraints = [
        make_constraint("R-FIELD", "hard", "same_group_same_field"),
        make_constraint("R-CAP", "hard", "capacity"),
    ]
    ctx = compile_model(constraints, _two_port_resources(cap_a=1, cap_b=1))
    assert max_assigned_units(ctx) == 1


def test_without_same_group_same_field_split_is_feasible():
    """没有该规则时(仍有 capacity),两个单元分拆到两个口岸是可行的(对照组)。"""
    _, _, status = direct_solve(
        [make_constraint("R-CAP", "hard", "capacity")],
        _two_port_resources(cap_a=1, cap_b=1))
    assert status in FEASIBLE


def test_same_group_same_field_trivial_with_single_port():
    """只有一个口岸时规则平凡满足,不引入额外变量也不报错。"""
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-001", city="北京"),
        make_person("P002", cabin="经济舱", household="HJ-002", city="北京"),
    ]
    flights, pair = make_two_leg_pair("PAIR-A", "CA", seats={"Y": 5})
    resources = make_resources(persons, flights, [pair])
    _, _, status = direct_solve(
        [make_constraint("R-FIELD", "hard", "same_group_same_field")], resources)
    assert status in FEASIBLE


# ── cabin_min(最低舱位) ──────────────────────────────────────────────────────


def test_cabin_min_zeroes_lower_cabin_vars():
    """VIP1 最低 C 舱:其 Y 舱变量在模型中被固定为 0,其他职级不受影响。"""
    ctx, solver, status = direct_solve(
        [make_constraint("R-ELIG", "hard", "cabin_eligibility"),
         make_constraint("R-MIN", "hard", "cabin_min",
                         params={"if": {"职级": ["VIP1"]}, "min_cabin": "C"})],
        demo_resources())
    assert status in FEASIBLE
    for pi in range(len(ctx.flight_pairs)):
        assert solver.value(ctx.cabin_x[("P001", pi, "Y")]) == 0
    # VIP2(李静)不在条件内,Y 舱变量保持自由
    assert ("P002", 0, "Y") in ctx.cabin_x


# ── capacity_ratio(客座率) ───────────────────────────────────────────────────


def _ratio_resources(person_count=5, y_seats=8):
    persons = [make_person(f"P{i:03d}", cabin="经济舱", household=f"HJ-{i:03d}")
               for i in range(1, person_count + 1)]
    flights, pair = make_two_leg_pair("PAIR-A", "CA", seats={"Y": y_seats},
                                      prices={"Y": 1000})
    return make_resources(persons, flights, [pair])


def test_capacity_ratio_floor_limit_infeasible():
    """5 人 vs floor(8 × 0.5) = 4 个可用机位:最多分 4 个单元,余者未分配。"""
    ctx = compile_model(
        [make_constraint("R-RATIO", "hard", "capacity_ratio",
                         params={"max_ratio": 0.5})],
        _ratio_resources(person_count=5, y_seats=8))
    assert max_assigned_units(ctx) == 4


def test_capacity_ratio_floor_limit_feasible():
    """5 人 vs floor(8 × 0.75) = 6 个可用机位:可行(向下取整语义)。"""
    _, _, status = direct_solve(
        [make_constraint("R-RATIO", "hard", "capacity_ratio",
                         params={"max_ratio": 0.75})],
        _ratio_resources(person_count=5, y_seats=8))
    assert status in FEASIBLE


# ── pool_capacity_with_tolerance(机位池) ─────────────────────────────────────


def _pool_resources(person_count=3):
    """同口岸同批次的两个航班对,各 Y 机位 1;person_count 个单人单元。"""
    persons = [make_person(f"P{i:03d}", cabin="经济舱", household=f"HJ-{i:03d}")
               for i in range(1, person_count + 1)]
    flights_a, pair_a = make_two_leg_pair("PAIR-A", "CA", seats={"Y": 1})
    flights_b, pair_b = make_two_leg_pair("PAIR-B", "MU", seats={"Y": 1},
                                          airline="MU")
    return make_resources(persons, flights_a + flights_b, [pair_a, pair_b])


def test_pool_capacity_with_tolerance_allows_overflow():
    """口径修订(2026-12-28)后去程与回程同一池:池总机位 2+2,3 人 used=3+3=6,
    容忍度 2 时 6 <= 4+2 可行(单航班硬机位不参与时)。"""
    _, _, status = direct_solve(
        [make_constraint("R-POOL", "hard", "pool_capacity_with_tolerance",
                         params={"tolerance": 2})],
        _pool_resources(person_count=3))
    assert status in FEASIBLE


def test_pool_capacity_zero_tolerance_infeasible():
    """池总机位 2+2 + 容忍度 0 < 3 人 used 3+3=6:最多分 2 个单元,余者未分配。"""
    ctx = compile_model(
        [make_constraint("R-POOL", "hard", "pool_capacity_with_tolerance",
                         params={"tolerance": 0})],
        _pool_resources(person_count=3))
    assert max_assigned_units(ctx) == 2


# ── y_only_port_fallback(Y-only 口岸) ────────────────────────────────────────


def test_y_only_port_fallback_blocks_other_ports():
    """城市存在 Y-only 口岸时,其他口岸的候选被禁止拆分并记录原因。"""
    persons = [make_person("P001", cabin="经济舱", household="HJ-001", city="北京")]
    flights_y, pair_y = make_two_leg_pair("PAIR-Y", "KN", seats={"Y": 5},
                                          port="烟台", airline="KN")
    flights_f, pair_f = make_two_leg_pair("PAIR-F", "CA", seats={"F": 2, "C": 2, "Y": 5},
                                          port="青岛")
    resources = make_resources(persons, flights_y + flights_f, [pair_y, pair_f])
    ctx = compile_model(
        [make_constraint("R-YONLY", "hard", "y_only_port_fallback")], resources)
    reasons = ctx.candidate_failures[("HJ-001", "PAIR-F")]
    assert any("[R-YONLY]" in r and "Y-only" in r for r in reasons)
    # 尽量分配口径下模型恒可行,须 maximize 已分配后再读变量。
    solver, status = solve_max_assigned(ctx)
    assert status in FEASIBLE
    assert solver.value(ctx.x[0][ctx.pair_idx["PAIR-Y"]]) == 1
