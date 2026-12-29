# -*- coding: utf-8 -*-
"""阶段二物理航段容量/成本合成资源验收(T1-T15)。

不使用客户文件、不执行真实联调;所有资源均为合成“已确认/已补数据”。
"""

import csv

import pytest
from ortools.sat.python import cp_model

from pipeline.compiler import compile_model
from pipeline.csv_writer import (
    build_rule_evidence,
    write_solution_csv,
    write_stats_csv,
)
from pipeline.effective import (
    COST_CONFIRMED_WITHOUT,
    COST_OPTIMIZE,
    COST_UNRESOLVED,
    EffectiveConfig,
    EffectiveConfigError,
    build_effective_leg_view,
    derive_effective_config,
)
from pipeline.preflight import (
    _issue,
    confirm_issue,
    new_confirmation_store,
)
from pipeline.resources import Resource, ResourceSet
from pipeline.solver import Assignment, Solution, solve

from factories import (
    demo_constraints,
    demo_resources,
    direct_solve,
    make_constraint,
    make_person,
    make_resources,
    max_assigned_units,
    solve_max_assigned,
)


def make_leg(
    leg_id,
    flight_no,
    *,
    date="2027-05-24",
    direction="去程",
    port="北京",
    seats=None,
    prices=None,
    tax=0,
    shared=None,
    candidate=None,
    origin="北京",
    destination="巴黎",
    dep="08:00",
    arr="18:00",
    airline="EK",
    lcc=False,
    source_row=1,
):
    attrs = {
        "航班号": flight_no,
        "日期": date,
        "方向": direction,
        "口岸": port,
        "出发": origin,
        "到达": destination,
        "起飞": dep,
        "抵达": arr,
        "航司": airline,
        "航空公司": airline,
        "是否廉航": lcc,
        "总机位": dict(seats if seats is not None else {"F": 0, "C": 0, "Y": 0}),
        "来源工作表": "机票方案",
        "来源行": source_row,
        "共享航段ID": shared or f"PLEG-{flight_no}-{date}-{leg_id}",
        "共享候选键": candidate,
        "物理键": f"key-{leg_id}",
    }
    if prices is not None:
        attrs["团队票价"] = dict(prices)
        attrs["税费"] = tax
    return Resource(leg_id, attrs)


def make_itinerary(
    itinerary_id,
    port,
    direction,
    leg_ids,
    *,
    batch=1,
    date="2027-05-24",
    dep="08:00",
    arr="18:00",
    lcc=False,
    price=None,
    tax=0,
    airline="EK",
):
    attrs = {
        "行程类型": "itinerary",
        "leg_ids": list(leg_ids),
        "口岸": port,
        "方向": direction,
        "日期": date,
        "起飞": dep,
        "抵达": arr,
        "航司集合": [airline],
        "是否含廉航": lcc,
        "批次": batch,
        "方案序号": 1,
    }
    if price is not None:
        attrs["团队票价"] = dict(price)
        attrs["税费"] = tax
    return Resource(itinerary_id, attrs)


def make_new_pair(pair_id, outbound_id, return_id, *, port="北京", index=1):
    return Resource(pair_id, {
        "outbound": outbound_id,
        "return": return_id,
        "口岸": port,
        "方案序号": index,
    })


def make_new_resources(persons, legs, flights, pairs):
    return ResourceSet(
        persons=persons,
        flights=flights,
        flight_pairs=pairs,
        legs=legs,
    )


def _pair_with_shared(
    pair_id,
    shared_leg,
    return_leg,
    *,
    port="北京",
    index=1,
):
    outbound = make_itinerary(
        f"IT-O-{pair_id}", port, "去程", [shared_leg.id]
    )
    returning = make_itinerary(
        f"IT-R-{pair_id}", port, "回程", [return_leg.id]
    )
    return [outbound, returning], make_new_pair(
        pair_id, outbound.id, returning.id, port=port, index=index
    )


def _shared_capacity_case(person_count, cap, pair_count=5):
    shared = make_leg(
        "L-SHARED", "EK191", seats={"F": 0, "C": 0, "Y": cap},
        shared="PLEG-EK191", source_row=4,
    )
    legs = [shared]
    flights = []
    pairs = []
    for index in range(pair_count):
        returning = make_leg(
            f"L-RET-{index}", f"EK{200 + index}", direction="回程",
            seats={"F": 5, "C": 5, "Y": 100}, shared=f"PLEG-RET-{index}",
        )
        legs.append(returning)
        pair_flights, pair = _pair_with_shared(
            f"PAIR-{index}", shared, returning, index=index
        )
        flights.extend(pair_flights)
        pairs.append(pair)
    persons = [
        make_person(f"P{index:03d}", household=f"H{index:03d}")
        for index in range(person_count)
    ]
    return make_new_resources(persons, legs, flights, pairs)


def _status(constraints, resources, config=None):
    ctx = compile_model(constraints, resources, config)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 15
    return solver.solve(ctx.model)


FEASIBLE = (cp_model.OPTIMAL, cp_model.FEASIBLE)


# ── T1: EK191 五 Pair 共享硬容量 ─────────────────────────────────────────────


def test_t1_shared_capacity_across_five_pairs():
    capacity = make_constraint("CAP", "hard", "capacity")
    assert _status([capacity], _shared_capacity_case(5, 5)) in FEASIBLE
    # 尽量分配口径:6 人抢 5 机位 = 最多分 5 个单元,1 人未分配。
    assert max_assigned_units(
        compile_model([capacity], _shared_capacity_case(6, 5))) == 5


# ── T2: 聚合 80% 只在物理总容量上取整 ───────────────────────────────────────


def test_t2_capacity_ratio_floors_once_on_physical_total():
    ratio = make_constraint(
        "RATIO", "hard", "capacity_ratio", params={"max_ratio": 0.8}
    )
    # floor(5*0.8)=4:4 人可行、5 人时最多分 4 个单元(尽量分配口径)。
    assert _status([ratio], _shared_capacity_case(4, 5)) in FEASIBLE
    assert max_assigned_units(
        compile_model([ratio], _shared_capacity_case(5, 5))) == 4


# ── T3: 旧重复等式回归 ──────────────────────────────────────────────────────


def test_t3_duplicate_pair_equalities_do_not_oversell_or_conflict():
    capacity = make_constraint("CAP", "hard", "capacity")
    # 共享机位 1、2 个单人单元:最多分 1 个单元,不会超卖也不冲突。
    assert max_assigned_units(compile_model(
        [capacity], _shared_capacity_case(2, 1, pair_count=2))) == 1
    assert _status(
        [capacity], _shared_capacity_case(3, 3, pair_count=2)
    ) in FEASIBLE


# ── T4: 多人员户籍、舱位、合法 0 与未知 None ────────────────────────────────


def test_t4_counts_actual_people_and_distinguishes_zero_from_unknown():
    persons = [
        make_person("P1", household="H1"),
        make_person("P2", household="H1"),
    ]
    leg = make_leg("L1", "CA1", seats={"F": 0, "C": 0, "Y": 1})
    ret = make_leg("L2", "CA2", direction="回程", seats={"F": 0, "C": 0, "Y": 1})
    outbound = make_itinerary("IT-O", "北京", "去程", ["L1"])
    returning = make_itinerary("IT-R", "北京", "回程", ["L2"])
    pair = make_new_pair("PAIR", "IT-O", "IT-R")
    resources = make_new_resources(persons, [leg, ret], [outbound, returning], [pair])
    # 同户籍 2 人需 2 机位,只有 1:整个单元未分配(最多分 0 个单元)。
    assert max_assigned_units(compile_model(
        [make_constraint("CAP", "hard", "capacity")], resources)) == 0

    zero_leg = make_leg("L1", "CA1", seats={"F": 0, "C": 0, "Y": 0})
    resources_zero = make_new_resources(
        [make_person("P1")], [zero_leg, ret], [outbound, returning], [pair]
    )
    assert max_assigned_units(compile_model(
        [make_constraint("CAP", "hard", "capacity")], resources_zero)) == 0

    unknown_leg = make_leg("L1", "CA1", seats={"F": 0, "C": 0, "Y": None})
    resources_unknown = make_new_resources(
        [make_person("P1")], [unknown_leg, ret], [outbound, returning], [pair]
    )
    with pytest.raises(EffectiveConfigError, match="未知容量"):
        compile_model([], resources_unknown)


# ── T5: 容量公式只启用 total_only ────────────────────────────────────────────


def test_t5_other_capacity_formula_is_blocked():
    resources = _shared_capacity_case(1, 5)
    config = EffectiveConfig(capacity_basis="total_minus_reserved")
    with pytest.raises(EffectiveConfigError, match="容量公式"):
        compile_model([], resources, config)


# ── T6: 池容量按物理席位配额,used 为 Leg 占用次数 ──────────────────────────


def test_t6_pool_quota_dedupes_shared_leg_but_counts_leg_occupancy():
    shared = make_leg(
        "L1", "EK191", seats={"F": 0, "C": 0, "Y": 1}, shared="PLEG-L1"
    )
    second_a = make_leg(
        "L2A", "EK201", seats={"F": 0, "C": 0, "Y": 1}, shared="PLEG-L2A"
    )
    second_b = make_leg(
        "L2B", "EK202", seats={"F": 0, "C": 0, "Y": 1}, shared="PLEG-L2B"
    )
    ret = make_leg(
        "R1", "EK301", direction="回程", seats={"F": 0, "C": 0, "Y": 2}
    )
    ob_a = make_itinerary("IT-OA", "北京", "去程", ["L1", "L2A"], batch=1)
    ob_b = make_itinerary("IT-OB", "北京", "去程", ["L1", "L2B"], batch=1)
    rt = make_itinerary("IT-R", "北京", "回程", ["R1"], batch=1)
    pairs = [
        make_new_pair("PAIR-A", "IT-OA", "IT-R"),
        make_new_pair("PAIR-B", "IT-OB", "IT-R"),
    ]
    persons = [make_person("P1", household="H1"), make_person("P2", household="H2")]
    resources = make_new_resources(
        persons, [shared, second_a, second_b, ret], [ob_a, ob_b, rt], pairs
    )
    pool = make_constraint(
        "POOL", "hard", "pool_capacity_with_tolerance", params={"tolerance": 0}
    )
    # 口径修订(2026-12-28)后回程也进池:配额=3+2=5,2 人 used=4+2=6 超配额,
    # 尽量分配口径下最多分 1 个单元(1 人 used=2+1=3 恰好可行)。
    assert max_assigned_units(compile_model([pool], resources)) == 1
    tolerant = make_constraint(
        "POOL", "hard", "pool_capacity_with_tolerance", params={"tolerance": 1}
    )
    assert _status([tolerant], resources) in FEASIBLE


def test_t6_cross_port_shared_leg_quota_not_duplicated_per_pool():
    shared = make_leg(
        "L1", "EK191", seats={"F": 0, "C": 0, "Y": 1}, shared="PLEG-L1"
    )
    ret = make_leg(
        "R1", "EK301", direction="回程", seats={"F": 0, "C": 0, "Y": 1}
    )
    ob_a = make_itinerary("IT-OA", "北京", "去程", ["L1"], batch=1)
    ob_b = make_itinerary("IT-OB", "上海", "去程", ["L1"], batch=1)
    rt_a = make_itinerary("IT-RA", "北京", "回程", ["R1"], batch=1)
    rt_b = make_itinerary("IT-RB", "上海", "回程", ["R1"], batch=1)
    pairs = [
        make_new_pair("PAIR-A", "IT-OA", "IT-RA", port="北京"),
        make_new_pair("PAIR-B", "IT-OB", "IT-RB", port="上海"),
    ]
    persons = [make_person("P1", household="H1"), make_person("P2", household="H2")]
    resources = make_new_resources(
        persons, [shared, ret], [ob_a, ob_b, rt_a, rt_b], pairs
    )
    pool = make_constraint(
        "POOL", "hard", "pool_capacity_with_tolerance", params={"tolerance": 0}
    )
    # 口径修订(2026-12-28)后回程也进池:北京/上海池配额各 1+1=2,2 人 used 各 2+2=4 超配额;
    # 共享 Leg 配额在每池只计一次、不重复加倍;尽量分配口径下最多分 1 个单元。
    assert max_assigned_units(compile_model([pool], resources)) == 1


# ── T7: AF1025 两种确认 ─────────────────────────────────────────────────────


def _af1025_case():
    leg_a = make_leg(
        "L-AF-2F", "AF1025", seats={"F": 0, "C": 0, "Y": 1},
        shared="PLEG-AF1025-2F", candidate="cand-af", destination="巴黎戴高乐2F",
        source_row=20,
    )
    leg_b = make_leg(
        "L-AF-T6", "AF1025", seats={"F": 0, "C": 0, "Y": 1},
        shared="PLEG-AF1025-T6", candidate="cand-af", destination="巴黎戴高乐T6",
        source_row=44,
    )
    ret = make_leg(
        "R1", "AF2025", direction="回程", seats={"F": 0, "C": 0, "Y": 10}
    )
    ob_a = make_itinerary("IT-OA", "北京", "去程", ["L-AF-2F"])
    ob_b = make_itinerary("IT-OB", "上海", "去程", ["L-AF-T6"])
    rt = make_itinerary("IT-R", "北京", "回程", ["R1"])
    pairs = [
        make_new_pair("PAIR-A", "IT-OA", "IT-R", port="北京"),
        make_new_pair("PAIR-B", "IT-OB", "IT-R", port="上海"),
    ]
    persons = [make_person("P1", household="H1"), make_person("P2", household="H2")]
    resources = make_new_resources(
        persons, [leg_a, leg_b, ret], [ob_a, ob_b, rt], pairs
    )
    return resources


def test_t7_af1025_default_separate_and_confirmed_merged():
    resources = _af1025_case()
    separate = build_effective_leg_view(resources)
    assert len(separate.physical_legs) == 3
    assert _status(
        [make_constraint("CAP", "hard", "capacity")], resources
    ) in FEASIBLE

    config = EffectiveConfig(merge_candidate_keys=("cand-af",))
    merged = build_effective_leg_view(resources, config)
    af_physical = [p for p in merged.physical_legs if p.source_leg_ids == ["L-AF-2F", "L-AF-T6"]]
    assert len(af_physical) == 1
    assert len(af_physical[0].sources) == 2
    # 归并后共享机位 min(1,1)=1,2 个单人单元最多分 1 个(尽量分配口径)。
    assert max_assigned_units(compile_model(
        [make_constraint("CAP", "hard", "capacity")], resources, config)) == 1


# ── T8: 完整行程成本,共享 Leg 容量去重但成本逐旅客计 ───────────────────────


def test_t8_full_itinerary_cost_counts_each_passenger():
    shared = make_leg(
        "L1", "EK191",
        seats={"F": 0, "C": 0, "Y": 10},
        prices={"F": 0, "C": 0, "Y": 100}, tax=10, shared="PLEG-L1",
    )
    ret = make_leg(
        "R1", "EK301", direction="回程",
        seats={"F": 0, "C": 0, "Y": 10},
        prices={"F": 0, "C": 0, "Y": 50}, tax=5, shared="PLEG-R1",
    )
    ob_a = make_itinerary("IT-OA", "北京", "去程", ["L1"])
    ob_b = make_itinerary("IT-OB", "上海", "去程", ["L1"])
    rt_a = make_itinerary("IT-RA", "北京", "回程", ["R1"])
    rt_b = make_itinerary("IT-RB", "上海", "回程", ["R1"])
    pairs = [
        make_new_pair("PAIR-A", "IT-OA", "IT-RA", port="北京"),
        make_new_pair("PAIR-B", "IT-OB", "IT-RB", port="上海"),
    ]
    persons = [make_person("P1", household="H1"), make_person("P2", household="H2")]
    resources = make_new_resources(
        persons, [shared, ret], [ob_a, ob_b, rt_a, rt_b], pairs
    )
    result = solve([], resources, time_limit_sec=15)
    assert isinstance(result, Solution)
    assert result.cost_complete is True
    assert result.cost_score == 2 * (100 + 10 + 50 + 5)


# ── T9: 部分缺价不产生部分成本最优 ──────────────────────────────────────────


def test_t9_missing_price_enters_non_cost_mode():
    priced = make_leg(
        "L1", "EK191", seats={"F": 0, "C": 0, "Y": 10},
        prices={"F": 0, "C": 0, "Y": 100}, tax=0, shared="PLEG-L1",
    )
    unpriced = make_leg(
        "L2", "EK201", seats={"F": 0, "C": 0, "Y": 10}, shared="PLEG-L2"
    )
    ret = make_leg(
        "R1", "EK301", direction="回程", seats={"F": 0, "C": 0, "Y": 10},
        prices={"F": 0, "C": 0, "Y": 50}, tax=0,
    )
    ob_a = make_itinerary("IT-OA", "北京", "去程", ["L1"])
    ob_b = make_itinerary("IT-OB", "上海", "去程", ["L2"])
    rt = make_itinerary("IT-R", "北京", "回程", ["R1"])
    pairs = [
        make_new_pair("PAIR-A", "IT-OA", "IT-R", port="北京"),
        make_new_pair("PAIR-B", "IT-OB", "IT-R", port="上海"),
    ]
    persons = [make_person("P1", household="H1")]
    resources = make_new_resources(
        persons, [priced, unpriced, ret], [ob_a, ob_b, rt], pairs
    )
    result = solve([], resources, time_limit_sec=15)
    assert isinstance(result, Solution)
    assert result.cost_complete is False
    assert result.cost_score is None
    assert result.cost_optimization == "not_run_missing_price"
    assert "缺" in result.cost_reason


# ── T10: 合法 0、缺失价、小数舍入与 CSV/页面一致 ────────────────────────────


def test_t10_zero_price_is_complete_and_decimal_rounding_is_consistent(tmp_path):
    legs = [
        make_leg(
            "L1", "CA1", seats={"F": 0, "C": 0, "Y": 5},
            prices={"F": 0, "C": 0, "Y": 0}, tax=0,
        ),
        make_leg(
            "R1", "CA2", direction="回程", seats={"F": 0, "C": 0, "Y": 5},
            prices={"F": 0, "C": 0, "Y": 0}, tax=0,
        ),
    ]
    ob = make_itinerary("IT-O", "北京", "去程", ["L1"])
    rt = make_itinerary("IT-R", "北京", "回程", ["R1"])
    pair = make_new_pair("PAIR", "IT-O", "IT-R")
    resources = make_new_resources(
        [make_person("P1")], legs, [ob, rt], [pair]
    )
    zero = solve([], resources, time_limit_sec=15)
    assert isinstance(zero, Solution)
    assert zero.cost_complete is True
    assert zero.cost_score == 0

    legs[0].attrs["团队票价"]["Y"] = 10.005
    legs[1].attrs["团队票价"]["Y"] = 10.005
    decimal_result = solve([], resources, time_limit_sec=15)
    assert isinstance(decimal_result, Solution)
    assert decimal_result.cost_score == 20.02

    path = tmp_path / "solution.csv"
    write_solution_csv(decimal_result, resources, path)
    with open(path, newline="", encoding="utf-8-sig") as handle:
        row = next(csv.DictReader(handle))
    assert float(row["总费用"]) == 20.02
    assert row["成本完整"] == "true"


# ── T11: 新格式 solution.csv 完整航段、旧列实际航班、无内部 ID ─────────────


def test_t11_solution_csv_new_format_lists_all_legs_without_internal_ids(tmp_path):
    first = make_leg(
        "L1", "EK191", seats={"F": 0, "C": 0, "Y": 5},
        prices={"F": 0, "C": 0, "Y": 100}, tax=0, source_row=4,
    )
    second = make_leg(
        "L2", "EK302", seats={"F": 0, "C": 0, "Y": 5},
        prices={"F": 0, "C": 0, "Y": 80}, tax=0, source_row=5,
    )
    ret = make_leg(
        "R1", "EK303", direction="回程", seats={"F": 0, "C": 0, "Y": 5},
        prices={"F": 0, "C": 0, "Y": 60}, tax=0,
    )
    ob = make_itinerary("IT-O", "北京", "去程", ["L1", "L2"], arr="20:00")
    rt = make_itinerary("IT-R", "北京", "回程", ["R1"])
    pair = make_new_pair("PAIR", "IT-O", "IT-R")
    resources = make_new_resources(
        [make_person("P1")], [first, second, ret], [ob, rt], [pair]
    )
    result = solve([], resources, time_limit_sec=15)
    assert isinstance(result, Solution)
    path = tmp_path / "solution.csv"
    write_solution_csv(result, resources, path)
    with open(path, newline="", encoding="utf-8-sig") as handle:
        row = next(csv.DictReader(handle))
    assert row["去程航班"] == "EK191"
    assert row["去程航司"] == "EK"
    assert row["去程航段列表"].index("EK191") < row["去程航段列表"].index("EK302")
    assert "IT-" not in row["去程航班"]
    assert row["去程航段列表"].count("|") == 1


# ── T12: 新格式 stats 按物理航班一行 ────────────────────────────────────────


def test_t12_stats_one_row_per_physical_flight_and_cross_pair_usage(tmp_path):
    resources = _shared_capacity_case(5, 10, pair_count=5)
    assignments = [
        Assignment(
            person_id=f"P{index:03d}",
            flight_pair_id=f"PAIR-{index}",
            outbound_flight=f"IT-O-PAIR-{index}",
            return_flight=f"IT-R-PAIR-{index}",
            cabin="Y",
            port="北京",
        )
        for index in range(5)
    ]
    solution = Solution(assignments, 0, 0, "OPTIMAL")
    path = tmp_path / "stats.csv"
    write_stats_csv(solution, resources, path)
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    ek191 = [row for row in rows if row["航班号"] == "EK191"]
    assert len(ek191) == 1
    assert ek191[0]["Y舱总机位"] == "10"
    assert ek191[0]["Y舱已分配"] == "5"
    assert ek191[0]["物理航段ID"] == "PLEG-EK191"
    assert len(rows) == len(resources.legs)


# ── T13: 规则证据按物理 Leg,廉航任一 Leg,时间窗用聚合时刻 ─────────────────


def test_t13_rule_evidence_uses_physical_legs_and_itinerary_window():
    first = make_leg(
        "L1", "EK191", seats={"F": 0, "C": 0, "Y": 5},
        prices={"F": 0, "C": 0, "Y": 100}, lcc=False,
    )
    second = make_leg(
        "L2", "9C302", seats={"F": 0, "C": 0, "Y": 5},
        prices={"F": 0, "C": 0, "Y": 80}, lcc=True, airline="9C",
    )
    ret = make_leg(
        "R1", "EK303", direction="回程", seats={"F": 0, "C": 0, "Y": 5},
        prices={"F": 0, "C": 0, "Y": 60}, lcc=False,
    )
    ob = make_itinerary(
        "IT-O", "北京", "去程", ["L1", "L2"], arr="20:00", lcc=True,
    )
    rt = make_itinerary("IT-R", "北京", "回程", ["R1"])
    pair = make_new_pair("PAIR", "IT-O", "IT-R")
    resources = make_new_resources(
        [make_person("P1")], [first, second, ret], [ob, rt], [pair]
    )
    assignment = Assignment("P1", "PAIR", "IT-O", "IT-R", "Y", "北京")
    solution = Solution([assignment], 0, 240, "OPTIMAL")
    constraints = [
        make_constraint("CAP", "hard", "capacity"),
        make_constraint("LCC", "hard", "forbidden_for_subset"),
        make_constraint(
            "WIN", "soft", "prefer_attr_window",
            params={"direction": "去程", "field": "抵达",
                    "window": ["00:00", "18:00"], "weight": 80},
        ),
    ]
    evidence = build_rule_evidence(
        solution, resources, constraints, "核对后的启用规则"
    )["P1"]
    assert "capacity" in evidence["matched"]
    assert "forbidden_for_subset" in evidence["failed"]
    assert "prefer_attr_window" in evidence["failed"]

    # 舱位检查覆盖全部物理 Leg:第二段无 Y 时候选被阻断。
    second.attrs["总机位"]["Y"] = 0
    ctx = compile_model(
        [make_constraint("ELIG", "hard", "cabin_eligibility")], resources
    )
    assert ("P1", "PAIR") in ctx.candidate_failures


# ── T14: 确认值落实与重传失效 ───────────────────────────────────────────────


def _confirmation_report(file_version="v1"):
    return {
        "version": 1,
        "file_version": file_version,
        "issues": [
            _issue(
                "blocking", "capacity_basis_unconfirmed",
                [{"sheet": "机票方案", "field": "总承运人数"}], 1,
                "容量口径未确认", "确认",
                file_version=file_version, confirmable=True,
                options=["total_only", "total_minus_reserved", "other"],
            ),
            _issue(
                "blocking", "shared_leg_terminal_conflict",
                [{"sheet": "机票方案", "row": 20, "field": "到达城市"}], 2,
                "AF1025 航站楼不同", "确认",
                file_version=file_version, confirmable=True,
                options=["same_physical_flight", "different_physical_flights"],
                evidence={"candidate_key": "cand-af"},
            ),
            _issue(
                "warning", "price_incomplete",
                [{"sheet": "机票方案", "field": "票价"}], 2,
                "缺价", "补价或确认无成本目标",
                file_version=file_version, confirmable=True,
                options=["provide_prices", "solve_without_cost_objective", "other"],
            ),
        ],
    }


def test_t14_confirmation_drives_effective_config_and_stale_confirmation_expires():
    report = _confirmation_report()
    store = new_confirmation_store("v1")
    for issue in report["issues"]:
        value = {
            "capacity_basis_unconfirmed": "total_only",
            "shared_leg_terminal_conflict": "same_physical_flight",
            "price_incomplete": "solve_without_cost_objective",
        }[issue["code"]]
        store = confirm_issue(
            store, report, issue["issue_id"],
            confirmed_by="tester", value=value,
        )
    config = derive_effective_config(report, store)
    assert config.capacity_basis == "total_only"
    assert config.merge_candidate_keys == ("cand-af",)
    assert config.cost_mode == COST_CONFIRMED_WITHOUT

    # 重传后 file_version 改变,旧确认不生效。
    new_report = _confirmation_report("v2")
    stale = derive_effective_config(new_report, store)
    assert stale.capacity_basis is None
    assert stale.merge_candidate_keys == ()
    assert stale.cost_mode == COST_UNRESOLVED

    provide = new_confirmation_store("v1")
    for issue in report["issues"]:
        value = {
            "capacity_basis_unconfirmed": "total_only",
            "shared_leg_terminal_conflict": "different_physical_flights",
            "price_incomplete": "provide_prices",
        }[issue["code"]]
        provide = confirm_issue(
            provide, report, issue["issue_id"],
            confirmed_by="tester", value=value,
        )
    price_config = derive_effective_config(report, provide)
    assert price_config.cost_mode == COST_OPTIMIZE
    assert price_config.require_complete_prices is True


# ── T15: 旧格式回归与直接 ResourceSet 回退 ──────────────────────────────────


def test_t15_legacy_direct_resources_fall_back_to_same_id_physical_view():
    resources = demo_resources()
    view = build_effective_leg_view(resources)
    assert view.legacy is True
    assert [leg.id for leg in view.physical_legs] == [
        "CA1234", "CA4321", "MU5678", "MU8765"
    ]
    result = solve(demo_constraints(), resources, time_limit_sec=15)
    assert isinstance(result, Solution)
    assert result.cost_score == 10320
    assert result.cost_complete is True


def test_t15_legacy_csv_contract_unchanged(tmp_path):
    resources = demo_resources()
    solution = solve(demo_constraints(), resources, time_limit_sec=15)
    assert isinstance(solution, Solution)
    solution_path = tmp_path / "solution.csv"
    stats_path = tmp_path / "stats.csv"
    write_solution_csv(solution, resources, solution_path)
    write_stats_csv(solution, resources, stats_path)

    assert solution_path.read_bytes()[:3] == b"\xef\xbb\xbf"
    with open(solution_path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == [
            "人员ID", "城市群", "属地城市", "户籍号", "性质", "身份", "职级",
            "批次", "口岸", "舱位", "去程航班", "去程航司", "去程起飞",
            "去程抵达", "回程航班", "回程航司", "回程起飞", "回程抵达",
            "去程票价", "去程税费", "回程票价", "回程税费", "总费用",
            "规则来源", "对应规则依据", "规则校验未通过", "未自动判定规则",
            # 尽量分配口径(2026-12-30):列尾追加未分配标记,既有列序不变。
            "求解状态", "未分配原因",
        ]
    with open(stats_path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == [
            "航班号", "航司", "口岸", "方向", "日期", "起飞", "抵达",
            "F舱总机位", "F舱已分配", "F舱剩余", "F舱缺口",
            "C舱总机位", "C舱已分配", "C舱剩余", "C舱缺口",
            "Y舱总机位", "Y舱已分配", "Y舱剩余", "Y舱缺口",
        ]


# ── T16: 转机行程 solution 抵达列=末段到达 ─────────────────────────────────


def _connecting_case():
    """上海 LH 客人转机行程:去程 LH733(23:50→07:30 法兰克福)+LH1168(13:15→15:30 里斯本),
    回程 LH1167(12:35→16:40 法兰克福)+LH732(21:30→15:05 上海)。"""
    legs = [
        make_leg("L1", "LH733", origin="上海", destination="法兰克福",
                 dep="23:50", arr="07:30", airline="LH",
                 seats={"F": 0, "C": 0, "Y": 5}, prices={"Y": 100}),
        make_leg("L2", "LH1168", origin="法兰克福", destination="里斯本",
                 dep="13:15", arr="15:30", airline="LH",
                 seats={"F": 0, "C": 0, "Y": 5}, prices={"Y": 80}),
        make_leg("R1", "LH1167", direction="回程", origin="里斯本",
                 destination="法兰克福", dep="12:35", arr="16:40", airline="LH",
                 seats={"F": 0, "C": 0, "Y": 5}, prices={"Y": 60}),
        make_leg("R2", "LH732", direction="回程", origin="法兰克福",
                 destination="上海", dep="21:30", arr="15:05", airline="LH",
                 seats={"F": 0, "C": 0, "Y": 5}, prices={"Y": 60}),
    ]
    ob = make_itinerary("IT-O", "上海", "去程", ["L1", "L2"],
                        dep="23:50", arr="15:30", airline="LH")
    rt = make_itinerary("IT-R", "上海", "回程", ["R1", "R2"],
                        dep="12:35", arr="15:05", airline="LH")
    pair = make_new_pair("PAIR", "IT-O", "IT-R", port="上海")
    resources = make_new_resources(
        [make_person("P1", city="上海")], legs, [ob, rt], [pair]
    )
    return resources


def test_t16_solution_csv_arrival_is_last_leg_arrival(tmp_path):
    """转机行程:去程抵达=去程末段到达,回程抵达=回程末段到达;起飞仍取首段。"""
    resources = _connecting_case()
    result = solve([], resources, time_limit_sec=15)
    assert isinstance(result, Solution)
    path = tmp_path / "solution.csv"
    write_solution_csv(result, resources, path)
    with open(path, newline="", encoding="utf-8-sig") as handle:
        row = next(csv.DictReader(handle))
    assert row["去程航班"] == "LH733"
    assert row["去程起飞"] == "23:50"
    assert row["去程抵达"] == "15:30"  # 末段 LH1168 到达里斯本,而非中转 07:30
    assert row["回程航班"] == "LH1167"
    assert row["回程起飞"] == "12:35"
    assert row["回程抵达"] == "15:05"  # 末段 LH732 到达上海,而非中转 16:40


def test_t17_solution_csv_direct_flight_arrival_unchanged(tmp_path):
    """直飞行程首段即末段:去程/回程抵达与原行为一致。"""
    ob_leg = make_leg("L1", "EK303", dep="08:00", arr="18:00",
                      seats={"F": 0, "C": 0, "Y": 5}, prices={"Y": 100})
    rt_leg = make_leg("R1", "EK304", direction="回程", dep="09:00", arr="19:00",
                      seats={"F": 0, "C": 0, "Y": 5}, prices={"Y": 100})
    ob = make_itinerary("IT-O", "北京", "去程", ["L1"], dep="08:00", arr="18:00")
    rt = make_itinerary("IT-R", "北京", "回程", ["R1"], dep="09:00", arr="19:00")
    pair = make_new_pair("PAIR", "IT-O", "IT-R")
    resources = make_new_resources(
        [make_person("P1")], [ob_leg, rt_leg], [ob, rt], [pair]
    )
    result = solve([], resources, time_limit_sec=15)
    assert isinstance(result, Solution)
    path = tmp_path / "solution.csv"
    write_solution_csv(result, resources, path)
    with open(path, newline="", encoding="utf-8-sig") as handle:
        row = next(csv.DictReader(handle))
    assert row["去程起飞"] == "08:00"
    assert row["去程抵达"] == "18:00"
    assert row["回程起飞"] == "09:00"
    assert row["回程抵达"] == "19:00"


# ── T18: stats 使用口岸列给出共享段实际载客来源 ────────────────────────────


def test_t18_stats_used_ports_column_lists_assignment_ports(tmp_path):
    """共享物理航段 EK191(挂北京口岸)被广州/杭州/深圳行程载客:
    使用口岸列列出全部来源口岸;口岸列保持原值;未分配行使用口岸为空。"""
    shared = make_leg("L-SHARED", "EK191", port="北京", seats={"F": 0, "C": 0, "Y": 30},
                      shared="PLEG-EK191", source_row=4)
    unused = make_leg("L-UNUSED", "EK999", port="北京", seats={"F": 0, "C": 0, "Y": 30},
                      shared="PLEG-EK999", source_row=99)
    legs = [shared, unused]
    flights = []
    pairs = []
    ports = ["广州", "杭州", "深圳"]
    for index, port in enumerate(ports):
        returning = make_leg(
            f"L-RET-{index}", f"EK{200 + index}", direction="回程", port=port,
            seats={"F": 0, "C": 0, "Y": 30}, shared=f"PLEG-RET-{index}",
        )
        legs.append(returning)
        pair_flights, pair = _pair_with_shared(
            f"PAIR-{index}", shared, returning, port=port, index=index
        )
        flights.extend(pair_flights)
        pairs.append(pair)
    resources = make_new_resources(
        [make_person(f"P{index:03d}") for index in range(len(ports))],
        legs, flights, pairs,
    )
    assignments = [
        Assignment(
            person_id=f"P{index:03d}",
            flight_pair_id=f"PAIR-{index}",
            outbound_flight=f"IT-O-PAIR-{index}",
            return_flight=f"IT-R-PAIR-{index}",
            cabin="Y",
            port=ports[index],
        )
        for index in range(len(ports))
    ]
    solution = Solution(assignments, 0, 0, "OPTIMAL")
    path = tmp_path / "stats.csv"
    write_stats_csv(solution, resources, path)
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    ek191 = next(row for row in rows if row["航班号"] == "EK191")
    assert ek191["口岸"] == "北京"
    assert ek191["使用口岸"] == "广州/杭州/深圳"
    assert int(ek191["Y舱已分配"]) == 3
    unused_row = next(row for row in rows if row["航班号"] == "EK999")
    assert unused_row["口岸"] == "北京"
    assert unused_row["使用口岸"] == ""
    direct_row = next(row for row in rows if row["航班号"] == "EK200")
    assert direct_row["使用口岸"] == "广州"