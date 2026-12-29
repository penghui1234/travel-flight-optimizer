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
from .effective import (
    CAPACITY_RESERVED_PLUS_EXTRA,
    CAPACITY_TOTAL_ONLY,
    EffectiveConfig,
    EffectiveConfigError,
    EffectiveLegView,
    build_effective_leg_view,
)
from .specs import SPEC_REGISTRY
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
    resources: ResourceSet | None = None

    # x[unit_idx][pair_idx] = BoolVar: unit assigned to flight pair
    x: list[list[Any]] = field(default_factory=list)

    # unassigned[unit_idx] = BoolVar: 1 = 该人员组无机位/无候选,进入未分配名单。
    # 每个 unit 至多一个航班对:sum(x[ui]) + unassigned[ui] == 1。
    # 未分配人数由求解器按 unit 人数计入目标(尽量分配优先于一切便利度)。
    unassigned: list[Any] = field(default_factory=list)

    # cabin_x[(person_id, pair_idx, cabin)] = BoolVar: actual cabin assignment
    cabin_x: dict[tuple[str, int, str], Any] = field(default_factory=dict)
    disabled_cabins: set[tuple[str, int, str]] = field(default_factory=set)
    person_by_id: dict[str, Resource] = field(default_factory=dict)
    person_unit_idx: dict[str, int] = field(default_factory=dict)

    # Soft penalty terms (to be summed into objective)
    convenience_penalties: list[Any] = field(default_factory=list)
    # 各罚分项的可达上界(bool 变量 × 非负系数,上界=系数),与
    # convenience_penalties 逐项对齐;solver 据此求和得出目标变量上界,
    # 不再硬编码(2026-12-30 审查应修-2)。
    convenience_penalty_bounds: list[int] = field(default_factory=list)
    cost_terms: list[Any] = field(default_factory=list)

    # Lookup helpers
    pair_idx: dict[str, int] = field(default_factory=dict)
    unit_idx: dict[str, int] = field(default_factory=dict)
    flight_by_id: dict[str, Resource] = field(default_factory=dict)
    pair_port: dict[int, str] = field(default_factory=dict)  # pair_idx -> 口岸

    # 有效物理航段视图:容量/占用/证据的共同事实源。
    effective_config: EffectiveConfig = field(default_factory=EffectiveConfig)
    leg_view: EffectiveLegView | None = None
    physical_legs: list[Any] = field(default_factory=list)
    physical_by_id: dict[str, Any] = field(default_factory=dict)
    pair_physical_legs: dict[int, list[str]] = field(default_factory=dict)
    flight_physical_legs: dict[str, list[str]] = field(default_factory=dict)

    # Capacity tracking vars: seats_used[physical_leg_id][cabin] = IntVar
    # 保留 seats_used 名称供既有调用方读取,语义为物理航段全局占用。
    seats_used: dict[str, dict[str, Any]] = field(default_factory=dict)

    # All active persons (for cabin resolution in extract)
    _all_active_persons: list[Resource] = field(default_factory=list)

    # For infeasibility diagnosis
    soft_indicators: list[tuple[Any, str]] = field(default_factory=list)
    candidate_failures: dict[tuple[str, str], list[str]] = field(default_factory=dict)


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _apply_batch_matching(ctx: CompilerContext) -> None:
    """人员批次与航班批次硬匹配;缺失默认批次已在有效配置中落实。"""
    if not ctx.effective_config.batch_rule_enabled:
        return
    default_batch = ctx.effective_config.batch_default
    for ui, unit in enumerate(ctx.units):
        person_batches = {
            _int_or_none(ctx.person_by_id[pid].attrs.get("批次"))
            for pid in unit.person_ids
        }
        person_batches.discard(None)
        if not person_batches:
            person_batches = {default_batch}
        for pi, pair in enumerate(ctx.flight_pairs):
            pair_batches: set[int] = set()
            for key in ("outbound", "return"):
                flight = ctx.flight_by_id.get(str(pair.attrs.get(key, "")))
                if flight is None:
                    continue
                batch = _int_or_none(flight.attrs.get("批次"))
                if batch is not None:
                    pair_batches.add(batch)
                for physical_id in ctx.flight_physical_legs.get(flight.id, []):
                    physical = ctx.physical_by_id.get(physical_id)
                    if physical is not None:
                        leg_batch = _int_or_none(physical.attrs.get("批次"))
                        if leg_batch is not None:
                            pair_batches.add(leg_batch)
            if not pair_batches:
                pair_batches = {default_batch}
            if person_batches.isdisjoint(pair_batches):
                ctx.model.add(ctx.x[ui][pi] == 0)
                key = (unit.id, pair.id)
                reason = (
                    f"[批次匹配] 人员批次 {sorted(person_batches)} "
                    f"与航班批次 {sorted(pair_batches)} 不一致"
                )
                reasons = ctx.candidate_failures.setdefault(key, [])
                if reason not in reasons:
                    reasons.append(reason)


def _flight_is_multileg(ctx: CompilerContext, flight_id: str) -> bool:
    """优先按行程 leg_ids 判定转机，旧格式回退到物理航段数。"""
    flight = ctx.flight_by_id.get(flight_id)
    leg_ids = flight.attrs.get("leg_ids") if flight is not None else None
    if isinstance(leg_ids, (list, tuple)) and leg_ids:
        return len(leg_ids) > 1
    return len(ctx.flight_physical_legs.get(flight_id, [])) > 1


def _apply_direct_only_policy(ctx: CompilerContext) -> None:
    """把直航确认落实到候选：仅 direct_only_no_transfer 排除多航段。"""
    mode = ctx.effective_config.direct_only_interpretation
    if mode == "provided_plan_only":
        return
    if mode != "direct_only_no_transfer":
        raise EffectiveConfigError(f"不支持的直航口径:{mode};禁止猜测")

    for ui, unit in enumerate(ctx.units):
        for pi, pair in enumerate(ctx.flight_pairs):
            outbound_id = str(pair.attrs.get("outbound", ""))
            return_id = str(pair.attrs.get("return", ""))
            if not (
                _flight_is_multileg(ctx, outbound_id)
                or _flight_is_multileg(ctx, return_id)
            ):
                continue
            ctx.model.add(ctx.x[ui][pi] == 0)
            key = (unit.id, pair.id)
            reasons = ctx.candidate_failures.setdefault(key, [])
            reason = "[直航口径] 当前确认为不可转机，航班对包含多航段行程"
            if reason not in reasons:
                reasons.append(reason)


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


def applicable_constraints(
    constraints: list[ConstraintIR],
    config: EffectiveConfig,
) -> list[ConstraintIR]:
    """按有效执行配置排除已跳过或无法执行的约束。

    条件跳过必须落在编译器这一层，不能只改页面/预检展示；否则 LLM 规则里
    残留的硬约束仍会把候选置零。
    """
    skipped: set[ConstraintType] = set()
    if config.connection_skipped:
        skipped.update({
            ConstraintType.CONNECTION_REQUIRED,
            ConstraintType.AVOID_BACKTRACKING,
            ConstraintType.NEAREST_PORT,
        })
    if config.nearest_port_skipped:
        skipped.add(ConstraintType.NEAREST_PORT)
    return [constraint for constraint in constraints if constraint.type not in skipped]


def compile_model(
    constraints: list[ConstraintIR],
    resources: ResourceSet,
    effective_config: EffectiveConfig | None = None,
) -> CompilerContext:
    """Main entry: build the CP-SAT model from IR."""
    model = cp_model.CpModel()
    config = effective_config or EffectiveConfig()
    if config.capacity_basis not in {CAPACITY_TOTAL_ONLY, CAPACITY_RESERVED_PLUS_EXTRA}:
        raise EffectiveConfigError(
            f"容量公式未启用或未确认:{config.capacity_basis};禁止猜测口径"
        )
    applicable = applicable_constraints(constraints, config)

    active = filter_active_persons(resources.persons)
    units = build_units(active)
    pairs = resources.flight_pairs
    flights = resources.flights
    leg_view = build_effective_leg_view(resources, config)
    if leg_view.capacity_conflicts:
        detail = ", ".join(
            f"{item['flight_no']}/{item['cabin']}={item['values']}"
            for item in leg_view.capacity_conflicts[:6]
        )
        raise EffectiveConfigError(
            f"物理航段总承运人数冲突,禁止按最小值静默求解:{detail}"
        )
    if leg_view.unknown_capacity:
        detail = ", ".join(
            f"{leg_id}/{cabin}" for leg_id, cabin in leg_view.unknown_capacity[:8]
        )
        raise EffectiveConfigError(f"物理航段存在未知容量,禁止求解:{detail}")

    ctx = CompilerContext(
        model=model,
        units=units,
        flight_pairs=pairs,
        flights=flights,
        connections=resources.connections,
        resources=resources,
        effective_config=config,
        leg_view=leg_view,
        physical_legs=leg_view.physical_legs,
        physical_by_id=leg_view.by_id,
        flight_physical_legs=leg_view.flight_legs,
    )
    ctx._all_active_persons = active
    ctx.person_by_id = {person.id: person for person in active}

    # Build lookups
    for i, p in enumerate(pairs):
        ctx.pair_idx[p.id] = i
        ctx.pair_physical_legs[i] = list(leg_view.pair_legs.get(p.id, []))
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

    # Create decision variables: x[u][p] + 未分配指示变量。
    # 尽量分配口径(2026-12-30 客户确认):每个 unit 至多分配一个航班对,
    # 分不出的人进入未分配名单,不再因容量差 1 人使全模型不可行。
    for ui, u in enumerate(units):
        row = []
        for pi, p in enumerate(pairs):
            row.append(model.new_bool_var(f"x_{u.id}_{p.id}"))
        ctx.x.append(row)
        unassigned_var = model.new_bool_var(f"unassigned_{u.id}")
        ctx.unassigned.append(unassigned_var)
        # At-most-one assignment per unit; unassigned indicator takes the slack.
        model.add(sum(row) + unassigned_var == 1)

    # Create actual cabin assignment variables (supports downgrade but not upgrade).
    _build_cabin_assignment_vars(ctx, applicable)

    # Create seat-usage variables per flight per cabin
    _build_seat_usage_vars(ctx)

    # 批次规则来自执行配置,不依赖 LLM 是否生成额外约束类型。
    _apply_batch_matching(ctx)

    # 直航口径同样必须落实到候选层。
    _apply_direct_only_policy(ctx)

    # Apply each constraint via dispatch
    for c in applicable:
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
    """每个物理航段/舱位一个全局占用变量,跨 Pair 汇总实际人数。

    旧实现对每个 Pair 分别添加 ``seats_used == 该 Pair 人数`` 等式,多个 Pair
    引用同一物理航班时会互相冲突或漏算。现在只保留一条聚合等式;同一旅客
    在一个 Pair 中重复经过同一物理 Leg 也只贡献一次。
    """
    model = ctx.model
    upper_bound = max(1, len(ctx.person_by_id))

    for physical in ctx.physical_legs:
        ctx.seats_used[physical.id] = {}
        for cabin in CABIN_NAMES:
            var = model.new_int_var(
                0, upper_bound, f"seats_{physical.id}_{cabin}"
            )
            ctx.seats_used[physical.id][cabin] = var

    terms_by_physical: dict[tuple[str, str], list[Any]] = {}
    for pi, pair in enumerate(ctx.flight_pairs):
        for physical_id in ctx.pair_physical_legs.get(pi, []):
            if physical_id not in ctx.seats_used:
                continue
            for cabin in CABIN_NAMES:
                terms = [
                    ctx.cabin_x[(person_id, pi, cabin)]
                    for person_id in ctx.person_by_id
                    if (person_id, pi, cabin) in ctx.cabin_x
                ]
                if terms:
                    terms_by_physical.setdefault((physical_id, cabin), []).extend(terms)

    for physical in ctx.physical_legs:
        for cabin in CABIN_NAMES:
            terms = terms_by_physical.get((physical.id, cabin), [])
            ctx.model.add(ctx.seats_used[physical.id][cabin] == sum(terms))

    # 备注用量上限(2026-12-30 拍板):备注只帽本方案在该段的用量,
    # 不进共享池 min;池容量仍按公式值在容量约束层执行。
    for physical in ctx.physical_legs:
        for cabin in CABIN_NAMES:
            caps = physical.usage_caps.get(cabin)
            if not caps:
                continue
            for pi, pair in enumerate(ctx.flight_pairs):
                cap = caps.get(pair.id)
                if cap is None:
                    continue
                cap_terms = [
                    ctx.cabin_x[(person_id, pi, cabin)]
                    for person_id in ctx.person_by_id
                    if (person_id, pi, cabin) in ctx.cabin_x
                ]
                if cap_terms:
                    model.add(sum(cap_terms) <= cap)
                if cap <= 0:
                    for person_id in ctx.person_by_id:
                        ctx.disabled_cabins.add((person_id, pi, cabin))


# === Constraint Handlers ===


def _add_convenience_penalty(ctx: CompilerContext, expr, bound: int) -> None:
    """追加一项便利度罚分,并记录其可达上界(变量均为 0/1,上界=系数)。

    solver 的 total_conv 目标变量上界由各项实际上界求和得出;
    新增罚分项必须走本函数,否则触发 solver 的防御性放大上界。
    """
    ctx.convenience_penalties.append(expr)
    ctx.convenience_penalty_bounds.append(max(0, int(bound)))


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


def _cabin_unavailable_for_pair(physical, cabin: str, pair_id: str) -> bool:
    """该舱位对本方案不可用:池容量未知/为 0,或本方案备注用量上限为 0。"""
    capacity = physical.capacities.get(cabin)
    if capacity is None or capacity <= 0:
        return True
    usage_cap = (physical.usage_caps.get(cabin) or {}).get(pair_id)
    return usage_cap is not None and usage_cap <= 0


def _handle_cabin_eligibility(ctx: CompilerContext, c: ConstraintIR):
    """Block a pair only when a person's allowed cabins are all unavailable.

    新格式按行程内全部物理航段判断舱位可用,任一 Leg 没有该舱位即不可选。
    """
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
                    physical_ids = (
                        ctx.flight_physical_legs.get(outbound.id, [])
                        + ctx.flight_physical_legs.get(returning.id, [])
                    )
                    if not physical_ids:
                        unavailable.append(cabin)
                        continue
                    if any(
                        _cabin_unavailable_for_pair(
                            ctx.physical_by_id[physical_id], cabin, pair.id
                        )
                        for physical_id in physical_ids
                    ):
                        var = ctx.cabin_x.get((person_id, pi, cabin))
                        if var is not None:
                            ctx.model.add(var == 0)
                        ctx.disabled_cabins.add((person_id, pi, cabin))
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
                    ctx.disabled_cabins.add((person_id, pi, cabin))


def _handle_capacity(ctx: CompilerContext, c: ConstraintIR):
    """Basic capacity: physical seats_used <= 物理航段有效容量。

    新格式的合法 0 容量也约束为 0;未知 None 在编译前已阻断。
    旧格式兼容投影保留原 cap > 0 才约束的行为。
    新口径(2026-12-29)下 None = 空舱位不可用,占用硬约束为 0(客户口径"容量 0")。
    """
    blank_as_zero = (
        ctx.effective_config.capacity_basis == CAPACITY_RESERVED_PLUS_EXTRA
    )
    for physical in ctx.physical_legs:
        for cabin in CABIN_NAMES:
            cap = physical.capacities.get(cabin)
            if cap is None:
                if blank_as_zero and not physical.legacy_projected:
                    ctx.model.add(ctx.seats_used[physical.id][cabin] <= 0)
                continue
            if physical.legacy_projected and cap <= 0:
                continue
            ctx.model.add(ctx.seats_used[physical.id][cabin] <= cap)
            if cap <= 0:
                for pi, physical_ids in ctx.pair_physical_legs.items():
                    if physical.id in physical_ids:
                        for person_id in ctx.person_by_id:
                            ctx.disabled_cabins.add((person_id, pi, cabin))


def _handle_capacity_ratio(ctx: CompilerContext, c: ConstraintIR):
    """seats_used <= floor(max_ratio * 物理总容量),每个物理航段只取整一次。

    新口径(2026-12-29)下 None = 空舱位不可用,占用硬约束为 0。
    """
    max_ratio = c.params.get("max_ratio", 0.8)
    blank_as_zero = (
        ctx.effective_config.capacity_basis == CAPACITY_RESERVED_PLUS_EXTRA
    )
    for physical in ctx.physical_legs:
        for cabin in CABIN_NAMES:
            cap = physical.capacities.get(cabin)
            if cap is None:
                if blank_as_zero and not physical.legacy_projected:
                    ctx.model.add(ctx.seats_used[physical.id][cabin] <= 0)
                continue
            if physical.legacy_projected and cap <= 0:
                continue
            limit = int(math.floor(cap * max_ratio))
            ctx.model.add(ctx.seats_used[physical.id][cabin] <= limit)
            if limit <= 0:
                for pi, physical_ids in ctx.pair_physical_legs.items():
                    if physical.id in physical_ids:
                        for person_id in ctx.person_by_id:
                            ctx.disabled_cabins.add((person_id, pi, cabin))


def _handle_pool_capacity_with_tolerance(ctx: CompilerContext, c: ConstraintIR):
    """池容量 = 池内物理航段席位配额。

    - 池内同一物理航段只计一次容量;used 为 Leg 占用次数;
    - 去程与回程同一池(2026-12-28 口径修订,参考老做法,+10 弹性两个方向都适用);
    - 1224 客户口径只有同一口岸、同一批次、多航司池可加 10 缺口;
      单航司池只允许 sum(used) <= sum(available),且 80% 硬上限优先。
    """
    tolerance = c.params.get("tolerance", 10)
    customer_formula = (
        ctx.effective_config.capacity_basis == CAPACITY_RESERVED_PLUS_EXTRA
    )

    pools: dict[tuple, list[str]] = {}
    for f in ctx.flights:
        port = f.attrs.get("口岸", "")
        if "(" in port:
            port = port.split("(")[0]
        default_batch = ctx.effective_config.batch_default if customer_formula else 0
        batch = _int_or_none(f.attrs.get("批次"))
        if batch is None:
            batch = default_batch
        key = (port, batch)
        for physical_id in ctx.flight_physical_legs.get(f.id, []):
            if physical_id not in pools.setdefault(key, []):
                pools[key].append(physical_id)

    for key, physical_ids in pools.items():
        if customer_formula:
            airlines = {
                str(ctx.physical_by_id[physical_id].attrs.get("航司") or "").strip()
                for physical_id in physical_ids
            }
            airlines.discard("")
            pool_tolerance = (
                tolerance
                if ctx.effective_config.capacity_flex_scope == "all_same_port_batch"
                or len(airlines) >= 2
                else 0
            )
        else:
            pool_tolerance = tolerance
        for cabin in CABIN_NAMES:
            total_cap = 0
            for physical_id in physical_ids:
                cap = ctx.physical_by_id[physical_id].capacities.get(cabin)
                if cap is None:
                    continue
                total_cap += cap
            if total_cap == 0 and ctx.leg_view and ctx.leg_view.legacy:
                continue
            pool_sum = sum(
                ctx.seats_used[physical_id][cabin]
                for physical_id in physical_ids
                if physical_id in ctx.seats_used
            )
            ctx.model.add(pool_sum <= total_cap + pool_tolerance)


def _itinerary_is_lcc(ctx: CompilerContext, flight_id: str) -> bool | None:
    """任一物理 Leg 为廉航则整个行程含廉航;未知不得默认 False。"""
    flight = ctx.flight_by_id.get(flight_id)
    values = []
    for physical_id in ctx.flight_physical_legs.get(flight_id, []):
        physical = ctx.physical_by_id.get(physical_id)
        if physical is None:
            continue
        value = physical.attrs.get("是否廉航")
        if value is None and flight is not None:
            value = flight.attrs.get("是否含廉航")
        values.append(value)
    if any(value is True for value in values):
        return True
    if any(value is None for value in values):
        return None
    return False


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
        outbound_lcc = _itinerary_is_lcc(ctx, outbound.id)
        return_lcc = _itinerary_is_lcc(ctx, str(pair.attrs.get("return", "")))
        if outbound_lcc is None or return_lcc is None:
            raise EffectiveConfigError(
                f"航班对 {pair.id} 的廉航属性未知,禁止按非廉航求解"
            )
        if outbound_lcc or return_lcc:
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
                _add_convenience_penalty(ctx, ctx.x[ui][pi] * weight, weight)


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
                    _add_convenience_penalty(ctx, ctx.x[ui][pi] * weight, weight)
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
                    _add_convenience_penalty(ctx, not_same * (weight // 2), weight // 2)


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
    """If a city has a Y-only port, keep all its units at that port.

    口岸舱位按物理航段去重统计,跨口岸共享 Leg 在每个口岸各计一次。
    """
    group_by = c.params.get("group_by", "属地城市")
    port_caps: dict[str, dict[str, float]] = {}
    seen_by_port: dict[str, set[str]] = {}
    for flight in ctx.flights:
        port = _normalise_port(flight.attrs.get("口岸", ""))
        caps = port_caps.setdefault(port, {"F": 0, "C": 0, "Y": 0})
        seen = seen_by_port.setdefault(port, set())
        for physical_id in ctx.flight_physical_legs.get(flight.id, []):
            if physical_id in seen:
                continue
            seen.add(physical_id)
            for cabin in CABIN_NAMES:
                caps[cabin] += ctx.physical_by_id[physical_id].capacities.get(cabin) or 0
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


# 分发表由注册表派生:每个 spec 的 compile_handler 按名绑定到本模块的
# _handle_* 函数(编译实现本期不变)。spec 指向不存在的函数时导入即报错。
HANDLERS: dict[ConstraintType, Any] = {
    ConstraintType(spec.name): globals()[spec.compile_handler]
    for spec in SPEC_REGISTRY.values()
}
