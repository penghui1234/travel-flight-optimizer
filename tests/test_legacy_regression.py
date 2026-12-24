# -*- coding: utf-8 -*-
"""旧三表格式回归基线:sheet 映射、资源键集、兼容投影与典型求解结果。"""

import importlib
import os
import sys
import types
from collections import Counter
from unittest.mock import MagicMock

import openpyxl
import pytest

from pipeline.resources import load_resources, save_resources
from pipeline.solver import Solution, solve

from factories import demo_constraints, demo_resources


def _install_aws_stubs():
    if "boto3" in sys.modules and hasattr(sys.modules["boto3"], "resource"):
        return
    boto3 = types.ModuleType("boto3")
    boto3.client = lambda *args, **kwargs: MagicMock(name="aws_client")
    botocore = types.ModuleType("botocore")
    botocore_config = types.ModuleType("botocore.config")
    botocore_exceptions = types.ModuleType("botocore.exceptions")

    class Config:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class ClientError(Exception):
        def __init__(self, response=None, operation_name=None):
            super().__init__(str(response))
            self.response = response or {}
            self.operation_name = operation_name

    botocore_config.Config = Config
    botocore_exceptions.ClientError = ClientError
    botocore.config = botocore_config
    botocore.exceptions = botocore_exceptions
    sys.modules["boto3"] = boto3
    sys.modules["botocore"] = botocore
    sys.modules["botocore.config"] = botocore_config
    sys.modules["botocore.exceptions"] = botocore_exceptions


_install_aws_stubs()
os.environ.setdefault("BUCKET", "test-bucket")
mcp_tools = importlib.import_module("lambda.mcp_tools")


def _write_legacy_workbooks(tmp_path):
    rules = tmp_path / "rules.xlsx"
    hb = tmp_path / "hb.xlsx"

    wb = openpyxl.Workbook()
    data = wb.active
    data.title = "数据源"
    data.append(["出席人姓名", "城市", "出席意向", "国际交通安排", "国际舱位选择"])
    data.append(["001张三", "北京", "出席", "公司安排", "商务舱"])
    rules_sheet = wb.create_sheet("规则")
    rules_sheet.append(["规则文本"])
    rules_sheet.append(["同一户籍号必须同一航班"])
    wb.save(rules)

    wb = openpyxl.Workbook()
    airlines = wb.active
    airlines.title = "航司标识表"
    airlines.append(["航空公司代码", "航空公司名称", "是否廉航"])
    airlines.append(["CA", "中国航空", "否"])
    flights = wb.create_sheet("航班计划表")
    flights.append(["航班号", "航司", "口岸", "出发城市", "到达城市"])
    flights.append(["CA1", "中国航空", "北京", "北京", "里斯本"])
    connections = wb.create_sheet("国内联程表")
    connections.append(["出发城市", "到达口岸", "交通工具", "耗时(h)", "价格(元/人)"])
    connections.append(["成都", "北京", "高铁", 3, 500])
    wb.save(hb)
    return rules, hb


def test_legacy_sheet_mapping_and_prompt_unchanged(tmp_path):
    rules, hb = _write_legacy_workbooks(tmp_path)
    mapping = mcp_tools._discover_sheet_mapping(str(rules), str(hb))
    assert mapping["format"] == "legacy_triplet"
    assert mapping["hb"] == {
        "airlines": "航司标识表",
        "flights": "航班计划表",
        "connections": "国内联程表",
    }
    assert mapping["rules"] == {"rules": "规则", "data": "数据源"}
    prompt = mcp_tools._sheet_mapping_prompt(mapping)
    for name in ("规则", "数据源", "航司标识表", "航班计划表", "国内联程表"):
        assert name in prompt
    assert "新机票方案格式" not in prompt


def test_legacy_resource_keys_and_compatible_leg_projection(tmp_path):
    path = tmp_path / "resources.json"
    save_resources(demo_resources(), path)
    loaded = load_resources(path)
    assert [leg.id for leg in loaded.legs] == ["CA1234", "CA4321", "MU5678", "MU8765"]
    assert loaded.flights[0].attrs["总机位"] == {"F": 2, "C": 4, "Y": 8}
    # 兼容投影不改变旧 flight 字段。
    assert loaded.legs[0].attrs["团队票价"] == {"F": 5200, "C": 3100, "Y": 1200}


def test_legacy_typical_solve_baseline():
    result = solve(demo_constraints(), demo_resources(), time_limit_sec=10)
    assert isinstance(result, Solution)
    assert result.status == "OPTIMAL"
    assert result.convenience_score == 0
    assert result.cost_score == 10320
    assert len(result.assignments) == 4
    assert Counter(
        (item.flight_pair_id, item.cabin) for item in result.assignments
    ) == Counter({("PAIR-CA", "Y"): 4})