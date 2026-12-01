# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""y_only_port_fallback:城市存在 Y-only 口岸时,该城市全部 unit 留在该口岸。

编译期控制流典型(先聚合口岸舱位判定 Y-only 再建 chosen 变量),永不可模板化
(设计 v3 §5/§8)。
"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail, _string


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"group_by"})
    group_by = _string(p.get("group_by", "属地城市"), ctype, "group_by")
    if group_by not in {"属地城市", "城市群"}:
        _fail(ctype, "group_by", "只能是 属地城市 或 城市群")
    return {**p, "group_by": group_by}


SPEC = ConstraintSpec(
    name="y_only_port_fallback",
    validate=_validate,
    compile_handler="_handle_y_only_port_fallback",
    prompt_material={
        "order": 16,
        "example": '{"group_by":"属地城市"}',
        "contract_note": 'group_by 只能是 属地城市/城市群',
    },
)
