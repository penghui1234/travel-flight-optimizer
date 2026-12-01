# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""forbidden_for_subset:条件排除 + 例外人群(筛选排除型),如「非例外城市不安排廉航」。"""

from __future__ import annotations

from typing import Any

from ._base import ConstraintSpec
from ._validators import (
    _check_keys,
    _fail,
    _integer,
    _normalize_filter,
    _object,
    _string,
)


def _validate(ctype: str, p: dict[str, Any]) -> dict[str, Any]:
    _check_keys(p, ctype, {"resource_filter", "exception", "weight", "only_if_alternative", "nearby_by_port"})
    resource_filter = _normalize_filter(p.get("resource_filter", {"是否廉航": True}), ctype, "resource_filter")
    if resource_filter != {"是否廉航": True}:
        _fail(ctype, "resource_filter", "当前编译器只支持 是否廉航=true")
    exception = _object(p.get("exception", {}), ctype, "exception")
    cities = exception.get("属地城市_in", [])
    if not isinstance(cities, list) or any(not isinstance(city, str) for city in cities):
        _fail(ctype, "exception.属地城市_in", "必须是字符串数组")
    nearby = _object(p.get("nearby_by_port", {}), ctype, "nearby_by_port")
    for port, port_cities in nearby.items():
        _string(port, ctype, "nearby_by_port.<key>")
        if not isinstance(port_cities, list) or any(not isinstance(city, str) for city in port_cities):
            _fail(ctype, f"nearby_by_port.{port}", "必须是字符串数组")
    only_if_alternative = p.get("only_if_alternative", True)
    if not isinstance(only_if_alternative, bool):
        _fail(ctype, "only_if_alternative", "必须是布尔值")
    weight = _integer(p.get("weight", 200), ctype, "weight")
    return {
        **p,
        "resource_filter": resource_filter,
        "exception": {**exception, "属地城市_in": cities},
        "nearby_by_port": nearby,
        "only_if_alternative": only_if_alternative,
        "weight": weight,
    }


SPEC = ConstraintSpec(
    name="forbidden_for_subset",
    validate=_validate,
    compile_handler="_handle_forbidden_for_subset",
    prompt_material={
        "order": 9,
        "example": '{"resource_filter":{"是否廉航":true},"exception":{"属地城市_in":[]},"weight":200}',
        "contract_note": 'resource_filter 只能是 是否廉航=true',
    },
)
