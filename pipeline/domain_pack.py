# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""DomainPack 接口与注册表(设计 v3 §4.6,阶段 3:纯搬运式抽象)。

内核与领域解耦:内核保留两阶段求解、不可行诊断、``x[unit][candidate]``
骨架 + exactly-one、注册表/模板机制、审核流机制(全部领域无关);领域特异的
资源 schema、字段字典、单元构建参数、模板子集、UI 文案键与默认行为约束集
收进领域包(DomainPack),内核改为从 pack 读取。

pack 的声明位置:``pipeline/domains/`` 包,每个模块定义一个 ``PACK`` 常量
(DomainPack 实例),由 ``pipeline.domains`` 自动发现并注册。**新增一个领域
= 在该包中加一个 pack 文件**,内核公共代码零改动。

部署形态(v2 §3.2 原则 4):一个部署实例一个默认领域,共享代码不共享数据;
默认领域由 ``DEFAULT_DOMAIN`` 给出,``get_pack()`` 缺省返回它。

本模块刻意不依赖 pipeline 其他模块(仅标准库):pack 模块(domains/flight 等)
依赖 resource_schema 的校验原语,而 resource_schema 依赖本模块的注册表,
因此本模块必须是依赖图的最底层。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

__all__ = [
    "DEFAULT_DOMAIN",
    "DomainPack",
    "DomainPackNotFoundError",
    "FieldInfo",
    "get_pack",
    "list_packs",
    "register_pack",
]

# 一个部署实例一个默认领域(本期唯一真实领域是航班;酒店为骨架占位)。
DEFAULT_DOMAIN = "flight"


class DomainPackNotFoundError(KeyError):
    """按名取领域包未命中:部署配置错误或 pack 文件缺失。"""


@dataclass(frozen=True)
class FieldInfo:
    """字段字典条目:模板表单下拉、提取提示词、资源审核页共用的事实源。

    - ``resource``:字段所属的资源 kind(``person``/``flight``/...)。
    - ``field_type``:text/number/integer/boolean/time/map_number 等。
    - ``label``:中文说明。
    - ``choices``:枚举取值(可选),供模板槽位下拉与校验引用。
    """

    resource: str
    field_type: str
    label: str
    choices: tuple[str, ...] | None = None


@dataclass(frozen=True)
class DomainPack:
    """一个领域的自描述包:内核按此接口读取领域特异内容。

    - ``name``/``label_zh``:领域标识(``flight``/``hotel``)与中文名。
    - ``resource_keys``:本领域的资源种类清单(资源 schema 的具体化)。
    - ``normalize_item(resource_type, item, index) -> {id, attrs}``:
      单条资源归一化(领域字段校验);非法输入抛 ResourceValidationError。
    - ``validate_document(normalized)``:文档级校验(跨资源引用、活跃
      人口径等),非法输入抛 ResourceValidationError。
    - ``field_dictionary``:字段字典(适用人群/指标字段/资源等级选项的
      事实源)。
    - ``populations``:适用人群选项(规则页下拉)。
    - ``metric_fields``:指标字段(如 价格/耗时/综合)。
    - ``cabin_names``/``cabin_order``/``cabin_options``/``cabin_mapping``:
      资源等级(舱位)体系:等级清单、优劣次序、人员字段合法取值、
      申请等级到可坐等级的默认映射(可降舱不可升舱)。
    - ``unit_group_key``:单元构建分组键(航班域为 户籍号)。
    - ``active_filter``:适用(活跃)人口径,{字段: 取值} 全部相等才算活跃。
    - ``template_ids``:本领域启用的规则模板子集(id 必须命中 RULE_TEMPLATES)。
    - ``slot_domains``:模板槽位取值域(方向/舱位/偏好模式/默认映射等)。
    - ``ui_copy``:UI 文案键(上传表单标签、审核页标题等)。
    - ``default_constraint_types``:默认行为约束集(must_attend、
      connection_required 等,类型名必须命中约束注册表)。
    """

    name: str
    label_zh: str
    # 资源 schema(领域特异的具体化)
    resource_keys: tuple[str, ...]
    normalize_item: Callable[[str, Any, int], dict[str, Any]]
    validate_document: Callable[[dict[str, list[dict[str, Any]]]], None]
    # 字段字典
    field_dictionary: dict[str, FieldInfo]
    populations: tuple[str, ...]
    metric_fields: tuple[str, ...]
    cabin_names: tuple[str, ...]
    cabin_order: dict[str, int]
    cabin_options: tuple[str, ...]
    cabin_mapping: dict[str, list[str]]
    # 单元构建参数与适用人口径
    unit_group_key: str
    active_filter: dict[str, str]
    # 模板子集与槽位取值域
    template_ids: tuple[str, ...]
    slot_domains: dict[str, Any]
    # UI 文案键
    ui_copy: dict[str, str]
    # 默认行为约束集
    default_constraint_types: tuple[str, ...]
    # 可选资源(如航班域 leg):仅当文档含该键时进入归一化,旧文档保持原键集。
    optional_resource_keys: tuple[str, ...] = ()


_PACKS: dict[str, DomainPack] = {}


def register_pack(pack: DomainPack) -> None:
    """注册一个领域包;同名重复注册视为定义错误,导入即暴露。"""
    if not isinstance(pack, DomainPack):
        raise TypeError(f"pack 必须是 DomainPack 实例: {type(pack).__name__}")
    if pack.name in _PACKS:
        raise ValueError(f"领域包重复注册: {pack.name}")
    _PACKS[pack.name] = pack


def get_pack(name: str | None = None) -> DomainPack:
    """按名取领域包;缺省返回默认领域(一个部署实例一个默认领域)。"""
    key = name or DEFAULT_DOMAIN
    try:
        return _PACKS[key]
    except KeyError:
        raise DomainPackNotFoundError(f"领域包未注册: {key}") from None


def list_packs() -> tuple[str, ...]:
    """已注册的领域包名(注册顺序)。"""
    return tuple(_PACKS)
