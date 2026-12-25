# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""人员字段别名与语义映射入口(阶段一)。

只提供映射机制和组合舱位的确定性集合,不臆测客户业务映射值:

- 标准列优先;标准列与别名列同时存在且取值冲突时报错,不静默取标准列;
- ``国际交通选择`` / ``国际交通安排`` 归一到 ``国际交通``;
- ``可乘坐舱位`` / ``国际舱位选择`` 归一到 ``可乘坐舱位``;
- 三种“降至”组合值直接映射为允许舱位集合;
- 户籍/分组、性质→ABO/员工、职级分类→VIP 等级必须由外部映射提供。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

PERSON_FIELD_ALIASES = {
    "国际交通": ("国际交通", "国际交通选择", "国际交通安排"),
    "可乘坐舱位": ("可乘坐舱位", "国际舱位选择"),
}

# 户籍/分组字段只在真实存在且非空时恢复;缺失时由执行配置显式跳过,
# 不能在这里把人员 ID 截成户籍号,也不能留空串进入分组逻辑。
HOUSEHOLD_FIELD_ALIASES = ("户籍号", "分组ID", "户籍编号", "家庭ID")

# 组合舱位直接映射为允许集合(不是业务猜测,来自客户文件字段语义)。
COMBINED_CABIN_SETS = {
    "商务舱降至经济舱": ("C", "Y"),
    "头等舱降至商务舱": ("F", "C"),
    "头等舱降至经济舱": ("F", "C", "Y"),
}

# 标准单值映射(与 flight pack 的默认映射同义,保留可降舱不可升舱)。
STANDARD_CABIN_SETS = {
    "头等舱": ("F", "C", "Y"),
    "头等": ("F", "C", "Y"),
    "F": ("F", "C", "Y"),
    "商务舱": ("C", "Y"),
    "商务": ("C", "Y"),
    "C": ("C", "Y"),
    "经济舱": ("Y",),
    "经济": ("Y",),
    "Y": ("Y",),
}


class PersonFieldConflictError(ValueError):
    """标准列与别名列同时存在且取值冲突。"""


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    # pandas NaN / NaT
    if not isinstance(value, str) and hasattr(value, "item"):
        try:
            if value != value:  # NaN
                return None
        except Exception:
            pass
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null", "nat", "<na>"}:
        return None
    return text


def _first_present(row: Mapping[str, Any], names: tuple[str, ...]) -> tuple[str | None, str | None]:
    """返回第一个非空真实字段值及其来源列;不根据人员 ID 推断。"""
    for name in names:
        if name in row:
            cleaned = _clean(row.get(name))
            if cleaned is not None:
                return cleaned, name
    return None, None


def resolve_person_field(
    row: Mapping[str, Any],
    canonical: str,
    aliases: tuple[str, ...] | None = None,
) -> tuple[str | None, str | None, list[str]]:
    """解析一个人员字段,返回 (值, 来源列, 冲突描述列表)。

    精确标准列名优先;标准列为空时使用别名。标准列与别名列都有值且不同
    属于冲突,由调用方阻断,不能静默选择。
    """
    aliases = aliases or PERSON_FIELD_ALIASES[canonical]
    values: dict[str, str] = {}
    for name in aliases:
        if name in row:
            cleaned = _clean(row.get(name))
            if cleaned is not None:
                values[name] = cleaned
    standard = values.get(canonical)
    conflicts = [
        f"{canonical} 标准列={standard!r} 与别名列 {name}={value!r} 冲突"
        for name, value in values.items()
        if name != canonical and standard is not None and value != standard
    ]
    if standard is None and len(set(values.values())) > 1:
        conflicts.append(
            f"{canonical} 别名列取值冲突: "
            + ", ".join(f"{name}={value!r}" for name, value in values.items())
        )
    if standard is not None:
        return standard, canonical, conflicts
    for name in aliases:
        if name in values:
            return values[name], name, conflicts
    return None, None, conflicts


def allowed_cabin_set(value: Any) -> tuple[str, ...] | None:
    """标准舱位或组合舱位 → 允许舱位集合;未知值返回 None。"""
    cleaned = _clean(value)
    if cleaned is None:
        return None
    if cleaned in COMBINED_CABIN_SETS:
        return COMBINED_CABIN_SETS[cleaned]
    return STANDARD_CABIN_SETS.get(cleaned)


def is_combined_cabin(value: Any) -> bool:
    cleaned = _clean(value)
    return cleaned in COMBINED_CABIN_SETS


@dataclass(frozen=True)
class PersonSemanticMapping:
    """外部提供的业务映射;空映射表示尚未确认,不是默认值。"""

    household: Mapping[str, str] = field(default_factory=dict)
    identity: Mapping[str, str] = field(default_factory=dict)
    rank_vip: Mapping[str, str] = field(default_factory=dict)
    cabin: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def apply(self, attrs: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """返回 (映射后属性, 未解决项);不修改原始 attrs。"""
        mapped = dict(attrs)
        unresolved: list[str] = []
        person_id = str(mapped.get("人员ID") or mapped.get("id") or "")
        raw_household = _clean(mapped.get("户籍号"))
        if not raw_household:
            if person_id in self.household:
                mapped["户籍号"] = self.household[person_id]
            else:
                unresolved.append("户籍号")
        nature = _clean(mapped.get("性质"))
        if not _clean(mapped.get("身份")):
            if nature in self.identity:
                mapped["身份"] = self.identity[nature]
            else:
                unresolved.append("身份")
        rank = _clean(mapped.get("职级分类")) or _clean(mapped.get("职级"))
        if rank and rank not in {"VIP1", "VIP2", "VIP3", "VIP4", "VIP5"}:
            if rank in self.rank_vip:
                mapped["职级"] = self.rank_vip[rank]
            else:
                unresolved.append("职级")
        cabin = _clean(mapped.get("可乘坐舱位"))
        if cabin:
            if cabin in self.cabin:
                mapped["允许舱位集合"] = list(self.cabin[cabin])
            else:
                allowed = allowed_cabin_set(cabin)
                if allowed is None:
                    unresolved.append("可乘坐舱位")
                else:
                    mapped["允许舱位集合"] = list(allowed)
        return mapped, unresolved


def person_attrs_from_row(row: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """从客户人员行提取 canonical 属性,保留原始列与别名证据。"""
    conflicts: list[str] = []
    transport, transport_source, found = resolve_person_field(row, "国际交通")
    conflicts.extend(found)
    cabin, cabin_source, found = resolve_person_field(row, "可乘坐舱位")
    conflicts.extend(found)
    household, household_source = _first_present(row, HOUSEHOLD_FIELD_ALIASES)
    attrs = {
        "人员ID": _clean(row.get("出席人姓名")),
        "姓名": _clean(row.get("出席人姓名")),
        "城市群": _clean(row.get("城市群")),
        "城市": _clean(row.get("城市")),
        "属地城市": _clean(row.get("城市")),
        "性质": _clean(row.get("性质")),
        "出席意向": _clean(row.get("出席意向")),
        "国际交通": transport,
        "国际交通来源列": transport_source,
        "餐食": _clean(row.get("餐食选择")),
        "批次": _clean(row.get("批次")),
        "职级分类": _clean(row.get("职级分类")),
        "职级": _clean(row.get("职级分类")),
        "身份": _clean(row.get("身份")),
        "可乘坐舱位": cabin,
        "可乘坐舱位来源列": cabin_source,
        "规定抵达日": _clean(row.get("规定抵达日期")),
        "规定离开日": _clean(row.get("规定离开日期")),
        # 只有真实户籍/分组列才保留值;缺失时由执行配置显式跳过,
        # 求解侧使用每人员唯一技术分组,不截取人员 ID、不留空串给分组逻辑。
        "户籍号": household,
        "户籍来源列": household_source,
    }
    if cabin:
        allowed = allowed_cabin_set(cabin)
        if allowed is not None:
            attrs["允许舱位集合"] = list(allowed)
    return attrs, conflicts