# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Constraint IR data model — 16 fixed constraint types.

The LLM's job is to classify free-text rules into one of these types and
fill their typed params. The compiler maps each type 1:1 to a CP-SAT handler.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .constraint_schema import normalize_constraint_params


class ConstraintType(str, Enum):
    MUST_ATTEND = "must_attend"
    SAME_GROUP_SAME_ASSIGNMENT = "same_group_same_assignment"
    SAME_GROUP_SAME_FIELD = "same_group_same_field"
    CABIN_ELIGIBILITY = "cabin_eligibility"
    CABIN_MIN = "cabin_min"
    CAPACITY = "capacity"
    CAPACITY_RATIO = "capacity_ratio"
    POOL_CAPACITY_WITH_TOLERANCE = "pool_capacity_with_tolerance"
    FORBIDDEN_FOR_SUBSET = "forbidden_for_subset"
    PREFER_MATCH = "prefer_match"
    PREFER_ATTR_WINDOW = "prefer_attr_window"
    LINKED_ASSIGNMENT = "linked_assignment"
    NEAREST_PORT = "nearest_port"
    CONNECTION_REQUIRED = "connection_required"
    AVOID_BACKTRACKING = "avoid_backtracking"
    Y_ONLY_PORT_FALLBACK = "y_only_port_fallback"


class ConstraintKind(str, Enum):
    HARD = "hard"
    SOFT = "soft"


@dataclass
class ConstraintIR:
    id: str
    kind: ConstraintKind
    type: ConstraintType
    params: dict[str, Any]
    description: str = ""
    source: str = ""
    weight: int = 0  # only meaningful for soft constraints

    def __post_init__(self):
        if isinstance(self.kind, str):
            self.kind = ConstraintKind(self.kind)
        if isinstance(self.type, str):
            self.type = ConstraintType(self.type)
        self.params = normalize_constraint_params(self.type, self.params)
        if self.kind == ConstraintKind.SOFT and self.weight == 0:
            self.weight = self.params.get("weight", 100)


def load_constraints(path: Path) -> list[ConstraintIR]:
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_constraints = data.get("constraints")
    if not isinstance(raw_constraints, list) or not raw_constraints:
        raise ValueError("constraints 必须是非空数组")

    constraints = []
    required = ("id", "kind", "type", "params", "description", "source")
    for index, raw in enumerate(raw_constraints):
        if not isinstance(raw, dict):
            raise ValueError(f"constraints[{index}] 必须是对象")
        if "requirement" in raw or "notes" in raw or "category" in raw:
            raise ValueError(
                f"constraints[{index}] 使用旧 schema；只允许标准字段 description/type/params"
            )
        if raw.get("enabled", True) is False:
            continue
        missing = [key for key in required if key not in raw]
        if missing:
            raise ValueError(f"constraints[{index}] 缺少字段: {', '.join(missing)}")
        if not isinstance(raw["description"], str) or not raw["description"].strip():
            raise ValueError(f"constraints[{index}].description 不能为空")
        fields = {key: raw[key] for key in required}
        fields["weight"] = raw.get("weight", 0)
        constraints.append(ConstraintIR(**fields))

    if not constraints:
        raise ValueError("没有启用的标准结构化约束")
    return constraints


def save_constraints(constraints: list[ConstraintIR], path: Path) -> None:
    data = {
        "version": 1,
        "constraints": [
            {
                "id": c.id,
                "kind": c.kind.value if isinstance(c.kind, ConstraintKind) else c.kind,
                "type": c.type.value if isinstance(c.type, ConstraintType) else c.type,
                "params": c.params,
                "description": c.description,
                "source": c.source,
                "weight": c.weight,
            }
            for c in constraints
        ],
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
