# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""新 ``机票方案`` 格式解析与统一 Leg / Itinerary / Pair 模型(阶段一)。

设计要点(见 docs/design/dual-format-flight-compatibility.md):

- 一个源行对应一个 Leg(物理航段),共享航班保留各自来源行,并通过
  ``shared_leg_id`` 归并为同一物理航段身份;
- 一个 (口岸, 序号) 生成一个 Pair,其去程/回程 Itinerary 由折返点和
  日期间隔共同决定,不能把第一次日期变化当成分界;
- 原始城市、航站楼、日期序列值和转机标注均保留,归一化只用于连续性
  与共享键判断,不覆盖原始证据。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable

FORMAT_LEGACY = "legacy_triplet"
FORMAT_ITINERARY = "itinerary_plan"
PLAN_SHEET = "机票方案"

# ── 统一模型 ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SourceRef:
    """可定位到原始工作表、行、字段的来源。"""

    sheet: str
    row: int
    field: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result = {"sheet": self.sheet, "row": self.row}
        if self.field:
            result["field"] = self.field
        return result


@dataclass
class Leg:
    """一个源行对应的物理航段。"""

    id: str
    flight_no: str
    service_date: date
    direction: str
    origin: dict[str, Any]
    destination: dict[str, Any]
    dep_time: str
    arr_time: str
    dep_datetime: datetime
    arr_datetime: datetime
    duration_raw: Any
    transfer_time_raw: Any
    flight_cycle_raw: Any
    aircraft_raw: Any
    airline_names: tuple[str, ...]
    airline_code: str | None
    capacities: dict[str, int | None]
    port: str
    plan_index: int
    source: SourceRef
    raw: dict[str, Any]
    physical_key: str = ""
    shared_leg_id: str | None = None
    shared_candidate_key: str | None = None
    batch: int | None = None
    batch_source: str = ""
    is_lcc: bool | None = None
    lcc_source: str = ""

    def to_resource(self) -> dict[str, Any]:
        attrs = {
            "航班号": self.flight_no,
            "日期": self.service_date.isoformat(),
            "方向": self.direction,
            "出发": self.origin["raw"],
            "到达": self.destination["raw"],
            "归一化出发": self.origin["city"],
            "归一化到达": self.destination["city"],
            "出发机场": self.origin["airport"],
            "到达机场": self.destination["airport"],
            "出发航站楼": self.origin["terminal"],
            "到达航站楼": self.destination["terminal"],
            "起飞": self.dep_time,
            "抵达": self.arr_time,
            "起飞时间": self.dep_time,
            "到达时间": self.arr_time,
            "飞行时长": _text_or_none(self.duration_raw),
            "飞行周期": _text_or_none(self.flight_cycle_raw),
            "机型": _text_or_none(self.aircraft_raw),
            "转机时间": _text_or_none(self.transfer_time_raw),
            "航司": self.airline_code,
            "航空公司": "\n".join(self.airline_names) or None,
            "是否廉航": self.is_lcc,
            "廉航来源": self.lcc_source or None,
            "批次": self.batch,
            "批次来源": self.batch_source or None,
            "总机位": dict(self.capacities),
            "口岸": self.port,
            "方案序号": self.plan_index,
            "共享航段ID": self.shared_leg_id,
            "共享候选键": self.shared_candidate_key,
            "物理键": self.physical_key,
            "来源工作表": self.source.sheet,
            "来源行": self.source.row,
            "原始字段": self.raw,
        }
        return {"id": self.id, "attrs": attrs}


@dataclass
class Itinerary:
    """一个去程或回程的逻辑行程,包含有序 Leg 列表。"""

    id: str
    port: str
    plan_index: int
    direction: str
    leg_ids: list[str]
    origin: str
    destination: str
    first_departure: datetime
    final_arrival: datetime
    total_minutes: int
    airline_codes: list[str]
    contains_lcc: bool | None
    capacities_by_leg: dict[str, dict[str, int | None]]
    price_totals: dict[str, float] | None
    price_complete: bool
    source_rows: list[int]
    batch: int | None = None
    batch_source: str = ""

    def to_resource(self) -> dict[str, Any]:
        attrs = {
            "行程类型": "itinerary",
            "leg_ids": list(self.leg_ids),
            "口岸": self.port,
            "方案序号": self.plan_index,
            "方向": self.direction,
            "出发": self.origin,
            "到达": self.destination,
            "始发地": self.origin,
            "目的地": self.destination,
            "日期": self.first_departure.date().isoformat(),
            "起飞": self.first_departure.strftime("%H:%M:%S"),
            "抵达": self.final_arrival.strftime("%H:%M:%S"),
            "起飞时间": self.first_departure.strftime("%H:%M:%S"),
            "到达时间": self.final_arrival.strftime("%H:%M:%S"),
            "总耗时分钟": self.total_minutes,
            "航司集合": list(self.airline_codes),
            "是否含廉航": self.contains_lcc,
            "批次": self.batch,
            "批次来源": self.batch_source or None,
            "价格完整": self.price_complete,
            "分航段机位": self.capacities_by_leg,
            "来源行": list(self.source_rows),
        }
        if self.price_complete and self.price_totals is not None:
            attrs["团队票价"] = self.price_totals
        return {"id": self.id, "attrs": attrs}


@dataclass
class Pair:
    """一个 (口岸, 序号) 对应的完整往返方案。"""

    id: str
    port: str
    index: int
    outbound_id: str
    return_id: str
    airline_names: tuple[str, ...]
    reserved: dict[str, int | None]
    extra: dict[str, int | None]
    remark: str | None
    source_rows: list[int]
    batch: int | None = None
    # 备注「剩余 N 个公务舱」的结构化值;备注为跨段合并单元格,
    # 同一值作用于该方案全部物理航段的公务舱,且优先于一切公式。
    # 2026-12-30 拍板:「已没有公务舱」等无数字售罄表述结构化取 0。
    remark_business_remaining: int | None = None

    def to_resource(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "attrs": {
                "outbound": self.outbound_id,
                "return": self.return_id,
                "口岸": self.port,
                "方案序号": self.index,
                "批次": self.batch,
                "航空公司": "\n".join(self.airline_names) or None,
                "已预订团位": dict(self.reserved),
                "计划追加机位": dict(self.extra),
                "备注": self.remark,
                "备注剩余公务舱": self.remark_business_remaining,
                "来源行": list(self.source_rows),
            },
        }


@dataclass
class ItineraryParseResult:
    """新格式解析结果与 golden manifest。"""

    sheet_name: str
    legs: list[Leg]
    itineraries: list[Itinerary]
    pairs: list[Pair]
    issues: list[dict[str, Any]] = field(default_factory=list)
    skipped_rows: list[int] = field(default_factory=list)
    hidden_rows: list[int] = field(default_factory=list)
    shared_groups: list[dict[str, Any]] = field(default_factory=list)
    terminal_conflicts: list[dict[str, Any]] = field(default_factory=list)
    source_features: dict[str, Any] = field(default_factory=dict)

    def manifest(self) -> dict[str, Any]:
        pairs = []
        for pair in self.pairs:
            outbound = next(i for i in self.itineraries if i.id == pair.outbound_id)
            returning = next(i for i in self.itineraries if i.id == pair.return_id)
            pairs.append({
                "id": pair.id,
                "port": pair.port,
                "index": pair.index,
                "outbound": {"id": outbound.id, "rows": list(outbound.source_rows)},
                "return": {"id": returning.id, "rows": list(returning.source_rows)},
                "source_rows": list(pair.source_rows),
            })
        return {
            "format": FORMAT_ITINERARY,
            "sheet": self.sheet_name,
            "counts": {
                "legs": len(self.legs),
                "itineraries": len(self.itineraries),
                "pairs": len(self.pairs),
            },
            "pairs": pairs,
            "skipped_rows": list(self.skipped_rows),
            "hidden_rows": list(self.hidden_rows),
            "shared_groups": list(self.shared_groups),
            "terminal_conflicts": list(self.terminal_conflicts),
        }

    def resource_document(
        self,
        *,
        persons: list[dict[str, Any]] | None = None,
        airlines: list[dict[str, Any]] | None = None,
        connections: list[dict[str, Any]] | None = None,
        execution_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """投影为 resources.json 结构;不在这里做活跃人员语义校验。"""
        document = {
            "version": 2,
            "resources": {
                "person": persons or [],
                "leg": [leg.to_resource() for leg in self.legs],
                "flight": [item.to_resource() for item in self.itineraries],
                "flight_pair": [pair.to_resource() for pair in self.pairs],
                "connection": connections or [],
                "airline": airlines or [],
            },
        }
        if execution_config is not None:
            document["execution_config"] = execution_config
        return document


class ItineraryParseError(ValueError):
    """新格式结构无法安全解析。"""


class ItineraryValidationError(ValueError):
    """统一模型引用不完整或方向不一致。"""


# ── 城市/机场/航站楼归一 ────────────────────────────────────────────────────

_TERMINAL_RE = re.compile(r"(?:T\d+|\d+[A-Z])$")
# (原始前缀, 归一城市, 归一机场);长前缀必须排在短前缀之前。
_AIRPORT_RULES = (
    ("北京首都", "北京", "北京首都"),
    ("上海浦东", "上海", "上海浦东"),
    ("广州白云", "广州", "广州白云"),
    ("深圳宝安", "深圳", "深圳宝安"),
    ("杭州萧山", "杭州", "杭州萧山"),
    ("巴黎戴高乐", "巴黎", "巴黎戴高乐"),
    ("阿姆斯特丹史基浦", "阿姆斯特丹", "阿姆斯特丹史基浦"),
    ("法兰克福", "法兰克福", "法兰克福"),
    ("慕尼黑", "慕尼黑", "慕尼黑"),
    ("苏黎士", "苏黎世", "苏黎世"),
    ("苏黎世", "苏黎世", "苏黎世"),
    ("阿姆斯特丹", "阿姆斯特丹", "阿姆斯特丹史基浦"),
    ("香港", "香港", "香港"),
    ("迪拜", "迪拜", "迪拜"),
    ("里斯本", "里斯本", "里斯本"),
    ("米兰", "米兰", "米兰"),
    ("罗马", "罗马", "罗马"),
    ("马德里", "马德里", "马德里"),
    ("赫尔辛基", "赫尔辛基", "赫尔辛基"),
)


def normalize_place(value: Any) -> dict[str, Any]:
    """保留原始城市/机场文本,同时给出归一城市、机场与航站楼。"""
    raw = "" if value is None else str(value).strip()
    if not raw:
        return {"raw": "", "city": "", "airport": "", "terminal": None}
    for prefix, city, airport in _AIRPORT_RULES:
        if raw.startswith(prefix):
            rest = raw[len(prefix):]
            terminal = rest or None
            return {"raw": raw, "city": city, "airport": airport, "terminal": terminal}
    match = _TERMINAL_RE.search(raw)
    if match:
        base = raw[: match.start()]
        return {"raw": raw, "city": base, "airport": base, "terminal": match.group(0)}
    return {"raw": raw, "city": raw, "airport": raw, "terminal": None}


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return str(value)


# ── 日期/时间解析 ───────────────────────────────────────────────────────────

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\+(\d+))?$")
_DURATION_RE = re.compile(r"^\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*$", re.I)


def parse_excel_date(value: Any) -> date:
    """Excel 序列值/日期/ISO 文本统一转为完整日期(含年份)。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (datetime(1899, 12, 30) + timedelta(days=float(value))).date()
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:19] if fmt.endswith("%H:%M:%S") else text[:10], fmt).date()
        except ValueError:
            continue
    raise ItineraryParseError(f"无法解析航班日期: {value!r}")


def parse_time(value: Any) -> tuple[str, int]:
    """返回 (HH:MM:SS, 跨天天数);支持 time、Excel 小数和 ``00:55+1``。"""
    if value is None:
        return "00:00:00", 0
    if isinstance(value, datetime):
        value = value.time()
    if isinstance(value, time):
        return value.strftime("%H:%M:%S"), 0
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= float(value) < 1:
        total = int(round(float(value) * 24 * 60)) % (24 * 60)
        return f"{total // 60:02d}:{total % 60:02d}:00", 0
    match = _TIME_RE.fullmatch(str(value).strip())
    if not match:
        raise ItineraryParseError(f"无法解析时间: {value!r}")
    hour, minute, second, plus = match.groups()
    if int(hour) > 23 or int(minute) > 59 or int(second or 0) > 59:
        raise ItineraryParseError(f"无法解析时间: {value!r}")
    return f"{int(hour):02d}:{int(minute):02d}:{int(second or 0):02d}", int(plus or 0)


def parse_duration_minutes(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(round(float(value) * 24 * 60))
    match = _DURATION_RE.fullmatch(str(value).strip())
    if not match or not any(match.groups()):
        return None
    hours, minutes = match.groups()
    return int(hours or 0) * 60 + int(minutes or 0)


def _combine(day: date, time_text: str, plus_days: int) -> datetime:
    parsed = datetime.strptime(time_text, "%H:%M:%S").time()
    return datetime.combine(day, parsed) + timedelta(days=plus_days)


def _digest(value: Any, length: int = 10) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:length]


# ── 格式识别 ────────────────────────────────────────────────────────────────


def detect_itinerary_plan(path: str | Path) -> str | None:
    """识别新格式;返回 sheet 名,否则返回 None。

    识别特征:``机票方案`` 具有序号、转机时间、总承运人数及双层舱位表头。
    不依赖 sheet 位置;若改名也按表头特征识别。
    """
    import openpyxl

    workbook = openpyxl.load_workbook(path, data_only=False, read_only=True)
    try:
        candidates = [PLAN_SHEET] if PLAN_SHEET in workbook.sheetnames else list(workbook.sheetnames)
        for name in candidates:
            sheet = workbook[name]
            headers = set()
            subheaders = set()
            for row in sheet.iter_rows(min_row=1, max_row=2, values_only=True):
                for value in row:
                    if value is None:
                        continue
                    text = str(value).strip()
                    headers.add(text)
                    subheaders.add(text)
            if {"序号", "转机时间", "总承运人数", "航班号", "日期"}.issubset(headers) and {
                "头等舱", "公务舱", "经济舱"
            }.issubset(subheaders):
                return name
        return None
    finally:
        workbook.close()


# ── 新格式解析 ──────────────────────────────────────────────────────────────

# 列号(1-based):A 列为空白序号列,实际字段从 B 开始。
_COL = {
    "port": 2,
    "index": 3,
    "airlines": 4,
    "origin": 5,
    "destination": 6,
    "date": 7,
    "flight_no": 8,
    "dep": 9,
    "arr": 10,
    "duration": 11,
    "transfer": 12,
    "cycle": 13,
    "aircraft": 14,
    "cap_F": 15,
    "cap_C": 16,
    "cap_Y": 17,
    "remark": 18,
    "reserved_F": 19,
    "reserved_C": 20,
    "reserved_Y": 21,
    "extra_F": 22,
    "extra_C": 23,
    "extra_Y": 24,
}
_CABINS = ("F", "C", "Y")

# 两层表头解析:父表头 → 逻辑字段;舱位子列 → F/C/Y。
_HEADER_TO_KEY = {
    "口岸": "port",
    "序号": "index",
    "航空公司": "airlines",
    "出发城市": "origin",
    "到达城市": "destination",
    "日期": "date",
    "航班号": "flight_no",
    "起飞时间": "dep",
    "抵达时间": "arr",
    "飞行时间": "duration",
    "转机时间": "transfer",
    "飞行周期": "cycle",
    "机型": "aircraft",
    "批次": "batch",
    "备注": "remark",
}
_PARENT_TO_PREFIX = {
    "总承运人数": "cap",
    "已预订团位数量": "reserved",
    "计划追加机位数量": "extra",
}
_SUBHEADER_TO_CABIN = {"头等舱": "F", "公务舱": "C", "经济舱": "Y"}


def _resolve_columns(sheet) -> dict[str, int]:
    """按两层表头解析列位置;缺失时回退到客户文件默认列。"""
    columns = dict(_COL)
    parent = None
    for col in range(1, sheet.max_column + 1):
        top = sheet.cell(1, col).value
        sub = sheet.cell(2, col).value
        top_text = str(top).strip() if top is not None else ""
        sub_text = str(sub).strip() if sub is not None else ""
        if top_text:
            parent = top_text
            if top_text in _HEADER_TO_KEY:
                columns[_HEADER_TO_KEY[top_text]] = col
            if top_text in _PARENT_TO_PREFIX and sub_text in _SUBHEADER_TO_CABIN:
                columns[f"{_PARENT_TO_PREFIX[top_text]}_{_SUBHEADER_TO_CABIN[sub_text]}"] = col
        elif parent in _PARENT_TO_PREFIX and sub_text in _SUBHEADER_TO_CABIN:
            columns[f"{_PARENT_TO_PREFIX[parent]}_{_SUBHEADER_TO_CABIN[sub_text]}"] = col
    # 批次列是可选的:有列按实际值,无列由执行配置默认 1。
    if "batch" not in columns:
        columns["batch"] = None
    return columns

# 航班号前缀到航司名称的候选表。仅用于与方案航空公司名单交叉核对;
# 未知名航司不会在此猜测。
_AIRLINE_NAME_PREFIXES = {
    "阿联酋航空": "EK",
    "法国航空": "AF",
    "中国航空": "CA",
    "中国国际航空": "CA",
    "葡萄牙航空": "TP",
    "汉莎航空": "LH",
    "东方航空": "MU",
    "中国东方航空": "MU",
    "芬兰航空": "AY",
    "瑞士航空": "LX",
    "荷兰航空": "KL",
    "海南航空": "HU",
}


def _merged_value_map(sheet) -> dict[tuple[int, int], Any]:
    values: dict[tuple[int, int], Any] = {}
    for cell_range in sheet.merged_cells.ranges:
        value = sheet.cell(cell_range.min_row, cell_range.min_col).value
        for row in range(cell_range.min_row, cell_range.max_row + 1):
            for col in range(cell_range.min_col, cell_range.max_col + 1):
                values[(row, col)] = value
    return values


def _value(sheet, merged: dict[tuple[int, int], Any], row: int, col: int) -> Any:
    if (row, col) in merged:
        return merged[(row, col)]
    return sheet.cell(row, col).value


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _split_airlines(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    return tuple(part.strip() for part in re.split(r"[\n,，;；]", str(value)) if part.strip())


# 备注「剩余 N 个公务舱」:客户确认的可用机位优先口径(2026-12-29)。
_REMARK_BUSINESS_REMAINING_RE = re.compile(r"剩余\s*(\d+)\s*个\s*公务舱")
# 备注「已没有公务舱」及同义写法(2026-12-30 客户拍板):公务舱可用数 0,
# 与「剩余 N」同属备注优先口径;备注全文含数字时不按本规则匹配。
_REMARK_BUSINESS_SOLD_OUT_RE = re.compile(r"(?:已(?:经)?)?(?:没有|无)\s*公务舱")


def _remark_business_remaining(remark: Any) -> int | None:
    """从备注文本提取公务舱可用数;无相关表述返回 None。

    - 「剩余 N 个公务舱」→ N;
    - 「已没有公务舱」「已无公务舱」「没有公务舱」→ 0(2026-12-30 客户拍板),
      仅当备注全文不含数字时生效,不与数量表述抢匹配;
    - 其他无数字表述不猜测取值。
    """
    if remark is None:
        return None
    text = str(remark)
    match = _REMARK_BUSINESS_REMAINING_RE.search(text)
    if match:
        return int(match.group(1))
    if _REMARK_BUSINESS_SOLD_OUT_RE.search(text) and not re.search(r"\d", text):
        return 0
    return None


def _candidate_prefixes(airline_names: Iterable[str]) -> set[str]:
    return {
        _AIRLINE_NAME_PREFIXES[name]
        for name in airline_names
        if name in _AIRLINE_NAME_PREFIXES
    }


def _path_returns(legs: list[Leg], origin: str) -> bool:
    if not legs:
        return False
    for previous, current in zip(legs, legs[1:]):
        if previous.destination["city"] != current.origin["city"]:
            return False
    return legs[-1].destination["city"] == origin


def split_itinerary(legs: list[Leg]) -> tuple[list[Leg], list[Leg]]:
    """按折返点 + 日期间隔拆分去回程。

    候选分界必须同时满足:
    - 前段终点与后段起点是同一归一城市;
    - 后段能连续回到始发城市;
    - 前后段均非空。

    多个候选时优先选择日期间隔最大的分界;间隔相同则选择最均衡的分界。
    这样 46165/46166/46171/46171 的跨日去程不会被第一次日期变化截断。
    """
    if len(legs) < 2:
        raise ItineraryParseError("往返方案至少需要两个航段")
    origin = legs[0].origin["city"]
    candidates: list[tuple[int, int, int]] = []
    for split_at in range(1, len(legs)):
        left = legs[:split_at]
        right = legs[split_at:]
        if left[-1].destination["city"] != right[0].origin["city"]:
            continue
        if not _path_returns(right, origin):
            continue
        gap = (right[0].service_date - left[-1].service_date).days
        balance = min(len(left), len(right))
        candidates.append((gap, balance, split_at))
    if not candidates:
        raise ItineraryParseError(
            f"无法按折返点拆分去回程: 始发={origin}, "
            f"航段={[(leg.flight_no, leg.origin['city'], leg.destination['city']) for leg in legs]}"
        )
    # 最大日期间隔 → 最均衡 → 最靠后,避免把去程中转城市误当折返点。
    _, _, split_at = max(candidates)
    return legs[:split_at], legs[split_at:]


def _physical_base(leg: Leg) -> dict[str, Any]:
    return {
        "flight_no": leg.flight_no,
        "date": leg.service_date.isoformat(),
        "origin_airport": leg.origin["airport"],
        "destination_airport": leg.destination["airport"],
        "direction": leg.direction,
        "dep": leg.dep_time,
        "arr": leg.arr_time,
    }


def _physical_signature(leg: Leg) -> dict[str, Any]:
    """不含原始航站楼的物理属性签名;用于区分航站楼差异与属性冲突。"""
    return {
        "base": _physical_base(leg),
        "aircraft": _text_or_none(leg.aircraft_raw),
        "capacities": dict(leg.capacities),
    }


def _assign_physical_identity(
    legs: list[Leg], sheet_name: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """建立共享物理航段身份;返回 (共享组结论, 航站楼冲突结论)。"""
    groups: dict[str, list[Leg]] = {}
    for leg in legs:
        base = _physical_base(leg)
        leg.physical_key = _digest(base)
        groups.setdefault(leg.physical_key, []).append(leg)

    shared_groups: list[dict[str, Any]] = []
    terminal_conflicts: list[dict[str, Any]] = []
    for key, members in groups.items():
        if len(members) == 1:
            leg = members[0]
            leg.shared_leg_id = f"PLEG-{leg.flight_no}-{leg.service_date:%Y%m%d}-{key[:6]}"
            continue
        canonical_id = f"PLEG-{members[0].flight_no}-{members[0].service_date:%Y%m%d}-{key[:6]}"
        signatures: dict[str, list[Leg]] = {}
        for leg in members:
            signatures.setdefault(_digest(_physical_signature(leg)), []).append(leg)
        terminal_variants = {
            (leg.origin["terminal"], leg.destination["terminal"]) for leg in members
        }
        if len(signatures) > 1:
            for leg in members:
                leg.shared_leg_id = f"{canonical_id}-r{leg.source.row}"
            terminal_conflicts.append({
                "sheet": sheet_name,
                "flight_no": members[0].flight_no,
                "candidate_key": key,
                "source_rows": [leg.source.row for leg in members],
                "ports": [leg.port for leg in members],
                "status": "attribute_conflict",
            })
            continue
        if len(terminal_variants) == 1:
            for leg in members:
                leg.shared_leg_id = canonical_id
            shared_groups.append({
                "sheet": sheet_name,
                "flight_no": members[0].flight_no,
                "shared_leg_id": canonical_id,
                "source_rows": [leg.source.row for leg in members],
                "ports": [leg.port for leg in members],
                "status": "consistent",
            })
            continue
        # 物理属性一致但航站楼不同(AF1025):确认前不自动归并。
        for leg in members:
            terminal = leg.destination["terminal"] or leg.origin["terminal"] or "UNKNOWN"
            leg.shared_candidate_key = key
            leg.shared_leg_id = f"{canonical_id}-{terminal}"
        terminal_conflicts.append({
            "sheet": sheet_name,
            "flight_no": members[0].flight_no,
            "candidate_key": key,
            "source_rows": [leg.source.row for leg in members],
            "ports": [leg.port for leg in members],
            "origin_terminals": [leg.origin["terminal"] for leg in members],
            "destination_terminals": [leg.destination["terminal"] for leg in members],
            "status": "unconfirmed",
        })
    return shared_groups, terminal_conflicts


def parse_itinerary_workbook(
    path: str | Path,
    *,
    sheet_name: str | None = None,
    file_version: str | None = None,
) -> ItineraryParseResult:
    """解析新格式航班工作簿。"""
    import openpyxl

    workbook = openpyxl.load_workbook(path, data_only=False)
    try:
        sheet_name = sheet_name or detect_itinerary_plan(path) or PLAN_SHEET
        if sheet_name not in workbook.sheetnames:
            raise ItineraryParseError(f"工作簿缺少 {sheet_name!r} sheet")
        sheet = workbook[sheet_name]
        merged = _merged_value_map(sheet)
        columns = _resolve_columns(sheet)

        legs: list[Leg] = []
        skipped_rows: list[int] = []
        hidden_rows: list[int] = []
        issues: list[dict[str, Any]] = []
        current_port: str | None = None
        current_index: int | None = None
        current_airlines: tuple[str, ...] = ()
        current_remark: str | None = None
        current_reserved = {cabin: None for cabin in _CABINS}
        current_extra = {cabin: None for cabin in _CABINS}
        has_batch_column = columns.get("batch") is not None
        current_batch: int | None = 1 if not has_batch_column else None
        current_batch_source = (
            "默认批次 1(源表无批次列)" if not has_batch_column else "批次列"
        )

        for row in range(3, sheet.max_row + 1):
            if sheet.row_dimensions[row].hidden:
                # 口径(2026-12-28 拍板):隐藏行整行不参与计算。跳过时不读取
                # 方案级字段,口岸/序号归属不会因隐藏块内的方案起始行而错位。
                hidden_rows.append(row)
                continue
            actual_index = sheet.cell(row, columns["index"]).value
            if actual_index is not None:
                # 新方案开始:方案级字段只在这里重置,后续行向前继承。
                current_index = _int_or_none(actual_index)
                current_port = _text_or_none(_value(sheet, merged, row, columns["port"]))
                current_airlines = _split_airlines(
                    _value(sheet, merged, row, columns["airlines"])
                )
                current_remark = _text_or_none(_value(sheet, merged, row, columns["remark"]))
                if has_batch_column:
                    parsed_batch = _int_or_none(
                        _value(sheet, merged, row, columns["batch"])
                    )
                    if parsed_batch is not None:
                        current_batch = parsed_batch
                        current_batch_source = "批次列"
                    else:
                        current_batch = 1
                        current_batch_source = "默认批次 1(批次列空白)"
                current_reserved = {
                    cabin: _int_or_none(_value(sheet, merged, row, columns[f"reserved_{cabin}"]))
                    for cabin in _CABINS
                }
                current_extra = {
                    cabin: _int_or_none(_value(sheet, merged, row, columns[f"extra_{cabin}"]))
                    for cabin in _CABINS
                }
            elif current_index is None:
                port_value = _text_or_none(_value(sheet, merged, row, columns["port"]))
                if port_value:
                    current_port = port_value

            flight_no = _text_or_none(_value(sheet, merged, row, columns["flight_no"]))
            if not flight_no:
                # 空行或第 76 行这类只有汇总公式的行。
                if any(
                    sheet.cell(row, col).value is not None
                    for col in range(2, 25)
                ):
                    skipped_rows.append(row)
                continue

            if current_index is None or not current_port:
                raise ItineraryParseError(
                    f"{sheet_name}!{row}: 航班 {flight_no} 缺少口岸或序号"
                )

            service_date = parse_excel_date(_value(sheet, merged, row, columns["date"]))
            dep_time, dep_plus = parse_time(_value(sheet, merged, row, columns["dep"]))
            arr_time, arr_plus = parse_time(_value(sheet, merged, row, columns["arr"]))
            origin = normalize_place(_value(sheet, merged, row, columns["origin"]))
            destination = normalize_place(_value(sheet, merged, row, columns["destination"]))
            capacities = {
                cabin: _int_or_none(_value(sheet, merged, row, columns[f"cap_{cabin}"]))
                for cabin in _CABINS
            }
            raw = {
                key: _json_safe(_value(sheet, merged, row, col))
                for key, col in columns.items()
                if col is not None
                and key not in {"index", "airlines", "remark", "reserved_F", "reserved_C",
                               "reserved_Y", "extra_F", "extra_C", "extra_Y"}
            }
            airline_code = re.match(r"^([A-Za-z]{2})", flight_no)
            airline_code = airline_code.group(1).upper() if airline_code else None
            leg = Leg(
                id=f"LEG-{flight_no}-{service_date:%Y%m%d}-r{row}",
                flight_no=flight_no,
                service_date=service_date,
                direction="",  # 拆分后回填
                origin=origin,
                destination=destination,
                dep_time=dep_time,
                arr_time=arr_time,
                dep_datetime=_combine(service_date, dep_time, dep_plus),
                arr_datetime=_combine(service_date, arr_time, arr_plus),
                duration_raw=_value(sheet, merged, row, columns["duration"]),
                transfer_time_raw=_value(sheet, merged, row, columns["transfer"]),
                flight_cycle_raw=_value(sheet, merged, row, columns["cycle"]),
                aircraft_raw=_value(sheet, merged, row, columns["aircraft"]),
                airline_names=current_airlines,
                airline_code=airline_code,
                capacities=capacities,
                port=current_port,
                plan_index=current_index,
                source=SourceRef(sheet_name, row, "航班号"),
                raw=raw,
                batch=current_batch,
                batch_source=current_batch_source,
            )
            if any(value is None for value in capacities.values()):
                issues.append({
                    "severity": "warning",
                    "code": "capacity_missing",
                    "source": [SourceRef(sheet_name, row, "总承运人数").to_dict()],
                    "affected": 1,
                    "message": f"{flight_no} 第 {row} 行存在缺失舱位机位",
                    "resolution": "补齐 F/C/Y 总承运人数;不得按 0 处理",
                })
            legs.append(leg)

        if not legs:
            raise ItineraryParseError(f"{sheet_name} 未解析到任何航班行")

        groups: dict[tuple[str, int], list[Leg]] = {}
        for leg in legs:
            groups.setdefault((leg.port, leg.plan_index), []).append(leg)

        itineraries: list[Itinerary] = []
        pairs: list[Pair] = []
        for (port, index), members in groups.items():
            members.sort(key=lambda leg: leg.source.row)
            try:
                outbound_legs, return_legs = split_itinerary(members)
            except ItineraryParseError as exc:
                issues.append({
                    "severity": "blocking",
                    "code": "itinerary_split_failed",
                    "source": [
                        {"sheet": sheet_name, "row": leg.source.row, "field": "航班号"}
                        for leg in members
                    ],
                    "affected": 1,
                    "message": f"{port} {index} 去回程无法唯一拆分: {exc}",
                    "resolution": "补充折返点或修正航段顺序/日期",
                })
                continue
            pair_id = f"PAIR-{port}-{index}"
            outbound_id = f"IT-{port}-{index}-去"
            return_id = f"IT-{port}-{index}-回"
            for direction, selected in (("去程", outbound_legs), ("回程", return_legs)):
                for leg in selected:
                    leg.direction = direction
                itinerary = _build_itinerary(
                    outbound_id if direction == "去程" else return_id,
                    port,
                    index,
                    direction,
                    selected,
                )
                itineraries.append(itinerary)
            pairs.append(Pair(
                id=pair_id,
                port=port,
                index=index,
                outbound_id=outbound_id,
                return_id=return_id,
                airline_names=members[0].airline_names,
                reserved={
                    cabin: _int_or_none(
                        _value(sheet, merged, members[0].source.row, columns[f"reserved_{cabin}"])
                    )
                    for cabin in _CABINS
                },
                extra={
                    cabin: _int_or_none(
                        _value(sheet, merged, members[0].source.row, columns[f"extra_{cabin}"])
                    )
                    for cabin in _CABINS
                },
                remark=_text_or_none(
                    _value(sheet, merged, members[0].source.row, columns["remark"])
                ),
                source_rows=[leg.source.row for leg in members],
                batch=members[0].batch,
                remark_business_remaining=_remark_business_remaining(
                    _text_or_none(
                        _value(sheet, merged, members[0].source.row, columns["remark"])
                    )
                ),
            ))

        shared_groups, terminal_conflicts = _assign_physical_identity(legs, sheet_name)
        issues.extend(
            _hidden_row_issues(sheet, merged, columns, sheet_name, hidden_rows)
        )
        issues.extend(_transfer_time_issues(sheet_name, itineraries, legs))
        issues.extend(_airline_consistency_issues(sheet_name, legs))
        issues.extend(_shared_identity_issues(shared_groups, terminal_conflicts))
        issues.extend(_continuity_issues(sheet_name, itineraries, legs))
        issues.sort(key=lambda item: (item["severity"] != "blocking", item["code"]))

        result = ItineraryParseResult(
            sheet_name=sheet_name,
            legs=legs,
            itineraries=itineraries,
            pairs=pairs,
            issues=issues,
            skipped_rows=skipped_rows,
            hidden_rows=hidden_rows,
            shared_groups=shared_groups,
            terminal_conflicts=terminal_conflicts,
            source_features={
                "has_batch_column": has_batch_column,
                "batch_default": None if has_batch_column else 1,
            },
        )
        validate_itinerary_references(result)
        return result
    finally:
        workbook.close()


def _build_itinerary(
    itinerary_id: str,
    port: str,
    index: int,
    direction: str,
    legs: list[Leg],
) -> Itinerary:
    first = legs[0]
    last = legs[-1]
    total_minutes = int((last.arr_datetime - first.dep_datetime).total_seconds() // 60)
    airline_codes = []
    for leg in legs:
        if leg.airline_code and leg.airline_code not in airline_codes:
            airline_codes.append(leg.airline_code)
    return Itinerary(
        id=itinerary_id,
        port=port,
        plan_index=index,
        direction=direction,
        leg_ids=[leg.id for leg in legs],
        origin=first.origin["city"],
        destination=last.destination["city"],
        first_departure=first.dep_datetime,
        final_arrival=last.arr_datetime,
        total_minutes=total_minutes,
        airline_codes=airline_codes,
        contains_lcc=None,  # 航司廉航属性未知,不得默认 False
        capacities_by_leg={leg.id: dict(leg.capacities) for leg in legs},
        price_totals=None,  # 新文件无票价/税费,不得按 0 计
        price_complete=False,
        source_rows=[leg.source.row for leg in legs],
        batch=first.batch,
        batch_source=first.batch_source,
    )


def _transfer_time_issues(
    sheet_name: str,
    itineraries: list[Itinerary],
    legs: list[Leg],
) -> list[dict[str, Any]]:
    by_id = {leg.id: leg for leg in legs}
    issues = []
    for itinerary in itineraries:
        for previous_id, next_id in zip(itinerary.leg_ids, itinerary.leg_ids[1:]):
            previous = by_id[previous_id]
            following = by_id[next_id]
            annotated = parse_duration_minutes(previous.transfer_time_raw)
            if annotated is None:
                continue
            actual = int(
                (following.dep_datetime - previous.arr_datetime).total_seconds() // 60
            )
            if annotated == actual:
                continue
            issues.append({
                "severity": "warning",
                "code": "transfer_time_mismatch",
                "source": [{
                    "sheet": sheet_name,
                    "row": previous.source.row,
                    "field": "转机时间",
                }],
                "affected": 1,
                "message": (
                    f"{itinerary.port} {itinerary.plan_index} "
                    f"{previous.flight_no}→{following.flight_no} 转机时间标注 "
                    f"{_text_or_none(previous.transfer_time_raw)},时刻差 {actual // 60}h{actual % 60:02d}"
                ),
                "resolution": "确认采用文件标注值还是航班时刻差;确认前保留原始标注,不自动改值",
                "evidence": {
                    "port": itinerary.port,
                    "plan_index": itinerary.plan_index,
                    "direction": itinerary.direction,
                    "previous_flight": previous.flight_no,
                    "next_flight": following.flight_no,
                    "annotated": _text_or_none(previous.transfer_time_raw),
                    "annotated_minutes": annotated,
                    "actual_minutes": actual,
                    "previous_arrival": previous.arr_datetime.isoformat(),
                    "next_departure": following.dep_datetime.isoformat(),
                },
            })
    return issues


def _airline_consistency_issues(sheet_name: str, legs: list[Leg]) -> list[dict[str, Any]]:
    issues = []
    for leg in legs:
        candidates = _candidate_prefixes(leg.airline_names)
        if not candidates or not leg.airline_code:
            continue
        if leg.airline_code not in candidates:
            issues.append({
                "severity": "blocking",
                "code": "airline_prefix_mismatch",
                "source": [{
                    "sheet": sheet_name,
                    "row": leg.source.row,
                    "field": "航空公司",
                }],
                "affected": 1,
                "message": (
                    f"{leg.flight_no} 的前缀 {leg.airline_code} 不在方案航空公司 "
                    f"{list(leg.airline_names)} 的候选代码 {sorted(candidates)} 中"
                ),
                "resolution": "确认实际承运航司;不得按航班号前缀猜测",
            })
    return issues


def _hidden_row_issues(
    sheet,
    merged: dict[tuple[int, int], Any],
    columns: dict[str, int],
    sheet_name: str,
    hidden_rows: list[int],
) -> list[dict[str, Any]]:
    """为被排除的隐藏行生成 info 级留痕(无需确认、不拦流程)。

    按 (口岸, 序号) 把连续隐藏行归并为方案组;合并单元格的口岸/序号
    通过 merged 映射读取,组内空行(如分隔行)向前继承当前组。
    """
    if not hidden_rows:
        return []
    groups: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for row in hidden_rows:
        port = _text_or_none(_value(sheet, merged, row, columns["port"]))
        index = _int_or_none(_value(sheet, merged, row, columns["index"]))
        if current is None or (port and port != current["port"]) or (
            index is not None and index != current["index"]
        ):
            current = {
                "port": port or (current["port"] if current else None),
                "index": index if index is not None else (current["index"] if current else None),
                "rows": [],
                "flight_nos": [],
            }
            groups.append(current)
        current["rows"].append(row)
        flight_no = _text_or_none(_value(sheet, merged, row, columns["flight_no"]))
        if flight_no:
            current["flight_nos"].append(flight_no)

    issues: list[dict[str, Any]] = []
    for group in groups:
        rows = group["rows"]
        label = (
            f"{group['port']} 方案{group['index']}"
            if group["port"] and group["index"] is not None
            else f"第 {rows[0]}-{rows[-1]} 行"
        )
        issues.append({
            "severity": "info",
            "code": "hidden_rows_excluded",
            "source": [
                {"sheet": sheet_name, "row": row, "field": "航班号"} for row in rows
            ],
            "affected": len(rows),
            "message": (
                f"{label} 位于隐藏行({rows[0]}-{rows[-1]}),已按口径排除,"
                f"不参与资源、预检与求解"
            ),
            "resolution": "无需确认;如需参与计算,取消隐藏后重新上传",
            "evidence": {
                "sheet": sheet_name,
                "port": group["port"],
                "plan_index": group["index"],
                "rows": rows,
                "flight_nos": group["flight_nos"],
            },
        })
    return issues


def _shared_identity_issues(
    shared_groups: list[dict[str, Any]],
    terminal_conflicts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    issues = []
    for group in shared_groups:
        issues.append({
            "severity": "info",
            "code": "shared_leg_consistent",
            "source": [
                {"sheet": group.get("sheet", PLAN_SHEET), "row": row, "field": "航班号"}
                for row in group["source_rows"]
            ],
            "affected": len(group["source_rows"]),
            "message": (
                f"{group['flight_no']} 原始字段一致,归并为共享物理航段 "
                f"{group['shared_leg_id']}"
            ),
            "resolution": "无需确认;容量阶段按一次物理运力计算",
            "evidence": group,
        })
    for conflict in terminal_conflicts:
        if conflict["status"] == "attribute_conflict":
            issues.append({
                "severity": "blocking",
                "code": "shared_leg_attribute_conflict",
                "source": [
                    {"sheet": conflict.get("sheet", PLAN_SHEET), "row": row, "field": "航班号"}
                    for row in conflict["source_rows"]
                ],
                "affected": len(conflict["source_rows"]),
                "message": f"{conflict['flight_no']} 同物理键但属性不一致,未自动归并",
                "resolution": "核对机位、时刻、航空公司等原始字段后重新上传",
                "evidence": conflict,
            })
            continue
        issues.append({
            "severity": "blocking",
            "code": "shared_leg_terminal_conflict",
            "source": [
                {"sheet": conflict.get("sheet", PLAN_SHEET), "row": row, "field": "到达城市"}
                for row in conflict["source_rows"]
            ],
            "affected": len(conflict["source_rows"]),
            "message": (
                f"{conflict['flight_no']} 同一物理候选键但航站楼不同:"
                f"{conflict.get('destination_terminals')},确认前不自动归并"
            ),
            "resolution": "确认是否为同一机场/同一物理航班;确认后保留两个来源行及原始航站楼证据",
            "evidence": conflict,
            "confirmable": True,
            "options": ["same_physical_flight", "different_physical_flights"],
        })
    return issues


def _continuity_issues(
    sheet_name: str,
    itineraries: list[Itinerary],
    legs: list[Leg],
) -> list[dict[str, Any]]:
    by_id = {leg.id: leg for leg in legs}
    issues = []
    for itinerary in itineraries:
        selected = [by_id[leg_id] for leg_id in itinerary.leg_ids]
        for previous, current in zip(selected, selected[1:]):
            if previous.destination["city"] != current.origin["city"]:
                issues.append({
                    "severity": "blocking",
                    "code": "leg_city_discontinuity",
                    "source": [
                        {"sheet": sheet_name, "row": previous.source.row, "field": "到达城市"},
                        {"sheet": sheet_name, "row": current.source.row, "field": "出发城市"},
                    ],
                    "affected": 1,
                    "message": (
                        f"{previous.flight_no} 抵达 {previous.destination['raw']} 与 "
                        f"{current.flight_no} 出发 {current.origin['raw']} 不连续"
                    ),
                    "resolution": "补充城市别名或修正航段城市",
                })
    return issues


def validate_itinerary_references(result: ItineraryParseResult) -> None:
    """校验 leg_ids / Pair 引用、方向与顺序,防止悬空引用。"""
    leg_ids = [leg.id for leg in result.legs]
    if len(leg_ids) != len(set(leg_ids)):
        raise ItineraryValidationError("leg id 重复")
    leg_by_id = {leg.id: leg for leg in result.legs}
    itinerary_ids = {item.id for item in result.itineraries}
    for itinerary in result.itineraries:
        if not itinerary.leg_ids:
            raise ItineraryValidationError(f"{itinerary.id}: leg_ids 不能为空")
        previous_row = 0
        for leg_id in itinerary.leg_ids:
            if leg_id not in leg_by_id:
                raise ItineraryValidationError(f"{itinerary.id}: 引用不存在的 leg {leg_id}")
            leg = leg_by_id[leg_id]
            if leg.direction != itinerary.direction:
                raise ItineraryValidationError(
                    f"{itinerary.id}: leg {leg_id} 方向 {leg.direction} 不一致"
                )
            if leg.source.row <= previous_row:
                raise ItineraryValidationError(f"{itinerary.id}: leg 顺序与源行不一致")
            previous_row = leg.source.row
    for pair in result.pairs:
        if pair.outbound_id not in itinerary_ids:
            raise ItineraryValidationError(f"{pair.id}: 去程 Itinerary 不存在")
        if pair.return_id not in itinerary_ids:
            raise ItineraryValidationError(f"{pair.id}: 回程 Itinerary 不存在")
        outbound = next(item for item in result.itineraries if item.id == pair.outbound_id)
        returning = next(item for item in result.itineraries if item.id == pair.return_id)
        if outbound.direction != "去程" or returning.direction != "回程":
            raise ItineraryValidationError(f"{pair.id}: 去回程方向错误")


def build_airline_resources(result: ItineraryParseResult) -> list[dict[str, Any]]:
    """从方案航司名单生成候选航司资源;廉航属性保持未知。"""
    names: dict[str, str] = {}
    for pair in result.pairs:
        for name in pair.airline_names:
            code = _AIRLINE_NAME_PREFIXES.get(name)
            if code:
                names.setdefault(code, name)
    resources = []
    for code, name in sorted(names.items()):
        resources.append({
            "id": code,
            "attrs": {
                "名称": name,
                "是否廉航": None,
                "is_lcc": None,
                "状态": "待确认",
            },
        })
    return resources


def compute_file_version(*paths: str | Path, salt: str = "") -> str:
    digest = hashlib.sha256()
    if salt:
        digest.update(salt.encode("utf-8"))
    for path in paths:
        digest.update(Path(path).read_bytes())
    return digest.hexdigest()[:16]