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
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .itinerary import ItineraryParseResult
from .person_semantics import allowed_cabin_set
from .execution import (
    CAPACITY_RESERVED_PLUS_EXTRA,
    ExecutionConfig,
)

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

# 旧报告也可能还保留危险选项顺序；展示/确认前统一把安全口径排第一。
SAFE_GATE_OPTION_ORDER = {
    "direct_only_conflict": [
        "provided_plan_only",
        "direct_only_no_transfer",
        "other",
    ],
    "price_incomplete": [
        "solve_without_cost_objective",
        "provide_prices",
        "other",
    ],
}


# 门禁确认选项的中文说明(展示层,不改业务口径)。
# 随评估后的 issue JSON 下发给页面:下拉项显示“中文名称（代码）”,
# 弹窗下方列表显示“代码:含义 -- 执行后果”。未定义的选项值回退显示代码本身。
GATE_OPTION_MEANINGS: dict[str, dict[str, dict[str, str]]] = {
    "capacity_basis_unconfirmed": {
        "reserved_plus_extra_remark_priority": {
            "label": "已预订+计划追加，备注优先（当前客户确认口径）",
            "meaning": "可用机位=已预订团位+计划追加机位;备注「剩余N个公务舱」的舱位可用数=N,"
            "备注「已没有公务舱」可用数=0(2026-12-30拍板);"
            "已预订与追加均空的舱位不可用并从候选排除;总承运人数不参与计算",
            "consequence": "按客户 2026-12-29 确认口径执行;无预订/追加数据的舱位不可分配",
        },
        "total_only": {
            "label": "仅按总承运人数",
            "meaning": "可用机位=总承运人数;忽略已预订团位和计划追加机位",
            "consequence": "可能高估运力,实际剩余机位不足时会出现超分",
        },
        "total_minus_reserved": {
            "label": "总承运减去已预订（2026-12-29 起不再适用）",
            "meaning": "旧口径:可用机位=总承运人数−已预订团位;不计计划追加机位",
            "consequence": "该口径已停用且未实现,确认后求解会被拒绝;请改用新口径",
        },
        "total_minus_reserved_plus_extra": {
            "label": "总承运−已预订+计划追加（2026-12-29 起不再适用）",
            "meaning": "旧口径:可用机位=总承运人数−已预订团位+计划追加机位",
            "consequence": "该口径已停用且未实现,确认后求解会被拒绝;请改用新口径",
        },
        "total_plus_extra": {
            "label": "总承运加计划追加（2026-12-29 起不再适用）",
            "meaning": "旧口径:可用机位=总承运人数+计划追加机位;不扣已预订团位",
            "consequence": "该口径已停用且未实现,确认后求解会被拒绝;请改用新口径",
        },
        "other": {
            "label": "其他口径",
            "meaning": "自定义可用运力公式",
            "consequence": "在备注中写明自定义公式,按备注口径执行并留痕",
        },
    },
    "capacity_flex_scope_unconfirmed": {
        "multi_airline_only": {
            "label": "仅限同口岸同批次多航司（当前口径）",
            "meaning": "机位弹性仅在同一口岸、同一批次且存在多家航司时适用,"
            "最多接受 10 个机位缺口",
            "consequence": "适用范围最窄,其余场景不执行机位弹性规则",
        },
        "all_same_port_batch": {
            "label": "同口岸同批次航班都允许",
            "meaning": "同一口岸同一批次内的航班都适用机位弹性,不要求多航司",
            "consequence": "弹性适用范围扩大,可能超出规则原文口径",
        },
        "other": {
            "label": "其他口径",
            "meaning": "自定义机位弹性适用范围",
            "consequence": "在备注中写明适用范围,按备注口径执行并留痕",
        },
    },
    "direct_only_conflict": {
        "provided_plan_only": {
            "label": "仅使用客户提供的航班计划（允许转机）（推荐）",
            "meaning": "“直航”理解为只使用给定航班计划,允许计划内多航段转机",
            "consequence": "保留客户提供的多航段转机方案,不额外引入其他航班",
        },
        "direct_only_no_transfer": {
            "label": "不可转机",
            "meaning": "“直航”理解为不允许任何转机,只接受单航段直飞方案",
            "consequence": "排除所有多航段方案;需客户重新提供直飞数据,"
            "否则无人可分配",
        },
        "other": {
            "label": "其他口径",
            "meaning": "自定义“直航”解释",
            "consequence": "在备注中写明口径,按备注口径执行并留痕",
        },
    },
    "flight_date_outside_person_window": {
        "correct_flight_dates": {
            "label": "以人员窗口为准,修正航班日期",
            "meaning": "人员规定抵达/离开日期为准,航班日期改按人员窗口口径"
            "（当前数据即航班日期改为 2027）",
            "consequence": "按修正后的航班日期执行,需同步修正航班数据源",
        },
        "correct_person_dates": {
            "label": "以航班日期为准,修正人员日期",
            "meaning": "航班日期为准,人员规定抵达/离开日期改按航班口径"
            "（当前数据即人员日期改为 2026）",
            "consequence": "按修正后的人员窗口执行,需同步修正人员数据源",
        },
        "other": {
            "label": "其他口径",
            "meaning": "自定义日期口径",
            "consequence": "在备注中写明日期口径,按备注口径执行并留痕",
        },
    },
    "shared_leg_terminal_conflict": {
        "same_physical_flight": {
            "label": "同一物理航班",
            "meaning": "航站楼差异视为数据噪声,来源行归并为同一物理航班",
            "consequence": "合并后按一次物理运力计算,两个来源行共享机位",
        },
        "different_physical_flights": {
            "label": "按不同航班处理",
            "meaning": "来源行不归并,按两个不同航班分别计算",
            "consequence": "运力按两个航班分别占用,机位可能被重复计算",
        },
    },
    "time_window_basis_unconfirmed": {
        "final_destination_arrival_and_origin_departure": {
            "label": "去程按最终目的地抵达、回程按目的地始发（当前口径）",
            "meaning": "时间窗只看去程最终目的地抵达时间与回程目的地始发时间",
            "consequence": "中间航段服务日落在窗口外不阻断,仅作证据保留",
        },
        "other": {
            "label": "其他口径",
            "meaning": "自定义时间窗口径",
            "consequence": "在备注中写明口径,按备注口径执行并留痕",
        },
    },
    "price_incomplete": {
        "solve_without_cost_objective": {
            "label": "有价格才算成本,否则不优化成本（推荐）",
            "meaning": "缺价行程不按 0 元参与比较,只完成航班分配",
            "consequence": "不输出“成本最优”结论;成本得分只覆盖有价格的行程",
        },
        "provide_prices": {
            "label": "补齐票价税费后重传",
            "meaning": "补齐票价/税费数据后重新上传并重新预检",
            "consequence": "价格不完整时不构造部分成本目标,也不会宣称成本最优",
        },
        "other": {
            "label": "其他口径",
            "meaning": "自定义缺价处理口径",
            "consequence": "在备注中写明口径,按备注口径执行并留痕",
        },
    },
    "transfer_time_mismatch": {
        "use_annotated_transfer_time": {
            "label": "采用文件标注的转机时间",
            "meaning": "页面衔接耗时展示保留原文件标注值",
            "consequence": "仅留痕:求解与衔接判定始终按航班时刻执行,不随本选择改值",
        },
        "use_schedule_time": {
            "label": "采用航班时刻差",
            "meaning": "确认前后航段实际转机时间以时刻表差值为准",
            "consequence": "仅留痕:求解与衔接判定本就以时刻表执行,页面仍展示原标注值",
        },
        "other": {
            "label": "其他口径",
            "meaning": "自定义转机时间口径",
            "consequence": "在备注中写明口径,仅留痕,求解与展示不随备注改值",
        },
    },
    "nearest_port_basis_missing": {
        "provide_store_city": {
            "label": "补充店铺城市数据",
            "meaning": "提供店铺城市与距离口径后按最近口岸规则执行",
            "consequence": "需补充数据重新上传,最近口岸规则恢复执行",
        },
        "use_home_city": {
            "label": "改用属地城市",
            "meaning": "以人员属地城市替代店铺城市计算最近口岸",
            "consequence": "按属地城市口径执行,可能与实际店铺分布不一致",
        },
        "use_connection_metric": {
            "label": "改用联程指标",
            "meaning": "以国内联程数据近似度量人员到各口岸的便利度",
            "consequence": "依赖联程数据质量,无联程数据的城市无法排序",
        },
        "other": {
            "label": "其他口径",
            "meaning": "自定义最近口岸口径",
            "consequence": "在备注中写明口径,按备注口径执行并留痕",
        },
    },
}


def gate_option_meanings(
    code: str, options: list[str]
) -> dict[str, dict[str, str]]:
    """返回门禁每个确认选项的中文说明;未定义的选项值回退为代码本身。"""
    scoped = GATE_OPTION_MEANINGS.get(str(code), {})
    meanings: dict[str, dict[str, str]] = {}
    for value in options:
        entry = scoped.get(value)
        if entry:
            meanings[value] = dict(entry)
        else:
            meanings[value] = {"label": value, "meaning": "", "consequence": ""}
    return meanings


def _preferred_gate_options(code: str, options: list[str]) -> list[str]:
    """按安全顺序排列选项，未知值保留在末尾，不能静默删除。"""
    preferred = SAFE_GATE_OPTION_ORDER.get(code)
    if not preferred:
        return options
    rank = {value: index for index, value in enumerate(preferred)}
    return sorted(options, key=lambda value: rank.get(value, len(rank)))


def _gate_options(issue: Mapping[str, Any]) -> list[str] | None:
    """返回问题可选确认值;旧报告缺少 options 时补齐门禁口径。"""
    options = issue.get("options")
    if options:
        return list(options)
    return DEFAULT_GATE_OPTIONS.get(str(issue.get("code")))


def _normalise_gate_issue(issue: dict[str, Any]) -> dict[str, Any]:
    """补齐旧报告可确认性，并把危险选项顺序调整为安全默认。"""
    code = str(issue.get("code"))
    if code in DEFAULT_GATE_OPTIONS:
        issue["confirmable"] = True
        issue.setdefault("requires_data", False)
    options = _gate_options(issue)
    if options:
        issue["options"] = _preferred_gate_options(code, options)
        issue["option_meanings"] = gate_option_meanings(code, issue["options"])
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


def _execution_config(value: ExecutionConfig | Mapping[str, Any] | None) -> ExecutionConfig | None:
    if value is None or isinstance(value, ExecutionConfig):
        return value
    if not isinstance(value, Mapping):
        return None
    known = ExecutionConfig()
    values = {key: value[key] for key in known.to_dict() if key in value}
    rank_values = values.get("rank_rule_values")
    if isinstance(rank_values, Mapping):
        values["rank_rule_values"] = tuple(sorted(rank_values.items()))
    return ExecutionConfig(**values)


def _boundary_dates(parse_result: ItineraryParseResult) -> dict[str, list[date]]:
    """日期门禁只看去程最终目的地抵达与回程目的地始发。

    中间航段服务日可能落在人员窗口外(如跨日/返程次日抵达),只作证据。
    """
    outbound_arrivals: list[date] = []
    return_departures: list[date] = []
    for itinerary in parse_result.itineraries:
        if itinerary.direction == "去程":
            outbound_arrivals.append(itinerary.final_arrival.date())
        elif itinerary.direction == "回程":
            return_departures.append(itinerary.first_departure.date())
    return {
        "outbound_final_arrival": outbound_arrivals,
        "return_origin_departure": return_departures,
    }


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
    execution_config: ExecutionConfig | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """生成结构 + 语义预检报告。"""
    context = rule_context or analyze_rules(rules_text)
    config = _execution_config(execution_config)
    if config is not None and rule_context is None:
        # 配置中的数据存在性必须同时驱动预检,避免调用方遗漏 RuleContext。
        context = replace(
            context,
            has_connection_data=bool(
                config.data_presence.get("connection_count", 0)
            ),
            has_store_city=bool(config.data_presence.get("has_store_city")),
            lcc_known=bool(config.data_presence.get("airline_lcc_known")),
            flight_batch_confirmed=config.batch_mode == "actual",
        )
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
        boundaries = _boundary_dates(parse_result)
        outbound_arrivals = boundaries["outbound_final_arrival"]
        return_departures = boundaries["return_origin_departure"]
        outbound_bad = [
            value for value in outbound_arrivals
            if value < person_min or value > person_max
        ]
        return_bad = [
            value for value in return_departures
            if value < person_min or value > person_max
        ]
        if outbound_bad or return_bad:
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
                    "行程边界日期超出人员要求窗口 "
                    f"{person_min.isoformat()}～{person_max.isoformat()}: "
                    f"去程最终抵达 {sorted({d.isoformat() for d in outbound_arrivals})}, "
                    f"回程始发 {sorted({d.isoformat() for d in return_departures})}"
                ),
                "确认修正航班日期、人员日期或采用其他明确日期口径",
                file_version=file_version,
                confirmable=True,
                options=["correct_flight_dates", "correct_person_dates", "other"],
                evidence={
                    # 保留全部服务日作证据,门禁只使用下面的行程边界日期。
                    "flight_dates": [flight_min.isoformat(), flight_max.isoformat()],
                    "person_window": [person_min.isoformat(), person_max.isoformat()],
                    "boundary_dates": {
                        "outbound_final_arrival": sorted(
                            {d.isoformat() for d in outbound_arrivals}
                        ),
                        "return_origin_departure": sorted(
                            {d.isoformat() for d in return_departures}
                        ),
                    },
                    "out_of_window": {
                        "outbound_final_arrival": sorted(
                            {d.isoformat() for d in outbound_bad}
                        ),
                        "return_origin_departure": sorted(
                            {d.isoformat() for d in return_bad}
                        ),
                    },
                },
            ))

    # ── 人员语义映射:只检查是否已提供,不替客户填值。──
    if active:
        missing_household = [
            person for person in active
            if not str(_person_attrs(person).get("户籍号") or "").strip()
        ]
        if missing_household:
            if config is not None and config.household_mode == "skip_missing_data":
                issues.append(_issue(
                    SEVERITY_INFO,
                    "person_household_skipped",
                    [{"sheet": person_sheet, "field": "出席人姓名/户籍号"}],
                    len(missing_household),
                    "无户籍/分组数据,按客户确认跳过同一户籍必须同一航班;求解使用每人员唯一技术分组",
                    config.recovery_conditions.get(
                        "household", "补充户籍号/分组ID列后恢复执行"
                    ),
                    file_version=file_version,
                    evidence={
                        "reason": config.skip_reasons.get("household"),
                        "recovery": config.recovery_conditions.get("household"),
                        "technical_group": "每人员唯一技术分组键",
                        "affected_active_persons": len(missing_household),
                    },
                ))
            else:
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
            if config is not None and config.identity_mode == "default_abo":
                issues.append(_issue(
                    SEVERITY_INFO,
                    "person_identity_defaulted",
                    [{"sheet": person_sheet, "field": "身份/性质"}],
                    len(missing_identity),
                    "身份列为空,按客户确认默认 ABO;性质未直接等同身份",
                    config.recovery_conditions.get(
                        "identity", "补充身份列后使用实际 ABO/员工值"
                    ),
                    file_version=file_version,
                    evidence={
                        "default": "ABO",
                        "reason": config.skip_reasons.get("identity"),
                        "recovery": config.recovery_conditions.get("identity"),
                    },
                ))
            else:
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
        elif config is not None and config.identity_mode == "default_abo":
            issues.append(_issue(
                SEVERITY_INFO,
                "person_identity_defaulted",
                [{"sheet": person_sheet, "field": "身份/性质"}],
                len(active),
                "身份列为空,按客户确认默认 ABO;性质未直接等同身份",
                config.recovery_conditions.get(
                    "identity", "补充身份列后使用实际 ABO/员工值"
                ),
                file_version=file_version,
                evidence={
                    "default": "ABO",
                    "reason": config.skip_reasons.get("identity"),
                    "recovery": config.recovery_conditions.get("identity"),
                },
            ))
        missing_rank = []
        for person in active:
            attrs = _person_attrs(person)
            rank = str(attrs.get("职级") or "").strip()
            if rank not in {"VIP1", "VIP2", "VIP3", "VIP4", "VIP5"}:
                missing_rank.append(person)
        if missing_rank:
            if config is not None and config.rank_mode == "raw_values":
                raw_missing = [
                    person for person in active
                    if not str(
                        _person_attrs(person).get("职级")
                        or _person_attrs(person).get("职级分类")
                        or ""
                    ).strip()
                ]
                if raw_missing:
                    issues.append(_issue(
                        SEVERITY_BLOCKING,
                        "person_rank_mapping_missing",
                        [{"sheet": person_sheet, "field": "职级分类/职级"}],
                        len(raw_missing),
                        "活跃人员缺少职级分类数据,职级规则无法执行",
                        "补充职级分类或职级列",
                        file_version=file_version,
                        requires_data=True,
                    ))
                else:
                    issues.append(_issue(
                        SEVERITY_INFO,
                        "person_rank_rule_values_applied",
                        [{"sheet": person_sheet, "field": "职级分类/职级"}],
                        len(active),
                        "职级按原始分类值执行:仅 VIP1→FC、VIP2→FCA 参与最低舱位规则,其他职级不映射 VIP",
                        config.recovery_conditions.get(
                            "rank", "如需更多职级参与规则,补充明确映射"
                        ),
                        file_version=file_version,
                        evidence={
                            "rank_rule_values": config.rank_rule_map(),
                            "other_ranks": "保持原始分类,不强制经济舱、不擅自提升商务舱",
                            "recovery": config.recovery_conditions.get("rank"),
                        },
                    ))
            else:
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
    if context.requires_connection and not context.has_connection_data:
        if config is not None and config.connection_mode == "skip_missing_data":
            issues.append(_issue(
                SEVERITY_INFO,
                "domestic_connection_skipped",
                [{"sheet": person_sheet, "field": "城市"}],
                non_port_count,
                f"规则要求国内联程,但无联程数据,{non_port_count} 名非口岸城市活跃人员不执行联程约束",
                config.recovery_conditions.get(
                    "connection", "补充国内联程数据后恢复执行"
                ),
                file_version=file_version,
                evidence={
                    "reason": config.skip_reasons.get("connection"),
                    "recovery": config.recovery_conditions.get("connection"),
                    "affected_active_persons": non_port_count,
                    "constraints_disabled": [
                        "connection_required", "avoid_backtracking"
                    ],
                },
            ))
        elif non_port_count:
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
            options=["provided_plan_only", "direct_only_no_transfer", "other"],
        ))
    if context.lcc_restriction and not context.lcc_known:
        if config is not None and config.lcc_mode == "default_non_lcc":
            issues.append(_issue(
                SEVERITY_INFO,
                "lcc_defaulted_non_lcc",
                [{"sheet": parse_result.sheet_name, "field": "航空公司"}],
                len(parse_result.pairs),
                "无廉航标识,按客户确认默认非廉航;这是默认口径,未执行真实廉航规则",
                config.recovery_conditions.get(
                    "lcc", "补充航司是否廉航后恢复廉航规则"
                ),
                file_version=file_version,
                evidence={
                    "default": "非廉航",
                    "applied_fields": ["Leg.是否廉航", "Itinerary.是否含廉航"],
                    "reason": config.skip_reasons.get("lcc"),
                    "recovery": config.recovery_conditions.get("lcc"),
                    "rule_executed": False,
                },
            ))
        else:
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
        if config is not None and config.batch_mode == "default":
            issues.append(_issue(
                SEVERITY_INFO,
                "flight_batch_defaulted",
                [{"sheet": parse_result.sheet_name, "field": "批次"}],
                len(parse_result.pairs),
                f"航班表无批次列,按客户确认默认批次 {config.batch_default};"
                "人员与航班按批次硬匹配",
                config.recovery_conditions.get(
                    "batch", "补充航班批次列后按实际值执行"
                ),
                file_version=file_version,
                evidence={
                    "default_batch": config.batch_default,
                    "applied_fields": [
                        "Leg.批次", "Itinerary.批次", "Pair.批次", "池分组"
                    ],
                    "reason": config.skip_reasons.get("batch"),
                    "recovery": config.recovery_conditions.get("batch"),
                },
            ))
        else:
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
    if context.nearest_port and (
        not context.has_store_city
        or (config is not None and config.nearest_port_mode == "skip_missing_data")
    ):
        if config is not None and config.nearest_port_mode == "skip_missing_data":
            issues.append(_issue(
                SEVERITY_INFO,
                "nearest_port_skipped",
                [{"sheet": person_sheet, "field": "店铺城市"}],
                len(active),
                "缺店铺城市/联程指标,跳过最近口岸规则;保留独立软偏好“口岸城市=属地城市”",
                config.recovery_conditions.get(
                    "nearest_port", "补充店铺城市与距离口径后恢复最近口岸"
                ),
                file_version=file_version,
                evidence={
                    "reason": config.skip_reasons.get("nearest_port"),
                    "recovery": config.recovery_conditions.get("nearest_port"),
                    "retained_soft_preference": "prefer_match:口岸城市=属地城市",
                },
            ))
        else:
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
        capacity_formula = (
            config.capacity_formula
            if config is not None
            else CAPACITY_RESERVED_PLUS_EXTRA
        )
        options = [capacity_formula]
        # 旧口径(总承运系列)2026-12-29 起不再适用且未实现,不下发为可执行选项。
        for value in ("total_only", "other"):
            if value not in options:
                options.append(value)
        issues.append(_issue(
            SEVERITY_BLOCKING,
            "capacity_basis_unconfirmed",
            [{"sheet": parse_result.sheet_name, "field": "已预订/计划追加/备注"}],
            len(parse_result.pairs),
            "可用运力口径未确认:已预订团位、计划追加机位、备注剩余公务舱及共享航段归并方式会影响求解",
            "确认可用运力公式并版本化;可用机位=已预订+计划追加,备注「剩余N个公务舱」优先,"
            "已预订与追加均空的舱位不可用;方案级已预订/追加机位不得逐航段重复扣减",
            file_version=file_version,
            confirmable=True,
            options=options,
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
            options=["solve_without_cost_objective", "provide_prices", "other"],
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

    # ── 同一物理航段总承运人数冲突:可以取最小值诊断,但不得静默放行。──
    capacity_groups: dict[str, list[Any]] = {}
    for leg in parse_result.legs:
        if leg.shared_leg_id:
            capacity_groups.setdefault(leg.shared_leg_id, []).append(leg)
    for shared_id, members in capacity_groups.items():
        if len(members) < 2:
            continue
        for cabin in ("F", "C", "Y"):
            values = {
                leg.capacities.get(cabin)
                for leg in members
                if leg.capacities.get(cabin) is not None
            }
            if len(values) <= 1:
                continue
            issues.append(_issue(
                SEVERITY_BLOCKING,
                "physical_capacity_total_conflict",
                [
                    {"sheet": parse_result.sheet_name, "row": leg.source.row,
                     "field": "总承运人数"}
                    for leg in members
                ],
                len(members),
                f"{members[0].flight_no} 同一物理航段 {cabin} 总承运人数冲突:"
                f"{sorted(values)};不得用最小值静默放行",
                "核对各来源行总承运人数,确认真实容量后重新上传",
                file_version=file_version,
                requires_data=True,
                evidence={
                    "shared_leg_id": shared_id,
                    "cabin": cabin,
                    "values": sorted(values),
                    "source_rows": [leg.source.row for leg in members],
                },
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
        "execution_config": config.to_dict() if config is not None else None,
        "config_version": config.version if config is not None else None,
        "config_fingerprint": config.fingerprint() if config is not None else None,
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