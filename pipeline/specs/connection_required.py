# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""connection_required:要求属地城市到所选口岸存在国内联程(缺联程可硬可软)。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"missing_is_hard"})
    missing_is_hard = p.get("missing_is_hard", True)
    if not isinstance(missing_is_hard, bool):
        _fail(ctype, "missing_is_hard", "必须是布尔值")
    return {**p, "missing_is_hard": missing_is_hard}


SPEC = ConstraintSpec(
    name="connection_required",
    validate=_validate,
    compile_handler="_handle_connection_required",
    prompt_material={
        "order": 14,
        "example": '{"missing_is_hard":true}',
        "contract_note": '只能有 missing_is_hard，禁止 from、to、city_pair、city_from、city_to',
        "hint_note": '不得添加 from、to、city_pair 等字段',
    },
)
