# -*- coding: utf-8 -*-
"""结构/语义预检、服务端门禁、版本化确认与重传失效。"""

from pathlib import Path

import pytest

from pipeline.itinerary import parse_itinerary_workbook
from pipeline.preflight import (
    PreflightBlockedError,
    StaleConfirmationError,
    assert_can_solve,
    build_preflight_report,
    confirm_issue,
    evaluate_preflight,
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
        {
            "id": "XS0002",
            "attrs": {
                "人员ID": "XS0002",
                "出席意向": "出席",
                "国际交通": "公司安排",
                "规定抵达日": "2027-05-24",
                "规定离开日": "2027-05-29",
                "户籍号": None,
                "身份": None,
                "性质": "特邀家属",
                "职级": "高经",
                "职级分类": "高经",
                "可乘坐舱位": "头等舱降至商务舱",
                "属地城市": "成都",
            },
        },
    ]


@pytest.fixture(scope="module")
def report():
    parsed = parse_itinerary_workbook(FIXTURE)
    return build_preflight_report(
        parsed,
        _persons(),
        file_version="v1",
        rules_text=RULES_TEXT,
        person_sheet="数据源",
        generated_at="2026-12-25T00:00:00+00:00",
    )


def test_report_counts_and_blocking_codes(report):
    # 口径(2026-12-28):隐藏行 52-61(深圳 1、杭州 1)不参与计算。
    assert report["summary"]["legs"] == 52
    assert report["summary"]["itineraries"] == 26
    assert report["summary"]["pairs"] == 13
    assert report["summary"]["active_persons"] == 2
    codes = {issue["code"] for issue in report["issues"]}
    assert {
        "flight_date_outside_person_window",
        "person_household_mapping_missing",
        "person_identity_mapping_missing",
        "person_rank_mapping_missing",
        "domestic_connection_missing",
        "direct_only_conflict",
        "lcc_status_unknown",
        "flight_batch_missing",
        "nearest_port_basis_missing",
        "capacity_basis_unconfirmed",
        "capacity_flex_scope_unconfirmed",
        "time_window_basis_unconfirmed",
        "shared_leg_terminal_conflict",
        "price_incomplete",
        "rule_examples_out_of_scope",
    } <= codes
    assert sum(
        1 for issue in report["issues"] if issue["code"] == "transfer_time_mismatch"
    ) == 4
    # info 级留痕:隐藏行排除记录,不拦流程。
    hidden_infos = [
        issue for issue in report["issues"] if issue["code"] == "hidden_rows_excluded"
    ]
    assert len(hidden_infos) == 2
    assert all(issue["severity"] == "info" for issue in hidden_infos)
    assert {issue["evidence"]["port"] for issue in hidden_infos} == {"深圳", "杭州"}
    assert report["summary"]["blocking"] >= 13


def test_date_gate_sources_both_flight_and_person_fields(report):
    issue = next(
        item for item in report["issues"]
        if item["code"] == "flight_date_outside_person_window"
    )
    assert issue["severity"] == "blocking"
    sources = {(item["sheet"], item["field"]) for item in issue["source"]}
    assert ("机票方案", "日期") in sources
    assert ("数据源", "规定抵达日期/规定离开日期") in sources
    assert issue["evidence"]["flight_dates"] == ["2026-05-23", "2026-05-30"]
    assert issue["evidence"]["person_window"] == ["2027-05-24", "2027-05-29"]


def test_confirmable_blockers_are_cleared_by_versioned_confirmation(report):
    store = new_confirmation_store("v1")
    for code in (
        "flight_date_outside_person_window",
        "shared_leg_terminal_conflict",
        "capacity_basis_unconfirmed",
        "direct_only_conflict",
        "nearest_port_basis_missing",
        "capacity_flex_scope_unconfirmed",
        "time_window_basis_unconfirmed",
    ):
        issue = next(item for item in report["issues"] if item["code"] == code)
        store = confirm_issue(
            store,
            report,
            issue["issue_id"],
            confirmed_by="tester@example.com",
            value=issue["options"][0],
            note="客户已确认",
            confirmed_at="2026-12-25T01:00:00+00:00",
        )
    state = evaluate_preflight(report, store)
    codes = {issue["code"] for issue in state["unresolved_blockers"]}
    assert "flight_date_outside_person_window" not in codes
    assert "shared_leg_terminal_conflict" not in codes
    # 需要补数据的映射问题不能靠一条确认绕过。
    assert "person_identity_mapping_missing" in codes
    assert state["can_solve"] is False


def test_reupload_invalidates_old_confirmations(report):
    store = new_confirmation_store("v1")
    issue = next(
        item for item in report["issues"]
        if item["code"] == "flight_date_outside_person_window"
    )
    store = confirm_issue(
        store, report, issue["issue_id"],
        confirmed_by="tester@example.com", value="other",
    )
    new_report = dict(report)
    new_report["file_version"] = "v2"
    state = evaluate_preflight(new_report, store)
    assert state["stale"] is True
    assert state["stale_confirmations"]
    date_state = next(
        item for item in state["issues"]
        if item["code"] == "flight_date_outside_person_window"
    )
    assert date_state["confirmation_status"] == "stale"
    assert date_state["resolved"] is False
    with pytest.raises(StaleConfirmationError):
        confirm_issue(
            store, new_report, issue["issue_id"],
            confirmed_by="tester@example.com", value="other",
        )


def test_server_gate_rejects_unresolved_blockers(report):
    store = new_confirmation_store("v1")
    with pytest.raises(PreflightBlockedError, match="flight_date_outside_person_window"):
        assert_can_solve(report, store)
    assert evaluate_preflight(report, store)["can_solve"] is False


def test_confirmation_value_must_be_an_allowed_option(report):
    store = new_confirmation_store("v1")
    issue = next(
        item for item in report["issues"]
        if item["code"] == "shared_leg_terminal_conflict"
    )
    with pytest.raises(ValueError, match="确认值"):
        confirm_issue(
            store, report, issue["issue_id"],
            confirmed_by="tester@example.com", value="merge_anyway",
        )


def test_old_report_gate_options_are_reordered_to_safe_defaults():
    """旧报告即使保存危险选项顺序，页面状态也必须安全项置顶且不改原报告。"""
    report = {
        "file_version": "v-old",
        "issues": [
            {
                "issue_id": "direct_only_conflict:old",
                "code": "direct_only_conflict",
                "severity": "blocking",
                "confirmable": True,
                "options": [
                    "direct_only_no_transfer",
                    "provided_plan_only",
                    "other",
                ],
            },
            {
                "issue_id": "price_incomplete:old",
                "code": "price_incomplete",
                "severity": "warning",
                "confirmable": True,
                "options": [
                    "provide_prices",
                    "solve_without_cost_objective",
                    "other",
                ],
            },
        ],
    }
    state = evaluate_preflight(report, new_confirmation_store("v-old"))
    options = {issue["code"]: issue["options"] for issue in state["issues"]}
    assert options["direct_only_conflict"] == [
        "provided_plan_only", "direct_only_no_transfer", "other",
    ]
    assert options["price_incomplete"] == [
        "solve_without_cost_objective", "provide_prices", "other",
    ]
    # evaluate_preflight 只改副本，不回写旧报告。
    assert report["issues"][0]["options"][0] == "direct_only_no_transfer"
    assert report["issues"][1]["options"][0] == "provide_prices"
