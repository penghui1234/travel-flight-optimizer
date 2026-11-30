# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Shared type-specific schema for structured constraint parameters.

The extractor and compiler must agree on the shape of ``ConstraintIR.params``.
This module intentionally has no dependency on ``constraints.py`` so it can be
packaged into the MCP Lambda independently from the solver pipeline.

16 类约束的校验知识集中在自描述注册表 ``pipeline.specs``(设计 v3 §4.1):
CONSTRAINT_TYPES 与 normalize_constraint_params 均由 SPEC_REGISTRY 派生,
各类型的校验分支在各 spec 模块内;本模块保留文档级校验(结构、软硬语义、
coverage 账本)。注册表同样不依赖 ortools,MCP Lambda 打包
constraint_schema + specs 即可运行(deploy/setup.py 同步打包)。
"""

from __future__ import annotations

import re
from typing import Any

from .specs import SPEC_REGISTRY
from .specs._validators import ConstraintParamError

__all__ = [
    "CONSTRAINT_TYPES",
    "ConstraintParamError",
    "normalize_constraint_document",
    "normalize_constraint_params",
]


# 注册表派生的类型清单(自动发现顺序;集合与原 16 类一致)。
CONSTRAINT_TYPES = tuple(SPEC_REGISTRY)


def _type_name(constraint_type: Any) -> str:
    value = getattr(constraint_type, "value", constraint_type)
    return str(value)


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

    实现:按类型名查注册表,分派到该类型 spec 的 validate(校验分支与原
    if 链逐字节一致)。
    """
    ctype = _type_name(constraint_type)
    spec = SPEC_REGISTRY.get(ctype)
    if spec is None:
        raise ConstraintParamError(f"未知约束 type: {ctype}")
    if not isinstance(params, dict):
        raise ConstraintParamError(f"{ctype}.params 必须是对象")
    return spec.validate(ctype, dict(params))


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
