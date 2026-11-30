# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""规则模板引擎(v3 阶段 1a):7 种参数化模板,渲染产物过终裁。

模板 = 业务层包装,16 类约束 = 执行层(设计 v3 §4.1/§5)。每个模板声明
名称、参数槽位(类型/取值域/默认值/必填)、映射到的约束类型
(``target_type``,必须命中注册表现有类型)与 ``render()`` 渲染函数;
渲染产物是标准 ConstraintIR 字典,且必须经过
``constraint_schema.normalize_constraint_params`` 终裁——模板自身槽位
校验是第一道门,终裁是信任边界的第二道门,未知 type / 未知 params
字段 / 非法值照样拒绝(设计 v3 §4.4)。

本期不搬注册表(阶段 2),模板注册表 ``RULE_TEMPLATES`` 以模板 id 为键,
供规则管理页与存储层按 ``template_id`` + ``template_version`` 寻址。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .constraint_schema import CONSTRAINT_TYPES, ConstraintParamError, normalize_constraint_params
from .domains import get_active_pack as _get_active_pack

# 模板引擎自身版本;模板失效防护依赖 template_id + template_version 双定位。
TEMPLATE_ENGINE_VERSION = 1

# 槽位类型
_SLOT_TYPES = {"number", "integer", "string", "boolean", "time", "string_list", "map_string_list"}

# 槽位取值域是领域特异内容,事实源在领域包(pipeline/domains/flight.py 的
# slot_domains);此处按部署默认领域在导入期绑定(一个部署实例一个默认领域)。
_SLOT_DOMAINS = _get_active_pack().slot_domains
_CABINS = _SLOT_DOMAINS["cabins"]
_DIRECTIONS = _SLOT_DOMAINS["directions"]
_PREFER_MODES = _SLOT_DOMAINS["prefer_modes"]
_DEFAULT_CABIN_MAPPING = _SLOT_DOMAINS["cabin_mapping"]


class TemplateNotFoundError(KeyError):
    """template_id 未注册:规则管理页应标红「模板已失效」,拒绝渲染。"""


class TemplateVersionError(ValueError):
    """template_version 与代码内模板定义不一致:拒绝渲染,不静默降级。"""


class SlotValidationError(ValueError):
    """模板槽位校验(第一道门)拒绝:类型/取值域/必填不满足。"""


@dataclass(frozen=True)
class Slot:
    """一个参数槽位:表单生成与第一道门校验共用的自描述契约。"""

    key: str
    slot_type: str
    label: str
    default: Any = None
    required: bool = True
    choices: tuple[str, ...] | None = None
    minimum: float | None = None
    maximum: float | None = None

    def validate(self, value: Any) -> Any:
        """校验并归一化一个槽位值;非法输入抛 SlotValidationError。"""
        path = f"slot.{self.key}"
        if value is None:
            if self.required and self.default is None:
                raise SlotValidationError(f"{path}: 必填槽位缺值")
            value = self.default
        if value is None:
            return None

        if self.slot_type == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SlotValidationError(f"{path}: 必须是数字")
            value = float(value)
        elif self.slot_type == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise SlotValidationError(f"{path}: 必须是整数")
        elif self.slot_type == "string":
            if not isinstance(value, str) or not value.strip():
                raise SlotValidationError(f"{path}: 必须是非空字符串")
            value = value.strip()
        elif self.slot_type == "boolean":
            if not isinstance(value, bool):
                raise SlotValidationError(f"{path}: 必须是布尔值")
        elif self.slot_type == "time":
            if not isinstance(value, str):
                raise SlotValidationError(f"{path}: 必须是 HH:MM 或 HH:MM:SS")
            if not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", value):
                raise SlotValidationError(f"{path}: 必须是 HH:MM 或 HH:MM:SS")
        elif self.slot_type == "string_list":
            if not isinstance(value, list) or not value:
                raise SlotValidationError(f"{path}: 必须是非空字符串数组")
            if any(not isinstance(item, str) or not item.strip() for item in value):
                raise SlotValidationError(f"{path}: 数组元素必须是非空字符串")
        elif self.slot_type == "map_string_list":
            if not isinstance(value, dict) or not value:
                raise SlotValidationError(f"{path}: 必须是非空的 字符串->字符串数组 映射")
            for map_key, map_value in value.items():
                if not isinstance(map_key, str) or not map_key.strip():
                    raise SlotValidationError(f"{path}: 映射键必须是非空字符串")
                if not isinstance(map_value, list) or not map_value:
                    raise SlotValidationError(f"{path}.{map_key}: 必须是非空字符串数组")
                if any(not isinstance(item, str) or not item.strip() for item in map_value):
                    raise SlotValidationError(f"{path}.{map_key}: 数组元素必须是非空字符串")
        else:  # pragma: no cover - 定义错误,非用户输入
            raise SlotValidationError(f"{path}: 未知槽位类型 {self.slot_type}")

        if self.choices is not None and value not in self.choices:
            raise SlotValidationError(
                f"{path}: 取值必须是 {'/'.join(self.choices)} 之一"
            )
        if self.minimum is not None and isinstance(value, (int, float)) and value < self.minimum:
            raise SlotValidationError(f"{path}: 不能小于 {self.minimum}")
        if self.maximum is not None and isinstance(value, (int, float)) and value > self.maximum:
            raise SlotValidationError(f"{path}: 不能大于 {self.maximum}")
        return value


@dataclass(frozen=True)
class RuleTemplate:
    """一个规则模板:槽位契约 + 渲染函数 + 映射约束类型。

    ``render(slot_values)`` 返回 ``{type, params}``;调用方
    (:func:`render_constraint`) 负责过终裁并组装完整 ConstraintIR 字典。
    """

    template_id: str
    name: str
    version: int
    shape: str  # 阈值型/时间窗型/... 业务形状名,供页面展示
    target_type: str | tuple[str, ...]  # 映射的约束类型;可变类型的模板为 tuple
    slots: tuple[Slot, ...]
    render_fn: Callable[[dict[str, Any]], dict[str, Any]] = field(repr=False)
    description: str = ""
    type_param_key: str | None = None  # 可变类型模板:由哪个槽位决定 target_type

    @property
    def target_types(self) -> tuple[str, ...]:
        if isinstance(self.target_type, tuple):
            return self.target_type
        return (self.target_type,)

    def validate_slots(self, slot_values: dict[str, Any]) -> dict[str, Any]:
        """第一道门:按槽位契约校验,补默认值,拒绝未知槽位键。"""
        if not isinstance(slot_values, dict):
            raise SlotValidationError("slot_values 必须是对象")
        declared = {slot.key for slot in self.slots}
        unknown = sorted(set(slot_values) - declared)
        if unknown:
            raise SlotValidationError(
                f"模板 {self.template_id} 不包含槽位: {', '.join(unknown)}"
            )
        normalized: dict[str, Any] = {}
        for slot in self.slots:
            value = slot_values.get(slot.key)
            if value is None and not slot.required and slot.default is None:
                continue  # 可选无默认槽位:缺省即缺席
            normalized[slot.key] = slot.validate(value)
        return normalized

    def render(self, slot_values: dict[str, Any]) -> dict[str, Any]:
        """渲染为 ``{type, params}``(未过终裁);槽位非法时抛 SlotValidationError。"""
        normalized = self.validate_slots(slot_values)
        result = self.render_fn(normalized)
        ctype = result["type"]
        if ctype not in self.target_types:
            raise SlotValidationError(  # pragma: no cover - 渲染函数定义错误
                f"模板 {self.template_id} 渲染出未声明的类型 {ctype}"
            )
        return result


# ── 渲染函数:槽位 -> ConstraintIR params ─────────────────────────────────────


def _render_threshold(v: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"max_ratio": v["max_ratio"]}
    if "by_cabin" in v:
        params["by_cabin"] = v["by_cabin"]
    if "target" in v:
        params["target"] = v["target"]
    return {"type": "capacity_ratio", "params": params}


def _render_time_window(v: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "prefer_attr_window",
        "params": {
            "direction": v["direction"],
            "field": v["field"],
            "window": [v["window_start"], v["window_end"]],
            "weight": v["weight"],
        },
    }


def _render_group_consistency(v: dict[str, Any]) -> dict[str, Any]:
    mode = v["mode"]
    if mode == "same_group_same_assignment":
        params: dict[str, Any] = {}
        if "group_by" in v:
            params["group_by"] = v["group_by"]
        if "target" in v:
            params["target"] = v["target"]
        return {"type": mode, "params": params}
    if mode == "same_group_same_field":
        params = {}
        if "group_by" in v:
            params["group_by"] = v["group_by"]
        if "target_field" in v:
            params["target_field"] = v["target_field"]
        return {"type": mode, "params": params}
    # prefer_match(偏好档,软)
    params = {"prefer": v["prefer"], "weight": v["weight"]}
    if "group_by" in v:
        params["group_by"] = v["group_by"]
    return {"type": "prefer_match", "params": params}


def _render_filter_exclusion(v: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {
        "resource_filter": {v["resource_field"]: v["resource_value"]},
        "exception": {"属地城市_in": v.get("exception_cities") or []},
        "weight": v["weight"],
    }
    if "only_if_alternative" in v:
        params["only_if_alternative"] = v["only_if_alternative"]
    return {"type": "forbidden_for_subset", "params": params}


def _render_quota(v: dict[str, Any]) -> dict[str, Any]:
    mode = v["mode"]
    if mode == "capacity":
        params: dict[str, Any] = {}
        if "by_cabin" in v:
            params["by_cabin"] = v["by_cabin"]
        if "target" in v:
            params["target"] = v["target"]
        return {"type": mode, "params": params}
    # pool_capacity_with_tolerance(容差档)
    return {"type": mode, "params": {"tolerance": v["tolerance"]}}


def _render_eligibility_mapping(v: dict[str, Any]) -> dict[str, Any]:
    mode = v["mode"]
    if mode == "cabin_eligibility":
        return {"type": mode, "params": {"mapping": v["mapping"]}}
    # cabin_min:适用人群(职级 in 列表)+ 最低舱位
    condition: dict[str, Any] = {}
    if v.get("levels"):
        condition["职级"] = v["levels"]
    return {"type": mode, "params": {"if": condition, "min_cabin": v["min_cabin"]}}


def _render_linked_follower(v: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "linked_assignment",
        "params": {
            "follower": {v["follower_field"]: v["follower_value"]},
            "leader": {v["leader_field"]: v["leader_value"]},
        },
    }


# ── 模板注册表:7 种形状(设计 v2 §2.2 的 5+2,v3 §5 定稿) ─────────────────────

RULE_TEMPLATES: dict[str, RuleTemplate] = {}


def _register(template: RuleTemplate) -> None:
    for ctype in template.target_types:
        if ctype not in CONSTRAINT_TYPES:
            raise ValueError(  # pragma: no cover - 定义错误,导入即暴露
                f"模板 {template.template_id} 的 target_type 未注册: {ctype}"
            )
    RULE_TEMPLATES[template.template_id] = template


_register(RuleTemplate(
    template_id="threshold",
    name="阈值型",
    version=1,
    shape="阈值型",
    target_type="capacity_ratio",
    slots=(
        Slot("max_ratio", "number", "比例上限", minimum=0, maximum=1),
        Slot("by_cabin", "boolean", "按舱位分别限制", default=True, required=False),
        Slot("target", "string", "作用对象", default="flight", required=False,
             choices=("flight",)),
    ),
    render_fn=_render_threshold,
    description="比例阈值上限,如「每个航班每舱售出不超过 85%」(二期加 pool_by)。",
))

_register(RuleTemplate(
    template_id="time_window",
    name="时间窗型",
    version=1,
    shape="时间窗型",
    target_type="prefer_attr_window",
    slots=(
        Slot("direction", "string", "方向", choices=_DIRECTIONS),
        Slot("field", "string", "时点字段", default="抵达", required=False),
        Slot("window_start", "time", "窗口起点"),
        Slot("window_end", "time", "窗口终点"),
        Slot("weight", "integer", "权重", default=80, required=False, minimum=0),
    ),
    render_fn=_render_time_window,
    description="抵达/起飞时间窗软偏好,如「去程尽量 12:00–18:00 抵达」。",
))

_register(RuleTemplate(
    template_id="group_consistency",
    name="分组一致型",
    version=1,
    shape="分组一致型",
    target_type=("same_group_same_assignment", "same_group_same_field", "prefer_match"),
    type_param_key="mode",
    slots=(
        Slot("mode", "string", "一致模式",
             choices=("same_group_same_assignment", "same_group_same_field", "prefer_match")),
        # group_by 不设模板级默认:三种模式的编译器默认值不同(户籍号/属地城市),
        # 缺省由终裁按类型补全,显式填写则过终裁校验取值域。
        Slot("group_by", "string", "分组字段", required=False),
        Slot("target_field", "string", "一致字段", default="flight_pair.口岸",
             required=False),
        Slot("target", "string", "分配对象", default="flight_pair", required=False),
        Slot("prefer", "string", "偏好内容", default="同属地城市尽量同航班",
             required=False, choices=_PREFER_MODES),
        Slot("weight", "integer", "权重", default=100, required=False, minimum=0),
    ),
    render_fn=_render_group_consistency,
    description="同组同分配/同字段(硬),或同组尽量一致的偏好档(软),"
                "如「同属地城市的人从同一口岸出发」。",
))

_register(RuleTemplate(
    template_id="filter_exclusion",
    name="筛选排除型",
    version=1,
    shape="筛选排除型",
    target_type="forbidden_for_subset",
    slots=(
        Slot("resource_field", "string", "排除资源字段", default="是否廉航",
             required=False),
        Slot("resource_value", "boolean", "排除条件取值", default=True, required=False),
        Slot("exception_cities", "string_list", "例外城市", required=False),
        Slot("only_if_alternative", "boolean", "仅当有替代时排除", default=True,
             required=False),
        Slot("weight", "integer", "权重", default=200, required=False, minimum=0),
    ),
    render_fn=_render_filter_exclusion,
    description="条件排除 + 例外人群,如「非上海属地不安排廉航,除非无替代」。",
))

_register(RuleTemplate(
    template_id="quota",
    name="配额型",
    version=1,
    shape="配额型",
    target_type=("capacity", "pool_capacity_with_tolerance"),
    type_param_key="mode",
    slots=(
        Slot("mode", "string", "配额模式",
             choices=("capacity", "pool_capacity_with_tolerance")),
        Slot("tolerance", "integer", "容差", default=10, required=False, minimum=0),
        Slot("by_cabin", "boolean", "按舱位分别限制", default=True, required=False),
        Slot("target", "string", "作用对象", default="flight", required=False,
             choices=("flight",)),
    ),
    render_fn=_render_quota,
    description="资源池总量上限(硬档)或总量 N ± 容差(容差档),"
                "如「每口岸每批次总机位不超 +10 人容差」。",
))

_register(RuleTemplate(
    template_id="eligibility_mapping",
    name="资格映射型",
    version=1,
    shape="资格映射型",
    target_type=("cabin_eligibility", "cabin_min"),
    type_param_key="mode",
    slots=(
        Slot("mode", "string", "映射模式", choices=("cabin_eligibility", "cabin_min")),
        Slot("mapping", "map_string_list", "舱位资格映射",
             default=_DEFAULT_CABIN_MAPPING, required=False),
        Slot("levels", "string_list", "适用职级", required=False),
        Slot("min_cabin", "string", "最低舱位", default="C", required=False,
             choices=_CABINS),
    ),
    render_fn=_render_eligibility_mapping,
    description="键值对资格映射,或「指定人群最低舱位」,如「VIP1/VIP2 至少商务舱」。",
))

_register(RuleTemplate(
    template_id="linked_follower",
    name="关联跟随型",
    version=1,
    shape="关联跟随型",
    target_type="linked_assignment",
    slots=(
        Slot("follower_field", "string", "跟随方字段", default="身份", required=False),
        Slot("follower_value", "string", "跟随方取值", default="员工", required=False),
        Slot("leader_field", "string", "被跟随方字段", default="身份", required=False),
        Slot("leader_value", "string", "被跟随方取值", default="ABO", required=False),
    ),
    render_fn=_render_linked_follower,
    description="跟随方与被跟随方同分配,如「员工跟随本属地城市 ABO 同一航班」。",
))


def get_template(template_id: str, *, version: int | None = None) -> RuleTemplate:
    """按 id(可选带版本)取模板;未注册或版本不符时拒绝渲染。

    模板失效防护(设计 v3 §4.2①):绝不静默丢弃或降级。
    """
    try:
        template = RULE_TEMPLATES[template_id]
    except KeyError:
        raise TemplateNotFoundError(f"模板已失效或未注册: {template_id}") from None
    if version is not None and version != template.version:
        raise TemplateVersionError(
            f"模板 {template_id} 版本不符: 规则记录 v{version},代码内 v{template.version}"
        )
    return template


def render_constraint(
    template_id: str,
    slot_values: dict[str, Any],
    *,
    rule_id: str,
    kind: str,
    weight: int = 0,
    description: str,
    source: str,
    template_version: int | None = None,
) -> dict[str, Any]:
    """渲染一条规则为完整 ConstraintIR 字典,并过 normalize 终裁。

    返回字典形状与任务冻结快照(设计 v3 §4.2③)一致:
    ``{rule_id, source, type, kind, weight, params, description}``。
    第一道门(槽位)或第二道门(终裁)拒绝时原样抛出,绝不降级。
    """
    if kind not in {"hard", "soft"}:
        raise ConstraintParamError(f"kind 必须是 hard 或 soft: {kind!r}")
    template = get_template(template_id, version=template_version)
    rendered = template.render(slot_values)
    # 第二道门:与 LLM 提取产物过完全相同的 normalize,未知字段/非法值照样拒绝。
    params = normalize_constraint_params(rendered["type"], rendered["params"])
    return {
        "rule_id": rule_id,
        "source": source,
        "type": rendered["type"],
        "kind": kind,
        "weight": weight,
        "params": params,
        "description": description,
    }
