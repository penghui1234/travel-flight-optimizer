# -*- coding: utf-8 -*-
"""人员字段别名、组合舱位集合与语义映射入口。"""

import pytest

from pipeline.person_semantics import (
    COMBINED_CABIN_SETS,
    PersonSemanticMapping,
    allowed_cabin_set,
    person_attrs_from_row,
    resolve_person_field,
)
from pipeline.resources import Resource, allowed_cabins


def test_alias_used_when_standard_column_absent():
    value, source, conflicts = resolve_person_field(
        {"国际交通安排": "公司安排"}, "国际交通"
    )
    assert (value, source, conflicts) == ("公司安排", "国际交通安排", [])


def test_standard_column_wins_over_alias_when_consistent():
    value, source, conflicts = resolve_person_field(
        {"国际交通选择": "公司安排", "国际交通安排": "公司安排"}, "国际交通"
    )
    assert (value, source, conflicts) == ("公司安排", "国际交通选择", [])


def test_standard_alias_conflict_is_reported_not_silently_resolved():
    value, source, conflicts = resolve_person_field(
        {"国际交通选择": "公司安排", "国际交通安排": "自行安排"}, "国际交通"
    )
    assert value == "公司安排"
    assert conflicts and "冲突" in conflicts[0]


@pytest.mark.parametrize("raw,expected", [
    ("商务舱降至经济舱", ["C", "Y"]),
    ("头等舱降至商务舱", ["F", "C"]),
    ("头等舱降至经济舱", ["F", "C", "Y"]),
])
def test_combined_cabin_sets(raw, expected):
    assert allowed_cabin_set(raw) == tuple(expected)
    assert list(COMBINED_CABIN_SETS[raw]) == expected
    person = Resource("XS0001", {"可乘坐舱位": raw})
    assert allowed_cabins(person) == expected


def test_combined_cabin_does_not_fall_back_to_y():
    assert allowed_cabin_set("头等舱降至商务舱") == ("F", "C")


def test_new_person_id_does_not_become_household():
    attrs, conflicts = person_attrs_from_row({
        "出席人姓名": "XS0001",
        "城市": "北京",
        "出席意向": "出席",
        "国际交通安排": "公司安排",
        "国际舱位选择": "头等舱降至商务舱",
        "性质": "户籍人",
        "职级分类": "总监",
        "规定抵达日期": "2027-05-24",
        "规定离开日期": "2027-05-29",
    })
    assert conflicts == []
    assert attrs["人员ID"] == "XS0001"
    assert attrs["户籍号"] is None
    assert attrs["属地城市"] == "北京"
    assert attrs["国际交通"] == "公司安排"
    assert attrs["国际交通来源列"] == "国际交通安排"
    assert attrs["可乘坐舱位"] == "头等舱降至商务舱"
    assert attrs["允许舱位集合"] == ["F", "C"]
    assert attrs["身份"] is None  # 性质不能直接等同 ABO/员工


def test_semantic_mapping_requires_external_values():
    attrs, _ = person_attrs_from_row({
        "出席人姓名": "XS0001",
        "城市": "北京",
        "出席意向": "出席",
        "国际交通安排": "公司安排",
        "国际舱位选择": "商务舱",
        "性质": "户籍人",
        "职级分类": "总监",
    })
    mapped, unresolved = PersonSemanticMapping().apply(attrs)
    assert set(unresolved) == {"户籍号", "身份", "职级"}
    assert mapped["户籍号"] is None

    mapping = PersonSemanticMapping(
        household={"XS0001": "HJ-1"},
        identity={"户籍人": "ABO"},
        rank_vip={"总监": "VIP1"},
    )
    mapped, unresolved = mapping.apply(attrs)
    assert unresolved == []
    assert mapped["户籍号"] == "HJ-1"
    assert mapped["身份"] == "ABO"
    assert mapped["职级"] == "VIP1"