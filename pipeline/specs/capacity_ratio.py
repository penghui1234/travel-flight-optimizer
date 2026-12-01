# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""capacity_ratio:客座率/入住率上限——每航班每舱已用座位不超过 floor(max_ratio × 总机位)。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail, _number, _string


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"target", "by_cabin", "max_ratio"})
    target = _string(p.get("target", "flight"), ctype, "target")
    if target != "flight":
        _fail(ctype, "target", "当前编译器只支持 flight")
    by_cabin = p.get("by_cabin", True)
    if not isinstance(by_cabin, bool):
        _fail(ctype, "by_cabin", "必须是布尔值")
    ratio = _number(p.get("max_ratio", 0.8), ctype, "max_ratio", minimum=0, maximum=1)
    return {**p, "target": target, "by_cabin": by_cabin, "max_ratio": ratio}


SPEC = ConstraintSpec(
    name="capacity_ratio",
    validate=_validate,
    compile_handler="_handle_capacity_ratio",
    prompt_material={
        "order": 7,
        "example": '{"target":"flight","by_cabin":true,"max_ratio":0.8}',
        "contract_note": 'max_ratio 必须在 0..1',
    },
)
