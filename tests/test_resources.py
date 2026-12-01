# -*- coding: utf-8 -*-
"""resources.py 资源 IR 测试。

覆盖:舱位映射(可降舱不可升舱)、舱位等级解析、按户籍号的单元聚合、
活跃人员过滤、save/load 完整 schema 链路往返。
"""

import pytest

from pipeline.resources import (
    Resource,
    allowed_cabins,
    build_units,
    cabin_rank,
    filter_active_persons,
    load_resources,
    resolve_cabin,
    save_resources,
)

from factories import demo_resources, make_person


# ── 舱位映射:可降舱不可升舱 ──────────────────────────────────────────────────


@pytest.mark.parametrize("requested,expected", [
    ("头等舱", ["F", "C", "Y"]),
    ("头等", ["F", "C", "Y"]),
    ("F", ["F", "C", "Y"]),
    ("商务舱", ["C", "Y"]),
    ("商务", ["C", "Y"]),
    ("C", ["C", "Y"]),
    ("经济舱", ["Y"]),
    ("经济", ["Y"]),
    ("Y", ["Y"]),
])
def test_allowed_cabins_downgrade_only(requested, expected):
    """允许舱位 = 申请舱位及其以下的全部舱位(可降舱,不可升舱)。"""
    person = make_person("P001", cabin=requested)
    assert allowed_cabins(person) == expected


def test_allowed_cabins_unknown_request_rejected():
    person = make_person("P001", cabin="超级经济舱")
    with pytest.raises(ValueError, match="无法解析"):
        allowed_cabins(person)


def test_allowed_cabins_custom_mapping():
    """cabin_eligibility 约束传入的自定义 mapping 优先于默认映射。"""
    person = make_person("P001", cabin="头等舱")
    assert allowed_cabins(person, {"头等舱": ["F"]}) == ["F"]


@pytest.mark.parametrize("name,expected", [
    ("F", 0), ("头等舱", 0), ("头等", 0),
    ("C", 1), ("商务舱", 1),
    ("Y", 2), ("经济舱", 2), ("其他", 2),
])
def test_cabin_rank(name, expected):
    """舱位等级:0 最好(F),2 最低(Y),未识别按最低处理。"""
    assert cabin_rank(name) == expected


@pytest.mark.parametrize("requested,expected", [
    ("头等舱", "F"), ("商务舱", "C"), ("经济舱", "Y"),
])
def test_resolve_cabin(requested, expected):
    """resolve_cabin 给出人员的"必坐舱位"(申请舱位的闭式解析)。"""
    assert resolve_cabin(make_person("P001", cabin=requested)) == expected


def test_resolve_cabin_defaults_to_y():
    """缺少可乘坐舱位字段时按经济舱处理。"""
    person = Resource("P001", {})
    assert resolve_cabin(person) == "Y"


# ── 单元聚合:按户籍号绑定 ────────────────────────────────────────────────────


def test_build_units_groups_by_household():
    """同户籍号成员聚合为一个分配单元,舱位需求按人头统计。"""
    persons = [
        make_person("P001", cabin="头等舱", household="HJ-001"),
        make_person("P002", cabin="商务舱", household="HJ-001"),
        make_person("P003", cabin="经济舱", household="HJ-002"),
    ]
    units = build_units(persons)
    assert [u.id for u in units] == ["HJ-001", "HJ-002"]
    unit1 = units[0]
    assert unit1.person_ids == ["P001", "P002"]
    assert unit1.cabin_demand == {"F": 1, "C": 1, "Y": 0}
    assert units[1].cabin_demand == {"F": 0, "C": 0, "Y": 1}


def test_build_units_without_household_falls_back_to_person_id():
    """缺少户籍号的人各自成单元(键回退为人员 ID)。"""
    person = make_person("P001")
    person.attrs.pop("户籍号")
    units = build_units([person])
    assert [u.id for u in units] == ["P001"]


def test_build_units_city_and_identity_from_members():
    """单元的属地城市/城市群取自成员,身份集合取成员并集。"""
    persons = [
        make_person("P001", household="HJ-001", city="上海", city_group="长三角",
                    identity="ABO"),
        make_person("P002", household="HJ-001", city="上海", city_group="长三角",
                    identity="员工"),
    ]
    unit = build_units(persons)[0]
    assert unit.city == "上海"
    assert unit.city_group == "长三角"
    assert unit.identity_mix == {"ABO", "员工"}


# ── 活跃人员过滤 ─────────────────────────────────────────────────────────────


def test_filter_active_persons_keeps_attending_company_arranged():
    """只有 出席意向=出席 且 国际交通=公司安排 的人参与分配。"""
    persons = [
        make_person("P001"),                                        # 出席+公司安排 → 保留
        make_person("P002", attend="不出席"),                        # 不出席 → 过滤
        make_person("P003", transport="自行安排"),                   # 非公司安排 → 过滤
    ]
    assert [p.id for p in filter_active_persons(persons)] == ["P001"]


# ── save/load 完整 schema 链路 ───────────────────────────────────────────────


def test_save_load_roundtrip(tmp_path):
    """save_resources 写出的文档能通过 resource_schema 校验并原样读回。"""
    original = demo_resources()
    path = tmp_path / "resources.json"
    save_resources(original, path)
    loaded = load_resources(path)
    assert [p.id for p in loaded.persons] == [p.id for p in original.persons]
    assert [f.id for f in loaded.flights] == [f.id for f in original.flights]
    assert [p.id for p in loaded.flight_pairs] == [p.id for p in original.flight_pairs]
    # 航班对 attrs 经过 schema 归一化后语义不变
    assert loaded.flight_pairs[0].attrs == {"outbound": "CA1234", "return": "CA4321"}
    # 人员关键属性原样保留
    assert loaded.persons[0].attrs["可乘坐舱位"] == "头等舱"
    assert loaded.persons[0].attrs["户籍号"] == "HJ-001"
