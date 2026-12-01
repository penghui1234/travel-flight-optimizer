# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""cabin_min:指定人群(如职级)的最低舱位/房型下限,如「VIP 至少商务舱」。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _CABINS, _check_keys, _fail, _object, _string, _string_list


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"if", "min_cabin"})
    condition = _object(p.get("if", {}), ctype, "if")
    if "职级" in condition:
        levels = _string_list(condition["职级"], ctype, "if.职级")
        condition["职级"] = levels
    minimum = _string(p.get("min_cabin", "C"), ctype, "min_cabin")
    if minimum not in _CABINS:
        _fail(ctype, "min_cabin", "只能是 F、C、Y")
    return {**p, "if": condition, "min_cabin": minimum}


SPEC = ConstraintSpec(
    name="cabin_min",
    validate=_validate,
    compile_handler="_handle_cabin_min",
    prompt_material={
        "order": 5,
        "example": '{"if":{"职级":["VIP1","VIP2"]},"min_cabin":"C"}',
        "contract_note": 'min_cabin 只能是 F/C/Y',
    },
)
