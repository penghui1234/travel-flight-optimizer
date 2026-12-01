# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""prefer_attr_window:抵达/入住时间窗软偏好(时间窗型),如「去程尽量 12:00–18:00 抵达」。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import (
    _DIRECTIONS,
    _check_keys,
    _fail,
    _integer,
    _string,
    _validate_time,
)


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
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


SPEC = ConstraintSpec(
    name="prefer_attr_window",
    validate=_validate,
    compile_handler="_handle_prefer_attr_window",
    prompt_material={
        "order": 11,
        "example": '{"direction":"去程","field":"抵达","window":["12:00","18:00"],"weight":80}',
        "contract_note": 'direction 只能是 去程/回程',
    },
)
