# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""结构/语义预检、版本化确认记录与服务端求解门禁(阶段一)。

预检报告是求解前的硬门禁:未解除的阻断项不能通过页面按钮或直接调用
求解接口绕过。确认记录绑定 ``file_version``;重新上传后旧确认自动失效。
"""""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .itinerary import ItineraryParseResult
from .person_semantics import allowed_cabin_set

SEVERITY_BLOCKING = "blocking"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"

# 警告级别但同样属于求解门禁的问题:未确认前不得进入规则确认/资源确认/求解。
# 票价缺省模式与转机时间差异都不能静默放行,确认只表示"按该口径继续",
# 不改写原始资源或规则。
GATE_WARNING_CODES = frozenset({"price_incomplete", "transfer_time_mismatch"})
TRANSFER_TIME_OPTIONS = [
    "use_annotated_transfer_time",
    "use_schedule_time",
    "other",
]
DEFAULT_GATE_OPTIONS = {
    "transfer_time_mismatch": TRANSFER_TIME_OPTIONS,
}


def _gate_options(issue: Mapping[str, Any]) -> list[str] | None:
    """返回问题可选确认值;旧报告缺少 options 时补齐门禁口径。"""
    options = issue.get("options")
    if options:
        return list(options)
    return DEFAULT_GATE_OPTIONS.get(str(issue.get("code")))


def _normalise_gate_issue(issue: dict[str, Any]) -> dict[str, Any]:
    """让旧预检报告里的转机时间差异也可确认,不改原始 issue。"""
    if issue.get("code") in DEFAULT_GATE_OPTIONS:
        issue["confirmable"] = True
        issue.setdefault("requires_data", False)
        issue["options"] = _gate_options(issue)
    return issue


class PreflightBlockedError(PermissionError):
    """存在未解除的预检阻断项,服务端拒绝进入求解。"""


class StaleConfirmationError(ValueError):
    """确认记录属于旧文件版本。"""


@dataclass(frozen=True)
class RuleContext:
    """从规则文本/资源状态推导出的规则依赖门禁。"""

    requires_connection: bool = False
    direct_only: bool = False
    lcc_restriction: bool = False
    nearest_port: bool = False
    capacity_flex: bool = False
    batch_rule: bool = False
    time_window: bool = False
    has_connection_data: bool = False
    flight_batch_confirmed: bool = False
    capacity_basis: str | None = None
    lcc_known: bool = False
    has_store_city: bool = False
    time_window_basis: str | None = None
    capacity_flex_confirmed: bool = False


def analyze_rules(rules_text: str) -> RuleContext:
    """从规则文本识别需要预检门禁的规则依赖(不解析具体约束值)。"""
    text = rules_text or ""
    return RuleContext(
        requires_connection="国内联程" in text or "联程航班" in text,
        direct_only="直航" in text,
        lcc_restriction="廉航" in text,
        nearest_port="最近" in text and "店铺" in text,
        capacity_flex="机位弹性" in text,
        batch_rule="批次" in text,
        time_window="去程" in text and "回程" in text and "避免" in text,
    )


def _issue(
    severity: str,
    code: str,
    source: list[dict[str, Any]],
    affected: int,
    message: str,
    resolution: str,
    *,
    file_version: str,
    confirmable: bool = False,
    requires_data: bool = False,
    options: list[str] | None = None,
    evidence: Any = None,
) -> dict[str, Any]:
    issue = {
        "severity": severity,
        "code": code,
        "source": source,
        "affected": affected,
        "message": message,
        "resolution": resolution,
        "file_version": file_version,
        "confirmable": confirmable,
        "requires_data": requires_data,
        "confirmation": None,
    }
    if options:
        issue["options"] = options
    if evidence is not None:
        issue["evidence"] = evidence
    identity = json.dumps(
        {"code": code, "source": source}, ensure_ascii=False, sort_keys=True, default=str
    )
    issue["issue_id"] = f"{code}:{hashlib.sha1(identity.encode('utf-8')).hexdigest()[:8]}"
    return issue


def _parse_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def _person_attrs(person: Mapping[str, Any]) -> Mapping[str, Any]:
    attrs = person.get("attrs")
    return attrs if isinstance(attrs, Mapping) else person


def active_persons(persons: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [
        person for person in persons
        if _person_attrs(person).get("出席意向") == "出席"
        and _person_attrs(person).get("国际交通") == "公司安排"
    ]


def build_preflight_report(
    parse_result: ItineraryParseResult,
    persons: list[Mapping[str, Any]],
    *,
    file_version: str,
    rules_text: str = "",
    rule_context: RuleContext | None = None,
    person_sheet: str = "数据源",
    generated_at: str | None = None,
) -> dict[str, Any]:
    """生成结构 + 语义预检报告。"""
    context = rule_context or analyze_rules(rules_text)
    issues: list[dict[str, Any]] = [
        copy.deepcopy(issue) for issue in parse_result.issues
    ]
    for issue in issues:
        issue.setdefault("file_version", file_version)
        issue.setdefault("confirmable", False)
        issue.setdefault("requires_data", False)
        issue.setdefault("confirmation", None)
        identity = json.dumps(
            {"code": issue["code"], "source": issue.get("source", [])},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        issue.setdefault(
            "issue_id",
            f"{issue['code']}:{hashlib.sha1(identity.encode('utf-8')).hexdigest()[:8]}",
        )

    active = active_persons(persons)
    flight_dates = [leg.service_date for leg in parse_result.legs]
    person_windows = []
    missing_date_count = 0
    for person in active:
        attrs = _person_attrs(person)
        start = _parse_date(attrs.get("规定抵达日"))
        end = _parse_date(attrs.get("规定离开日"))
        if start and end:
            person_windows.append((start, end))
        else:
            missing_date_count += 1

    # ── 日期门禁:必须比较含年份的完整日期,source 同时定位两侧字段。──
    if active and missing_date_count:
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "person_date_missing",
            [{"sheet": person_sheet, "field": "规定抵达日期/规定离开日期"}],
            missing_date_count,
            "活跃人员缺少可解析的规定抵达/离开日期",
            "补充完整日期(含年份)",
            file_version=file_version,
            requires_data=True,
        ))
    if flight_dates and person_windows:
        flight_min, flight_max = min(flight_dates), max(flight_dates)
        person_min = min(start for start, _ in person_windows)
        person_max = max(end for _, end in person_windows)
        if flight_min < person_min or flight_max > person_max:
            issues.append(_issue(
                SEVERITY_BLOCKING,
                "flight_date_outside_person_window",
                [
                    {
                        "sheet": parse_result.sheet_name,
                        "rows": sorted({leg.source.row for leg in parse_result.legs}),
                        "field": "日期",
                    },
                    {
                        "sheet": person_sheet,
                        "field": "规定抵达日期/规定离开日期",
                    },
                ],
                len(active),
                (
                    f"航班日期 {flight_min.isoformat()}～{flight_max.isoformat()} "
                    f"不在人员要求窗口 {person_min.isoformat()}～{person_max.isoformat()} 内"
                ),
                "确认修正航班日期、人员日期或采用其他明确日期口径",
                file_version=file_version,
                confirmable=True,
                options=["correct_flight_dates", "correct_person_dates", "other"],
                evidence={
                    "flight_dates": [flight_min.isoformat(), flight_max.isoformat()],
                    "person_window": [person_min.isoformat(), person_max.isoformat()],
                },
            ))

    # ── 人员语义映射:只检查是否已提供,不替客户填值。──
    if active:
        missing_household = [
            person for person in active
            if not str(_person_attrs(person).get("户籍号") or "").strip()
        ]
        if missing_household:
            issues.append(_issue(
                SEVERITY_BLOCKING,
                "person_household_mapping_missing",
                [{"sheet": person_sheet, "field": "出席人姓名/户籍号"}],
                len(missing_household),
                "活跃人员缺少户籍/分组映射;人员 ID 不能截取数字前缀或默认一人一户",
                "提供人员 ID → 户籍/分组 ID 映射,或明确确认分组口径",
                file_version=file_version,
                requires_data=True,
            ))
        missing_identity = [
            person for person in active
            if _person_attrs(person).get("身份") not in {"ABO", "员工"}
        ]
        if missing_identity:
            issues.append(_issue(
                SEVERITY_BLOCKING,
                "person_identity_mapping_missing",
                [{"sheet": person_sheet, "field": "身份/性质"}],
                len(missing_identity),
                "活跃人员身份为空或未映射为 ABO/员工;性质不能直接等同身份",
                "提供 性质 → ABO/员工 映射或补充身份列",
                file_version=file_version,
                requires_data=True,
            ))
        missing_rank = []
        for person in active:
            attrs = _person_attrs(person)
            rank = str(attrs.get("职级") or "").strip()
            if rank not in {"VIP1", "VIP2", "VIP3", "VIP4", "VIP5"}:
                missing_rank.append(person)
        if missing_rank:
            issues.append(_issue(
                SEVERITY_BLOCKING,
                "person_rank_mapping_missing",
                [{"sheet": person_sheet, "field": "职级分类/职级"}],
                len(missing_rank),
                "活跃人员职级分类未映射到 VIP1–VIP5,舱位规则无法执行",
                "提供 职级分类 → VIP 等级映射",
                file_version=file_version,
                requires_data=True,
            ))
        unresolved_cabin = [
            person for person in active
            if not _person_attrs(person).get("允许舱位集合")
            and allowed_cabin_set(_person_attrs(person).get("可乘坐舱位")) is None
        ]
        if unresolved_cabin:
            issues.append(_issue(
                SEVERITY_BLOCKING,
                "person_cabin_unresolved",
                [{"sheet": person_sheet, "field": "国际舱位选择/可乘坐舱位"}],
                len(unresolved_cabin),
                "活跃人员存在无法识别的舱位值",
                "补充舱位映射;不得静默落到 Y",
                file_version=file_version,
                requires_data=True,
            ))
        missing_city = [
            person for person in active
            if not str(_person_attrs(person).get("属地城市") or "").strip()
        ]
        if missing_city:
            issues.append(_issue(
                SEVERITY_BLOCKING,
                "person_city_missing",
                [{"sheet": person_sheet, "field": "城市"}],
                len(missing_city),
                "活跃人员缺少属地城市",
                "补充城市字段",
                file_version=file_version,
                requires_data=True,
            ))

    # ── 规则依赖门禁。──
    port_cities = {pair.port for pair in parse_result.pairs}
    non_port_count = sum(
        1 for person in active
        if str(_person_attrs(person).get("属地城市") or "").strip() not in port_cities
    )
    if context.requires_connection and not context.has_connection_data and non_port_count:
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "domestic_connection_missing",
            [{"sheet": person_sheet, "field": "城市"}],
            non_port_count,
            f"规则要求国内联程,{non_port_count} 名活跃人员不在口岸城市,但未提供联程数据",
            "补充国内联程数据,或确认替代口径",
            file_version=file_version,
            requires_data=True,
        ))
    if context.direct_only and any(
        len(item.leg_ids) > 1 for item in parse_result.itineraries
    ):
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "direct_only_conflict",
            [{"sheet": parse_result.sheet_name, "field": "航班号"}],
            len(parse_result.pairs),
            "规则要求仅限直航,但全部方案均为转机方案",
            "确认“直航”是指不可转机,还是只能使用给定航班计划",
            file_version=file_version,
            confirmable=True,
            options=["direct_only_no_transfer", "provided_plan_only", "other"],
        ))
    if context.lcc_restriction and not context.lcc_known:
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "lcc_status_unknown",
            [{"sheet": parse_result.sheet_name, "field": "航空公司"}],
            len(parse_result.pairs),
            "廉航限制需要执行,但新格式没有航司廉航属性",
            "补充航司是否廉航及周边城市口径;不得默认非廉航",
            file_version=file_version,
            requires_data=True,
        ))
    if context.batch_rule and not context.flight_batch_confirmed:
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "flight_batch_missing",
            [{"sheet": parse_result.sheet_name, "field": "批次"}],
            len(parse_result.pairs),
            "新航班表没有批次列,按批次执行的规则无法运行",
            "确认航班批次;人员批次不能直接替代航班批次",
            file_version=file_version,
            requires_data=True,
        ))
    if context.capacity_flex and not context.capacity_flex_confirmed:
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "capacity_flex_scope_unconfirmed",
            [{"sheet": person_sheet, "field": "规则文本"}],
            len(parse_result.pairs),
            "“同一口岸同批次多航司”机位弹性适用范围未确认",
            "确认是否仅限多航司场景;未确认前不扩大适用范围",
            file_version=file_version,
            confirmable=True,
            options=["multi_airline_only", "all_same_port_batch", "other"],
        ))
    if context.nearest_port and not context.has_store_city:
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "nearest_port_basis_missing",
            [{"sheet": person_sheet, "field": "店铺城市"}],
            len(active),
            "规则要求最近口岸,但人员表没有店铺城市字段",
            "补充店铺城市与距离口径,或确认改用属地城市/联程指标",
            file_version=file_version,
            confirmable=True,
            options=["provide_store_city", "use_home_city", "use_connection_metric", "other"],
        ))
    if not context.capacity_basis:
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "capacity_basis_unconfirmed",
            [{"sheet": parse_result.sheet_name, "field": "总承运人数/已预订/计划追加"}],
            len(parse_result.pairs),
            "可用运力口径未确认:总承运人数、已预订、追加机位及共享航段归并方式会影响求解",
            "确认可用运力公式并版本化;方案级已预订/追加机位不得逐航段重复扣减",
            file_version=file_version,
            confirmable=True,
            options=["total_only", "total_minus_reserved", "total_plus_extra", "other"],
        ))
    if context.time_window and not context.time_window_basis:
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "time_window_basis_unconfirmed",
            [{"sheet": parse_result.sheet_name, "field": "起飞时间/抵达时间"}],
            len(parse_result.pairs),
            "多航程下去程抵达、回程出发的时间窗口径尚未确认",
            "确认去程按最终目的地抵达、回程按目的地始发,或给出其他口径",
            file_version=file_version,
            confirmable=True,
            options=["final_destination_arrival_and_origin_departure", "other"],
        ))

    # ── 成本完整性:缺票价不是 0,也不能宣称成本最优。──
    incomplete = [item for item in parse_result.itineraries if not item.price_complete]
    if incomplete:
        issues.append(_issue(
            SEVERITY_WARNING,
            "price_incomplete",
            [{"sheet": parse_result.sheet_name, "field": "票价/税费"}],
            len(incomplete),
            "航班资源缺少完整票价/税费,成本只能部分计算,禁止输出“成本最优”结论",
            "补齐价格,或确认在缺少成本目标的情况下继续求解",
            file_version=file_version,
            confirmable=True,
            options=["provide_prices", "solve_without_cost_objective", "other"],
        ))
    if "问题2" in rules_text or "问题3" in rules_text or "HU429" in rules_text:
        issues.append(_issue(
            SEVERITY_WARNING,
            "rule_examples_out_of_scope",
            [{"sheet": person_sheet, "field": "规则文本"}],
            0,
            "规则示例中的 HU/CA 航班、价格住宿及 Q2/Q3 交付内容不属于本次资源或本期范围",
            "示例不得作为资源或票价进入求解;Q2/Q3 需另行确认立项",
            file_version=file_version,
        ))

    severity_rank = {SEVERITY_BLOCKING: 0, SEVERITY_WARNING: 1, SEVERITY_INFO: 2}
    issues.sort(key=lambda item: (
        severity_rank.get(item["severity"], 9),
        item["code"],
        item["issue_id"],
    ))
    blocking = sum(1 for issue in issues if issue["severity"] == SEVERITY_BLOCKING)
    warnings = sum(1 for issue in issues if issue["severity"] == SEVERITY_WARNING)
    infos = sum(1 for issue in issues if issue["severity"] == SEVERITY_INFO)
    return {
        "version": 1,
        "format": "itinerary_plan",
        "file_version": file_version,
        "generated_at": generated_at or datetime.now(timezone.utc).isoformat(),
        "summary": {
            "blocking": blocking,
            "warning": warnings,
            "info": infos,
            "legs": len(parse_result.legs),
            "itineraries": len(parse_result.itineraries),
            "pairs": len(parse_result.pairs),
            "active_persons": len(active),
        },
        "issues": issues,
    }


def new_confirmation_store(file_version: str) -> dict[str, Any]:
    return {
        "version": 1,
        "file_version": file_version,
        "confirmations": {},
        "audit": [],
    }


def _audit_event(action: str, **fields: Any) -> dict[str, Any]:
    event = {"action": action}
    event.update(fields)
    return event


def invalidate_confirmations(
    store: Mapping[str, Any] | None,
    new_file_version: str,
    *,
    reason: str = "重新上传航班文件",
    invalidated_by: str = "system",
    invalidated_at: str | None = None,
) -> dict[str, Any]:
    """文件版本变化后作废旧确认,保留审计历史并返回新版本空确认存储。"""
    store = store or new_confirmation_store(new_file_version)
    old_version = str(store.get("file_version") or "")
    old_records = list((store.get("confirmations") or {}).values())
    at = invalidated_at or datetime.now(timezone.utc).isoformat()
    audit = list(store.get("audit") or [])
    audit.append(_audit_event(
        "invalidate",
        reason=reason,
        previous_file_version=old_version,
        file_version=new_file_version,
        invalidated_by=invalidated_by,
        invalidated_at=at,
        invalidated_count=len(old_records),
    ))
    return {
        "version": 1,
        "file_version": new_file_version,
        "confirmations": {},
        "audit": audit,
        "invalidated": {
            "file_version": old_version,
            "reason": reason,
            "invalidated_by": invalidated_by,
            "invalidated_at": at,
            "confirmations": old_records,
        },
    }


def append_audit_event(
    audit_log: Mapping[str, Any] | None,
    event: Mapping[str, Any],
) -> dict[str, Any]:
    """追加到会话级 preflight_audit.json;不修改入参。"""
    log = copy.deepcopy(dict(audit_log or {"version": 1, "events": []}))
    log.setdefault("version", 1)
    log.setdefault("events", []).append(copy.deepcopy(dict(event)))
    return log


def confirm_issue(
    store: dict[str, Any],
    report: Mapping[str, Any],
    issue_id: str,
    *,
    confirmed_by: str,
    value: str,
    note: str = "",
    confirmed_at: str | None = None,
) -> dict[str, Any]:
    """记录一条确认;不修改 report,返回更新后的 store。

    确认只表示"按该口径继续",不改写原始资源/规则/客户映射。
    """
    if store.get("file_version") != report.get("file_version"):
        raise StaleConfirmationError("文件已重新上传,旧确认不能用于新版本")
    issue = next(
        (item for item in report.get("issues", []) if item.get("issue_id") == issue_id),
        None,
    )
    if issue is None:
        raise KeyError(f"预检问题不存在: {issue_id}")
    options = _gate_options(issue)
    if options and value not in options:
        raise ValueError(f"确认值必须是 {options} 之一")
    at = confirmed_at or datetime.now(timezone.utc).isoformat()
    store = copy.deepcopy(store)
    store.setdefault("confirmations", {})[issue_id] = {
        "issue_id": issue_id,
        "code": issue["code"],
        "file_version": report["file_version"],
        "confirmed_by": confirmed_by,
        "confirmed_at": at,
        "value": value,
        "note": note,
    }
    store.setdefault("audit", []).append(_audit_event(
        "confirm",
        issue_id=issue_id,
        code=issue["code"],
        file_version=report["file_version"],
        confirmed_by=confirmed_by,
        confirmed_at=at,
        value=value,
        note=note,
    ))
    return store


def evaluate_preflight(
    report: Mapping[str, Any],
    store: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """把确认应用到报告,返回可审计的门禁状态;不修改入参。

    ``can_solve``/``unresolved_blockers`` 保持阶段一语义(仅阻断级问题),
    供旧调用方兼容;Web 页面与求解入口使用 ``gate_can_pass``/``gate_issues``,
    额外覆盖缺票价模式与转机时间差异等必须确认的警告项。
    """
    file_version = report.get("file_version")
    store = store or new_confirmation_store(str(file_version))
    same_version = store.get("file_version") == file_version
    records = store.get("confirmations", {}) if same_version else {}
    stale_records = [] if same_version else list(store.get("confirmations", {}).values())
    invalidated = store.get("invalidated") or {}
    invalidated_ids = {
        record.get("issue_id")
        for record in invalidated.get("confirmations", [])
    }
    reupload_pending = bool(invalidated) and not records
    if reupload_pending and not stale_records:
        stale_records = list(invalidated.get("confirmations", []))

    evaluated_issues = []
    unresolved = []
    gate_issues = []
    for original in report.get("issues", []):
        issue = _normalise_gate_issue(copy.deepcopy(original))
        record = records.get(issue["issue_id"])
        if record:
            issue["confirmation"] = record
            issue["confirmation_status"] = "confirmed"
        elif not same_version and issue["issue_id"] in store.get("confirmations", {}):
            issue["confirmation_status"] = "stale"
        elif issue["issue_id"] in invalidated_ids:
            # 重传后已重置确认存储:旧记录保留在审计中,状态明确标为失效。
            issue["confirmation_status"] = "stale"
        else:
            issue["confirmation_status"] = "none"
        resolved = bool(record) and issue.get("confirmable", False) \
            and not issue.get("requires_data", False)
        issue["resolved"] = resolved
        gate_required = (
            issue["severity"] == SEVERITY_BLOCKING
            or issue.get("code") in GATE_WARNING_CODES
        )
        issue["gate_required"] = gate_required
        evaluated_issues.append(issue)
        if issue["severity"] == SEVERITY_BLOCKING and not resolved:
            unresolved.append(issue)
        if gate_required and not resolved:
            gate_issues.append(issue)
    gate_reasons = [
        f"{issue.get('message', issue.get('code'))}"
        f"（处理：{issue.get('resolution', '请确认或补充数据')}）"
        for issue in gate_issues
    ]
    return {
        "file_version": file_version,
        "confirmation_file_version": store.get("file_version"),
        "stale": not same_version or reupload_pending,
        "stale_confirmations": stale_records,
        "invalidated": invalidated or None,
        "audit": list(store.get("audit") or []),
        "can_solve": not unresolved,
        "unresolved_blockers": unresolved,
        "gate_can_pass": not gate_issues,
        "gate_issues": gate_issues,
        "gate_reasons": gate_reasons,
        "issues": evaluated_issues,
    }


def assert_gate_open(
    report: Mapping[str, Any],
    store: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Web/服务端入口门禁:阻断项、缺价模式、转机时间差异均需解除。"""
    state = evaluate_preflight(report, store)
    if not state["gate_can_pass"]:
        raise PreflightBlockedError(
            "预检未通过，不能继续：" + "；".join(state["gate_reasons"])
        )
    return state


def assert_can_solve(
    report: Mapping[str, Any],
    store: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """服务端求解门禁:存在未解除阻断项时抛异常。"""
    state = evaluate_preflight(report, store)
    if not state["can_solve"]:
        codes = sorted({issue["code"] for issue in state["unresolved_blockers"]})
        raise PreflightBlockedError(
            f"预检阻断项未解除({len(state['unresolved_blockers'])}): {', '.join(codes)}"
        )
    return state


def save_preflight_report(report: Mapping[str, Any], path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )