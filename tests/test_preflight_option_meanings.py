# -*- coding: utf-8 -*-
"""预检确认弹窗选项中文含义说明:映射完整性、回退与页面下发。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_boto3 = sys.modules.get("boto3")
if _boto3 is not None and not hasattr(_boto3, "resource"):
    for _name in ("boto3", "botocore", "botocore.config", "botocore.exceptions"):
        sys.modules.pop(_name, None)

os.environ.setdefault("AWS_REGION", "cn-north-1")
os.environ.setdefault("BUCKET", "test-bucket")
os.environ.setdefault("STATE_MACHINE_ARN", "arn:aws:states:cn-north-1:123:stateMachine:test")
os.environ.setdefault("DEFAULT_ADMIN_EMAIL", "admin@example.com")

import web.app as web_app  # noqa: E402
from pipeline.itinerary import parse_itinerary_workbook  # noqa: E402
from pipeline.preflight import (  # noqa: E402
    GATE_OPTION_MEANINGS,
    build_preflight_report,
    evaluate_preflight,
    gate_option_meanings,
    new_confirmation_store,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "itinerary-plan-1224.xlsx"

RULES_TEXT = """
舱等匹配:按职级要求分配舱等,VIP1/VIP2 至少商务舱。
出行便利:优先匹配离店铺城市最近的口岸。
航司选择:仅限公司航班(直航)。
机位弹性:同一口岸同批次多航司时,接受 -10 个位缺口。
必须考虑国内联程航班衔接。
尽量不使用廉航。
国际航班,去程尽量避免早于12点、晚于18点后抵达;回程尽量避免早于10点前、晚于14点后出发。
问题2:机位资源实时统计报表(示例 HU429)。
"""

# 代码中现存的全部 confirmable 门禁。
CONFIRMABLE_CODES = {
    "flight_date_outside_person_window",
    "direct_only_conflict",
    "capacity_flex_scope_unconfirmed",
    "nearest_port_basis_missing",
    "capacity_basis_unconfirmed",
    "time_window_basis_unconfirmed",
    "price_incomplete",
    "transfer_time_mismatch",
    "shared_leg_terminal_conflict",
}


def _persons():
    return [
        {
            "id": "XS0001",
            "attrs": {
                "人员ID": "XS0001",
                "出席意向": "出席",
                "国际交通": "公司安排",
                "规定抵达日": "2027-05-24",
                "规定离开日": "2027-05-29",
                "户籍号": None,
                "身份": None,
                "性质": "户籍人",
                "职级": "总监",
                "职级分类": "总监",
                "可乘坐舱位": "商务舱降至经济舱",
                "属地城市": "北京",
            },
        },
    ]


@pytest.fixture(scope="module")
def state():
    parsed = parse_itinerary_workbook(FIXTURE)
    report = build_preflight_report(
        parsed,
        _persons(),
        file_version="v1",
        rules_text=RULES_TEXT,
        person_sheet="数据源",
        generated_at="2026-12-25T00:00:00+00:00",
    )
    return evaluate_preflight(report, new_confirmation_store("v1"))


def _has_cjk(text: str) -> bool:
    return any("一" <= char <= "鿿" for char in text)


def test_every_confirmable_gate_option_has_chinese_meaning(state):
    """映射完整性:每个 confirmable 门禁的每个选项都有中文说明。"""
    seen = set()
    for issue in state["issues"]:
        options = issue.get("options")
        if not options:
            continue
        seen.add(issue["code"])
        meanings = issue.get("option_meanings")
        assert meanings, f"{issue['code']} 缺少 option_meanings"
        for value in options:
            entry = meanings.get(value)
            assert entry is not None, (issue["code"], value)
            assert entry["label"] != value, (issue["code"], value, "回退为代码本身")
            assert _has_cjk(entry["label"]), (issue["code"], value)
            assert _has_cjk(entry["meaning"]), (issue["code"], value)
            assert _has_cjk(entry["consequence"]), (issue["code"], value)
    assert CONFIRMABLE_CODES <= seen


def test_meaning_map_covers_all_confirmable_codes():
    assert CONFIRMABLE_CODES <= set(GATE_OPTION_MEANINGS)


def test_unknown_option_value_falls_back_to_code():
    meanings = gate_option_meanings(
        "capacity_basis_unconfirmed", ["some_future_formula"]
    )
    assert meanings["some_future_formula"] == {
        "label": "some_future_formula",
        "meaning": "",
        "consequence": "",
    }
    # 未定义说明的门禁代码同样回退。
    assert gate_option_meanings("unknown_gate", ["other"])["other"]["label"] == "other"


def test_evaluate_attaches_meanings_to_legacy_issues():
    """旧报告缺 options/说明时,评估阶段补齐门禁口径与中文说明。"""
    report = {
        "file_version": "v1",
        "issues": [
            {
                "severity": "warning",
                "code": "transfer_time_mismatch",
                "source": [],
                "affected": 1,
                "message": "转机时间标注与时刻差不一致",
                "resolution": "确认口径",
                "issue_id": "transfer_time_mismatch:t1",
            }
        ],
    }
    state = evaluate_preflight(report, new_confirmation_store("v1"))
    issue = state["issues"][0]
    assert issue["options"]
    assert issue["option_meanings"]["use_annotated_transfer_time"]["meaning"]


@pytest.fixture()
def client(monkeypatch):
    def _fake_auth():
        web_app.g.current_user = {
            "sub": "tester", "email": "tester@example.com",
            "role": "admin", "status": "active",
        }
        return None

    web_app._clear_read_caches()
    monkeypatch.setattr(web_app, "_authenticate_request", _fake_auth)
    web_app.app.config["TESTING"] = True
    yield web_app.app.test_client()
    web_app._clear_read_caches()


def _install_objects(monkeypatch, objects):
    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    monkeypatch.setattr(web_app, "_put_s3_json", lambda key, data: None)

    class _S3Stub:
        def delete_object(self, **kwargs):
            return None

    monkeypatch.setattr(web_app, "s3", _S3Stub())


SID = "pfmeaning01"


def _page_report():
    return {
        "version": 1,
        "format": "itinerary_plan",
        "file_version": "fv1",
        "generated_at": "2026-12-25T00:00:00+00:00",
        "summary": {
            "blocking": 2, "warning": 1, "info": 0,
            "legs": 4, "itineraries": 2, "pairs": 1, "active_persons": 1,
        },
        "issues": [
            {
                "severity": "blocking",
                "code": "direct_only_conflict",
                "source": [{"sheet": "机票方案", "field": "航班号"}],
                "affected": 1,
                "message": "规则要求仅限直航,但全部方案均为转机方案",
                "resolution": "确认“直航”是指不可转机,还是只能使用给定航班计划",
                "file_version": "fv1",
                "confirmable": True,
                "requires_data": False,
                "confirmation": None,
                "options": ["provided_plan_only", "direct_only_no_transfer", "other"],
                "issue_id": "direct_only_conflict:d1",
            },
            {
                "severity": "blocking",
                "code": "capacity_basis_unconfirmed",
                "source": [{"sheet": "机票方案", "field": "总承运人数/已预订/计划追加"}],
                "affected": 1,
                "message": "可用运力口径未确认",
                "resolution": "确认可用运力公式并版本化",
                "file_version": "fv1",
                "confirmable": True,
                "requires_data": False,
                "confirmation": None,
                "options": [
                    "total_minus_reserved_plus_extra",
                    "total_only",
                    "total_minus_reserved",
                    "total_plus_extra",
                    "other",
                ],
                "issue_id": "capacity_basis_unconfirmed:c1",
            },
        ],
    }


def test_confirm_dialog_page_carries_option_meanings(client, monkeypatch):
    """页面下发的 issue JSON 带中文说明,弹窗脚本按新格式渲染。"""
    objects = {
        f"sessions/{SID}/review_resources.json": {"task_token": "fake-token"},
        f"sessions/{SID}/people_llm.json": [],
        f"sessions/{SID}/flights_llm.json": {"flights": [], "flight_pairs": []},
        f"sessions/{SID}/connections_llm.json": {"connections": []},
        f"sessions/{SID}/lcc_llm.json": [],
        f"sessions/{SID}/preflight_report.json": _page_report(),
    }
    _install_objects(monkeypatch, objects)
    resp = client.get(f"/session/{SID}/review/resources")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")

    issues = json.loads(
        html.split("const PREFLIGHT_ISSUES = ", 1)[1].split(";\n", 1)[0]
    )
    direct = next(item for item in issues if item["code"] == "direct_only_conflict")
    direct_copy = direct["option_meanings"]["provided_plan_only"]
    assert direct_copy["label"] == "仅使用客户提供的航班计划（允许转机）（推荐）"
    assert _has_cjk(direct_copy["meaning"])
    assert _has_cjk(direct_copy["consequence"])

    capacity = next(
        item for item in issues if item["code"] == "capacity_basis_unconfirmed"
    )
    for value in capacity["options"]:
        entry = capacity["option_meanings"][value]
        assert _has_cjk(entry["label"]) and _has_cjk(entry["meaning"])

    # 弹窗脚本:选项渲染为单选卡片(中文名称+含义+后果),提交读取选中卡片。
    assert "pf-opt-card" in html
    assert "'<input type=\"radio\" name=\"pfValue\" value=\"' + pfEscape(value) + '\"'" in html
    assert "后果：' + pfEscape(copy.consequence)" in html
    assert "document.querySelector('input[name=\"pfValue\"]:checked')" in html
