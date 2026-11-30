# -*- coding: utf-8 -*-
"""领域包(DomainPack)机制测试(v3 阶段 3)。

覆盖:
- pack 加载:自动发现注册、默认领域、按名取用、未知名与重复注册拒绝;
- 内核从 pack 读取:资源 schema 分派、单元分组键、活跃口径、舱位常量、
  模板槽位取值域全部来自 pack 而非内核硬编码;
- flight pack 完整性:资源 schema、字段字典、舱位体系、模板子集、
  默认行为约束集与注册表/模板表交叉一致;
- hotel 骨架可加载:接口字段齐全、未实现方法显式拒绝(NotImplementedError),
  证明「加领域 = 加一个 pack 文件」的机制成立。
"""

import json

import pytest

from pipeline import domain_pack
from pipeline.constraint_schema import CONSTRAINT_TYPES
from pipeline.domain_pack import (
    DEFAULT_DOMAIN,
    DomainPack,
    DomainPackNotFoundError,
    FieldInfo,
    get_pack,
    list_packs,
)
from pipeline.domains import get_active_pack
from pipeline.resources import (
    CABIN_NAMES,
    CABIN_ORDER,
    DEFAULT_CABIN_MAPPING,
    build_units,
    filter_active_persons,
    save_resources,
)
from pipeline.resource_schema import normalize_resources_document
from pipeline.rule_templates import RULE_TEMPLATES

from factories import demo_resources, make_person


# ── pack 加载 ────────────────────────────────────────────────────────────────


def test_default_pack_is_flight():
    """默认领域为 flight(一个部署实例一个默认领域)。"""
    assert DEFAULT_DOMAIN == "flight"
    assert get_pack().name == "flight"
    assert get_active_pack().name == "flight"


def test_packs_auto_discovered():
    """domains 包内 pack 全部自动注册:flight 与 hotel 骨架都在。"""
    assert set(list_packs()) == {"flight", "hotel"}


def test_get_pack_by_name():
    assert get_pack("flight").label_zh == "航班排班"
    assert get_pack("hotel").label_zh == "酒店排房"


def test_unknown_pack_rejected():
    with pytest.raises(DomainPackNotFoundError, match="未注册"):
        get_pack("railway")


def test_duplicate_pack_registration_rejected():
    """同名 pack 重复注册是定义错误,导入期即暴露。"""
    with pytest.raises(ValueError, match="重复注册"):
        domain_pack.register_pack(get_pack("flight"))


# ── 内核从 pack 读取 ─────────────────────────────────────────────────────────


def test_resource_schema_delegates_to_pack(tmp_path):
    """资源 schema:归一化产物的资源键集 = pack.resource_keys,逐字段校验走 pack。"""
    path = tmp_path / "resources.json"
    save_resources(demo_resources(), path)
    data = json.loads(path.read_text(encoding="utf-8"))
    normalized = normalize_resources_document(data)
    pack = get_pack()
    assert tuple(normalized["resources"]) == pack.resource_keys
    assert normalized["resources"]["person"][0]["attrs"]["户籍号"] == "HJ-001"


def test_cabin_constants_bound_from_pack():
    """舱位常量(等级/次序/默认映射)从 pack 绑定,内核不再硬编码。"""
    pack = get_pack()
    assert CABIN_NAMES == list(pack.cabin_names) == ["F", "C", "Y"]
    assert CABIN_ORDER == pack.cabin_order
    assert DEFAULT_CABIN_MAPPING == pack.cabin_mapping
    assert DEFAULT_CABIN_MAPPING["商务舱"] == ["C", "Y"]


def test_build_units_reads_group_key_from_pack():
    """单元分组键取自 pack.unit_group_key(航班域 = 户籍号)。"""
    assert get_pack().unit_group_key == "户籍号"
    persons = [
        make_person("P001", household="HJ-001"),
        make_person("P002", household="HJ-001"),
        make_person("P003", household="HJ-002"),
    ]
    assert [u.id for u in build_units(persons)] == ["HJ-001", "HJ-002"]


def test_active_filter_reads_criteria_from_pack():
    """活跃人口径取自 pack.active_filter(出席 + 公司安排)。"""
    assert get_pack().active_filter == {"出席意向": "出席", "国际交通": "公司安排"}
    persons = [make_person("P001"), make_person("P002", attend="不出席")]
    assert [p.id for p in filter_active_persons(persons)] == ["P001"]


def test_template_slot_domains_from_pack():
    """模板槽位取值域(cabins/directions/prefer_modes/cabin_mapping)来自 pack。"""
    pack = get_pack()
    min_cabin_slot = next(
        s for s in RULE_TEMPLATES["eligibility_mapping"].slots if s.key == "min_cabin"
    )
    assert min_cabin_slot.choices == pack.slot_domains["cabins"] == ("F", "C", "Y")
    direction_slot = next(
        s for s in RULE_TEMPLATES["time_window"].slots if s.key == "direction"
    )
    assert direction_slot.choices == pack.slot_domains["directions"] == ("去程", "回程")
    mapping_slot = next(
        s for s in RULE_TEMPLATES["eligibility_mapping"].slots if s.key == "mapping"
    )
    assert mapping_slot.default == pack.slot_domains["cabin_mapping"]
    prefer_slot = next(
        s for s in RULE_TEMPLATES["group_consistency"].slots if s.key == "prefer"
    )
    assert prefer_slot.choices == pack.slot_domains["prefer_modes"]


# ── flight pack 完整性 ───────────────────────────────────────────────────────


def test_flight_pack_resource_schema_complete():
    pack = get_pack("flight")
    assert pack.resource_keys == ("person", "flight", "flight_pair", "connection", "airline")
    assert callable(pack.normalize_item)
    assert callable(pack.validate_document)


def test_flight_pack_field_dictionary():
    """字段字典:适用人群/指标字段/资源等级选项的事实源,条目为 FieldInfo。"""
    pack = get_pack("flight")
    assert pack.field_dictionary
    assert all(isinstance(info, FieldInfo) for info in pack.field_dictionary.values())
    # 适用人群口径字段在字典中且带取值域
    assert pack.field_dictionary["出席意向"].choices == ("出席", "不出席")
    assert pack.field_dictionary["国际交通"].choices == ("公司安排", "自行安排")
    # 指标字段与资源等级选项
    assert pack.metric_fields == ("价格", "耗时", "综合")
    assert pack.field_dictionary["可乘坐舱位"].choices == pack.cabin_options


def test_flight_pack_cabin_system():
    pack = get_pack("flight")
    assert pack.cabin_names == ("F", "C", "Y")
    assert pack.cabin_order == {"F": 0, "C": 1, "Y": 2}
    # 默认映射 9 键,可降舱不可升舱
    assert len(pack.cabin_mapping) == 9
    assert pack.cabin_mapping["头等舱"] == ["F", "C", "Y"]
    assert pack.cabin_mapping["经济舱"] == ["Y"]
    assert set(pack.cabin_options) == {
        "F", "C", "Y", "头等舱", "头等", "商务舱", "商务", "经济舱", "经济",
    }


def test_flight_pack_template_subset_consistent():
    """模板子集必须命中模板注册表(防幻觉白名单)。"""
    pack = get_pack("flight")
    assert len(pack.template_ids) == 7
    assert set(pack.template_ids) == set(RULE_TEMPLATES)


def test_flight_pack_default_constraints_consistent():
    """默认行为约束集必须命中约束注册表。"""
    pack = get_pack("flight")
    assert pack.default_constraint_types
    assert set(pack.default_constraint_types) <= set(CONSTRAINT_TYPES)
    assert {"must_attend", "connection_required"} <= set(pack.default_constraint_types)


def test_flight_pack_populations_and_ui_copy():
    pack = get_pack("flight")
    assert pack.populations == ("全员", "国际航班乘客", "国内航班乘客", "家庭旅客", "职级 M5+ 乘客")
    assert pack.ui_copy["upload_resource_label"] == "航班表"


# ── hotel 骨架可加载 ─────────────────────────────────────────────────────────


def test_hotel_skeleton_is_valid_pack():
    """hotel 骨架实现 DomainPack 接口:加领域 = 加一个 pack 文件。"""
    pack = get_pack("hotel")
    assert isinstance(pack, DomainPack)
    assert pack.resource_keys == ("person", "room_type", "stay_option")
    assert pack.unit_group_key == "同行组"
    assert isinstance(pack.field_dictionary, dict)


def test_hotel_skeleton_normalize_not_implemented():
    """骨架不实现业务逻辑:调用显式拒绝而非静默返回。"""
    pack = get_pack("hotel")
    with pytest.raises(NotImplementedError):
        pack.normalize_item("person", {"id": "p", "attrs": {}}, 0)
    with pytest.raises(NotImplementedError):
        pack.validate_document({})


def test_hotel_skeleton_does_not_change_default_domain():
    """hotel 骨架注册后默认领域仍是 flight(部署单领域)。"""
    assert get_pack().name == "flight"
