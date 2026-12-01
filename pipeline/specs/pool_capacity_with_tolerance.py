# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""pool_capacity_with_tolerance:按(口岸,批次)聚合的资源池总量 N ± 容差(配额型,容差档)。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail, _number, _string_list


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"pool_by", "tolerance"})
    pool_by = _string_list(p.get("pool_by", ["口岸", "批次"]), ctype, "pool_by")
    if pool_by != ["口岸", "批次"]:
        _fail(ctype, "pool_by", "当前编译器只支持 [口岸, 批次]")
    tolerance = _number(p.get("tolerance", 10), ctype, "tolerance", minimum=0)
    return {**p, "pool_by": pool_by, "tolerance": tolerance}


SPEC = ConstraintSpec(
    name="pool_capacity_with_tolerance",
    validate=_validate,
    compile_handler="_handle_pool_capacity_with_tolerance",
    prompt_material={
        "order": 8,
        "example": '{"pool_by":["口岸","批次"],"tolerance":10}',
        "contract_note": 'tolerance 必须非负',
    },
)
