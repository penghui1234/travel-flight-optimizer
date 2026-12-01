# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""航班领域包(设计 v3 §4.6,阶段 3):航班特异内容的唯一事实源。

本模块为纯搬运式抽象:以下内容的取值与行为均从内核逐字搬入,对外行为不变
(296 个既有测试守住):

- 资源 schema 具体化(自 ``resource_schema.py``):资源种类清单、人员/航班/
  航班对/联程的字段校验、活跃人员必填校验、航班对引用校验;
- 舱位体系(自 ``resources.py``):舱位清单/次序、申请舱位到可坐舱位的默认
  映射(可降舱不可升舱)、可乘坐舱位合法取值;
- 单元构建参数(自 ``resources.py``):按 户籍号 聚合分配单元;
- 适用人口径(自 ``resources.py``):出席意向=出席 且 国际交通=公司安排;
- 模板槽位取值域(自 ``rule_templates.py``):方向/舱位/偏好模式/模板默认
  舱位映射;
- 适用人群选项(自 ``web/rule_platform.py`` 的 POPULATIONS);
- UI 文案键(自 ``web/templates`` 的上传表单与资源审核页文案)。

字段校验函数直接复用内核 ``resource_schema`` 的通用原语(_text/_number 等),
错误措辞与原实现逐字节一致;内核只保留「资源 = {type, id, attrs}」的抽象与
通用校验,具体字段知识全部集中在本包。
"""

from __future__ import annotations

from typing import Any

from ..domain_pack import DomainPack, FieldInfo
from ..resource_schema import _attrs, _fail, _map_number, _number, _text, _time_text

# ── 资源 schema 具体化(自内核 resource_schema.py 搬入,逐字) ──────────────────

RESOURCE_KEYS = ("person", "flight", "flight_pair", "connection", "airline")
_FLIGHT_REQUIRED = ("口岸", "方向", "总机位", "是否廉航", "团队票价", "税费", "起飞", "抵达")
_TEXT_FIELDS = {
    "航司", "航司类型", "口岸", "方向", "日期", "出发", "到达", "起飞",
    "抵达", "飞行时长", "机型", "机上餐食", "出发地", "目的地", "起飞时间",
    "到达时间", "可乘坐舱位", "属地城市", "城市群", "性质", "出席意向",
    "国际交通", "餐食", "职级", "身份", "身份备注", "规定抵达日", "规定离开日",
}
_CABINS = ("F", "C", "Y")


def _normalize_person(item: Any, index: int) -> dict[str, Any]:
    resource_id, attrs = _attrs(item, f"resources.person[{index}]")
    for key in _TEXT_FIELDS:
        if key in attrs:
            attrs[key] = _text(attrs[key], f"resources.person[{index}].attrs.{key}")
    if "批次" in attrs and attrs["批次"] is not None:
        attrs["批次"] = _number(attrs["批次"], f"resources.person[{index}].attrs.批次", integer=True)
    if "出境口岸" in attrs and attrs["出境口岸"] is not None:
        attrs["出境口岸"] = _number(attrs["出境口岸"], f"resources.person[{index}].attrs.出境口岸", integer=True)
    return {"id": resource_id, "attrs": attrs}


def _normalize_flight(item: Any, index: int) -> dict[str, Any]:
    resource_id, attrs = _attrs(item, f"resources.flight[{index}]")
    for key in _FLIGHT_REQUIRED:
        if key not in attrs:
            _fail(f"resources.flight[{index}].attrs.{key}", "字段缺失")
    for key in _TEXT_FIELDS:
        if key in attrs:
            attrs[key] = _text(attrs[key], f"resources.flight[{index}].attrs.{key}")
    for key in ("起飞", "抵达", "起飞时间", "到达时间"):
        if key in attrs:
            attrs[key] = _time_text(attrs[key], f"resources.flight[{index}].attrs.{key}")
    for key in ("起飞", "抵达"):
        if not attrs.get(key):
            _fail(f"resources.flight[{index}].attrs.{key}", "航班匹配必须填写")
    if attrs.get("方向") not in {"去程", "回程"}:
        _fail(f"resources.flight[{index}].attrs.方向", "只能是 去程 或 回程")
    attrs["口岸"] = _text(attrs.get("口岸"), f"resources.flight[{index}].attrs.口岸", required=True)
    attrs["总机位"] = _map_number(attrs["总机位"], f"resources.flight[{index}].attrs.总机位", integer=True)
    attrs["团队票价"] = _map_number(attrs["团队票价"], f"resources.flight[{index}].attrs.团队票价", integer=False)
    attrs["税费"] = _number(attrs["税费"], f"resources.flight[{index}].attrs.税费")
    if "批次" in attrs and attrs["批次"] is not None:
        attrs["批次"] = _number(attrs["批次"], f"resources.flight[{index}].attrs.批次", integer=True)
    if not isinstance(attrs["是否廉航"], bool):
        _fail(f"resources.flight[{index}].attrs.是否廉航", "必须是布尔值")
    return {"id": resource_id, "attrs": attrs}


def _normalize_pair(item: Any, index: int) -> dict[str, Any]:
    path = f"resources.flight_pair[{index}]"
    if not isinstance(item, dict):
        _fail(path, "必须是对象")
    resource_id = _text(item.get("id"), f"{path}.id", required=True)
    attrs = item.get("attrs")
    if attrs is None:
        attrs = {key: item.get(key) for key in ("outbound", "return")}
    if not isinstance(attrs, dict):
        _fail(f"{path}.attrs", "必须是对象")
    outbound = _text(attrs.get("outbound"), f"{path}.attrs.outbound", required=True)
    returning = _text(attrs.get("return"), f"{path}.attrs.return", required=True)
    return {"id": resource_id, "attrs": {"outbound": outbound, "return": returning}}


def _normalize_generic(item: Any, resource_type: str, index: int) -> dict[str, Any]:
    resource_id, attrs = _attrs(item, f"resources.{resource_type}[{index}]")
    if resource_type == "connection":
        for key in ("出发", "口岸", "联程方式", "工具", "班次", "备注"):
            if key in attrs:
                attrs[key] = _text(attrs[key], f"resources.connection[{index}].attrs.{key}")
        for key in ("耗时", "价格"):
            if key in attrs and attrs[key] is not None:
                attrs[key] = _number(attrs[key], f"resources.connection[{index}].attrs.{key}")
        if "是否倒飞" in attrs and attrs["是否倒飞"] is not None and not isinstance(attrs["是否倒飞"], bool):
            _fail(f"resources.connection[{index}].attrs.是否倒飞", "必须是布尔值")
    return {"id": resource_id, "attrs": attrs}


def _normalize_item(resource_type: str, item: Any, index: int) -> dict[str, Any]:
    """DomainPack.normalize_item:按资源类型分派到航班域的字段校验。"""
    if resource_type == "person":
        return _normalize_person(item, index)
    if resource_type == "flight":
        return _normalize_flight(item, index)
    if resource_type == "flight_pair":
        return _normalize_pair(item, index)
    return _normalize_generic(item, resource_type, index)


# ── 文档级校验(活跃人员必填、航班对引用、活跃人口径) ──────────────────────────

# 适用(活跃)人口径:出席意向=出席 且 国际交通=公司安排(自 resources.py
# filter_active_persons 搬入;must_attend 约束的结构层语义)。
_ACTIVE_FILTER = {"出席意向": "出席", "国际交通": "公司安排"}

# 可乘坐舱位合法取值(资源等级选项;自 _validate_active_people 搬入)。
_CABIN_OPTIONS = ("F", "C", "Y", "头等舱", "头等", "商务舱", "商务", "经济舱", "经济")


def _validate_active_people(persons: list[dict[str, Any]]) -> None:
    required = ("户籍号", "可乘坐舱位", "属地城市", "城市群", "身份")
    for index, person in enumerate(persons):
        attrs = person["attrs"]
        if any(attrs.get(key) != value for key, value in _ACTIVE_FILTER.items()):
            continue
        for key in required:
            if not isinstance(attrs.get(key), str) or not attrs[key].strip():
                _fail(f"resources.person[{index}].attrs.{key}", "活跃人员必须填写")
        if attrs["可乘坐舱位"] not in _CABIN_OPTIONS:
            _fail(f"resources.person[{index}].attrs.可乘坐舱位", "不是支持的舱位")


def _validate_document(normalized: dict[str, list[dict[str, Any]]]) -> None:
    """DomainPack.validate_document:航班域跨资源校验(与原内核尾部逐字一致)。"""
    _validate_active_people(normalized["person"])
    flight_ids = {item["id"] for item in normalized["flight"]}
    for index, pair in enumerate(normalized["flight_pair"]):
        attrs = pair["attrs"]
        if attrs["outbound"] not in flight_ids:
            _fail(f"resources.flight_pair[{index}].attrs.outbound", "引用的航班不存在")
        if attrs["return"] not in flight_ids:
            _fail(f"resources.flight_pair[{index}].attrs.return", "引用的航班不存在")
    active_count = sum(
        1 for person in normalized["person"]
        if all(person["attrs"].get(key) == value for key, value in _ACTIVE_FILTER.items())
    )
    if active_count and not normalized["flight_pair"]:
        _fail("resources.flight_pair", "存在活跃人员时不能没有航班对")


# ── 舱位体系(自 resources.py 搬入:可降舱不可升舱) ────────────────────────────

_CABIN_ORDER = {"F": 0, "C": 1, "Y": 2}
_DEFAULT_CABIN_MAPPING = {
    "头等舱": ["F", "C", "Y"],
    "头等": ["F", "C", "Y"],
    "F": ["F", "C", "Y"],
    "商务舱": ["C", "Y"],
    "商务": ["C", "Y"],
    "C": ["C", "Y"],
    "经济舱": ["Y"],
    "经济": ["Y"],
    "Y": ["Y"],
}

# ── 模板槽位取值域(自 rule_templates.py 搬入) ────────────────────────────────
# 注意:模板默认舱位映射(3 键)与资源层默认映射(9 键)是两个不同事实,
# 前者是 eligibility_mapping 模板槽位的表单默认值,后者是 allowed_cabins 的
# 解析默认值,不可合并。
_SLOT_DOMAINS = {
    "cabins": _CABINS,
    "directions": ("去程", "回程"),
    "group_by_city": ("属地城市", "城市群"),
    "prefer_modes": ("口岸城市=属地城市", "同属地城市尽量同航班"),
    "cabin_mapping": {
        "头等舱": ["F", "C", "Y"],
        "商务舱": ["C", "Y"],
        "经济舱": ["Y"],
    },
}

# ── 字段字典(适用人群/指标字段/资源等级选项的事实源) ──────────────────────────

_FIELD_DICTIONARY = {
    # person
    "姓名": FieldInfo("person", "text", "出席人姓名"),
    "身份": FieldInfo("person", "text", "人员身份", ("ABO", "员工")),
    "职级": FieldInfo("person", "text", "职级分类(VIP1–VIP5)"),
    "出席意向": FieldInfo("person", "text", "适用人群口径之一", ("出席", "不出席")),
    "国际交通": FieldInfo("person", "text", "适用人群口径之一", ("公司安排", "自行安排")),
    "可乘坐舱位": FieldInfo("person", "text", "资源等级申请", _CABIN_OPTIONS),
    "户籍号": FieldInfo("person", "text", "单元构建分组键"),
    "属地城市": FieldInfo("person", "text", "人员属地城市"),
    "城市群": FieldInfo("person", "text", "属地城市所属城市群"),
    "批次": FieldInfo("person", "integer", "出行批次"),
    # flight
    "口岸": FieldInfo("flight", "text", "出境口岸(航班与联程的连接点)"),
    "方向": FieldInfo("flight", "text", "航班方向", ("去程", "回程")),
    "总机位": FieldInfo("flight", "map_number", "分舱位机位数(F/C/Y)"),
    "团队票价": FieldInfo("flight", "map_number", "分舱位团队票价(F/C/Y)"),
    "税费": FieldInfo("flight", "number", "单人税费"),
    "是否廉航": FieldInfo("flight", "boolean", "是否廉价航空"),
    "起飞": FieldInfo("flight", "time", "起飞时间(HH:MM)"),
    "抵达": FieldInfo("flight", "time", "抵达时间(HH:MM,可带 +N 跨日)"),
    # flight_pair
    "outbound": FieldInfo("flight_pair", "text", "去程航班 id 引用"),
    "return": FieldInfo("flight_pair", "text", "回程航班 id 引用"),
    # connection(指标字段所在)
    "出发": FieldInfo("connection", "text", "联程出发城市"),
    "工具": FieldInfo("connection", "text", "联程交通工具"),
    "耗时": FieldInfo("connection", "number", "指标字段:联程耗时(小时)"),
    "价格": FieldInfo("connection", "number", "指标字段:联程价格(元)"),
    "是否倒飞": FieldInfo("connection", "boolean", "是否倒飞(先南后北等绕行)"),
    # airline
    "航司": FieldInfo("airline", "text", "航空公司代码"),
    "航司类型": FieldInfo("airline", "text", "航司类型"),
}

# ── 适用人群选项(自 web/rule_platform.py POPULATIONS 搬入) ───────────────────

_POPULATIONS = ("全员", "国际航班乘客", "国内航班乘客", "家庭旅客", "职级 M5+ 乘客")

# ── UI 文案键(自 web/templates 搬入;键名稳定,文案按领域取值) ────────────────

_UI_COPY = {
    "upload_rules_label": "规则表",
    "upload_resource_label": "航班表",
    "upload_hint": "请上传规则表与航班表(Excel 格式)",
    "review_resources_title": "核对资源",
}

# ── 航班领域包 ───────────────────────────────────────────────────────────────

PACK = DomainPack(
    name="flight",
    label_zh="航班排班",
    resource_keys=RESOURCE_KEYS,
    normalize_item=_normalize_item,
    validate_document=_validate_document,
    field_dictionary=_FIELD_DICTIONARY,
    populations=_POPULATIONS,
    metric_fields=("价格", "耗时", "综合"),
    cabin_names=_CABINS,
    cabin_order=_CABIN_ORDER,
    cabin_options=_CABIN_OPTIONS,
    cabin_mapping=_DEFAULT_CABIN_MAPPING,
    unit_group_key="户籍号",
    active_filter=_ACTIVE_FILTER,
    template_ids=(
        "threshold", "time_window", "group_consistency", "filter_exclusion",
        "quota", "eligibility_mapping", "linked_follower",
    ),
    slot_domains=_SLOT_DOMAINS,
    ui_copy=_UI_COPY,
    # 默认行为约束集:must_attend(活跃过滤)与 same_group_same_assignment
    # (单元聚合)由资源管线结构层实现,cabin_eligibility 由舱位映射默认支撑,
    # connection_required 是航班域联程资源的默认启用约束。
    default_constraint_types=(
        "must_attend", "same_group_same_assignment",
        "cabin_eligibility", "connection_required",
    ),
)
