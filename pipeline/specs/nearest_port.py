# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""nearest_port:按国内联程成本(价格/耗时/综合)软偏好最近口岸。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail, _integer, _string


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"metric", "weight"})
    metric = _string(p.get("metric", "价格"), ctype, "metric")
    if metric not in {"价格", "耗时", "综合"}:
        _fail(ctype, "metric", "只能是 价格、耗时 或 综合")
    weight = _integer(p.get("weight", 1), ctype, "weight")
    return {**p, "metric": metric, "weight": weight}


SPEC = ConstraintSpec(
    name="nearest_port",
    validate=_validate,
    compile_handler="_handle_nearest_port",
    prompt_material={
        "order": 13,
        "example": '{"metric":"综合","weight":1}',
        "contract_note": 'metric 只能是 价格/耗时/综合',
    },
)
