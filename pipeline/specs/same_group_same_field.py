# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""same_group_same_field:同属地城市/城市群的人从同一口岸出发(分组一致型,硬档)。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail, _string


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"group_by", "target_field"})
    group_by = _string(p.get("group_by", "属地城市"), ctype, "group_by")
    if group_by not in {"属地城市", "城市群"}:
        _fail(ctype, "group_by", "只能是 属地城市 或 城市群")
    target = _string(p.get("target_field", "flight_pair.口岸"), ctype, "target_field")
    if target != "flight_pair.口岸":
        _fail(ctype, "target_field", "当前编译器只支持 flight_pair.口岸")
    return {**p, "group_by": group_by, "target_field": target}


SPEC = ConstraintSpec(
    name="same_group_same_field",
    validate=_validate,
    compile_handler="_handle_same_group_same_field",
    prompt_material={
        "order": 3,
        "example": '{"group_by":"属地城市","target_field":"flight_pair.口岸"}',
    },
)
