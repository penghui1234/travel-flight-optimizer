# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""CP-SAT solver with lexicographic two-stage optimization.

Stage 1: Minimize convenience penalty (出行便利).
Stage 2: Fix convenience within epsilon, minimize cost.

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
from .compiler import CompilerContext, compile_model
from .constraints import ConstraintIR, load_constraints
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
class Solution:
    assignments: list[Assignment]
    convenience_score: int
    cost_score: int
    status: str  # "OPTIMAL", "FEASIBLE"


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
) -> Solution | InfeasibilityReport:
    """Run the two-stage solver."""
    ctx = compile_model(constraints, resources)

    # Stage 1: minimize convenience penalties
    model = ctx.model
    has_conv = len(ctx.convenience_penalties) > 0
    if has_conv:
        total_conv = model.new_int_var(0, 10_000_000, "total_convenience")
        model.add(total_conv == sum(ctx.convenience_penalties))
        model.minimize(total_conv)
    else:
        total_conv = None
        has_conv = False

    solver = cp_model.CpSolver()
    _configure(solver, time_limit_sec)
    status = solver.solve(model)

    if status == cp_model.INFEASIBLE:
        return _diagnose_infeasibility(ctx, constraints, resources)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return InfeasibilityReport(
            violated_constraints=[],
            message=f"Solver returned status: {solver.status_name(status)}",
        )

    conv_score = int(solver.value(total_conv)) if has_conv else 0

    # Stage 2: fix convenience, minimize cost
    if has_conv:
        model.add(total_conv <= conv_score + epsilon)

    # Build cost objective
    cost_obj = _build_cost_objective(ctx, solver)
    has_cost = len(cost_obj) > 0 if cost_obj else False
    if has_cost:
        total_cost = model.new_int_var(0, 100_000_000, "total_cost")
        model.add(total_cost == sum(cost_obj))
        model.minimize(total_cost)
    else:
        total_cost = None

    solver2 = cp_model.CpSolver()
    _configure(solver2, time_limit_sec)
    status2 = solver2.solve(model)

    final_solver = solver2 if status2 in (cp_model.OPTIMAL, cp_model.FEASIBLE) else solver

    # Extract solution
    assignments = _extract_assignments(ctx, final_solver)
    cost_val = int(final_solver.value(total_cost)) if has_cost and status2 in (cp_model.OPTIMAL, cp_model.FEASIBLE) else 0

    return Solution(
        assignments=assignments,
        convenience_score=conv_score,
        cost_score=cost_val,
        status="OPTIMAL" if status2 == cp_model.OPTIMAL else "FEASIBLE",
    )


def _build_cost_objective(ctx: CompilerContext, prev_solver) -> list:
    """Build cost terms from each person's actual cabin assignment."""
    terms = []
    for person_id in ctx.person_by_id:
        for pi, pair in enumerate(ctx.flight_pairs):
            ob_id = pair.attrs.get("outbound", "")
            rt_id = pair.attrs.get("return", "")
            f_ob = ctx.flight_by_id.get(ob_id)
            f_rt = ctx.flight_by_id.get(rt_id)
            if not f_ob:
                continue
            for cabin in CABIN_NAMES:
                cabin_var = ctx.cabin_x.get((person_id, pi, cabin))
                if cabin_var is None:
                    continue
                price_ob = f_ob.attrs.get("团队票价", {}).get(cabin, 0)
                tax_ob = f_ob.attrs.get("税费", 0)
                price_rt = f_rt.attrs.get("团队票价", {}).get(cabin, 0) if f_rt else 0
                tax_rt = f_rt.attrs.get("税费", 0) if f_rt else 0
                unit_cost = price_ob + tax_ob + price_rt + tax_rt
                if unit_cost > 0:
                    terms.append(cabin_var * int(round(unit_cost)))
    return terms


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
                "Y",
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
    result = solve(constraints, resources)

    if isinstance(result, Solution):
        return {
            "status": result.status,
            "convenience_score": result.convenience_score,
            "cost_score": result.cost_score,
            "num_assigned": len(result.assignments),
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
