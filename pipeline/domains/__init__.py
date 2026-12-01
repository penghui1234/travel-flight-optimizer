# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""领域包(domains)自动发现与注册(设计 v3 §4.6,阶段 3)。

每个 pack 模块定义一个 ``PACK`` 常量(:class:`DomainPack` 实例),本模块按
包内模块名排序依次收编进 ``pipeline.domain_pack`` 注册表(确定性注册顺序)。
**新增一个领域 = 在本包中加一个 pack 文件**,内核公共代码零改动——hotel.py
骨架即为该机制的验证样本。

本包刻意只依赖 ``pipeline.domain_pack`` 与各 pack 模块自身:pack 模块可以
引用 resource_schema 的校验原语,resource_schema 不导入本包(运行期惰性
导入),避免循环依赖。
"""

from __future__ import annotations

import importlib
import pkgutil

from .. import domain_pack
from ..domain_pack import DomainPack

__all__ = ["get_active_pack"]


def _discover_packs() -> None:
    """按模块名排序收编包内全部 pack(确定性注册顺序)。"""
    for module_info in sorted(pkgutil.iter_modules(__path__), key=lambda info: info.name):
        if module_info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{module_info.name}")
        pack = getattr(module, "PACK", None)
        if pack is None:
            raise ValueError(f"pack 模块缺少 PACK 常量: {module_info.name}")
        domain_pack.register_pack(pack)


_discover_packs()


def get_active_pack() -> DomainPack:
    """取当前部署的默认领域包(一个部署实例一个默认领域)。"""
    return domain_pack.get_pack()
