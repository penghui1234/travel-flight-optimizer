# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""ConstraintSpec:每类约束一个自描述规格(设计 v3 §4.1 四件套)。

四件套:校验(validate)+ 编译(compile_handler)+ 模板外壳占位
(template_meta)+ 提示词素材(prompt_material)。validate 从
constraint_schema 的 if 链逐段搬入,compile_handler 按名引用
compiler.py 现有 _handle_* 函数(不改编译实现);prompt_material
已填(提取提示词由 specs._prompt 从注册表生成),模板外壳留占位,
后续阶段填充。

specs 包刻意不依赖 ortools 与 constraints.py:compile_handler 是
compiler.py 中的函数名,由 compiler 导入时按名绑定,因此 MCP Lambda
只需打包校验侧(constraint_schema + specs)即可运行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class ConstraintSpec:
    """一类约束的自描述规格。

    - ``name``:约束类型名(与 ConstraintType 枚举值一致)。
    - ``validate(ctype, params) -> dict``:参数校验与归一化,非法输入抛
      ConstraintParamError;行为与 constraint_schema 原 if 链分支逐字节一致。
    - ``compile_handler``:compiler.py 内编译函数名,延迟按名绑定,
      避免 specs 包依赖 ortools。
    - ``template_meta``:模板外壳元数据占位(后续阶段填)。
    - ``prompt_material``:提取提示词素材(order/example,可选
      contract_note/hint_note),由 specs._prompt 拼成契约文本。
    """

    name: str
    validate: Callable[[str, dict[str, Any]], dict[str, Any]]
    compile_handler: str
    template_meta: dict[str, Any] = field(default_factory=dict)
    prompt_material: dict[str, Any] = field(default_factory=dict)
