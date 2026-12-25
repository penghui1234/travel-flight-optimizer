# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Resource IR data model — generic enough for people, flights, hotels, etc.

Each resource is {type, id, attrs}. The compiler only reads fields that
constraints actually reference, so adding new attrs never breaks old code.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


from .domains import get_active_pack as _get_active_pack
from .person_semantics import COMBINED_CABIN_SETS
from .resource_schema import normalize_resources_document


@dataclass
class Resource:
    id: str
    attrs: dict[str, Any]


@dataclass
class ResourceSet:
    """All resources for a scheduling session, keyed by resource type."""

    persons: list[Resource] = field(default_factory=list)
    flights: list[Resource] = field(default_factory=list)
    flight_pairs: list[Resource] = field(default_factory=list)
    connections: list[Resource] = field(default_factory=list)
    airlines: list[Resource] = field(default_factory=list)
    legs: list[Resource] = field(default_factory=list)


@dataclass
class Unit:
    """A group of people that must share the same flight assignment.

    Formed by transitive closure of 户籍号 binding.
    """

    id: str
    person_ids: list[str]
    city: str  # 属地城市 (all members share this)
    city_group: str  # 城市群
    cabin_demand: dict[str, int]  # {cabin: headcount} — resolved per-cabin need
    identity_mix: set[str]  # set of 身份 values in this unit (ABO/员工)


def load_resources(path: Path) -> ResourceSet:
    raw = json.loads(path.read_text(encoding="utf-8"))
    execution = raw.get("execution_config") or {}
    person_required_fields = None
    if execution.get("household_mode") == "skip_missing_data":
        # 条件执行配置只放宽新格式缺户籍这一项,其余活跃人员字段仍严格校验。
        person_required_fields = ("可乘坐舱位", "属地城市", "城市群", "身份")
    data = normalize_resources_document(
        raw, person_required_fields=person_required_fields
    )
    rs = ResourceSet()
    for r in data["resources"].get("person", []):
        rs.persons.append(Resource(**r))
    for r in data["resources"].get("flight", []):
        rs.flights.append(Resource(**r))
    for r in data["resources"].get("flight_pair", []):
        if "attrs" not in r:
            r = {"id": r["id"], "attrs": {k: v for k, v in r.items() if k != "id"}}
        rs.flight_pairs.append(Resource(**r))
    for r in data["resources"].get("connection", []):
        rs.connections.append(Resource(**r))
    for r in data["resources"].get("airline", []):
        rs.airlines.append(Resource(**r))
    for r in data["resources"].get("leg", []):
        rs.legs.append(Resource(**r))
    # 兼容投影:旧资源文档没有 leg,每个没有 leg_ids 的 flight 投影为同 ID Leg。
    # 新格式的 flight 必须引用真实 leg,缺失时由 schema 校验拒绝,不能伪造。
    projected_ids = {leg.id for leg in rs.legs}
    for flight in rs.flights:
        if flight.attrs.get("leg_ids") or flight.id in projected_ids:
            continue
        attrs = dict(flight.attrs)
        attrs.setdefault("航班号", flight.id)
        rs.legs.append(Resource(flight.id, attrs))
    return rs


def save_resources(
    rs: ResourceSet,
    path: Path,
    *,
    execution_config: dict[str, Any] | None = None,
) -> None:
    def to_list(items):
        return [{"id": r.id, "attrs": r.attrs} for r in items]

    data = {
        "version": 1,
        "resources": {
            "person": to_list(rs.persons),
            "flight": to_list(rs.flights),
            "flight_pair": to_list(rs.flight_pairs),
            "connection": to_list(rs.connections),
            "airline": to_list(rs.airlines),
        },
    }
    if rs.legs:
        data["resources"]["leg"] = to_list(rs.legs)
    if execution_config is not None:
        data["execution_config"] = execution_config
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# 舱位体系是领域特异内容,事实源在领域包(pipeline/domains/flight.py);
# 此处按部署默认领域在导入期绑定(一个部署实例一个默认领域),对外名称不变。
CABIN_ORDER = _get_active_pack().cabin_order
CABIN_NAMES = list(_get_active_pack().cabin_names)
DEFAULT_CABIN_MAPPING = _get_active_pack().cabin_mapping


def allowed_cabins(person: Resource, mapping: dict[str, list[str]] | None = None) -> list[str]:
    """Return actual cabins allowed by the person's requested cabin.

    组合舱位是客户文件字段语义,允许集合优先于任何外部 mapping;
    否则会出现"头等舱降至商务舱"被 mapping 查不到或落到 Y 的问题。
    """
    requested = person.attrs.get("可乘坐舱位")
    if requested in COMBINED_CABIN_SETS:
        allowed = COMBINED_CABIN_SETS[requested]
        return [cabin for cabin in CABIN_NAMES if cabin in allowed]
    mapping = mapping or DEFAULT_CABIN_MAPPING
    allowed = mapping.get(requested)
    if not allowed:
        raise ValueError(f"人员 {person.id} 的可乘坐舱位无法解析: {requested!r}")
    return [cabin for cabin in CABIN_NAMES if cabin in allowed]


def cabin_rank(cabin_str: str) -> int:
    """Map Chinese cabin name to F/C/Y rank (0=best)."""
    if "头等" in cabin_str or cabin_str == "F":
        return 0
    if "商务" in cabin_str or cabin_str == "C":
        return 1
    return 2


def resolve_cabin(person: Resource) -> str:
    """Determine the cabin a person MUST take (closed-form from 可乘坐舱位)."""
    r = cabin_rank(person.attrs.get("可乘坐舱位", "经济舱"))
    return CABIN_NAMES[r]


def build_units(persons: list[Resource]) -> list[Unit]:
    """Group persons into scheduling units by 户籍号.

    分组键由领域包给出(航班域 = 户籍号),内核不硬编码字段名。
    """
    group_key = _get_active_pack().unit_group_key
    groups: dict[str, list[Resource]] = {}
    for p in persons:
        raw_key = p.attrs.get(group_key)
        # 真实户籍/分组存在时按它聚合;缺失或空值时每人员一个技术分组。
        # 不能让所有 None/空串落入同一个分组,也不伪造人员户籍字段。
        if raw_key is None or not str(raw_key).strip():
            key = p.id if group_key not in p.attrs else f"TECH-{p.id}"
        else:
            key = str(raw_key)
        groups.setdefault(key, []).append(p)

    units = []
    for huji, members in groups.items():
        cabin_demand: dict[str, int] = {"F": 0, "C": 0, "Y": 0}
        for m in members:
            c = resolve_cabin(m)
            cabin_demand[c] += 1
        city = members[0].attrs.get("属地城市", "")
        city_group = members[0].attrs.get("城市群", "")
        identities = {m.attrs.get("身份", "") for m in members}
        units.append(
            Unit(
                id=huji,
                person_ids=[m.id for m in members],
                city=city,
                city_group=city_group,
                cabin_demand=cabin_demand,
                identity_mix=identities,
            )
        )
    return units


def filter_active_persons(persons: list[Resource]) -> list[Resource]:
    """Keep only people who must be scheduled (出席 + 公司安排).

    活跃口径由领域包给出(航班域 = 出席意向:出席 且 国际交通:公司安排,
    即 must_attend 的结构层语义),内核不硬编码字段名与取值。
    """
    criteria = _get_active_pack().active_filter
    result = []
    for p in persons:
        a = p.attrs
        if all(a.get(key) == value for key, value in criteria.items()):
            result.append(p)
    return result
