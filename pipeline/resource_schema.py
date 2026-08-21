# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Shared schema and normalization for resources.json.

The pandas extractor, Web review endpoint, and solver loader all use this
module so resource shape and cross-resource references are checked once.
"""

from __future__ import annotations

import math
import re
from typing import Any


RESOURCE_KEYS = ("person", "flight", "flight_pair", "connection", "airline")
_FLIGHT_REQUIRED = ("口岸", "方向", "总机位", "是否廉航", "团队票价", "税费", "起飞", "抵达")
_TEXT_FIELDS = {
    "航司", "航司类型", "口岸", "方向", "日期", "出发", "到达", "起飞",
    "抵达", "飞行时长", "机型", "机上餐食", "出发地", "目的地", "起飞时间",
    "到达时间", "可乘坐舱位", "属地城市", "城市群", "性质", "出席意向",
    "国际交通", "餐食", "职级", "身份", "身份备注", "规定抵达日", "规定离开日",
}
_CABINS = ("F", "C", "Y")
_TIME_RE = re.compile(r"^(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?:\+\d+)?$")


class ResourceValidationError(ValueError):
    """Raised when resource data cannot be safely consumed by the solver."""


def _fail(path: str, message: str) -> None:
    raise ResourceValidationError(f"{path}: {message}")


def _text(value: Any, path: str, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            _fail(path, "不能为空")
        return None
    if not isinstance(value, str):
        _fail(path, "必须是字符串")
    value = value.strip()
    if required and not value:
        _fail(path, "不能为空")
    return value


def _time_text(value: Any, path: str) -> str | None:
    value = _text(value, path)
    if value is not None and not _TIME_RE.fullmatch(value):
        _fail(path, "必须是 HH:MM、HH:MM:SS 或带 +N 的跨日时间")
    return value


def _number(value: Any, path: str, *, integer: bool = False) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(path, "必须是数字")
    if not math.isfinite(float(value)) or value < 0:
        _fail(path, "必须是非负有限数字")
    if integer and not isinstance(value, int):
        _fail(path, "必须是非负整数")
    return value


def _map_number(value: Any, path: str, *, integer: bool) -> dict[str, int | float]:
    if not isinstance(value, dict):
        _fail(path, "必须是对象")
    result = {}
    for cabin in _CABINS:
        if cabin not in value:
            _fail(f"{path}.{cabin}", "字段缺失")
        result[cabin] = _number(value[cabin], f"{path}.{cabin}", integer=integer)
    return result


def _attrs(item: Any, path: str) -> tuple[str, dict[str, Any]]:
    if not isinstance(item, dict):
        _fail(path, "必须是对象")
    resource_id = _text(item.get("id"), f"{path}.id", required=True)
    if resource_id.lower() in {"nan", "none", "null"}:
        _fail(f"{path}.id", "不能是空值字符串")
    value = item.get("attrs")
    if not isinstance(value, dict):
        _fail(f"{path}.attrs", "必须是对象")
    return resource_id, dict(value)


def _normalize_person(item: Any, index: int) -> dict[str, Any]:
    resource_id, attrs = _attrs(item, f"resources.person[{index}]")
    for key in _TEXT_FIELDS:
        if key in attrs:
            attrs[key] = _text(attrs[key], f"resources.person[{index}].attrs.{key}")
    if "批次" in attrs and attrs["批次"] is not None:
        attrs["批次"] = _number(attrs["批次"], f"resources.person[{index}].attrs.批次", integer=True)
    if "出境口岸" in attrs and attrs["出境口岸"] is not None:
        attrs["出境口岸"] = _number(attrs["出境口岸"], f"resources.person[{index}].attrs.出境口岸", integer=True)
    return {"id": resource_id, "attrs": attrs}


def _normalize_flight(item: Any, index: int) -> dict[str, Any]:
    resource_id, attrs = _attrs(item, f"resources.flight[{index}]")
    for key in _FLIGHT_REQUIRED:
        if key not in attrs:
            _fail(f"resources.flight[{index}].attrs.{key}", "字段缺失")
    for key in _TEXT_FIELDS:
        if key in attrs:
            attrs[key] = _text(attrs[key], f"resources.flight[{index}].attrs.{key}")
    for key in ("起飞", "抵达", "起飞时间", "到达时间"):
        if key in attrs:
            attrs[key] = _time_text(attrs[key], f"resources.flight[{index}].attrs.{key}")
    for key in ("起飞", "抵达"):
        if not attrs.get(key):
            _fail(f"resources.flight[{index}].attrs.{key}", "航班匹配必须填写")
    if attrs.get("方向") not in {"去程", "回程"}:
        _fail(f"resources.flight[{index}].attrs.方向", "只能是 去程 或 回程")
    attrs["口岸"] = _text(attrs.get("口岸"), f"resources.flight[{index}].attrs.口岸", required=True)
    attrs["总机位"] = _map_number(attrs["总机位"], f"resources.flight[{index}].attrs.总机位", integer=True)
    attrs["团队票价"] = _map_number(attrs["团队票价"], f"resources.flight[{index}].attrs.团队票价", integer=False)
    attrs["税费"] = _number(attrs["税费"], f"resources.flight[{index}].attrs.税费")
    if "批次" in attrs and attrs["批次"] is not None:
        attrs["批次"] = _number(attrs["批次"], f"resources.flight[{index}].attrs.批次", integer=True)
    if not isinstance(attrs["是否廉航"], bool):
        _fail(f"resources.flight[{index}].attrs.是否廉航", "必须是布尔值")
    return {"id": resource_id, "attrs": attrs}


def _normalize_pair(item: Any, index: int) -> dict[str, Any]:
    path = f"resources.flight_pair[{index}]"
    if not isinstance(item, dict):
        _fail(path, "必须是对象")
    resource_id = _text(item.get("id"), f"{path}.id", required=True)
    attrs = item.get("attrs")
    if attrs is None:
        attrs = {key: item.get(key) for key in ("outbound", "return")}
    if not isinstance(attrs, dict):
        _fail(f"{path}.attrs", "必须是对象")
    outbound = _text(attrs.get("outbound"), f"{path}.attrs.outbound", required=True)
    returning = _text(attrs.get("return"), f"{path}.attrs.return", required=True)
    return {"id": resource_id, "attrs": {"outbound": outbound, "return": returning}}


def _normalize_generic(item: Any, resource_type: str, index: int) -> dict[str, Any]:
    resource_id, attrs = _attrs(item, f"resources.{resource_type}[{index}]")
    if resource_type == "connection":
        for key in ("出发", "口岸", "联程方式", "工具", "班次", "备注"):
            if key in attrs:
                attrs[key] = _text(attrs[key], f"resources.connection[{index}].attrs.{key}")
        for key in ("耗时", "价格"):
            if key in attrs and attrs[key] is not None:
                attrs[key] = _number(attrs[key], f"resources.connection[{index}].attrs.{key}")
        if "是否倒飞" in attrs and attrs["是否倒飞"] is not None and not isinstance(attrs["是否倒飞"], bool):
            _fail(f"resources.connection[{index}].attrs.是否倒飞", "必须是布尔值")
    return {"id": resource_id, "attrs": attrs}


def _unique_ids(items: list[dict[str, Any]], resource_type: str) -> None:
    seen: set[str] = set()
    for item in items:
        if item["id"] in seen:
            _fail(f"resources.{resource_type}", f"ID 重复: {item['id']}")
        seen.add(item["id"])


def _validate_active_people(persons: list[dict[str, Any]]) -> None:
    required = ("户籍号", "可乘坐舱位", "属地城市", "城市群", "身份")
    valid_cabins = {"F", "C", "Y", "头等舱", "头等", "商务舱", "商务", "经济舱", "经济"}
    for index, person in enumerate(persons):
        attrs = person["attrs"]
        if attrs.get("出席意向") != "出席" or attrs.get("国际交通") != "公司安排":
            continue
        for key in required:
            if not isinstance(attrs.get(key), str) or not attrs[key].strip():
                _fail(f"resources.person[{index}].attrs.{key}", "活跃人员必须填写")
        if attrs["可乘坐舱位"] not in valid_cabins:
            _fail(f"resources.person[{index}].attrs.可乘坐舱位", "不是支持的舱位")


def normalize_resources_document(data: Any) -> dict[str, Any]:
    """Normalize and validate the canonical resources.json document."""
    if not isinstance(data, dict) or not isinstance(data.get("resources"), dict):
        raise ResourceValidationError("resources 文档必须包含对象 resources")
    raw = data["resources"]
    normalized: dict[str, list[dict[str, Any]]] = {}
    for resource_type in RESOURCE_KEYS:
        items = raw.get(resource_type, [])
        if not isinstance(items, list):
            _fail(f"resources.{resource_type}", "必须是数组")
        if resource_type == "person":
            result = [_normalize_person(item, i) for i, item in enumerate(items)]
        elif resource_type == "flight":
            result = [_normalize_flight(item, i) for i, item in enumerate(items)]
        elif resource_type == "flight_pair":
            result = [_normalize_pair(item, i) for i, item in enumerate(items)]
        else:
            result = [_normalize_generic(item, resource_type, i) for i, item in enumerate(items)]
        _unique_ids(result, resource_type)
        normalized[resource_type] = result

    _validate_active_people(normalized["person"])
    flight_ids = {item["id"] for item in normalized["flight"]}
    for index, pair in enumerate(normalized["flight_pair"]):
        attrs = pair["attrs"]
        if attrs["outbound"] not in flight_ids:
            _fail(f"resources.flight_pair[{index}].attrs.outbound", "引用的航班不存在")
        if attrs["return"] not in flight_ids:
            _fail(f"resources.flight_pair[{index}].attrs.return", "引用的航班不存在")
    active_count = sum(
        1 for person in normalized["person"]
        if person["attrs"].get("出席意向") == "出席"
        and person["attrs"].get("国际交通") == "公司安排"
    )
    if active_count and not normalized["flight_pair"]:
        _fail("resources.flight_pair", "存在活跃人员时不能没有航班对")

    return {"version": data.get("version", 1), "resources": normalized}
