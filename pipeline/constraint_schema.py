# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Shared type-specific schema for structured constraint parameters.

The extractor and compiler must agree on the shape of ``ConstraintIR.params``.
This module intentionally has no dependency on ``constraints.py`` so it can be
packaged into the MCP Lambda independently from the solver pipeline.
"""

from __future__ import annotations

import math
import re
from typing import Any


CONSTRAINT_TYPES = (
    "must_attend",
    "same_group_same_assignment",
    "same_group_same_field",
    "cabin_eligibility",
    "cabin_min",
    "capacity",
    "capacity_ratio",
    "pool_capacity_with_tolerance",
    "forbidden_for_subset",
    "prefer_match",
    "prefer_attr_window",
    "linked_assignment",
    "nearest_port",
    "connection_required",
    "avoid_backtracking",
    "y_only_port_fallback",
)

_META_KEYS = {"confidence", "tolerance_sign", "validation_note"}
_CABINS = {"F", "C", "Y"}
_DIRECTIONS = {"去程", "回程"}
_TIME_RE = re.compile(r"^(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$")


class ConstraintParamError(ValueError):
    """Raised when a constraint's params do not match its type contract."""


def _type_name(constraint_type: Any) -> str:
    value = getattr(constraint_type, "value", constraint_type)
    return str(value)


def _fail(ctype: str, field: str, message: str) -> None:
    raise ConstraintParamError(f"{ctype}.params.{field}: {message}")


def _object(value: Any, ctype: str, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(ctype, field, "必须是对象")
    return dict(value)


def _string(value: Any, ctype: str, field: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        _fail(ctype, field, "必须是非空字符串")
    return value.strip()


def _number(value: Any, ctype: str, field: str, *, minimum: float | None = None,
            maximum: float | None = None) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(ctype, field, "必须是数字")
    if not math.isfinite(float(value)):
        _fail(ctype, field, "必须是有限数字")
    if minimum is not None and value < minimum:
        _fail(ctype, field, f"不能小于 {minimum}")
    if maximum is not None and value > maximum:
        _fail(ctype, field, f"不能大于 {maximum}")
    return value


def _integer(value: Any, ctype: str, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(ctype, field, "必须是整数")
    if value < minimum:
        _fail(ctype, field, f"不能小于 {minimum}")
    return value


def _string_list(value: Any, ctype: str, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        _fail(ctype, field, "必须是非空字符串数组")
    return [_string(item, ctype, f"{field}[{index}]") for index, item in enumerate(value)]


def _check_keys(params: dict[str, Any], ctype: str, allowed: set[str]) -> None:
    unknown = sorted(set(params) - allowed - _META_KEYS)
    if unknown:
        _fail(ctype, "<object>", f"包含未定义字段: {', '.join(unknown)}")


def _validate_time(value: Any, ctype: str, field: str) -> str:
    value = _string(value, ctype, field)
    if not _TIME_RE.fullmatch(value):
        _fail(ctype, field, "必须是 HH:MM 或 HH:MM:SS")
    return value


def _normalize_filter(value: Any, ctype: str, field: str) -> dict[str, Any]:
    result = _object(value, ctype, field)
    for key, item in result.items():
        _string(key, ctype, f"{field}.<key>")
        if not isinstance(item, (str, int, float, bool)) or isinstance(item, (list, dict)):
            _fail(ctype, f"{field}.{key}", "值必须是字符串、数字或布尔值")
    return result


def _validate_kind_semantics(index: int, kind: Any, description: str) -> None:
    """Reject an obvious hard/soft mismatch in the source wording.

    Mixed rules are judged by their primary clause before a conditional
    qualifier (如/若/如果). This keeps rules such as "尽量...；如必须..."
    soft while still allowing a hard rule whose primary clause says "必须...".
    """
    primary = re.split(r"[；;。]", description, maxsplit=1)[0]
    soft_markers = ("尽量", "优先", "避免", "倾向")
    hard_markers = ("必须", "不得", "不可", "禁止", "只能")
    has_soft = any(marker in primary for marker in soft_markers)
    has_hard = any(marker in primary for marker in hard_markers)
    if kind == "hard" and has_soft and not has_hard:
        raise ConstraintParamError(
            f"constraints[{index}].kind 与 description 语义不一致："
            "主句包含尽量/优先/避免等软约束措辞，应使用 soft；"
            "若规则含硬性条件，请拆分为独立约束"
        )
    if kind == "soft" and has_hard and not has_soft:
        raise ConstraintParamError(
            f"constraints[{index}].kind 与 description 语义不一致："
            "主句包含必须/不得/不可/禁止/只能等硬约束措辞，应使用 hard；"
            "若只是条件性要求，请拆分并明确条件"
        )


def normalize_constraint_params(constraint_type: Any, params: Any) -> dict[str, Any]:
    """Validate and canonicalize params for one fixed constraint type.

    Unknown fields are rejected to prevent an LLM typo from being silently
    ignored. Defaults mirror the current compiler behavior and are written
    back into the normalized object so later stages see an explicit contract.
    """
    ctype = _type_name(constraint_type)
    if ctype not in CONSTRAINT_TYPES:
        raise ConstraintParamError(f"未知约束 type: {ctype}")
    if not isinstance(params, dict):
        raise ConstraintParamError(f"{ctype}.params 必须是对象")
    p = dict(params)

    if ctype == "must_attend":
        _check_keys(p, ctype, {"filter"})
        return {**p, "filter": _normalize_filter(p.get("filter", {
            "出席意向": "出席", "国际交通": "公司安排"
        }), ctype, "filter")}

    if ctype == "same_group_same_assignment":
        _check_keys(p, ctype, {"group_by", "target"})
        group_by = _string(p.get("group_by", "户籍号"), ctype, "group_by")
        target = _string(p.get("target", "flight_pair"), ctype, "target")
        if group_by != "户籍号" or target != "flight_pair":
            _fail(ctype, "group_by/target", "当前编译器只支持 户籍号 + flight_pair")
        return {**p, "group_by": group_by, "target": target}

    if ctype == "same_group_same_field":
        _check_keys(p, ctype, {"group_by", "target_field"})
        group_by = _string(p.get("group_by", "属地城市"), ctype, "group_by")
        if group_by not in {"属地城市", "城市群"}:
            _fail(ctype, "group_by", "只能是 属地城市 或 城市群")
        target = _string(p.get("target_field", "flight_pair.口岸"), ctype, "target_field")
        if target != "flight_pair.口岸":
            _fail(ctype, "target_field", "当前编译器只支持 flight_pair.口岸")
        return {**p, "group_by": group_by, "target_field": target}

    if ctype == "cabin_eligibility":
        _check_keys(p, ctype, {"person_field", "mapping"})
        person_field = _string(p.get("person_field", "可乘坐舱位"), ctype, "person_field")
        if person_field != "可乘坐舱位":
            _fail(ctype, "person_field", "当前编译器只支持 可乘坐舱位")
        mapping = _object(p.get("mapping", {
            "头等舱": ["F", "C", "Y"],
            "商务舱": ["C", "Y"],
            "经济舱": ["Y"],
        }), ctype, "mapping")
        for name, cabins in mapping.items():
            _string(name, ctype, "mapping.<key>")
            values = _string_list(cabins, ctype, f"mapping.{name}")
            if any(cabin not in _CABINS for cabin in values):
                _fail(ctype, f"mapping.{name}", "舱位只能是 F、C、Y")
        return {**p, "person_field": person_field, "mapping": mapping}

    if ctype == "cabin_min":
        _check_keys(p, ctype, {"if", "min_cabin"})
        condition = _object(p.get("if", {}), ctype, "if")
        if "职级" in condition:
            levels = _string_list(condition["职级"], ctype, "if.职级")
            condition["职级"] = levels
        minimum = _string(p.get("min_cabin", "C"), ctype, "min_cabin")
        if minimum not in _CABINS:
            _fail(ctype, "min_cabin", "只能是 F、C、Y")
        return {**p, "if": condition, "min_cabin": minimum}

    if ctype == "capacity":
        _check_keys(p, ctype, {"target", "by_cabin"})
        target = _string(p.get("target", "flight"), ctype, "target")
        if target != "flight":
            _fail(ctype, "target", "当前编译器只支持 flight")
        by_cabin = p.get("by_cabin", True)
        if not isinstance(by_cabin, bool):
            _fail(ctype, "by_cabin", "必须是布尔值")
        return {**p, "target": target, "by_cabin": by_cabin}

    if ctype == "capacity_ratio":
        _check_keys(p, ctype, {"target", "by_cabin", "max_ratio"})
        target = _string(p.get("target", "flight"), ctype, "target")
        if target != "flight":
            _fail(ctype, "target", "当前编译器只支持 flight")
        by_cabin = p.get("by_cabin", True)
        if not isinstance(by_cabin, bool):
            _fail(ctype, "by_cabin", "必须是布尔值")
        ratio = _number(p.get("max_ratio", 0.8), ctype, "max_ratio", minimum=0, maximum=1)
        return {**p, "target": target, "by_cabin": by_cabin, "max_ratio": ratio}

    if ctype == "pool_capacity_with_tolerance":
        _check_keys(p, ctype, {"pool_by", "tolerance"})
        pool_by = _string_list(p.get("pool_by", ["口岸", "批次"]), ctype, "pool_by")
        if pool_by != ["口岸", "批次"]:
            _fail(ctype, "pool_by", "当前编译器只支持 [口岸, 批次]")
        tolerance = _number(p.get("tolerance", 10), ctype, "tolerance", minimum=0)
        return {**p, "pool_by": pool_by, "tolerance": tolerance}

    if ctype == "forbidden_for_subset":
        _check_keys(p, ctype, {"resource_filter", "exception", "weight", "only_if_alternative", "nearby_by_port"})
        resource_filter = _normalize_filter(p.get("resource_filter", {"是否廉航": True}), ctype, "resource_filter")
        if resource_filter != {"是否廉航": True}:
            _fail(ctype, "resource_filter", "当前编译器只支持 是否廉航=true")
        exception = _object(p.get("exception", {}), ctype, "exception")
        cities = exception.get("属地城市_in", [])
        if not isinstance(cities, list) or any(not isinstance(city, str) for city in cities):
            _fail(ctype, "exception.属地城市_in", "必须是字符串数组")
        nearby = _object(p.get("nearby_by_port", {}), ctype, "nearby_by_port")
        for port, port_cities in nearby.items():
            _string(port, ctype, "nearby_by_port.<key>")
            if not isinstance(port_cities, list) or any(not isinstance(city, str) for city in port_cities):
                _fail(ctype, f"nearby_by_port.{port}", "必须是字符串数组")
        only_if_alternative = p.get("only_if_alternative", True)
        if not isinstance(only_if_alternative, bool):
            _fail(ctype, "only_if_alternative", "必须是布尔值")
        weight = _integer(p.get("weight", 200), ctype, "weight")
        return {
            **p,
            "resource_filter": resource_filter,
            "exception": {**exception, "属地城市_in": cities},
            "nearby_by_port": nearby,
            "only_if_alternative": only_if_alternative,
            "weight": weight,
        }

    if ctype == "prefer_match":
        _check_keys(p, ctype, {"prefer", "group_by", "weight"})
        prefer = _string(p.get("prefer", ""), ctype, "prefer")
        if prefer not in {"口岸城市=属地城市", "同属地城市尽量同航班"}:
            _fail(ctype, "prefer", "必须是编译器支持的两种偏好之一")
        group_by = p.get("group_by", "属地城市")
        group_by = _string(group_by, ctype, "group_by")
        if group_by != "属地城市":
            _fail(ctype, "group_by", "当前编译器只支持 属地城市")
        weight = _integer(p.get("weight", 100), ctype, "weight")
        return {**p, "prefer": prefer, "group_by": group_by, "weight": weight}

    if ctype == "prefer_attr_window":
        _check_keys(p, ctype, {"direction", "field", "window", "weight"})
        direction = p.get("direction", "去程")
        direction = _string(direction, ctype, "direction")
        if direction not in _DIRECTIONS:
            _fail(ctype, "direction", "只能是 去程 或 回程")
        field = _string(p.get("field", "抵达"), ctype, "field")
        window = p.get("window", ["00:00", "23:59"])
        if not isinstance(window, list) or len(window) != 2:
            _fail(ctype, "window", "必须是包含起止时间的二元素数组")
        window = [_validate_time(value, ctype, f"window[{index}]") for index, value in enumerate(window)]
        weight = _integer(p.get("weight", 80), ctype, "weight")
        return {**p, "direction": direction, "field": field, "window": window, "weight": weight}

    if ctype == "linked_assignment":
        _check_keys(p, ctype, {"follower", "leader", "link_field", "fallback_field"})
        follower = _normalize_filter(p.get("follower", {"身份": "员工"}), ctype, "follower")
        leader = _normalize_filter(p.get("leader", {"身份": "ABO"}), ctype, "leader")
        if follower != {"身份": "员工"} or leader != {"身份": "ABO"}:
            _fail(ctype, "follower/leader", "当前编译器只支持 员工 跟随 ABO")
        link_field = _string(p.get("link_field", "属地城市"), ctype, "link_field")
        fallback_field = _string(p.get("fallback_field", "城市群"), ctype, "fallback_field")
        if link_field != "属地城市" or fallback_field != "城市群":
            _fail(ctype, "link_field/fallback_field", "当前编译器只支持 属地城市 + 城市群")
        return {**p, "follower": follower, "leader": leader, "link_field": link_field, "fallback_field": fallback_field}

    if ctype == "nearest_port":
        _check_keys(p, ctype, {"metric", "weight"})
        metric = _string(p.get("metric", "价格"), ctype, "metric")
        if metric not in {"价格", "耗时", "综合"}:
            _fail(ctype, "metric", "只能是 价格、耗时 或 综合")
        weight = _integer(p.get("weight", 1), ctype, "weight")
        return {**p, "metric": metric, "weight": weight}

    if ctype == "connection_required":
        _check_keys(p, ctype, {"missing_is_hard"})
        missing_is_hard = p.get("missing_is_hard", True)
        if not isinstance(missing_is_hard, bool):
            _fail(ctype, "missing_is_hard", "必须是布尔值")
        return {**p, "missing_is_hard": missing_is_hard}

    if ctype == "avoid_backtracking":
        _check_keys(p, ctype, {"weight"})
        weight = _integer(p.get("weight", 100), ctype, "weight")
        return {**p, "weight": weight}

    if ctype == "y_only_port_fallback":
        _check_keys(p, ctype, {"group_by"})
        group_by = _string(p.get("group_by", "属地城市"), ctype, "group_by")
        if group_by not in {"属地城市", "城市群"}:
            _fail(ctype, "group_by", "只能是 属地城市 或 城市群")
        return {**p, "group_by": group_by}

    raise ConstraintParamError(f"未实现的约束 type: {ctype}")


def _validate_coverage(value: Any, known_ids: set[str]) -> None:
    if not isinstance(value, list) or not value:
        raise ConstraintParamError("validation.coverage 必须是非空数组")
    allowed_statuses = {"covered", "needs_review", "not_applicable"}
    for index, item in enumerate(value):
        path = f"validation.coverage[{index}]"
        if not isinstance(item, dict):
            raise ConstraintParamError(f"{path} 必须是对象")
        required = {"source_ref", "status", "constraint_ids", "note"}
        missing = sorted(required - set(item))
        if missing:
            raise ConstraintParamError(f"{path} 缺少字段: {', '.join(missing)}")
        if not isinstance(item["source_ref"], str) or not item["source_ref"].strip():
            raise ConstraintParamError(f"{path}.source_ref 必须是非空字符串")
        if item["status"] not in allowed_statuses:
            raise ConstraintParamError(
                f"{path}.status 只能是 covered、needs_review 或 not_applicable"
            )
        ids = item["constraint_ids"]
        if not isinstance(ids, list) or any(not isinstance(value, str) for value in ids):
            raise ConstraintParamError(f"{path}.constraint_ids 必须是字符串数组")
        unknown = sorted(set(ids) - known_ids)
        if unknown:
            raise ConstraintParamError(
                f"{path}.constraint_ids 引用了不存在的规则: {', '.join(unknown)}"
            )
        if item["status"] == "covered" and not ids:
            raise ConstraintParamError(f"{path}.status=covered 时 constraint_ids 不能为空")
        if not isinstance(item["note"], str) or not item["note"].strip():
            raise ConstraintParamError(f"{path}.note 必须是非空字符串")


def normalize_constraint_document(data: Any, *, validated: bool = False) -> dict[str, Any]:
    """Validate and normalize a complete constraints JSON document."""
    if not isinstance(data, dict):
        raise ConstraintParamError("约束文档必须是对象")
    raw_constraints = data.get("constraints")
    if not isinstance(raw_constraints, list) or not raw_constraints:
        raise ConstraintParamError("constraints 必须是非空数组")

    normalized = []
    required = ("id", "kind", "type", "params", "description", "source")
    for index, raw in enumerate(raw_constraints):
        if not isinstance(raw, dict):
            raise ConstraintParamError(f"constraints[{index}] 必须是对象")
        missing = [key for key in required if key not in raw]
        if missing:
            raise ConstraintParamError(f"constraints[{index}] 缺少字段: {', '.join(missing)}")
        if not isinstance(raw["id"], str) or not raw["id"].strip():
            raise ConstraintParamError(f"constraints[{index}].id 必须是非空字符串")
        if raw["kind"] not in {"hard", "soft"}:
            raise ConstraintParamError(f"constraints[{index}].kind 必须是 hard 或 soft")
        if not isinstance(raw["description"], str) or not raw["description"].strip():
            raise ConstraintParamError(f"constraints[{index}].description 不能为空")
        _validate_kind_semantics(index, raw["kind"], raw["description"])
        try:
            params = normalize_constraint_params(raw["type"], raw["params"])
        except ConstraintParamError as exc:
            raise ConstraintParamError(f"constraints[{index}]: {exc}") from exc
        item = dict(raw)
        item["params"] = params
        normalized.append(item)

    result = dict(data)
    result["version"] = data.get("version", 1)
    result["constraints"] = normalized
    if validated:
        validation = data.get("validation")
        if not isinstance(validation, dict):
            raise ConstraintParamError("validation 必须是对象")
        status = validation.get("status")
        if status not in {"accepted", "corrected", "needs_review"}:
            raise ConstraintParamError("validation.status 无效")
        issues = validation.get("issues", [])
        if not isinstance(issues, list) or any(not isinstance(issue, str) for issue in issues):
            raise ConstraintParamError("validation.issues 必须是字符串数组")
        _validate_coverage(validation.get("coverage"), {item["id"] for item in normalized})
        result["validation"] = dict(validation)
        result["validation"]["coverage"] = validation["coverage"]
    return result
