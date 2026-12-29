# -*- coding: utf-8 -*-
"""1224 客户口径:条件执行、容量公式、批次、组合舱位与完整门禁。"""

import math
from pathlib import Path

import pytest
from ortools.sat.python import cp_model

from pipeline.compiler import compile_model
from pipeline.constraints import ConstraintIR, load_constraints, save_constraints
from pipeline.effective import (
    CAPACITY_RESERVED_PLUS_EXTRA,
    COST_CONFIRMED_WITHOUT,
    EffectiveConfig,
    EffectiveConfigError,
    build_effective_leg_view,
    derive_effective_config,
)
from pipeline.execution import (
    apply_flight_execution_config,
    apply_person_execution_config,
    derive_execution_config,
)
from pipeline.itinerary import parse_itinerary_workbook
from pipeline.person_semantics import person_attrs_from_row
from pipeline.preflight import (
    assert_gate_open,
    build_preflight_report,
    confirm_issue,
    new_confirmation_store,
)
from pipeline.q1_scope import build_q1_constraints
from pipeline.resources import (
    Resource,
    ResourceSet,
    allowed_cabins,
    build_units,
    filter_active_persons,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "itinerary-plan-1224.xlsx"


def _person(pid="XS0001", **overrides):
    attrs = {
        "人员ID": pid,
        "姓名": pid,
        "出席意向": "出席",
        "国际交通": "公司安排",
        "规定抵达日": "2026-05-24",
        "规定离开日": "2026-05-29",
        "户籍号": None,
        "身份": None,
        "性质": "户籍人",
        "职级": "总监",
        "职级分类": "总监",
        "可乘坐舱位": "商务舱降至经济舱",
        "属地城市": "北京",
        "城市群": "北京群",
        "批次": 1,
    }
    attrs.update(overrides)
    return {"id": pid, "attrs": attrs}


def _leg(leg_id, flight_no, *, shared, seats, row=1, airline="EK", direction="去程"):
    return Resource(leg_id, {
        "航班号": flight_no,
        "日期": "2026-05-24",
        "方向": direction,
        "口岸": "北京",
        "出发": "北京",
        "到达": "里斯本",
        "起飞": "08:00",
        "抵达": "18:00",
        "航司": airline,
        "是否廉航": False,
        "总机位": dict(seats),
        "共享航段ID": shared,
        "来源工作表": "机票方案",
        "来源行": row,
    })


def _itinerary(iid, direction, leg_ids, *, batch=1, port="北京", airline="EK"):
    return Resource(iid, {
        "行程类型": "itinerary",
        "leg_ids": list(leg_ids),
        "口岸": port,
        "方向": direction,
        "日期": "2026-05-24",
        "起飞": "08:00",
        "抵达": "18:00",
        "航司集合": [airline],
        "是否含廉航": False,
        "批次": batch,
    })


def _pair(pid, outbound, returning, *, port="北京", reserved=None, extra=None):
    return Resource(pid, {
        "outbound": outbound,
        "return": returning,
        "口岸": port,
        "批次": 1,
        "已预订团位": reserved or {"F": None, "C": None, "Y": None},
        "计划追加机位": extra or {"F": None, "C": None, "Y": None},
    })


def _resources(persons, legs, flights, pairs):
    return ResourceSet(
        persons=persons,
        legs=legs,
        flights=flights,
        flight_pairs=pairs,
    )


# ── 真实解析路径的人员字段恢复与技术分组 ────────────────────────────────────


def test_person_row_recovers_real_household_and_combined_cabin():
    attrs, conflicts = person_attrs_from_row({
        "出席人姓名": "XS0001",
        "城市": "北京",
        "出席意向": "出席",
        "国际交通安排": "公司安排",
        "国际舱位选择": "头等舱降至商务舱",
        "分组ID": "HJ-9",
    })
    assert conflicts == []
    assert attrs["户籍号"] == "HJ-9"
    assert attrs["户籍来源列"] == "分组ID"
    assert attrs["允许舱位集合"] == ["F", "C"]


def test_missing_household_gets_unique_technical_units_not_one_none_group():
    persons = [
        Resource("XS0001", {"户籍号": None}),
        Resource("XS0002", {"户籍号": None}),
        Resource("XS0003", {"户籍号": ""}),
    ]
    units = build_units(persons)
    assert [unit.id for unit in units] == ["TECH-XS0001", "TECH-XS0002", "TECH-XS0003"]


def test_combined_cabin_set_wins_over_external_mapping():
    person = Resource("P1", {"可乘坐舱位": "头等舱降至商务舱"})
    assert allowed_cabins(person, {"头等舱降至商务舱": ["Y"], "头等舱": ["Y"]}) == ["F", "C"]
    assert allowed_cabins(person, {"头等舱": ["F", "C", "Y"]}) == ["F", "C"]


def test_identity_default_lands_on_effective_person_attrs():
    persons = [_person("XS0001"), _person("XS0002")]
    config = derive_execution_config(persons, rules_text="批次")
    assert config.identity_mode == "default_abo"
    counts = apply_person_execution_config(persons, config)
    assert counts["identity_defaulted"] == 2
    assert {p["attrs"]["身份"] for p in persons} == {"ABO"}
    assert all(p["attrs"]["身份来源"] for p in persons)


# ── 条件执行:无数据跳过、有数据恢复 ────────────────────────────────────────


def test_conditional_config_derives_skip_and_restore_from_data():
    persons = [_person()]
    skipped = derive_execution_config(
        persons,
        rules_text="国内联程 最近 店铺 廉航 批次",
        connection_count=0,
        has_store_city=False,
        airline_lcc_known=False,
        has_flight_batch=False,
    )
    assert skipped.household_mode == "skip_missing_data"
    assert skipped.connection_mode == "skip_missing_data"
    assert skipped.nearest_port_mode == "skip_missing_data"
    assert skipped.lcc_mode == "default_non_lcc"
    assert skipped.batch_mode == "default"

    restored = derive_execution_config(
        [_person(户籍号="HJ-1")],
        rules_text="国内联程 最近 店铺 廉航 批次",
        connection_count=2,
        has_store_city=True,
        airline_lcc_known=True,
        has_flight_batch=True,
    )
    assert restored.household_mode == "execute"
    assert restored.connection_mode == "execute"
    assert restored.nearest_port_mode == "execute"
    assert restored.lcc_mode == "execute"
    assert restored.batch_mode == "actual"


def test_preflight_conditional_skip_and_restore_paths():
    parsed = parse_itinerary_workbook(FIXTURE)
    persons = [
        _person("XS0001"),
        _person("XS0002", 可乘坐舱位="头等舱降至商务舱", 属地城市="成都"),
    ]
    config = derive_execution_config(
        persons,
        rules_text="国内联程 最近 店铺 廉航 批次",
        connection_count=0,
        has_store_city=False,
        airline_lcc_known=False,
        has_flight_batch=False,
    )
    apply_person_execution_config(persons, config)
    apply_flight_execution_config(parsed, [], config)
    report = build_preflight_report(
        parsed,
        persons,
        file_version="v1",
        rules_text="国内联程 最近 店铺 廉航 批次 去程 回程 避免",
        execution_config=config,
    )
    codes = {issue["code"] for issue in report["issues"]}
    assert "person_household_mapping_missing" not in codes
    assert "domestic_connection_missing" not in codes
    assert "lcc_status_unknown" not in codes
    assert "flight_batch_missing" not in codes
    assert "person_rank_mapping_missing" not in codes
    assert {
        "person_household_skipped",
        "person_identity_defaulted",
        "person_rank_rule_values_applied",
        "domestic_connection_skipped",
        "lcc_defaulted_non_lcc",
        "flight_batch_defaulted",
        "nearest_port_skipped",
    } <= codes

    # 有户籍/联程/廉航/批次数据时恢复执行,跳过状态消失。
    restored_persons = [
        _person("XS0001", 户籍号="HJ-1", 身份="ABO"),
        _person("XS0002", 户籍号="HJ-1", 身份="员工", 职级="FC"),
    ]
    restored = derive_execution_config(
        restored_persons,
        rules_text="国内联程 最近 店铺 廉航 批次",
        connection_count=1,
        has_store_city=True,
        airline_lcc_known=True,
        has_flight_batch=True,
    )
    restored_report = build_preflight_report(
        parsed,
        restored_persons,
        file_version="v2",
        rules_text="国内联程 最近 店铺 廉航 批次 去程 回程 避免",
        execution_config=restored,
    )
    restored_codes = {issue["code"] for issue in restored_report["issues"]}
    assert "person_household_skipped" not in restored_codes
    assert "domestic_connection_skipped" not in restored_codes
    assert "lcc_defaulted_non_lcc" not in restored_codes
    assert "flight_batch_defaulted" not in restored_codes


def test_date_gate_uses_itinerary_boundaries_and_keeps_real_violation():
    parsed = parse_itinerary_workbook(FIXTURE)
    # 中间服务日 5/23、5/30 在窗外,但去程最终抵达 5/24、回程始发 5/29 在窗内。
    persons = [_person("XS0001", 规定抵达日="2026-05-24", 规定离开日="2026-05-29")]
    report = build_preflight_report(
        parsed, persons, file_version="v1", rules_text=""
    )
    assert "flight_date_outside_person_window" not in {
        issue["code"] for issue in report["issues"]
    }

    # 真正越界:回程目的地始发晚于人员窗口。
    for itinerary in parsed.itineraries:
        if itinerary.direction == "回程":
            itinerary.first_departure = itinerary.first_departure.replace(day=30)
    violated = build_preflight_report(
        parsed, persons, file_version="v1", rules_text=""
    )
    issue = next(
        item for item in violated["issues"]
        if item["code"] == "flight_date_outside_person_window"
    )
    assert issue["evidence"]["out_of_window"]["return_origin_departure"]
    assert issue["evidence"]["flight_dates"] == ["2026-05-23", "2026-05-30"]


# ── 容量公式、共享非加总、冲突、80% 与池范围 ────────────────────────────────


def _shared_capacity_resources(total_a=100, total_b=100, reserved=20, extra=10):
    leg_a = _leg("L-A", "EK191", shared="PLEG-EK191", seats={"F": 0, "C": total_a, "Y": 0}, row=4)
    leg_b = _leg("L-B", "EK191", shared="PLEG-EK191", seats={"F": 0, "C": total_b, "Y": 0}, row=24)
    ret = _leg("R-1", "EK192", shared="PLEG-EK192", seats={"F": 0, "C": 0, "Y": 50}, direction="回程")
    ob_a = _itinerary("IT-A", "去程", ["L-A"])
    ob_b = _itinerary("IT-B", "去程", ["L-B"])
    rt = _itinerary("IT-R", "回程", ["R-1"])
    pair_a = _pair(
        "PAIR-A", "IT-A", "IT-R",
        reserved={"F": None, "C": reserved, "Y": None},
        extra={"F": None, "C": None, "Y": None},
    )
    pair_b = _pair(
        "PAIR-B", "IT-B", "IT-R",
        reserved={"F": None, "C": None, "Y": None},
        extra={"F": None, "C": extra, "Y": None},
    )
    persons = [Resource("P1", {
        "出席意向": "出席", "国际交通": "公司安排", "户籍号": "H1",
        "可乘坐舱位": "商务舱", "身份": "ABO", "职级": "总监",
        "属地城市": "北京", "城市群": "北京群", "批次": 1,
    })]
    return _resources(persons, [leg_a, leg_b, ret], [ob_a, ob_b, rt], [pair_a, pair_b])


def test_available_capacity_is_conservative_non_additive_and_floors_80_percent():
    resources = _shared_capacity_resources()
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    view = build_effective_leg_view(resources, config)
    physical = next(p for p in view.physical_legs if p.attrs.get("航班号") == "EK191")
    # 新口径(2026-12-29):raw A = 已预订20 + 追加空0 = 20,raw B = 已预订空0 + 追加10 = 10,
    # 共享航段按 Pair 保守非加总取 min = 10;总承运 100 不参与计算。
    assert physical.total_capacities["C"] == 100
    assert physical.capacities["C"] == 10
    evidence = physical.capacity_evidence["C"]
    assert [entry["available_raw"] for entry in evidence["pairs"]] == [20, 10]
    assert all(entry["reserved_blank"] or entry["extra_blank"] for entry in evidence["pairs"])

    ratio = compile_model([], resources, config)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 5
    assert solver.solve(ratio.model) in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    # floor(10*0.8)=8;容量公式本身不构造 80% 约束,由 capacity_ratio 约束执行。
    assert math.floor(physical.capacities["C"] * 0.8) == 8


def test_conflicting_physical_total_is_not_silently_minimized():
    resources = _shared_capacity_resources(total_a=100, total_b=90)
    view = build_effective_leg_view(
        resources, EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    )
    physical = next(p for p in view.physical_legs if p.attrs.get("航班号") == "EK191")
    # 诊断视图可给出非空最小值,但冲突必须显式暴露。
    assert physical.total_capacities["C"] == 90
    assert view.capacity_conflicts
    with pytest.raises(EffectiveConfigError, match="总承运人数冲突"):
        compile_model([], resources, EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA))


def test_pool_tolerance_only_for_multi_airline_in_customer_formula():
    # 两个去程物理 Leg 同口岸同批次,每人同时占用两个 Leg。
    # 新口径(2026-12-29)下容量=已预订+追加:两个 Pair 各出 1 个 C 机位,
    # 共享 min 后每段 available=1,池容量 2,2 人占 2 段 used=4 超池。
    resources = _shared_capacity_resources(total_a=1, total_b=1, reserved=1, extra=1)
    resources.legs[0].attrs["共享航段ID"] = "PLEG-EK191-A"
    resources.legs[1].attrs["共享航段ID"] = "PLEG-EK191-B"
    resources.flights[0].attrs["leg_ids"] = ["L-A", "L-B"]
    resources.flights[1].attrs["leg_ids"] = ["L-A", "L-B"]
    # 口径修订(2026-12-28)后回程也进池:回程 Pair 舱位空白不可用,
    # 保持"单航司无弹性"的隔离断言。
    resources.legs[2].attrs["总机位"] = {"F": 0, "C": 0, "Y": 0}
    resources.persons = [
        Resource("P1", {
            "出席意向": "出席", "国际交通": "公司安排", "户籍号": "H1",
            "可乘坐舱位": "商务舱", "身份": "ABO", "职级": "总监",
            "属地城市": "北京", "城市群": "北京群", "批次": 1,
        }),
        Resource("P2", {
            "出席意向": "出席", "国际交通": "公司安排", "户籍号": "H2",
            "可乘坐舱位": "商务舱", "身份": "ABO", "职级": "总监",
            "属地城市": "北京", "城市群": "北京群", "批次": 1,
        }),
    ]
    pool = [
        ConstraintIR(
            id="POOL", kind="hard", type="pool_capacity_with_tolerance",
            params={"pool_by": ["口岸", "批次"], "tolerance": 10},
            description="池", source="测试",
        )
    ]
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA, batch_default=1)
    ctx = compile_model(pool, resources, config)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 5
    # 单航司池不加 10:used=2人×2段=4 > 池容量 available 1+1=2(回程空白不可用)。
    assert solver.solve(ctx.model) == cp_model.INFEASIBLE

    # 第二个航司出现后,多航司池 +10 才可用。
    resources.legs[1].attrs["航司"] = "AF"
    resources.flights[1].attrs["航司集合"] = ["AF"]
    ctx2 = compile_model(pool, resources, config)
    solver2 = cp_model.CpSolver()
    solver2.parameters.max_time_in_seconds = 5
    assert solver2.solve(ctx2.model) in (cp_model.OPTIMAL, cp_model.FEASIBLE)

    # 80% 硬上限优先:available=1 时 floor(0.8)=0,即使多航司池也不能突破。
    ratio = ConstraintIR(
        id="RATIO", kind="hard", type="capacity_ratio",
        params={"max_ratio": 0.8}, description="80%", source="测试",
    )
    ctx3 = compile_model(pool + [ratio], resources, config)
    solver3 = cp_model.CpSolver()
    solver3.parameters.max_time_in_seconds = 5
    assert solver3.solve(ctx3.model) == cp_model.INFEASIBLE


def test_pool_includes_outbound_and_return_legs():
    """口径修订(2026-12-28):+10 弹性去程与回程同一池,参考老做法。

    新容量口径(2026-12-29)下 Pair 已预订 C=1,去回两段 available 各 1:
    - 修订后去回同池:used=2+2=4 > cap=1+1=2,单航司池必须不可行;
    - 第二家航司出现后多航司池 +10,恢复可行。
    """
    leg_out = _leg("L-O", "EK1", shared="PLEG-O", seats={"F": 0, "C": 2, "Y": 0})
    leg_ret = _leg("L-R", "EK2", shared="PLEG-R", seats={"F": 0, "C": 1, "Y": 0},
                   direction="回程")
    ob = _itinerary("IT-O", "去程", ["L-O"])
    rt = _itinerary("IT-R", "回程", ["L-R"])
    pair = _pair("PAIR1", "IT-O", "IT-R", reserved={"F": None, "C": 1, "Y": None})
    persons = [
        Resource("P1", {
            "出席意向": "出席", "国际交通": "公司安排", "户籍号": "H1",
            "可乘坐舱位": "商务舱", "身份": "ABO", "职级": "总监",
            "属地城市": "北京", "城市群": "北京群", "批次": 1,
        }),
        Resource("P2", {
            "出席意向": "出席", "国际交通": "公司安排", "户籍号": "H2",
            "可乘坐舱位": "商务舱", "身份": "ABO", "职级": "总监",
            "属地城市": "北京", "城市群": "北京群", "批次": 1,
        }),
    ]
    resources = _resources(persons, [leg_out, leg_ret], [ob, rt], [pair])
    pool = [
        ConstraintIR(
            id="POOL", kind="hard", type="pool_capacity_with_tolerance",
            params={"pool_by": ["口岸", "批次"], "tolerance": 10},
            description="池", source="测试",
        )
    ]
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA, batch_default=1)
    ctx = compile_model(pool, resources, config)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 5
    # 单航司池无弹性:去程2+回程2=4 > 容量1+1=2。
    assert solver.solve(ctx.model) == cp_model.INFEASIBLE

    # 回程 Leg 换成第二家航司:多航司池 +10 生效。
    resources.legs[1].attrs["航司"] = "AF"
    resources.flights[1].attrs["航司集合"] = ["AF"]
    ctx2 = compile_model(pool, resources, config)
    solver2 = cp_model.CpSolver()
    solver2.parameters.max_time_in_seconds = 5
    assert solver2.solve(ctx2.model) in (cp_model.OPTIMAL, cp_model.FEASIBLE)


# ── 批次硬匹配 ─────────────────────────────────────────────────────────────


def test_person_flight_batch_hard_match():
    leg = _leg("L1", "EK1", shared="P1", seats={"F": 0, "C": 0, "Y": 5})
    ret = _leg("R1", "EK2", shared="P2", seats={"F": 0, "C": 0, "Y": 5}, direction="回程")
    ob = _itinerary("IT-O", "去程", ["L1"], batch=2)
    rt = _itinerary("IT-R", "回程", ["R1"], batch=2)
    pair = _pair("PAIR", "IT-O", "IT-R")
    person = Resource("P1", {
        "出席意向": "出席", "国际交通": "公司安排", "户籍号": "H1",
        "可乘坐舱位": "经济舱", "身份": "ABO", "职级": "总监",
        "属地城市": "北京", "城市群": "北京群", "批次": 1,
    })
    resources = _resources([person], [leg, ret], [ob, rt], [pair])
    config = EffectiveConfig(batch_rule_enabled=True, batch_default=1)
    ctx = compile_model([], resources, config)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 5
    assert solver.solve(ctx.model) == cp_model.INFEASIBLE

    ob.attrs["批次"] = 1
    rt.attrs["批次"] = 1
    leg.attrs["批次"] = 1
    ret.attrs["批次"] = 1
    ctx2 = compile_model([], resources, config)
    solver2 = cp_model.CpSolver()
    solver2.parameters.max_time_in_seconds = 5
    assert solver2.solve(ctx2.model) in (cp_model.OPTIMAL, cp_model.FEASIBLE)


# ── AF1025 确认归并、来源证据、完整门禁与 Q1 范围 ───────────────────────────


def test_af1025_merge_keeps_sources_and_shared_capacity():
    leg_a = _leg("L-2F", "AF1025", shared="PLEG-AF-2F", seats={"F": 0, "C": 14, "Y": 130}, row=20)
    leg_a.attrs["共享候选键"] = "cand-af"
    leg_a.attrs["到达航站楼"] = "2F"
    leg_b = _leg("L-T6", "AF1025", shared="PLEG-AF-T6", seats={"F": 0, "C": 14, "Y": 130}, row=44)
    leg_b.attrs["共享候选键"] = "cand-af"
    leg_b.attrs["到达航站楼"] = "T6"
    ret = _leg("R1", "AF2", shared="P-R", seats={"F": 0, "C": 0, "Y": 10}, direction="回程")
    ob_a = _itinerary("IT-A", "去程", ["L-2F"])
    ob_b = _itinerary("IT-B", "去程", ["L-T6"])
    rt = _itinerary("IT-R", "回程", ["R1"])
    pair_a = _pair("PAIR-A", "IT-A", "IT-R", reserved={"F": None, "C": 0, "Y": None},
                   extra={"F": None, "C": 12, "Y": None})
    pair_b = _pair("PAIR-B", "IT-B", "IT-R", reserved={"F": None, "C": 0, "Y": None},
                   extra={"F": None, "C": 15, "Y": None})
    resources = _resources([], [leg_a, leg_b, ret], [ob_a, ob_b, rt], [pair_a, pair_b])
    view = build_effective_leg_view(
        resources,
        EffectiveConfig(
            capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA,
            merge_candidate_keys=("cand-af",),
        ),
    )
    merged = [p for p in view.physical_legs if p.source_leg_ids == ["L-2F", "L-T6"]]
    assert len(merged) == 1
    physical = merged[0]
    assert [s["到达航站楼"] for s in physical.sources] == ["2F", "T6"]
    # 新口径(2026-12-29):可用=已预订0+追加,不再加总承运 14。
    assert physical.capacities["C"] == min(0 + 12, 0 + 15) == 12
    assert physical.id in view.pair_legs["PAIR-A"]
    assert physical.id in view.pair_legs["PAIR-B"]


def test_full_gate_requires_all_transfer_confirmations_and_q1_scope():
    parsed = parse_itinerary_workbook(FIXTURE)
    persons = [
        _person("XS0001"),
        _person("XS0002", 属地城市="成都", 可乘坐舱位="头等舱降至商务舱"),
    ]
    rules_text = """舱等匹配:按职级要求分配舱等,FC、FCA 至少商务舱。
出行便利:优先匹配离店铺城市最近的口岸。
航司选择:仅限公司航班(直航),仅可使用贵司提供的航班计划。
机位弹性:同一口岸同批次多航司时,接受 -10 个位缺口。
必须考虑国内联程航班衔接。
尽量不使用廉航。
国际航班,去程尽量避免早于12点、晚于18点后抵达;回程尽量避免早于10点前、晚于14点后出发。
"""
    config = derive_execution_config(
        persons, rules_text=rules_text,
        connection_count=0, has_store_city=False,
        airline_lcc_known=False, has_flight_batch=False,
    )
    apply_person_execution_config(persons, config)
    apply_flight_execution_config(parsed, [], config)
    report = build_preflight_report(
        parsed, persons, file_version="v1",
        rules_text=rules_text, execution_config=config,
    )
    values = {
        "direct_only_conflict": "provided_plan_only",
        "capacity_flex_scope_unconfirmed": "multi_airline_only",
        "capacity_basis_unconfirmed": config.capacity_formula,
        "time_window_basis_unconfirmed": config.time_window_basis,
        "price_incomplete": "solve_without_cost_objective",
        "transfer_time_mismatch": "use_annotated_transfer_time",
        "shared_leg_terminal_conflict": "same_physical_flight",
    }
    store = new_confirmation_store("v1")
    transfer_issues = [
        issue for issue in report["issues"]
        if issue["code"] == "transfer_time_mismatch"
    ]
    assert len(transfer_issues) == 4  # 深圳 1 的两条随隐藏行排除
    # 缺一条转机时间确认,完整门禁仍须关闭。
    for issue in report["issues"]:
        code = issue["code"]
        if code not in values or code == "transfer_time_mismatch":
            continue
        store = confirm_issue(
            store, report, issue["issue_id"],
            confirmed_by="tester", value=values[code],
        )
    for issue in transfer_issues[:3]:
        store = confirm_issue(
            store, report, issue["issue_id"],
            confirmed_by="tester", value=values["transfer_time_mismatch"],
        )
    from pipeline.preflight import evaluate_preflight, PreflightBlockedError
    assert evaluate_preflight(report, store)["gate_can_pass"] is False
    with pytest.raises(PreflightBlockedError):
        assert_gate_open(report, store)

    store = confirm_issue(
        store, report, transfer_issues[3]["issue_id"],
        confirmed_by="tester", value=values["transfer_time_mismatch"],
    )
    assert assert_gate_open(report, store)["gate_can_pass"] is True

    constraints = build_q1_constraints(rules_text, config)
    types = {constraint.type.value for constraint in constraints}
    assert "same_group_same_assignment" not in types  # 无户籍数据,显式跳过
    assert "connection_required" not in types
    assert "nearest_port" not in types
    assert "forbidden_for_subset" not in types
    assert "cabin_min" in types
    cabin_min = next(c for c in constraints if c.type.value == "cabin_min")
    assert cabin_min.params["if"]["职级"] == ["FC", "FCA"]
    assert cabin_min.params["min_cabin"] == "C"
    # 组合舱位在带 mapping 的实际约束下仍优先。
    eligibility = next(c for c in constraints if c.type.value == "cabin_eligibility")
    person = Resource("P1", {"可乘坐舱位": "头等舱降至商务舱"})
    assert allowed_cabins(person, eligibility.params["mapping"]) == ["F", "C"]
    assert "问题2" not in "".join(c.description for c in constraints)
    assert "问题3" not in "".join(c.description for c in constraints)

    # 安全默认值与确认映射必须进入有效配置，而非只留在页面记录。
    direct_issue = next(
        issue for issue in report["issues"]
        if issue["code"] == "direct_only_conflict"
    )
    price_issue = next(
        issue for issue in report["issues"]
        if issue["code"] == "price_incomplete"
    )
    assert direct_issue["options"][0] == "provided_plan_only"
    assert price_issue["options"][0] == "solve_without_cost_objective"

    effective = derive_effective_config(report, store)
    assert effective.direct_only_interpretation == "provided_plan_only"
    assert effective.cost_mode == COST_CONFIRMED_WITHOUT
    assert effective.require_complete_prices is False

    no_transfer = new_confirmation_store("v1")
    no_transfer = confirm_issue(
        no_transfer, report, direct_issue["issue_id"],
        confirmed_by="tester", value="direct_only_no_transfer",
    )
    direct_config = derive_effective_config(report, no_transfer)
    assert direct_config.direct_only_interpretation == "direct_only_no_transfer"


def test_q1_constraints_are_loadable_and_exclude_examples(tmp_path):
    parsed = parse_itinerary_workbook(FIXTURE)
    persons = [_person("XS0001"), _person("XS0002", 属地城市="成都")]
    rules_text = """单位原则:同一属地城市必须在同一口岸,尽量同一航班;同一户籍号必须同一航班。
舱等匹配:FC、FCA 至少商务舱。
机位弹性:同一口岸同批次多航司时,接受 -10 个位缺口。
同一航班分配机位不可超过总机位数80%。
国际航班,去程尽量避免早于12点、晚于18点后抵达;回程尽量避免早于10点前、晚于14点后出发。
"""
    config = derive_execution_config(
        persons, rules_text=rules_text,
        connection_count=0, has_store_city=False,
        airline_lcc_known=False, has_flight_batch=False,
    )
    constraints = build_q1_constraints(rules_text, config)
    path = tmp_path / "constraints.json"
    from pipeline.constraints import save_constraints
    save_constraints(constraints, path)
    loaded = load_constraints(path)
    assert len(loaded) == len(constraints)
    assert all("HU429" not in c.description for c in loaded)
    assert all("住宿" not in c.description for c in loaded)


def test_optional_batch_column_is_parsed_and_blank_defaults_to_one(tmp_path):
    import openpyxl

    target = tmp_path / "with-batch.xlsx"
    workbook = openpyxl.load_workbook(FIXTURE)
    sheet = workbook["机票方案"]
    sheet.cell(1, 25).value = "批次"
    # 北京 1 行 3-6 为批次 2;北京 2 行 8 起留空,默认 1。
    for row in range(3, 7):
        sheet.cell(row, 25).value = 2
    workbook.save(target)
    workbook.close()

    parsed = parse_itinerary_workbook(target)
    assert parsed.source_features["has_batch_column"] is True
    by_row = {leg.source.row: leg for leg in parsed.legs}
    assert by_row[3].batch == 2
    assert by_row[8].batch == 1
    assert by_row[8].batch_source == "默认批次 1(批次列空白)"

    config = derive_execution_config(
        [_person()], rules_text="批次", has_flight_batch=True
    )
    apply_flight_execution_config(parsed, [], config)
    assert config.batch_mode == "actual"
    assert by_row[3].batch == 2


def test_airline_and_connection_data_restore_execution_path(tmp_path):
    import openpyxl

    from pipeline.person_extraction import (
        extract_airline_resources,
        extract_connection_resources,
    )

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "航司标识表"
    sheet.append(["航空公司代码", "航空公司名称", "是否廉航"])
    sheet.append(["EK", "阿联酋航空", "是"])
    sheet.append(["LX", "瑞士航空", "否"])
    conn = workbook.create_sheet("国内联程表")
    conn.append(["出发城市", "到达口岸", "交通工具", "耗时(h)", "价格(元/人)", "是否倒飞"])
    conn.append(["北京", "北京", "高铁", 1, 100, "否"])
    path = tmp_path / "optional.xlsx"
    workbook.save(path)
    workbook.close()

    airlines = extract_airline_resources(str(path), "航司标识表")
    connections = extract_connection_resources(str(path), "国内联程表")
    assert {a["id"]: a["attrs"]["是否廉航"] for a in airlines} == {"EK": True, "LX": False}
    assert connections[0]["attrs"]["口岸"] == "北京"
    assert connections[0]["attrs"]["是否倒飞"] is False

    parsed = parse_itinerary_workbook(FIXTURE)
    config = derive_execution_config(
        [_person(户籍号="HJ-1")],
        rules_text="国内联程 倒飞 最近 店铺 廉航 批次",
        connection_count=len(connections),
        has_store_city=True,
        airline_lcc_known=True,
        has_flight_batch=True,
    )
    applied = apply_flight_execution_config(parsed, airlines, config)
    assert applied["lcc_restored"] > 0
    leg = next(item for item in parsed.legs if item.airline_code == "EK")
    assert leg.is_lcc is True
    itinerary = next(item for item in parsed.itineraries if leg.id in item.leg_ids)
    assert itinerary.contains_lcc is True

    document = parsed.resource_document(
        persons=[], airlines=airlines, connections=connections,
        execution_config=config.to_dict(),
    )
    assert len(document["resources"]["connection"]) == 1
    assert len(document["resources"]["airline"]) == 2
    assert document["execution_config"]["version"] == config.version

    constraints = build_q1_constraints(
        "国内联程 倒飞 最近 店铺 廉航 批次 同一户籍号", config
    )
    types = {constraint.type.value for constraint in constraints}
    assert {
        "same_group_same_assignment",
        "connection_required",
        "avoid_backtracking",
        "nearest_port",
        "forbidden_for_subset",
    } <= types