# -*- coding: utf-8 -*-
"""阶段三:双格式页面、预检门禁、确认/失效审计与居中模态框。"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys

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
from pipeline.preflight import (  # noqa: E402
    confirm_issue,
    evaluate_preflight,
    invalidate_confirmations,
    new_confirmation_store,
)

SID = "phase3sid01"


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


def _install_objects(monkeypatch, objects, written):
    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    monkeypatch.setattr(
        web_app, "_put_s3_json", lambda key, data: written.__setitem__(key, data)
    )

    class _S3Stub:
        def delete_object(self, **kwargs):
            return None

        def get_object(self, **kwargs):
            raise AssertionError("unexpected S3 get_object")

    monkeypatch.setattr(web_app, "s3", _S3Stub())


def _leg(leg_id, flight_no, date, origin, destination, dep, arr, row, transfer=""):
    return {
        "id": leg_id,
        "attrs": {
            "航班号": flight_no,
            "日期": date,
            "方向": "去程",
            "出发": origin,
            "到达": destination,
            "归一化出发": origin,
            "归一化到达": destination,
            "起飞": dep,
            "抵达": arr,
            "转机时间": transfer,
            "航司": "EK",
            "航空公司": "阿联酋航空",
            "总机位": {"F": 8, "C": 42, "Y": 304},
            "口岸": "北京",
            "方案序号": 1,
            "来源工作表": "机票方案",
            "来源行": row,
        },
    }


def _itinerary_resources():
    legs = [
        _leg("L1", "EK191", "2026-05-23", "北京", "迪拜", "08:00", "14:00", 3, "1h55"),
        _leg("L2", "EK302", "2026-05-23", "迪拜", "苏黎世", "16:20", "20:00", 4),
        _leg("L3", "EK192", "2026-05-30", "苏黎世", "迪拜", "09:00", "16:00", 5, "2h20"),
        _leg("L4", "EK303", "2026-05-30", "迪拜", "北京", "18:20", "23:50", 6),
    ]
    for item in legs:
        item["attrs"]["方向"] = "回程" if item["id"] in {"L3", "L4"} else "去程"
    flights = [
        {
            "id": "ITIN-BJ-1-OUT",
            "attrs": {
                "行程类型": "itinerary", "leg_ids": ["L1", "L2"],
                "口岸": "北京", "方案序号": 1, "方向": "去程",
                "出发": "北京", "到达": "苏黎世", "日期": "2026-05-23",
                "价格完整": False, "来源行": [3, 4],
            },
        },
        {
            "id": "ITIN-BJ-1-RET",
            "attrs": {
                "行程类型": "itinerary", "leg_ids": ["L3", "L4"],
                "口岸": "北京", "方案序号": 1, "方向": "回程",
                "出发": "苏黎世", "到达": "北京", "日期": "2026-05-30",
                "价格完整": False, "来源行": [5, 6],
            },
        },
    ]
    pairs = [
        {
            "id": "PAIR-BJ-1",
            "attrs": {
                "outbound": "ITIN-BJ-1-OUT", "return": "ITIN-BJ-1-RET",
                "口岸": "北京", "方案序号": 1, "航空公司": "阿联酋航空",
                "已预订团位": {"F": 1, "C": 2, "Y": 3},
                "计划追加机位": {"F": 0, "C": 0, "Y": 0},
                "备注": "测试方案", "来源行": [3, 4, 5, 6],
            },
        }
    ]
    return {
        "version": 2,
        "resources": {
            "person": [], "leg": legs, "flight": flights,
            "flight_pair": pairs, "connection": [], "airline": [],
        },
    }


def _report(*, file_version="fv1", with_data_blocker=True):
    issues = [
        {
            "severity": "blocking",
            "code": "flight_date_outside_person_window",
            "source": [{"sheet": "机票方案", "field": "日期"}],
            "affected": 1,
            "message": "航班日期 2026-05-23～2026-05-30 不在人员要求窗口 2027-05-24～2027-05-29 内",
            "resolution": "确认修正航班日期、人员日期或采用其他明确日期口径",
            "file_version": file_version,
            "confirmable": True,
            "requires_data": False,
            "confirmation": None,
            "options": ["correct_flight_dates", "correct_person_dates", "other"],
            "issue_id": "flight_date_outside_person_window:date1",
        },
        {
            "severity": "warning",
            "code": "price_incomplete",
            "source": [{"sheet": "机票方案", "field": "票价/税费"}],
            "affected": 2,
            "message": "航班资源缺少完整票价/税费,成本只能部分计算,禁止输出“成本最优”结论",
            "resolution": "补齐价格,或确认在缺少成本目标的情况下继续求解",
            "file_version": file_version,
            "confirmable": True,
            "requires_data": False,
            "confirmation": None,
            "options": ["provide_prices", "solve_without_cost_objective", "other"],
            "issue_id": "price_incomplete:price1",
        },
        {
            "severity": "warning",
            "code": "transfer_time_mismatch",
            "source": [{"sheet": "机票方案", "row": 3, "field": "转机时间"}],
            "affected": 1,
            "message": "北京 1 EK191→EK302 转机时间标注 1h55m,时刻差 2h20",
            "resolution": "确认采用文件标注值还是航班时刻差;确认前保留原始标注,不自动改值",
            "file_version": file_version,
            "confirmable": False,
            "requires_data": False,
            "confirmation": None,
            "evidence": {
                "port": "北京", "plan_index": 1, "direction": "去程",
                "annotated_minutes": 115, "actual_minutes": 140,
            },
            "issue_id": "transfer_time_mismatch:transfer1",
        },
    ]
    if with_data_blocker:
        issues.append({
            "severity": "blocking",
            "code": "person_identity_mapping_missing",
            "source": [{"sheet": "数据源", "field": "身份/性质"}],
            "affected": 308,
            "message": "活跃人员身份为空或未映射为 ABO/员工;性质不能直接等同身份",
            "resolution": "提供 性质 → ABO/员工 映射或补充身份列",
            "file_version": file_version,
            "confirmable": False,
            "requires_data": True,
            "confirmation": None,
            "issue_id": "person_identity_mapping_missing:identity1",
        })
    return {
        "version": 1,
        "format": "itinerary_plan",
        "file_version": file_version,
        "generated_at": "2026-12-25T00:00:00+00:00",
        "summary": {
            "blocking": 2 if with_data_blocker else 1,
            "warning": 2, "info": 0,
            "legs": 4, "itineraries": 2, "pairs": 1, "active_persons": 1,
        },
        "issues": issues,
    }


def _confirm_all_gate_issues(report, store):
    for issue in report["issues"]:
        if issue.get("requires_data"):
            continue
        options = issue.get("options") or ["use_annotated_transfer_time", "use_schedule_time", "other"]
        store = confirm_issue(
            store, report, issue["issue_id"],
            confirmed_by="tester@example.com", value=options[0],
            note="测试确认", confirmed_at="2026-12-25T01:00:00+00:00",
        )
    return store


def test_gate_covers_price_and_transfer_warnings_and_audit():
    report = _report(with_data_blocker=False)
    store = new_confirmation_store("fv1")
    store = _confirm_all_gate_issues(report, store)
    state = evaluate_preflight(report, store)
    assert state["can_solve"] is True
    assert state["gate_can_pass"] is True
    assert state["gate_issues"] == []
    assert [event["action"] for event in store["audit"]] == ["confirm"] * 3
    assert store["audit"][0]["confirmed_by"] == "tester@example.com"


def test_gate_blocks_unconfirmed_price_and_transfer_even_without_blockers():
    report = _report(with_data_blocker=False)
    state = evaluate_preflight(report, new_confirmation_store("fv1"))
    assert state["can_solve"] is False  # 日期阻断项未确认
    codes = {issue["code"] for issue in state["gate_issues"]}
    assert {"flight_date_outside_person_window", "price_incomplete", "transfer_time_mismatch"} <= codes
    store = _confirm_all_gate_issues(report, new_confirmation_store("fv1"))
    state = evaluate_preflight(report, store)
    assert state["gate_can_pass"] is True


def test_reupload_invalidates_old_confirmations_and_keeps_audit():
    report = _report(with_data_blocker=False)
    store = _confirm_all_gate_issues(report, new_confirmation_store("fv1"))
    new_report = dict(report, file_version="fv2")
    new_store = invalidate_confirmations(
        store, "fv2", reason="重新上传航班文件", invalidated_by="tester"
    )
    assert new_store["confirmations"] == {}
    assert new_store["invalidated"]["file_version"] == "fv1"
    assert new_store["invalidated"]["confirmations"]
    assert new_store["audit"][-1]["action"] == "invalidate"
    state = evaluate_preflight(new_report, new_store)
    assert state["gate_can_pass"] is False
    assert all(
        issue["confirmation_status"] == "stale"
        for issue in state["issues"]
    )
    # 新版本可以重新确认,旧确认不带入。
    issue = new_report["issues"][0]
    new_store = confirm_issue(
        new_store, new_report, issue["issue_id"],
        confirmed_by="tester@example.com", value=issue["options"][0],
    )
    assert set(new_store["confirmations"]) == {issue["issue_id"]}
    assert evaluate_preflight(new_report, new_store)["issues"][0]["confirmation_status"] == "confirmed"


def test_resource_page_shows_plans_segments_and_preflight(client, monkeypatch):
    resources = _itinerary_resources()
    report = _report()
    objects = {
        f"sessions/{SID}/review_resources.json": {"task_token": "fake-token"},
        f"sessions/{SID}/people_llm.json": [],
        f"sessions/{SID}/flights_llm.json": {
            "legs": resources["resources"]["leg"],
            "flights": resources["resources"]["flight"],
            "flight_pairs": resources["resources"]["flight_pair"],
        },
        f"sessions/{SID}/connections_llm.json": {"connections": []},
        f"sessions/{SID}/lcc_llm.json": [],
        f"sessions/{SID}/preflight_report.json": report,
    }
    written = {}
    _install_objects(monkeypatch, objects, written)
    resp = client.get(f"/session/{SID}/review/resources")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "方案与航段" in html
    assert "北京 · 方案 1" in html
    assert "EK191" in html and "EK302" in html
    assert "数据预检" in html
    assert "转机时间标注 1h55m" in html
    assert "确认口径" in html
    # 选项中文说明由后端随 issue JSON(option_meanings)下发。
    issues = json.loads(
        html.split("const PREFLIGHT_ISSUES = ", 1)[1].split(";\n", 1)[0]
    )
    price = next(item for item in issues if item["code"] == "price_incomplete")
    price_copy = price["option_meanings"]["solve_without_cost_objective"]
    assert price_copy["label"] == "有价格才算成本,否则不优化成本（推荐）"
    assert "缺价行程不按 0 元参与比较" in price_copy["meaning"]
    transfer = next(
        item for item in issues if item["code"] == "transfer_time_mismatch"
    )
    assert transfer["option_meanings"]["use_annotated_transfer_time"]["meaning"]
    assert "option_meanings" in html
    assert f"fetch('/session/{SID}/preflight/confirm'" in html
    assert f"fetch('/api/session/{SID}/preflight/confirm'" not in html


def test_resource_page_airline_tab_shows_chinese_name(client, monkeypatch):
    """航司 Tab 展示代码 + 中文名称 + 是否廉航,名称缺失时回退航空公司名称。"""
    resources = _itinerary_resources()
    resources["resources"]["airline"] = [
        {"id": "TP", "attrs": {"名称": "葡萄牙航空", "是否廉航": None, "is_lcc": None}},
        {"id": "CA", "attrs": {"航空公司名称": "中国国际航空", "is_lcc": False}},
    ]
    objects = {
        f"sessions/{SID}/review_resources.json": {"task_token": "fake-token"},
        f"sessions/{SID}/people_llm.json": [],
        f"sessions/{SID}/flights_llm.json": {"flights": [], "flight_pairs": []},
        f"sessions/{SID}/connections_llm.json": {"connections": []},
        f"sessions/{SID}/lcc_llm.json": [],
        f"sessions/{SID}/resources.json": resources,
    }
    _install_objects(monkeypatch, objects, {})
    resp = client.get(f"/session/{SID}/review/resources")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "航司名称" in html
    assert "葡萄牙航空" in html
    assert "中国国际航空" in html


def test_preflight_confirm_page_route_uses_cookie_session(client, monkeypatch):
    report = _report(with_data_blocker=False)
    issue_id = "price_incomplete:price1"
    objects = {f"sessions/{SID}/preflight_report.json": report}
    written = {}
    _install_objects(monkeypatch, objects, written)

    resp = client.post(
        f"/session/{SID}/preflight/confirm",
        json={
            "issue_id": issue_id,
            "value": "solve_without_cost_objective",
            "note": "页面路由回归测试",
        },
    )

    assert resp.status_code == 200
    state = resp.get_json()
    confirmed = next(i for i in state["issues"] if i["issue_id"] == issue_id)
    assert confirmed["confirmation_status"] == "confirmed"
    store = written[f"sessions/{SID}/preflight_confirmations.json"]
    assert store["confirmations"][issue_id]["value"] == "solve_without_cost_objective"


def test_legacy_resource_page_has_no_new_format_sections(client, monkeypatch):
    objects = {
        f"sessions/{SID}/review_resources.json": {"task_token": "fake-token"},
        f"sessions/{SID}/people_llm.json": [],
        f"sessions/{SID}/flights_llm.json": {"flights": [], "flight_pairs": []},
        f"sessions/{SID}/connections_llm.json": {"connections": []},
        f"sessions/{SID}/lcc_llm.json": [],
    }
    _install_objects(monkeypatch, objects, {})
    resp = client.get(f"/session/{SID}/review/resources")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "方案与航段" not in html
    assert "数据预检" not in html


def _constraint_objects(report):
    return {
        f"sessions/{SID}/review_constraints.json": {"task_token": "fake-token"},
        f"sessions/{SID}/constraints_validated.json": {
            "version": 1, "constraints": [], "validation": {},
        },
        f"sessions/{SID}/meta.json": {"session_id": SID},
        f"sessions/{SID}/resources.json": _itinerary_resources(),
        f"sessions/{SID}/preflight_report.json": report,
    }


def test_rule_review_page_hides_panels_but_gate_still_blocks(client, monkeypatch):
    report = _report()
    objects = _constraint_objects(report)
    written = {}
    _install_objects(monkeypatch, objects, written)

    resp = client.get(f"/session/{SID}/review/constraints")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    # 预检面板与方案航段视图只在核对资源页展示,规则页不再重复渲染
    assert "数据预检" not in html
    assert "方案与航段" not in html

    resp = client.post(
        f"/session/{SID}/review/constraints",
        data={"constraint_count": "0"},
    )
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "预检未通过，不能继续" in html
    assert "航班日期 2026-05-23" in html
    assert f"sessions/{SID}/constraints.json" not in written
    assert f"sessions/{SID}/manual_followups.json" not in written


def test_rule_review_api_blocks_with_chinese_reason(client, monkeypatch):
    objects = _constraint_objects(_report())
    _install_objects(monkeypatch, objects, {})
    resp = client.post(
        f"/api/session/{SID}/review/constraints",
        json={"version": 1, "constraints": []},
    )
    assert resp.status_code == 409
    payload = resp.get_json()
    assert payload["code"] == "preflight_blocked"
    assert "预检未通过，不能继续" in payload["error"]
    assert "航班日期 2026-05-23" in payload["error"]


def test_resource_confirm_gate_blocks_then_opens_after_confirmation(client, monkeypatch):
    report = _report(with_data_blocker=False)
    resources = _itinerary_resources()
    objects = {
        f"sessions/{SID}/review_resources.json": {"task_token": "fake-token"},
        f"sessions/{SID}/people_llm.json": [],
        f"sessions/{SID}/flights_llm.json": {
            "legs": resources["resources"]["leg"],
            "flights": resources["resources"]["flight"],
            "flight_pairs": resources["resources"]["flight_pair"],
        },
        f"sessions/{SID}/connections_llm.json": {"connections": []},
        f"sessions/{SID}/lcc_llm.json": [],
        f"sessions/{SID}/preflight_report.json": report,
    }
    written = {}
    _install_objects(monkeypatch, objects, written)

    resp = client.post(
        f"/session/{SID}/review/resources",
        data={"resources_json": json.dumps(resources, ensure_ascii=False)},
    )
    assert resp.status_code == 200
    assert "预检未通过，不能继续" in resp.data.decode("utf-8")
    assert f"sessions/{SID}/resources.json" not in written
    assert f"sessions/{SID}/solve_result.json" not in written

    store = _confirm_all_gate_issues(report, new_confirmation_store("fv1"))
    objects[f"sessions/{SID}/preflight_confirmations.json"] = store
    resp = client.post(
        f"/session/{SID}/review/resources",
        data={"resources_json": json.dumps(resources, ensure_ascii=False)},
    )
    assert resp.status_code == 302
    assert f"sessions/{SID}/resources.json" in written
    assert f"sessions/{SID}/review_constraints.json" in written
    assert f"sessions/{SID}/solve_result.json" not in written


def test_resource_confirm_api_gate_returns_chinese_reason(client, monkeypatch):
    report = _report()
    objects = {
        f"sessions/{SID}/review_resources.json": {"task_token": "fake-token"},
        f"sessions/{SID}/people_llm.json": [],
        f"sessions/{SID}/flights_llm.json": {"flights": [], "flight_pairs": []},
        f"sessions/{SID}/connections_llm.json": {"connections": []},
        f"sessions/{SID}/lcc_llm.json": [],
        f"sessions/{SID}/preflight_report.json": report,
    }
    _install_objects(monkeypatch, objects, {})
    resp = client.post(
        f"/api/session/{SID}/review/resources",
        json={"version": 2, "resources": {"person": []}},
    )
    assert resp.status_code == 409
    payload = resp.get_json()
    assert payload["code"] == "preflight_blocked"
    assert "身份为空" in payload["error"]


def test_preflight_confirm_api_writes_audit_and_reupload_restarts(client, monkeypatch):
    report = _report(with_data_blocker=False)
    store = new_confirmation_store("fv1")
    objects = {
        f"sessions/{SID}/preflight_report.json": report,
        f"sessions/{SID}/preflight_confirmations.json": store,
    }
    written = {}
    _install_objects(monkeypatch, objects, written)

    issue = report["issues"][0]
    resp = client.post(
        f"/api/session/{SID}/preflight/confirm",
        json={"issue_id": issue["issue_id"], "value": "other", "note": "客户邮件"},
    )
    assert resp.status_code == 200
    saved = written[f"sessions/{SID}/preflight_confirmations.json"]
    assert saved["confirmations"][issue["issue_id"]]["note"] == "客户邮件"
    assert saved["audit"][-1]["action"] == "confirm"
    audit = written[f"sessions/{SID}/preflight_audit.json"]
    assert audit["events"][-1]["issue_id"] == issue["issue_id"]

    # 模拟重新上传:报告变成 fv2,旧确认存储仍是 fv1。
    objects[f"sessions/{SID}/preflight_report.json"] = dict(report, file_version="fv2")
    objects[f"sessions/{SID}/preflight_confirmations.json"] = saved
    next_issue = report["issues"][1]
    resp = client.post(
        f"/api/session/{SID}/preflight/confirm",
        json={"issue_id": next_issue["issue_id"], "value": "other"},
    )
    assert resp.status_code == 200
    restarted = written[f"sessions/{SID}/preflight_confirmations.json"]
    assert restarted["file_version"] == "fv2"
    assert restarted["invalidated"]["file_version"] == "fv1"
    assert set(restarted["confirmations"]) == {next_issue["issue_id"]}
    assert [event["action"] for event in restarted["audit"]][-2:] == [
        "invalidate", "confirm",
    ]


def test_format_leg_segments_compact_display():
    """航段原文 -> 每段一行紧凑串;仅展示层变换,CSV 原文不动。"""
    fmt = web_app._format_leg_segments
    # 线上原文:带秒、→ 分隔,多段用 | 连接
    assert fmt(
        "CA907 2026-05-24 北京首都T3→马德里T1 02:00:00-08:00:00 | "
        "TP1013 2026-05-24 马德里T2→里斯本T1 13:40:00-14:05:00"
    ) == [
        "CA907 05-24 北京首都T3 02:00 -> 马德里T1 08:00",
        "TP1013 05-24 马德里T2 13:40 -> 里斯本T1 14:05",
    ]
    # -> ASCII 分隔同样识别
    assert fmt("CA907 2026-05-24 北京首都T3->马德里T1 02:00:00-08:00:00") == [
        "CA907 05-24 北京首都T3 02:00 -> 马德里T1 08:00"
    ]
    # 无时刻的段只压日期
    assert fmt("EK191 2026-05-23 北京→迪拜") == ["EK191 05-23 北京 -> 迪拜"]
    # 解析不出的段原样保留,不丢信息;空串安全
    assert fmt("某段异常文本") == ["某段异常文本"]
    assert fmt("") == []


def test_result_page_shows_csv_segments_without_panels(client, monkeypatch):
    resources = _itinerary_resources()
    report = _report(with_data_blocker=False)
    csv_text = (
        "人员ID,口岸,舱位,去程航班,回程航班,总费用,成本完整,成本说明,方案序号,"
        "去程航段列表,回程航段列表,航司列表\n"
        "P001,北京,Y,EK191,EK192,1234,false,缺价,1,"
        "EK191 2026-05-23 北京→迪拜 | EK302 2026-05-23 迪拜→苏黎世,"
        "EK192 2026-05-30 苏黎世→迪拜 | EK303 2026-05-30 迪拜→北京,EK/EK\n"
    )
    objects = {
        f"sessions/{SID}/solve_result.json": {
            "status": "OPTIMAL", "num_assigned": 1,
            "convenience_score": 0, "cost_score": None,
            "cost_complete": False, "cost_reason": "缺价",
        },
        f"sessions/{SID}/resources.json": resources,
        f"sessions/{SID}/preflight_report.json": report,
        f"sessions/{SID}/review_decision.json": {"task_token": "fake-token"},
        f"sessions/{SID}/people_llm.json": [{"id": "P001"}, {"id": "P002"}, {"id": "P003"}],
    }

    class _S3ResultStub:
        def get_object(self, **kwargs):
            return {"Body": io.BytesIO(csv_text.encode("utf-8"))}

    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    monkeypatch.setattr(web_app, "s3", _S3ResultStub())
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    # 预检面板与方案航段视图只在核对资源页展示,结果页不再重复渲染
    assert "方案与航段" not in html
    assert "北京 · 方案 1" not in html
    assert "数据预检" not in html
    # 结果明细仍逐人展示航段列
    assert "去程航段" in html and "回程航段" in html
    # 航段列改为每段一行紧凑格式:航班号 MM-DD 出发 HH:MM -> 到达 HH:MM
    assert "EK191 05-23 北京 -&gt; 迪拜<br>EK302 05-23 迪拜 -&gt; 苏黎世" in html
    assert "EK192 05-30 苏黎世 -&gt; 迪拜<br>EK303 05-30 迪拜 -&gt; 北京" in html
    # 单元格 title 悬浮保留完整原文本以便核对
    assert 'title="EK191 2026-05-23 北京→迪拜 | EK302 2026-05-23 迪拜→苏黎世"' in html
    assert 'title="EK192 2026-05-30 苏黎世→迪拜 | EK303 2026-05-30 迪拜→北京"' in html
    assert "未知" in html  # 成本不完整不显示 0 元
    # 数据源总人数统计卡
    assert "总人数（数据源）" in html


def test_real_fixture_new_format_projection_counts():
    from pathlib import Path

    from pipeline.itinerary import parse_itinerary_workbook
    from pipeline.preflight import build_preflight_report

    fixture = Path(__file__).resolve().parent / "fixtures" / "itinerary-plan-1224.xlsx"
    parsed = parse_itinerary_workbook(fixture)
    resources = parsed.resource_document(persons=[], airlines=[])
    report = build_preflight_report(
        parsed, [], file_version="fixture-v1", generated_at="2026-12-25T00:00:00+00:00"
    )
    view = web_app._itinerary_resource_view(resources, report)
    assert view["is_itinerary"] is True
    # 口径(2026-12-28):隐藏行 52-61(深圳/杭州)不参与计算,口岸剩 4 个。
    assert view["counts"] == {
        "legs": 52, "itineraries": 26, "pairs": 13, "ports": 4,
    }
    first_plan = view["ports"][0]["plans"][0]
    assert first_plan["outbound"] and first_plan["return"]
    assert first_plan["outbound"][0]["source_row"]
    assert first_plan["outbound"][0]["flight_no"]
    assert any(issue["code"] == "transfer_time_mismatch" for issue in first_plan["issues"]) or any(
        issue["code"] == "transfer_time_mismatch" for issue in report["issues"]
    )


def test_lambda_reupload_helper_invalidates_old_store(monkeypatch):
    mcp_tools = pytest.importorskip("importlib").import_module("lambda.mcp_tools")
    report = _report(with_data_blocker=False)
    old_store = _confirm_all_gate_issues(report, new_confirmation_store("fv1"))
    objects = {f"sessions/{SID}/preflight_confirmations.json": old_store}
    written = {}

    class _S3:
        def get_object(self, Bucket, Key):
            if Key not in objects:
                raise mcp_tools.ClientError({"Error": {"Code": "NoSuchKey"}})
            return {"Body": io.BytesIO(json.dumps(objects[Key]).encode("utf-8"))}

        def put_object(self, Bucket, Key, Body, ContentType=None):
            written[Key] = json.loads(Body)

    monkeypatch.setattr(mcp_tools, "s3", _S3())
    monkeypatch.setattr(mcp_tools, "BUCKET", "test-bucket")
    store = mcp_tools._reset_confirmations_for_new_file(
        SID, "fv2", at="2026-12-25T02:00:00+00:00"
    )
    assert store["file_version"] == "fv2"
    assert store["confirmations"] == {}
    assert store["invalidated"]["file_version"] == "fv1"
    saved = written[f"sessions/{SID}/preflight_confirmations.json"]
    assert saved["invalidated"]["invalidated_at"] == "2026-12-25T02:00:00+00:00"
    audit = written[f"sessions/{SID}/preflight_audit.json"]
    assert audit["events"][-1]["action"] == "invalidate"
    assert audit["events"][-1]["previous_file_version"] == "fv1"


def test_phase3_inline_js_passes_node_check(client, monkeypatch, tmp_path):
    import rule_platform

    node = rule_platform.node_executable()
    if not node:
        pytest.skip("未找到 node 可执行文件")
    resources = _itinerary_resources()
    report = _report(with_data_blocker=False)
    objects = {
        f"sessions/{SID}/review_resources.json": {"task_token": "fake-token"},
        f"sessions/{SID}/people_llm.json": [],
        f"sessions/{SID}/flights_llm.json": {
            "legs": resources["resources"]["leg"],
            "flights": resources["resources"]["flight"],
            "flight_pairs": resources["resources"]["flight_pair"],
        },
        f"sessions/{SID}/connections_llm.json": {"connections": []},
        f"sessions/{SID}/lcc_llm.json": [],
        f"sessions/{SID}/review_constraints.json": {"task_token": "fake-token"},
        f"sessions/{SID}/constraints_validated.json": {
            "version": 1, "constraints": [], "validation": {},
        },
        f"sessions/{SID}/meta.json": {"session_id": SID},
        f"sessions/{SID}/resources.json": resources,
        f"sessions/{SID}/preflight_report.json": report,
        f"sessions/{SID}/solve_result.json": {
            "status": "OPTIMAL", "num_assigned": 0,
            "convenience_score": 0, "cost_score": 0,
        },
        f"sessions/{SID}/review_decision.json": {"task_token": "fake-token"},
    }
    _install_objects(monkeypatch, objects, {})

    class _S3ResultStub:
        def get_object(self, **kwargs):
            return {"Body": io.BytesIO(b"person_id,port\n")}

    monkeypatch.setattr(web_app, "s3", _S3ResultStub())
    blocks = []
    for url in (
        f"/session/{SID}/review/resources",
        f"/session/{SID}/review/constraints",
        f"/session/{SID}/result",
    ):
        resp = client.get(url)
        assert resp.status_code == 200
        blocks += [
            block for block in re.findall(
                r"<script>(.*?)</script>", resp.data.decode("utf-8"), re.DOTALL
            )
            if "<!--" not in block[:120] and "-->" not in block[:200]
        ]
    assert blocks
    for index, block in enumerate(blocks):
        js_file = tmp_path / f"phase3_{index}.js"
        js_file.write_text(block, encoding="utf-8")
        result = subprocess.run(
            [node, "--check", str(js_file)], capture_output=True, text=True,
        )
        assert result.returncode == 0, f"第 {index} 段内嵌 JS 语法错误: {result.stderr}"


def test_changed_templates_use_modal_not_native_dialogs():
    root = os.path.join(os.path.dirname(__file__), "..", "web")
    for name in (
        "templates/review_resources.html",
        "templates/review_constraints.html",
        "templates/result.html",
        "templates/_preflight_panel.html",
        "templates/_itinerary_view.html",
        "templates/base.html",
    ):
        with open(os.path.join(root, name), encoding="utf-8") as handle:
            text = handle.read()
        assert not re.search(r"(?<![\w.])confirm\s*\(", text), name
        assert not re.search(r"(?<![\w.])prompt\s*\(", text), name
        assert not re.search(r"(?<![\w.])alert\s*\(", text), name