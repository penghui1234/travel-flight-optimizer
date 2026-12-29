# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""人员/可选资源工作表提取:真实解析路径的统一入口。"""

from __future__ import annotations

from typing import Any

from .person_semantics import person_attrs_from_row


def _blank(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) and hasattr(value, "item"):
        try:
            if value != value:
                return True
        except Exception:
            pass
    return str(value).strip().lower() in {"", "nan", "none", "null", "nat", "<na>"}


def extract_persons_from_frame(frame: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """从人员 DataFrame 提取 canonical 属性,返回 (人员, 冲突)。

    标准列/别名冲突只报告不静默取值;调用方决定是否阻断。
    """
    persons: list[dict[str, Any]] = []
    conflicts: list[str] = []
    for _, row in frame.iterrows():
        raw_id = row.get("出席人姓名")
        if _blank(raw_id):
            continue
        person_id = str(raw_id).strip()
        if person_id.startswith("共"):
            continue
        attrs, found = person_attrs_from_row(row.to_dict())
        conflicts.extend(f"{person_id}: {item}" for item in found)
        if attrs.get("批次") is not None:
            try:
                attrs["批次"] = int(float(attrs["批次"]))
            except (TypeError, ValueError):
                pass
        persons.append({"id": person_id, "attrs": attrs})
    return persons, conflicts


def _hidden_excel_rows(path: str, sheet_name: str) -> set[int]:
    """读取工作表隐藏行号(1 起始),检测方式与航班表 itinerary.py 一致。"""
    import openpyxl

    workbook = openpyxl.load_workbook(path, data_only=True)
    try:
        sheet = workbook[sheet_name]
        return {
            row
            for row in range(1, sheet.max_row + 1)
            if sheet.row_dimensions[row].hidden
        }
    finally:
        workbook.close()


def extract_persons_from_sheet(
    path: str,
    sheet_name: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    import pandas as pd

    frame = pd.read_excel(path, sheet_name=sheet_name, engine="openpyxl")
    hidden = _hidden_excel_rows(path, sheet_name)
    if hidden:
        # 口径(2026-12-30 拍板,与航班表 2026-12-28 一致):隐藏行整行不参与计算。
        # pandas header=0 → DataFrame 第 i 行对应 Excel 第 i+2 行。
        keep = [i for i in range(len(frame)) if (i + 2) not in hidden]
        frame = frame.iloc[keep]
    return extract_persons_from_frame(frame)


def extract_airline_resources(path: str, sheet_name: str) -> list[dict[str, Any]]:
    """提取航司标识表;是否廉航缺失时保持 None,不做非廉航猜测。"""
    import pandas as pd

    frame = pd.read_excel(path, sheet_name=sheet_name, engine="openpyxl")
    airlines: list[dict[str, Any]] = []
    for _, row in frame.iterrows():
        code = row.get("航空公司代码")
        if _blank(code):
            continue
        raw_lcc = row.get("是否廉航")
        if _blank(raw_lcc):
            is_lcc = None
        else:
            text = str(raw_lcc).strip()
            if text in {"是", "true", "True", "1", "Y", "y"}:
                is_lcc = True
            elif text in {"否", "false", "False", "0", "N", "n"}:
                is_lcc = False
            else:
                is_lcc = None
        name = None if _blank(row.get("航空公司名称")) else str(row.get("航空公司名称")).strip()
        airlines.append({
            "id": str(code).strip(),
            "attrs": {
                "名称": name,
                "类型": None if _blank(row.get("航司类型")) else str(row.get("航司类型")).strip(),
                "是否廉航": is_lcc,
                "限制": None if _blank(row.get("适用限制说明")) else str(row.get("适用限制说明")).strip(),
                "is_lcc": is_lcc,
            },
        })
    return airlines


def extract_connection_resources(path: str, sheet_name: str) -> list[dict[str, Any]]:
    """提取国内联程表;字段按真实值保留,不做缺失补 0。"""
    import pandas as pd

    frame = pd.read_excel(path, sheet_name=sheet_name, engine="openpyxl")
    connections: list[dict[str, Any]] = []

    def _number(value: Any) -> float | int | None:
        if _blank(value):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return int(number) if number.is_integer() else number

    for _, row in frame.iterrows():
        depart = row.get("出发城市")
        port = row.get("到达口岸")
        if _blank(depart) and _blank(port):
            continue
        raw_backtracking = row.get("是否倒飞")
        backtracking = None
        if not _blank(raw_backtracking):
            backtracking = str(raw_backtracking).strip() in {"是", "true", "True", "1"}
        connections.append({
            "id": f"CONN-{len(connections)}",
            "attrs": {
                "出发": None if _blank(depart) else str(depart).strip(),
                "口岸": None if _blank(port) else str(port).strip(),
                "联程方式": None if _blank(row.get("联程方式")) else str(row.get("联程方式")).strip(),
                "工具": None if _blank(row.get("交通工具")) else str(row.get("交通工具")).strip(),
                "班次": None if _blank(row.get("班次号/车次")) else str(row.get("班次号/车次")).strip(),
                "耗时": _number(row.get("耗时(h)")),
                "价格": _number(row.get("价格(元/人)")),
                "备注": None if _blank(row.get("备注")) else str(row.get("备注")).strip(),
                "是否倒飞": backtracking,
            },
        })
    return connections