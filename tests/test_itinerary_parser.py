# -*- coding: utf-8 -*-
"""新机票方案解析、统一模型与 golden manifest(阶段一)。"""

import json
from pathlib import Path

import pytest

from pipeline.itinerary import (
    FORMAT_ITINERARY,
    ItineraryValidationError,
    _physical_base,
    _resolve_columns,
    detect_itinerary_plan,
    normalize_place,
    parse_itinerary_workbook,
    validate_itinerary_references,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FLIGHT_FILE = FIXTURES / "itinerary-plan-1224.xlsx"


@pytest.fixture(scope="module")
def parsed():
    return parse_itinerary_workbook(FLIGHT_FILE)


def test_detect_itinerary_plan_by_headers():
    assert detect_itinerary_plan(FLIGHT_FILE) == "机票方案"


def test_two_level_headers_map_capacity_subcolumns():
    import openpyxl

    workbook = openpyxl.load_workbook(FLIGHT_FILE)
    try:
        columns = _resolve_columns(workbook["机票方案"])
    finally:
        workbook.close()
    assert (columns["cap_F"], columns["cap_C"], columns["cap_Y"]) == (15, 16, 17)
    assert (columns["reserved_F"], columns["reserved_C"], columns["reserved_Y"]) == (19, 20, 21)
    assert (columns["extra_F"], columns["extra_C"], columns["extra_Y"]) == (22, 23, 24)
    assert columns["flight_no"] == 8 and columns["date"] == 7


def test_parse_counts_and_row_76_skipped(parsed):
    # 口径(2026-12-28):隐藏行 52-61(深圳 1、杭州 1)不参与计算。
    assert len(parsed.legs) == 52
    assert len(parsed.itineraries) == 26
    assert len(parsed.pairs) == 13
    assert parsed.skipped_rows == [76]
    assert parsed.hidden_rows == [52, 53, 54, 55, 56, 57, 58, 59, 60, 61]
    assert all(leg.source.row != 76 for leg in parsed.legs)
    assert all(leg.source.row not in parsed.hidden_rows for leg in parsed.legs)


def test_hidden_rows_are_excluded_and_leave_info_trace(parsed):
    # 隐藏行整行不进入行程与航段,深圳/杭州不再出现在任何资源中。
    assert {pair.port for pair in parsed.pairs} == {"北京", "上海", "广州", "香港"}
    assert not [leg for leg in parsed.legs if leg.port in {"深圳", "杭州"}]
    assert not [
        leg for leg in parsed.legs if leg.source.row in set(range(52, 62))
    ]
    # 共享组随之收敛:EK194 只剩广州单段,不再归并。
    groups = {group["flight_no"]: group["source_rows"] for group in parsed.shared_groups}
    assert groups == {"EK191": [4, 24, 48], "EK192": [5, 25], "LX138": [65, 75]}
    # info 级留痕:列出被排除的方案与行号,无需确认、不拦流程。
    infos = [item for item in parsed.issues if item["code"] == "hidden_rows_excluded"]
    assert len(infos) == 2
    by_port = {item["evidence"]["port"]: item for item in infos}
    assert set(by_port) == {"深圳", "杭州"}
    assert by_port["深圳"]["evidence"]["rows"] == [52, 53, 54, 55, 56]
    assert by_port["深圳"]["evidence"]["flight_nos"] == ["EK329", "EK191", "EK194", "EK328"]
    assert by_port["杭州"]["evidence"]["rows"] == [57, 58, 59, 60, 61]
    assert by_port["杭州"]["evidence"]["flight_nos"] == ["EK311", "EK191", "EK192", "EK310"]
    for item in infos:
        assert item["severity"] == "info"
        assert item["affected"] == len(item["evidence"]["rows"])
        assert "confirmable" not in item
        assert "options" not in item


def test_golden_manifest_matches_fixture(parsed):
    golden = json.loads(
        (FIXTURES / "itinerary-golden-manifest.json").read_text(encoding="utf-8")
    )
    manifest = parsed.manifest()
    assert manifest["counts"] == golden["counts"]
    assert manifest["skipped_rows"] == golden["skipped_rows"]
    actual = {
        pair["id"]: {
            "outbound": pair["outbound"]["rows"],
            "return": pair["return"]["rows"],
        }
        for pair in manifest["pairs"]
    }
    expected = {
        pair["id"]: {
            "outbound": pair["outbound_rows"],
            "return": pair["return_rows"],
        }
        for pair in golden["pairs"]
    }
    assert actual == expected


def test_merged_cells_inherit_plan_fields_only(parsed):
    # 北京 1 的第 4-6 行继承口岸/序号/航空公司;舱位仍按各自行读取。
    legs = [leg for leg in parsed.legs if leg.port == "北京" and leg.plan_index == 1]
    assert [leg.source.row for leg in legs] == [3, 4, 5, 6]
    assert {leg.airline_names for leg in legs} == {("阿联酋航空",)}
    assert [leg.capacities for leg in legs] == [
        {"F": 8, "C": 42, "Y": 304},
        {"F": 8, "C": 42, "Y": 304},
        {"F": 8, "C": 42, "Y": 304},
        {"F": 8, "C": 42, "Y": 304},
    ]
    # 方案级已预订/追加机位不复制到每个航段,只挂在 Pair 上。
    pair = next(pair for pair in parsed.pairs if pair.id == "PAIR-北京-2")
    assert pair.reserved == {"F": None, "C": 15, "Y": None}
    assert pair.extra == {"F": None, "C": None, "Y": 40}
    assert all("已预订团位" not in leg.raw for leg in parsed.legs)


def test_cross_day_outbound_and_turnaround_rows(parsed):
    golden = json.loads(
        (FIXTURES / "itinerary-golden-manifest.json").read_text(encoding="utf-8")
    )
    by_id = {item.id: item for item in parsed.itineraries}
    for pair_id, serials in golden["cross_day_outbound"].items():
        outbound = by_id[f"IT-{pair_id.removeprefix('PAIR-')}-去"]
        legs = [next(leg for leg in parsed.legs if leg.id == leg_id) for leg_id in outbound.leg_ids]
        assert [leg.service_date.toordinal() - __import__("datetime").date(1899, 12, 30).toordinal()
                for leg in legs] == serials
    # 折返:去程在里斯本结束,回程从里斯本开始,不是第一次日期变化处分界。
    for pair_id, rows in golden["turnaround_cases"].items():
        assert by_id[f"IT-{pair_id.removeprefix('PAIR-')}-去"].source_rows == rows["outbound"]
        assert by_id[f"IT-{pair_id.removeprefix('PAIR-')}-回"].source_rows == rows["return"]


def test_city_aliases_keep_raw_and_normalize():
    assert normalize_place("苏黎士") == {
        "raw": "苏黎士", "city": "苏黎世", "airport": "苏黎世", "terminal": None,
    }
    assert normalize_place("苏黎世")["city"] == "苏黎世"
    assert normalize_place("阿姆斯特丹")["airport"] == "阿姆斯特丹史基浦"
    assert normalize_place("阿姆斯特丹史基浦")["airport"] == "阿姆斯特丹史基浦"
    cdg = normalize_place("巴黎戴高乐2F")
    assert cdg["airport"] == "巴黎戴高乐" and cdg["terminal"] == "2F"
    assert normalize_place("巴黎戴高乐T6")["terminal"] == "T6"


def test_shared_groups_are_physical_and_source_traceable(parsed):
    golden = json.loads(
        (FIXTURES / "itinerary-golden-manifest.json").read_text(encoding="utf-8")
    )
    groups = {group["flight_no"]: group for group in parsed.shared_groups}
    assert {name: group["source_rows"] for name, group in groups.items()} == golden["shared_groups"]
    for group in groups.values():
        shared_ids = {
            leg.shared_leg_id for leg in parsed.legs
            if leg.flight_no == group["flight_no"]
        }
        assert shared_ids == {group["shared_leg_id"]}
        assert len(group["source_rows"]) > 1


def test_af1025_terminal_conflict_keeps_both_sources_and_blocks(parsed):
    conflict = next(
        item for item in parsed.terminal_conflicts if item["flight_no"] == "AF1025"
    )
    assert conflict["source_rows"] == [20, 44]
    assert conflict["ports"] == ["北京", "上海"]
    assert conflict["destination_terminals"] == ["2F", "T6"]
    legs = [leg for leg in parsed.legs if leg.flight_no == "AF1025"]
    assert [leg.source.row for leg in legs] == [20, 44]
    assert [leg.destination["terminal"] for leg in legs] == ["2F", "T6"]
    # 确认前不自动并入同一物理 Leg。
    assert len({leg.shared_leg_id for leg in legs}) == 2
    issue = next(
        item for item in parsed.issues if item["code"] == "shared_leg_terminal_conflict"
    )
    assert issue["severity"] == "blocking"
    assert issue["confirmable"] is True
    assert issue["evidence"]["source_rows"] == [20, 44]


def test_same_flight_number_different_date_has_different_key(parsed):
    leg = next(leg for leg in parsed.legs if leg.flight_no == "EK191")
    base = _physical_base(leg)
    other = dict(base)
    other["date"] = "2026-05-30"
    assert other != base


def test_four_transfer_time_differences_keep_original_evidence(parsed):
    # 深圳 1 的两条转机差异随隐藏行一起排除,剩 4 条。
    issues = [item for item in parsed.issues if item["code"] == "transfer_time_mismatch"]
    assert len(issues) == 4
    actual = {
        (item["evidence"]["port"], item["evidence"]["plan_index"],
         item["evidence"]["previous_flight"], item["evidence"]["next_flight"]):
        (item["evidence"]["annotated"], item["evidence"]["actual_minutes"])
        for item in issues
    }
    assert actual == {
        ("上海", 1, "EK192", "EK302"): ("1h55m", 140),
        ("香港", 1, "LX2085", "LX138"): ("2h40m", 170),
        ("香港", 3, "LH797", "LH1166"): ("2h45m", 205),
        ("香港", 3, "LX2087", "LX138"): ("1h50m", 390),
    }
    # 原始标注值保留在 Leg 上,预检没有静默改值。
    leg = next(leg for leg in parsed.legs if leg.source.row == 25)
    assert leg.transfer_time_raw == "1h55m"


def test_airline_prefix_consistency_has_no_false_positive(parsed):
    assert not [item for item in parsed.issues if item["code"] == "airline_prefix_mismatch"]
    assert all(leg.airline_code for leg in parsed.legs)


def test_references_and_resource_projection_are_valid(parsed):
    validate_itinerary_references(parsed)
    doc = parsed.resource_document()
    assert len(doc["resources"]["leg"]) == 52
    assert len(doc["resources"]["flight"]) == 26
    assert len(doc["resources"]["flight_pair"]) == 13
    for flight in doc["resources"]["flight"]:
        assert flight["attrs"]["leg_ids"]
        assert "总机位" not in flight["attrs"]  # 不做各航段最小机位近似
    leg = next(item for item in doc["resources"]["leg"] if item["attrs"]["来源行"] == 20)
    assert leg["attrs"]["到达航站楼"] == "2F"
    assert leg["attrs"]["原始字段"]["destination"] == "巴黎戴高乐2F"
    # 破坏引用必须被发现。
    original = list(parsed.itineraries[0].leg_ids)
    try:
        parsed.itineraries[0].leg_ids.append("LEG-NOT-EXIST")
        with pytest.raises(ItineraryValidationError, match="不存在"):
            validate_itinerary_references(parsed)
    finally:
        parsed.itineraries[0].leg_ids = original