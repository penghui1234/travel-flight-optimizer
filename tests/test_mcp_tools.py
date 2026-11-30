# -*- coding: utf-8 -*-
"""lambda/mcp_tools.py 纯逻辑测试。

mcp_tools 在导入时会执行 boto3.client("s3") 并读取 BUCKET 环境变量,
因此本模块在导入前用 stub 替换 boto3/botocore,做到与 AWS 环境完全隔离。
只测纯逻辑函数与 handler 的路由分支;S3 读写、Excel 提取、Harness 流式
调用不在本基线范围内(见 tests/README.md)。
"""

import importlib
import os
import sys
import types
from unittest.mock import MagicMock

import pytest


def _install_aws_stubs():
    """用内存 stub 替换 boto3/botocore,使 lambda.mcp_tools 可以离线导入。"""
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

    sys.modules.setdefault("boto3", boto3)
    sys.modules.setdefault("botocore", botocore)
    sys.modules.setdefault("botocore.config", botocore_config)
    sys.modules.setdefault("botocore.exceptions", botocore_exceptions)


_install_aws_stubs()
os.environ.setdefault("BUCKET", "test-bucket")
mcp_tools = importlib.import_module("lambda.mcp_tools")


# ── 工具清单与 handler 路由 ──────────────────────────────────────────────────


def test_tools_list_declares_four_tools():
    tools = mcp_tools._tools_list()["tools"]
    assert {t["name"] for t in tools} == {
        "extract_all_resources", "read_excel_preview",
        "read_extraction", "write_extraction",
    }
    for tool in tools:  # 每个工具都必须带 JSON Schema
        assert tool["inputSchema"]["type"] == "object"
        assert tool["description"]


def test_handler_routes_tools_list():
    result = mcp_tools.handler({"method": "tools/list"}, None)
    assert len(result["tools"]) == 4


def test_handler_unknown_tool_rejected():
    result = mcp_tools.handler(
        {"method": "tools/call", "params": {"name": "nope", "arguments": {}}}, None)
    assert result["isError"] is True
    assert "Unknown tool" in result["content"][0]["text"]


def test_handler_unrecognized_event_rejected():
    result = mcp_tools.handler({"foo": "bar"}, None)
    assert result["isError"] is True
    assert "Unknown method" in result["content"][0]["text"]


def test_result_and_error_shapes():
    assert mcp_tools._result("ok") == {"content": [{"type": "text", "text": "ok"}]}
    error = mcp_tools._error("bad")
    assert error["isError"] is True
    assert error["content"][0]["text"] == "bad"


# ── 日志安全:预览脱敏与摘要 ──────────────────────────────────────────────────


def test_safe_preview_redacts_credential_patterns():
    out = mcp_tools._safe_preview("api_key=sk-123456 secret=x")
    assert "sk-123456" not in out
    assert "<REDACTED>" in out
    out = mcp_tools._safe_preview("Authorization: Bearer abc.def")
    assert "Bearer" not in out  # Bearer 及其后首个令牌一起被脱敏


def test_safe_preview_truncates_and_serializes():
    out = mcp_tools._safe_preview("x" * 3000)
    assert len(out) == 2001  # 2000 字截断 + 省略号
    assert out.endswith("…")
    assert mcp_tools._safe_preview({"a": 1}) == '{"a":1}'


def test_digest_is_stable_short_hash():
    digest = mcp_tools._digest("hello")
    assert len(digest) == 16
    assert digest == mcp_tools._digest("hello")
    assert digest != mcp_tools._digest("world")


def test_json_text_encodes_bytes_as_base64():
    assert mcp_tools._json_text({"b": b"\x01\x02"}) == '{"b":{"__base64__":"AQI="}}'


def test_event_log_summary_never_contains_full_data():
    """tools/call 摘要只记录键名与长度,不记录完整工具数据。"""
    event = {"method": "tools/call",
             "params": {"name": "write_extraction",
                        "arguments": {"session_id": "s1", "kind": "constraints",
                                      "data": "RAWDATA-SECRET"}}}
    summary = mcp_tools._event_log_summary(event)
    assert summary["data_chars"] == len("RAWDATA-SECRET")
    assert summary["argument_keys"] == ["data", "kind", "session_id"]
    assert "RAWDATA-SECRET" not in str(summary)


def test_event_log_summary_harness_event():
    prompt = "提取规则" * 100
    summary = mcp_tools._event_log_summary(
        {"invoke_harness": True, "session_id": "s1", "prompt": prompt})
    assert summary["invoke_harness"] is True
    assert summary["prompt_chars"] == len(prompt)
    assert summary["prompt_sha256"] == mcp_tools._digest(prompt)
    assert len(summary["prompt_preview"]) <= 1001


# ── Excel 结构预检的纯逻辑部分(sheet 解析) ───────────────────────────────────


def _profile(name, headers, non_empty=10):
    return {"name": name, "headers": set(headers), "non_empty": non_empty}


def test_clean_headers_drops_blank_and_unnamed():
    assert mcp_tools._clean_headers(["出席人姓名", " ", "Unnamed: 0", "城市"]) == {
        "出席人姓名", "城市"}


def test_resolve_sheet_unique_match():
    profiles = [_profile("数据源", ["出席人姓名", "城市", "出席意向"]),
                _profile("规则", ["规则文本"])]
    sheet, issue = mcp_tools._resolve_sheet(
        profiles, "人员数据源", ("出席人姓名", "城市", "出席意向"))
    assert sheet["name"] == "数据源"
    assert issue is None


def test_resolve_sheet_no_match_reports_required_headers():
    profiles = [_profile("规则", ["规则文本"])]
    sheet, issue = mcp_tools._resolve_sheet(
        profiles, "人员数据源", ("出席人姓名", "城市", "出席意向"))
    assert sheet is None
    assert "未找到符合字段特征" in issue
    assert "出席人姓名" in issue


def test_resolve_sheet_ambiguous_reports_candidates():
    profiles = [_profile("表A", ["出席人姓名", "城市", "出席意向"]),
                _profile("表B", ["出席人姓名", "城市", "出席意向"])]
    sheet, issue = mcp_tools._resolve_sheet(
        profiles, "人员数据源", ("出席人姓名", "城市", "出席意向"))
    assert sheet is None
    assert "无法唯一识别" in issue
    assert "表A" in issue and "表B" in issue


def test_resolve_rules_sheet_single_candidate():
    profiles = [_profile("数据源", ["出席人姓名", "城市", "出席意向"]),
                _profile("规则", ["规则文本"])]
    sheet, issue = mcp_tools._resolve_rules_sheet(profiles, profiles[0])
    assert sheet["name"] == "规则"
    assert issue is None


def test_resolve_rules_sheet_requires_exactly_one_candidate():
    data = _profile("数据源", ["出席人姓名", "城市", "出席意向"])
    # 数据 sheet 之外没有候选
    sheet, issue = mcp_tools._resolve_rules_sheet([data], data)
    assert sheet is None and "未找到" in issue
    # 数据 sheet 之外有两个候选
    profiles = [data, _profile("规则A", ["x"]), _profile("规则B", ["y"])]
    sheet, issue = mcp_tools._resolve_rules_sheet(profiles, data)
    assert sheet is None and "无法唯一识别" in issue


def test_sheet_mapping_prompt_uses_actual_sheet_names():
    mapping = {
        "rules": {"rules": "规则正文", "data": "人员表"},
        "hb": {"airlines": "航司表", "flights": "航班表", "connections": "联程表"},
    }
    prompt = mcp_tools._sheet_mapping_prompt(mapping)
    for name in ("规则正文", "人员表", "航司表", "航班表", "联程表"):
        assert name in prompt
    assert "file=rules" in prompt and "file=hb" in prompt


# ── 约束文档校验的纯逻辑封装 ─────────────────────────────────────────────────


def test_normalize_constraint_output_maps_legacy_level_field():
    """工作簿表头 职级分类 在交给共享校验器前被映射为 职级。"""
    data = {"constraints": [{
        "id": "R1", "kind": "hard", "type": "cabin_min",
        "params": {"if": {"职级分类": ["VIP1"]}, "min_cabin": "C"},
        "description": "VIP1 必须商务舱或以上", "source": "规则表",
    }]}
    result = mcp_tools._normalize_constraint_output(data)
    assert result["constraints"][0]["params"]["if"] == {"职级": ["VIP1"]}


def test_normalize_constraint_output_rejects_invalid_document():
    with pytest.raises(ValueError, match="constraints"):
        mcp_tools._normalize_constraint_output({"constraints": []})


def test_validate_constraints_validated_returns_none_or_message():
    valid = {
        "constraints": [{
            "id": "R1", "kind": "hard", "type": "capacity",
            "params": {}, "description": "必须不超机位", "source": "规则表",
        }],
        "validation": {
            "status": "accepted", "issues": [],
            "coverage": [{"source_ref": "规则表第1行", "status": "covered",
                          "constraint_ids": ["R1"], "note": "已覆盖"}],
        },
    }
    assert mcp_tools._validate_constraints_validated(valid) is None
    invalid = {"constraints": valid["constraints"]}  # 缺 validation 块
    assert isinstance(mcp_tools._validate_constraints_validated(invalid), str)


def test_constraint_write_error_is_actionable():
    """写入失败反馈必须包含:定位、实际 params、校验详情与合法参数提示。"""
    parsed = {"constraints": [{
        "id": "R1", "kind": "hard", "type": "capacity",
        "params": {"targe": "flight"},
        "description": "必须不超机位", "source": "规则表",
    }]}
    error = ValueError("constraints[0]: capacity.params.<object>: 包含未定义字段: targe")
    message = mcp_tools._constraint_write_error(parsed, error)
    assert message.startswith("CONSTRAINT_SCHEMA_ERROR")
    assert "constraints[0]" in message
    assert "id=R1" in message and "type=capacity" in message
    assert "未定义字段" in message
    assert '"target":"flight"' in message  # capacity 的合法参数提示
