# -*- coding: utf-8 -*-
"""constraints.py 的 ConstraintIR 与 load/save 测试。

覆盖:枚举归一化、params 归一化回写、soft 权重缺省回填、
旧 schema 拒绝、enabled=False 跳过、空启用集拒绝、保存/加载往返一致。
"""

import json

import pytest

from pipeline.constraints import (
    ConstraintIR,
    ConstraintKind,
    ConstraintType,
    load_constraints,
    save_constraints,
)


def test_ir_normalizes_string_kind_and_type():
    """字符串 kind/type 在 __post_init__ 中转为枚举。"""
    c = ConstraintIR(id="R1", kind="hard", type="capacity", params={},
                     description="必须不超机位", source="测试")
    assert c.kind is ConstraintKind.HARD
    assert c.type is ConstraintType.CAPACITY


def test_ir_params_normalized_on_init():
    """params 经过 schema 归一化,默认值被显式写回。"""
    c = ConstraintIR(id="R1", kind="hard", type="capacity_ratio", params={},
                     description="必须不超机位", source="测试")
    assert c.params["max_ratio"] == 0.8
    assert c.params["by_cabin"] is True


def test_ir_invalid_params_rejected_on_init():
    """非法 params 在构造期即被拒绝(与编译期共用一个 schema)。"""
    with pytest.raises(ValueError, match="不能大于 1"):
        ConstraintIR(id="R1", kind="hard", type="capacity_ratio",
                     params={"max_ratio": 1.5}, description="必须不超机位", source="测试")


def test_ir_soft_weight_filled_from_params():
    """soft 约束未显式给 weight 时,从 params.weight 回填。"""
    c = ConstraintIR(id="R5", kind="soft", type="prefer_attr_window",
                     params={"weight": 80}, description="尽量在时间窗内", source="测试")
    assert c.weight == 80


def test_ir_soft_weight_defaults_to_100():
    """params 无 weight 的 soft 约束,weight 缺省为 100。"""
    c = ConstraintIR(id="R1", kind="soft", type="connection_required",
                     params={}, description="尽量有国内联程", source="测试")
    assert c.weight == 100


def test_ir_hard_weight_stays_zero():
    """hard 约束不回填 weight(权重只对 soft 有意义)。"""
    c = ConstraintIR(id="R1", kind="hard", type="capacity", params={},
                     description="必须不超机位", source="测试")
    assert c.weight == 0


def _write(tmp_path, payload):
    path = tmp_path / "constraints.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _valid_item(**overrides):
    item = {"id": "R1", "kind": "hard", "type": "capacity", "params": {},
            "description": "必须不超机位", "source": "测试"}
    item.update(overrides)
    return item


def test_load_rejects_old_schema_keys(tmp_path):
    """旧 schema 字段(requirement/notes/category)必须报旧 schema 错误。"""
    item = _valid_item()
    item["requirement"] = "旧字段"
    with pytest.raises(ValueError, match="旧 schema"):
        load_constraints(_write(tmp_path, {"constraints": [item]}))


def test_load_skips_disabled_items(tmp_path):
    """enabled=False 的约束被跳过,不参与编译。"""
    items = [_valid_item(id="R1", enabled=False), _valid_item(id="R2")]
    loaded = load_constraints(_write(tmp_path, {"constraints": items}))
    assert [c.id for c in loaded] == ["R2"]


def test_load_rejects_when_all_disabled(tmp_path):
    """全部禁用等同于没有启用约束,必须拒绝。"""
    with pytest.raises(ValueError, match="没有启用的标准结构化约束"):
        load_constraints(_write(tmp_path, {"constraints": [_valid_item(enabled=False)]}))


def test_load_rejects_empty_constraints(tmp_path):
    with pytest.raises(ValueError, match="非空数组"):
        load_constraints(_write(tmp_path, {"constraints": []}))


def test_load_rejects_missing_field(tmp_path):
    item = _valid_item()
    del item["description"]
    with pytest.raises(ValueError, match="缺少字段"):
        load_constraints(_write(tmp_path, {"constraints": [item]}))


def test_load_rejects_blank_description(tmp_path):
    with pytest.raises(ValueError, match="description 不能为空"):
        load_constraints(_write(tmp_path, {"constraints": [_valid_item(description="  ")]}))


def test_save_load_roundtrip(tmp_path):
    """保存后再加载,关键字段逐一一致(params 已归一化)。"""
    original = [
        ConstraintIR(id="R1", kind="hard", type="capacity", params={},
                     description="必须不超机位", source="规则表"),
        ConstraintIR(id="R5", kind="soft", type="prefer_attr_window",
                     params={"window": ["00:00", "18:00"], "weight": 80},
                     description="尽量在 18:00 前抵达", source="规则表"),
    ]
    path = tmp_path / "constraints.json"
    save_constraints(original, path)
    loaded = load_constraints(path)
    assert [(c.id, c.kind, c.type, c.params, c.weight) for c in loaded] == [
        (c.id, c.kind, c.type, c.params, c.weight) for c in original
    ]
