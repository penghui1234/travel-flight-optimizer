# -*- coding: utf-8 -*-
"""提取提示词生成测试:注册表是契约唯一事实源。

钉住行为不变标准——生成文本与改造前的旧字面量逐字节一致:
- deploy/setup.py 的 _EXTRACT_CANONICAL_CONTRACT(提取/校验系统提示词契约);
- lambda/mcp_tools.py 的 _CONSTRAINT_PARAM_HINTS(write_extraction 纠错提示);
- 系统提示词中的 type 枚举。
另钉:16 类素材齐全、每类原文片段在位、虚拟类型注册后提示词自动包含。
"""

import importlib
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

from pipeline.specs import SPEC_REGISTRY
from pipeline.specs._base import ConstraintSpec
from pipeline.specs._prompt import (
    build_canonical_contract,
    build_param_hints,
    build_type_enumeration,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# ── 旧字面量基线(改造前原文,逐字节,不得改动) ────────────────────────────────

# 改造前 deploy/setup.py 的 _EXTRACT_CANONICAL_CONTRACT。
_OLD_CANONICAL_CONTRACT = '''
固定约束 params 契约（只能使用下列字段；不要翻译、改名或添加字段；可省略的字段使用示例默认值）：
- must_attend: {"filter":{"出席意向":"出席","国际交通":"公司安排"}}
- same_group_same_assignment: {"group_by":"户籍号","target":"flight_pair"}
- same_group_same_field: {"group_by":"属地城市","target_field":"flight_pair.口岸"}
- cabin_eligibility: {"person_field":"可乘坐舱位","mapping":{"头等舱":["F","C"],"商务舱":["C","Y"],"经济舱":["Y"]}}；mapping 值只能是 F/C/Y 数组
- cabin_min: {"if":{"职级":["VIP1","VIP2"]},"min_cabin":"C"}；min_cabin 只能是 F/C/Y
- capacity: {"target":"flight","by_cabin":true}
- capacity_ratio: {"target":"flight","by_cabin":true,"max_ratio":0.8}；max_ratio 必须在 0..1
- pool_capacity_with_tolerance: {"pool_by":["口岸","批次"],"tolerance":10}；tolerance 必须非负
- forbidden_for_subset: {"resource_filter":{"是否廉航":true},"exception":{"属地城市_in":[]},"weight":200}；resource_filter 只能是 是否廉航=true
- prefer_match: {"prefer":"口岸城市=属地城市","group_by":"属地城市","weight":100}；prefer 只能是该值或“同属地城市尽量同航班”
- prefer_attr_window: {"direction":"去程","field":"抵达","window":["12:00","18:00"],"weight":80}；direction 只能是 去程/回程
- linked_assignment: {"follower":{"身份":"员工"},"leader":{"身份":"ABO"},"link_field":"属地城市","fallback_field":"城市群"}
- nearest_port: {"metric":"综合","weight":1}；metric 只能是 价格/耗时/综合
- connection_required: {"missing_is_hard":true}；只能有 missing_is_hard，禁止 from、to、city_pair、city_from、city_to
- avoid_backtracking: {"weight":100}
- y_only_port_fallback: {"group_by":"属地城市"}；group_by 只能是 属地城市/城市群
允许的 params 元数据只有 confidence、tolerance_sign、validation_note；业务字段必须留在 description，不能塞进 params。
'''.strip()

# 改造前 lambda/mcp_tools.py 的 _CONSTRAINT_PARAM_HINTS。
_OLD_PARAM_HINTS = {
    "must_attend": (
        '{"filter":{"出席意向":"出席","国际交通":"公司安排"}}'
    ),
    "same_group_same_assignment": (
        '{"group_by":"户籍号","target":"flight_pair"}'
    ),
    "same_group_same_field": (
        '{"group_by":"属地城市","target_field":"flight_pair.口岸"}'
    ),
    "cabin_eligibility": (
        '{"person_field":"可乘坐舱位",'
        '"mapping":{"头等舱":["F","C"],"商务舱":["C","Y"],"经济舱":["Y"]}}'
    ),
    "cabin_min": (
        '{"if":{"职级":["VIP1","VIP2"]},"min_cabin":"C"}'
    ),
    "capacity": (
        '{"target":"flight","by_cabin":true}'
    ),
    "capacity_ratio": (
        '{"target":"flight","by_cabin":true,"max_ratio":0.8}'
    ),
    "pool_capacity_with_tolerance": (
        '{"pool_by":["口岸","批次"],"tolerance":10}'
    ),
    "forbidden_for_subset": (
        '{"resource_filter":{"是否廉航":true},'
        '"exception":{"属地城市_in":[]},"weight":200}'
    ),
    "prefer_match": (
        '{"prefer":"口岸城市=属地城市","group_by":"属地城市","weight":100}'
    ),
    "prefer_attr_window": (
        '{"direction":"去程","field":"抵达",'
        '"window":["12:00","18:00"],"weight":80}'
    ),
    "linked_assignment": (
        '{"follower":{"身份":"员工"},"leader":{"身份":"ABO"},'
        '"link_field":"属地城市","fallback_field":"城市群"}'
    ),
    "nearest_port": (
        '{"metric":"综合","weight":1}'
    ),
    "connection_required": (
        '{"missing_is_hard":true}；不得添加 from、to、city_pair 等字段'
    ),
    "avoid_backtracking": (
        '{"weight":100}'
    ),
    "y_only_port_fallback": (
        '{"group_by":"属地城市"}'
    ),
}

# 改造前系统提示词中的 type 枚举。
_OLD_TYPE_ENUMERATION = (
    "must_attend、same_group_same_assignment、same_group_same_field、"
    "cabin_eligibility、cabin_min、capacity、capacity_ratio、"
    "pool_capacity_with_tolerance、forbidden_for_subset、prefer_match、"
    "prefer_attr_window、linked_assignment、nearest_port、"
    "connection_required、avoid_backtracking、y_only_port_fallback"
)


def _install_aws_stubs():
    """与 test_mcp_tools 相同的离线 stub,使 lambda.mcp_tools 可导入。"""
    boto3 = types.ModuleType("boto3")
    boto3.client = lambda *args, **kwargs: MagicMock(name="aws_client")

    botocore = types.ModuleType("botocore")
    botocore_config = types.ModuleType("botocore.config")
    botocore_exceptions = types.ModuleType("botocore.exceptions")

    class Config:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class ClientError(Exception):
        def __init__(self, response=None, operation_name=None):
            super().__init__(str(response))
            self.response = response or {}
            self.operation_name = operation_name

    botocore_config.Config = Config
    botocore_exceptions.ClientError = ClientError
    botocore.config = botocore_config
    botocore.exceptions = botocore_exceptions

    sys.modules.setdefault("boto3", boto3)
    sys.modules.setdefault("botocore", botocore)
    sys.modules.setdefault("botocore.config", botocore_config)
    sys.modules.setdefault("botocore.exceptions", botocore_exceptions)


_install_aws_stubs()
os.environ.setdefault("BUCKET", "test-bucket")
mcp_tools = importlib.import_module("lambda.mcp_tools")


# ── 素材齐全性 ────────────────────────────────────────────────────────────────


def test_all_sixteen_specs_have_prompt_material():
    """16 个 spec 全部带 order/example,且 order 恰好是 1..16 的排列。"""
    assert len(SPEC_REGISTRY) == 16
    orders = []
    for name, spec in SPEC_REGISTRY.items():
        material = spec.prompt_material
        assert material.get("example"), f"{name} 缺少 prompt_material.example"
        orders.append(material.get("order"))
    assert sorted(orders) == list(range(1, 17))


# ── 逐字节一致性(行为不变标准) ────────────────────────────────────────────────


def test_canonical_contract_byte_identical_to_old_literal():
    assert build_canonical_contract() == _OLD_CANONICAL_CONTRACT


def test_contract_contains_every_old_type_line():
    """16 类各自的旧契约行逐条存在于生成文本中。"""
    generated = build_canonical_contract()
    type_lines = [
        line for line in _OLD_CANONICAL_CONTRACT.split("\n")
        if line.startswith("- ")
    ]
    assert len(type_lines) == 16
    for line in type_lines:
        assert line in generated


def test_param_hints_byte_identical_to_old_literal():
    hints = build_param_hints()
    assert hints == _OLD_PARAM_HINTS
    assert list(hints) == list(_OLD_PARAM_HINTS)  # 键顺序也一致


def test_type_enumeration_byte_identical_to_old_literal():
    assert build_type_enumeration() == _OLD_TYPE_ENUMERATION


def test_mcp_tools_hints_come_from_registry():
    """mcp_tools 的纠错提示就是注册表生成结果(调用点已替换)。"""
    assert mcp_tools._CONSTRAINT_PARAM_HINTS == build_param_hints()


def test_setup_py_uses_registry_builders():
    """deploy/setup.py 不再硬编码契约行,改由注册表生成。"""
    source = (REPO_ROOT / "deploy" / "setup.py").read_text(encoding="utf-8")
    assert "build_canonical_contract" in source
    assert "build_type_enumeration" in source
    assert "- must_attend:" not in source


# ── 新类型注册即生效 ──────────────────────────────────────────────────────────


def test_virtual_type_auto_included(monkeypatch):
    """注册带素材的新类型后,契约/纠错提示/枚举自动包含它。"""
    spec = ConstraintSpec(
        name="virtual_type",
        validate=lambda ctype, p: p,
        compile_handler="_handle_virtual_type",
        prompt_material={
            "order": 17,
            "example": '{"foo":1}',
            "contract_note": "示例备注",
        },
    )
    monkeypatch.setitem(SPEC_REGISTRY, "virtual_type", spec)

    contract = build_canonical_contract()
    assert '- virtual_type: {"foo":1}；示例备注' in contract
    # 新类型排在既有 16 类之后,不扰乱既有片段。
    assert build_canonical_contract().startswith(_OLD_CANONICAL_CONTRACT[:100])

    hints = build_param_hints()
    assert hints["virtual_type"] == '{"foo":1}'

    enumeration = build_type_enumeration()
    assert enumeration == _OLD_TYPE_ENUMERATION + "、virtual_type"
