# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Write solution and statistics to CSV files."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from .constraints import ConstraintIR, ConstraintType
from .effective import (
    EffectiveConfig,
    EffectiveLegView,
    build_effective_leg_view,
    format_cents,
    itinerary_cabin_cost_parts,
    pair_cabin_cost,
)
from .execution import CAPACITY_RESERVED_PLUS_EXTRA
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
    view: EffectiveLegView | None = None,
    effective_config: EffectiveConfig | None = None,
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
        if view is not None:
            physical_ids = (
                view.flight_legs.get(assignment.outbound_flight, [])
                + view.flight_legs.get(assignment.return_flight, [])
            )
            if not physical_ids:
                return None
            for physical_id in physical_ids:
                physical = view.by_id.get(physical_id)
                if physical is None:
                    return None
                capacity = physical.capacities.get(assignment.cabin)
                if capacity is None:
                    return None
                if physical.legacy_projected and capacity <= 0:
                    continue
                limit = capacity
                if ctype == ConstraintType.CAPACITY_RATIO:
                    ratio = params.get("max_ratio")
                    if not isinstance(ratio, (int, float)):
                        return None
                    limit = int(capacity * ratio)
                if usage.get((physical_id, assignment.cabin), 0) > limit:
                    return False
            return True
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
        customer_formula = bool(
            effective_config is not None
            and effective_config.capacity_basis == CAPACITY_RESERVED_PLUS_EXTRA
        )
        out_port = _normalise_port(outbound.get("口岸", ""))
        default_batch = (
            effective_config.batch_default
            if customer_formula and effective_config is not None else 0
        )
        batch = outbound.get("批次", default_batch)
        if batch is None:
            batch = default_batch
        pool_physical: list[str] = []
        for fid, fattrs in flight_attrs.items():
            # 与编译器 _handle_pool_capacity_with_tolerance 同分组:
            # (口岸, 批次) 全方向聚池,去程回程同一池(2026-12-28 口径修订)。
            if _normalise_port(fattrs.get("口岸", "")) != out_port:
                continue
            member_batch = fattrs.get("批次", default_batch)
            if member_batch is None:
                member_batch = default_batch
            if member_batch != batch:
                continue
            if view is not None:
                for physical_id in view.flight_legs.get(fid, []):
                    if physical_id not in pool_physical:
                        pool_physical.append(physical_id)
            elif fid not in pool_physical:
                pool_physical.append(fid)
        if not pool_physical:
            return None
        total_capacity = 0
        for physical_id in pool_physical:
            if view is not None:
                capacity = view.by_id[physical_id].capacities.get(assignment.cabin)
            else:
                capacity = flight_attrs.get(physical_id, {}).get("总机位", {}).get(
                    assignment.cabin, 0
                )
            if capacity is None:
                return None
            total_capacity += capacity
        tolerance = params.get("tolerance", 10)
        if not isinstance(tolerance, (int, float)):
            return None
        if customer_formula and view is not None:
            airlines = {
                str(view.by_id[pid].attrs.get("航司") or "").strip()
                for pid in pool_physical
            }
            airlines.discard("")
            scope = (
                effective_config.capacity_flex_scope
                if effective_config is not None else "multi_airline_only"
            )
            tolerance = (
                tolerance
                if scope == "all_same_port_batch" or len(airlines) >= 2 else 0
            )
        used = sum(usage.get((physical_id, assignment.cabin), 0) for physical_id in pool_physical)
        return used <= total_capacity + tolerance

    if ctype == ConstraintType.FORBIDDEN_FOR_SUBSET:
        exception = params.get("exception", {}).get("属地城市_in", [])
        if view is not None:
            lcc_values = []
            for fid in (assignment.outbound_flight, assignment.return_flight):
                for physical_id in view.flight_legs.get(fid, []):
                    physical = view.by_id.get(physical_id)
                    if physical is None:
                        continue
                    value = physical.attrs.get("是否廉航")
                    if value is None:
                        value = flight_attrs.get(fid, {}).get("是否含廉航")
                    lcc_values.append(value)
            if any(value is True for value in lcc_values):
                is_lcc = True
            elif any(value is None for value in lcc_values):
                is_lcc = None
            else:
                is_lcc = False
        else:
            is_lcc = bool(outbound.get("是否廉航"))
        if attrs.get("属地城市") in exception:
            return None
        if is_lcc is None:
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
        seen_by_port: dict[str, set[str]] = {}
        for fid, fattrs in flight_attrs.items():
            port = _normalise_port(fattrs.get("口岸", ""))
            caps = port_caps.setdefault(port, {"F": 0, "C": 0, "Y": 0})
            seen = seen_by_port.setdefault(port, set())
            if view is not None:
                physical_ids = view.flight_legs.get(fid, [])
            else:
                physical_ids = [fid]
            for physical_id in physical_ids:
                if physical_id in seen:
                    continue
                seen.add(physical_id)
                for cabin in CABIN_NAMES:
                    if view is not None:
                        caps[cabin] += view.by_id[physical_id].capacities.get(cabin) or 0
                    else:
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
    effective_config: EffectiveConfig | None = None,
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

    view = build_effective_leg_view(resources, effective_config)
    person_attrs = {p.id: p.attrs for p in resources.persons}
    flight_attrs = {f.id: f.attrs for f in resources.flights}
    pair_attrs = {p.id: p.attrs for p in resources.flight_pairs}
    connection_attrs = [c.attrs for c in resources.connections]
    assignments_by_person = {a.person_id: a for a in solution.assignments}
    usage: dict[tuple[str, str], int] = {}
    for a in solution.assignments:
        for physical_id in view.pair_legs.get(a.flight_pair_id, []):
            usage[(physical_id, a.cabin)] = usage.get((physical_id, a.cabin), 0) + 1

    for assignment in solution.assignments:
        result = empty[assignment.person_id]
        if constraints_source != "核对后的启用规则":
            result["unknown"] = "；".join(_rule_ref(c) for c in constraints)
            continue
        matched, failed, unknown = [], [], []
        for constraint in constraints:
            verdict = _evaluate_rule(
                assignment, constraint, person_attrs, flight_attrs, pair_attrs,
                assignments_by_person, usage, connection_attrs, view=view,
                effective_config=effective_config,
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


def _is_new_format(resources: ResourceSet) -> bool:
    return any(flight.attrs.get("leg_ids") for flight in resources.flights)


def _excel_text_guard(value: str) -> str:
    """含 "/" 的值写成 Excel 公式文本(="5/25"),不含 "/" 不动。

    拍板 2026-12-31(口径 A):stats.csv 来源行如 "5/25"(原始文件第 5、25 行
    合并),Excel 打开 CSV 会自动当日期显示成"5月25日";公式文本强制 Excel
    按纯文本显示 5/25。存量 stats.csv 不重算,新跑的文件生效。
    """
    return f'="{value}"' if "/" in value else value


def _physical_display_name(view: EffectiveLegView, physical_id: str) -> str:
    physical = view.by_id[physical_id]
    return str(physical.attrs.get("航班号") or physical.id)


def _leg_display_text(view: EffectiveLegView, physical_id: str) -> str:
    attrs = view.by_id[physical_id].attrs
    flight_no = _physical_display_name(view, physical_id)
    date = attrs.get("日期", "")
    origin = attrs.get("出发", "")
    destination = attrs.get("到达", "")
    dep = attrs.get("起飞", "")
    arr = attrs.get("抵达", "")
    return f"{flight_no} {date} {origin}→{destination} {dep}-{arr}".strip()


def _first_leg_attrs(view: EffectiveLegView, itinerary_id: str) -> dict[str, Any]:
    physical_ids = view.flight_legs.get(itinerary_id, [])
    if not physical_ids:
        return {}
    return view.by_id[physical_ids[0]].attrs


def _last_leg_attrs(view: EffectiveLegView, itinerary_id: str) -> dict[str, Any]:
    physical_ids = view.flight_legs.get(itinerary_id, [])
    if not physical_ids:
        return {}
    return view.by_id[physical_ids[-1]].attrs


def _first_leg_airline(view: EffectiveLegView, itinerary_id: str) -> str:
    attrs = _first_leg_attrs(view, itinerary_id)
    airline = attrs.get("航司")
    if airline:
        return str(airline)
    names = attrs.get("航空公司")
    if names:
        return str(names).splitlines()[0]
    return ""


def _new_format_cost_fields(
    view: EffectiveLegView,
    resources: ResourceSet,
    pair: Any,
    cabin: str,
    solution: Solution,
) -> dict[str, Any]:
    """新格式方向票价/税费与完整成本;缺价留空,绝不写 0。"""
    outbound_id = str(pair.attrs.get("outbound", ""))
    return_id = str(pair.attrs.get("return", ""))
    ob_price, ob_tax, ob_reason = itinerary_cabin_cost_parts(
        view, resources, outbound_id, cabin
    )
    rt_price, rt_tax, rt_reason = itinerary_cabin_cost_parts(
        view, resources, return_id, cabin
    )
    total, total_reason = pair_cabin_cost(view, resources, pair, cabin)
    complete = (
        solution.cost_complete
        and ob_price is not None
        and rt_price is not None
        and total is not None
    )
    reason = ""
    if not complete:
        reason = solution.cost_reason or "；".join(
            item for item in (ob_reason, rt_reason, total_reason) if item
        ) or "成本未知"
    return {
        "去程票价": format_cents(ob_price) if complete else "",
        "去程税费": format_cents(ob_tax) if complete else "",
        "回程票价": format_cents(rt_price) if complete else "",
        "回程税费": format_cents(rt_tax) if complete else "",
        "总费用": format_cents(total) if complete else "",
        "成本完整": "true" if complete else "false",
        "成本说明": reason,
    }


def write_solution_csv(
    solution: Solution,
    resources: ResourceSet,
    path: Path,
    constraints: list[ConstraintIR] | None = None,
    constraints_source: str = "未提供核对规则",
    effective_config: EffectiveConfig | None = None,
) -> None:
    """Write per-person assignment CSV with evidence from active constraints.

    新格式追加完整有序航段和成本完整性;旧格式列集合、顺序、值、BOM 不变。
    """
    view = build_effective_leg_view(resources, effective_config)
    evidence = build_rule_evidence(
        solution, resources, constraints, constraints_source, effective_config
    )
    person_attrs = {p.id: p.attrs for p in resources.persons}
    flight_attrs = {f.id: f.attrs for f in resources.flights}
    pair_attrs = {p.id: p.attrs for p in resources.flight_pairs}
    pair_resources = {p.id: p for p in resources.flight_pairs}
    new_format = _is_new_format(resources)

    rows = []
    for a in solution.assignments:
        pa = person_attrs.get(a.person_id, {})
        ob = flight_attrs.get(a.outbound_flight, {})
        rt = flight_attrs.get(a.return_flight, {})
        pair = pair_attrs.get(a.flight_pair_id, {})

        if new_format:
            ob_first = _first_leg_attrs(view, a.outbound_flight)
            rt_first = _first_leg_attrs(view, a.return_flight)
            # 抵达口径为"最终目的地到达"：转机行程取末段，直飞首段即末段不变。
            ob_last = _last_leg_attrs(view, a.outbound_flight)
            rt_last = _last_leg_attrs(view, a.return_flight)
            cost_fields = _new_format_cost_fields(
                view, resources, pair_resources[a.flight_pair_id], a.cabin, solution
            )
            row = {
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
                "去程航班": _physical_display_name(
                    view, view.flight_legs[a.outbound_flight][0]
                ) if view.flight_legs.get(a.outbound_flight) else "",
                "去程航司": _first_leg_airline(view, a.outbound_flight),
                "去程起飞": ob_first.get("起飞", ""),
                "去程抵达": ob_last.get("抵达", ""),
                "回程航班": _physical_display_name(
                    view, view.flight_legs[a.return_flight][0]
                ) if view.flight_legs.get(a.return_flight) else "",
                "回程航司": _first_leg_airline(view, a.return_flight),
                "回程起飞": rt_first.get("起飞", ""),
                "回程抵达": rt_last.get("抵达", ""),
                "去程票价": cost_fields["去程票价"],
                "去程税费": cost_fields["去程税费"],
                "回程票价": cost_fields["回程票价"],
                "回程税费": cost_fields["回程税费"],
                "总费用": cost_fields["总费用"],
                "方案序号": pair.get("方案序号", ""),
                "去程航段列表": " | ".join(
                    _leg_display_text(view, physical_id)
                    for physical_id in view.flight_legs.get(a.outbound_flight, [])
                ),
                "回程航段列表": " | ".join(
                    _leg_display_text(view, physical_id)
                    for physical_id in view.flight_legs.get(a.return_flight, [])
                ),
                "航司列表": "/".join(
                    dict.fromkeys(
                        [
                            _first_leg_airline(view, a.outbound_flight),
                            _first_leg_airline(view, a.return_flight),
                        ]
                    )
                ),
                "成本完整": cost_fields["成本完整"],
                "成本说明": cost_fields["成本说明"],
                "规则来源": constraints_source,
                "对应规则依据": evidence.get(a.person_id, {}).get("matched", ""),
                "规则校验未通过": evidence.get(a.person_id, {}).get("failed", ""),
                "未自动判定规则": evidence.get(a.person_id, {}).get("unknown", ""),
                "求解状态": "已分配",
                "未分配原因": "",
            }
            rows.append(row)
            continue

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
            "求解状态": "已分配",
            "未分配原因": "",
        })

    rows.sort(key=lambda r: (r["口岸"], r["去程航班"], r["舱位"], r["人员ID"]))
    rows.extend(
        sorted(
            (
                _unassigned_row(u, person_attrs.get(u.person_id, {}), new_format,
                                constraints_source)
                for u in solution.unassigned
            ),
            key=lambda r: r["人员ID"],
        )
    )

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else [])
        writer.writeheader()
        writer.writerows(rows)


def _unassigned_row(
    unassigned: Any,
    person_attrs: dict[str, Any],
    new_format: bool,
    constraints_source: str,
) -> dict[str, Any]:
    """未分配人员行:航班/舱位列留空,以求解状态列显性标记。

    原因取自候选阻断明细(每个候选均被硬规则阻断,由 solver 汇总进
    UnassignedPerson.reason);容量不足时没有逐人阻断记录,写兜底文案。
    """
    detail = getattr(unassigned, "reason", "") or ""
    reason = detail or "机位不足或候选均被阻断,未能分配"
    row = {
        "人员ID": unassigned.person_id,
        "城市群": person_attrs.get("城市群", ""),
        "属地城市": person_attrs.get("属地城市", ""),
        "户籍号": person_attrs.get("户籍号", ""),
        "性质": person_attrs.get("性质", ""),
        "身份": person_attrs.get("身份", ""),
        "职级": person_attrs.get("职级", ""),
        "批次": person_attrs.get("批次", ""),
        "口岸": "",
        "舱位": "",
        "去程航班": "",
        "去程航司": "",
        "去程起飞": "",
        "去程抵达": "",
        "回程航班": "",
        "回程航司": "",
        "回程起飞": "",
        "回程抵达": "",
        "去程票价": "",
        "去程税费": "",
        "回程票价": "",
        "回程税费": "",
        "总费用": "",
        "规则来源": constraints_source,
        "对应规则依据": "",
        "规则校验未通过": "",
        "未自动判定规则": "未分配,不参与规则校验",
        "求解状态": "未分配",
        "未分配原因": reason,
    }
    if new_format:
        row.update({
            "方案序号": "",
            "去程航段列表": "",
            "回程航段列表": "",
            "航司列表": "",
            "成本完整": "",
            "成本说明": "未分配,无成本",
        })
        # 新格式列序与已分配行保持一致。
        order = list(row.keys())
        for key in ("方案序号", "去程航段列表", "回程航段列表", "航司列表",
                    "成本完整", "成本说明"):
            order.remove(key)
        insert_at = order.index("规则来源")
        ordered = (
            order[:insert_at]
            + ["方案序号", "去程航段列表", "回程航段列表", "航司列表",
               "成本完整", "成本说明"]
            + order[insert_at:]
        )
        row = {key: row[key] for key in ordered}
    return row


def write_stats_csv(
    solution: Solution,
    resources: ResourceSet,
    path: Path,
    effective_config: EffectiveConfig | None = None,
) -> None:
    """Write per-flight seat statistics CSV.

    新格式按物理航班一行,容量/占用与求解器共用有效物理航段视图;
    旧格式保持原列集合、顺序与逐逻辑航班行。
    """
    view = build_effective_leg_view(resources, effective_config)
    usage: dict[tuple[str, str], int] = {}
    used_ports: dict[str, dict[str, None]] = {}
    for a in solution.assignments:
        for physical_id in view.pair_legs.get(a.flight_pair_id, []):
            usage[(physical_id, a.cabin)] = usage.get((physical_id, a.cabin), 0) + 1
            if a.port:
                used_ports.setdefault(physical_id, {})[a.port] = None

    if _is_new_format(resources):
        rows = []
        for physical in view.physical_legs:
            fa = physical.attrs
            row = {
                "航班号": _physical_display_name(view, physical.id),
                "航司": fa.get("航司") or "",
                "口岸": fa.get("口岸", ""),
                # 共享航段的载客来源口岸,按分配出现顺序;未分配行为空。
                "使用口岸": "/".join(used_ports.get(physical.id, {})),
                "方向": fa.get("方向", ""),
                "日期": fa.get("日期", ""),
                "起飞": fa.get("起飞", ""),
                "抵达": fa.get("抵达", ""),
                "物理航段ID": physical.id,
                "来源行": _excel_text_guard("/".join(
                    str(source.get("来源行", "")) for source in physical.sources
                )),
            }
            for cabin in CABIN_NAMES:
                cap = physical.capacities.get(cabin)
                u = usage.get((physical.id, cabin), 0)
                row[f"{cabin}舱总机位"] = "" if cap is None else cap
                row[f"{cabin}舱已分配"] = u
                row[f"{cabin}舱剩余"] = "" if cap is None else cap - u
                row[f"{cabin}舱缺口"] = 0 if cap is None else max(0, u - cap)
            rows.append(row)
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else [])
            writer.writeheader()
            writer.writerows(rows)
        return

    rows = []
    legacy_usage: dict[str, dict[str, int]] = {}
    for a in solution.assignments:
        for fid in (a.outbound_flight, a.return_flight):
            if fid not in legacy_usage:
                legacy_usage[fid] = {"F": 0, "C": 0, "Y": 0}
            legacy_usage[fid][a.cabin] += 1
    for f in resources.flights:
        fid = f.id
        fa = f.attrs
        caps = fa.get("总机位", {})
        used = legacy_usage.get(fid, {"F": 0, "C": 0, "Y": 0})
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
