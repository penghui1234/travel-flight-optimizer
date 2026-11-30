# -*- coding: utf-8 -*-
"""constraint_schema 参数校验测试。

覆盖 16 类约束的:
- 归一化默认值(空 params 补全为显式契约);
- 边界与类型拒绝(未知字段/错误类型/越界取值);
- hard/soft kind 与 description 措辞一致性校验;
- normalize_constraint_document 的文档级校验(含 validation.coverage)。
"""

import re

import pytest

from pipeline.constraint_schema import (
    CONSTRAINT_TYPES,
    ConstraintParamError,
    normalize_constraint_document,
    normalize_constraint_params,
)

# ── 16 类约束的最小合法 params 及其归一化后的关键默认值 ──────────────────────
_VALID_DEFAULTS = [
    ("must_attend", {},
     {"filter": {"出席意向": "出席", "国际交通": "公司安排"}}),
    ("same_group_same_assignment", {},
     {"group_by": "户籍号", "target": "flight_pair"}),
    ("same_group_same_field", {},
     {"group_by": "属地城市", "target_field": "flight_pair.口岸"}),
    ("cabin_eligibility", {},
     {"person_field": "可乘坐舱位",
      "mapping": {"头等舱": ["F", "C", "Y"], "商务舱": ["C", "Y"], "经济舱": ["Y"]}}),
    ("cabin_min", {},
     {"if": {}, "min_cabin": "C"}),
    ("capacity", {},
     {"target": "flight", "by_cabin": True}),
    ("capacity_ratio", {},
     {"target": "flight", "by_cabin": True, "max_ratio": 0.8}),
    ("pool_capacity_with_tolerance", {},
     {"pool_by": ["口岸", "批次"], "tolerance": 10}),
    ("forbidden_for_subset", {},
     {"resource_filter": {"是否廉航": True}, "exception": {"属地城市_in": []},
      "nearby_by_port": {}, "only_if_alternative": True, "weight": 200}),
    ("prefer_match", {"prefer": "口岸城市=属地城市"},
     {"group_by": "属地城市", "weight": 100}),
    ("prefer_match", {"prefer": "同属地城市尽量同航班"},
     {"group_by": "属地城市", "weight": 100}),
    ("prefer_attr_window", {},
     {"direction": "去程", "field": "抵达", "window": ["00:00", "23:59"], "weight": 80}),
    ("linked_assignment", {},
     {"follower": {"身份": "员工"}, "leader": {"身份": "ABO"},
      "link_field": "属地城市", "fallback_field": "城市群"}),
    ("nearest_port", {},
     {"metric": "价格", "weight": 1}),
    ("connection_required", {},
     {"missing_is_hard": True}),
    ("avoid_backtracking", {},
     {"weight": 100}),
    ("y_only_port_fallback", {},
     {"group_by": "属地城市"}),
]


def test_all_sixteen_types_covered():
    """参数化样例必须覆盖全部 16 类约束,防止漏测新增类型。"""
    assert len(CONSTRAINT_TYPES) == 16
    assert {item[0] for item in _VALID_DEFAULTS} == set(CONSTRAINT_TYPES)


@pytest.mark.parametrize("ctype,params,expected", _VALID_DEFAULTS,
                         ids=[f"{item[0]}#{i}" for i, item in enumerate(_VALID_DEFAULTS)])
def test_defaults_filled(ctype, params, expected):
    """空/最小 params 被归一化为显式默认值契约。"""
    result = normalize_constraint_params(ctype, params)
    for key, value in expected.items():
        assert result[key] == value


# ── 边界与类型拒绝:(ctype, params, 报错片段) ─────────────────────────────────
_INVALID_PARAMS = [
    ("capacity", {"targe": "flight"}, "未定义字段"),                      # 打字错误字段不被静默忽略
    ("must_attend", {"filter": {"出席意向": ["出席"]}}, "值必须是字符串、数字或布尔值"),
    ("same_group_same_assignment", {"group_by": "城市群"}, "只支持 户籍号 + flight_pair"),
    ("same_group_same_assignment", {"target": "flight"}, "只支持 户籍号 + flight_pair"),
    ("same_group_same_field", {"group_by": "户籍号"}, "只能是 属地城市 或 城市群"),
    ("same_group_same_field", {"target_field": "flight_pair.航班"}, "只支持 flight_pair.口岸"),
    ("cabin_eligibility", {"person_field": "职级"}, "只支持 可乘坐舱位"),
    ("cabin_eligibility", {"mapping": {"头等舱": ["F", "D"]}}, "舱位只能是 F、C、Y"),
    ("cabin_eligibility", {"mapping": {"头等舱": "F"}}, "必须是非空字符串数组"),
    ("cabin_min", {"min_cabin": "D"}, "只能是 F、C、Y"),
    ("cabin_min", {"if": {"职级": "VIP1"}}, "必须是非空字符串数组"),
    ("capacity", {"target": "flight_pair"}, "只支持 flight"),
    ("capacity", {"by_cabin": "yes"}, "必须是布尔值"),
    ("capacity_ratio", {"max_ratio": 1.5}, "不能大于 1"),
    ("capacity_ratio", {"max_ratio": -0.1}, "不能小于 0"),
    ("capacity_ratio", {"max_ratio": "0.8"}, "必须是数字"),
    ("capacity_ratio", {"max_ratio": True}, "必须是数字"),                # 布尔不是数字
    ("pool_capacity_with_tolerance", {"pool_by": ["口岸"]}, "只支持 [口岸, 批次]"),
    ("pool_capacity_with_tolerance", {"tolerance": -1}, "不能小于 0"),
    ("forbidden_for_subset", {"resource_filter": {"是否廉航": False}}, "只支持 是否廉航=true"),
    ("forbidden_for_subset", {"weight": 1.5}, "必须是整数"),
    ("forbidden_for_subset", {"weight": -1}, "不能小于 0"),
    ("forbidden_for_subset", {"exception": {"属地城市_in": "北京"}}, "必须是字符串数组"),
    ("forbidden_for_subset", {"nearby_by_port": {"深圳": "惠州"}}, "必须是字符串数组"),
    ("forbidden_for_subset", {"only_if_alternative": 1}, "必须是布尔值"),
    ("prefer_match", {"prefer": "随便安排"}, "两种偏好之一"),
    ("prefer_match", {"prefer": "口岸城市=属地城市", "group_by": "城市群"}, "只支持 属地城市"),
    ("prefer_attr_window", {"direction": "单程"}, "只能是 去程 或 回程"),
    ("prefer_attr_window", {"window": ["08:00"]}, "二元素数组"),
    ("prefer_attr_window", {"window": ["25:00", "26:00"]}, "HH:MM"),
    ("prefer_attr_window", {"weight": -1}, "不能小于 0"),
    ("linked_assignment", {"follower": {"身份": "嘉宾"}}, "只支持 员工 跟随 ABO"),
    ("linked_assignment", {"link_field": "城市群"}, "只支持 属地城市 + 城市群"),
    ("nearest_port", {"metric": "距离"}, "只能是 价格、耗时 或 综合"),
    ("connection_required", {"missing_is_hard": 1}, "必须是布尔值"),
    ("avoid_backtracking", {"weight": "高"}, "必须是整数"),
    ("y_only_port_fallback", {"group_by": "户籍号"}, "只能是 属地城市 或 城市群"),
]


@pytest.mark.parametrize("ctype,params,fragment", _INVALID_PARAMS,
                         ids=[f"{item[0]}#{i}" for i, item in enumerate(_INVALID_PARAMS)])
def test_invalid_params_rejected(ctype, params, fragment):
    """非法 params 必须以 ConstraintParamError 拒绝,报错信息含关键片段。"""
    with pytest.raises(ConstraintParamError, match=re.escape(fragment)):
        normalize_constraint_params(ctype, params)


def test_unknown_type_rejected():
    with pytest.raises(ConstraintParamError, match="未知约束 type"):
        normalize_constraint_params("not_a_type", {})


def test_params_must_be_object():
    with pytest.raises(ConstraintParamError, match="必须是对象"):
        normalize_constraint_params("capacity", ["not", "a", "dict"])


def test_meta_keys_allowed_and_preserved():
    """confidence 等元信息字段允许存在且原样保留。"""
    result = normalize_constraint_params(
        "capacity", {"confidence": 0.9, "tolerance_sign": "≤", "validation_note": "人工核对"})
    assert result["confidence"] == 0.9
    assert result["tolerance_sign"] == "≤"
    assert result["validation_note"] == "人工核对"


# ── kind 与 description 措辞一致性 ───────────────────────────────────────────


def _doc(kind, description, ctype="capacity", params=None):
    """构造单条约束的文档,用于触发文档级措辞校验。"""
    return {
        "constraints": [{
            "id": "R-T", "kind": kind, "type": ctype,
            "params": params if params is not None else {},
            "description": description, "source": "测试",
        }]
    }


def test_hard_kind_with_soft_wording_rejected():
    with pytest.raises(ConstraintParamError, match="应使用 soft"):
        normalize_constraint_document(_doc("hard", "尽量安排同一航班"))


def test_soft_kind_with_hard_wording_rejected():
    with pytest.raises(ConstraintParamError, match="应使用 hard"):
        normalize_constraint_document(_doc("soft", "必须安排同一航班"))


def test_hard_kind_with_mixed_wording_accepted():
    """主句同时含硬措辞与软措辞时,hard 合法。"""
    result = normalize_constraint_document(_doc("hard", "必须同航班,尽量避免拆散"))
    assert result["constraints"][0]["kind"] == "hard"


def test_soft_kind_with_conditional_hard_clause_accepted():
    """主句为软措辞、"如必须…"在分句中时,按主句判定为 soft。"""
    result = normalize_constraint_document(_doc("soft", "尽量同航班;如必须拆分需审批"))
    assert result["constraints"][0]["kind"] == "soft"


def test_hard_kind_with_conditional_soft_clause_accepted():
    """主句为硬措辞、"尽量…"在分句中时,按主句判定为 hard。"""
    result = normalize_constraint_document(_doc("hard", "必须同航班;尽量避免拆分"))
    assert result["constraints"][0]["kind"] == "hard"


# ── 文档级结构校验 ───────────────────────────────────────────────────────────


def test_document_requires_nonempty_constraints():
    with pytest.raises(ConstraintParamError, match="非空数组"):
        normalize_constraint_document({"constraints": []})


def test_document_must_be_object():
    with pytest.raises(ConstraintParamError, match="必须是对象"):
        normalize_constraint_document(["not", "a", "dict"])


def test_document_missing_required_field():
    doc = _doc("hard", "必须同航班")
    del doc["constraints"][0]["source"]
    with pytest.raises(ConstraintParamError, match="缺少字段: source"):
        normalize_constraint_document(doc)


def test_document_invalid_kind():
    with pytest.raises(ConstraintParamError, match="必须是 hard 或 soft"):
        normalize_constraint_document(_doc("medium", "必须同航班"))


def test_document_param_error_carries_index():
    """单条约束的参数错误必须带上 constraints[index] 定位。"""
    doc = _doc("hard", "必须同航班", params={"targe": "flight"})
    with pytest.raises(ConstraintParamError, match=r"constraints\[0\]"):
        normalize_constraint_document(doc)


def test_document_version_defaults_to_one():
    result = normalize_constraint_document(_doc("hard", "必须同航班"))
    assert result["version"] == 1


# ── validation.coverage 校验(validated=True) ─────────────────────────────────


def _validated_doc(**validation_overrides):
    doc = _doc("hard", "必须同航班")
    validation = {
        "status": "accepted",
        "issues": [],
        "coverage": [
            {"source_ref": "规则表第1行", "status": "covered",
             "constraint_ids": ["R-T"], "note": "已覆盖"}
        ],
    }
    validation.update(validation_overrides)
    doc["validation"] = validation
    return doc


def test_validated_document_accepted():
    result = normalize_constraint_document(_validated_doc(), validated=True)
    assert result["validation"]["status"] == "accepted"


def test_validated_requires_validation_object():
    with pytest.raises(ConstraintParamError, match="validation 必须是对象"):
        normalize_constraint_document(_doc("hard", "必须同航班"), validated=True)


def test_validated_status_must_be_known():
    with pytest.raises(ConstraintParamError, match="validation.status 无效"):
        normalize_constraint_document(_validated_doc(status="ok"), validated=True)


def test_validated_issues_must_be_string_list():
    with pytest.raises(ConstraintParamError, match="validation.issues 必须是字符串数组"):
        normalize_constraint_document(_validated_doc(issues=[1]), validated=True)


def test_coverage_must_be_nonempty_list():
    with pytest.raises(ConstraintParamError, match="非空数组"):
        normalize_constraint_document(_validated_doc(coverage=[]), validated=True)


def test_coverage_rejects_unknown_constraint_id():
    coverage = [{"source_ref": "规则表第1行", "status": "needs_review",
                 "constraint_ids": ["R-X"], "note": "待核对"}]
    with pytest.raises(ConstraintParamError, match="不存在的规则: R-X"):
        normalize_constraint_document(_validated_doc(coverage=coverage), validated=True)


def test_coverage_covered_requires_constraint_ids():
    coverage = [{"source_ref": "规则表第1行", "status": "covered",
                 "constraint_ids": [], "note": "已覆盖"}]
    with pytest.raises(ConstraintParamError, match="constraint_ids 不能为空"):
        normalize_constraint_document(_validated_doc(coverage=coverage), validated=True)


def test_coverage_rejects_unknown_status():
    coverage = [{"source_ref": "规则表第1行", "status": "partial",
                 "constraint_ids": ["R-T"], "note": "部分覆盖"}]
    with pytest.raises(ConstraintParamError, match="covered、needs_review 或 not_applicable"):
        normalize_constraint_document(_validated_doc(coverage=coverage), validated=True)
