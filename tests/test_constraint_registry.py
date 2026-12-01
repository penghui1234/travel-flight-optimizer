# -*- coding: utf-8 -*-
"""ConstraintSpec 注册表测试(阶段 2)。

覆盖:16 类齐全性、spec 完整性(四件套)、compiler.HANDLERS 与注册表等价、
normalize 新旧路径行为一致(抽查)、未注册类型的报错不变。
290 个既有测试零修改全绿是行为不变的硬标准;本模块只钉注册表自身。
"""

import pytest

import pipeline.compiler as compiler
from pipeline.compiler import HANDLERS
from pipeline.constraint_schema import (
    CONSTRAINT_TYPES,
    ConstraintParamError,
    normalize_constraint_params,
)
from pipeline.constraints import ConstraintType
from pipeline.specs import SPEC_REGISTRY, ConstraintSpec, get_spec

EXPECTED_TYPES = {
    "must_attend",
    "same_group_same_assignment",
    "same_group_same_field",
    "cabin_eligibility",
    "cabin_min",
    "capacity",
    "capacity_ratio",
    "pool_capacity_with_tolerance",
    "forbidden_for_subset",
    "prefer_match",
    "prefer_attr_window",
    "linked_assignment",
    "nearest_port",
    "connection_required",
    "avoid_backtracking",
    "y_only_port_fallback",
}


def test_registry_has_all_sixteen_types():
    """注册表、CONSTRAINT_TYPES、ConstraintType 三处类型集合一致且为 16 类。"""
    assert len(SPEC_REGISTRY) == 16
    assert set(SPEC_REGISTRY) == EXPECTED_TYPES
    assert set(CONSTRAINT_TYPES) == EXPECTED_TYPES
    assert {member.value for member in ConstraintType} == EXPECTED_TYPES
    assert {member.name for member in ConstraintType} == {
        name.upper() for name in EXPECTED_TYPES
    }


def test_specs_are_complete():
    """每个 spec 四件套齐全:名实相符、validate 可调、compile_handler 存在、占位字段在位。"""
    for name, spec in SPEC_REGISTRY.items():
        assert isinstance(spec, ConstraintSpec)
        assert spec.name == name
        assert callable(spec.validate)
        assert spec.compile_handler.startswith("_handle_")
        handler = getattr(compiler, spec.compile_handler, None)
        assert callable(handler), f"{name}: compiler 缺少 {spec.compile_handler}"
        assert isinstance(spec.template_meta, dict)  # 占位:模板外壳,阶段 3 填
        assert isinstance(spec.prompt_material, dict)  # 占位:提示词素材,阶段 3 填
        assert get_spec(name) is spec


def test_handlers_dispatch_matches_registry():
    """compiler.HANDLERS 与注册表一一对应,且绑定到 spec 声明的同一函数。"""
    assert set(HANDLERS) == {ConstraintType(name) for name in SPEC_REGISTRY}
    for name, spec in SPEC_REGISTRY.items():
        assert HANDLERS[ConstraintType(name)] is getattr(compiler, spec.compile_handler)


def test_normalize_dispatches_to_spec_validate():
    """normalize 的结果与直接调用 spec.validate 逐字节一致(等价性抽查)。"""
    samples = {
        "capacity_ratio": {"max_ratio": 0.85},
        "must_attend": {},
        "forbidden_for_subset": {"weight": 300, "exception": {"属地城市_in": ["上海"]}},
        "prefer_attr_window": {"direction": "回程", "window": ["08:00", "20:30"]},
        "cabin_min": {"if": {"职级": ["VIP1"]}, "min_cabin": "F"},
        "nearest_port": {"metric": "耗时", "weight": 5},
    }
    for ctype, params in samples.items():
        expected = SPEC_REGISTRY[ctype].validate(ctype, dict(params))
        assert normalize_constraint_params(ctype, params) == expected
        assert normalize_constraint_params(ConstraintType(ctype), params) == expected


def test_unknown_type_error_unchanged():
    """未注册 type 的报错消息与改造前一致。"""
    with pytest.raises(ConstraintParamError, match=r"^未知约束 type: not_a_type$"):
        normalize_constraint_params("not_a_type", {})
    assert get_spec("not_a_type") is None


def test_non_dict_params_error_unchanged():
    """params 非对象的报错消息与改造前一致。"""
    with pytest.raises(ConstraintParamError, match=r"^capacity\.params 必须是对象$"):
        normalize_constraint_params("capacity", ["not", "a", "dict"])
