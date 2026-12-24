# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""有效物理航段视图与确认值派生。

阶段二的唯一事实源:
- 原始 ``leg`` 仍是来源行证据,不改写;
- 求解按确认后的共享物理身份归并为 ``PhysicalLeg``;
- 容量、占用、规则证据、stats 和成本都消费这一层视图;
- 旧资源/直接构造的 ResourceSet 没有 leg 时,按 flight 同 ID 兼容投影。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping

from .preflight import evaluate_preflight
from .resources import CABIN_NAMES, ResourceSet

CAPACITY_TOTAL_ONLY = "total_only"
COST_OPTIMIZE = "optimize"
COST_WITHOUT_OBJECTIVE = "not_run_missing_price"
COST_CONFIRMED_WITHOUT = "not_run_confirmed_without_cost"
COST_UNRESOLVED = "unresolved"


class EffectiveConfigError(ValueError):
    """有效求解配置无法安全执行时阻断。"""


@dataclass(frozen=True)
class EffectiveConfig:
    """同一 file_version 的确认存储派生出的求解参数。"""

    capacity_basis: str | None = CAPACITY_TOTAL_ONLY
    cost_mode: str = COST_OPTIMIZE
    cost_reason: str = ""
    require_complete_prices: bool = False
    merge_candidate_keys: tuple[str, ...] = ()
    time_window_basis: str | None = None
    file_version: str | None = None
    confirmation_values: Mapping[str, str] = field(default_factory=dict)


@dataclass
class PhysicalLeg:
    """归并后的物理航段;source_leg_ids 保留全部来源行。"""

    id: str
    source_leg_ids: list[str]
    attrs: dict[str, Any]
    capacities: dict[str, int | None]
    legacy_projected: bool = False
    sources: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class EffectiveLegView:
    physical_legs: list[PhysicalLeg]
    by_id: dict[str, PhysicalLeg]
    leg_to_physical: dict[str, str]
    flight_legs: dict[str, list[str]]
    pair_legs: dict[str, list[str]]
    legacy: bool
    unknown_capacity: list[tuple[str, str]] = field(default_factory=list)

    def physical_id_for_leg(self, leg_id: str) -> str:
        return self.leg_to_physical[leg_id]


def _confirmed_value(state: Mapping[str, Any], code: str) -> str | None:
    for issue in state.get("issues", []):
        if issue.get("code") != code:
            continue
        if issue.get("confirmation_status") != "confirmed":
            continue
        record = issue.get("confirmation") or {}
        value = record.get("value")
        if isinstance(value, str):
            return value
    return None


def _confirmed_issue(state: Mapping[str, Any], code: str) -> Mapping[str, Any] | None:
    for issue in state.get("issues", []):
        if (
            issue.get("code") == code
            and issue.get("confirmation_status") == "confirmed"
        ):
            return issue
    return None


def derive_effective_config(
    report: Mapping[str, Any],
    store: Mapping[str, Any] | None,
) -> EffectiveConfig:
    """把同 file_version 的确认值落实为求解参数;旧确认自然失效。"""
    state = evaluate_preflight(report, store)
    values: dict[str, str] = {}

    capacity_basis = _confirmed_value(state, "capacity_basis_unconfirmed")
    if capacity_basis is not None:
        values["capacity_basis"] = capacity_basis
    elif any(
        issue.get("code") == "capacity_basis_unconfirmed"
        for issue in state.get("issues", [])
    ):
        # 报告存在但未确认:不能猜公式。Solver 门禁会阻断,这里保留 None 供诊断。
        capacity_basis = None
    else:
        # 旧格式/无容量口径问题的报告默认 total_only。
        capacity_basis = CAPACITY_TOTAL_ONLY

    merge_keys: list[str] = []
    merge_values: list[str] = []
    for issue in state.get("issues", []):
        if issue.get("code") != "shared_leg_terminal_conflict":
            continue
        if issue.get("confirmation_status") != "confirmed":
            continue
        value = (issue.get("confirmation") or {}).get("value")
        merge_values.append(str(value))
        if value == "same_physical_flight":
            evidence = issue.get("evidence") or {}
            candidate_key = evidence.get("candidate_key")
            if candidate_key:
                merge_keys.append(str(candidate_key))
    if merge_values:
        values["shared_leg_terminal_conflict"] = ",".join(merge_values)

    price_issue = _confirmed_issue(state, "price_incomplete")
    cost_mode = COST_OPTIMIZE
    cost_reason = ""
    require_complete = False
    if price_issue is not None:
        value = (price_issue.get("confirmation") or {}).get("value")
        values["price_incomplete"] = str(value)
        if value == "solve_without_cost_objective":
            cost_mode = COST_CONFIRMED_WITHOUT
            cost_reason = "已确认缺少成本目标继续求解"
        elif value == "provide_prices":
            cost_mode = COST_OPTIMIZE
            require_complete = True
        else:
            cost_mode = COST_UNRESOLVED
            cost_reason = f"不支持的缺价确认值:{value}"
    elif any(
        issue.get("code") == "price_incomplete"
        for issue in state.get("issues", [])
    ):
        cost_mode = COST_UNRESOLVED
        cost_reason = "缺价模式未确认"

    time_basis = _confirmed_value(state, "time_window_basis_unconfirmed")
    if time_basis is not None:
        values["time_window_basis"] = time_basis
    flex_scope = _confirmed_value(state, "capacity_flex_scope_unconfirmed")
    if flex_scope is not None:
        values["capacity_flex_scope"] = flex_scope
    direct_only = _confirmed_value(state, "direct_only_conflict")
    if direct_only is not None:
        values["direct_only"] = direct_only

    return EffectiveConfig(
        capacity_basis=capacity_basis,
        cost_mode=cost_mode,
        cost_reason=cost_reason,
        require_complete_prices=require_complete,
        merge_candidate_keys=tuple(merge_keys),
        time_window_basis=time_basis,
        file_version=str(report.get("file_version")) if report.get("file_version") is not None else None,
        confirmation_values=values,
    )


def _cabin_values(attrs: Mapping[str, Any], *, legacy: bool) -> dict[str, int | None]:
    capacities = attrs.get("总机位")
    if not isinstance(capacities, Mapping):
        capacities = {}
    result: dict[str, int | None] = {}
    for cabin in CABIN_NAMES:
        if cabin in capacities:
            value = capacities[cabin]
            if value is None:
                result[cabin] = None
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                result[cabin] = None
            else:
                result[cabin] = int(value)
        else:
            # 旧格式缺键历来按 0;新格式解析器总会写出 F/C/Y 键,缺键视为未知。
            result[cabin] = 0 if legacy else None
    return result


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def build_effective_leg_view(
    resources: ResourceSet,
    config: EffectiveConfig | None = None,
) -> EffectiveLegView:
    """建立有效物理航段视图,保留来源证据并计算每航段引用关系。"""
    config = config or EffectiveConfig()
    flights = {flight.id: flight for flight in resources.flights}
    legs = {leg.id: leg for leg in resources.legs}
    has_itinerary = any(flight.attrs.get("leg_ids") for flight in resources.flights)

    physical_legs: list[PhysicalLeg] = []
    leg_to_physical: dict[str, str] = {}
    legacy = not has_itinerary

    if legacy:
        for flight in resources.flights:
            attrs = dict(flight.attrs)
            attrs.setdefault("航班号", flight.id)
            physical = PhysicalLeg(
                id=flight.id,
                source_leg_ids=[flight.id],
                attrs=attrs,
                capacities=_cabin_values(attrs, legacy=True),
                legacy_projected=True,
                sources=[{
                    "leg_id": flight.id,
                    "来源工作表": attrs.get("来源工作表"),
                    "来源行": attrs.get("来源行"),
                }],
            )
            physical_legs.append(physical)
            leg_to_physical[flight.id] = flight.id
    else:
        groups: dict[str, list[str]] = {}
        for leg in resources.legs:
            attrs = leg.attrs
            shared_id = str(attrs.get("共享航段ID") or leg.id)
            candidate_key = attrs.get("共享候选键")
            if candidate_key and str(candidate_key) in config.merge_candidate_keys:
                key = f"MERGED:{candidate_key}"
            else:
                key = f"SHARED:{shared_id}"
            groups.setdefault(key, []).append(leg.id)
        for key, source_ids in groups.items():
            source_legs = [legs[source_id] for source_id in source_ids]
            first = source_legs[0]
            attrs = dict(first.attrs)
            if key.startswith("MERGED:"):
                attrs["共享航段ID"] = key.removeprefix("MERGED:")
                attrs["归并来源"] = [
                    {
                        "leg_id": source.id,
                        "来源工作表": source.attrs.get("来源工作表"),
                        "来源行": source.attrs.get("来源行"),
                        "共享航段ID": source.attrs.get("共享航段ID"),
                        "到达航站楼": source.attrs.get("到达航站楼"),
                    }
                    for source in source_legs
                ]
            capacities = {
                cabin: _cabin_values(first.attrs, legacy=False)[cabin]
                for cabin in CABIN_NAMES
            }
            for cabin in CABIN_NAMES:
                values = {
                    _cabin_values(source.attrs, legacy=False)[cabin]
                    for source in source_legs
                }
                if len(values) > 1:
                    # 归并来源属性不一致,不允许猜一个容量。
                    capacities[cabin] = None
            physical = PhysicalLeg(
                id=str(attrs.get("共享航段ID") or first.id)
                if not key.startswith("MERGED:") else key,
                source_leg_ids=list(source_ids),
                attrs=attrs,
                capacities=capacities,
                sources=[
                    {
                        "leg_id": source.id,
                        "来源工作表": source.attrs.get("来源工作表"),
                        "来源行": source.attrs.get("来源行"),
                        "共享航段ID": source.attrs.get("共享航段ID"),
                        "到达航站楼": source.attrs.get("到达航站楼"),
                    }
                    for source in source_legs
                ],
            )
            physical_legs.append(physical)
            for source_id in source_ids:
                leg_to_physical[source_id] = physical.id

    by_id = {physical.id: physical for physical in physical_legs}

    flight_legs: dict[str, list[str]] = {}
    for flight in resources.flights:
        raw_leg_ids = flight.attrs.get("leg_ids")
        if raw_leg_ids:
            physical_ids = []
            for leg_id in raw_leg_ids:
                if leg_id not in leg_to_physical:
                    raise EffectiveConfigError(
                        f"行程 {flight.id} 引用不存在的物理航段 {leg_id}"
                    )
                physical_ids.append(leg_to_physical[leg_id])
            flight_legs[flight.id] = _dedupe(physical_ids)
        else:
            flight_legs[flight.id] = [flight.id]

    pair_legs: dict[str, list[str]] = {}
    for pair in resources.flight_pairs:
        outbound = str(pair.attrs.get("outbound", ""))
        returning = str(pair.attrs.get("return", ""))
        combined = list(flight_legs.get(outbound, [])) + list(
            flight_legs.get(returning, [])
        )
        pair_legs[pair.id] = _dedupe(combined)

    referenced = {
        physical_id
        for pair in resources.flight_pairs
        for physical_id in pair_legs.get(pair.id, [])
    }
    unknown_capacity = [
        (physical.id, cabin)
        for physical in physical_legs
        if physical.id in referenced
        for cabin in CABIN_NAMES
        if physical.capacities.get(cabin) is None
    ]

    return EffectiveLegView(
        physical_legs=physical_legs,
        by_id=by_id,
        leg_to_physical=leg_to_physical,
        flight_legs=flight_legs,
        pair_legs=pair_legs,
        legacy=legacy,
        unknown_capacity=unknown_capacity,
    )


def money_to_cents(value: Any) -> int:
    """统一按两位小数半进位转整数分,避免 CP-SAT 浮点/舍入分歧。"""
    amount = Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(amount * 100)


def cents_to_amount(cents: int) -> int | float:
    if cents % 100 == 0:
        return cents // 100
    return cents / 100


def format_cents(cents: int | None) -> int | float | str:
    if cents is None:
        return ""
    return cents_to_amount(cents)


def _price_and_tax(attrs: Mapping[str, Any], cabin: str) -> tuple[int | None, int | None]:
    """读取一个方向的票价/税费;返回 (票价分, 税费分),缺价为 None。"""
    prices = attrs.get("团队票价")
    if not isinstance(prices, Mapping):
        return None, None
    if cabin in prices:
        price = prices[cabin]
        if price is None:
            return None, None
    else:
        # 旧格式映射缺键按合法 0;新格式解析器不会写团队票价。
        price = 0
    if "税费" in attrs:
        tax = attrs.get("税费")
        if tax is None:
            return None, None
    else:
        tax = 0
    return money_to_cents(price), money_to_cents(tax)


def itinerary_cabin_cost_parts(
    view: EffectiveLegView,
    resources: ResourceSet,
    itinerary_id: str,
    cabin: str,
) -> tuple[int | None, int | None, str]:
    """完整 Itinerary 的 (票价分, 税费分, 原因);任一 Leg 缺价则整体未知。"""
    flights = {flight.id: flight for flight in resources.flights}
    flight = flights.get(itinerary_id)
    if flight is None:
        return None, None, f"行程不存在:{itinerary_id}"

    direct_price, direct_tax = _price_and_tax(flight.attrs, cabin)
    if direct_price is not None:
        return direct_price, direct_tax, ""

    physical_ids = view.flight_legs.get(itinerary_id, [])
    if not physical_ids:
        return None, None, f"行程无物理航段:{itinerary_id}"

    price_total = 0
    tax_total = 0
    itinerary_tax_used = False
    itinerary_tax = flight.attrs.get("税费")
    for physical_id in physical_ids:
        physical = view.by_id.get(physical_id)
        if physical is None:
            return None, None, f"物理航段不存在:{physical_id}"
        leg_price, leg_tax = _price_and_tax(physical.attrs, cabin)
        if leg_price is None:
            return None, None, f"{itinerary_id}/{cabin} 缺少票价或税费"
        price_total += leg_price
        if "税费" in physical.attrs:
            tax_total += leg_tax or 0
        elif itinerary_tax is not None:
            itinerary_tax_used = True
    if itinerary_tax_used:
        if itinerary_tax is None:
            return None, None, f"{itinerary_id}/{cabin} 缺少税费"
        tax_total += money_to_cents(itinerary_tax)
    return price_total, tax_total, ""


def pair_cabin_cost(
    view: EffectiveLegView,
    resources: ResourceSet,
    pair: Any,
    cabin: str,
) -> tuple[int | None, str]:
    """完整往返成本(分);共享 Leg 容量去重但成本逐旅客计。"""
    total = 0
    reasons = []
    for direction, key in (("去程", "outbound"), ("回程", "return")):
        itinerary_id = str(pair.attrs.get(key, ""))
        price, tax, reason = itinerary_cabin_cost_parts(
            view, resources, itinerary_id, cabin
        )
        if price is None or tax is None:
            reasons.append(reason or f"{direction}缺价:{itinerary_id}/{cabin}")
            continue
        total += price + tax
    if reasons:
        return None, "；".join(reasons)
    return total, ""


def physical_capacity(
    view: EffectiveLegView,
    physical_id: str,
    cabin: str,
) -> int | None:
    physical = view.by_id[physical_id]
    return physical.capacities.get(cabin)


def physical_used_by_pair(
    view: EffectiveLegView,
    pair_id: str,
) -> list[str]:
    """一个 Pair 实际占用的物理 Leg(同一物理 Leg 只计一次)。"""
    return list(view.pair_legs.get(pair_id, []))