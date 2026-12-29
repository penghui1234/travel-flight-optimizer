# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""版本化条件执行配置:把客户确认的默认/跳过口径落到解析、预检与求解。

条件状态必须由解析后的数据是否存在派生,不能由配置单方面断言:

- 无户籍/分组数据 -> 跳过同户籍同航班规则,求解侧使用每人员唯一技术分组;
- 无国内联程/店铺城市数据 -> 跳过联程、最近口岸、倒飞等依赖规则;
- 无廉航标识 -> 按客户确认默认非廉航,同时明确这不是已执行廉航规则;
- 无航班批次列 -> 默认批次 1,并写入 Leg/Itinerary/Pair 与池分组;
- 有数据时恢复执行,配置版本变化会使既有确认失效。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from .person_semantics import allowed_cabin_set

CAPACITY_TOTAL_ONLY = "total_only"
# 2026-12-29 前客户确认口径(总承运−已预订+追加),新口径上线后不再可执行;
# 保留常量仅用于识别并拒绝旧确认,见 solver 门禁与预检选项说明。
CAPACITY_AVAILABLE = "total_minus_reserved_plus_extra"
# 2026-12-29 客户确认新口径:可用机位=已预订团位+计划追加机位;
# 备注「剩余 N 个公务舱」优先于公式;已预订与追加均空的舱位不可用并排除。
CAPACITY_RESERVED_PLUS_EXTRA = "reserved_plus_extra_remark_priority"
CONFIG_VERSION = "1224.q1.1"

_ACTIVE_FILTER = {"出席意向": "出席", "国际交通": "公司安排"}
_HOUSEHOLD_KEYS = ("户籍号", "分组ID", "户籍编号", "家庭ID")


@dataclass(frozen=True)
class ExecutionConfig:
    """客户确认口径 + 数据存在性派生的执行状态。"""

    version: str = CONFIG_VERSION
    scope: str = "question_1_only"

    # 客户已确认策略值
    identity_default: str | None = "ABO"
    rank_rule_values: tuple[tuple[str, str], ...] = (("VIP1", "FC"), ("VIP2", "FCA"))
    allow_raw_rank_values: bool = True
    connection_skip_when_missing: bool = True
    nearest_port_skip_when_missing: bool = True
    lcc_default_when_missing: bool | None = False
    batch_default: int = 1
    capacity_formula: str = CAPACITY_RESERVED_PLUS_EXTRA
    capacity_flex_scope: str = "multi_airline_only"
    time_window_basis: str = "final_destination_arrival_and_origin_departure"
    direct_only_interpretation: str = "provided_plan_only"
    transfer_time_basis: str = "use_annotated_transfer_time"
    cost_mode: str = "solve_without_cost_objective"

    # 由数据存在性派生的执行状态
    household_mode: str = "execute"  # execute | skip_missing_data
    identity_mode: str = "actual"  # actual | default_abo | missing
    rank_mode: str = "actual"  # actual | raw_values | missing
    connection_mode: str = "execute"  # execute | skip_missing_data
    nearest_port_mode: str = "execute"  # execute | skip_missing_data
    lcc_mode: str = "execute"  # execute | default_non_lcc
    batch_mode: str = "actual"  # actual | default
    data_presence: Mapping[str, Any] = field(default_factory=dict)
    skip_reasons: Mapping[str, str] = field(default_factory=dict)
    recovery_conditions: Mapping[str, str] = field(default_factory=dict)

    def rank_rule_map(self) -> dict[str, str]:
        return dict(self.rank_rule_values)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "scope": self.scope,
            "identity_default": self.identity_default,
            "rank_rule_values": self.rank_rule_map(),
            "allow_raw_rank_values": self.allow_raw_rank_values,
            "connection_skip_when_missing": self.connection_skip_when_missing,
            "nearest_port_skip_when_missing": self.nearest_port_skip_when_missing,
            "lcc_default_when_missing": self.lcc_default_when_missing,
            "batch_default": self.batch_default,
            "capacity_formula": self.capacity_formula,
            "capacity_flex_scope": self.capacity_flex_scope,
            "time_window_basis": self.time_window_basis,
            "direct_only_interpretation": self.direct_only_interpretation,
            "transfer_time_basis": self.transfer_time_basis,
            "cost_mode": self.cost_mode,
            "household_mode": self.household_mode,
            "identity_mode": self.identity_mode,
            "rank_mode": self.rank_mode,
            "connection_mode": self.connection_mode,
            "nearest_port_mode": self.nearest_port_mode,
            "lcc_mode": self.lcc_mode,
            "batch_mode": self.batch_mode,
            "data_presence": dict(self.data_presence),
            "skip_reasons": dict(self.skip_reasons),
            "recovery_conditions": dict(self.recovery_conditions),
        }

    def fingerprint(self) -> str:
        payload = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _attrs(person: Any) -> Mapping[str, Any]:
    attrs = person.get("attrs") if isinstance(person, Mapping) else None
    return attrs if isinstance(attrs, Mapping) else person


def _active(person: Any) -> bool:
    attrs = _attrs(person)
    return all(attrs.get(key) == value for key, value in _ACTIVE_FILTER.items())


def _present(value: Any) -> bool:
    return value is not None and bool(str(value).strip())


def derive_execution_config(
    persons: list[Any],
    *,
    rules_text: str = "",
    connection_count: int = 0,
    has_store_city: bool = False,
    airline_lcc_known: bool = False,
    has_flight_batch: bool = False,
    policy: ExecutionConfig | None = None,
) -> ExecutionConfig:
    """按真实数据存在性派生条件执行状态;策略本身不含"已跳过"断言。"""
    policy = policy or ExecutionConfig()
    active = [person for person in persons if _active(person)]
    household_present = any(
        _present(_attrs(person).get(key)) for person in active for key in _HOUSEHOLD_KEYS
    )
    identity_present = any(
        _attrs(person).get("身份") in {"ABO", "员工"} for person in active
    )
    rank_present = any(
        _present(_attrs(person).get("职级") or _attrs(person).get("职级分类"))
        for person in active
    )
    requires_connection = "国内联程" in rules_text or "联程航班" in rules_text
    requires_nearest = "最近" in rules_text and "店铺" in rules_text
    requires_lcc = "廉航" in rules_text
    requires_batch = "批次" in rules_text

    household_mode = "execute" if household_present else "skip_missing_data"
    if identity_present:
        identity_mode = "actual"
    elif policy.identity_default == "ABO":
        identity_mode = "default_abo"
    else:
        identity_mode = "missing"
    if not rank_present:
        rank_mode = "missing"
    elif policy.allow_raw_rank_values:
        rank_mode = "raw_values"
    else:
        rank_mode = "actual"
    connection_mode = (
        "execute"
        if not requires_connection or connection_count > 0
        else ("skip_missing_data" if policy.connection_skip_when_missing else "execute")
    )
    nearest_port_mode = (
        "execute"
        if not requires_nearest or (has_store_city and connection_count > 0)
        else ("skip_missing_data" if policy.nearest_port_skip_when_missing else "execute")
    )
    if not requires_lcc or airline_lcc_known:
        lcc_mode = "execute"
    elif policy.lcc_default_when_missing is False:
        lcc_mode = "default_non_lcc"
    else:
        lcc_mode = "execute"
    batch_mode = "actual" if has_flight_batch else "default"

    reasons: dict[str, str] = {}
    recovery: dict[str, str] = {}
    if household_mode == "skip_missing_data":
        reasons["household"] = "人员数据没有户籍号/分组ID列或值,不能伪造同户籍关系"
        recovery["household"] = "补充户籍号/分组ID列且值非空后恢复同一户籍必须同一航班"
    if identity_mode == "default_abo":
        reasons["identity"] = "身份列为空,按客户确认口径默认 ABO"
        recovery["identity"] = "补充身份列后使用实际 ABO/员工值"
    if rank_mode == "raw_values":
        reasons["rank"] = "职级使用原始分类值;仅 VIP1→FC、VIP2→FCA 参与最低舱位规则,其他职级不映射"
        recovery["rank"] = "如需更多职级参与规则,补充明确的职级→VIP 映射"
    if connection_mode == "skip_missing_data":
        reasons["connection"] = "规则要求国内联程,但未提供国内联程数据"
        recovery["connection"] = "补充国内联程 sheet/资源后恢复联程、倒飞相关约束"
    if nearest_port_mode == "skip_missing_data":
        reasons["nearest_port"] = "规则要求最近口岸,但缺少店铺城市或联程指标数据"
        recovery["nearest_port"] = "补充店铺城市与距离/联程指标后恢复最近口岸"
    if lcc_mode == "default_non_lcc":
        reasons["lcc"] = "无航司廉航标识,按客户确认默认非廉航;未执行真实廉航规则"
        recovery["lcc"] = "补充航司是否廉航后恢复廉航限制规则"
    if batch_mode == "default":
        reasons["batch"] = f"航班表无批次列,默认批次 {policy.batch_default}"
        recovery["batch"] = "补充航班批次列后按实际批次执行"

    return replace(
        policy,
        household_mode=household_mode,
        identity_mode=identity_mode,
        rank_mode=rank_mode,
        connection_mode=connection_mode,
        nearest_port_mode=nearest_port_mode,
        lcc_mode=lcc_mode,
        batch_mode=batch_mode,
        data_presence={
            "active_persons": len(active),
            "household_present": household_present,
            "identity_present": identity_present,
            "rank_present": rank_present,
            "connection_count": connection_count,
            "has_store_city": has_store_city,
            "airline_lcc_known": airline_lcc_known,
            "has_flight_batch": has_flight_batch,
            "requires_connection": requires_connection,
            "requires_nearest_port": requires_nearest,
            "requires_lcc": requires_lcc,
            "requires_batch": requires_batch,
        },
        skip_reasons=reasons,
        recovery_conditions=recovery,
    )


def apply_person_execution_config(
    persons: list[dict[str, Any]],
    config: ExecutionConfig,
) -> dict[str, int]:
    """把身份默认等有效属性落到人员资源;不伪造户籍字段。"""
    identity_defaulted = 0
    for person in persons:
        attrs = person.setdefault("attrs", {})
        if not _active(person):
            continue
        if config.identity_mode == "default_abo" and attrs.get("身份") not in {"ABO", "员工"}:
            attrs["身份"] = "ABO"
            attrs["身份来源"] = "客户确认默认:空身份按 ABO"
            identity_defaulted += 1
        if config.household_mode == "skip_missing_data":
            attrs["户籍分组状态"] = "skip_missing_data"
        if config.rank_mode == "raw_values":
            attrs["职级规则口径"] = "原始职级分类;VIP1→FC、VIP2→FCA"
        cabin = attrs.get("可乘坐舱位")
        if cabin and not attrs.get("允许舱位集合"):
            allowed = allowed_cabin_set(cabin)
            if allowed is not None:
                attrs["允许舱位集合"] = list(allowed)
    return {"identity_defaulted": identity_defaulted}


def _airline_lcc_map(airlines: list[Any]) -> dict[str, bool]:
    result: dict[str, bool] = {}
    for airline in airlines:
        attrs = airline.get("attrs", {}) if isinstance(airline, Mapping) else {}
        value = attrs.get("是否廉航", attrs.get("is_lcc"))
        if isinstance(value, bool):
            result[str(airline.get("id"))] = value
    return result


def apply_flight_execution_config(
    parse_result: Any,
    airlines: list[Any],
    config: ExecutionConfig,
) -> dict[str, int]:
    """把批次默认/廉航默认或实际航司属性落到 Leg/Itinerary/Pair。"""
    lcc_by_code = _airline_lcc_map(airlines)
    lcc_defaulted = 0
    lcc_restored = 0
    batch_defaulted = 0
    for leg in parse_result.legs:
        if config.batch_mode == "default" or leg.batch is None:
            leg.batch = config.batch_default
            leg.batch_source = f"默认批次 {config.batch_default}(源表无批次列)"
            batch_defaulted += 1
        if config.lcc_mode == "default_non_lcc":
            if leg.is_lcc is not False:
                lcc_defaulted += 1
            leg.is_lcc = False
            leg.lcc_source = "客户确认默认:无廉航标识按非廉航(未执行廉航规则)"
        elif config.lcc_mode == "execute":
            known = lcc_by_code.get(str(leg.airline_code))
            if known is not None:
                leg.is_lcc = known
                leg.lcc_source = "航司标识表"
                lcc_restored += 1
    for itinerary in parse_result.itineraries:
        legs = [
            leg for leg in parse_result.legs if leg.id in set(itinerary.leg_ids)
        ]
        if legs:
            itinerary.batch = legs[0].batch
            values = [leg.is_lcc for leg in legs]
            if any(value is True for value in values):
                itinerary.contains_lcc = True
            elif any(value is None for value in values):
                itinerary.contains_lcc = None
            else:
                itinerary.contains_lcc = False
    for pair in parse_result.pairs:
        outbound = next(
            (item for item in parse_result.itineraries if item.id == pair.outbound_id),
            None,
        )
        if outbound is not None:
            pair.batch = outbound.batch
    return {
        "lcc_defaulted": lcc_defaulted,
        "lcc_restored": lcc_restored,
        "batch_defaulted": batch_defaulted,
    }