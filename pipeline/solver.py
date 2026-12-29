# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""CP-SAT solver with lexicographic multi-stage optimization.

Stage 1: Minimize unassigned headcount (尽量分配).
Stage 2: Fix headcount, minimize convenience penalty (出行便利).
Stage 3: Fix convenience within epsilon, minimize cost.

If infeasible, runs a diagnostic pass to find minimal violated constraint set.
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ortools.sat.python import cp_model


def _configure(solver: "cp_model.CpSolver", time_limit_sec: float) -> None:
    """统一配置求解器：时间上限 + 多线程并行搜索。

    CP-SAT 是 CPU 密集型，num_search_workers 决定并行 worker 数。
    Lambda 的 vCPU 数随内存线性分配（10GB ≈ 6 vCPU），用 os.cpu_count()
    自适应拿满所有核心；至少 4，避免环境探测失败时退化为单线程。
    """
    solver.parameters.max_time_in_seconds = time_limit_sec
    solver.parameters.num_search_workers = max(4, os.cpu_count() or 4)



def _feasibility_status(
    constraints: list[ConstraintIR],
    resources: ResourceSet,
    time_limit_sec: float,
) -> bool | None:
    """Return True/False for feasible/infeasible, None when inconclusive."""
    try:
        ctx = compile_model(constraints, resources)
        solver = cp_model.CpSolver()
        _configure(solver, max(0.1, time_limit_sec))
        status = solver.solve(ctx.model)
    except Exception:
        return None
    if status == cp_model.INFEASIBLE:
        return False
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return True
    return None


def _find_minimal_conflict(
    constraints: list[ConstraintIR],
    resources: ResourceSet,
) -> tuple[list[ConstraintIR], bool]:
    """Find a deletion-minimal infeasible rule set within a bounded budget.

    This tests the same compiler used for the real solve, so it also detects
    constraints whose handler adds hard model restrictions despite a soft kind.
    The result is minimal by single-rule deletion, not necessarily unique.
    """
    core = list(constraints)
    budget = float(os.environ.get("INFEASIBILITY_DIAGNOSTIC_MAX_SEC", "30"))
    per_check = float(os.environ.get("INFEASIBILITY_DIAGNOSTIC_CHECK_SEC", "3"))
    deadline = time.monotonic() + max(0.1, budget)
    complete = True

    for candidate in list(core):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            complete = False
            break
        trial = [item for item in core if item is not candidate]
        status = _feasibility_status(
            trial, resources, min(max(0.1, per_check), remaining)
        )
        if status is None:
            complete = False
        elif status is False:
            core = trial
    return core, complete


def _find_candidate_conflicts(
    ctx: CompilerContext,
) -> tuple[list[str], dict[str, str]]:
    """Summarize blocked pairs and retain details per unit."""
    if not ctx.flight_pairs:
        summary = ["没有可供匹配的航班对"] if ctx.units else []
        return summary, {}

    pair_ids = [pair.id for pair in ctx.flight_pairs]
    details: dict[str, str] = {}
    rule_counts: dict[str, int] = {}
    for unit in ctx.units:
        pair_details = []
        blocked_pairs = 0
        for pair_id in pair_ids:
            reasons = ctx.candidate_failures.get((unit.id, pair_id), [])
            if not reasons:
                continue
            blocked_pairs += 1
            pair_details.append(f"{pair_id}[{'; '.join(reasons)}]")
            for reason in reasons:
                rule_id = reason.split("]", 1)[0].lstrip("[")
                rule_counts[rule_id] = rule_counts.get(rule_id, 0) + 1
        if blocked_pairs != len(pair_ids):
            continue
        details[unit.id] = (
            f"人员组 {unit.id}：{blocked_pairs}/{len(pair_ids)} 个航班对均被阻断；"
            + "；".join(pair_details)
        )

    if not details:
        return [], {}
    counts = "、".join(
        f"{rule}={count}次" for rule, count in sorted(rule_counts.items())
    )
    summary = (
        f"共有 {len(details)} 个人员组、每组 {len(pair_ids)} 个航班对均无可行候选；"
        f"阻断原因统计：{counts}。详情已按人员组和航班对写入不可行原因。"
    )
    return [summary], details
from .compiler import (
    CompilerContext,
    applicable_constraints,
    compile_model,
)
from .constraints import ConstraintIR, load_constraints
from .effective import (
    COST_CONFIRMED_WITHOUT,
    COST_OPTIMIZE,
    COST_UNRESOLVED,
    COST_WITHOUT_OBJECTIVE,
    EffectiveConfig,
    EffectiveConfigError,
    cents_to_amount,
    derive_effective_config,
    pair_cabin_cost,
)
from .resources import CABIN_NAMES, ResourceSet, filter_active_persons, load_resources


@dataclass
class Assignment:
    person_id: str
    flight_pair_id: str
    outbound_flight: str
    return_flight: str
    cabin: str
    port: str


@dataclass
class UnassignedPerson:
    """未分配到航班的人员:出现在结果中,航班/舱位为空。"""

    person_id: str
    unit_id: str
    # 候选被硬规则阻断的明细(全部或部分阻断均展示,按原因聚合);
    # 无任何阻断记录时为空串,由结果层写兜底文案(2026-12-30 审查应修-5)。
    reason: str = ""


@dataclass
class Solution:
    assignments: list[Assignment]
    convenience_score: int
    cost_score: int | float | None
    status: str  # "OPTIMAL", "FEASIBLE"
    cost_complete: bool = True
    cost_optimization: str = "optimized"
    cost_reason: str = ""
    unassigned: list[UnassignedPerson] = field(default_factory=list)
    # 阶段一(尽量分配)是否证到最优:超时只得 FEASIBLE 时为 False,
    # 结果报告据此标注「阶段一未证最优」(2026-12-30 审查建议-8)。
    headcount_optimal: bool = True


@dataclass
class InfeasibilityReport:
    violated_constraints: list[str]
    message: str
    reasons: list[str] = field(default_factory=list)
    core_constraints: list[ConstraintIR] = field(default_factory=list)
    core_diagnosis_complete: bool = False
    candidate_conflicts: list[str] = field(default_factory=list)
    candidate_conflict_details: dict[str, str] = field(default_factory=dict)


def solve(
    constraints: list[ConstraintIR],
    resources: ResourceSet,
    epsilon: int = 0,
    time_limit_sec: float = 90.0,
    effective_config: EffectiveConfig | None = None,
) -> Solution | InfeasibilityReport:
    """Run the lexicographic multi-stage solver.

    尽量分配口径:真两阶段词典序(2026-12-30 审查应修-1/2)——
    阶段一只最小化未分配人数(按 unit 人数计),固定其结果后
    阶段二再优化便利度,阶段三在人数与便利度不劣化的前提下压成本。
    不再依赖「1e6/人权重 > 便利度摆幅」的估算:大规模软罚下
    加权目标会出现「少分 1 人换便利度」的反常最优,真词典序不会。
    """
    config = effective_config or EffectiveConfig()
    effective_constraints = applicable_constraints(constraints, config)
    ctx = compile_model(effective_constraints, resources, config)

    model = ctx.model
    has_conv = len(ctx.convenience_penalties) > 0
    if has_conv:
        # total_conv 上界 = 各罚分项实际上界求和(编译器逐项记录),
        # 不硬编码,杜绝「罚分总和超上界 → 整模型误报不可行」。
        if len(ctx.convenience_penalty_bounds) == len(ctx.convenience_penalties):
            conv_ub = max(1, sum(ctx.convenience_penalty_bounds))
        else:
            # 防御:上界记录缺失时放大到不可达值,绝不因上界触顶误报。
            conv_ub = 10**15
        total_conv = model.new_int_var(0, conv_ub, "total_convenience")
        model.add(total_conv == sum(ctx.convenience_penalties))
    else:
        total_conv = None

    unit_sizes = [len(unit.person_ids) for unit in ctx.units]
    total_unassigned = model.new_int_var(0, max(1, sum(unit_sizes)), "total_unassigned")
    model.add(
        total_unassigned == sum(
            var * size for var, size in zip(ctx.unassigned, unit_sizes)
        )
    )

    # Stage 1: 只最小化未分配人数(词典序第一优先,不含便利度项)。
    model.minimize(total_unassigned)

    solver = cp_model.CpSolver()
    _configure(solver, time_limit_sec)
    status = solver.solve(model)

    if status == cp_model.INFEASIBLE:
        return _diagnose_infeasibility(ctx, effective_constraints, resources)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return InfeasibilityReport(
            violated_constraints=[],
            message=f"Solver returned status: {solver.status_name(status)}",
        )

    unassigned_score = int(solver.value(total_unassigned))

    # 完全无人可分的极端情形才按不可行提示;仍有可分配人员时正常出结果。
    if ctx.units and unassigned_score >= sum(unit_sizes):
        return _diagnose_zero_assignment(ctx, effective_constraints, resources)

    # Stage 2: 固定已分配人数(不得减少),再最小化便利度。
    model.add(total_unassigned <= unassigned_score)
    conv_score = 0
    conv_solver = solver
    conv_status = status
    if has_conv:
        conv_score = int(solver.value(total_conv))
        model.minimize(total_conv)
        conv_solver = cp_model.CpSolver()
        _configure(conv_solver, time_limit_sec)
        conv_status = conv_solver.solve(model)
        if conv_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            conv_score = int(conv_solver.value(total_conv))
            model.add(total_conv <= conv_score + epsilon)
        else:
            # 理论上不会发生(仅追加上界约束);回退阶段一解继续压成本。
            conv_solver = solver
            conv_status = status

    # Stage 3(成本):人数与便利度不劣化,再压成本。
    # 缺价时禁止构造部分成本目标,也绝不返回 0 元最优。
    cost_complete, cost_reason, cost_terms = _build_cost_model(ctx, config)
    has_cost = cost_complete and len(cost_terms) > 0
    if has_cost:
        total_cost = model.new_int_var(0, 1_000_000_000_000, "total_cost")
        model.add(total_cost == sum(cost_terms))
        model.minimize(total_cost)
    else:
        total_cost = None

    solver2 = cp_model.CpSolver()
    _configure(solver2, time_limit_sec)
    status2 = solver2.solve(model)

    final_solver = solver2 if status2 in (cp_model.OPTIMAL, cp_model.FEASIBLE) else conv_solver

    # Extract solution
    assignments = _extract_assignments(ctx, final_solver)
    unassigned_people = _extract_unassigned(ctx, final_solver)
    if not cost_complete:
        cost_val = None
    elif has_cost and status2 in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        cost_val = cents_to_amount(int(final_solver.value(total_cost)))
    else:
        cost_val = 0

    return Solution(
        assignments=assignments,
        convenience_score=conv_score,
        cost_score=cost_val,
        status="OPTIMAL" if status2 == cp_model.OPTIMAL else "FEASIBLE",
        headcount_optimal=status == cp_model.OPTIMAL,
        cost_complete=cost_complete,
        cost_optimization=(
            "optimized"
            if cost_complete
            else (
                "not_run_confirmed_without_cost"
                if config.cost_mode == COST_CONFIRMED_WITHOUT
                else COST_WITHOUT_OBJECTIVE
            )
        ),
        cost_reason=cost_reason,
        unassigned=unassigned_people,
    )


def _build_cost_model(
    ctx: CompilerContext,
    config: EffectiveConfig,
) -> tuple[bool, str, list]:
    """按完整 Itinerary 实际 Leg/舱位构造整数分成本目标。

    返回 (cost_complete, reason, terms)。只有所有启用 Pair/舱位成本都完整时
    才构造目标;任一缺失即整体关闭成本优化,不产生部分成本偏好。
    """
    if config.cost_mode == COST_UNRESOLVED:
        raise EffectiveConfigError(config.cost_reason or "缺价模式未确认,禁止求解")
    if config.cost_mode in {COST_WITHOUT_OBJECTIVE, COST_CONFIRMED_WITHOUT}:
        return False, config.cost_reason or "未执行成本优化", []
    if config.cost_mode != COST_OPTIMIZE:
        raise EffectiveConfigError(f"未知成本模式:{config.cost_mode}")
    if ctx.resources is None or ctx.leg_view is None:
        return False, "缺少资源/物理航段视图,未执行成本优化", []

    enabled: dict[int, set[str]] = {}
    for (person_id, pi, cabin) in ctx.cabin_x:
        if (person_id, pi, cabin) in ctx.disabled_cabins:
            continue
        enabled.setdefault(pi, set()).add(cabin)

    costs: dict[tuple[int, str], int] = {}
    missing: list[str] = []
    for pi, cabins in sorted(enabled.items()):
        pair = ctx.flight_pairs[pi]
        for cabin in sorted(cabins):
            total, reason = pair_cabin_cost(
                ctx.leg_view, ctx.resources, pair, cabin
            )
            if total is None:
                missing.append(reason or f"{pair.id}/{cabin} 缺价")
            else:
                costs[(pi, cabin)] = total

    if missing:
        reason = "；".join(missing[:6])
        if config.require_complete_prices:
            raise EffectiveConfigError(f"已确认补齐价格,但资源仍不完整:{reason}")
        return False, reason, []

    terms = []
    for (person_id, pi, cabin), var in ctx.cabin_x.items():
        if (person_id, pi, cabin) in ctx.disabled_cabins:
            continue
        cost = costs.get((pi, cabin))
        if cost is None:
            # 启用舱位已在上方检查,理论上不会发生。
            return False, f"缺少成本:{ctx.flight_pairs[pi].id}/{cabin}", []
        if cost:
            terms.append(var * cost)
    return True, "", terms


def _extract_assignments(ctx: CompilerContext, solver) -> list[Assignment]:
    """Read the solution, including each person's actual cabin."""
    assignments = []
    for ui, u in enumerate(ctx.units):
        chosen_pi = None
        for pi in range(len(ctx.flight_pairs)):
            if solver.value(ctx.x[ui][pi]):
                chosen_pi = pi
                break
        if chosen_pi is None:
            continue
        pair = ctx.flight_pairs[chosen_pi]
        port = ctx.pair_port.get(chosen_pi, "")
        for pid in u.person_ids:
            cabin = next(
                (
                    value
                    for value in CABIN_NAMES
                    if (pid, chosen_pi, value) in ctx.cabin_x
                    and solver.value(ctx.cabin_x[(pid, chosen_pi, value)])
                ),
                None,
            )
            if cabin is None:
                # 已分配人员必有一个舱位变量取 1;取不到说明模型提取出错,
                # 显式报错,不再静默兜底 "Y" 掩盖(2026-12-30 审查建议-9)。
                raise RuntimeError(
                    f"解提取失败:人员 {pid} 已分配航班对 {pair.id},"
                    "但所有舱位变量均未取值"
                )
            assignments.append(
                Assignment(
                    person_id=pid,
                    flight_pair_id=pair.id,
                    outbound_flight=pair.attrs.get("outbound", ""),
                    return_flight=pair.attrs.get("return", ""),
                    cabin=cabin,
                    port=port,
                )
            )
    return assignments


def _unit_blocked_reason(
    ctx: CompilerContext, unit: "Unit", pair_ids: list[str]
) -> str:
    """汇总该 unit 的候选阻断明细;无任何阻断记录时返回空串(走兜底文案)。

    全部候选被阻断:逐类原因+影响候选数;部分候选被阻断:同样给出
    阻断明细并注明其余候选因机位不足未能分配(1224 核验口径:
    未分配原因列要能看到真实阻断明细)。
    """
    if not pair_ids:
        return ""
    by_reason: dict[str, list[str]] = {}
    for pair_id in pair_ids:
        reasons = ctx.candidate_failures.get((unit.id, pair_id), [])
        if reasons:
            by_reason.setdefault("; ".join(reasons), []).append(pair_id)
    if not by_reason:
        return ""
    parts = [
        f"{reason}({len(pairs)} 个候选:{', '.join(pairs)})"
        for reason, pairs in by_reason.items()
    ]
    blocked_count = sum(len(pairs) for pairs in by_reason.values())
    if blocked_count == len(pair_ids):
        return (
            f"{blocked_count}/{len(pair_ids)} 个候选航班对均被硬规则阻断:"
            + "；".join(parts)
        )
    return (
        f"{blocked_count}/{len(pair_ids)} 个候选航班对被硬规则阻断:"
        + "；".join(parts)
        + "；其余候选因机位不足未能分配"
    )


def _extract_unassigned(ctx: CompilerContext, solver) -> list[UnassignedPerson]:
    """按 unassigned 指示变量收集未分配人员(按 unit 人数展开)。

    候选有阻断记录的 unit 把编译期 candidate_failures 明细带进 reason
    (2026-12-30 审查应修-5,原因列不再是恒为兜底文案的死链)。
    """
    pair_ids = [pair.id for pair in ctx.flight_pairs]
    people: list[UnassignedPerson] = []
    for ui, unit in enumerate(ctx.units):
        if ui >= len(ctx.unassigned) or not solver.value(ctx.unassigned[ui]):
            continue
        reason = _unit_blocked_reason(ctx, unit, pair_ids)
        for pid in unit.person_ids:
            people.append(
                UnassignedPerson(person_id=pid, unit_id=unit.id, reason=reason)
            )
    return people


def _diagnose_zero_assignment(
    ctx: CompilerContext,
    constraints: list[ConstraintIR],
    resources: ResourceSet,
) -> InfeasibilityReport:
    """完全无人可分的极端情形:保留不可行提示,附候选阻断诊断。

    模型在尽量分配口径下恒可行,不再做最小冲突集删除诊断
    (删除任何规则后模型仍可行,诊断失去意义)。
    """
    hard_constraints = [c for c in constraints if c.kind.value == "hard"]
    active = filter_active_persons(resources.persons)
    cabin_demand = {cabin: 0 for cabin in CABIN_NAMES}
    for unit in ctx.units:
        for cabin, count in unit.cabin_demand.items():
            cabin_demand[cabin] += count

    candidate_conflicts, candidate_conflict_details = _find_candidate_conflicts(ctx)
    message = "当前规则与资源下没有可分配的人员,未生成任何有效分配。"
    reasons = [message]
    reasons.extend(candidate_conflicts)
    reasons.append(
        "涉及硬规则：" + "、".join(c.id for c in hard_constraints)
    )
    reasons.append(
        "数据摘要：可排班人数="
        f"{len(active)}，舱位需求 F/C/Y="
        f"{cabin_demand['F']}/{cabin_demand['C']}/{cabin_demand['Y']}。"
    )
    reasons.append(
        "请优先人工核对上述硬规则之间的组合关系、舱位限制和机位比例限制；"
        "系统不会自动放宽或改写规则。"
    )
    return InfeasibilityReport(
        violated_constraints=[c.id for c in hard_constraints],
        message=message,
        reasons=reasons,
        core_constraints=[],
        core_diagnosis_complete=False,
        candidate_conflicts=candidate_conflicts,
        candidate_conflict_details=candidate_conflict_details,
    )


def _diagnose_infeasibility(
    ctx: CompilerContext,
    constraints: list[ConstraintIR],
    resources: ResourceSet,
) -> InfeasibilityReport:
    """Diagnose a deletion-minimal set of rules that keeps the model infeasible."""
    hard_constraints = [c for c in constraints if c.kind.value == "hard"]
    active = filter_active_persons(resources.persons)
    cabin_demand = {cabin: 0 for cabin in CABIN_NAMES}
    for unit in ctx.units:
        for cabin, count in unit.cabin_demand.items():
            cabin_demand[cabin] += count

    candidate_conflicts, candidate_conflict_details = _find_candidate_conflicts(ctx)
    core_constraints, diagnosis_complete = _find_minimal_conflict(
        constraints, resources
    )
    reasons = ["模型不可行，未生成任何有效分配。"]
    reasons.extend(candidate_conflicts)
    reasons.append(
        "涉及硬规则：" + "、".join(c.id for c in hard_constraints)
    )
    reasons.append(
        "数据摘要：可排班人数="
        f"{len(active)}，舱位需求 F/C/Y="
        f"{cabin_demand['F']}/{cabin_demand['C']}/{cabin_demand['Y']}。"
    )
    reasons.append(
        "请优先人工核对上述硬规则之间的组合关系、舱位限制和机位比例限制；"
        "系统不会自动放宽或改写规则。"
    )
    return InfeasibilityReport(
        violated_constraints=[c.id for c in hard_constraints],
        message="模型不可行，未生成任何有效分配。",
        reasons=reasons,
        core_constraints=core_constraints,
        core_diagnosis_complete=diagnosis_complete,
        candidate_conflicts=candidate_conflicts,
        candidate_conflict_details=candidate_conflict_details,
    )


def solve_from_session(session_dir: str | Path) -> dict:
    """Load constraints+resources from a session directory, solve, return result dict."""
    session_dir = Path(session_dir)
    constraints = load_constraints(session_dir / "constraints.json")
    resources = load_resources(session_dir / "resources.json")

    effective_config = None
    report_path = session_dir / "preflight_report.json"
    if report_path.exists():
        from .preflight import assert_gate_open, new_confirmation_store

        report = json.loads(report_path.read_text(encoding="utf-8"))
        confirmations_path = session_dir / "preflight_confirmations.json"
        if confirmations_path.exists():
            store = json.loads(confirmations_path.read_text(encoding="utf-8"))
        else:
            store = new_confirmation_store(report.get("file_version", ""))
        assert_gate_open(report, store)
        effective_config = derive_effective_config(report, store)
        if effective_config.cost_mode == COST_UNRESOLVED:
            raise ValueError(effective_config.cost_reason or "缺价模式未确认,禁止求解")

    result = solve(
        constraints,
        resources,
        effective_config=effective_config,
    )

    if isinstance(result, Solution):
        return {
            "status": result.status,
            "headcount_optimal": result.headcount_optimal,
            "convenience_score": result.convenience_score,
            "cost_score": result.cost_score,
            "cost_complete": result.cost_complete,
            "cost_optimization": result.cost_optimization,
            "cost_reason": result.cost_reason,
            "num_assigned": len(result.assignments),
            "num_unassigned": len(result.unassigned),
            "unassigned": [
                {"person_id": u.person_id, "unit_id": u.unit_id,
                 "reason": u.reason}
                for u in result.unassigned
            ],
            "assignments": [
                {
                    "person_id": a.person_id,
                    "flight_pair": a.flight_pair_id,
                    "outbound": a.outbound_flight,
                    "return": a.return_flight,
                    "cabin": a.cabin,
                    "port": a.port,
                }
                for a in result.assignments
            ],
        }
    else:
        return {
            "status": "INFEASIBLE",
            "message": result.message,
            "violated": result.violated_constraints,
            "reasons": result.reasons,
        }


if __name__ == "__main__":
    session = sys.argv[1] if len(sys.argv) > 1 else "sessions/_demo"
    result = solve_from_session(session)
    print(json.dumps(result, ensure_ascii=False, indent=2)[:3000])
    if result["status"] != "INFEASIBLE":
        print(f"\n--- Assigned {result['num_assigned']} people, "
              f"convenience={result['convenience_score']}, cost={result['cost_score']}")
