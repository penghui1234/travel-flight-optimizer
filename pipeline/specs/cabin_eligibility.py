# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""cabin_eligibility:舱位资格映射——按可乘坐舱位分配,不可升舱、可降舱。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _CABINS, _check_keys, _fail, _object, _string, _string_list


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"person_field", "mapping"})
    person_field = _string(p.get("person_field", "可乘坐舱位"), ctype, "person_field")
    if person_field != "可乘坐舱位":
        _fail(ctype, "person_field", "当前编译器只支持 可乘坐舱位")
    mapping = _object(p.get("mapping", {
        "头等舱": ["F", "C", "Y"],
        "商务舱": ["C", "Y"],
        "经济舱": ["Y"],
    }), ctype, "mapping")
    for name, cabins in mapping.items():
        _string(name, ctype, "mapping.<key>")
        values = _string_list(cabins, ctype, f"mapping.{name}")
        if any(cabin not in _CABINS for cabin in values):
            _fail(ctype, f"mapping.{name}", "舱位只能是 F、C、Y")
    return {**p, "person_field": person_field, "mapping": mapping}


SPEC = ConstraintSpec(
    name="cabin_eligibility",
    validate=_validate,
    compile_handler="_handle_cabin_eligibility",
    prompt_material={
        "order": 4,
        "example": '{"person_field":"可乘坐舱位","mapping":{"头等舱":["F","C"],"商务舱":["C","Y"],"经济舱":["Y"]}}',
        "contract_note": 'mapping 值只能是 F/C/Y 数组',
    },
)
