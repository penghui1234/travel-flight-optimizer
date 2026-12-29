# -*- coding: utf-8 -*-
"""小型样例工厂:构造测试用的人员、航班、航班对、联程与约束 IR。

数据语义与 solver-demo/demo_solver.py 的构造方式保持一致:
- 人员带 出席意向/国际交通/可乘坐舱位/户籍号/属地城市/城市群/身份/职级;
- 航班带 口岸/方向/总机位(F/C/Y)/团队票价(F/C/Y)/税费/是否廉航/批次/起飞/抵达;
- 航班对引用一对去程+回程航班;
- 约束用 ConstraintIR,描述措辞与 kind 保持一致(hard 用"必须",soft 用"尽量")。

所有工厂产出的属性都满足 pipeline/resource_schema.py 的校验要求,
因此可以直接 save/load 走完整 schema 链路。
"""

from __future__ import annotations

from ortools.sat.python import cp_model

from pipeline.compiler import compile_model
from pipeline.constraints import ConstraintIR
from pipeline.resources import Resource, ResourceSet


def make_person(pid, *, cabin="经济舱", household=None, city="北京", city_group="京津冀",
                identity="员工", level="VIP4", attend="出席", transport="公司安排",
                batch=1):
    """造一名乘客。cabin 用中文舱位名(头等舱/商务舱/经济舱)。"""
    return Resource(pid, {
        "姓名": pid,
        "身份": identity,
        "职级": level,
        "出席意向": attend,
        "国际交通": transport,
        "可乘坐舱位": cabin,
        "户籍号": household if household is not None else pid,
        "属地城市": city,
        "城市群": city_group,
        "批次": batch,
    })


def make_flight(fid, direction, *, port="深圳(PEK)", seats=None, prices=None, tax=90,
                is_lcc=False, batch=1, depart="08:30", arrive="11:45", airline="CA"):
    """造一个航班。seats/prices 允许只给部分舱位,缺省补 0,保证三键齐全。"""
    full_seats = {"F": 0, "C": 0, "Y": 0, **(seats or {})}
    full_prices = {"F": 0, "C": 0, "Y": 0, **(prices or {})}
    return Resource(fid, {
        "航司": airline,
        "口岸": port,
        "方向": direction,
        "批次": batch,
        "是否廉航": is_lcc,
        "起飞": depart,
        "抵达": arrive,
        "总机位": full_seats,
        "团队票价": full_prices,
        "税费": tax,
    })


def make_pair(pair_id, outbound_id, return_id):
    """造一个航班对(去程 + 回程)。"""
    return Resource(pair_id, {"outbound": outbound_id, "return": return_id})


def make_two_leg_pair(pair_id, fid_prefix, **flight_kwargs):
    """造一对去程+回程航班和对应航班对,返回 (flights, pair)。"""
    outbound = make_flight(f"{fid_prefix}-OUT", "去程", **flight_kwargs)
    returning = make_flight(f"{fid_prefix}-RET", "回程", **flight_kwargs)
    return [outbound, returning], make_pair(pair_id, outbound.id, returning.id)


def make_connection(cid, origin="北京", port="深圳", *, tool="高铁", hours=3.5,
                    price=500, backtracking=None):
    """造一条国内联程(属地城市 -> 口岸)。"""
    attrs = {"出发": origin, "口岸": port, "工具": tool, "耗时": hours, "价格": price}
    if backtracking is not None:
        attrs["是否倒飞"] = backtracking
    return Resource(cid, attrs)


def make_resources(persons, flights, pairs, connections=None):
    """组装 ResourceSet。"""
    return ResourceSet(persons=persons, flights=flights, flight_pairs=pairs,
                       connections=connections or [])


def make_constraint(cid, kind, ctype, params=None, description=None):
    """造一条约束 IR。描述默认与 kind 措辞一致,避免触发措辞校验。"""
    if description is None:
        marker = "必须" if kind == "hard" else "尽量"
        description = f"测试规则({marker})"
    return ConstraintIR(id=cid, kind=kind, type=ctype, params=params or {},
                        description=description, source="测试")


def demo_resources():
    """标准样例:5 名乘客(4 活跃 + 1 不出席)、4 个航班、2 个航班对。

    与 solver-demo/demo_solver.py 同构:
    - HJ-001:陈伟(头等舱 ABO VIP1)+ 李静(商务舱 ABO VIP2)
    - HJ-002:王强(经济舱 员工)+ 赵敏(经济舱 员工)
    - P005 不出席,应被 must_attend 过滤
    - PAIR-CA:去程 11:45 抵达,F2/C4/Y8,票价 5200/3100/1200
    - PAIR-MU:去程 21:40 抵达,F0/C2/Y8,票价 -/2600/950(更便宜但晚到)
    """
    persons = [
        make_person("P001", cabin="头等舱", household="HJ-001", identity="ABO", level="VIP1"),
        make_person("P002", cabin="商务舱", household="HJ-001", identity="ABO", level="VIP2"),
        make_person("P003", cabin="经济舱", household="HJ-002", identity="员工", level="VIP4"),
        make_person("P004", cabin="经济舱", household="HJ-002", identity="员工", level="VIP5"),
        make_person("P005", cabin="商务舱", household="HJ-003", identity="ABO",
                    level="VIP2", attend="不出席"),
    ]
    flights = [
        make_flight("CA1234", "去程", seats={"F": 2, "C": 4, "Y": 8},
                    prices={"F": 5200, "C": 3100, "Y": 1200}, arrive="11:45"),
        make_flight("CA4321", "回程", seats={"F": 2, "C": 4, "Y": 8},
                    prices={"F": 5200, "C": 3100, "Y": 1200},
                    depart="13:00", arrive="16:20"),
        make_flight("MU5678", "去程", seats={"F": 0, "C": 2, "Y": 8},
                    prices={"C": 2600, "Y": 950}, depart="19:10", arrive="21:40",
                    airline="MU"),
        make_flight("MU8765", "回程", seats={"F": 0, "C": 2, "Y": 8},
                    prices={"C": 2600, "Y": 950}, depart="14:30", arrive="16:50",
                    airline="MU"),
    ]
    pairs = [make_pair("PAIR-CA", "CA1234", "CA4321"),
             make_pair("PAIR-MU", "MU5678", "MU8765")]
    return make_resources(persons, flights, pairs)


def demo_constraints(max_ratio=0.8, window=None):
    """标准样例规则 R1-R5,与 demo_solver.py 同构。

    R5 时间窗默认 [00:00, 18:00]:PAIR-CA 抵达 11:45 在窗内,PAIR-MU 21:40 在窗外。
    """
    window = window or ["00:00", "18:00"]
    return [
        make_constraint("R1", "hard", "must_attend",
                        description="仅出席且公司安排的人必须进入分配"),
        make_constraint("R2", "hard", "same_group_same_assignment",
                        description="同一户籍号成员必须同一航班对"),
        make_constraint("R3", "hard", "cabin_eligibility",
                        description="必须按可乘坐舱位分配,不可升舱"),
        make_constraint("R4", "hard", "capacity_ratio", params={"max_ratio": max_ratio},
                        description=f"各舱分配不得超过机位的 {max_ratio:.0%}"),
        make_constraint("R5", "soft", "prefer_attr_window",
                        params={"direction": "去程", "field": "抵达",
                                "window": window, "weight": 80},
                        description="去程抵达尽量在时间窗内"),
    ]


def direct_solve(constraints, resources, sec=10):
    """编译并直接对模型求解(跳过两阶段目标与不可行诊断)。

    用于编译器层面的可行性/阻断断言,返回 (ctx, solver, status)。
    """
    ctx = compile_model(constraints, resources)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = sec
    status = solver.solve(ctx.model)
    return ctx, solver, status


def solve_max_assigned(ctx, sec=10):
    """尽量分配口径下的编译层探针:maximize 已分配 unit 数后求解。

    每个 unit 至多一个航班对、分不出可进入未分配名单后,模型恒可行;
    「候选被阻断/容量不足」的编译层断言应改成断言最多可分配 unit 数,
    而不是旧的整模型 INFEASIBLE。返回 (solver, status)。
    """
    ctx.model.maximize(sum(sum(row) for row in ctx.x))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = sec
    status = solver.solve(ctx.model)
    return solver, status


def max_assigned_units(ctx, sec=10):
    """最多可分配的 unit 数;模型不可行(理论上不再出现)返回 None。"""
    solver, status = solve_max_assigned(ctx, sec)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None
    return round(solver.objective_value)
