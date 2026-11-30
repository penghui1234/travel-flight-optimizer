# -*- coding: utf-8 -*-
"""resource_schema 资源文档校验测试。

覆盖:航班必填字段与数值/时间格式、舱位图三键齐全、ID 唯一性、
航班对引用完整性、活跃人员必填字段、活跃人员存在时必须有航班对。
"""

import pytest

from pipeline.resource_schema import (
    ResourceValidationError,
    normalize_resources_document,
)


def _flight(fid="CA1234", **attr_overrides):
    """构造一条合法航班资源,可按需覆盖属性。"""
    attrs = {
        "航司": "CA", "口岸": "深圳(PEK)", "方向": "去程", "批次": 1,
        "是否廉航": False, "起飞": "08:30", "抵达": "11:45",
        "总机位": {"F": 2, "C": 4, "Y": 8},
        "团队票价": {"F": 5200, "C": 3100, "Y": 1200}, "税费": 90,
    }
    attrs.update(attr_overrides)
    return {"id": fid, "attrs": attrs}


def _person(pid="P001", **attr_overrides):
    """构造一条合法活跃人员资源(出席 + 公司安排)。"""
    attrs = {
        "出席意向": "出席", "国际交通": "公司安排", "可乘坐舱位": "经济舱",
        "户籍号": "HJ-001", "属地城市": "北京", "城市群": "京津冀",
        "身份": "员工", "批次": 1,
    }
    attrs.update(attr_overrides)
    return {"id": pid, "attrs": attrs}


def _doc(persons=None, flights=None, pairs=None, connections=None, airlines=None):
    flights = flights if flights is not None else [_flight("CA1234"), _flight("CA4321", 方向="回程")]
    pairs = pairs if pairs is not None else [
        {"id": "PAIR-CA", "attrs": {"outbound": "CA1234", "return": "CA4321"}}]
    return {
        "resources": {
            "person": persons if persons is not None else [_person()],
            "flight": flights,
            "flight_pair": pairs,
            "connection": connections or [],
            "airline": airlines or [],
        }
    }


def test_valid_document_normalized():
    """合法文档通过校验,version 缺省为 1,资源按类型归位。"""
    result = normalize_resources_document(_doc())
    assert result["version"] == 1
    assert len(result["resources"]["person"]) == 1
    assert len(result["resources"]["flight"]) == 2
    assert result["resources"]["flight_pair"][0]["attrs"]["outbound"] == "CA1234"


def test_document_requires_resources_object():
    with pytest.raises(ResourceValidationError, match="必须包含对象 resources"):
        normalize_resources_document({"not_resources": {}})


def test_flight_missing_required_field():
    flight = _flight()
    del flight["attrs"]["总机位"]
    with pytest.raises(ResourceValidationError, match="总机位: 字段缺失"):
        normalize_resources_document(_doc(flights=[flight]))


def test_flight_cabin_map_must_have_three_keys():
    flight = _flight(总机位={"F": 2, "C": 4})
    with pytest.raises(ResourceValidationError, match=r"总机位\.Y: 字段缺失"):
        normalize_resources_document(_doc(flights=[flight]))


def test_flight_time_format_checked():
    flight = _flight(起飞="8点半")
    with pytest.raises(ResourceValidationError, match="HH:MM"):
        normalize_resources_document(_doc(flights=[flight]))


def test_flight_time_out_of_range_rejected():
    flight = _flight(抵达="25:00")
    with pytest.raises(ResourceValidationError, match="HH:MM"):
        normalize_resources_document(_doc(flights=[flight]))


def test_flight_cross_day_time_accepted():
    """跨日时间(HH:MM+N)是合法格式。"""
    flights = [_flight("CA1234", 抵达="00:30+1"), _flight("CA4321", 方向="回程")]
    result = normalize_resources_document(_doc(flights=flights))
    assert result["resources"]["flight"][0]["attrs"]["抵达"] == "00:30+1"


def test_flight_direction_restricted():
    flight = _flight(方向="单程")
    with pytest.raises(ResourceValidationError, match="只能是 去程 或 回程"):
        normalize_resources_document(_doc(flights=[flight]))


def test_flight_lcc_flag_must_be_bool():
    flight = _flight(是否廉航="是")
    with pytest.raises(ResourceValidationError, match="必须是布尔值"):
        normalize_resources_document(_doc(flights=[flight]))


def test_flight_price_must_be_nonnegative():
    flight = _flight(团队票价={"F": -1, "C": 0, "Y": 0})
    with pytest.raises(ResourceValidationError, match="非负"):
        normalize_resources_document(_doc(flights=[flight]))


def test_flight_tax_must_be_number():
    flight = _flight(税费="90")
    with pytest.raises(ResourceValidationError, match="必须是数字"):
        normalize_resources_document(_doc(flights=[flight]))


def test_person_batch_must_be_integer():
    with pytest.raises(ResourceValidationError, match="非负整数"):
        normalize_resources_document(_doc(persons=[_person(批次=1.5)]))


def test_person_id_cannot_be_nan_string():
    with pytest.raises(ResourceValidationError, match="空值字符串"):
        normalize_resources_document(_doc(persons=[_person("nan")]))


def test_duplicate_ids_rejected():
    with pytest.raises(ResourceValidationError, match="ID 重复: P001"):
        normalize_resources_document(_doc(persons=[_person("P001"), _person("P001")]))


def test_pair_must_reference_existing_flights():
    pairs = [{"id": "PAIR-X", "attrs": {"outbound": "CA9999", "return": "CA4321"}}]
    with pytest.raises(ResourceValidationError, match="引用的航班不存在"):
        normalize_resources_document(_doc(pairs=pairs))


def test_pair_accepts_top_level_outbound_return():
    """flight_pair 兼容顶层 outbound/return(无 attrs)的旧写法。"""
    pairs = [{"id": "PAIR-CA", "outbound": "CA1234", "return": "CA4321"}]
    result = normalize_resources_document(_doc(pairs=pairs))
    assert result["resources"]["flight_pair"][0]["attrs"] == {
        "outbound": "CA1234", "return": "CA4321"}


@pytest.mark.parametrize("missing", ["户籍号", "可乘坐舱位", "属地城市", "城市群", "身份"])
def test_active_person_required_fields(missing):
    """活跃人员(出席+公司安排)缺少任一关键字段即拒绝。"""
    person = _person()
    del person["attrs"][missing]
    with pytest.raises(ResourceValidationError, match="活跃人员必须填写"):
        normalize_resources_document(_doc(persons=[person]))


def test_active_person_cabin_value_restricted():
    with pytest.raises(ResourceValidationError, match="不是支持的舱位"):
        normalize_resources_document(_doc(persons=[_person(可乘坐舱位="超级经济舱")]))


def test_inactive_person_skips_required_field_check():
    """不出席/自行安排的人不参与分配,缺少字段不报错。"""
    person = _person(出席意向="不出席")
    del person["attrs"]["户籍号"]
    del person["attrs"]["身份"]
    result = normalize_resources_document(_doc(persons=[person]))
    assert len(result["resources"]["person"]) == 1


def test_active_people_require_flight_pairs():
    """存在活跃人员时不能没有航班对(否则无处可分)。"""
    with pytest.raises(ResourceValidationError, match="不能没有航班对"):
        normalize_resources_document(_doc(pairs=[]))


def test_no_active_people_allows_empty_pairs():
    """没有活跃人员时,空航班对列表合法。"""
    result = normalize_resources_document(
        _doc(persons=[_person(出席意向="不出席")], pairs=[]))
    assert result["resources"]["flight_pair"] == []
