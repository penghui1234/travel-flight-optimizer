# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""must_attend:仅出席/入住且国际交通公司安排的人员参与分配(资源管线内建语义)。

编译侧为空操作:活跃人员口径由 filter_active_persons 在建 unit 前处理。
"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _normalize_filter


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"filter"})
    return {**p, "filter": _normalize_filter(p.get("filter", {
        "出席意向": "出席", "国际交通": "公司安排"
    }), ctype, "filter")}


SPEC = ConstraintSpec(
    name="must_attend",
    validate=_validate,
    compile_handler="_handle_must_attend",
    prompt_material={
        "order": 1,
        "example": '{"filter":{"出席意向":"出席","国际交通":"公司安排"}}',
    },
)
