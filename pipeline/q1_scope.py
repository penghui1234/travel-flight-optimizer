# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""问题 1 约束范围裁剪:只生成本期需要的确定性约束。

问题 2/3、方案分析、领队、示例航班/价格/住宿不进入 constraints。
条件跳过由 ExecutionConfig 驱动,不能靠无意义确认或伪造数据放行。
"""

from __future__ import annotations

from typing import Any

from .constraints import ConstraintIR
from .execution import ExecutionConfig
from .resources import DEFAULT_CABIN_MAPPING

_SOURCE = "规则表-1224 问题1"


def build_q1_constraints(
    rules_text: str,
    config: ExecutionConfig,
) -> list[ConstraintIR]:
    """按客户确认口径构造问题 1 的最终约束集合。"""
    text = rules_text or ""
    constraints: list[ConstraintIR] = []

    def add(
        cid: str,
        kind: str,
        ctype: str,
        params: dict[str, Any],
        description: str,
        weight: int = 0,
    ) -> None:
        constraints.append(ConstraintIR(
            id=cid,
            kind=kind,
            type=ctype,
            params=params,
            description=description,
            source=_SOURCE,
            weight=weight,
        ))

    add("Q1-R01", "hard", "must_attend", {},
        "仅出席意向=出席且国际交通=公司安排的人员进入分配")

    if "同一属地城市" in text:
        add(
            "Q1-R02", "hard", "same_group_same_field",
            {"group_by": "属地城市", "target_field": "flight_pair.口岸"},
            "同一属地城市必须使用同一口岸",
        )

    if config.household_mode == "execute":
        add(
            "Q1-R03", "hard", "same_group_same_assignment",
            {"group_by": "户籍号", "target": "flight_pair"},
            "同一户籍号成员必须同一航班",
        )

    add(
        "Q1-R04", "hard", "cabin_eligibility",
        {"person_field": "可乘坐舱位", "mapping": dict(DEFAULT_CABIN_MAPPING)},
        "按可乘坐舱位/国际舱位选择分配,不可升舱、可降舱;组合舱位集合优先",
    )

    rank_values = list(dict.fromkeys(config.rank_rule_map().values()))
    if rank_values and ("FC" in text or "VIP1" in text):
        add(
            "Q1-R05", "hard", "cabin_min",
            {"if": {"职级": rank_values}, "min_cabin": "C"},
            "VIP1→FC、VIP2→FCA 至少安排商务舱;其他职级不映射、不强制经济舱",
        )

    if "80%" in text:
        add(
            "Q1-R06", "hard", "capacity_ratio",
            {"target": "flight", "by_cabin": True, "max_ratio": 0.8},
            "每条物理航段各舱分配不得超过可用机位的 80%(向下取整)",
        )

    if "机位弹性" in text:
        add(
            "Q1-R07", "hard", "pool_capacity_with_tolerance",
            {"pool_by": ["口岸", "批次"], "tolerance": 10},
            "同一口岸、同一批次、多航司去程池最多 10 个机位缺口;"
            "单航司池不加缺口,80% 硬上限优先",
        )

    if "仅有Y舱" in text or "仅有 Y 舱" in text:
        add(
            "Q1-R08", "hard", "y_only_port_fallback",
            {"group_by": "属地城市"},
            "口岸仅有 Y 舱时,该城市所有人员统一分配至该口岸",
        )

    add(
        "Q1-R09", "soft", "prefer_match",
        {"prefer": "口岸城市=属地城市", "group_by": "属地城市", "weight": 100},
        "优先分配口岸城市=属地城市",
        weight=100,
    )
    if "尽量同一航班" in text:
        add(
            "Q1-R10", "soft", "prefer_match",
            {
                "prefer": "同属地城市尽量同航班",
                "group_by": "属地城市",
                "weight": 100,
            },
            "同一属地城市尽量安排同一航班",
            weight=100,
        )

    if "去程" in text and "12" in text and "18" in text:
        add(
            "Q1-R11", "soft", "prefer_attr_window",
            {
                "direction": "去程", "field": "抵达",
                "window": ["12:00", "18:00"], "weight": 80,
            },
            "去程尽量在 12:00-18:00 抵达最终目的地",
            weight=80,
        )
    if "回程" in text and "10" in text and "14" in text:
        add(
            "Q1-R12", "soft", "prefer_attr_window",
            {
                "direction": "回程", "field": "起飞",
                "window": ["10:00", "14:00"], "weight": 80,
            },
            "回程尽量在 10:00-14:00 从目的地始发",
            weight=80,
        )

    if "员工" in text and "ABO" in text:
        add(
            "Q1-R13", "hard", "linked_assignment",
            {
                "follower": {"身份": "员工"},
                "leader": {"身份": "ABO"},
                "link_field": "属地城市",
                "fallback_field": "城市群",
            },
            "员工与本属地城市 ABO 同航班,无本地 ABO 时与本城市群 ABO 同航班",
        )

    if config.connection_mode == "execute":
        if "国内联程" in text or "联程航班" in text:
            add(
                "Q1-R14", "hard", "connection_required",
                {"missing_is_hard": True},
                "必须存在属地城市到所选口岸的国内联程",
            )
        if "倒飞" in text:
            add(
                "Q1-R15", "soft", "avoid_backtracking",
                {"weight": 100},
                "尽量避免安排倒飞",
                weight=100,
            )
    if config.nearest_port_mode == "execute" and "最近" in text:
        add(
            "Q1-R16", "soft", "nearest_port",
            {"metric": "价格", "weight": 1},
            "优先匹配离店铺城市最近的口岸",
            weight=1,
        )
    if config.lcc_mode == "execute" and config.data_presence.get("airline_lcc_known"):
        add(
            "Q1-R17", "soft", "forbidden_for_subset",
            {
                "resource_filter": {"是否廉航": True},
                "exception": {"属地城市_in": []},
                "only_if_alternative": True,
                "weight": 200,
            },
            "有替代航班时尽量不使用廉航",
            weight=200,
        )

    return constraints