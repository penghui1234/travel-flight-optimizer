# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Write solution and statistics to CSV files."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from .constraints import ConstraintIR, ConstraintType
from .resources import CABIN_NAMES, ResourceSet, allowed_cabins, cabin_rank, filter_active_persons, resolve_cabin, load_resources
from .solver import Assignment, InfeasibilityReport, Solution


def _rule_ref(constraint: ConstraintIR) -> str:
    return constraint.type.value


def _minutes(value: Any) -> int | None:
    parts = str(value or "").strip().split("+", 1)[0].split(":")
    try:
        return int(parts[0]) * 60 + int(parts[1]) if len(parts) > 1 else int(parts[0]) * 60
    except (ValueError, IndexError):
        return None


def _normalise_port(value: Any) -> str:
    text = str(value or "")
    return text.split("(", 1)[0] if "(" in text else text


def _evaluate_rule(
    assignment: Assignment,
    constraint: ConstraintIR,
    person_attrs: dict[str, dict[str, Any]],
    flight_attrs: dict[str, dict[str, Any]],
    pair_attrs: dict[str, dict[str, Any]],
    assignments_by_person: dict[str, Assignment],
    usage: dict[tuple[str, str], int],
    connections: list[dict[str, Any]],
) -> bool | None:
    """Evaluate only semantics implemented by the compiler; None means unknown."""
    attrs = person_attrs.get(assignment.person_id, {})
    pair = pair_attrs.get(assignment.flight_pair_id, {})
    outbound = flight_attrs.get(assignment.outbound_flight, {})
    ret = flight_attrs.get(assignment.return_flight, {})
    ctype = constraint.type
    params = constraint.params or {}

    if ctype == ConstraintType.MUST_ATTEND:
        return attrs.get("出席意向") == "出席" and attrs.get("国际交通") == "公司安排"

    if ctype == ConstraintType.CABIN_ELIGIBILITY:
        mapping = params.get("mapping")
        class _Person:
            def __init__(self, values): self.attrs = values
        try:
            return assignment.cabin in allowed_cabins(_Person(attrs), mapping)
        except ValueError:
            return False

    if ctype == ConstraintType.CABIN_MIN:
        condition = params.get("if", {})
        levels = condition.get("职级", []) if isinstance(condition, dict) else []
        if levels and attrs.get("职级") not in levels:
            return None
        minimum = params.get("min_cabin")
        if not minimum:
            return None
        return cabin_rank(assignment.cabin) <= cabin_rank(minimum)

    if ctype == ConstraintType.SAME_GROUP_SAME_ASSIGNMENT:
        group = attrs.get("户籍号", assignment.person_id)
        members = [pid for pid, values in person_attrs.items()
                   if values.get("户籍号", pid) == group]
        pairs = {assignments_by_person[pid].flight_pair_id for pid in members
                 if pid in assignments_by_person}
        return len(pairs) == 1

    if ctype == ConstraintType.SAME_GROUP_SAME_FIELD:
        group_by = params.get("group_by", "属地城市")
        group_value = attrs.get(group_by, "")
        members = [pid for pid, values in person_attrs.items()
                   if values.get(group_by, "") == group_value]
        ports = {assignments_by_person[pid].port for pid in members
                 if pid in assignments_by_person}
        return len(ports) == 1

    if ctype in {ConstraintType.CAPACITY, ConstraintType.CAPACITY_RATIO}:
        for fid, fattrs in ((assignment.outbound_flight, outbound), (assignment.return_flight, ret)):
            capacity = fattrs.get("总机位", {}).get(assignment.cabin)
            if not isinstance(capacity, (int, float)) or capacity <= 0:
                return None
            limit = capacity
            if ctype == ConstraintType.CAPACITY_RATIO:
                ratio = params.get("max_ratio")
                if not isinstance(ratio, (int, float)):
                    return None
                limit = int(capacity * ratio)
            if usage.get((fid, assignment.cabin), 0) > limit:
                return False
        return True

    if ctype == ConstraintType.POOL_CAPACITY_WITH_TOLERANCE:
        out_port = _normalise_port(outbound.get("口岸", ""))
        batch = outbound.get("批次", 0)
        pool_flights = [
            (fid, fattrs) for fid, fattrs in flight_attrs.items()
            if fattrs.get("方向") == "去程"
            and _normalise_port(fattrs.get("口岸", "")) == out_port
            and fattrs.get("批次", 0) == batch
        ]
        if not pool_flights:
            return None
        total_capacity = sum(
            fattrs.get("总机位", {}).get(assignment.cabin, 0)
            for _, fattrs in pool_flights
        )
        tolerance = params.get("tolerance", 10)
        if not isinstance(tolerance, (int, float)):
            return None
        used = sum(usage.get((fid, assignment.cabin), 0) for fid, _ in pool_flights)
        return used <= total_capacity + tolerance

    if ctype == ConstraintType.FORBIDDEN_FOR_SUBSET:
        exception = params.get("exception", {}).get("属地城市_in", [])
        is_lcc = bool(outbound.get("是否廉航"))
        if attrs.get("属地城市") in exception:
            return None
        return not is_lcc

    if ctype == ConstraintType.PREFER_MATCH:
        preference = str(params.get("prefer", ""))
        if "口岸城市=属地城市" in preference:
            return bool(assignment.port) and assignment.port == attrs.get("属地城市", "")
        if "同属地城市尽量同航班" in preference:
            city = attrs.get("属地城市", "")
            members = [pid for pid, values in person_attrs.items()
                       if values.get("属地城市", "") == city]
            pairs = {assignments_by_person[pid].flight_pair_id for pid in members
                     if pid in assignments_by_person}
            return len(pairs) == 1
        return None

    if ctype == ConstraintType.PREFER_ATTR_WINDOW:
        direction = params.get("direction", "去程")
        field = params.get("field", "抵达")
        window = params.get("window", [])
        if not isinstance(window, list) or len(window) != 2:
            return None
        fid = assignment.outbound_flight if direction == "去程" else assignment.return_flight
        value = _minutes(flight_attrs.get(fid, {}).get(field, ""))
        low, high = _minutes(window[0]), _minutes(window[1])
        if value is None or low is None or high is None:
            return None
        return low <= value <= high

    if ctype == ConstraintType.LINKED_ASSIGNMENT:
        if "员工" not in str(attrs.get("身份", "")):
            return None
        link_field = params.get("link_field", "属地城市")
        fallback_field = params.get("fallback_field", "城市群")
        targets = [pid for pid, values in person_attrs.items()
                   if "ABO" in str(values.get("身份", ""))
                   and values.get(link_field, "") == attrs.get(link_field, "")]
        if not targets:
            targets = [pid for pid, values in person_attrs.items()
                       if "ABO" in str(values.get("身份", ""))
                       and values.get(fallback_field, "") == attrs.get(fallback_field, "")]
        if not targets:
            return None
        return any(
            assignments_by_person.get(pid, Assignment("", "", "", "", "", "")).flight_pair_id
            == assignment.flight_pair_id
            for pid in targets
        )

    if ctype in {
        ConstraintType.NEAREST_PORT,
        ConstraintType.CONNECTION_REQUIRED,
        ConstraintType.AVOID_BACKTRACKING,
    }:
        city = attrs.get("属地城市", "")
        port = _normalise_port(outbound.get("口岸", ""))
        if ctype == ConstraintType.CONNECTION_REQUIRED and _normalise_port(city) == port:
            return True
        options = [
            item for item in connections
            if item.get("出发") == city
            and _normalise_port(item.get("口岸", "")) == port
        ]
        if ctype == ConstraintType.CONNECTION_REQUIRED:
            return bool(options)
        if not options:
            return None
        if ctype == ConstraintType.AVOID_BACKTRACKING:
            return not all(item.get("是否倒飞") is True for item in options)
        metric = params.get("metric", "价格")
        def value(item):
            if metric == "耗时":
                return item.get("耗时")
            if metric == "综合":
                price = item.get("价格")
                duration = item.get("耗时")
                if not isinstance(price, (int, float)) or not isinstance(duration, (int, float)):
                    return None
                return float(price) + float(duration) * 100
            return item.get("价格")
        chosen_values = [float(value(item)) for item in options if isinstance(value(item), (int, float))]
        if not chosen_values:
            return None
        chosen_value = min(chosen_values)
        all_values = []
        for item in connections:
            if item.get("出发") != city:
                continue
            item_value = value(item)
            if isinstance(item_value, (int, float)):
                all_values.append(float(item_value))
        return chosen_value <= min(all_values) if all_values else None

    if ctype == ConstraintType.Y_ONLY_PORT_FALLBACK:
        port_caps: dict[str, dict[str, float]] = {}
        for fattrs in flight_attrs.values():
            port = _normalise_port(fattrs.get("口岸", ""))
            caps = port_caps.setdefault(port, {"F": 0, "C": 0, "Y": 0})
            for cabin in CABIN_NAMES:
                caps[cabin] += fattrs.get("总机位", {}).get(cabin, 0)
        y_only = {
            port for port, caps in port_caps.items()
            if caps["Y"] > 0 and caps["F"] == 0 and caps["C"] == 0
        }
        if not y_only:
            return None
        return _normalise_port(assignment.port) in y_only

    return None


def build_rule_evidence(
    solution: Solution,
    resources: ResourceSet,
    constraints: list[ConstraintIR] | None,
    constraints_source: str,
) -> dict[str, dict[str, str]]:
    """Build evidence only from constraints actually passed to the solver."""
    empty = {
        a.person_id: {
            "matched": "",
            "failed": "",
            "unknown": "",
        }
        for a in solution.assignments
    }
    if not constraints:
        return empty

    person_attrs = {p.id: p.attrs for p in resources.persons}
    flight_attrs = {f.id: f.attrs for f in resources.flights}
    pair_attrs = {p.id: p.attrs for p in resources.flight_pairs}
    connection_attrs = [c.attrs for c in resources.connections]
    assignments_by_person = {a.person_id: a for a in solution.assignments}
    usage: dict[tuple[str, str], int] = {}
    for a in solution.assignments:
        usage[(a.outbound_flight, a.cabin)] = usage.get((a.outbound_flight, a.cabin), 0) + 1
        usage[(a.return_flight, a.cabin)] = usage.get((a.return_flight, a.cabin), 0) + 1

    for assignment in solution.assignments:
        result = empty[assignment.person_id]
        if constraints_source != "核对后的启用规则":
            result["unknown"] = "；".join(_rule_ref(c) for c in constraints)
            continue
        matched, failed, unknown = [], [], []
        for constraint in constraints:
            verdict = _evaluate_rule(
                assignment, constraint, person_attrs, flight_attrs, pair_attrs,
                assignments_by_person, usage, connection_attrs,
            )
            if verdict is True:
                matched.append(_rule_ref(constraint))
            elif verdict is False:
                failed.append(_rule_ref(constraint))
            else:
                unknown.append(_rule_ref(constraint))
        result["matched"] = "；".join(matched)
        result["failed"] = "；".join(failed)
        result["unknown"] = "；".join(unknown)
    return empty


def write_infeasible_solution_csv(
    report: InfeasibilityReport,
    resources: ResourceSet,
    path: Path,
) -> None:
    """Write one row per active person when no feasible assignment exists."""
    core_constraints = getattr(report, "core_constraints", [])
    candidate_conflicts = getattr(report, "candidate_conflicts", [])
    candidate_conflict_details = getattr(report, "candidate_conflict_details", {})
    if candidate_conflicts:
        summary_text = "核心冲突摘要：" + "；".join(candidate_conflicts)
    elif core_constraints:
        prefix = "核心冲突规则（最小不可行集合）：" if report.core_diagnosis_complete else "核心冲突规则（诊断未完成，当前候选集合）："
        summary_text = prefix + "；".join(_rule_ref(c) for c in core_constraints)
    elif report.violated_constraints:
        summary_text = "核心冲突规则（诊断未完成）：" + "、".join(report.violated_constraints)
    else:
        summary_text = report.message
    rows = []
    for person in filter_active_persons(resources.persons):
        attrs = person.attrs
        unit_key = str(attrs.get("户籍号", ""))
        reason_text = candidate_conflict_details.get(unit_key, summary_text)
        rows.append({
            "人员ID": person.id,
            "城市群": attrs.get("城市群", ""),
            "属地城市": attrs.get("属地城市", ""),
            "户籍号": attrs.get("户籍号", ""),
            "性质": attrs.get("性质", ""),
            "身份": attrs.get("身份", ""),
            "职级": attrs.get("职级", ""),
            "批次": attrs.get("批次", ""),
            "口岸": "",
            "舱位": resolve_cabin(person),
            "去程航班": "",
            "去程航司": "",
            "去程起飞": "",
            "去程抵达": "",
            "回程航班": "",
            "回程航司": "",
            "回程起飞": "",
            "回程抵达": "",
            "去程票价": 0,
            "去程税费": 0,
            "回程票价": 0,
            "回程税费": 0,
            "总费用": 0,
            "规则来源": "不可行模型（未生成分配）",
            "对应规则依据": "",
            "规则校验未通过": "未生成有效分配；详见不可行原因",
            "未自动判定规则": "不可行候选明细已写入不可行原因",
            "求解状态": "INFEASIBLE",
            "不可行原因": reason_text,
        })

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        fieldnames = list(rows[0].keys()) if rows else ["求解状态", "不可行原因"]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def write_solution_csv(
    solution: Solution,
    resources: ResourceSet,
    path: Path,
    constraints: list[ConstraintIR] | None = None,
    constraints_source: str = "未提供核对规则",
) -> None:
    """Write per-person assignment CSV with evidence from active constraints."""
    evidence = build_rule_evidence(solution, resources, constraints, constraints_source)
    person_attrs = {p.id: p.attrs for p in resources.persons}
    flight_attrs = {f.id: f.attrs for f in resources.flights}

    rows = []
    for a in solution.assignments:
        pa = person_attrs.get(a.person_id, {})
        ob = flight_attrs.get(a.outbound_flight, {})
        rt = flight_attrs.get(a.return_flight, {})

        price = ob.get("团队票价", {}).get(a.cabin, 0)
        tax = ob.get("税费", 0)
        price_rt = rt.get("团队票价", {}).get(a.cabin, 0)
        tax_rt = rt.get("税费", 0)

        rows.append({
            "人员ID": a.person_id,
            "城市群": pa.get("城市群", ""),
            "属地城市": pa.get("属地城市", ""),
            "户籍号": pa.get("户籍号", ""),
            "性质": pa.get("性质", ""),
            "身份": pa.get("身份", ""),
            "职级": pa.get("职级", ""),
            "批次": pa.get("批次", ""),
            "口岸": a.port,
            "舱位": a.cabin,
            "去程航班": a.outbound_flight,
            "去程航司": ob.get("航司", ""),
            "去程起飞": ob.get("起飞", ""),
            "去程抵达": ob.get("抵达", ""),
            "回程航班": a.return_flight,
            "回程航司": rt.get("航司", ""),
            "回程起飞": rt.get("起飞", ""),
            "回程抵达": rt.get("抵达", ""),
            "去程票价": price,
            "去程税费": tax,
            "回程票价": price_rt,
            "回程税费": tax_rt,
            "总费用": price + tax + price_rt + tax_rt,
            "规则来源": constraints_source,
            "对应规则依据": evidence.get(a.person_id, {}).get("matched", ""),
            "规则校验未通过": evidence.get(a.person_id, {}).get("failed", ""),
            "未自动判定规则": evidence.get(a.person_id, {}).get("unknown", ""),
        })

    rows.sort(key=lambda r: (r["口岸"], r["去程航班"], r["舱位"], r["人员ID"]))

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else [])
        writer.writeheader()
        writer.writerows(rows)


def write_stats_csv(
    solution: Solution,
    resources: ResourceSet,
    path: Path,
) -> None:
    """Write per-flight seat statistics CSV."""
    flight_attrs = {f.id: f.attrs for f in resources.flights}

    # Count assignments per flight per cabin
    usage: dict[str, dict[str, int]] = {}
    for a in solution.assignments:
        for fid in [a.outbound_flight, a.return_flight]:
            if fid not in usage:
                usage[fid] = {"F": 0, "C": 0, "Y": 0}
            usage[fid][a.cabin] += 1

    rows = []
    for f in resources.flights:
        fid = f.id
        fa = f.attrs
        caps = fa.get("总机位", {})
        used = usage.get(fid, {"F": 0, "C": 0, "Y": 0})
        row = {
            "航班号": fid,
            "航司": fa.get("航司", ""),
            "口岸": fa.get("口岸", ""),
            "方向": fa.get("方向", ""),
            "日期": fa.get("日期", ""),
            "起飞": fa.get("起飞", ""),
            "抵达": fa.get("抵达", ""),
        }
        for cabin in CABIN_NAMES:
            cap = caps.get(cabin, 0)
            u = used.get(cabin, 0)
            row[f"{cabin}舱总机位"] = cap
            row[f"{cabin}舱已分配"] = u
            row[f"{cabin}舱剩余"] = cap - u
            row[f"{cabin}舱缺口"] = max(0, u - cap)
        rows.append(row)

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else [])
        writer.writeheader()
        writer.writerows(rows)
