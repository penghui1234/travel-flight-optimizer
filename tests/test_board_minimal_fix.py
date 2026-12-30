# -*- coding: utf-8 -*-
"""一键修复:按需缺口预填 + 最小修复真跑搜索的定向测试(拍板 2026-12-31)。

覆盖:
- 按需预填:面板只列有死格的方案、每行只给死舱位预填框;预填量=
  该格「候选经过此格的待分人数」,与缺口指引条逐格一致(同一计算);
  补录语义=现值+预填量;整案不可用(EK)三舱位全死;
- 最小修复搜索(mock 求解):顺序(客座率100% → +备注全恢复 → +全部
  死格按需补录)、各步清零即停、阶段一未证最优按未清零继续加码
  (安全方向)、精简轮(按量升序试撤/撤后仍0则撤/最多4次求解)、
  按需量 x1.5 上探、未清零报告当前最优组合与剩余未分、总时长上限
  给当前最优、墙钟超时按未清零;
- 护栏:纯只读(搜索全程零落盘、resources.json 零变化)、单任务同一
  时刻仅一轮(409)、无决策等待 409、无补录项路径;
- 面板接线:FIX_DEMAND 预填、最小修复按钮/进度/结果区、禁用词不出现。
"""

from __future__ import annotations

import io
import json
import os
import sys
import time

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
from test_gap_guide_detail import (  # noqa: E402
    _resources_with_persons,
    _solution_csv,
)

# 本数据死舱位:Y6(北京-2/上海-2占满,北京-4/上海-5/香港-3/北京-1空白)
# + C5(北京-2/上海-2备注封死,北京-4/上海-5占满,北京-1空白) + F7(全列空白) = 18
DEAD_CELL_COUNT = 18


@pytest.fixture()
def client(monkeypatch):
    def _fake_auth():
        web_app.g.current_user = {
            "sub": "tester", "email": "tester@example.com",
            "role": "admin", "status": "active",
        }
        return None

    web_app._clear_read_caches()
    web_app._MINFIX_ACTIVE.clear()  # 单轮守卫是进程级状态,用例间必须清零
    monkeypatch.setattr(web_app, "_authenticate_request", _fake_auth)
    web_app.app.config["TESTING"] = True
    yield web_app.app.test_client()
    web_app._clear_read_caches()
    web_app._MINFIX_ACTIVE.clear()


@pytest.fixture()
def store(monkeypatch):
    """单字典伪 S3 + 落盘追踪(puts):搜索只读断言用。"""
    objects = {}
    puts = []

    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))

    def _put(key, data):
        puts.append(key)
        objects[key] = data

    monkeypatch.setattr(web_app, "_put_s3_json", _put)

    class _S3Stub:
        def get_object(self, Bucket=None, Key=None, **kwargs):
            if Key.endswith("stats.csv"):
                return {"Body": io.BytesIO(_stats_csv().encode("utf-8"))}
            if Key.endswith("solution.csv"):
                return {"Body": io.BytesIO(_solution_csv().encode("utf-8"))}
            raise AssertionError(f"unexpected S3 get_object: {Key}")

    monkeypatch.setattr(web_app, "s3", _S3Stub())
    return objects, puts


def _install(objects, *, with_persons=True):
    """决策等待中的已求解新格式任务(含未分名单与职级规则)。"""
    report, confirmations = _preflight_docs()
    objects[f"sessions/{SID}/meta.json"] = {
        "session_id": SID, "owner_sub": "tester",
        "step": "done", "execution_arn": "",
    }
    objects[f"sessions/{SID}/solve_result.json"] = {
        "status": "OPTIMAL", "num_assigned": 79, "num_unassigned": 5,
        "convenience_score": 0, "cost_score": 0,
    }
    objects[f"sessions/{SID}/constraints.json"] = _constraints_doc()
    objects[f"sessions/{SID}/resources.json"] = (
        _resources_with_persons() if with_persons else _resources_doc()
    )
    objects[f"sessions/{SID}/preflight_report.json"] = report
    objects[f"sessions/{SID}/preflight_confirmations.json"] = confirmations
    objects[f"sessions/{SID}/review_decision.json"] = {
        "session_id": SID, "step": "decision", "task_token": "fake-token",
    }


def _trial(unassigned, *, optimal=True, status="OPTIMAL"):
    return {
        "status": status,
        "num_assigned": 80 - (unassigned or 0),
        "num_unassigned": unassigned,
        "headcount_optimal": optimal,
    }


def _fake_trial(monkeypatch, results, *, sleep_sec=0.0):
    """按队列依次返回求解结果;调用计数与收到的文档可断言。"""
    calls = {"n": 0, "docs": []}

    def _fake(constraints_doc, resources_doc, preflight_report, confirmations):
        idx = min(calls["n"], len(results) - 1)
        calls["n"] += 1
        calls["docs"].append((constraints_doc, resources_doc))
        if sleep_sec:
            time.sleep(sleep_sec)
        return results[idx]

    monkeypatch.setattr(web_app, "_solve_docs_trial", _fake)
    return calls


def _run_search(client, max_steps=15):
    """驱动一轮搜索直到 done;返回最终响应 data。"""
    state = None
    seen = []
    for _ in range(max_steps):
        resp = client.post(f"/session/{SID}/board/minimal-fix",
                           json={"state": state})
        assert resp.status_code == 200, resp.data.decode("utf-8")
        data = resp.get_json()
        seen.append(data)
        if data["done"]:
            return data, seen
        state = data["state"]
        assert state and state.get("v") == 1
    raise AssertionError("搜索未在限定步数内结束")


# ── 改动 1:按需缺口预填 ──────────────────────────────────────────────────


def test_fix_demand_map_skips_alive_cells_and_rows():
    """活格不给预填框;全活方案不列入;整案不可用三舱位全死。"""
    matrix = {"rows": [
        {"pair_id": "P1", "name": "北京-1", "all_blank": False,
         "cells": {"F": {"status": "alive"}, "C": {"status": "full"},
                   "Y": {"status": "alive"}}},
        {"pair_id": "P2", "name": "上海-2", "all_blank": False,
         "cells": {"F": {"status": "alive"}, "C": {"status": "alive"},
                   "Y": {"status": "alive"}}},
        {"pair_id": "P3", "name": "香港-1", "all_blank": True, "cells": None},
        {"pair_id": "P4", "name": "北京-2", "all_blank": False,
         "cells": {"F": {"status": "blank"}, "C": {"status": "remark0"},
                   "Y": {"status": "remark_full"}}},
    ]}
    m = web_app._fix_demand_map(matrix, {"F": 1, "C": 2, "Y": 3})
    assert set(m) == {"P1", "P3", "P4"}
    assert list(m["P1"]) == ["C"]
    assert m["P1"]["C"] == {"kind": "占满", "candidates": 2}
    assert list(m["P3"]) == ["F", "C", "Y"]
    assert m["P3"]["Y"] == {"kind": "空白", "candidates": 3}
    assert m["P4"]["C"]["kind"] == "备注封死"
    assert m["P4"]["Y"]["kind"] == "备注封死"
    assert m["P4"]["F"] == {"kind": "空白", "candidates": 1}


def test_demand_prefill_matches_gap_guide_cell_by_cell(store):
    """按需预填计数与缺口指引条逐格一致(同一计算,不新造数据)。"""
    objects, _puts = store
    _install(objects)
    matrix = web_app._result_matrix(SID)
    stats = web_app._unassigned_cabin_reach(SID)
    assert stats is not None
    guide = web_app._gap_guide(SID, matrix, stats)
    fix = web_app._fix_demand_map(matrix, stats["reach"])
    name2pid = {r["name"]: r["pair_id"] for r in matrix["rows"]}
    seen = set()
    for gc in guide["cabins"]:
        for cell in gc["bottlenecks"]:
            pid = name2pid[cell["pair"]]
            fd = fix[pid][gc["cabin"]]
            assert fd["candidates"] == cell["candidates"]
            assert fd["kind"] == cell["kind"]
            seen.add((pid, gc["cabin"]))
    # 反向:预填 map 里的每一格都在缺口指引瓶颈格清单里(同一套死格)
    for pid, cabins in fix.items():
        for cabin in cabins:
            assert (pid, cabin) in seen
    assert sum(len(c) for c in fix.values()) == DEAD_CELL_COUNT


def test_panel_lists_only_dead_cell_plans_and_cabins(client, store):
    """面板只列死格方案的死舱位,预填量与逐格标注和缺口指引同数。"""
    objects, _puts = store
    _install(objects)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    panel = html[html.index('id="fixModal"'):html.index('id="fixDemand"')]
    # 本数据 7 个方案全有死格(香港-2 只有 F 空白),死舱位共 18 格
    assert panel.count('class="fix-plan-check"') == 7
    assert panel.count("fix-plan-input") == DEAD_CELL_COUNT
    # 香港-2:C/Y 活格不给预填框,只有 F 空白格
    assert 'data-pid="PAIR-香港-2" data-cabin="F"' in panel
    assert 'data-pid="PAIR-香港-2" data-cabin="C"' not in panel
    assert 'data-pid="PAIR-香港-2" data-cabin="Y"' not in panel
    # 北京-2:C(备注封死,2 名)与 Y(占满,4 名),F 空白 1 名
    assert 'data-pid="PAIR-北京-2" data-cabin="C"' in panel
    assert 'data-pid="PAIR-北京-2" data-cabin="Y"' in panel
    # 逐格计数与缺口指引一致:Y=4(可坐 Y 的待分 4 人)、C=2、F=1
    assert panel.count('data-candidates="4"') == 6   # Y 死格 6 格
    assert panel.count('data-candidates="2"') == 5   # C 死格 5 格
    assert panel.count('data-candidates="1"') == 7   # F 死格 7 格
    assert "4 名待分人员的候选经过此格" in panel
    assert "2 名待分人员的候选经过此格" in panel
    assert "1 名待分人员的候选经过此格" in panel
    # 死因逐格标注
    assert "（占满）" in panel and "（备注封死）" in panel and "（空白）" in panel


# ── 改动 2:最小修复真跑搜索(顺序/停止/精简/上探/超时) ─────────────────────


def test_search_step1_zeros_stops_immediately(client, store, monkeypatch):
    """第 1 步仅客座率 100% 即清零:只真跑一次,组合只有客座率。"""
    objects, _puts = store
    _install(objects)
    calls = _fake_trial(monkeypatch, [_trial(0)])
    data, seen = _run_search(client)
    assert calls["n"] == 1
    assert data["result"]["zeroed"] is True
    assert data["result"]["unassigned"] == 0
    assert data["result"]["solves"] == 1
    combo = data["result"]["combo"]
    assert combo == {"ratio": 100, "remark_restore": False, "supplements": []}
    assert len(data["result"]["items"]) == 1
    assert "仅客座率 100% 即清零" in data["result"]["items"][0]["why"]


def test_search_order_step2_adds_remark_restore(client, store, monkeypatch):
    """第 1 步未清零 → 第 2 步加备注全恢复;清零即停,组合两项。"""
    objects, _puts = store
    _install(objects)
    # 给北京-2 装上备注帽,验证第 2 步真跑文档删掉它(与面板开关同一语义)
    resources = objects[f"sessions/{SID}/resources.json"]
    for pair in resources["resources"]["flight_pair"]:
        if pair["id"] == "PAIR-北京-2":
            pair["attrs"]["备注剩余公务舱"] = 3
    calls = _fake_trial(monkeypatch, [_trial(5), _trial(0)])
    data, seen = _run_search(client)
    assert calls["n"] == 2
    assert seen[0]["done"] is False
    assert seen[0]["state"]["phase"] == "step2"
    assert "继续加码:备注全恢复" in seen[0]["progress"]["message"]
    combo = data["result"]["combo"]
    assert combo["ratio"] == 100 and combo["remark_restore"] is True
    assert combo["supplements"] == []
    # 第 1 步真跑文档:备注帽原样保留(只调客座率)
    _c, step1_resources = calls["docs"][0]
    step1_pairs = {p["id"]: p for p in step1_resources["resources"]["flight_pair"]}
    assert step1_pairs["PAIR-北京-2"]["attrs"].get("备注剩余公务舱") == 3
    # 第 2 步真跑文档:全部备注帽已删
    _c, step2_resources = calls["docs"][1]
    for pair in step2_resources["resources"]["flight_pair"]:
        assert "备注剩余公务舱" not in (pair.get("attrs") or {})


def test_search_step3_supplements_then_refine(client, store, monkeypatch):
    """第 3 步加全部死格按需补录;清零进精简轮:按量升序试撤,
    撤后仍 0 则撤掉,最多 4 次求解。"""
    objects, _puts = store
    _install(objects)
    # step1=5, step2=3, step3=0 → 精简轮 4 次全 0
    calls = _fake_trial(
        monkeypatch,
        [_trial(5), _trial(3), _trial(0)] + [_trial(0)] * 4,
    )
    data, seen = _run_search(client)
    assert calls["n"] == 7
    result = data["result"]
    assert result["zeroed"] is True
    assert result["solves"] == 7
    # 第 3 步真跑文档:全部 18 个死格按需补录(现值+N)
    _c, resources_doc = calls["docs"][2]
    pairs = {p["id"]: p for p in resources_doc["resources"]["flight_pair"]}
    bj2_y = pairs["PAIR-北京-2"]["attrs"]["已预订团位"]["Y"]
    assert bj2_y == 40 + 4  # 现值 40 + 4 名待分候选
    bj1_f = pairs["PAIR-北京-1"]["attrs"]["已预订团位"]["F"]
    assert bj1_f == 1  # 空白现值视为 0 + 1 名待分候选
    # 精简轮:4 次试撤全撤掉,全部是最小量(F=1,按方案名升序前 4 个)
    removed = result["removed"]
    assert len(removed) == 4
    combo_sups = result["combo"]["supplements"]
    assert len(combo_sups) == DEAD_CELL_COUNT - 4
    kept_labels = {f"{s['name']} {s['cabin']}" for s in combo_sups}
    removed_labels = {s["label"].rsplit(" 补录", 1)[0] for s in result["removed"]}
    # 被撤的是 F 舱最小量项
    assert all(label.endswith(" F") for label in removed_labels)
    # 未轮到试撤的保留项带依据
    why_text = json.dumps(result["items"], ensure_ascii=False)
    assert "精简轮未轮到试撤(求解次数上限)" in why_text
    assert "撤除后仍清零" in json.dumps(removed, ensure_ascii=False)
    assert not (kept_labels & removed_labels)


def test_search_refine_keeps_when_removal_breaks(client, store, monkeypatch):
    """精简轮撤后未分回升则保留并带依据。"""
    objects, _puts = store
    _install(objects)
    # step1=5, step2=3, step3=0;精简第 1 撤 → 2(保留),其后 3 撤 → 0(撤掉)
    calls = _fake_trial(
        monkeypatch,
        [_trial(5), _trial(3), _trial(0), _trial(2)] + [_trial(0)] * 3,
    )
    data, seen = _run_search(client)
    assert calls["n"] == 7
    result = data["result"]
    assert result["zeroed"] is True
    assert len(result["removed"]) == 3
    # 被保留的是量最小、方案名升序第 1 的 F 舱项(上海-2 F),
    # 仍在最终组合里且带「试撤后未分回升,保留」依据
    kept_keys = {(s["pid"], s["cabin"]) for s in result["combo"]["supplements"]}
    assert ("PAIR-上海-2", "F") in kept_keys
    f_item = next(i for i in result["items"]
                  if i["label"].startswith("上海-2 F "))
    assert "精简轮试撤后未分回升,保留" in f_item["why"]
    # 撤掉的 3 项是其后 3 个 F 舱最小量项
    assert all(s["label"].rsplit(" 补录", 1)[0].endswith(" F")
               for s in result["removed"])


def test_search_escalates_x15_when_step3_not_zero(client, store, monkeypatch):
    """第 3 步未清零 → 按需量 x1.5 上探一轮;清零则给上探组合。"""
    objects, _puts = store
    _install(objects)
    calls = _fake_trial(monkeypatch, [_trial(5), _trial(3), _trial(2), _trial(0)])
    data, seen = _run_search(client)
    assert calls["n"] == 4
    result = data["result"]
    assert result["zeroed"] is True
    amounts = {(s["name"], s["cabin"]): s["amount"]
               for s in result["combo"]["supplements"]}
    assert amounts[("北京-2", "Y")] == 6   # 4 x1.5
    assert amounts[("北京-2", "C")] == 3   # 2 x1.5
    assert amounts[("北京-2", "F")] == 2   # 1 x1.5(向上取整)
    assert "上探" in json.dumps(result["items"], ensure_ascii=False)


def test_search_reports_best_when_never_zero(client, store, monkeypatch):
    """加码尽头仍未清零:报告当前最优组合与剩余未分。"""
    objects, _puts = store
    _install(objects)
    calls = _fake_trial(monkeypatch, [_trial(5), _trial(3), _trial(2), _trial(1)])
    data, seen = _run_search(client)
    assert calls["n"] == 4
    result = data["result"]
    assert result["zeroed"] is False
    assert result["unassigned"] == 1
    assert "已到加码尽头" in result["note"]
    # 最优=上探轮组合(未分最少)
    assert len(result["combo"]["supplements"]) == DEAD_CELL_COUNT


def test_search_unproven_zero_counts_as_not_cleared(client, store, monkeypatch):
    """未分=0 但阶段一未证最优:按未清零继续加码(安全方向)。"""
    objects, _puts = store
    _install(objects)
    calls = _fake_trial(
        monkeypatch, [_trial(0, optimal=False), _trial(0)],
    )
    data, seen = _run_search(client)
    assert calls["n"] == 2
    assert seen[0]["done"] is False
    assert seen[0]["state"]["phase"] == "step2"
    assert seen[0]["state"]["history"][0]["note"] == "阶段一未证最优"
    assert "未分 0" in seen[0]["progress"]["message"]
    assert data["result"]["combo"]["remark_restore"] is True


def test_search_wall_timeout_is_safe_direction(client, store, monkeypatch):
    """某步墙钟内未证阶段一最优:按未清零继续加码。"""
    objects, _puts = store
    _install(objects)
    monkeypatch.setattr(web_app, "_MINFIX_WALL_BUDGET", 0.2)
    calls = _fake_trial(monkeypatch, [_trial(0)], sleep_sec=0.6)
    resp = client.post(f"/session/{SID}/board/minimal-fix", json={"state": None})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["done"] is False
    assert data["state"]["phase"] == "step2"
    assert data["state"]["history"][0]["note"] == "墙钟超时未证阶段一最优"
    assert calls["n"] == 1


def test_search_total_budget_returns_best(client, store, monkeypatch):
    """搜索总时长上限:不再真跑,直接给当前最优组合。"""
    objects, _puts = store
    _install(objects)
    monkeypatch.setattr(web_app, "_MINFIX_TOTAL_BUDGET", 25.0)
    # 假求解耗时 0.05s:第 1 步后累计 0.05,再一步 25s 墙钟必超 25s 总预算
    calls = _fake_trial(monkeypatch, [_trial(5), _trial(3)], sleep_sec=0.05)
    resp1 = client.post(f"/session/{SID}/board/minimal-fix", json={"state": None})
    data1 = resp1.get_json()
    assert data1["done"] is False
    resp2 = client.post(f"/session/{SID}/board/minimal-fix",
                        json={"state": data1["state"]})
    data2 = resp2.get_json()
    assert data2["done"] is True
    assert calls["n"] == 1  # 第二次请求没有再真跑
    assert "总时长到上限" in data2["result"]["note"]
    assert data2["result"]["unassigned"] == 5
    # 当前最优=第 1 步组合(只客座率)
    assert data2["result"]["combo"] == {
        "ratio": 100, "remark_restore": False, "supplements": []}


# ── 护栏:只读/单轮/准入/无补录项 ─────────────────────────────────────────


def test_search_readonly_no_writes(client, store, monkeypatch):
    """搜索全程零落盘:无 _put_s3_json,resources.json 内容零变化,
    决策等待文件原样保留。"""
    objects, puts = store
    _install(objects)
    before = json.dumps(objects[f"sessions/{SID}/resources.json"],
                        ensure_ascii=False, sort_keys=True)
    _fake_trial(monkeypatch, [_trial(5), _trial(0)])
    data, _seen = _run_search(client)
    assert data["result"]["zeroed"] is True
    assert puts == []
    after = json.dumps(objects[f"sessions/{SID}/resources.json"],
                       ensure_ascii=False, sort_keys=True)
    assert before == after
    assert f"sessions/{SID}/review_decision.json" in objects


def test_search_single_round_guard(client, store, monkeypatch):
    """单任务同一时刻仅一轮:进行中新开一轮 409;带状态续跑不受影响。"""
    objects, _puts = store
    _install(objects)
    _fake_trial(monkeypatch, [_trial(5), _trial(0)])
    resp1 = client.post(f"/session/{SID}/board/minimal-fix", json={"state": None})
    data1 = resp1.get_json()
    assert data1["done"] is False
    resp2 = client.post(f"/session/{SID}/board/minimal-fix", json={"state": None})
    assert resp2.status_code == 409
    assert resp2.get_json()["code"] == "round_active"
    resp3 = client.post(f"/session/{SID}/board/minimal-fix",
                        json={"state": data1["state"]})
    assert resp3.status_code == 200
    assert resp3.get_json()["done"] is True


def test_search_requires_decision_wait(client, store, monkeypatch):
    """无决策等待:409,不真跑。"""
    objects, _puts = store
    _install(objects)
    objects.pop(f"sessions/{SID}/review_decision.json")
    _fake_trial(monkeypatch, [_trial(0)])
    resp = client.post(f"/session/{SID}/board/minimal-fix", json={"state": None})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "no_decision"


def test_search_no_supplements_path(client, store, monkeypatch):
    """无死格补录项(待分人员职级规则全缺失):第 2 步未清零即报当前最优。"""
    objects, _puts = store
    _install(objects, with_persons=False)
    calls = _fake_trial(monkeypatch, [_trial(5), _trial(3)])
    data, seen = _run_search(client)
    assert calls["n"] == 2  # 不真跑相同的第 3 步
    result = data["result"]
    assert result["zeroed"] is False
    assert result["unassigned"] == 3
    assert "无死格可按需补录" in result["note"]


# ── 面板接线 ─────────────────────────────────────────────────────────────


def test_minfix_panel_wiring(client, store):
    """最小修复按钮/进度/结果区渲染;fetch 打到本路由;组合预填进调整弹窗。"""
    objects, _puts = store
    _install(objects)
    resp = client.get(f"/session/{SID}/matrix")
    html = resp.data.decode("utf-8")
    assert 'id="minfixStart"' in html
    assert "最小修复（真跑求解）" in html
    assert 'id="minfixCancel"' in html
    assert 'id="minfixProgress"' in html and 'id="minfixResult"' in html
    assert f"/session/{SID}/board/minimal-fix" in html
    assert "function applyMinfixCombo()" in html
    assert "function renderMinfixResult(" in html
    # 采用组合=预填进调整弹窗(补录=现值+量),仍由用户点确认并重跑
    body = html[html.index("function applyMinfixCombo()"):]
    assert "openAdjustModal();" in body
    assert "base + parseInt(sup.amount, 10)" in body
    # 禁用词边界不变(含新增区块)
    for banned in ("试算", "预计", "快照"):
        assert banned not in html
