# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""16 类约束的自描述注册表(设计 v3 §4.1):约束类型知识的唯一事实源。

constraint_schema.CONSTRAINT_TYPES、normalize_constraint_params、
compiler.HANDLERS、constraints.ConstraintType 全部由本注册表派生。

注册方式为包内自动发现:每个 spec 模块定义一个 ``SPEC`` 常量(ConstraintSpec
实例),本模块按包内模块名排序依次收编。**新增一类约束 = 在本包中加一个
spec 文件,公共代码零改动**;下划线开头的模块(_base/_validators)是共享
设施,不参与注册。

本包刻意不依赖 ortools 与 constraints.py:MCP Lambda 只打包校验侧
(constraint_schema + specs)即可运行;编译函数由 compiler.py 按
spec.compile_handler 延迟绑定。
"""

from __future__ import annotations

import importlib
import pkgutil

from ._base import ConstraintSpec


def _discover_specs() -> dict[str, ConstraintSpec]:
    """按模块名排序收编包内全部 spec(确定性注册顺序)。"""
    registry: dict[str, ConstraintSpec] = {}
    for module_info in sorted(pkgutil.iter_modules(__path__), key=lambda info: info.name):
        if module_info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{module_info.name}")
        spec = getattr(module, "SPEC", None)
        if spec is None:
            raise ValueError(f"spec 模块缺少 SPEC 常量: {module_info.name}")
        if spec.name in registry:
            raise ValueError(f"约束类型重复注册: {spec.name}")
        registry[spec.name] = spec
    return registry


SPEC_REGISTRY: dict[str, ConstraintSpec] = _discover_specs()


def get_spec(name: str) -> ConstraintSpec | None:
    """按类型名查 spec;未注册返回 None。"""
    return SPEC_REGISTRY.get(name)
