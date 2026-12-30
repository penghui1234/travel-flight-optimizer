# -*- coding: utf-8 -*-
"""缺口指引条 + 未分配名单需求舱位增强的定向测试(拍板 2026-12-31)。

覆盖:
- 缺口指引:按舱位汇总待分需求(职级规则需求舱位,与求解器同口径)、
  每舱位瓶颈格清单(占满/备注封死/空白,含 EK 整案空白)、每格
  「N 名待分候选经过」真实计数(候选=全部方案对 x 可坐舱位);
- 需求舱位列:商务舱(可坐 C/Y)/经济舱(Y)/头等舱(可坐 F/C/Y),
  职级规则缺失显示「—」且原因保持原文;
- 两段式原因:首句「需X舱:N 个X舱候选全灭(死因构成)」与部分死亡变体,
  原候选对长文收敛为小字仍在;
- 点行展开小矩阵:候选对 x 可坐舱位,逐格状态与看板大矩阵同格同色;
- 边界:旧格式结果页无新列(旧样式不变)、无未分人员时看板无指引条、
  职级规则缺失人数在指引条单独标注。
"""

from __future__ import annotations

import csv
import io
import json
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
from test_result_matrix import (  # noqa: E402
    SID,
    _constraints_doc,
    _preflight_docs,
    _resources_doc,
    _stats_csv,
)

# 未分人员职级规则(可乘坐舱位):U005 故意不写进 resources.json,模拟规则缺失
_PERSONS = [
    {"id": "U001", "requested": "商务舱"},   # 需 C,可坐 C/Y
    {"id": "U002", "requested": "经济舱"},   # 需 Y,可坐 Y
    {"id": "U003", "requested": "经济舱"},   # 需 Y,可坐 Y
    {"id": "U004", "requested": "头等舱"},   # 需 F,可坐 F/C/Y
]

# solution.csv 未分名单(与 _PERSONS 对应;U005 只出现在名单里)
_UNASSIGNED = ["U001", "U002", "U003", "U004", "U005"]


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


def _resources_with_persons():
    doc = _resources_doc()
    doc["resources"]["person"] = [
        {"id": p["id"], "attrs": {
            "可乘坐舱位": p["requested"], "户籍号": f"HH-{p['id']}",
            "属地城市": "上海", "城市群": "华东", "身份": "员工",
            "出席意向": "出席", "国际交通": "公司安排",
        }}
        for p in _PERSONS
    ]
    return doc


def _solution_csv(with_unassigned=True):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "人员ID", "口岸", "舱位", "去程航班", "回程航班", "总费用", "成本完整",
        "成本说明", "方案序号", "去程航段列表", "回程航段列表", "航司列表",
        "求解状态", "属地城市", "户籍号", "未分配原因",
    ])
    i = 0
    for port, index, cabin, count in [
        ("北京", 2, "C", 3), ("北京", 2, "Y", 32), ("北京", 4, "C", 9),
        ("上海", 2, "Y", 24), ("香港", 2, "C", 2), ("香港", 3, "C", 9),
    ]:
        for _ in range(count):
            i += 1
            writer.writerow([
                f"A{i:03d}", port, cabin, "XX100", "XX200", "1000", "true",
                "", str(index), "", "", "", "已分配", "", "", "",
            ])
    if with_unassigned:
        for pid in _UNASSIGNED:
            writer.writerow([
                pid, "", "", "", "", "", "", "", "", "", "", "",
                "未分配", "上海", f"HH-{pid}",
                "13/13 个候选航班对均被硬规则阻断:[R1] 口岸不符(13 个候选)",
            ])
    return buf.getvalue()


def _install(monkeypatch, *, with_unassigned=True, legacy=False):
    report, store = _preflight_docs()
    objects = {
        f"sessions/{SID}/solve_result.json": {
            "status": "OPTIMAL", "num_assigned": 79,
            "num_unassigned": len(_UNASSIGNED) if with_unassigned else 0,
            "convenience_score": 0, "cost_score": 0,
        },
        f"sessions/{SID}/review_decision.json": {"task_token": "fake-token"},
        f"sessions/{SID}/constraints.json": _constraints_doc(),
        f"sessions/{SID}/resources.json": (
            {"version": 1, "resources": {"flight_pair": []}} if legacy
            else _resources_with_persons()
        ),
        f"sessions/{SID}/preflight_report.json": None if legacy else report,
        f"sessions/{SID}/preflight_confirmations.json": None if legacy else store,
    }
    stats_text = _stats_csv()
    sol_text = _solution_csv(with_unassigned)

    class _S3Stub:
        def get_object(self, Bucket=None, Key=None, **kwargs):
            if Key.endswith("stats.csv"):
                return {"Body": io.BytesIO(stats_text.encode("utf-8"))}
            if Key.endswith("solution.csv"):
                return {"Body": io.BytesIO(sol_text.encode("utf-8"))}
            raise AssertionError(f"unexpected S3 get_object: {Key}")

    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    monkeypatch.setattr(web_app, "s3", _S3Stub())


# ── 缺口指引数据口径 ─────────────────────────────────────────────────────


def test_gap_guide_demand_counts_and_bottlenecks(monkeypatch):
    _install(monkeypatch)
    matrix = web_app._result_matrix(SID)
    guide = web_app._gap_guide(SID, matrix)
    assert guide is not None
    # 待分需求按职级规则需求舱位:Y=2(U002/U003)、C=1(U001)、F=1(U004)
    assert guide["demand"] == {"F": 1, "C": 1, "Y": 2}
    # U005 职级规则缺失:单独标注,不计入任何舱位
    assert guide["unknown"] == 1
    assert guide["total"] == 5
    by_cabin = {c["cabin"]: c for c in guide["cabins"]}
    # 展示顺序 Y/C/F
    assert [c["cabin"] for c in guide["cabins"]] == ["Y", "C", "F"]
    # Y 瓶颈格:占满(北京-2 32/32、上海-2 24/24)+空白(北京-4/上海-5/香港-3
    # +EK 整案);香港-2 活格不进清单;候选经过人数=可坐 Y 的 4 人
    y = by_cabin["Y"]
    assert y["demand"] == 2
    kinds = [c["kind"] for c in y["bottlenecks"]]
    assert kinds.count("占满") == 2
    assert kinds.count("空白") == 4
    assert all(c["candidates"] == 4 for c in y["bottlenecks"])
    assert not any(c["pair"] == "香港-2" for c in y["bottlenecks"])
    # 占满排在空白前(瓶颈按 占满 > 备注封死 > 空白 排序)
    assert kinds == sorted(kinds, key={"占满": 0, "备注封死": 1, "空白": 2}.get)
    # C 瓶颈格:备注封死(北京-2 3/3、上海-2)+占满(北京-4/上海-5 9/9)
    # +空白(EK 整案);活格 香港-2/香港-3 不进;候选=可坐 C 的 2 人
    c = by_cabin["C"]
    assert c["demand"] == 1
    kinds = [cell["kind"] for cell in c["bottlenecks"]]
    assert kinds.count("占满") == 2 and kinds.count("备注封死") == 2
    assert kinds.count("空白") == 1
    assert all(cell["candidates"] == 2 for cell in c["bottlenecks"])
    # F 全列空白(6 空白格+EK 整案);候选=可坐 F 的 1 人(U004)
    f = by_cabin["F"]
    assert f["demand"] == 1
    assert len(f["bottlenecks"]) == 7
    assert all(cell["kind"] == "空白" for cell in f["bottlenecks"])
    assert all(cell["candidates"] == 1 for cell in f["bottlenecks"])


def test_gap_guide_none_without_unassigned_or_matrix(monkeypatch):
    _install(monkeypatch, with_unassigned=False)
    matrix = web_app._result_matrix(SID)
    assert web_app._gap_guide(SID, matrix) is None
    _install(monkeypatch)
    assert web_app._gap_guide(SID, None) is None


# ── 未分配名单增强数据口径 ───────────────────────────────────────────────


def test_unassigned_details_labels_and_first_reason(monkeypatch):
    _install(monkeypatch)
    rows = web_app._load_unassigned_rows(SID)
    details = web_app._unassigned_cabin_details(SID, rows)
    assert details is not None and set(details) == set(_UNASSIGNED)
    # 需求舱位列文案
    assert details["U001"]["demand_label"] == "商务舱(可坐 C/Y)"
    assert details["U002"]["demand_label"] == "经济舱(Y)"
    assert details["U004"]["demand_label"] == "头等舱(可坐 F/C/Y)"
    # U005 职级规则缺失:明细 None(列显示「—」,原因保持原文)
    assert details["U005"] is None
    # 两段式首句(部分死亡):U001 需 C,7 候选 5 死 2 活(香港-2/香港-3)
    assert details["U001"]["first_reason"] == (
        "需商务舱:7 个商务舱候选中 5 死(占满 2、备注封死 2、空白 1)、"
        "2 活但机位竞争未分到"
    )
    # 两段式首句(全灭):U004 需 F,7 候选全部空白
    assert details["U004"]["first_reason"] == (
        "需头等舱:7 个头等舱候选全灭(空白 7)"
    )
    # U002 需 Y:占满 2、空白 4、活 1(香港-2)
    assert details["U002"]["first_reason"] == (
        "需经济舱:7 个经济舱候选中 6 死(占满 2、空白 4)、"
        "1 活但机位竞争未分到"
    )


def test_unassigned_details_mini_matrix_matches_board(monkeypatch):
    """小矩阵逐格状态与看板大矩阵同格同色;列=可坐舱位子集;EK 行整案合并。"""
    _install(monkeypatch)
    matrix = web_app._result_matrix(SID)
    rows = web_app._load_unassigned_rows(SID)
    details = web_app._unassigned_cabin_details(SID, rows)
    board = {r["name"]: r for r in matrix["rows"]}
    d = details["U001"]  # 可坐 C/Y
    assert d["allowed"] == ["C", "Y"]
    assert len(d["mini"]) == len(matrix["rows"])
    for m in d["mini"]:
        brow = board[m["name"]]
        if brow["all_blank"]:
            assert m["all_blank"] is True
            assert m["label"] == brow["blank_label"]
            continue
        assert m["all_blank"] is False
        assert [c["cabin"] for c in m["cells"]] == ["C", "Y"]
        for cell in m["cells"]:
            bcell = brow["cells"][cell["cabin"]]
            assert cell["status"] == bcell["status"]
            assert cell["text"] == bcell["text"]
    # 需 F 的人可坐 F/C/Y,小矩阵三列
    assert [c["cabin"] for c in details["U004"]["mini"][1]["cells"]] == ["F", "C", "Y"]


def test_unassigned_details_none_for_legacy(monkeypatch):
    """旧格式任务:增强整体关闭(名单保持旧样式)。"""
    _install(monkeypatch, legacy=True)
    rows = web_app._load_unassigned_rows(SID)
    assert web_app._unassigned_cabin_details(SID, rows) is None


# ── 页面渲染 ─────────────────────────────────────────────────────────────


def test_board_page_renders_gap_guide(client, monkeypatch):
    _install(monkeypatch)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'id="gap-guide"' in html
    # 指引条在摘要条下方、矩阵表上方
    assert html.index('class="board-summary"') < html.index('id="gap-guide"')
    assert html.index('id="gap-guide"') < html.index('<table class="matrix-table">')
    # 待分需求大数(含职级规则缺失标注)
    assert "Y 经济舱 <b>2</b> 名" in html
    assert "C 公务舱 <b>1</b> 名" in html
    assert "F 头等舱 <b>1</b> 名" in html
    assert "1 名职级规则缺失未计入" in html
    # 瓶颈格与候选经过计数(与 _gap_guide 数据逐格对账)
    guide = web_app._gap_guide(SID, web_app._result_matrix(SID))
    for gc in guide["cabins"]:
        assert f"{gc['cabin']} {gc['name']}" in html
        assert f"待分 {gc['demand']} 名" in html
        for cell in gc["bottlenecks"]:
            # 「->」在 HTML 转义为 -&gt;(与看板 EK 格同一转义口径)
            label = cell["label"].replace("->", "-&gt;")
            assert f"{cell['pair']} {label}" in html
            assert f"{cell['candidates']} 名待分候选经过" in html


def test_board_page_no_gap_guide_without_unassigned(client, monkeypatch):
    _install(monkeypatch, with_unassigned=False)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'id="gap-guide"' not in html
    assert '<table class="matrix-table">' in html


def test_result_page_unassigned_enhancement(client, monkeypatch):
    _install(monkeypatch)
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    # 需求舱位列与各形态文案
    assert "<th>需求舱位</th>" in html
    assert "商务舱(可坐 C/Y)" in html
    assert "经济舱(Y)" in html
    assert "头等舱(可坐 F/C/Y)" in html
    # 两段式原因:首句加粗死因构成,原候选对长文收敛小字仍在
    assert "需商务舱:7 个商务舱候选中 5 死(占满 2、备注封死 2、空白 1)、2 活但机位竞争未分到" in html
    assert "需头等舱:7 个头等舱候选全灭(空白 7)" in html
    assert 'class="u-reason-orig"' in html
    assert "13/13 个候选航班对均被硬规则阻断" in html
    # 点行展开:小矩阵暗藏行+图例,逐格死因与看板同文案
    assert 'class="u-expandable"' in html
    assert 'tr class="u-detail"' in html or "u-detail" in html
    assert "候选对 x 可坐舱位生死小矩阵" in html
    assert "绿 = 有剩余" in html and "红 = 占满（含占用/上限）" in html
    assert "黄 = 备注封死" in html and "灰 = 空白" in html
    assert "占满 9/9" in html and "备注封死 3/3" in html
    # U005 规则缺失:需求舱位列「—」
    assert "<td style=\"font-size:0.8rem;white-space:nowrap\">—</td>" in html


def test_result_page_legacy_keeps_old_unassigned_table(client, monkeypatch):
    """旧格式任务:无需求舱位列,原因列旧样式,不显示新内容。"""
    _install(monkeypatch, legacy=True)
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "<th>需求舱位</th>" not in html
    # 样式块里有同名 CSS 选择器,断言 HTML 用法不出现
    assert 'class="u-expandable"' not in html
    assert 'class="u-reason-orig"' not in html
    assert "未分配原因" in html
