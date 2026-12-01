# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""提取提示词生成:从注册表拼出契约文本(设计 v3 §4.1 提示词素材)。

每类约束的提示词素材住在各自 spec 的 ``prompt_material`` 中:

- ``order``:契约与枚举中的展示顺序(沿用旧提示词的固有顺序,
  与注册表按模块名的字典序无关)。
- ``example``:该类型合法 params 的示例 JSON(契约行与纠错提示共用)。
- ``contract_note``:可选,契约行尾的全角分号注解(如取值域限制)。
- ``hint_note``:可选,write_extraction 纠错提示尾注。

本模块按 ``(order, name)`` 确定性排序拼装;新类型注册并填写素材后,
提取提示词自动包含它——契约只有注册表这一处真源,不再有第二份手工誊写。
"""

from __future__ import annotations

from . import SPEC_REGISTRY
from ._base import ConstraintSpec

# 契约的首尾行是注册表级共用文案(非单类型素材),一并收在本模块单源维护。
_CONTRACT_HEADER = (
    "固定约束 params 契约（只能使用下列字段；不要翻译、改名或添加字段；"
    "可省略的字段使用示例默认值）："
)
_CONTRACT_FOOTER = (
    "允许的 params 元数据只有 confidence、tolerance_sign、validation_note；"
    "业务字段必须留在 description，不能塞进 params。"
)

# 未显式声明 order 的素材排到最后,保证新类型追加而不打乱既有顺序。
_DEFAULT_ORDER = 10 ** 6


def _prompt_specs() -> list[ConstraintSpec]:
    """按契约展示顺序返回带提示词素材的 spec(确定性排序)。"""
    specs = [spec for spec in SPEC_REGISTRY.values() if spec.prompt_material]
    return sorted(
        specs,
        key=lambda spec: (spec.prompt_material.get("order", _DEFAULT_ORDER), spec.name),
    )


def build_type_enumeration() -> str:
    """按契约顺序顿号连接全部类型名(系统提示词的 type 白名单)。"""
    return "、".join(spec.name for spec in _prompt_specs())


def build_canonical_contract() -> str:
    """生成固定约束 params 契约全文(提取/校验 Harness 系统提示词用)。"""
    lines = [_CONTRACT_HEADER]
    for spec in _prompt_specs():
        material = spec.prompt_material
        line = f"- {spec.name}: {material['example']}"
        note = material.get("contract_note")
        if note:
            line += f"；{note}"
        lines.append(line)
    lines.append(_CONTRACT_FOOTER)
    return "\n".join(lines)


def build_param_hints() -> dict[str, str]:
    """生成各类型合法 params 纠错提示(write_extraction 报错反馈用)。"""
    hints = {}
    for spec in _prompt_specs():
        material = spec.prompt_material
        hint = material["example"]
        note = material.get("hint_note")
        if note:
            hint += f"；{note}"
        hints[spec.name] = hint
    return hints
