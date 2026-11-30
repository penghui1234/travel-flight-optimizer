# -*- coding: utf-8 -*-
"""rule_store 规则实例/档案存储层测试(v3 阶段 1a)。

覆盖:
- 规则表 CRUD:新建(默认值/留痕)、读取、编辑(部分字段+history diff)、
  删除、列表(status 过滤与创建时间排序)、输入校验拒绝;
- 档案表:新建/读取/列表/删除、override 设置与校验、重名拒绝;
- 决策 2 维护规则:新规则缺省「启用+规则库权重」进所有档案;
  删除规则同步从所有档案移除;档案不写回规则库;
- 任务冻结:未选档案返回空;仅 active 规则;档案启停与权重覆盖生效;
  渲染过终裁;模板失效/版本不符拒绝渲染;
- 冲突检测:同 type 同语义不同参数出对(如两条 capacity_ratio);
  参数一致不裁决;语义指纹不同不裁决;跨层逐对返回;
- JSON 文件持久化:重开存储目录数据仍在。
"""

import pytest

from pipeline.rule_store import (
    JsonFileRuleStore,
    ProfileNotFoundError,
    RuleNotFoundError,
    RuleStoreError,
    detect_conflicts,
)
from pipeline.rule_templates import TemplateNotFoundError, TemplateVersionError


@pytest.fixture
def store(tmp_path):
    return JsonFileRuleStore(tmp_path / "store")


def _make_rule(store, *, template_id="threshold", slot_values=None, kind="hard",
               weight=0, status="active", label="测试规则", **extra):
    data = {
        "template_id": template_id,
        "slot_values": slot_values if slot_values is not None else {"max_ratio": 0.8},
        "kind": kind,
        "weight": weight,
        "label": label,
        "status": status,
        "template_version": 1,
    }
    data.update(extra)
    return store.create_rule(data, created_by="tester")


# ── 规则表 CRUD ───────────────────────────────────────────────────────────────


def test_create_rule_defaults_and_history(store):
    record = _make_rule(store)
    assert record["rule_id"].startswith("R-")
    assert record["source"] == "页面新建"
    assert record["population"] == "全员"
    assert record["recheck"] is None
    assert record["created_by"] == "tester"
    assert record["created_at"] == record["updated_at"]
    assert len(record["history"]) == 1
    assert record["history"][0]["change"] == "创建规则"
    # 规则没有 enabled 开关(决策 3):启停语义在档案与任务快照。
    assert "enabled" not in record


@pytest.mark.parametrize("data,fragment", [
    ({"slot_values": {}, "kind": "hard", "label": "x"}, "缺少字段"),        # 缺 template_id
    ({"template_id": "threshold", "kind": "hard", "label": "x"}, "缺少字段"),  # 缺 slot_values
    ({"template_id": "threshold", "slot_values": {}, "kind": "mid", "label": "x"},
     "hard 或 soft"),
    ({"template_id": "threshold", "slot_values": {}, "kind": "hard", "label": "x",
      "bogus": 1}, "未定义字段"),
    ({"template_id": "threshold", "slot_values": {}, "kind": "hard", "label": "x",
      "weight": -1}, "非负整数"),
    ({"template_id": "threshold", "slot_values": {}, "kind": "hard", "label": "x",
      "source": "导入"}, "source 必须是"),
    ({"template_id": "threshold", "slot_values": {}, "kind": "hard", "label": "x",
      "status": "archived"}, "status 必须是"),
    ({"template_id": "threshold", "slot_values": [], "kind": "hard", "label": "x"},
     "必须是对象"),
])
def test_create_rule_validation(store, data, fragment):
    with pytest.raises(RuleStoreError, match=fragment):
        store.create_rule(data)


def test_get_and_missing_rule(store):
    record = _make_rule(store)
    assert store.get_rule(record["rule_id"])["label"] == "测试规则"
    with pytest.raises(RuleNotFoundError):
        store.get_rule("R-ghost")


def test_update_rule_partial_and_history(store):
    record = _make_rule(store)
    updated = store.update_rule(
        record["rule_id"], {"weight": 90, "desc": "新描述"}, user="editor"
    )
    assert updated["weight"] == 90
    assert updated["desc"] == "新描述"
    assert updated["label"] == "测试规则"  # 未改动字段保持
    assert updated["updated_at"] >= record["updated_at"]
    last = updated["history"][-1]
    assert last["user"] == "editor"
    assert "weight: 0 -> 90" in last["change"]
    with pytest.raises(RuleNotFoundError):
        store.update_rule("R-ghost", {"weight": 1})
    with pytest.raises(RuleStoreError, match="未定义字段"):
        store.update_rule(record["rule_id"], {"enabled": False})


def test_delete_rule(store):
    record = _make_rule(store)
    store.delete_rule(record["rule_id"], user="tester")
    with pytest.raises(RuleNotFoundError):
        store.get_rule(record["rule_id"])
    with pytest.raises(RuleNotFoundError):
        store.delete_rule(record["rule_id"])


def test_list_rules_filter_and_order(store):
    first = _make_rule(store, label="甲", status="active")
    second = _make_rule(store, label="乙", status="pending")
    assert [r["rule_id"] for r in store.list_rules()] == [
        first["rule_id"], second["rule_id"],
    ]
    assert [r["label"] for r in store.list_rules(status="pending")] == ["乙"]
    with pytest.raises(RuleStoreError):
        store.list_rules(status="archived")


# ── 档案表 ────────────────────────────────────────────────────────────────────


def test_profile_crud(store):
    profile = store.create_profile("旺季严格档", builtin=True)
    assert profile["overrides"] == {}
    assert profile["builtin"] is True
    assert store.get_profile("旺季严格档")["name"] == "旺季严格档"
    store.create_profile("淡季宽松档")
    assert [p["name"] for p in store.list_profiles()] == ["旺季严格档", "淡季宽松档"]
    with pytest.raises(RuleStoreError, match="已存在"):
        store.create_profile("旺季严格档")
    with pytest.raises(RuleStoreError):
        store.create_profile("  ")
    store.delete_profile("旺季严格档")
    with pytest.raises(ProfileNotFoundError):
        store.get_profile("旺季严格档")
    with pytest.raises(ProfileNotFoundError):
        store.delete_profile("旺季严格档")


def test_set_profile_override(store):
    record = _make_rule(store, kind="soft", weight=80)
    store.create_profile("标准档")
    profile = store.set_profile_override(
        "标准档", record["rule_id"], {"enabled": False, "weight": 50}
    )
    assert profile["overrides"][record["rule_id"]] == {"enabled": False, "weight": 50}
    # 部分更新:只改权重,启停保持
    profile = store.set_profile_override("标准档", record["rule_id"], {"weight": 60})
    assert profile["overrides"][record["rule_id"]] == {"enabled": False, "weight": 60}
    with pytest.raises(RuleStoreError, match="未定义字段"):
        store.set_profile_override("标准档", record["rule_id"], {"bogus": 1})
    with pytest.raises(RuleStoreError, match="布尔值"):
        store.set_profile_override("标准档", record["rule_id"], {"enabled": "no"})
    with pytest.raises(RuleNotFoundError):
        store.set_profile_override("标准档", "R-ghost", {"enabled": True})
    with pytest.raises(ProfileNotFoundError):
        store.set_profile_override("不存在档", record["rule_id"], {"enabled": True})
    # 档案不写回规则库:override 后规则库记录不变。
    assert store.get_rule(record["rule_id"])["weight"] == 80


def test_delete_rule_syncs_profiles(store):
    record = _make_rule(store)
    store.create_profile("标准档")
    store.set_profile_override("标准档", record["rule_id"], {"enabled": False})
    store.delete_rule(record["rule_id"])
    assert record["rule_id"] not in store.get_profile("标准档")["overrides"]


# ── 任务冻结 ───────────────────────────────────────────────────────────────────


def test_freeze_without_profile_is_empty(store):
    """未选档案(默认):任务仅含规则表提取规则,冻结集为空数组。"""
    _make_rule(store)
    assert store.freeze_ruleset() == []
    with pytest.raises(ProfileNotFoundError):
        store.freeze_ruleset("不存在档")


def test_freeze_active_rules_with_default_override(store):
    """新规则缺省以「启用 + 规则库权重」进入所有档案(读取缺省,不回写)。"""
    store.create_profile("标准档")
    active = _make_rule(store, label="生效规则")
    _make_rule(store, label="待审规则", status="pending")
    store.create_profile("后来档")  # 规则生效后新建的档案同样缺省包含
    for name in ("标准档", "后来档"):
        frozen = store.freeze_ruleset(name)
        assert [entry["rule_id"] for entry in frozen] == [active["rule_id"]]
        entry = frozen[0]
        assert entry["type"] == "capacity_ratio"
        assert entry["enabled"] is True
        assert entry["params"] == {"target": "flight", "by_cabin": True, "max_ratio": 0.8}
        # 档案并未回写缺省条目
        assert store.get_profile(name)["overrides"] == {}


def test_freeze_applies_overrides(store):
    enabled_rule = _make_rule(store, label="开")
    disabled_rule = _make_rule(store, label="关", kind="soft", weight=80)
    store.create_profile("标准档")
    store.set_profile_override("标准档", disabled_rule["rule_id"], {"enabled": False})
    store.set_profile_override("标准档", enabled_rule["rule_id"], {"weight": 99})
    frozen = store.freeze_ruleset("标准档")
    assert [entry["rule_id"] for entry in frozen] == [enabled_rule["rule_id"]]
    assert frozen[0]["weight"] == 99
    # 切换档案不影响已冻结产物:再改档案,重取才是新值
    store.set_profile_override("标准档", disabled_rule["rule_id"], {"enabled": True})
    assert len(store.freeze_ruleset("标准档")) == 2


def test_freeze_rejects_invalid_template(store):
    """模板失效防护:渲染时 template_id 未注册或版本不符即抛错,不静默丢弃。"""
    ghost = _make_rule(store, template_id="ghost_template", template_version=None)
    store.create_profile("标准档")
    with pytest.raises(TemplateNotFoundError):
        store.freeze_ruleset("标准档")
    store.delete_rule(ghost["rule_id"])
    _make_rule(store, template_id="threshold", template_version=999)
    with pytest.raises(TemplateVersionError):
        store.freeze_ruleset("标准档")


# ── 冲突检测(决策 5) ─────────────────────────────────────────────────────────


def _frozen_entry(rule_id, ctype, params, **extra):
    entry = {
        "rule_id": rule_id, "source": "页面新建", "type": ctype, "kind": "hard",
        "weight": 0, "params": params, "description": "档案规则", "enabled": True,
    }
    entry.update(extra)
    return entry


def _extracted_entry(rule_id, ctype, params, **extra):
    entry = {
        "id": rule_id, "source": "规则表提取", "type": ctype, "kind": "hard",
        "weight": 0, "params": params, "description": "提取规则",
    }
    entry.update(extra)
    return entry


def test_detect_conflicts_ratio_pair():
    """同 type 同语义(同 target/by_cabin)但 max_ratio 不同:检出冲突对。"""
    frozen = [_frozen_entry("R-1", "capacity_ratio", {"max_ratio": 0.8})]
    extracted = [_extracted_entry("C-1", "capacity_ratio", {"max_ratio": 0.75})]
    conflicts = detect_conflicts(frozen, extracted)
    assert len(conflicts) == 1
    pair = conflicts[0]
    assert pair["type"] == "capacity_ratio"
    assert pair["frozen"]["rule_id"] == "R-1"
    assert pair["frozen"]["layer"] == "frozen"
    assert pair["frozen"]["params"]["max_ratio"] == 0.8
    assert pair["extracted"]["rule_id"] == "C-1"
    assert pair["extracted"]["layer"] == "extracted"
    assert pair["extracted"]["params"]["max_ratio"] == 0.75


def test_detect_conflicts_same_params_no_conflict():
    """参数完全一致:语义重复,不构成需人工裁决的冲突。"""
    frozen = [_frozen_entry("R-1", "capacity_ratio", {"max_ratio": 0.8})]
    extracted = [_extracted_entry("C-1", "capacity_ratio",
                                  {"target": "flight", "by_cabin": True, "max_ratio": 0.8})]
    assert detect_conflicts(frozen, extracted) == []


def test_detect_conflicts_different_semantics_no_conflict():
    """语义指纹不同(去程抵达窗 vs 回程起飞窗)不裁决;类型不同也不裁决。"""
    frozen = [
        _frozen_entry("R-1", "prefer_attr_window",
                      {"direction": "去程", "field": "抵达",
                       "window": ["12:00", "18:00"], "weight": 80}),
    ]
    extracted = [
        _extracted_entry("C-1", "prefer_attr_window",
                         {"direction": "回程", "field": "起飞",
                          "window": ["10:00", "14:00"], "weight": 80}),
        _extracted_entry("C-2", "capacity_ratio", {"max_ratio": 0.75}),
    ]
    assert detect_conflicts(frozen, extracted) == []


def test_detect_conflicts_multiple_pairs_and_layers():
    """跨层逐对返回;同层内部(规则库治理职责)不裁决。"""
    frozen = [
        _frozen_entry("R-1", "capacity_ratio", {"max_ratio": 0.8}),
        _frozen_entry("R-2", "capacity_ratio", {"max_ratio": 0.9}),  # 同层不裁决
    ]
    extracted = [
        _extracted_entry("C-1", "capacity_ratio", {"max_ratio": 0.75}),
        _extracted_entry("C-2", "capacity_ratio", {"max_ratio": 0.85}),
    ]
    conflicts = detect_conflicts(frozen, extracted)
    assert {(c["frozen"]["rule_id"], c["extracted"]["rule_id"]) for c in conflicts} == {
        ("R-1", "C-1"), ("R-1", "C-2"), ("R-2", "C-1"), ("R-2", "C-2"),
    }


def test_detect_conflicts_normalized_comparison():
    """比较基于终裁归一化后的参数:缺省写法与显式写法视为同参数。"""
    frozen = [_frozen_entry("R-1", "cabin_min",
                            {"if": {"职级": ["VIP1"]}, "min_cabin": "C"})]
    extracted = [_extracted_entry("C-1", "cabin_min", {"if": {"职级": ["VIP1"]}})]
    assert detect_conflicts(frozen, extracted) == []  # min_cabin 缺省=C,归一后一致
    extracted_diff = [_extracted_entry("C-2", "cabin_min",
                                       {"if": {"职级": ["VIP1"]}, "min_cabin": "F"})]
    assert len(detect_conflicts(frozen, extracted_diff)) == 1


# ── 持久化 ────────────────────────────────────────────────────────────────────


def test_json_persistence(tmp_path):
    directory = tmp_path / "store"
    store = JsonFileRuleStore(directory)
    record = _make_rule(store)
    store.create_profile("标准档")
    store.set_profile_override("标准档", record["rule_id"], {"weight": 70})
    reopened = JsonFileRuleStore(directory)
    assert reopened.get_rule(record["rule_id"])["label"] == "测试规则"
    assert reopened.get_profile("标准档")["overrides"][record["rule_id"]] == {"weight": 70}
    assert (directory / "rules.json").exists()
    assert (directory / "profiles.json").exists()
