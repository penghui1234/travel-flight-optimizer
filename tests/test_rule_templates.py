# -*- coding: utf-8 -*-
"""rule_templates 模板渲染引擎测试(v3 阶段 1a)。

覆盖:
- 7 种模板注册齐全,target_type 全部命中注册表(防幻觉白名单);
- 每个模板的渲染正确性(显式槽位 + 默认值补全);
- 第一道门(槽位校验):未知槽位/错误类型/越出取值域/必填缺值;
- 第二道门(normalize 终裁):槽位合法但组合出终裁拒绝的参数照样抛错;
- 模板失效防护:未注册 template_id 与版本不符均拒绝渲染,不降级;
- render_constraint 组装完整 ConstraintIR 字典并过终裁。
"""

import pytest

from pipeline.constraint_schema import CONSTRAINT_TYPES, ConstraintParamError, normalize_constraint_params
from pipeline.rule_templates import (
    RULE_TEMPLATES,
    SlotValidationError,
    TemplateNotFoundError,
    TemplateVersionError,
    get_template,
    render_constraint,
)

EXPECTED_TEMPLATE_IDS = {
    "threshold", "time_window", "group_consistency", "filter_exclusion",
    "quota", "eligibility_mapping", "linked_follower",
}

# 每个模板一组最小合法槽位及其渲染结果(过终裁后的关键字段)。
_RENDER_CASES = [
    ("threshold", {"max_ratio": 0.85}, "capacity_ratio",
     {"max_ratio": 0.85, "target": "flight", "by_cabin": True}),
    ("time_window",
     {"direction": "去程", "window_start": "12:00", "window_end": "18:00"},
     "prefer_attr_window",
     {"direction": "去程", "field": "抵达", "window": ["12:00", "18:00"], "weight": 80}),
    ("group_consistency",
     {"mode": "same_group_same_field", "group_by": "属地城市"},
     "same_group_same_field",
     {"group_by": "属地城市", "target_field": "flight_pair.口岸"}),
    ("group_consistency",
     {"mode": "same_group_same_assignment"},
     "same_group_same_assignment",
     {"group_by": "户籍号", "target": "flight_pair"}),
    ("group_consistency",
     {"mode": "prefer_match", "prefer": "口岸城市=属地城市", "weight": 150},
     "prefer_match",
     {"prefer": "口岸城市=属地城市", "group_by": "属地城市", "weight": 150}),
    ("filter_exclusion",
     {"exception_cities": ["北京"]},
     "forbidden_for_subset",
     {"resource_filter": {"是否廉航": True},
      "exception": {"属地城市_in": ["北京"]},
      "only_if_alternative": True, "weight": 200}),
    ("quota", {"mode": "capacity"}, "capacity",
     {"target": "flight", "by_cabin": True}),
    ("quota", {"mode": "pool_capacity_with_tolerance", "tolerance": 5},
     "pool_capacity_with_tolerance",
     {"pool_by": ["口岸", "批次"], "tolerance": 5}),
    ("eligibility_mapping", {"mode": "cabin_eligibility"}, "cabin_eligibility",
     {"person_field": "可乘坐舱位",
      "mapping": {"头等舱": ["F", "C", "Y"], "商务舱": ["C", "Y"], "经济舱": ["Y"]}}),
    ("eligibility_mapping",
     {"mode": "cabin_min", "levels": ["VIP1", "VIP2"], "min_cabin": "C"},
     "cabin_min",
     {"if": {"职级": ["VIP1", "VIP2"]}, "min_cabin": "C"}),
    ("linked_follower", {}, "linked_assignment",
     {"follower": {"身份": "员工"}, "leader": {"身份": "ABO"},
      "link_field": "属地城市", "fallback_field": "城市群"}),
]


def _render(template_id, slot_values, **overrides):
    kwargs = {
        "rule_id": "R-test",
        "kind": "hard",
        "description": "测试规则",
        "source": "页面新建",
    }
    kwargs.update(overrides)
    return render_constraint(template_id, slot_values, **kwargs)


def test_seven_templates_registered():
    """模板注册表恰好包含 7 种定稿形状。"""
    assert set(RULE_TEMPLATES) == EXPECTED_TEMPLATE_IDS


def test_target_types_hit_registry():
    """防幻觉白名单:每个模板的 target_type 必须命中注册表 16 类。"""
    for template in RULE_TEMPLATES.values():
        assert template.target_types
        for ctype in template.target_types:
            assert ctype in CONSTRAINT_TYPES


@pytest.mark.parametrize(
    "template_id,slots,ctype,expected_params", _RENDER_CASES,
    ids=[f"{case[0]}#{i}" for i, case in enumerate(_RENDER_CASES)],
)
def test_render_correctness(template_id, slots, ctype, expected_params):
    """渲染产物过终裁后类型与关键参数符合预期(默认值被终裁补全)。"""
    result = _render(template_id, slots)
    assert result["type"] == ctype
    for key, value in expected_params.items():
        assert result["params"][key] == value
    # 与手写等价 constraint 逐字节一致(设计 v3 阶段 1 验证方式①)。
    assert result["params"] == normalize_constraint_params(ctype, result["params"])


def test_render_ir_shape_matches_frozen_snapshot():
    """render_constraint 产物形状与任务冻结快照(§4.2③)一致。"""
    result = _render("threshold", {"max_ratio": 0.85}, kind="soft", weight=90)
    assert result == {
        "rule_id": "R-test",
        "source": "页面新建",
        "type": "capacity_ratio",
        "kind": "soft",
        "weight": 90,
        "params": {"target": "flight", "by_cabin": True, "max_ratio": 0.85},
        "description": "测试规则",
    }


# ── 第一道门:槽位校验拒绝 ────────────────────────────────────────────────────
_SLOT_REJECT_CASES = [
    ("threshold", {}, "必填槽位缺值"),                       # max_ratio 必填
    ("threshold", {"max_ratio": "85%"}, "必须是数字"),
    ("threshold", {"max_ratio": 1.5}, "不能大于 1"),
    ("threshold", {"max_ratio": 0.85, "bogus": 1}, "不包含槽位"),
    ("time_window",
     {"direction": "去程", "window_start": "25:00", "window_end": "18:00"},
     "HH:MM"),
    ("time_window",
     {"direction": "单程", "window_start": "12:00", "window_end": "18:00"},
     "取值必须是"),
    ("quota", {"mode": "capacity", "tolerance": -1}, "不能小于 0"),
    ("filter_exclusion", {"exception_cities": "北京"}, "字符串数组"),
    ("eligibility_mapping", {"mode": "cabin_min", "min_cabin": "Z"}, "取值必须是"),
    ("linked_follower", {"follower_value": 123}, "非空字符串"),
]


@pytest.mark.parametrize(
    "template_id,slots,fragment", _SLOT_REJECT_CASES,
    ids=[f"{case[0]}#{i}" for i, case in enumerate(_SLOT_REJECT_CASES)],
)
def test_slot_gate_rejects(template_id, slots, fragment):
    """第一道门:槽位类型/取值域/必填/未知键不满足即拒绝。"""
    with pytest.raises(SlotValidationError, match=fragment):
        _render(template_id, slots)


# ── 第二道门:终裁拒绝(槽位合法但编译器不支持的组合) ─────────────────────────
_FINAL_REJECT_CASES = [
    # 编译器只支持 属地城市/城市群 分组,「部门」在槽位层合法、终裁层拒绝。
    ("group_consistency",
     {"mode": "same_group_same_field", "group_by": "部门"},
     "只能是 属地城市 或 城市群"),
    # 编译器只支持 是否廉航=true 的排除条件。
    ("filter_exclusion", {"resource_field": "是否红眼"}, "只支持 是否廉航"),
    # 编译器只支持 员工 跟随 ABO。
    ("linked_follower", {"leader_value": "家属"}, "只支持 员工 跟随 ABO"),
    # 资格映射舱位只能是 F/C/Y。
    ("eligibility_mapping",
     {"mode": "cabin_eligibility", "mapping": {"头等舱": ["F", "Z"]}},
     "舱位只能是 F、C、Y"),
    # 配额容差档的 pool_by 当前编译器只支持 [口岸, 批次](渲染固定值,终裁仍过);
    # 阈值型 target 槽位取值域受限,构造非法 target 只能绕槽位直打终裁:
    # 这里用 prefer_match 的非法 prefer 文案验证终裁措辞拒绝。
    ("group_consistency",
     {"mode": "prefer_match", "prefer": "同属地城市尽量同航班", "group_by": "城市群"},
     "只支持 属地城市"),
]


@pytest.mark.parametrize(
    "template_id,slots,fragment", _FINAL_REJECT_CASES,
    ids=[f"{case[0]}#{i}" for i, case in enumerate(_FINAL_REJECT_CASES)],
)
def test_final_gate_rejects(template_id, slots, fragment):
    """第二道门:渲染产物过 normalize 终裁,非法值照样 ConstraintParamError。"""
    with pytest.raises(ConstraintParamError, match=fragment):
        _render(template_id, slots)


def test_template_not_found_rejected():
    """模板失效防护:未注册 template_id 拒绝渲染,不静默丢弃或降级。"""
    with pytest.raises(TemplateNotFoundError, match="模板已失效"):
        get_template("ghost_template")
    with pytest.raises(TemplateNotFoundError):
        _render("ghost_template", {})


def test_template_version_mismatch_rejected():
    """模板失效防护:规则记录的版本与代码内定义不符时拒绝渲染。"""
    with pytest.raises(TemplateVersionError, match="版本不符"):
        get_template("threshold", version=999)
    with pytest.raises(TemplateVersionError):
        _render("threshold", {"max_ratio": 0.85}, template_version=999)


def test_version_match_accepted():
    """版本一致时正常渲染(版本号随规则实例记录,供失效防护)。"""
    result = _render("threshold", {"max_ratio": 0.85}, template_version=1)
    assert result["type"] == "capacity_ratio"


def test_kind_validation():
    """kind 只接受 hard/soft,走与终裁一致的 ConstraintParamError。"""
    with pytest.raises(ConstraintParamError, match="hard 或 soft"):
        _render("threshold", {"max_ratio": 0.85}, kind="medium")
