# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""same_group_same_assignment:同户籍号的人分配到同一去返程组合(资源管线内建语义)。

编译侧为空操作:unit 构造(build_units)已按户籍号分组。
"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail, _string


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"group_by", "target"})
    group_by = _string(p.get("group_by", "户籍号"), ctype, "group_by")
    target = _string(p.get("target", "flight_pair"), ctype, "target")
    if group_by != "户籍号" or target != "flight_pair":
        _fail(ctype, "group_by/target", "当前编译器只支持 户籍号 + flight_pair")
    return {**p, "group_by": group_by, "target": target}


SPEC = ConstraintSpec(
    name="same_group_same_assignment",
    validate=_validate,
    compile_handler="_handle_same_group_same_assignment",
    prompt_material={
        "order": 2,
        "example": '{"group_by":"户籍号","target":"flight_pair"}',
    },
)
