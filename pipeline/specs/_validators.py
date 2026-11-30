# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""spec 校验共用的私有助手与常量(自 constraint_schema 原样搬入,行为不变)。

ConstraintParamError 定义于此并由 constraint_schema 再导出,避免
specs 包反向依赖 constraint_schema 造成循环导入。
"""

from __future__ import annotations

import math
import re
from typing import Any

_META_KEYS = {"confidence", "tolerance_sign", "validation_note"}
_CABINS = {"F", "C", "Y"}
_DIRECTIONS = {"去程", "回程"}
_TIME_RE = re.compile(r"^(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$")


class ConstraintParamError(ValueError):
    """Raised when a constraint's params do not match its type contract."""


def _fail(ctype: str, field: str, message: str) -> None:
    raise ConstraintParamError(f"{ctype}.params.{field}: {message}")


def _object(value: Any, ctype: str, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(ctype, field, "必须是对象")
    return dict(value)


def _string(value: Any, ctype: str, field: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        _fail(ctype, field, "必须是非空字符串")
    return value.strip()


def _number(value: Any, ctype: str, field: str, *, minimum: float | None = None,
            maximum: float | None = None) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(ctype, field, "必须是数字")
    if not math.isfinite(float(value)):
        _fail(ctype, field, "必须是有限数字")
    if minimum is not None and value < minimum:
        _fail(ctype, field, f"不能小于 {minimum}")
    if maximum is not None and value > maximum:
        _fail(ctype, field, f"不能大于 {maximum}")
    return value


def _integer(value: Any, ctype: str, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(ctype, field, "必须是整数")
    if value < minimum:
        _fail(ctype, field, f"不能小于 {minimum}")
    return value


def _string_list(value: Any, ctype: str, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        _fail(ctype, field, "必须是非空字符串数组")
    return [_string(item, ctype, f"{field}[{index}]") for index, item in enumerate(value)]


def _check_keys(params: dict[str, Any], ctype: str, allowed: set[str]) -> None:
    unknown = sorted(set(params) - allowed - _META_KEYS)
    if unknown:
        _fail(ctype, "<object>", f"包含未定义字段: {', '.join(unknown)}")


def _validate_time(value: Any, ctype: str, field: str) -> str:
    value = _string(value, ctype, field)
    if not _TIME_RE.fullmatch(value):
        _fail(ctype, field, "必须是 HH:MM 或 HH:MM:SS")
    return value


def _normalize_filter(value: Any, ctype: str, field: str) -> dict[str, Any]:
    result = _object(value, ctype, field)
    for key, item in result.items():
        _string(key, ctype, f"{field}.<key>")
        if not isinstance(item, (str, int, float, bool)) or isinstance(item, (list, dict)):
            _fail(ctype, f"{field}.{key}", "值必须是字符串、数字或布尔值")
    return result
