# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Compile ConstraintIR + ResourceSet into a CP-SAT model.

Each ConstraintType has a handler function that adds variables/constraints
to the model. The dispatch table maps type -> handler.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from ortools.sat.python import cp_model

from .constraints import ConstraintIR, ConstraintKind, ConstraintType
from .resources import (
    CABIN_NAMES,
    CABIN_ORDER,
    Resource,
    ResourceSet,
    Unit,
    allowed_cabins,
    build_units,
    cabin_rank,
    filter_active_persons,
)


@dataclass
class CompilerContext:
    """Holds all CP-SAT variables and lookup structures built during compilation."""

    model: cp_model.CpModel
    units: list[Unit]
    flight_pairs: list[Resource]
    flights: list[Resource]
    connections: list[Resource]

    # x[unit_idx][pair_idx] = BoolVar: unit assigned to flight pair
    x: list[list[Any]] = field(default_factory=list)

    # cabin_x[(person_id, pair_idx, cabin)] = BoolVar: actual cabin assignment
    cabin_x: dict[tuple[str, int, str], Any] = field(default_factory=dict)
    person_by_id: dict[str, Resource] = field(default_factory=dict)
    person_unit_idx: dict[str, int] = field(default_factory=dict)

    # Soft penalty terms (to be summed into objective)
    convenience_penalties: list[Any] = field(default_factory=list)
    cost_terms: list[Any] = field(default_factory=list)

    # Lookup helpers
    pair_idx: dict[str, int] = field(default_factory=dict)
    unit_idx: dict[str, int] = field(default_factory=dict)
    flight_by_id: dict[str, Resource] = field(default_factory=dict)
    pair_port: dict[int, str] = field(default_factory=dict)  # pair_idx -> 口岸

    # Capacity tracking vars: seats_used[flight_id][cabin] = IntVar
    seats_used: dict[str, dict[str, Any]] = field(default_factory=dict)

    # All active persons (for cabin resolution in extract)
    _all_active_persons: list[Resource] = field(default_factory=list)

    # For infeasibility diagnosis
    soft_indicators: list[tuple[Any, str]] = field(default_factory=list)
    candidate_failures: dict[tuple[str, str], list[str]] = field(default_factory=dict)


def _block_candidate(
    ctx: CompilerContext,
    unit_idx: int,
    pair_idx: int,
    constraint: ConstraintIR,
    detail: str,
) -> None:
    """Block one candidate and retain the rule-level explanation."""
    unit = ctx.units[unit_idx]
    pair = ctx.flight_pairs[pair_idx]
    key = (unit.id, pair.id)
    reason = f"[{constraint.id}] {detail or constraint.description or constraint.type.value}"
    reasons = ctx.candidate_failures.setdefault(key, [])
    if reason not in reasons:
        reasons.append(reason)
    ctx.model.add(ctx.x[unit_idx][pair_idx] == 0)


def compile_model(
    constraints: list[ConstraintIR],
    resources: ResourceSet,
) -> CompilerContext:
    """Main entry: build the CP-SAT model from IR."""
    model = cp_model.CpModel()

    active = filter_active_persons(resources.persons)
    units = build_units(active)
    pairs = resources.flight_pairs
    flights = resources.flights

    ctx = CompilerContext(
        model=model,
        units=units,
        flight_pairs=pairs,
        flights=flights,
        connections=resources.connections,
    )
    ctx._all_active_persons = active
    ctx.person_by_id = {person.id: person for person in active}

    # Build lookups
    for i, p in enumerate(pairs):
        ctx.pair_idx[p.id] = i
    for i, u in enumerate(units):
        ctx.unit_idx[u.id] = i
        for person_id in u.person_ids:
            ctx.person_unit_idx[person_id] = i
    for f in flights:
        ctx.flight_by_id[f.id] = f

    # Determine port for each pair (from outbound flight)
    for i, p in enumerate(pairs):
        ob = ctx.flight_by_id.get(p.attrs.get("outbound", ""))
        if ob:
            port = ob.attrs.get("口岸", "")
            # Normalize: strip "(PEK)" etc.
            if "(" in port:
                port = port.split("(")[0]
            ctx.pair_port[i] = port

    # Create decision variables: x[u][p]
    for ui, u in enumerate(units):
        row = []
        for pi, p in enumerate(pairs):
            row.append(model.new_bool_var(f"x_{u.id}_{p.id}"))
        ctx.x.append(row)
        # Exactly-one assignment per unit
        model.add_exactly_one(row)

    # Create actual cabin assignment variables (supports downgrade but not upgrade).
    _build_cabin_assignment_vars(ctx, constraints)

    # Create seat-usage variables per flight per cabin
    _build_seat_usage_vars(ctx)

    # Apply each constraint via dispatch
    for c in constraints:
        handler = HANDLERS.get(c.type)
        if handler:
            handler(ctx, c) # 调用 _handle_*(ctx, c) 函数处理约束

    return ctx


def _build_cabin_assignment_vars(
    ctx: CompilerContext,
    constraints: list[ConstraintIR],
) -> None:
    """Create one actual-cabin choice per active person and selected pair."""
    mapping = None
    for constraint in constraints:
        if constraint.type == ConstraintType.CABIN_ELIGIBILITY:
            mapping = constraint.params.get("mapping")
            break

    for person_id, person in ctx.person_by_id.items():
        allowed = allowed_cabins(person, mapping)
        if not allowed:
            raise ValueError(f"人员 {person_id} 没有可用舱位")
        ui = ctx.person_unit_idx[person_id]
        for pi, pair in enumerate(ctx.flight_pairs):
            vars_for_pair = []
            for cabin in allowed:
                var = ctx.model.new_bool_var(f"cabin_{person_id}_{pair.id}_{cabin}")
                ctx.cabin_x[(person_id, pi, cabin)] = var
                vars_for_pair.append(var)
            ctx.model.add(sum(vars_for_pair) == ctx.x[ui][pi])


def _build_seat_usage_vars(ctx: CompilerContext):
    """Build seats_used[flight_id][cabin] from actual person cabin choices."""
    model = ctx.model

    for f in ctx.flights:
        fid = f.id
        ctx.seats_used[fid] = {}
        for cabin in CABIN_NAMES:
            cap = f.attrs.get("总机位", {}).get(cabin, 0)
            var = model.new_int_var(0, max(cap * 2, 200), f"seats_{fid}_{cabin}")
            ctx.seats_used[fid][cabin] = var

    for pi, pair in enumerate(ctx.flight_pairs):
        outbound_id = pair.attrs.get("outbound", "")
        return_id = pair.attrs.get("return", "")
        for fid in [outbound_id, return_id]:
            if fid not in ctx.seats_used:
                continue
            for cabin in CABIN_NAMES:
                terms = [
                    ctx.cabin_x[(person_id, pi, cabin)]
                    for person_id in ctx.person_by_id
                    if (person_id, pi, cabin) in ctx.cabin_x
                ]
                if terms:
                    total = sum(terms)
                    ctx.model.add(ctx.seats_used[fid][cabin] == total)


# === Constraint Handlers ===


def _handle_must_attend(ctx: CompilerContext, c: ConstraintIR):
    pass  # Already handled by filter_active_persons before unit building


def _handle_same_group_same_assignment(ctx: CompilerContext, c: ConstraintIR):
    pass  # Already handled by build_units grouping by 户籍号


def _handle_same_group_same_field(ctx: CompilerContext, c: ConstraintIR):
    """Same 属地城市 → same 口岸."""
    group_by = c.params.get("group_by", "属地城市")

    # Check if all pairs go to same port (trivially satisfied)
    unique_ports = set(ctx.pair_port.values())
    if len(unique_ports) <= 1:
        return  # Only one port available, constraint is trivially met

    # Group units by their city
    city_units: dict[str, list[int]] = {}
    for ui, u in enumerate(ctx.units):
        key = u.city if group_by == "属地城市" else u.city_group
        city_units.setdefault(key, []).append(ui)

    # Group pairs by port
    port_pairs: dict[str, list[int]] = {}
    for pi in range(len(ctx.flight_pairs)):
        port = ctx.pair_port.get(pi, "")
        port_pairs.setdefault(port, []).append(pi)

    # For each city with multiple units, use port-selection auxiliary
    for city, unit_indices in city_units.items():
        if len(unit_indices) <= 1:
            continue
        # Create bool var per port indicating the city chose that port
        port_chosen = {}
        for port, pis in port_pairs.items():
            port_chosen[port] = ctx.model.new_bool_var(f"port_{city}_{port}")

        # Exactly one port chosen per city
        ctx.model.add_exactly_one(list(port_chosen.values()))

        # Link: if port_chosen[port]=1, all units in this city must pick from that port's pairs
        for ui in unit_indices:
            for port, pis in port_pairs.items():
                # sum(x[ui][pi] for pi in port's pairs) >= port_chosen[port]
                # (if port is chosen, at least one pair from it must be assigned — already guaranteed by exactly-one x)
                # Forbid: if port NOT chosen, unit can't pick its pairs
                non_port_pairs = [pi for pi in range(len(ctx.flight_pairs)) if pi not in pis]
                for pi in pis:
                    # x[ui][pi] <= port_chosen[port]
                    ctx.model.add(ctx.x[ui][pi] <= port_chosen[port])


def _handle_cabin_eligibility(ctx: CompilerContext, c: ConstraintIR):
    """Block a pair only when a person's allowed cabins are all unavailable."""
    mapping = c.params.get("mapping")
    for ui, unit in enumerate(ctx.units):
        for person_id in unit.person_ids:
            person = ctx.person_by_id[person_id]
            allowed = allowed_cabins(person, mapping)
            for pi, pair in enumerate(ctx.flight_pairs):
                outbound = ctx.flight_by_id.get(pair.attrs.get("outbound", ""))
                returning = ctx.flight_by_id.get(pair.attrs.get("return", ""))
                if not outbound or not returning:
                    _block_candidate(ctx, ui, pi, c, "航班对引用的航班不存在")
                    continue
                unavailable = []
                for cabin in allowed:
                    if (
                        outbound.attrs.get("总机位", {}).get(cabin, 0) <= 0
                        or returning.attrs.get("总机位", {}).get(cabin, 0) <= 0
                    ):
                        var = ctx.cabin_x.get((person_id, pi, cabin))
                        if var is not None:
                            ctx.model.add(var == 0)
                        unavailable.append(cabin)
                if len(unavailable) == len(allowed):
                    _block_candidate(
                        ctx, ui, pi, c,
                        f"允许舱位 {','.join(allowed)} 在去返程均无可用机位",
                    )


def _handle_cabin_min(ctx: CompilerContext, c: ConstraintIR):
    """Restrict matching people to cabins at least as good as min_cabin."""
    condition = c.params.get("if", {})
    levels = set(condition.get("职级", []))
    min_cabin_rank = CABIN_ORDER[c.params.get("min_cabin", "C")]
    for person_id, person in ctx.person_by_id.items():
        if levels and person.attrs.get("职级") not in levels:
            continue
        for pi in range(len(ctx.flight_pairs)):
            for cabin in CABIN_NAMES:
                if CABIN_ORDER[cabin] > min_cabin_rank:
                    var = ctx.cabin_x.get((person_id, pi, cabin))
                    if var is not None:
                        ctx.model.add(var == 0)


def _handle_capacity(ctx: CompilerContext, c: ConstraintIR):
    """Basic capacity: seats_used <= 总机位 for each flight/cabin."""
    for f in ctx.flights:
        fid = f.id
        for cabin in CABIN_NAMES:
            cap = f.attrs.get("总机位", {}).get(cabin, 0)
            if cap > 0:
                ctx.model.add(ctx.seats_used[fid][cabin] <= cap)


def _handle_capacity_ratio(ctx: CompilerContext, c: ConstraintIR):
    """seats_used <= floor(max_ratio * 总机位) per flight per cabin."""
    max_ratio = c.params.get("max_ratio", 0.8)
    for f in ctx.flights:
        fid = f.id
        for cabin in CABIN_NAMES:
            cap = f.attrs.get("总机位", {}).get(cabin, 0)
            if cap > 0:
                limit = int(math.floor(cap * max_ratio))
                ctx.model.add(ctx.seats_used[fid][cabin] <= limit)


def _handle_pool_capacity_with_tolerance(ctx: CompilerContext, c: ConstraintIR):
    """Pool flights by (口岸, 批次), allow total demand <= pool_total + tolerance."""
    tolerance = c.params.get("tolerance", 10)
    pool_by = c.params.get("pool_by", ["口岸", "批次"])

    # Group flights into pools
    pools: dict[tuple, list[str]] = {}
    for f in ctx.flights:
        if f.attrs.get("方向") != "去程":
            continue
        port = f.attrs.get("口岸", "")
        if "(" in port:
            port = port.split("(")[0]
        batch = f.attrs.get("批次", 0)
        key = (port, batch)
        pools.setdefault(key, []).append(f.id)

    for key, fids in pools.items():
        for cabin in CABIN_NAMES:
            total_cap = sum(
                ctx.flight_by_id[fid].attrs.get("总机位", {}).get(cabin, 0)
                for fid in fids
                if fid in ctx.flight_by_id
            )
            if total_cap == 0:
                continue
            # Sum of seats_used across pool <= total_cap + tolerance
            pool_sum = sum(ctx.seats_used[fid][cabin] for fid in fids if fid in ctx.seats_used)
            ctx.model.add(pool_sum <= total_cap + tolerance)


def _handle_forbidden_for_subset(ctx: CompilerContext, c: ConstraintIR):
    """Penalize or forbid LCC flights when alternatives exist."""
    exception = c.params.get("exception", {}).get("属地城市_in", [])
    nearby_by_port = c.params.get("nearby_by_port", {})
    only_if_alternative = c.params.get("only_if_alternative", True)
    weight = c.params.get("weight", 200)

    lcc_pairs: set[int] = set()
    non_lcc_by_port: dict[str, bool] = {}
    for pi, pair in enumerate(ctx.flight_pairs):
        outbound = ctx.flight_by_id.get(pair.attrs.get("outbound", ""))
        if not outbound:
            continue
        port = ctx.pair_port.get(pi, "")
        if outbound.attrs.get("是否廉航"):
            lcc_pairs.add(pi)
        else:
            non_lcc_by_port[port] = True

    for ui, unit in enumerate(ctx.units):
        for pi in lcc_pairs:
            port = ctx.pair_port.get(pi, "")
            allowed_cities = set(exception) | set(nearby_by_port.get(port, []))
            if unit.city in allowed_cities:
                continue
            if only_if_alternative and not non_lcc_by_port.get(port, False):
                continue
            if c.kind == ConstraintKind.HARD:
                _block_candidate(ctx, ui, pi, c, f"航班为廉航且口岸 {port} 存在替代航班")
            else:
                ctx.convenience_penalties.append(ctx.x[ui][pi] * weight)


def _handle_prefer_match(ctx: CompilerContext, c: ConstraintIR):
    """Soft preference: penalize when unit is not at its preferred port."""
    weight = c.params.get("weight", 100)
    group_by = c.params.get("group_by", "")

    if "口岸城市=属地城市" in c.params.get("prefer", ""):
        # Prefer pairs whose port matches unit's city
        for ui, u in enumerate(ctx.units):
            for pi in range(len(ctx.flight_pairs)):
                port = ctx.pair_port.get(pi, "")
                if port and port != u.city:
                    ctx.convenience_penalties.append(ctx.x[ui][pi] * weight)
    elif "同属地城市尽量同航班" in c.params.get("prefer", ""):
        # Soft: for each city, pick a "majority pair" and penalize deviations
        # Uses O(units * pairs) variables instead of O(units^2 * pairs^2)
        city_units: dict[str, list[int]] = {}
        for ui, u in enumerate(ctx.units):
            city_units.setdefault(u.city, []).append(ui)
        for city, uis in city_units.items():
            if len(uis) <= 1:
                continue
            # For each unit NOT on the same pair as others, add a penalty
            # Use a representative: first unit. Penalize others diverging from it.
            rep = uis[0]
            for other in uis[1:]:
                for pi in range(len(ctx.flight_pairs)):
                    # If rep is NOT on pi but other IS, that's a split
                    not_same = ctx.model.new_bool_var(f"nsame_{rep}_{other}_{pi}")
                    # not_same >= x[other][pi] - x[rep][pi]
                    ctx.model.add(not_same >= ctx.x[other][pi] - ctx.x[rep][pi])
                    ctx.convenience_penalties.append(not_same * (weight // 2))


def _handle_prefer_attr_window(ctx: CompilerContext, c: ConstraintIR):
    """Soft: penalize flights outside desired time window."""
    direction = c.params.get("direction", "去程")
    time_field = c.params.get("field", "抵达")
    window = c.params.get("window", ["00:00", "23:59"])
    weight = c.params.get("weight", 80)

    lo_minutes = _time_to_minutes(window[0])
    hi_minutes = _time_to_minutes(window[1])

    for pi, pair in enumerate(ctx.flight_pairs):
        fid = pair.attrs.get("outbound" if direction == "去程" else "return", "")
        f = ctx.flight_by_id.get(fid)
        if not f:
            continue
        t_str = str(f.attrs.get(time_field, ""))
        t_min = _time_to_minutes(t_str)
        if t_min is None:
            continue
        if t_min < lo_minutes or t_min > hi_minutes:
            # Penalize all units choosing this pair
            for ui in range(len(ctx.units)):
                ctx.convenience_penalties.append(ctx.x[ui][pi] * weight)


def _handle_linked_assignment(ctx: CompilerContext, c: ConstraintIR):
    """Staff must follow ABO of same city onto same flight pair."""
    follower_filter = c.params.get("follower", {})
    leader_filter = c.params.get("leader", {})
    link_field = c.params.get("link_field", "属地城市")
    fallback_field = c.params.get("fallback_field", "城市群")

    staff_units = [
        ui
        for ui, u in enumerate(ctx.units)
        if "员工" in u.identity_mix
    ]
    abo_units_by_city: dict[str, list[int]] = {}
    abo_units_by_group: dict[str, list[int]] = {}
    for ui, u in enumerate(ctx.units):
        if "ABO" in u.identity_mix:
            abo_units_by_city.setdefault(u.city, []).append(ui)
            abo_units_by_group.setdefault(u.city_group, []).append(ui)

    for sui in staff_units:
        su = ctx.units[sui]
        targets = abo_units_by_city.get(su.city, [])
        if not targets:
            targets = abo_units_by_group.get(su.city_group, [])
        if not targets:
            continue

        # Staff on pair p => at least one target ABO also on pair p
        for pi in range(len(ctx.flight_pairs)):
            if targets:
                # x[staff][p] <= sum(x[abo][p] for abo in targets)
                ctx.model.add(
                    ctx.x[sui][pi]
                    <= sum(ctx.x[ti][pi] for ti in targets)
                )


def _connection_options(ctx: CompilerContext, unit: Unit, pair_idx: int) -> list[Resource]:
    port = ctx.pair_port.get(pair_idx, "")
    city = _normalise_city(unit.city)
    return [
        connection for connection in ctx.connections
        if _normalise_city(connection.attrs.get("出发", "")) == city
        and _normalise_city(connection.attrs.get("口岸", "")) == _normalise_city(port)
    ]


def _normalise_port(value: Any) -> str:
    text = str(value or "").strip()
    return text.split("(", 1)[0].strip()


def _normalise_city(value: Any) -> str:
    """Normalize city/airport labels for same-city connection checks."""
    return _normalise_port(value)


def _same_city_port(city: Any, port: Any) -> bool:
    return bool(_normalise_city(city)) and _normalise_city(city) == _normalise_city(port)


def _handle_nearest_port(ctx: CompilerContext, c: ConstraintIR):
    """Softly prefer the port with the lowest matching domestic connection cost."""
    metric = c.params.get("metric", "价格")
    weight = c.params.get("weight", 1)
    for ui, unit in enumerate(ctx.units):
        values: dict[int, float] = {}
        for pi in range(len(ctx.flight_pairs)):
            options = _connection_options(ctx, unit, pi)
            if not options:
                continue
            if metric == "耗时":
                candidates = [o.attrs.get("耗时") for o in options]
            elif metric == "综合":
                candidates = [
                    float(o.attrs["价格"]) + float(o.attrs["耗时"]) * 100
                    for o in options
                    if isinstance(o.attrs.get("价格"), (int, float))
                    and isinstance(o.attrs.get("耗时"), (int, float))
                ]
            else:
                candidates = [o.attrs.get("价格") for o in options]
            numeric = [float(value) for value in candidates if isinstance(value, (int, float))]
            if numeric:
                values[pi] = min(numeric)
        if not values:
            continue
        best = min(values.values())
        for pi, value in values.items():
            penalty = int(round((value - best) * weight))
            if penalty > 0:
                ctx.convenience_penalties.append(ctx.x[ui][pi] * penalty)


def _handle_connection_required(ctx: CompilerContext, c: ConstraintIR):
    """Require a domestic connection from the unit city to the selected port."""
    missing_is_hard = c.params.get("missing_is_hard", True)
    for ui, unit in enumerate(ctx.units):
        for pi in range(len(ctx.flight_pairs)):
            port = ctx.pair_port.get(pi, "")
            if _same_city_port(unit.city, port) or _connection_options(ctx, unit, pi):
                continue
            if c.kind == ConstraintKind.HARD and missing_is_hard:
                _block_candidate(ctx, ui, pi, c, "没有属地城市到口岸的国内联程")
            else:
                ctx.convenience_penalties.append(ctx.x[ui][pi] * 100000)


def _handle_avoid_backtracking(ctx: CompilerContext, c: ConstraintIR):
    """Penalize or forbid candidate routes marked as backtracking."""
    weight = c.params.get("weight", 100)
    for ui, unit in enumerate(ctx.units):
        for pi in range(len(ctx.flight_pairs)):
            options = _connection_options(ctx, unit, pi)
            if not options or not all(o.attrs.get("是否倒飞", False) is True for o in options):
                continue
            if c.kind == ConstraintKind.HARD:
                _block_candidate(ctx, ui, pi, c, "国内联程标记为倒飞")
            else:
                ctx.convenience_penalties.append(ctx.x[ui][pi] * weight)


def _handle_y_only_port_fallback(ctx: CompilerContext, c: ConstraintIR):
    """If a city has a Y-only port, keep all its units at that port."""
    group_by = c.params.get("group_by", "属地城市")
    port_caps: dict[str, dict[str, float]] = {}
    for flight in ctx.flights:
        port = _normalise_port(flight.attrs.get("口岸", ""))
        caps = port_caps.setdefault(port, {"F": 0, "C": 0, "Y": 0})
        for cabin in CABIN_NAMES:
            caps[cabin] += flight.attrs.get("总机位", {}).get(cabin, 0)
    y_only_ports = {
        port for port, caps in port_caps.items()
        if caps["Y"] > 0 and caps["F"] == 0 and caps["C"] == 0
    }
    if not y_only_ports:
        return

    groups: dict[str, list[int]] = {}
    for ui, unit in enumerate(ctx.units):
        key = unit.city if group_by == "属地城市" else unit.city_group
        groups.setdefault(key, []).append(ui)
    port_pairs: dict[str, list[int]] = {}
    for pi in range(len(ctx.flight_pairs)):
        port = ctx.pair_port.get(pi, "")
        if port in y_only_ports:
            port_pairs.setdefault(port, []).append(pi)
    for key, unit_indices in groups.items():
        group_ports = {
            port for port, selected_pairs in port_pairs.items()
            if not ctx.connections
            or any(
                _connection_options(ctx, ctx.units[ui], pi)
                for ui in unit_indices
                for pi in selected_pairs
            )
        }
        chosen = {
            port: ctx.model.new_bool_var(f"yonly_{key}_{port}")
            for port in group_ports
        }
        if not chosen:
            continue
        ctx.model.add_exactly_one(list(chosen.values()))
        for ui in unit_indices:
            for port in group_ports:
                selected_pairs = port_pairs[port]
                for pi in selected_pairs:
                    ctx.model.add(ctx.x[ui][pi] <= chosen[port])
            for pi in range(len(ctx.flight_pairs)):
                if ctx.pair_port.get(pi, "") not in group_ports:
                    _block_candidate(ctx, ui, pi, c, "城市存在 Y-only 口岸，禁止拆分到其他口岸")


def _time_to_minutes(s: str) -> int | None:
    """Parse "HH:MM" or "HH:MM:SS" to minutes since midnight."""
    if not s:
        return None
    s = s.split("+", 1)[0].strip()
    parts = s.split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        return h * 60 + m
    except (ValueError, IndexError):
        return None


HANDLERS: dict[ConstraintType, Any] = {
    ConstraintType.MUST_ATTEND: _handle_must_attend,
    ConstraintType.SAME_GROUP_SAME_ASSIGNMENT: _handle_same_group_same_assignment,
    ConstraintType.SAME_GROUP_SAME_FIELD: _handle_same_group_same_field,
    ConstraintType.CABIN_ELIGIBILITY: _handle_cabin_eligibility,
    ConstraintType.CABIN_MIN: _handle_cabin_min,
    ConstraintType.CAPACITY: _handle_capacity,
    ConstraintType.CAPACITY_RATIO: _handle_capacity_ratio,
    ConstraintType.POOL_CAPACITY_WITH_TOLERANCE: _handle_pool_capacity_with_tolerance,
    ConstraintType.FORBIDDEN_FOR_SUBSET: _handle_forbidden_for_subset,
    ConstraintType.PREFER_MATCH: _handle_prefer_match,
    ConstraintType.PREFER_ATTR_WINDOW: _handle_prefer_attr_window,
    ConstraintType.LINKED_ASSIGNMENT: _handle_linked_assignment,
    ConstraintType.NEAREST_PORT: _handle_nearest_port,
    ConstraintType.CONNECTION_REQUIRED: _handle_connection_required,
    ConstraintType.AVOID_BACKTRACKING: _handle_avoid_backtracking,
    ConstraintType.Y_ONLY_PORT_FALLBACK: _handle_y_only_port_fallback,
}
