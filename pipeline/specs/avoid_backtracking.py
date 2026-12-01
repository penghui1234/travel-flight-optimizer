# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""avoid_backtracking:惩罚或禁止被标记为倒飞的国内联程路线。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _integer


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"weight"})
    weight = _integer(p.get("weight", 100), ctype, "weight")
    return {**p, "weight": weight}


SPEC = ConstraintSpec(
    name="avoid_backtracking",
    validate=_validate,
    compile_handler="_handle_avoid_backtracking",
    prompt_material={
        "order": 15,
        "example": '{"weight":100}',
    },
)
