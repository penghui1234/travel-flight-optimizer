# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""prefer_match:分组一致的软偏好档,如「优先匹配口岸城市=属地城市」。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail, _integer, _string


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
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


SPEC = ConstraintSpec(
    name="prefer_match",
    validate=_validate,
    compile_handler="_handle_prefer_match",
    prompt_material={
        "order": 10,
        "example": '{"prefer":"口岸城市=属地城市","group_by":"属地城市","weight":100}',
        "contract_note": 'prefer 只能是该值或“同属地城市尽量同航班”',
    },
)
