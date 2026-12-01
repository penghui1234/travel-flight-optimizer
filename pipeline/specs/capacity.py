# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""capacity:资源池总量上限——每航班每舱已用座位不超过总机位(配额型,硬档)。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail, _string


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"target", "by_cabin"})
    target = _string(p.get("target", "flight"), ctype, "target")
    if target != "flight":
        _fail(ctype, "target", "当前编译器只支持 flight")
    by_cabin = p.get("by_cabin", True)
    if not isinstance(by_cabin, bool):
        _fail(ctype, "by_cabin", "必须是布尔值")
    return {**p, "target": target, "by_cabin": by_cabin}


SPEC = ConstraintSpec(
    name="capacity",
    validate=_validate,
    compile_handler="_handle_capacity",
    prompt_material={
        "order": 6,
        "example": '{"target":"flight","by_cabin":true}',
    },
)
