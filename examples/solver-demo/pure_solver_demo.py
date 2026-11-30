# -*- coding: utf-8 -*-
"""纯净版求解器样例:单文件、零项目依赖,只用 OR-Tools CP-SAT。

与项目 pipeline 的对应关系(注释里标注):
  · 人员按户籍号捏成组      → same_group_same_assignment(结构层消灭)
  · 过滤不出席的人          → must_attend(结构层消灭)
  · seats_used ≤ 比例×机位  → capacity_ratio(硬约束,进模型)
  · 资格舱位外变量置 0      → cabin_eligibility(硬约束,进模型)
  · 晚到航班加惩罚项        → prefer_attr_window(软约束,进目标函数)
  · 两阶段求解              → solver.solve 的词序优化

运行(任意装了 ortools 的 Python,如仓库 venv):
  travel-flight-optimizer\\.venv\\Scripts\\python.exe pure_solver_demo.py
"""

from ortools.sat.python import cp_model

# ============================================================
# 一、数据(对应项目里的 ResourceSet)
# ============================================================
# 分配单元:同户籍号已捏成一组(结构层实现 same_group_same_assignment)
UNITS = [
    {"id": "HJ-001", "members": ["陈伟", "李静"]},   # 陈伟头等舱,李静商务舱
    {"id": "HJ-002", "members": ["王强", "赵敏"]},   # 都是经济舱
]
# 每人可坐哪些舱位(对应 可乘坐舱位 字段;可降舱不可升舱)
ALLOWED = {"陈伟": ["F", "C", "Y"], "李静": ["C", "Y"], "王强": ["Y"], "赵敏": ["Y"]}

# 航班对:去程 + 回程;机位、票价、抵达时刻
PAIRS = [
    {"id": "PAIR-CA", "out": "CA1234", "ret": "CA4321", "arrive": "11:45",
     "seats": {"F": 2, "C": 4, "Y": 8}, "price": {"F": 5200, "C": 3100, "Y": 1200}},
    {"id": "PAIR-MU", "out": "MU5678", "ret": "MU8765", "arrive": "21:40",
     "seats": {"F": 0, "C": 2, "Y": 8}, "price": {"C": 2600, "Y": 950}},
]
TAX = 90                      # 单程税费
MAX_RATIO = 0.8               # 客座率上限(规则 R4 的参数)
ARRIVE_BEFORE = "18:00"       # 去程抵达尽量 18:00 前(规则 R5,软)
WINDOW_WEIGHT = 80            # R5 权重

CABINS = ["F", "C", "Y"]


def hhmm(t):
    h, m = t.split(":")
    return int(h) * 60 + int(m)


# ============================================================
# 二、建模:变量 + 约束(对应 compiler.compile_model)
# ============================================================
model = cp_model.CpModel()

# x[u][p]:单元 u 是否选航班对 p(每个单元恰选一个)
x = {}
for u in UNITS:
    for p in PAIRS:
        x[(u["id"], p["id"])] = model.new_bool_var(f"x_{u['id']}_{p['id']}")
for u in UNITS:
    model.add_exactly_one([x[(u["id"], p["id"])] for p in PAIRS])

# cabin_x[人,p,舱位]:组内每个人的实际舱位;选该航班对时恰选一个舱位
cabin_x = {}
for u in UNITS:
    for person in u["members"]:
        for p in PAIRS:
            vars_here = []
            for cabin in ALLOWED[person]:
                v = model.new_bool_var(f"c_{person}_{p['id']}_{cabin}")
                cabin_x[(person, p["id"], cabin)] = v
                vars_here.append(v)
            model.add(sum(vars_here) == x[(u["id"], p["id"])])

# seats_used[p,舱位] = 实际占用机位数
seats_used = {}
for p in PAIRS:
    for cabin in CABINS:
        var = model.new_int_var(0, 200, f"seats_{p['id']}_{cabin}")
        seats_used[(p["id"], cabin)] = var
        model.add(var == sum(
            cabin_x[(person, p["id"], cabin)]
            for u in UNITS for person in u["members"]
            if (person, p["id"], cabin) in cabin_x
        ))

# R4 硬约束:客座率 seats_used ≤ floor(比例 × 机位);0 机位舱天然不可分
for p in PAIRS:
    for cabin in CABINS:
        cap = p["seats"].get(cabin, 0)
        if cap > 0:
            model.add(seats_used[(p["id"], cabin)] <= int(cap * MAX_RATIO))

# cabin_eligibility 已在建 cabin_x 时结构实现:只给允许的舱位建变量

# R5 软约束:抵达晚于 18:00 的航班对,选它的每个单元加惩罚
penalties = []
for p in PAIRS:
    if hhmm(p["arrive"]) > hhmm(ARRIVE_BEFORE):
        for u in UNITS:
            penalties.append(x[(u["id"], p["id"])] * WINDOW_WEIGHT * len(u["members"]))

total_penalty = model.new_int_var(0, 10_000_000, "total_penalty")
model.add(total_penalty == sum(penalties))

# 成本项:每人 去程价+税 + 回程价+税(按实际舱位)
cost_terms = []
for u in UNITS:
    for person in u["members"]:
        for p in PAIRS:
            for cabin in ALLOWED[person]:
                unit_cost = 2 * (p["price"].get(cabin, 0) + TAX)
                cost_terms.append(cabin_x[(person, p["id"], cabin)] * unit_cost)
total_cost = model.new_int_var(0, 100_000_000, "total_cost")
model.add(total_cost == sum(cost_terms))

print(f"模型: {len(model.proto.variables)} 个变量, {len(model.proto.constraints)} 条约束")

# ============================================================
# 三、两阶段求解(对应 solver.solve)
# ============================================================
solver = cp_model.CpSolver()

# 阶段一:最小化便利惩罚(晚到惩罚)
model.minimize(total_penalty)
status = solver.solve(model)
assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE), "无解:硬规则互相冲突"
best_penalty = int(solver.value(total_penalty))
print(f"阶段一: 便利惩罚最小值 = {best_penalty}")

# 阶段二:惩罚不再变差的前提下,最小化成本
model.add(total_penalty <= best_penalty)
model.minimize(total_cost)
status2 = solver.solve(model)
assert status2 in (cp_model.OPTIMAL, cp_model.FEASIBLE)
print(f"阶段二: 成本最小值 = {int(solver.value(total_cost))}({solver.status_name(status2)})")

# ============================================================
# 四、读出结果(对应 solver._extract_assignments)
# ============================================================
CABIN_CN = {"F": "头等舱", "C": "商务舱", "Y": "经济舱"}
print("\n分配结果:")
print(f"{'人员':<6}{'航班对':<10}{'去程':<9}{'回程':<9}{'舱位':<6}")
for u in UNITS:
    chosen = next(p for p in PAIRS if solver.value(x[(u["id"], p["id"])]))
    for person in u["members"]:
        cabin = next(c for c in ALLOWED[person] if solver.value(cabin_x[(person, chosen["id"], c)]))
        print(f"{person:<6}{chosen['id']:<10}{chosen['out']:<9}{chosen['ret']:<9}{CABIN_CN[cabin]:<6}")
