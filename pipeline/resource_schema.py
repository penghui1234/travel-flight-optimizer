# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Shared schema and normalization for resources.json.

The pandas extractor, Web review endpoint, and solver loader all use this
module so resource shape and cross-resource references are checked once.

本模块是领域无关的通用引擎(设计 v3 §4.6,阶段 3):内核只保留
「资源 = {type, id, attrs}」的抽象、通用校验原语(_text/_number 等)与
文档骨架校验(结构、数组、ID 唯一);资源种类清单与逐字段的具体化校验
由当前领域包(DomainPack)提供,见 ``pipeline/domains/``。对外行为不变:
``normalize_resources_document`` 的签名、归一化产物与错误措辞逐字节一致
(默认领域为 flight,一个部署实例一个默认领域)。
"""

from __future__ import annotations

import math
import re
from typing import Any

from . import domain_pack
from .domain_pack import DomainPack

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
    for cabin in _cabins_of_active_pack():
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


def _unique_ids(items: list[dict[str, Any]], resource_type: str) -> None:
    seen: set[str] = set()
    for item in items:
        if item["id"] in seen:
            _fail(f"resources.{resource_type}", f"ID 重复: {item['id']}")
        seen.add(item["id"])


def _active_pack() -> DomainPack:
    """取当前部署的领域包(惰性导入 domains 包,触发 pack 自动注册,幂等)。

    惰性导入避免循环依赖:pack 模块(domains/flight 等)引用本模块的校验
    原语,本模块只在运行期取一次注册表。
    """
    from . import domains  # noqa: F401  # 导入即注册全部 pack
    return domain_pack.get_pack()


def _cabins_of_active_pack() -> tuple[str, ...]:
    return _active_pack().cabin_names


def normalize_resources_document(
    data: Any,
    *,
    person_required_fields: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Normalize and validate the canonical resources.json document.

    通用骨架(内核):resources 结构、数组形状、ID 唯一;逐字段校验与跨资源
    校验分派给当前领域包的 ``normalize_item`` 与 ``validate_document``。

    ``person_required_fields`` 仅供带版本化条件执行配置的文档使用;缺省
    保持旧格式完整必填校验,不放宽旧 schema。
    """
    pack = _active_pack()
    if not isinstance(data, dict) or not isinstance(data.get("resources"), dict):
        raise ResourceValidationError("resources 文档必须包含对象 resources")
    raw = data["resources"]
    normalized: dict[str, list[dict[str, Any]]] = {}
    resource_types = list(pack.resource_keys)
    for optional_type in getattr(pack, "optional_resource_keys", ()):
        if optional_type in raw:
            resource_types.append(optional_type)
    for resource_type in resource_types:
        items = raw.get(resource_type, [])
        if not isinstance(items, list):
            _fail(f"resources.{resource_type}", "必须是数组")
        result = [pack.normalize_item(resource_type, item, i) for i, item in enumerate(items)]
        _unique_ids(result, resource_type)
        normalized[resource_type] = result

    pack.validate_document(normalized, person_required_fields=person_required_fields)

    return {"version": data.get("version", 1), "resources": normalized}
