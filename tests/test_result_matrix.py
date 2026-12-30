# -*- coding: utf-8 -*-
"""结果页候选生死矩阵的定向测试。

覆盖:
- 逐格分类:空白/EK 整案合并/备注=0/备注帽用尽/占满/活/活格受备注帽取小/共享段标记;
- 与 pipeline.effective 有效机位计算逐格一致(同源,不重新实现);
- 模板渲染:图例、口径一句话、EK 合并格、共享段去重说明、矩阵卡在未分配名单卡上方、无调整页入口;
- 容错:stats.csv 缺失/旧格式任务显示友好占位,不 500;
- 客座率系数口径:无规则=1.0、缺参=0.8、禁用规则=1.0。
"""

from __future__ import annotations

import csv
import io
import math
import os
import sys

import pytest

_boto3 = sys.modules.get("boto3")
if _boto3 is not None and not hasattr(_boto3, "resource"):
    for _name in ("boto3", "botocore", "botocore.config", "botocore.exceptions"):
        sys.modules.pop(_name, None)

os.environ.setdefault("AWS_REGION", "cn-north-1")
os.environ.setdefault("BUCKET", "test-bucket")
os.environ.setdefault("STATE_MACHINE_ARN", "arn:aws:states:cn-north-1:123:stateMachine:test")
os.environ.setdefault("DEFAULT_ADMIN_EMAIL", "admin@example.com")

import web.app as web_app  # noqa: E402

SID = "matrixsid01"


@pytest.fixture()
def client(monkeypatch):
    def _fake_auth():
        web_app.g.current_user = {
            "sub": "tester", "email": "tester@example.com",
            "role": "admin", "status": "active",
        }
        return None

    web_app._clear_read_caches()
    monkeypatch.setattr(web_app, "_authenticate_request", _fake_auth)
    web_app.app.config["TESTING"] = True
    yield web_app.app.test_client()
    web_app._clear_read_caches()


# ── 合成 1224 任务文档 ────────────────────────────────────────────────────


def _leg(leg_id, flight_no, shared, row, direction="去程", airline="AF"):
    return {"id": leg_id, "attrs": {
        "航班号": flight_no, "日期": "2026-05-24", "方向": direction,
        "出发": "北京", "到达": "里斯本", "起飞": "08:00", "抵达": "18:00",
        "航司": airline, "是否廉航": False,
        "总机位": {"F": 8, "C": 42, "Y": 304},
        "共享航段ID": shared, "来源工作表": "机票方案", "来源行": row,
    }}


def _itinerary(iid, direction, leg_ids, port="北京"):
    return {"id": iid, "attrs": {
        "行程类型": "itinerary", "leg_ids": list(leg_ids),
        "口岸": port, "方向": direction, "批次": 1,
    }}


def _pair(pid, outbound, returning, *, port, index, airlines,
          reserved=None, extra=None, remark=None):
    attrs = {
        "outbound": outbound, "return": returning, "口岸": port,
        "方案序号": index, "航空公司": airlines, "批次": 1,
        "已预订团位": reserved or {"F": None, "C": None, "Y": None},
        "计划追加机位": extra or {"F": None, "C": None, "Y": None},
    }
    if remark is not None:
        attrs["备注"] = remark
    return {"id": pid, "attrs": attrs}


def _resources_doc():
    """7 方案:EK 全空白/备注帽用尽/备注=0/占满/活/活格帽取小/跨方案共享段。"""
    legs = [
        # 北京-1(EK):全空白 -> 整案不可用
        _leg("L-EK-O", "EK307", "PLEG-EK307", 4, airline="EK"),
        _leg("L-EK-R", "EK306", "PLEG-EK306", 5, direction="回程", airline="EK"),
        # 北京-2:备注帽 3 用尽;Y 占满 32/32(80%)
        _leg("L-AF-O", "AF201", "PLEG-AF201", 8),
        _leg("L-AF-R", "AF202", "PLEG-AF202", 9, direction="回程"),
        # 北京-4/上海-5:跨方案共享段 AF1025
        _leg("L-B4-O", "AF1024", "PLEG-AF1024", 10),
        _leg("L-SH", "AF1025", "PLEG-AF1025", 11, direction="回程"),
        _leg("L-B5-O", "MU551", "PLEG-MU551", 12, airline="MU"),
        _leg("L-SH5R", "AF1025", "PLEG-AF1025", 13, direction="回程"),
        # 上海-2:备注「已没有公务舱」=0;Y 占满 24/24
        _leg("L-LH-O", "LH720", "PLEG-LH720", 14, airline="LH"),
        _leg("L-LH-R", "LH721", "PLEG-LH721", 15, direction="回程", airline="LH"),
        # 香港-2:备注帽 5 未用尽,活格按帽取小(剩 3)
        _leg("L-KL-O", "KL897", "PLEG-KL897", 16, airline="KL"),
        _leg("L-KL-R", "KL898", "PLEG-KL898", 17, direction="回程", airline="KL"),
        # 香港-3:C 活(剩 7)
        _leg("L-HK3-O", "LH800", "PLEG-LH800", 18, airline="LH"),
        _leg("L-HK3-R", "LX138", "PLEG-LX138", 19, direction="回程", airline="LX"),
    ]
    flights = [
        _itinerary("IT-EK-O", "去程", ["L-EK-O"]),
        _itinerary("IT-EK-R", "回程", ["L-EK-R"]),
        _itinerary("IT-AF-O", "去程", ["L-AF-O"]),
        _itinerary("IT-AF-R", "回程", ["L-AF-R"]),
        _itinerary("IT-B4-O", "去程", ["L-B4-O"]),
        _itinerary("IT-B4-R", "回程", ["L-SH"]),
        _itinerary("IT-B5-O", "去程", ["L-B5-O"], port="上海"),
        _itinerary("IT-B5-R", "回程", ["L-SH5R"], port="上海"),
        _itinerary("IT-LH-O", "去程", ["L-LH-O"], port="上海"),
        _itinerary("IT-LH-R", "回程", ["L-LH-R"], port="上海"),
        _itinerary("IT-KL-O", "去程", ["L-KL-O"], port="香港"),
        _itinerary("IT-KL-R", "回程", ["L-KL-R"], port="香港"),
        _itinerary("IT-HK3-O", "去程", ["L-HK3-O"], port="香港"),
        _itinerary("IT-HK3-R", "回程", ["L-HK3-R"], port="香港"),
    ]
    pairs = [
        _pair("PAIR-北京-1", "IT-EK-O", "IT-EK-R", port="北京", index=1,
              airlines="阿联酋航空"),
        _pair("PAIR-北京-2", "IT-AF-O", "IT-AF-R", port="北京", index=2,
              airlines="法国航空",
              reserved={"F": None, "C": 15, "Y": 40},
              remark="该航班剩余3个公务舱"),
        _pair("PAIR-北京-4", "IT-B4-O", "IT-B4-R", port="北京", index=4,
              airlines="中国航空\n葡萄牙航空\n法国航空",
              reserved={"F": None, "C": 15, "Y": None}),
        _pair("PAIR-上海-2", "IT-LH-O", "IT-LH-R", port="上海", index=2,
              airlines="汉莎航空",
              reserved={"F": None, "C": 20, "Y": 30},
              remark="该航班已没有公务舱"),
        _pair("PAIR-上海-5", "IT-B5-O", "IT-B5-R", port="上海", index=5,
              airlines="东方航空\n法国航空",
              reserved={"F": None, "C": 12, "Y": None}),
        _pair("PAIR-香港-2", "IT-KL-O", "IT-KL-R", port="香港", index=2,
              airlines="荷兰航空",
              reserved={"F": None, "C": 20, "Y": 24},
              remark="该航班剩余5个公务舱"),
        _pair("PAIR-香港-3", "IT-HK3-O", "IT-HK3-R", port="香港", index=3,
              airlines="汉莎航空\n瑞士航空",
              reserved={"F": None, "C": 20, "Y": None}),
    ]
    return {"version": 2, "resources": {
        "person": [], "leg": legs, "flight": flights, "flight_pair": pairs,
        "connection": [], "airline": [],
    }}


def _preflight_docs():
    report = {"version": 1, "file_version": "fv-matrix", "issues": [
        {"issue_id": "capacity_basis_unconfirmed:i1",
         "code": "capacity_basis_unconfirmed", "severity": "blocking",
         "message": "容量口径未确认", "evidence": {}},
    ]}
    store = {"version": 1, "file_version": "fv-matrix", "confirmations": {
        "capacity_basis_unconfirmed:i1": {
            "issue_id": "capacity_basis_unconfirmed:i1",
            "code": "capacity_basis_unconfirmed", "file_version": "fv-matrix",
            "confirmed_by": "tester", "confirmed_at": "2026-12-30T00:00:00+00:00",
            "value": "reserved_plus_extra_remark_priority", "note": "",
        },
    }}
    return report, store


def _constraints_doc(ratio=0.8):
    return {"version": 1, "validation": {}, "constraints": [
        {"id": "R-RATIO", "kind": "hard", "type": "capacity_ratio",
         "params": {"max_ratio": ratio}, "description": "客座率上限",
         "source": "测试", "weight": 1, "enabled": True},
    ]}


# stats.csv 占用(与 solution.csv 分配逐格一致)
_LEG_USED = {
    "PLEG-EK307": {"F": 0, "C": 0, "Y": 0},
    "PLEG-EK306": {"F": 0, "C": 0, "Y": 0},
    "PLEG-AF201": {"F": 0, "C": 3, "Y": 32},
    "PLEG-AF202": {"F": 0, "C": 3, "Y": 32},
    "PLEG-AF1024": {"F": 0, "C": 9, "Y": 0},
    "PLEG-AF1025": {"F": 0, "C": 9, "Y": 0},   # 共享段:北京-4 的 9 + 上海-5 的 0
    "PLEG-MU551": {"F": 0, "C": 0, "Y": 0},
    "PLEG-LH720": {"F": 0, "C": 0, "Y": 24},
    "PLEG-LH721": {"F": 0, "C": 0, "Y": 24},
    "PLEG-KL897": {"F": 0, "C": 2, "Y": 0},
    "PLEG-KL898": {"F": 0, "C": 2, "Y": 0},
    "PLEG-LH800": {"F": 0, "C": 9, "Y": 0},
    "PLEG-LX138": {"F": 0, "C": 9, "Y": 0},
}

# solution.csv 分配:(pair, cabin, 人数)
_ASSIGNMENTS = [
    ("北京", 2, "C", 3), ("北京", 2, "Y", 32),
    ("北京", 4, "C", 9),
    ("上海", 2, "Y", 24),
    ("香港", 2, "C", 2),
    ("香港", 3, "C", 9),
]


def _stats_csv():
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "航班号", "航司", "口岸", "使用口岸", "方向", "日期", "起飞", "抵达",
        "物理航段ID", "来源行",
        "F舱总机位", "F舱已分配", "F舱剩余", "F舱缺口",
        "C舱总机位", "C舱已分配", "C舱剩余", "C舱缺口",
        "Y舱总机位", "Y舱已分配", "Y舱剩余", "Y舱缺口",
    ])
    for leg_id, used in _LEG_USED.items():
        row = ["XX0", "XX", "北京", "北京", "去程", "2026-05-24",
               "08:00", "18:00", leg_id, "1"]
        for cabin in ("F", "C", "Y"):
            n = used[cabin]
            row += ["", str(n) if n else "", "", ""]
        writer.writerow(row)
    return buf.getvalue()


def _solution_csv(with_unassigned=True):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "人员ID", "口岸", "舱位", "去程航班", "回程航班", "总费用", "成本完整",
        "成本说明", "方案序号", "去程航段列表", "回程航段列表", "航司列表",
        "求解状态", "属地城市", "户籍号", "未分配原因",
    ])
    i = 0
    for port, index, cabin, count in _ASSIGNMENTS:
        for _ in range(count):
            i += 1
            writer.writerow([
                f"A{i:03d}", port, cabin, "XX100", "XX200", "1000", "true",
                "", str(index), "", "", "", "已分配", "", "", "",
            ])
    if with_unassigned:
        writer.writerow([
            "U001", "", "", "", "", "", "", "", "", "", "", "",
            "未分配", "上海", "HH001", "机位不足或候选均被阻断,未能分配",
        ])
    return buf.getvalue()


def _install(monkeypatch, *, stats=True, legacy=False):
    report, store = _preflight_docs()
    objects = {
        f"sessions/{SID}/solve_result.json": {
            "status": "OPTIMAL", "num_assigned": 79, "num_unassigned": 1,
            "convenience_score": 0, "cost_score": 0,
        },
        f"sessions/{SID}/review_decision.json": {"task_token": "fake-token"},
        f"sessions/{SID}/constraints.json": _constraints_doc(),
        f"sessions/{SID}/resources.json": (
            {"version": 1, "resources": {"flight_pair": []}} if legacy
            else _resources_doc()
        ),
        f"sessions/{SID}/preflight_report.json": None if legacy else report,
        f"sessions/{SID}/preflight_confirmations.json": None if legacy else store,
    }
    stats_text = _stats_csv()
    sol_text = _solution_csv()

    class _S3Stub:
        def get_object(self, Bucket=None, Key=None, **kwargs):
            if Key.endswith("stats.csv") and stats:
                return {"Body": io.BytesIO(stats_text.encode("utf-8"))}
            if Key.endswith("solution.csv"):
                return {"Body": io.BytesIO(sol_text.encode("utf-8"))}
            raise AssertionError(f"unexpected S3 get_object: {Key}")

    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    monkeypatch.setattr(web_app, "s3", _S3Stub())


def _cell(matrix, name, cabin):
    row = next(r for r in matrix["rows"] if r["name"] == name)
    assert not row["all_blank"], f"{name} is all_blank"
    return row["cells"][cabin]


# ── 逐格分类 ──────────────────────────────────────────────────────────────


def test_matrix_classification_all_cell_kinds(monkeypatch):
    _install(monkeypatch)
    matrix = web_app._result_matrix(SID)
    assert matrix is not None
    assert matrix["ratio_pct"] == 80
    # EK 全空白:整行合并一格
    ek = next(r for r in matrix["rows"] if r["name"] == "北京-1")
    assert ek["all_blank"] is True
    assert ek["blank_label"] == "EK 已预订+追加全空白 -> 整案不可用"
    assert ek["cells"] is None
    # 备注帽用尽(3/3,先于占满判定)
    c = _cell(matrix, "北京-2", "C")
    assert (c["status"], c["text"]) == ("remark_full", "备注封死 3/3")
    # 占满:floor(40*0.8)=32,占用 32
    y = _cell(matrix, "北京-2", "Y")
    assert (y["status"], y["text"]) == ("full", "占满 32/32")
    # 空白:F 舱已预订+追加全空白
    assert _cell(matrix, "北京-2", "F")["status"] == "blank"
    # 备注「已没有公务舱」=0
    c = _cell(matrix, "上海-2", "C")
    assert (c["status"], c["text"]) == ("remark0", "备注封死")
    assert _cell(matrix, "上海-2", "Y")["text"] == "占满 24/24"
    # 活格:floor(20*0.8)=16,占用 9,剩 7
    c = _cell(matrix, "香港-3", "C")
    assert (c["status"], c["text"]) == ("alive", "剩 7")
    # 活格受备注帽取小:段余量 14 与帽余量 5-2=3 取小
    c = _cell(matrix, "香港-2", "C")
    assert (c["status"], c["text"]) == ("alive", "剩 3")


def test_matrix_shared_leg_mark_and_note(monkeypatch):
    _install(monkeypatch)
    matrix = web_app._result_matrix(SID)
    # 共享段 AF1025 合并 min(15,12)=12,floor(12*0.8)=9,占用 9 -> 两方案 C 格均占满 9/9
    for name in ("北京-4", "上海-5"):
        c = _cell(matrix, name, "C")
        assert (c["status"], c["text"]) == ("full", "占满 9/9")
        assert c["shared"] == "AF1025"
        # F/Y 空白格不带共享标记
        assert _cell(matrix, name, "F")["shared"] is None
    # 非共享方案不带标记
    assert _cell(matrix, "北京-2", "C")["shared"] is None
    # 图例下去重说明
    assert len(matrix["shared_notes"]) == 1
    note = matrix["shared_notes"][0]["text"]
    assert "AF1025" in note and "北京-4" in note and "上海-5" in note
    assert "公务舱" in note and "去重" in note


def test_matrix_numbers_match_pipeline_effective(monkeypatch):
    """逐格数字与 pipeline.effective 直接计算一致(同源校验)。"""
    _install(monkeypatch)
    matrix = web_app._result_matrix(SID)
    import json
    import tempfile
    from pathlib import Path

    from pipeline.resources import load_resources
    from pipeline.effective import (
        build_effective_leg_view,
        derive_effective_config,
    )

    report, store = _preflight_docs()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "resources.json"
        path.write_text(json.dumps(_resources_doc(), ensure_ascii=False),
                        encoding="utf-8")
        resources = load_resources(path)
    view = build_effective_leg_view(resources, derive_effective_config(report, store))
    # 从 solution.csv 分配清单独立统计逐方案舱位用量
    pair_used_map = {}
    for port, index, cabin, count in _ASSIGNMENTS:
        key = (port, index, cabin)
        pair_used_map[key] = pair_used_map.get(key, 0) + count
    by_name = {r["name"]: r for r in matrix["rows"]}
    for pair in resources.flight_pairs:
        port, index = pair.attrs["口岸"], pair.attrs["方案序号"]
        row = by_name[f"{port}-{index}"]
        if row["all_blank"]:
            # 整案空白:全部航段全部舱位有效机位为 None 或 0
            for leg_id in view.pair_legs[pair.id]:
                for cabin in ("F", "C", "Y"):
                    cap = view.by_id[leg_id].capacities.get(cabin)
                    assert cap is None or cap <= 0
            continue
        for cabin in ("F", "C", "Y"):
            cell = row["cells"][cabin]
            caps = [view.by_id[leg_id].capacities.get(cabin)
                    for leg_id in view.pair_legs[pair.id]]
            if any(cap is None or cap <= 0 for cap in caps):
                assert cell["status"] == "blank"
                continue
            limits = [int(math.floor(cap * 0.8)) for cap in caps]
            used = [_LEG_USED[leg_id][cabin] for leg_id in view.pair_legs[pair.id]]
            remark_caps = [
                (view.by_id[leg_id].usage_caps.get(cabin) or {}).get(pair.id)
                for leg_id in view.pair_legs[pair.id]
            ]
            remark_caps = [c for c in remark_caps if c is not None]
            pair_used = pair_used_map.get((port, index, cabin), 0)
            if cell["status"] == "full":
                shown_used, shown_limit = cell["text"].split(" ")[1].split("/")
                worst = min(range(len(limits)), key=lambda i: limits[i] - used[i])
                assert int(shown_limit) == limits[worst]
                assert int(shown_used) == used[worst]
            elif cell["status"] == "alive":
                remaining = min(l - u for l, u in zip(limits, used))
                if remark_caps:
                    remaining = min(remaining, min(remark_caps) - pair_used)
                assert int(cell["text"].split(" ")[1]) == remaining
            elif cell["status"] == "remark_full":
                shown_used, shown_cap = cell["text"].split(" ")[1].split("/")
                assert int(shown_cap) == min(remark_caps)
                assert int(shown_used) == pair_used


# ── 模板渲染 ──────────────────────────────────────────────────────────────


def test_result_page_renders_matrix_card(client, monkeypatch):
    _install(monkeypatch)
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    # 卡片、图例、口径一句话;调整页下线后矩阵卡与未分配名单卡均无「在线调整」入口
    assert 'id="matrix-card"' in html
    assert "在线调整" not in html
    assert f'href="/session/{SID}/adjust"' not in html
    assert "图例" in html
    assert "已预订团位+计划追加机位" in html
    assert "当前客座率上限 80%" in html
    # EK 合并格
    assert 'colspan="3" class="m-ek"' in html
    assert "EK 已预订+追加全空白 -&gt; 整案不可用" in html
    # 逐格文案
    assert "备注封死 3/3" in html
    assert "占满 32/32" in html
    assert "剩 7" in html
    # 共享段小字与去重说明
    assert "▲共享航班 AF1025" in html
    assert "同一批机位与同一批人" in html
    assert "去重" in html
    # 矩阵卡在未分配名单卡上方
    assert html.index('id="matrix-card"') < html.index("未分配名单")


def test_result_page_matrix_placeholder_when_stats_missing(client, monkeypatch):
    """产物缺失(stats.csv):友好占位,不 500。"""
    _install(monkeypatch, stats=False)
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'id="matrix-card"' in html
    assert "机位状态待求解后生成" in html
    assert '<table class="matrix-table">' not in html


def test_result_page_no_matrix_card_for_legacy(client, monkeypatch):
    """旧格式任务(无预检/无 leg):不渲染矩阵卡。"""
    _install(monkeypatch, legacy=True)
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'id="matrix-card"' not in html


# ── 客座率系数口径 ────────────────────────────────────────────────────────


def test_matrix_capacity_ratio_semantics():
    assert web_app._matrix_capacity_ratio(_constraints_doc(1.0)) == 1.0
    assert web_app._matrix_capacity_ratio(_constraints_doc(0.8)) == 0.8
    # 规则缺参:按编译器默认 0.8
    doc = _constraints_doc()
    doc["constraints"][0]["params"] = {}
    assert web_app._matrix_capacity_ratio(doc) == 0.8
    # 规则禁用:不设限 1.0
    doc = _constraints_doc()
    doc["constraints"][0]["enabled"] = False
    assert web_app._matrix_capacity_ratio(doc) == 1.0
    # 无该规则:不设限 1.0
    assert web_app._matrix_capacity_ratio({"constraints": []}) == 1.0
    assert web_app._matrix_capacity_ratio(None) == 1.0
