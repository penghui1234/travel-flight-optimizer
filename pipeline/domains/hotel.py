# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""酒店领域包骨架(设计 v2 §3.3,阶段 3 只放接口空壳,不实现业务逻辑)。

本文件的存在是为了验证「加领域 = 在 pipeline/domains/ 中加一个 pack 文件」
的机制成立:PACK 被自动发现注册,``get_pack("hotel")`` 可取,接口字段齐全;
其余业务内容(资源 schema、build_units、成本目标、提取素材、酒店专属 spec)
留待酒店接入阶段填充,见各处 TODO。

酒店业务形状(v2 §3.3 摘要):参会人分酒店房间,人员带 同行组/入住日期/
离店日期/房型要求/是否吸烟,房型带 协议价/可售间数,候选 = 房型 × 入离
区间(stay_option);单元按 同行组 聚合(对应航班的户籍号),活跃口径仍按
出席意向;成本 = Σ(协议价 × nights);第一版无扩展变量族,只用内核 x 骨架
+ 通用 spec 即可跑通——这是检验抽象设计的最小用例。
"""

from __future__ import annotations

from typing import Any

from ..domain_pack import DomainPack, FieldInfo

_NOT_IMPLEMENTED = "hotel 领域包是骨架:业务逻辑在酒店接入阶段实现"


def _normalize_item(resource_type: str, item: Any, index: int) -> dict[str, Any]:
    # TODO(酒店接入):实现 person/room_type/stay_option 的字段校验
    # (活跃必填 = 同行组/入住日期/离店日期/房型要求;stay_option 引用
    # room_type 必须存在;日期窗合法 check_in < check_out)。
    raise NotImplementedError(_NOT_IMPLEMENTED)


def _validate_document(
    normalized: dict[str, list[dict[str, Any]]],
    *,
    person_required_fields: tuple[str, ...] | None = None,
) -> None:
    # TODO(酒店接入):跨资源校验(stay_option -> room_type 引用、日期窗)。
    raise NotImplementedError(_NOT_IMPLEMENTED)


PACK = DomainPack(
    name="hotel",
    label_zh="酒店排房",
    # TODO(酒店接入):resource_keys = ("person", "room_type", "stay_option")
    resource_keys=("person", "room_type", "stay_option"),
    normalize_item=_normalize_item,
    validate_document=_validate_document,
    # TODO(酒店接入):字段字典(同行组/入住日期/离店日期/房型要求/协议价/可售间数…)
    field_dictionary={
        "同行组": FieldInfo("person", "text", "单元构建分组键(对应航班的户籍号)"),
        "入住日期": FieldInfo("person", "text", "入住日期"),
        "离店日期": FieldInfo("person", "text", "离店日期"),
        "房型要求": FieldInfo("person", "text", "房型要求"),
        "协议价": FieldInfo("room_type", "number", "指标字段:房型协议价(元/晚)"),
        "可售间数": FieldInfo("room_type", "integer", "指标字段:每晚可售间数"),
    },
    populations=("全员",),
    metric_fields=("协议价", "可售间数"),
    # 酒店无舱位等级体系:等级字段留空,仅用内核 x 骨架 + 通用 spec。
    cabin_names=(),
    cabin_order={},
    cabin_options=(),
    cabin_mapping={},
    unit_group_key="同行组",
    active_filter={"出席意向": "出席"},
    # TODO(酒店接入):模板子集按 v2 §3.3 映射(quota/threshold/time_window/
    # group_consistency/filter_exclusion 五个通用形状)。
    template_ids=(),
    slot_domains={},
    ui_copy={
        "upload_rules_label": "规则表",
        "upload_resource_label": "房量价格表",
        "upload_hint": "请上传规则表与房量价格表(Excel 格式)",
        "review_resources_title": "核对资源",
    },
    # TODO(酒店接入):默认行为约束集(must_attend 等,按真实规则清单定稿)。
    default_constraint_types=("must_attend",),
)
