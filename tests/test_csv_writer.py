# -*- coding: utf-8 -*-
"""csv_writer.py 输出测试。

覆盖:分配 CSV(列结构、费用计算、规则依据/未通过/未判定三列、排序、BOM)、
统计 CSV(每航班每舱位 已分配/剩余/缺口)、不可行 CSV(活跃人员逐人一行、
最小冲突集摘要、候选阻断明细优先于摘要)。
"""

import csv

from pipeline.csv_writer import (
    build_rule_evidence,
    write_infeasible_solution_csv,
    write_solution_csv,
    write_stats_csv,
)
from pipeline.resources import Resource, ResourceSet
from pipeline.solver import Assignment, InfeasibilityReport, Solution, solve

from factories import demo_constraints, demo_resources, make_constraint

SOLVE_SEC = 15


def _demo_solution():
    result = solve(demo_constraints(), demo_resources(), time_limit_sec=SOLVE_SEC)
    assert isinstance(result, Solution)
    return result


def _read_csv(path):
    """按 utf-8-sig 读回 CSV(与写入编码一致,Excel 可直接打开)。"""
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


# ── 分配 CSV ─────────────────────────────────────────────────────────────────


def test_solution_csv_rows_and_cost(tmp_path):
    """每名被分配人员一行,总费用 = 去程票价+税 + 回程票价+税。"""
    resources = demo_resources()
    solution = _demo_solution()
    path = tmp_path / "assignments.csv"
    write_solution_csv(solution, resources, path,
                       constraints=demo_constraints(),
                       constraints_source="核对后的启用规则")
    rows = _read_csv(path)
    assert len(rows) == 4
    row = next(r for r in rows if r["人员ID"] == "P001")
    # demo 解中全员 Y 舱:2×(1200+90)
    assert row["舱位"] == "Y"
    assert row["口岸"] == "深圳"
    assert row["去程航班"] == "CA1234"
    assert row["回程航班"] == "CA4321"
    assert int(row["总费用"]) == 2 * (1200 + 90)
    assert int(row["去程票价"]) == 1200
    assert int(row["回程税费"]) == 90


def test_solution_csv_rule_evidence_columns(tmp_path):
    """规则依据列:demo 五条规则全部判定通过(matched),未通过列为空。"""
    resources = demo_resources()
    solution = _demo_solution()
    path = tmp_path / "assignments.csv"
    write_solution_csv(solution, resources, path,
                       constraints=demo_constraints(),
                       constraints_source="核对后的启用规则")
    rows = _read_csv(path)
    for row in rows:
        matched = row["对应规则依据"]
        for rule_type in ("must_attend", "same_group_same_assignment",
                          "cabin_eligibility", "capacity_ratio", "prefer_attr_window"):
            assert rule_type in matched
        assert row["规则校验未通过"] == ""
        assert row["未自动判定规则"] == ""


def test_solution_csv_failed_and_unknown_rules(tmp_path):
    """未满足的规则进 failed 列,无法判定的规则进 unknown 列。

    prefer_match(口岸=属地城市):demo 里北京人被分到深圳口岸 → 不通过;
    cabin_min(条件职级 VIP9):没有任何人命中条件 → 无法判定。
    """
    resources = demo_resources()
    solution = _demo_solution()
    constraints = demo_constraints() + [
        make_constraint("R-PREF", "soft", "prefer_match",
                        params={"prefer": "口岸城市=属地城市", "weight": 100}),
        make_constraint("R-MIN", "hard", "cabin_min",
                        params={"if": {"职级": ["VIP9"]}, "min_cabin": "F"}),
    ]
    path = tmp_path / "assignments.csv"
    write_solution_csv(solution, resources, path,
                       constraints=constraints,
                       constraints_source="核对后的启用规则")
    rows = _read_csv(path)
    for row in rows:
        assert "prefer_match" in row["规则校验未通过"]
        assert "cabin_min" in row["未自动判定规则"]


def test_solution_csv_evidence_unknown_when_source_not_verified(tmp_path):
    """规则来源不是"核对后的启用规则"时,所有规则一律列入未自动判定。"""
    resources = demo_resources()
    solution = _demo_solution()
    evidence = build_rule_evidence(solution, resources, demo_constraints(),
                                   constraints_source="LLM 提取未核对")
    for person_evidence in evidence.values():
        assert person_evidence["matched"] == ""
        assert "capacity_ratio" in person_evidence["unknown"]


def test_solution_csv_sorted_and_bom(tmp_path):
    """行按 口岸/去程航班/舱位/人员ID 排序;文件带 UTF-8 BOM(Excel 兼容)。"""
    resources = demo_resources()
    solution = _demo_solution()
    path = tmp_path / "assignments.csv"
    write_solution_csv(solution, resources, path)
    raw = path.read_bytes()
    assert raw[:3] == b"\xef\xbb\xbf"
    rows = _read_csv(path)
    assert [r["人员ID"] for r in rows] == ["P001", "P002", "P003", "P004"]


# ── 统计 CSV ─────────────────────────────────────────────────────────────────


def test_stats_csv_seat_math(tmp_path):
    """统计行:已分配/剩余/缺口逐舱位核对(demo 解:CA 两航班各 4 个 Y)。"""
    resources = demo_resources()
    solution = _demo_solution()
    path = tmp_path / "stats.csv"
    write_stats_csv(solution, resources, path)
    rows = {r["航班号"]: r for r in _read_csv(path)}
    assert set(rows) == {"CA1234", "CA4321", "MU5678", "MU8765"}
    ca = rows["CA1234"]
    assert int(ca["Y舱已分配"]) == 4
    assert int(ca["Y舱总机位"]) == 8
    assert int(ca["Y舱剩余"]) == 4
    assert int(ca["Y舱缺口"]) == 0
    assert int(ca["F舱已分配"]) == 0
    mu = rows["MU5678"]
    assert int(mu["Y舱已分配"]) == 0
    assert int(mu["Y舱剩余"]) == 8


def test_stats_csv_shortage_never_negative(tmp_path):
    """缺口 = max(0, 已分配-总机位):未超员时为 0,不出现负数。"""
    resources = demo_resources()
    # 手工构造一个不超员的解:仅 P001 一人上 CA,F 舱
    solution = Solution(
        assignments=[Assignment(person_id="P001", flight_pair_id="PAIR-CA",
                                outbound_flight="CA1234", return_flight="CA4321",
                                cabin="F", port="深圳")],
        convenience_score=0, cost_score=0, status="FEASIBLE",
    )
    path = tmp_path / "stats.csv"
    write_stats_csv(solution, resources, path)
    rows = {r["航班号"]: r for r in _read_csv(path)}
    assert int(rows["CA1234"]["F舱已分配"]) == 1
    assert int(rows["CA1234"]["F舱缺口"]) == 0
    assert int(rows["CA1234"]["F舱剩余"]) == 1


# ── 统计 CSV 来源行防 Excel 日期转换(拍板 2026-12-31 口径 A) ────────────────


def _srcrow_leg(leg_id, flight_no, shared_id, source_row):
    """新格式物理航段来源:同 共享航段ID 的腿合并,来源行逐腿保留。"""
    return Resource(leg_id, {
        "航班号": flight_no,
        "航司": "EK",
        "口岸": "北京",
        "方向": "去程",
        "日期": "2027-05-24",
        "出发": "北京",
        "到达": "巴黎",
        "起飞": "08:00",
        "抵达": "18:00",
        "总机位": {"F": 0, "C": 0, "Y": 30},
        "共享航段ID": shared_id,
        "来源行": source_row,
    })


def _srcrow_resources():
    legs = [
        # 两段合并 -> "5/25"(含 "/",要加壳)
        _srcrow_leg("L-A1", "EK191", "PLEG-EK191", 5),
        _srcrow_leg("L-A2", "EK191", "PLEG-EK191", 25),
        # 单段 -> "7"(不含 "/",不动)
        _srcrow_leg("L-B", "EK200", "PLEG-EK200", 7),
        # 三段合并 -> "4/24/48"(多段也加壳)
        _srcrow_leg("L-C1", "EK300", "PLEG-EK300", 4),
        _srcrow_leg("L-C2", "EK300", "PLEG-EK300", 24),
        _srcrow_leg("L-C3", "EK300", "PLEG-EK300", 48),
    ]
    flights = [Resource("IT-O", {
        "行程类型": "itinerary", "leg_ids": ["L-A1", "L-B"],
        "口岸": "北京", "方向": "去程",
    })]
    return ResourceSet(persons=[], flights=flights, flight_pairs=[], legs=legs)


def test_stats_csv_source_row_excel_text_guard(tmp_path):
    """含 "/" 的来源行写 ="5/25" 壳(Excel 显示纯文本);多段 4/24/48 也壳;
    不含 "/" 的纯数字不壳。"""
    path = tmp_path / "stats.csv"
    write_stats_csv(Solution([], 0, 0, "OPTIMAL"), _srcrow_resources(), path)
    rows = {r["航班号"]: r for r in _read_csv(path)}
    assert rows["EK191"]["来源行"] == '="5/25"'
    assert rows["EK300"]["来源行"] == '="4/24/48"'
    assert rows["EK200"]["来源行"] == "7"


# ── 不可行 CSV ───────────────────────────────────────────────────────────────


def _demo_report(**overrides):
    report = InfeasibilityReport(
        violated_constraints=["R4"],
        message="模型不可行,未生成任何有效分配。",
        reasons=["模型不可行,未生成任何有效分配。"],
        core_constraints=[c for c in demo_constraints(0.1) if c.id == "R4"],
        core_diagnosis_complete=True,
    )
    for key, value in overrides.items():
        setattr(report, key, value)
    return report


def test_infeasible_csv_one_row_per_active_person(tmp_path):
    """不可行 CSV:每名活跃人员一行,不出席的 P005 不出现。"""
    path = tmp_path / "infeasible.csv"
    write_infeasible_solution_csv(_demo_report(), demo_resources(), path)
    rows = _read_csv(path)
    assert [r["人员ID"] for r in rows] == ["P001", "P002", "P003", "P004"]
    for row in rows:
        assert row["求解状态"] == "INFEASIBLE"
        assert row["规则来源"] == "不可行模型（未生成分配）"


def test_infeasible_csv_minimal_core_summary(tmp_path):
    """最小冲突集摘要用规则 type 书写,且人员的必坐舱位如实给出。"""
    path = tmp_path / "infeasible.csv"
    write_infeasible_solution_csv(_demo_report(), demo_resources(), path)
    rows = _read_csv(path)
    row = next(r for r in rows if r["人员ID"] == "P001")
    assert "最小不可行集合" in row["不可行原因"]
    assert "capacity_ratio" in row["不可行原因"]
    # 必坐舱位按申请舱位闭式解析:陈伟头等舱 → F,李静商务舱 → C
    assert row["舱位"] == "F"
    assert next(r for r in rows if r["人员ID"] == "P002")["舱位"] == "C"


def test_infeasible_csv_candidate_detail_overrides_summary(tmp_path):
    """有候选阻断明细的单元,其行内原因用明细而不是总摘要。"""
    report = _demo_report(
        candidate_conflicts=["共有 1 个人员组、每组 2 个航班对均无可行候选；阻断原因统计：R-CONN=4次。"],
        candidate_conflict_details={"HJ-001": "人员组 HJ-001：2/2 个航班对均被阻断；PAIR-CA[[R-CONN] 没有属地城市到口岸的国内联程]"},
    )
    path = tmp_path / "infeasible.csv"
    write_infeasible_solution_csv(report, demo_resources(), path)
    rows = _read_csv(path)
    row_hj001 = next(r for r in rows if r["人员ID"] == "P001")
    assert "R-CONN" in row_hj001["不可行原因"]
    assert "航班对均被阻断" in row_hj001["不可行原因"]
    # HJ-002 没有明细,回退到候选冲突总摘要
    row_hj002 = next(r for r in rows if r["人员ID"] == "P003")
    assert "阻断原因统计" in row_hj002["不可行原因"]
