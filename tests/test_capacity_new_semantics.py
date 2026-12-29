# -*- coding: utf-8 -*-
"""2026-12-29 客户确认可用机位新口径 + 2026-12-30 备注口径修订的定向测试。

规则:
1. 备注「剩余 N 个公务舱」/「已没有公务舱」(=0)只作本方案在相关航段的
   公务舱用量上限,不进共享池 min(2026-12-30 拍板);
2. 共享池容量 = 各引用方案公式值(已预订团位 + 计划追加机位)的 min,
   总承运人数不参与;
3. 已预订与追加均空的舱位不可用且只排除本舱位;
另加 legacy 旧格式回归:新口径只作用于 1224 多航段格式,备注不读取。
"""

from pathlib import Path

import pytest
from ortools.sat.python import cp_model

from pipeline.compiler import compile_model
from pipeline.constraints import ConstraintIR
from pipeline.effective import (
    CAPACITY_RESERVED_PLUS_EXTRA,
    EffectiveConfig,
    build_effective_leg_view,
)
from pipeline.itinerary import parse_itinerary_workbook
from pipeline.resources import Resource, ResourceSet

from factories import max_assigned_units, solve_max_assigned

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "itinerary-plan-1224.xlsx"


def _leg(leg_id, flight_no, *, shared, seats, row=1, airline="AF", direction="去程"):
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


def _itinerary(iid, direction, leg_ids):
    return Resource(iid, {
        "行程类型": "itinerary",
        "leg_ids": list(leg_ids),
        "口岸": "北京",
        "方向": direction,
        "日期": "2026-05-24",
        "批次": 1,
    })


def _pair(pid, outbound, returning, *, reserved=None, extra=None, remark=None):
    attrs = {
        "outbound": outbound,
        "return": returning,
        "口岸": "北京",
        "批次": 1,
        "已预订团位": reserved or {"F": None, "C": None, "Y": None},
        "计划追加机位": extra or {"F": None, "C": None, "Y": None},
    }
    if remark is not None:
        attrs["备注"] = remark
    return Resource(pid, attrs)


def _person(pid="P1", cabin="商务舱降至经济舱"):
    return Resource(pid, {
        "出席意向": "出席", "国际交通": "公司安排", "户籍号": f"H-{pid}",
        "可乘坐舱位": cabin, "身份": "ABO", "职级": "总监",
        "属地城市": "北京", "城市群": "北京群", "批次": 1,
    })


def _resources(persons, legs, flights, pairs):
    return ResourceSet(persons=persons, legs=legs, flights=flights, flight_pairs=pairs)


# ── 规则 1:备注只帽本方案用量,不进共享池 min ──────────────────────────────


def _eligibility(mapping):
    """带舱位映射的匹配约束;「商务舱: [C]」把需求钉死在公务舱,不允许降级。"""
    return ConstraintIR(
        id="CABIN", kind="hard", type="cabin_eligibility",
        params={"mapping": mapping}, description="舱位匹配", source="测试",
    )


def _four_segment_af_legs():
    legs = [
        _leg("L-O1", "AF201", shared="PLEG-AF201", seats={"F": 0, "C": 15, "Y": 289}, row=8),
        _leg("L-O2", "AF1024", shared="PLEG-AF1024", seats={"F": 0, "C": 0, "Y": 170}, row=9),
        _leg("L-R1", "AF1625", shared="PLEG-AF1625", seats={"F": 0, "C": 0, "Y": 170}, row=10, direction="回程"),
        _leg("L-R2", "AF202", shared="PLEG-AF202", seats={"F": 0, "C": 15, "Y": 289}, row=11, direction="回程"),
    ]
    flights = [
        _itinerary("IT-O", "去程", ["L-O1", "L-O2"]),
        _itinerary("IT-R", "回程", ["L-R1", "L-R2"]),
    ]
    return legs, flights


def test_remark_remaining_caps_own_usage_pool_keeps_formula():
    """备注 N=3 只帽本方案公务舱用量到 3;共享池按公式值 已预订15+追加空0=15。"""
    legs, flights = _four_segment_af_legs()
    pair = _pair(
        "PAIR-AF", "IT-O", "IT-R",
        reserved={"F": None, "C": 15, "Y": None},
        extra={"F": None, "C": None, "Y": 40},
        remark="该航班剩余3个公务舱",
    )
    persons = [_person(f"P{i}", cabin="商务舱") for i in range(1, 6)]
    resources = _resources(persons, legs, flights, [pair])
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    view = build_effective_leg_view(resources, config)
    by_no = {p.attrs.get("航班号"): p for p in view.physical_legs}
    # 共享池按公式值:已预订15+追加空0 = 15,备注不进池,4 段一致。
    for flight_no in ("AF201", "AF1024", "AF1625", "AF202"):
        physical = by_no[flight_no]
        assert physical.capacities["C"] == 15, flight_no
        assert physical.usage_caps["C"] == {"PAIR-AF": 3}, flight_no
        entry = physical.capacity_evidence["C"]["pairs"][0]
        assert entry["source"] == "remark_remaining"
        assert entry["remark_remaining"] == 3
        assert entry["usage_cap"] == 3
        assert entry["available_raw"] == 15
    # 经济舱无备注:已预订空0 + 追加40 = 40(总承运 289/170 不参与)。
    assert by_no["AF201"].capacities["Y"] == 40
    assert by_no["AF1024"].capacities["Y"] == 40

    # 非共享段备注行为不变:5 个公务舱需求被本方案上限帽到 3,其余未分配。
    ctx = compile_model([_eligibility({"商务舱": ["C"]})], resources, config)
    assert max_assigned_units(ctx) == 3
    solver, status = solve_max_assigned(ctx, sec=5)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    shared_c = sum(
        solver.value(ctx.seats_used[physical.id]["C"])
        for physical in ctx.physical_legs
    )
    # 4 段各占用 3,与备注口径「同一备注值作用于全部物理航段」一致。
    assert shared_c == 12


def test_fixture_parses_remark_into_structured_value():
    """真实 1224 fixture:含「剩余 N 个公务舱」备注的方案解析出结构化值。"""
    parsed = parse_itinerary_workbook(FIXTURE)
    by_id = {pair.id: pair for pair in parsed.pairs}
    assert by_id["PAIR-北京-2"].remark_business_remaining == 3
    assert by_id["PAIR-上海-3"].remark_business_remaining == 2
    assert by_id["PAIR-香港-2"].remark_business_remaining == 3
    # 「已没有公务舱」无数字,2026-12-30 拍板结构化取 0。
    assert by_id["PAIR-上海-2"].remark_business_remaining == 0
    assert by_id["PAIR-香港-1"].remark_business_remaining == 0
    resource = by_id["PAIR-北京-2"].to_resource()
    assert resource["attrs"]["备注剩余公务舱"] == 3
    assert by_id["PAIR-上海-2"].to_resource()["attrs"]["备注剩余公务舱"] == 0


def test_sold_out_remark_caps_own_usage_to_zero_pool_keeps_formula():
    """备注「已没有公务舱」:本方案公务舱用量上限 0;池按公式值,经济舱不受影响。"""
    legs, flights = _four_segment_af_legs()
    pair = _pair(
        "PAIR-AF", "IT-O", "IT-R",
        reserved={"F": None, "C": 15, "Y": None},
        extra={"F": None, "C": None, "Y": 40},
        remark="该航班已没有公务舱",
    )
    persons = [_person("P1", cabin="商务舱降至经济舱")]
    resources = _resources(persons, legs, flights, [pair])
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    view = build_effective_leg_view(resources, config)
    by_no = {p.attrs.get("航班号"): p for p in view.physical_legs}
    # 公务舱:池按公式值 已预订15+追加空0 = 15;本方案用量上限 0,4 段一致。
    for flight_no in ("AF201", "AF1024", "AF1625", "AF202"):
        physical = by_no[flight_no]
        assert physical.capacities["C"] == 15, flight_no
        assert physical.usage_caps["C"] == {"PAIR-AF": 0}, flight_no
        entry = physical.capacity_evidence["C"]["pairs"][0]
        assert entry["source"] == "remark_remaining"
        assert entry["remark_remaining"] == 0
        assert entry["usage_cap"] == 0
    # 经济舱无备注:已预订空0 + 追加40 = 40。
    assert by_no["AF201"].capacities["Y"] == 40
    assert by_no["AF1024"].capacities["Y"] == 40

    # 本方案公务舱上限 0:候选层禁用 C,人员分到经济舱。
    ctx = compile_model(
        [_eligibility({"商务舱降至经济舱": ["C", "Y"]})], resources, config
    )
    assert ("P1", 0, "C") in ctx.disabled_cabins
    solver, status = solve_max_assigned(ctx, sec=5)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    assert solver.value(ctx.cabin_x[("P1", 0, "Y")]) == 1


# ── 共享航段:备注只帽本方案,不连坐其他方案 ────────────────────────────────


def _shared_lx138_resources(persons, remark_a, reserved_a_c=20, reserved_b_c=20):
    """LX138 去程被 PAIR-HK1/PAIR-HK3 共享;回程各自独立。"""
    legs = [
        _leg("L-S", "LX138", shared="PLEG-LX138", seats={"F": 0, "C": 50, "Y": 200}, airline="LX"),
        _leg("R-A", "LX100", shared="PLEG-LX100", seats={"F": 0, "C": 50, "Y": 200}, direction="回程", airline="LX"),
        _leg("R-B", "LX200", shared="PLEG-LX200", seats={"F": 0, "C": 50, "Y": 200}, direction="回程", airline="LX"),
    ]
    flights = [
        _itinerary("IT-A-O", "去程", ["L-S"]),
        _itinerary("IT-B-O", "去程", ["L-S"]),
        _itinerary("IT-A-R", "回程", ["R-A"]),
        _itinerary("IT-B-R", "回程", ["R-B"]),
    ]
    pair_a = _pair(
        "PAIR-HK1", "IT-A-O", "IT-A-R",
        reserved={"F": None, "C": reserved_a_c, "Y": None},
        remark=remark_a,
    )
    pair_b = _pair(
        "PAIR-HK3", "IT-B-O", "IT-B-R",
        reserved={"F": None, "C": reserved_b_c, "Y": None},
    )
    return _resources(persons, legs, flights, [pair_a, pair_b])


def test_shared_leg_sold_out_remark_spares_other_pair():
    """共享段一方案备注「已没有」上限 0:池=公式 min(20,20)=20,另一方案公务舱照用。"""
    persons = [
        _person("PA", cabin="商务舱降至经济舱"),
        _person("PB", cabin="商务舱"),
    ]
    resources = _shared_lx138_resources(persons, "回程已没有公务舱")
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    view = build_effective_leg_view(resources, config)
    shared = next(p for p in view.physical_legs if p.attrs.get("航班号") == "LX138")
    # 池容量按公式值 min(20,20)=20;备注 0 不进 min(旧口径会把池拖到 0 连坐)。
    assert shared.capacities["C"] == 20
    assert shared.usage_caps["C"] == {"PAIR-HK1": 0}

    mapping = {"商务舱": ["C"], "商务舱降至经济舱": ["C", "Y"]}
    ctx = compile_model([_eligibility(mapping)], resources, config)
    # 香港-1 公务舱被帽 0;香港-3 的 PB 照常分公务舱,两单元全部分出。
    assert ("PA", 0, "C") in ctx.disabled_cabins
    solver, status = solve_max_assigned(ctx, sec=5)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    assert round(solver.objective_value) == 2
    assert solver.value(ctx.cabin_x[("PB", 1, "C")]) == 1
    assert solver.value(ctx.cabin_x[("PA", 0, "C")]) == 0


def test_shared_leg_remark_caps_only_own_pair():
    """共享段一方案备注「剩余 3」:只帽本方案到 3,池仍按公式 min 20 不连坐。"""
    persons = [_person(f"P{i}", cabin="商务舱") for i in range(1, 6)]
    resources = _shared_lx138_resources(persons, "该航班剩余3个公务舱")
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    view = build_effective_leg_view(resources, config)
    shared = next(p for p in view.physical_legs if p.attrs.get("航班号") == "LX138")
    # 池=公式 min(20,20)=20;备注 3 不进池(旧口径池会被拖到 3 连坐香港-3)。
    assert shared.capacities["C"] == 20
    assert shared.usage_caps["C"] == {"PAIR-HK1": 3}

    ctx = compile_model([_eligibility({"商务舱": ["C"]})], resources, config)
    solver, status = solve_max_assigned(ctx, sec=5)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    # 5 个公务舱需求全部分出:香港-3 不受备注连坐。
    assert round(solver.objective_value) == 5
    # 香港-1 自己的公务舱用量被帽到 3。
    hk1_c = sum(
        solver.value(ctx.cabin_x[(f"P{i}", 0, "C")]) for i in range(1, 6)
    )
    assert hk1_c <= 3


def test_sold_out_remark_wording_variants_and_digit_guard():
    """「已没有公务舱」同义写法识别;含数字句子不按售罄匹配。"""
    from pipeline.itinerary import _remark_business_remaining

    assert _remark_business_remaining("该航班已没有公务舱") == 0
    assert _remark_business_remaining("已无公务舱") == 0
    assert _remark_business_remaining("没有公务舱") == 0
    assert _remark_business_remaining("该航班剩余3个公务舱") == 3
    # 含数字的句子不按售罄匹配,也不猜测取值。
    assert _remark_business_remaining("公务舱已没有,可争取3个") is None
    # 其他无数字表述不猜测取值。
    assert _remark_business_remaining("公务舱紧张") is None
    assert _remark_business_remaining(None) is None


# ── 规则 2:已预订 + 计划追加求和 ────────────────────────────────────────────


def test_reserved_plus_extra_sum_ignores_total_capacity():
    leg = _leg("L-O", "AF1", shared="PLEG-O", seats={"F": 0, "C": 100, "Y": 0})
    ret = _leg("L-R", "AF2", shared="PLEG-R", seats={"F": 0, "C": 100, "Y": 0}, direction="回程")
    flights = [_itinerary("IT-O", "去程", ["L-O"]), _itinerary("IT-R", "回程", ["L-R"])]
    pair = _pair(
        "PAIR1", "IT-O", "IT-R",
        reserved={"F": None, "C": 4, "Y": None},
        extra={"F": None, "C": 3, "Y": None},
    )
    resources = _resources([], [leg, ret], flights, [pair])
    view = build_effective_leg_view(
        resources, EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    )
    for physical in view.physical_legs:
        assert physical.capacities["C"] == 7
        assert physical.total_capacities["C"] == 100


# ── 规则 3:空舱位只排除本舱位 ──────────────────────────────────────────────


def test_blank_cabin_unavailable_only_excludes_that_cabin():
    leg = _leg("L-O", "AF1", shared="PLEG-O", seats={"F": 0, "C": 30, "Y": 100})
    ret = _leg("L-R", "AF2", shared="PLEG-R", seats={"F": 0, "C": 30, "Y": 100}, direction="回程")
    flights = [_itinerary("IT-O", "去程", ["L-O"]), _itinerary("IT-R", "回程", ["L-R"])]
    pair = _pair(
        "PAIR1", "IT-O", "IT-R",
        reserved={"F": None, "C": 5, "Y": None},
    )
    person = _person("P1", cabin="商务舱降至经济舱")
    resources = _resources([person], [leg, ret], flights, [pair])
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    view = build_effective_leg_view(resources, config)
    for physical in view.physical_legs:
        assert physical.capacities["C"] == 5
        # Y 已预订与追加均空:不可用;F 同样空白不可用。
        assert physical.capacities["Y"] is None
        assert physical.capacities["F"] is None

    # 空舱位不在编译门禁阻断,候选层只排除 Y,C 照常可分配。
    eligibility = ConstraintIR(
        id="CABIN", kind="hard", type="cabin_eligibility",
        params={"mapping": {}}, description="舱位匹配", source="测试",
    )
    ctx = compile_model([eligibility], resources, config)
    assert ("P1", 0, "Y") in ctx.disabled_cabins
    assert ("P1", 0, "C") not in ctx.disabled_cabins
    # 尽量分配口径下模型恒可行,须 maximize 已分配后再读舱位变量。
    solver, status = solve_max_assigned(ctx, sec=5)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    assert solver.value(ctx.cabin_x[("P1", 0, "C")]) == 1


# ── legacy 回归:旧格式行为不变 ─────────────────────────────────────────────


def test_legacy_format_keeps_total_based_semantics():
    """legacy 单航班格式没有已预订/追加数据,可用机位仍为总机位(空白按 0)。"""
    outbound = Resource("CA981", {
        "航班号": "CA981", "口岸": "北京", "方向": "去程",
        "日期": "2026-05-24", "起飞": "08:00", "抵达": "18:00",
        "总机位": {"F": 0, "C": 10, "Y": 100},
        "团队票价": {"F": 0, "C": 0, "Y": 0}, "税费": 0,
    })
    returning = Resource("CA982", {
        "航班号": "CA982", "口岸": "北京", "方向": "回程",
        "日期": "2026-05-29", "起飞": "08:00", "抵达": "18:00",
        "总机位": {"F": 0, "C": 10, "Y": 100},
        "团队票价": {"F": 0, "C": 0, "Y": 0}, "税费": 0,
    })
    pair = Resource("PAIR-L", {
        "outbound": "CA981", "return": "CA982", "口岸": "北京",
        # legacy 路径不读取备注:用量上限不产生,容量仍按总机位。
        "备注": "该航班剩余3个公务舱",
    })
    person = _person("P1", cabin="经济舱")
    resources = _resources([person], [], [outbound, returning], [pair])
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    view = build_effective_leg_view(resources, config)
    assert view.legacy
    for physical in view.physical_legs:
        assert physical.capacities["Y"] == 100
        assert physical.capacities["C"] == 10
        assert physical.capacities["F"] == 0
        assert physical.usage_caps == {}
    ctx = compile_model([], resources, config)
    # 尽量分配口径下模型恒可行,须 maximize 已分配后再读舱位变量。
    solver, status = solve_max_assigned(ctx, sec=5)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    assert solver.value(ctx.cabin_x[("P1", 0, "Y")]) == 1
