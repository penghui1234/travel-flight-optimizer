# -*- coding: utf-8 -*-
"""资源 schema/load/save 的 leg 扩展与旧格式兼容投影。"""

import json

import pytest

from pipeline.itinerary import build_airline_resources, parse_itinerary_workbook
from pipeline.resource_schema import ResourceValidationError, normalize_resources_document
from pipeline.resources import load_resources, save_resources

from factories import demo_resources

from pathlib import Path

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "itinerary-plan-1224.xlsx"


def test_new_format_resources_validate_and_roundtrip(tmp_path):
    parsed = parse_itinerary_workbook(FIXTURE)
    doc = parsed.resource_document(
        persons=[], airlines=build_airline_resources(parsed)
    )
    normalized = normalize_resources_document(doc)
    # 口径(2026-12-28):隐藏行 52-61 不参与计算。
    assert len(normalized["resources"]["leg"]) == 52
    assert len(normalized["resources"]["flight"]) == 26
    assert len(normalized["resources"]["flight_pair"]) == 13
    # 新格式不伪造旧物理字段。
    assert all("总机位" not in item["attrs"] for item in normalized["resources"]["flight"])

    path = tmp_path / "resources.json"
    path.write_text(json.dumps(normalized, ensure_ascii=False), encoding="utf-8")
    loaded = load_resources(path)
    assert len(loaded.legs) == 52
    assert len(loaded.flights) == 26
    assert len(loaded.flight_pairs) == 13
    assert loaded.legs[0].attrs["共享航段ID"]
    out = tmp_path / "saved.json"
    save_resources(loaded, out)
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert len(saved["resources"]["leg"]) == 52


def test_dangling_leg_reference_rejected():
    parsed = parse_itinerary_workbook(FIXTURE)
    doc = parsed.resource_document()
    doc["resources"]["flight"][0]["attrs"]["leg_ids"] = ["LEG-NOT-EXIST"]
    with pytest.raises(ResourceValidationError, match="引用的航段不存在"):
        normalize_resources_document(doc)


def test_leg_direction_and_order_validated():
    parsed = parse_itinerary_workbook(FIXTURE)
    doc = parsed.resource_document()
    doc["resources"]["flight"][0]["attrs"]["leg_ids"] = list(
        reversed(doc["resources"]["flight"][0]["attrs"]["leg_ids"])
    )
    with pytest.raises(ResourceValidationError, match="方向|顺序"):
        normalize_resources_document(doc)


def test_legacy_document_has_no_leg_key_and_projects_same_id_leg(tmp_path):
    path = tmp_path / "legacy.json"
    save_resources(demo_resources(), path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert "leg" not in raw["resources"]
    normalized = normalize_resources_document(raw)
    assert tuple(normalized["resources"]) == (
        "person", "flight", "flight_pair", "connection", "airline"
    )
    loaded = load_resources(path)
    assert [leg.id for leg in loaded.legs] == [flight.id for flight in loaded.flights]
    assert all(leg.attrs["航班号"] == leg.id for leg in loaded.legs)


def test_legacy_flight_requires_physical_fields():
    parsed = parse_itinerary_workbook(FIXTURE)
    doc = parsed.resource_document()
    legacy_flight = {
        "id": "CA1",
        "attrs": {
            "口岸": "北京",
            "方向": "去程",
            "起飞": "08:00",
            "抵达": "10:00",
            "是否廉航": False,
            # 缺 总机位/团队票价/税费
        },
    }
    doc["resources"]["flight"].append(legacy_flight)
    with pytest.raises(ResourceValidationError, match="总机位"):
        normalize_resources_document(doc)