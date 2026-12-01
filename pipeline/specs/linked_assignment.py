# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""linked_assignment:跟随方与被跟随方同分配(关联跟随型),如「员工跟随本属地城市 ABO」。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import _check_keys, _fail, _normalize_filter, _string


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"follower", "leader", "link_field", "fallback_field"})
    follower = _normalize_filter(p.get("follower", {"身份": "员工"}), ctype, "follower")
    leader = _normalize_filter(p.get("leader", {"身份": "ABO"}), ctype, "leader")
    if follower != {"身份": "员工"} or leader != {"身份": "ABO"}:
        _fail(ctype, "follower/leader", "当前编译器只支持 员工 跟随 ABO")
    link_field = _string(p.get("link_field", "属地城市"), ctype, "link_field")
    fallback_field = _string(p.get("fallback_field", "城市群"), ctype, "fallback_field")
    if link_field != "属地城市" or fallback_field != "城市群":
        _fail(ctype, "link_field/fallback_field", "当前编译器只支持 属地城市 + 城市群")
    return {**p, "follower": follower, "leader": leader, "link_field": link_field, "fallback_field": fallback_field}


SPEC = ConstraintSpec(
    name="linked_assignment",
    validate=_validate,
    compile_handler="_handle_linked_assignment",
    prompt_material={
        "order": 12,
        "example": '{"follower":{"身份":"员工"},"leader":{"身份":"ABO"},"link_field":"属地城市","fallback_field":"城市群"}',
    },
)
