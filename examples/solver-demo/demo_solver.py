# -*- coding: utf-8 -*-
"""求解器完整样例:从资源/规则到两阶段求解出分配结果。

演示链路(与线上一致):
  业务资源(人/航班) + 业务规则(约束 IR)
    -> compiler.compile_model:翻译成 CP-SAT 模型(变量 + 不等式 + 惩罚项)
    -> solver.solve:阶段一最小化便利惩罚,阶段二固定便利最小化成本
    -> 输出每人的航班对 + 实际舱位;不可行时给出最小冲突集诊断

运行(用仓库自带 venv):
  travel-flight-optimizer\\.venv\\Scripts\\python.exe demo_solver.py
"""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent / "travel-flight-optimizer"
sys.path.insert(0, str(REPO))

from pipeline.constraints import ConstraintIR            # noqa: E402
from pipeline.resources import Resource, ResourceSet     # noqa: E402
from pipeline.compiler import compile_model              # noqa: E402
from pipeline.solver import solve, Solution, InfeasibilityReport  # noqa: E402

# ============================================================
# 一、业务资源:4 名乘客(2 个户籍组)、4 个航班(2 个航班对)
# ============================================================
persons = [
    Resource("P001", {"姓名": "陈伟", "身份": "ABO", "职级": "VIP1", "出席意向": "出席",
                       "国际交通": "公司安排", "可乘坐舱位": "头等舱",
                       "户籍号": "HJ-001", "属地城市": "北京", "城市群": "京津冀"}),
    Resource("P002", {"姓名": "李静", "身份": "ABO", "职级": "VIP2", "出席意向": "出席",
                       "国际交通": "公司安排", "可乘坐舱位": "商务舱",
                       "户籍号": "HJ-001", "属地城市": "北京", "城市群": "京津冀"}),
    Resource("P003", {"姓名": "王强", "身份": "员工", "职级": "VIP4", "出席意向": "出席",
                       "国际交通": "公司安排", "可乘坐舱位": "经济舱",
                       "户籍号": "HJ-002", "属地城市": "北京", "城市群": "京津冀"}),
    Resource("P004", {"姓名": "赵敏", "身份": "员工", "职级": "VIP5", "出席意向": "出席",
                       "国际交通": "公司安排", "可乘坐舱位": "经济舱",
                       "户籍号": "HJ-002", "属地城市": "北京", "城市群": "京津冀"}),
    # P005 不出席:会被 must_attend 过滤,不参与分配
    Resource("P005", {"姓名": "孙丽", "身份": "ABO", "职级": "VIP2", "出席意向": "不出席",
                       "国际交通": "公司安排", "可乘坐舱位": "商务舱",
                       "户籍号": "HJ-003", "属地城市": "北京", "城市群": "京津冀"}),
]

flights = [
    Resource("CA1234", {"方向": "去程", "口岸": "深圳(PEK)", "批次": 1, "是否廉航": False,
                         "起飞": "08:30", "抵达": "11:45",
                         "总机位": {"F": 2, "C": 4, "Y": 8},
                         "团队票价": {"F": 5200, "C": 3100, "Y": 1200}, "税费": 90}),
    Resource("CA4321", {"方向": "回程", "口岸": "深圳(PEK)", "批次": 1, "是否廉航": False,
                         "起飞": "13:00", "抵达": "16:20",
                         "总机位": {"F": 2, "C": 4, "Y": 8},
                         "团队票价": {"F": 5200, "C": 3100, "Y": 1200}, "税费": 90}),
    Resource("MU5678", {"方向": "去程", "口岸": "深圳(PEK)", "批次": 1, "是否廉航": False,
                         "起飞": "19:10", "抵达": "21:40",
                         "总机位": {"F": 0, "C": 2, "Y": 8},
                         "团队票价": {"C": 2600, "Y": 950}, "税费": 90}),
    Resource("MU8765", {"方向": "回程", "口岸": "深圳(PEK)", "批次": 1, "是否廉航": False,
                         "起飞": "14:30", "抵达": "16:50",
                         "总机位": {"F": 0, "C": 2, "Y": 8},
                         "团队票价": {"C": 2600, "Y": 950}, "税费": 90}),
]

flight_pairs = [
    Resource("PAIR-CA", {"outbound": "CA1234", "return": "CA4321"}),
    Resource("PAIR-MU", {"outbound": "MU5678", "return": "MU8765"}),
]

resources = ResourceSet(persons=persons, flights=flights, flight_pairs=flight_pairs)

# ============================================================
# 二、业务规则(约束 IR):5 条,对应 5 个约束类型
# ============================================================
def make_constraints(max_ratio=0.8):
    return [
        ConstraintIR(id="R1", kind="hard", type="must_attend", params={},
                     description="仅出席且公司安排的人进入分配", source="默认规则"),
        ConstraintIR(id="R2", kind="hard", type="same_group_same_assignment", params={},
                     description="同一户籍号成员必须同一航班对", source="默认规则"),
        ConstraintIR(id="R3", kind="hard", type="cabin_eligibility", params={},
                     description="按可乘坐舱位分配,不可升舱", source="默认规则"),
        ConstraintIR(id="R4", kind="hard", type="capacity_ratio",
                     params={"max_ratio": max_ratio},
                     description=f"各舱分配不超过机位的 {max_ratio:.0%}", source="规则表提取"),
        ConstraintIR(id="R5", kind="soft", type="prefer_attr_window",
                     params={"direction": "去程", "field": "抵达",
                             "window": ["00:00", "18:00"], "weight": 80},
                     description="去程抵达尽量在 18:00 前", source="规则表提取"),
    ]


def show(title):
    print("\n" + "=" * 64)
    print(title)
    print("=" * 64)


# ============================================================
# 三、第一部分:看编译出来的模型长什么样
# ============================================================
show("第一部分:编译——业务规则变成 CP-SAT 模型")
ctx = compile_model(make_constraints(), resources)
proto = ctx.model.proto
print(f"分配单元(按户籍号聚合): {[u.id for u in ctx.units]}(P005 已被 must_attend 过滤)")
print(f"航班对: {[p.id for p in ctx.flight_pairs]}")
print(f"模型变量数: {len(proto.variables)}  约束条件数: {len(proto.constraints)}")
print("  · x[单元][航班对] :每人(组)选一个航班对的布尔变量")
print("  · cabin_x[人,航班对,舱位] :实际舱位变量(可降舱不可升舱)")
print("  · seats_used[航班][舱位] :实际占用机位数 ← R4 客座率约束作用在这里")

# ============================================================
# 四、第二部分:可行场景的两阶段求解
# ============================================================
show("第二部分:求解(客座率 80%)——两阶段")
result = solve(make_constraints(0.8), resources, time_limit_sec=30)
assert isinstance(result, Solution)
print(f"状态: {result.status}")
print(f"阶段一·便利惩罚分: {result.convenience_score}(R5 时间窗:选 CA 抵达 11:45 在窗内,惩罚 0)")
print(f"阶段二·成本分: {result.cost_score}(在惩罚不增的前提下选最便宜的组合)")
print("\n分配结果:")
print(f"{'人员':<8}{'航班对':<10}{'去程':<9}{'回程':<9}{'舱位':<5}{'口岸':<6}")
for a in result.assignments:
    cabin_cn = {"F": "头等舱", "C": "商务舱", "Y": "经济舱"}[a.cabin]
    print(f"{a.person_id:<8}{a.flight_pair_id:<10}{a.outbound_flight:<9}{a.return_flight:<9}{cabin_cn:<6}{a.port:<6}")

# ============================================================
# 五、第三部分:不可行场景与最小冲突集诊断
# ============================================================
show("第三部分:求解(客座率 10%)——故意制造不可行")
print("所有舱位机位 × 10% 向下取整后全是 0(8×0.1=0、2×0.1=0),")
print("4 名乘客无处可分 → R3 舱位资格与 R4 客座率互相冲突,无解")
bad = solve(make_constraints(0.1), resources, time_limit_sec=30)
assert isinstance(bad, InfeasibilityReport)
print(f"\n状态: INFEASIBLE —— {bad.message}")
print(f"涉及硬规则: {bad.violated_constraints}")
print(f"最小冲突集(删掉其中任一条即可恢复可行): {[c.id for c in bad.core_constraints]}")
print("\n诊断说明:")
for r in bad.reasons:
    print(f"  · {r}")
