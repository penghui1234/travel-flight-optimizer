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

import re
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping

from .preflight import evaluate_preflight
from .execution import (
    CAPACITY_RESERVED_PLUS_EXTRA,
    CAPACITY_TOTAL_ONLY,
    ExecutionConfig,
)
from .resources import CABIN_NAMES, ResourceSet

COST_OPTIMIZE = "optimize"
COST_WITHOUT_OBJECTIVE = "not_run_missing_price"
COST_CONFIRMED_WITHOUT = "not_run_confirmed_without_cost"
COST_UNRESOLVED = "unresolved"

DIRECT_PROVIDED_PLAN_ONLY = "provided_plan_only"
DIRECT_NO_TRANSFER = "direct_only_no_transfer"
_DIRECT_ONLY_MODES = frozenset({DIRECT_PROVIDED_PLAN_ONLY, DIRECT_NO_TRANSFER})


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
    # 1224 条件执行口径
    batch_rule_enabled: bool = False
    batch_default: int = 1
    lcc_default_applied: bool = False
    household_skipped: bool = False
    connection_skipped: bool = False
    nearest_port_skipped: bool = False
    transfer_time_basis: str | None = None
    execution_config_version: str | None = None
    capacity_flex_scope: str = "multi_airline_only"
    direct_only_interpretation: str = "provided_plan_only"

@dataclass
class PhysicalLeg:
    """归并后的物理航段;source_leg_ids 保留全部来源行。"""

    id: str
    source_leg_ids: list[str]
    attrs: dict[str, Any]
    capacities: dict[str, int | None]
    legacy_projected: bool = False
    sources: list[dict[str, Any]] = field(default_factory=list)
    # capacities 为求解有效容量(1224 公式下是 available_L);
    # total_capacities 保留来源总承运人数,供冲突检查与报告。
    total_capacities: dict[str, int | None] = field(default_factory=dict)
    capacity_evidence: dict[str, Any] = field(default_factory=dict)
    # 备注用量上限(2026-12-30 拍板):cabin -> {pair_id: 上限};
    # 只帽本方案在该段的用量,不进共享池 min。
    usage_caps: dict[str, dict[str, int]] = field(default_factory=dict)


@dataclass
class EffectiveLegView:
    physical_legs: list[PhysicalLeg]
    by_id: dict[str, PhysicalLeg]
    leg_to_physical: dict[str, str]
    flight_legs: dict[str, list[str]]
    pair_legs: dict[str, list[str]]
    legacy: bool
    unknown_capacity: list[tuple[str, str]] = field(default_factory=list)
    capacity_conflicts: list[dict[str, Any]] = field(default_factory=list)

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

    exec_raw = report.get("execution_config")
    exec_config: ExecutionConfig | None = None
    if isinstance(exec_raw, Mapping):
        known = ExecutionConfig().to_dict()
        exec_values = {key: exec_raw[key] for key in known if key in exec_raw}
        rank_values = exec_values.get("rank_rule_values")
        if isinstance(rank_values, Mapping):
            exec_values["rank_rule_values"] = tuple(sorted(rank_values.items()))
        exec_config = ExecutionConfig(**exec_values)

    capacity_basis = _confirmed_value(state, "capacity_basis_unconfirmed")
    if capacity_basis is not None:
        values["capacity_basis"] = capacity_basis
    elif any(
        issue.get("code") == "capacity_basis_unconfirmed"
        for issue in state.get("issues", [])
    ):
        # 报告存在但未确认:不能猜公式。Solver 门禁会阻断,这里保留 None 供诊断。
        capacity_basis = None
    elif exec_config is not None:
        capacity_basis = exec_config.capacity_formula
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
        if direct_only not in _DIRECT_ONLY_MODES:
            raise EffectiveConfigError(
                f"不支持的直航确认值:{direct_only};请重新选择明确口径"
            )
        values["direct_only"] = direct_only
        direct_mode = direct_only
    elif exec_config is not None:
        direct_mode = exec_config.direct_only_interpretation
    else:
        direct_mode = DIRECT_PROVIDED_PLAN_ONLY
    if direct_mode not in _DIRECT_ONLY_MODES:
        raise EffectiveConfigError(
            f"不支持的直航执行口径:{direct_mode};禁止猜测"
        )

    transfer_values = [
        str((issue.get("confirmation") or {}).get("value"))
        for issue in state.get("issues", [])
        if issue.get("code") == "transfer_time_mismatch"
        and issue.get("confirmation_status") == "confirmed"
    ]
    transfer_basis = None
    if transfer_values and all(
        value == "use_annotated_transfer_time" for value in transfer_values
    ):
        transfer_basis = "use_annotated_transfer_time"
        values["transfer_time_mismatch"] = transfer_basis

    return EffectiveConfig(
        capacity_basis=capacity_basis,
        cost_mode=cost_mode,
        cost_reason=cost_reason,
        require_complete_prices=require_complete,
        merge_candidate_keys=tuple(merge_keys),
        time_window_basis=time_basis,
        file_version=str(report.get("file_version")) if report.get("file_version") is not None else None,
        confirmation_values=values,
        batch_rule_enabled=bool(
            exec_config is not None
            and exec_config.data_presence.get("requires_batch")
        ),
        batch_default=exec_config.batch_default if exec_config is not None else 1,
        lcc_default_applied=bool(
            exec_config is not None and exec_config.lcc_mode == "default_non_lcc"
        ),
        household_skipped=bool(
            exec_config is not None
            and exec_config.household_mode == "skip_missing_data"
        ),
        connection_skipped=bool(
            exec_config is not None
            and exec_config.connection_mode == "skip_missing_data"
        ),
        nearest_port_skipped=bool(
            exec_config is not None
            and exec_config.nearest_port_mode == "skip_missing_data"
        ),
        transfer_time_basis=transfer_basis,
        execution_config_version=exec_config.version if exec_config is not None else None,
        capacity_flex_scope=(
            flex_scope
            or (exec_config.capacity_flex_scope if exec_config is not None else "multi_airline_only")
        ),
        direct_only_interpretation=direct_mode,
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


def _pair_capacity_value(
    pair: Any,
    field_names: tuple[str, ...],
    cabin: str,
) -> tuple[int, bool]:
    """读取 Pair 方案级已预订/追加;空白按 0 并返回 blank 标记。"""
    attrs = pair.attrs if hasattr(pair, "attrs") else pair
    values = None
    for name in field_names:
        candidate = attrs.get(name)
        if isinstance(candidate, Mapping):
            values = candidate
            break
    if values is None or cabin not in values or values.get(cabin) is None:
        return 0, True
    value = values.get(cabin)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0, True
    return int(value), False


# 备注「剩余 N 个公务舱」的结构化属性名(按舱位)。
_REMARK_REMAINING_ATTRS = {"C": "备注剩余公务舱"}
# 旧资源文档没有结构化属性时,从备注原文按同一规则补提取。
_REMARK_BUSINESS_REMAINING_RE = re.compile(r"剩余\s*(\d+)\s*个\s*公务舱")
# 备注「已没有公务舱」及同义写法(2026-12-30 客户拍板):公务舱可用数 0;
# 备注全文含数字时不按本规则匹配,避免与数量表述冲突。
_REMARK_BUSINESS_SOLD_OUT_RE = re.compile(r"(?:已(?:经)?)?(?:没有|无)\s*公务舱")


def _pair_remark_remaining(pair: Any, cabin: str) -> int | None:
    """读取 Pair 备注中的公务舱可用数;优先结构化属性,回退备注原文。

    「剩余 N 个公务舱」→ N;「已没有公务舱」「已无公务舱」「没有公务舱」→ 0。
    """
    attr_name = _REMARK_REMAINING_ATTRS.get(cabin)
    if attr_name is None:
        return None
    attrs = pair.attrs if hasattr(pair, "attrs") else pair
    value = attrs.get(attr_name)
    if value is not None and not isinstance(value, bool) and isinstance(value, (int, float)):
        return int(value)
    remark = attrs.get("备注")
    if remark is None:
        return None
    text = str(remark)
    match = _REMARK_BUSINESS_REMAINING_RE.search(text)
    if match:
        return int(match.group(1))
    if _REMARK_BUSINESS_SOLD_OUT_RE.search(text) and not re.search(r"\d", text):
        return 0
    return None


def _apply_available_capacity_formula(
    physical_legs: list[PhysicalLeg],
    pairs: list[Any],
    pair_legs: Mapping[str, list[str]],
    *,
    legacy: bool = False,
) -> None:
    """1224 客户容量口径(2026-12-30 修订):按航段按舱位独立判定。

    新口径(仅 1224 多航段格式):
    - 备注「剩余 N 个公务舱」/「已没有公务舱」(=0)只作**本方案**在该段的
      公务舱**用量上限**(usage_cap,覆盖该方案自己的公式用量),
      同一备注值作用于该方案全部物理航段,**不进共享池 min**(2026-12-30 拍板);
    - 共享物理航段被多个 Pair 引用时,共享池容量 = 各引用方案公式值
      (已预订团位 + 计划追加机位)的保守非加总 min,备注值不参与;
    - 无备注舱位:available_raw = 已预订团位 + 计划追加机位,
      总承运人数不再参与计算,单侧空白按 0;
    - 已预订与追加均空白:该舱位不参与池 min;全部引用方案均空白时
      该舱位不可用(capacities=None,候选层排除),只排除本舱位,
      同航班其他有数舱位照常可用;
    - 公式值全空白但有备注值时,池容量按备注值兜底,
      保持非共享段备注-only 场景行为不变。

    legacy 旧格式保持 2026-12-29 前行为不变:
    available_raw = total - reserved + extra,空白按 0;备注不读取。
    """
    pair_by_id = {pair.id: pair for pair in pairs}
    for physical in physical_legs:
        for cabin in CABIN_NAMES:
            total = physical.total_capacities.get(cabin)
            if legacy and total is None:
                physical.capacities[cabin] = None
                continue
            pair_entries: list[dict[str, Any]] = []
            usage_caps: dict[str, int] = {}
            for pair_id, physical_ids in pair_legs.items():
                if physical.id not in physical_ids:
                    continue
                pair = pair_by_id.get(pair_id)
                remark_remaining = (
                    None if legacy else _pair_remark_remaining(pair, cabin)
                )
                if remark_remaining is not None:
                    # 备注只帽本方案用量,不进共享池 min(2026-12-30 拍板)。
                    usage_caps[pair_id] = max(0, remark_remaining)
                reserved, reserved_blank = _pair_capacity_value(
                    pair, ("已预订团位", "已预订团位数量"), cabin
                )
                extra, extra_blank = _pair_capacity_value(
                    pair, ("计划追加机位", "计划追加机位数量"), cabin
                )
                if legacy:
                    pair_entries.append({
                        "pair_id": pair_id,
                        "reserved": reserved,
                        "reserved_blank": reserved_blank,
                        "extra": extra,
                        "extra_blank": extra_blank,
                        "available_raw": (total or 0) - reserved + extra,
                    })
                    continue
                entry: dict[str, Any] = {"pair_id": pair_id}
                if remark_remaining is not None:
                    entry.update({
                        "source": "remark_remaining",
                        "remark_remaining": remark_remaining,
                        "usage_cap": max(0, remark_remaining),
                    })
                if reserved_blank and extra_blank:
                    # 空舱位:公式值空白,不参与池 min。
                    entry["unavailable_blank"] = True
                    pair_entries.append(entry)
                    continue
                entry.update({
                    "reserved": reserved,
                    "reserved_blank": reserved_blank,
                    "extra": extra,
                    "extra_blank": extra_blank,
                    "available_raw": reserved + extra,
                })
                pair_entries.append(entry)
            valued = [
                max(0, entry["available_raw"])
                for entry in pair_entries
                if "available_raw" in entry
            ]
            if valued:
                # 共享池容量 = 各引用方案公式值(已预订+追加)的 min。
                available = min(valued)
            elif usage_caps and len(pair_entries) == 1:
                # 公式值全空白时备注值兜底池容量:仅物理段被单一方案引用时
                # 按备注 min 兜底(非共享段备注行为不变)。
                available = min(usage_caps.values())
            elif usage_caps:
                # 共享段公式全空白(2026-12-30 审查应修-4):不取备注 min,
                # 避免一方案「已没有」连坐其他方案;池容量取各方案备注帽的
                # max,各方案仍由 usage_caps 独立约束。
                available = max(usage_caps.values())
            elif pair_entries:
                # 全部引用方案该舱位均空白:该舱位不可用。
                available = None
            elif total is not None:
                available = max(0, total)
            else:
                available = None
            physical.capacities[cabin] = available
            if usage_caps:
                physical.usage_caps[cabin] = usage_caps
            physical.capacity_evidence[cabin] = {
                "formula": (
                    "min(max(0, total - reserved + extra))"
                    if legacy
                    else "pool=min(reserved+extra); remark=per-pair usage cap"
                ),
                "total": total,
                "pairs": pair_entries,
                "available": available,
                "usage_caps": usage_caps or None,
                "blank_reserved_or_extra_as_zero": legacy,
                "unavailable_blank_excluded": not legacy,
            }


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
    capacity_conflicts: list[dict[str, Any]] = []

    if legacy:
        for flight in resources.flights:
            attrs = dict(flight.attrs)
            attrs.setdefault("航班号", flight.id)
            legacy_capacities = _cabin_values(attrs, legacy=True)
            physical = PhysicalLeg(
                id=flight.id,
                source_leg_ids=[flight.id],
                attrs=attrs,
                capacities=legacy_capacities,
                legacy_projected=True,
                sources=[{
                    "leg_id": flight.id,
                    "来源工作表": attrs.get("来源工作表"),
                    "来源行": attrs.get("来源行"),
                }],
                total_capacities=dict(legacy_capacities),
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
            capacities: dict[str, int | None] = {}
            total_capacities: dict[str, int | None] = {}
            for cabin in CABIN_NAMES:
                values = {
                    _cabin_values(source.attrs, legacy=False)[cabin]
                    for source in source_legs
                }
                non_null = {value for value in values if value is not None}
                total_capacities[cabin] = min(non_null) if non_null else None
                if len(non_null) > 1:
                    # 归并来源属性不一致:total_only 保持未知阻断;
                    # 客户容量公式下由下方冲突检查显式阻断,不静默取最小值。
                    capacities[cabin] = None
                    capacity_conflicts.append({
                        "physical_key": key,
                        "flight_no": first.attrs.get("航班号"),
                        "cabin": cabin,
                        "values": sorted(non_null),
                        "source_rows": [
                            source.attrs.get("来源行") for source in source_legs
                        ],
                    })
                else:
                    capacities[cabin] = total_capacities[cabin]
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
                total_capacities=total_capacities,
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

    if config.capacity_basis == CAPACITY_RESERVED_PLUS_EXTRA:
        _apply_available_capacity_formula(
            physical_legs, resources.flight_pairs, pair_legs, legacy=legacy
        )
    elif config.capacity_basis != CAPACITY_TOTAL_ONLY:
        raise EffectiveConfigError(
            f"容量公式未启用或未确认:{config.capacity_basis};禁止猜测口径"
        )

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
        # 新口径下已预订与追加均空白 -> 该舱位不可用是确定结论,不是未知容量;
        # 候选层已排除该舱位,不得在编译门禁阻断。
        and config.capacity_basis != CAPACITY_RESERVED_PLUS_EXTRA
    ]

    return EffectiveLegView(
        physical_legs=physical_legs,
        by_id=by_id,
        leg_to_physical=leg_to_physical,
        flight_legs=flight_legs,
        pair_legs=pair_legs,
        legacy=legacy,
        unknown_capacity=unknown_capacity,
        capacity_conflicts=capacity_conflicts,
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