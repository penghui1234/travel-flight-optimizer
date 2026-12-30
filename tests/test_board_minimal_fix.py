# -*- coding: utf-8 -*-
"""一键修复:按需缺口预填(分摊口径)+ 最小修复真跑搜索的定向测试(拍板 2026-12-31 缺口-3)。

覆盖:
- 分摊预填:面板只列有死格的方案、每行只给死舱位预填框;预填量=
  分摊量(该格 Σ_人(1/该人在该舱位死格候选数),逐格向上取整=
  候选经过人数/该舱位死格数 K);分摊总量(取整前)=各舱位经过人数
  合计;候选经过计数与缺口指引条逐格一致(同一计算,不新造数据);
  某舱位死格数=0 或无待分经过不摊量;无人未分路径;行内标注
  「N 名候选经过 · 按 K 格分摊」;补录语义=现值+预填量;整案不可用
  (EK)三舱位全死;
- 最小修复搜索(mock 求解):顺序(客座率100% → +备注全恢复 → +全部
  死格分摊补录)、各步清零即停、阶段一未证最优按未清零继续加码
  (安全方向)、精简轮(按量升序逐格先减半、仍 0 再撤除,直到再减
  就破零或 6 分钟预算用完,预算内不限次数)、按需量 x1.5 上探、
  未清零报告当前最优组合与剩余未分、总时长上限给当前最优(精简轮
  中途到顶给当前已清零组合)、墙钟超时按未清零;
- 护栏:纯只读(搜索全程零落盘、resources.json 零变化)、单任务同一
  时刻仅一轮(409)、无决策等待 409、无补录项路径;
- 面板接线:FIX_DEMAND 预填(amount)、最小修复按钮/进度/结果区、
  禁用词不出现。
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


def _run_search(client, max_steps=40):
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


# ── 改动 1:按需缺口预填(分摊口径) ────────────────────────────────────────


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
    # 死格数 K:F=2(香港-1+北京-2)、C=3(北京-1+香港-1+北京-2)、Y=2(香港-1+北京-2)
    stats = {"reach": {"F": 1, "C": 2, "Y": 3},
             "dead_cells": {"F": 2, "C": 3, "Y": 2},
             "apportion": web_app._apportion_prefill(
                 {"F": 1, "C": 2, "Y": 3}, {"F": 2, "C": 3, "Y": 2})}
    m = web_app._fix_demand_map(matrix, stats)
    assert set(m) == {"P1", "P3", "P4"}
    assert list(m["P1"]) == ["C"]
    assert m["P1"]["C"] == {"kind": "占满", "candidates": 2, "amount": 1, "k": 3}
    assert list(m["P3"]) == ["F", "C", "Y"]
    assert m["P3"]["Y"] == {"kind": "空白", "candidates": 3, "amount": 2, "k": 2}
    assert m["P4"]["C"]["kind"] == "备注封死"
    assert m["P4"]["Y"]["kind"] == "备注封死"
    assert m["P4"]["F"] == {"kind": "空白", "candidates": 1, "amount": 1, "k": 2}


def test_apportion_math_formula_and_ceiling():
    """分摊数学:预填量=ceil(候选经过人数/K);129 人 13 个 Y 死格 -> 每格 10,
    分摊总量(取整前)=129=未分人数;K=0 或无经过不摊量;无人未分全 0。"""
    apportion = web_app._apportion_prefill(
        {"F": 0, "C": 0, "Y": 129}, {"F": 0, "C": 0, "Y": 13})
    assert apportion == {"F": 0, "C": 0, "Y": 10}
    # 取整前总量 = 129(13 格 x 129/13),恰好=未分人数;取整后 130 >= 129
    assert 13 * (129 / 13) == 129
    assert 13 * apportion["Y"] >= 129
    # 某舱位死格候选数=0 -> 该舱位不摊量
    assert web_app._apportion_prefill(
        {"F": 5, "C": 0, "Y": 3}, {"F": 0, "C": 2, "Y": 2}
    ) == {"F": 0, "C": 0, "Y": 2}
    # 无人未分(经过全 0)-> 全部不摊
    assert web_app._apportion_prefill(
        {"F": 0, "C": 0, "Y": 0}, {"F": 7, "C": 5, "Y": 6}
    ) == {"F": 0, "C": 0, "Y": 0}
    # 向上取整:4/6 -> 1、2/5 -> 1、1/7 -> 1、3/2 -> 2
    assert web_app._apportion_prefill(
        {"F": 1, "C": 2, "Y": 4}, {"F": 7, "C": 5, "Y": 6}
    ) == {"F": 1, "C": 1, "Y": 1}


def test_unassigned_reach_apportion_from_matrix(store):
    """_unassigned_cabin_reach 传矩阵附分摊口径:K 与面板死格同一判定,
    逐格值与向上取整对账;某人在某舱位死格候选=0 时该舱位不摊他的量。"""
    objects, _puts = store
    _install(objects)
    matrix = web_app._result_matrix(SID)
    stats = web_app._unassigned_cabin_reach(SID, matrix)
    assert stats["dead_cells"] == {"F": 7, "C": 5, "Y": 6}
    assert stats["apportion"] == {"F": 1, "C": 1, "Y": 1}
    # 取整前总量 = 各舱位经过人数合计(4+2+1=7);经过为 0 的舱位摊 0
    pre_ceil_total = sum(
        stats["dead_cells"][c] * (stats["reach"][c] / stats["dead_cells"][c])
        for c in ("F", "C", "Y")
    )
    assert pre_ceil_total == sum(stats["reach"].values()) == 7
    zero = web_app._apportion_prefill(
        {"F": 0, "C": 0, "Y": 0}, stats["dead_cells"])
    assert zero == {"F": 0, "C": 0, "Y": 0}


def test_demand_prefill_matches_gap_guide_cell_by_cell(store):
    """候选经过计数与缺口指引条逐格一致;每格分摊量=ceil(经过/K),K=该舱位死格数。"""
    objects, _puts = store
    _install(objects)
    matrix = web_app._result_matrix(SID)
    stats = web_app._unassigned_cabin_reach(SID, matrix)
    assert stats is not None
    guide = web_app._gap_guide(SID, matrix, stats)
    fix = web_app._fix_demand_map(matrix, stats)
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
    # 逐格分摊量与公式对账(同一舱位每格同值)
    for cabins in fix.values():
        for cabin, fd in cabins.items():
            assert fd["k"] == stats["dead_cells"][cabin]
            assert fd["amount"] == stats["apportion"][cabin]


def test_panel_lists_only_dead_cell_plans_and_cabins(client, store):
    """面板只列死格方案的死舱位;预填量=分摊量,行内标注「N 名候选经过 · 按 K 格分摊」。"""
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
    # 分摊预填量:Y=ceil(4/6)=1、C=ceil(2/5)=1、F=ceil(1/7)=1 -> 18 格全 1
    assert panel.count('data-amount="1"') == DEAD_CELL_COUNT
    # 逐格标注:N 名候选经过 · 按 K 格分摊(K=该舱位死格数)
    assert "4 名候选经过 · 按 6 格分摊" in panel
    assert "2 名候选经过 · 按 5 格分摊" in panel
    assert "1 名候选经过 · 按 7 格分摊" in panel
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
    assert combo == {"ratio": 100, "remark_restore": False, "remark_keep": [],
                 "supplements": []}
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
    """第 3 步(含备注路)加全部死格分摊补录;清零直接进精简轮(不含路
    跳过):分摊量均为 1 时逐格直接试撤(减半=0),撤后仍 0 则撤掉;
    6 分钟预算内不限次数,18 格全试探。"""
    objects, _puts = store
    _install(objects)
    # step1=5, step2=3, step3含备注=0 → 精简轮 18 次全 0
    calls = _fake_trial(
        monkeypatch,
        [_trial(5), _trial(3), _trial(0)] + [_trial(0)] * 18,
    )
    data, seen = _run_search(client)
    assert calls["n"] == 21
    result = data["result"]
    assert result["zeroed"] is True
    assert result["solves"] == 21
    # 第 3 步(含备注路)真跑文档:全部 18 个死格分摊补录(现值+分摊量)
    _c, resources_doc = calls["docs"][2]
    pairs = {p["id"]: p for p in resources_doc["resources"]["flight_pair"]}
    bj2_y = pairs["PAIR-北京-2"]["attrs"]["已预订团位"]["Y"]
    assert bj2_y == 40 + 1  # 现值 40 + 分摊量 ceil(4/6)=1
    bj1_f = pairs["PAIR-北京-1"]["attrs"]["已预订团位"]["F"]
    assert bj1_f == 1  # 空白现值视为 0 + 分摊量 ceil(1/7)=1
    # 精简轮:18 格逐格试撤全撤掉(预算内不限次数,不再 4 次封顶)
    removed = result["removed"]
    assert len(removed) == DEAD_CELL_COUNT
    assert result["combo"]["supplements"] == []
    assert result["combo"]["remark_keep"] == []
    assert "撤除后仍清零" in json.dumps(removed, ensure_ascii=False)
    # 进度轨迹里出现精简轮逐格消息
    msgs = [s["progress"]["message"] for s in seen]
    assert any("精简轮:撤除" in m for m in msgs)
    assert any("精简轮结束" in m for m in msgs)


def test_search_refine_keeps_when_removal_breaks(client, store, monkeypatch):
    """精简轮撤后未分回升则保留原量并带依据(量=1 时减半即撤除)。"""
    objects, _puts = store
    _install(objects)
    # step1=5, step2=3, step3=0;精简第 1 格撤 → 2(保留),其后 17 撤 → 0(撤掉)
    calls = _fake_trial(
        monkeypatch,
        [_trial(5), _trial(3), _trial(0), _trial(2)] + [_trial(0)] * 17,
    )
    data, seen = _run_search(client)
    assert calls["n"] == 21
    result = data["result"]
    assert result["zeroed"] is True
    assert len(result["removed"]) == DEAD_CELL_COUNT - 1
    # 被保留的是按量升序、方案名升序第 1 格(上海-2 C,分摊量 1),
    # 仍在最终组合里且带「试撤后未分回升,保留」依据
    kept = result["combo"]["supplements"]
    assert [(s["pid"], s["cabin"], s["amount"]) for s in kept] == [
        ("PAIR-上海-2", "C", 1)]
    c_item = next(i for i in result["items"]
                  if i["label"].startswith("上海-2 C "))
    assert "精简轮试撤后未分回升,保留" in c_item["why"]
    assert "按 5 格分摊" in c_item["why"]


def _refine_state(amount, *, trial, stage="half", queue=None):
    """构造精简轮中途状态(单元测试 _minfix_advance 用)。"""
    sup = {"pid": "P1", "name": "北京-1", "cabin": "Y", "kind": "占满",
           "amount": amount, "candidates": 129, "k": 13}
    queue_sups = [
        {"pid": f"P{i}", "name": f"上海-{i}", "cabin": "Y", "kind": "空白",
         "amount": amount, "candidates": 129, "k": 13}
        for i in range(2, 2 + (queue or 0))
    ]
    return {"v": 1, "phase": "refine", "elapsed": 0.0, "solves": 3,
            "supplements": [sup] + queue_sups, "kept": [sup] + queue_sups,
            "queue": [], "probe": {"type": "sup", "sup": sup,
                                   "trial": trial, "stage": stage},
            "branch": {"remark_restore": True}, "remark_keep": [],
            "remark_pairs": [], "remark_probed": [],
            "work": None, "esc_tier_idx": 0,
            "removed": [], "tried_kept": [], "halved": [], "refine_solves": 0,
            "best": None, "history": []}


def _outcome(unassigned):
    return {"trial": _trial(unassigned), "seconds": 1.0, "timed_out": False}


def test_refine_halve_then_remove_paths():
    """精简轮逐格试探(单元):先减半——仍 0 采用减半量再试撤除;撤除仍 0
    则撤掉;撤除破零保留减半量;减半破零保留原量(再减就破零即停)。"""
    # 减半(10→5)仍 0:采用 5,下一试探=撤除(trial=0,stage=remove)
    state = _refine_state(10, trial=5)
    combo = web_app._minfix_phase_combo(state)
    assert [(s["pid"], s["amount"]) for s in combo["supplements"]] == [("P1", 5)]
    state, _prog, final = web_app._minfix_advance(state, _outcome(0))
    assert final is None
    assert state["kept"][0]["amount"] == 5
    assert state["halved"] == [
        {"pid": "P1", "cabin": "Y", "from": 10, "to": 5}]
    assert state["probe"] == {"type": "sup", "sup": state["supplements"][0],
                              "trial": 0, "stage": "remove"}
    # 撤除仍 0:撤掉(记原始量 10),队列空 -> 精简轮结束
    state, _prog, final = web_app._minfix_advance(state, _outcome(0))
    assert final is not None and final["zeroed"] is True
    assert final["combo"]["supplements"] == []
    assert final["removed"][0]["label"] == "北京-1 Y 补录 +10"
    assert "撤除后仍清零" in final["removed"][0]["why"]
    # 减半仍 0 但撤除破零:保留减半量 5,依据「保留减半量」
    state = _refine_state(10, trial=5)
    state, _p, _f = web_app._minfix_advance(state, _outcome(0))
    state, _p, final = web_app._minfix_advance(state, _outcome(2))
    assert final is not None and final["zeroed"] is True
    kept = final["combo"]["supplements"]
    assert [(s["pid"], s["amount"]) for s in kept] == [("P1", 5)]
    item = next(i for i in final["items"] if i["label"].startswith("北京-1 Y "))
    assert "精简轮 10→5 仍清零,撤除则未分回升,保留减半量" in item["why"]
    assert final["removed"] == []
    # 减半即破零:保留原量 10,依据「减半后未分回升,保留」
    state = _refine_state(10, trial=5)
    state, _p, final = web_app._minfix_advance(state, _outcome(3))
    assert final is not None and final["zeroed"] is True
    kept = final["combo"]["supplements"]
    assert [(s["pid"], s["amount"]) for s in kept] == [("P1", 10)]
    item = next(i for i in final["items"] if i["label"].startswith("北京-1 Y "))
    assert "减半后未分回升,保留" in item["why"]


def test_refine_remark_keep_probes():
    """精简轮备注帽试探(单元):补录格探完后逐方案试保留备注帽(撤备注恢复,
    按需);保留后仍清零则入 remark_keep,破零则仍清空该帽;不含备注路不试探。"""
    # 含备注路:队列空 -> 下一试探=保留 P9 备注帽
    state = _refine_state(1, trial=0)
    state["queue"] = []
    state["remark_pairs"] = [{"pid": "P9", "name": "香港-1"}]
    probe = web_app._minfix_next_probe(state)
    assert probe == {"type": "remark", "pid": "P9", "name": "香港-1"}
    state["probe"] = probe
    # 试探组合:remark_keep 带上 P9(保留该帽),补录组合不变
    combo = web_app._minfix_phase_combo(state)
    assert combo["remark_restore"] is True
    assert combo["remark_keep"] == ["P9"]
    # 保留后仍清零:入 remark_keep;无更多帽 -> 精简轮结束
    state, _prog, final = web_app._minfix_advance(state, _outcome(0))
    assert final is not None and final["zeroed"] is True
    assert final["combo"]["remark_keep"] == ["P9"]
    keep_item = next(i for i in final["items"] if "备注帽保留" in i["label"])
    assert "香港-1" in keep_item["label"]
    assert any("备注恢复(清空其余备注剩余公务舱)" == i["label"]
               for i in final["items"])
    # 保留破零:remark_keep 不带 P9(仍清空该帽)
    state = _refine_state(1, trial=0)
    state["queue"] = []
    state["remark_pairs"] = [{"pid": "P9", "name": "香港-1"}]
    state["probe"] = web_app._minfix_next_probe(state)
    state, _prog, final = web_app._minfix_advance(state, _outcome(4))
    assert final is not None
    assert final["combo"]["remark_keep"] == []
    assert any(i["label"] == "备注全恢复(清空全部备注剩余公务舱)"
               for i in final["items"])
    # 不含备注杠杆一路:不产生备注帽试探
    state = _refine_state(1, trial=0)
    state["queue"] = []
    state["branch"] = {"remark_restore": False}
    state["remark_pairs"] = [{"pid": "P9", "name": "香港-1"}]
    assert web_app._minfix_next_probe(state) is None


def test_escalate_bump_tiers_unit():
    """上探逐档加量(单元):每档只加经过人数最大的一档,其余不动,档序循环。"""
    sups = [
        {"pid": "P1", "name": "北京-1", "cabin": "Y", "amount": 1, "candidates": 4},
        {"pid": "P2", "name": "北京-2", "cabin": "Y", "amount": 1, "candidates": 4},
        {"pid": "P3", "name": "上海-2", "cabin": "C", "amount": 1, "candidates": 2},
        {"pid": "P4", "name": "香港-2", "cabin": "F", "amount": 1, "candidates": 1},
    ]
    bumped, idx = web_app._minfix_escalate_bump(sups, 0)
    assert [(s["cabin"], s["amount"]) for s in bumped] == [
        ("Y", 2), ("Y", 2), ("C", 1), ("F", 1)]  # 只加候选 4 档
    assert idx == 1
    bumped, idx = web_app._minfix_escalate_bump(bumped, idx)
    assert [(s["cabin"], s["amount"]) for s in bumped] == [
        ("Y", 2), ("Y", 2), ("C", 2), ("F", 1)]  # 候选 2 档
    bumped, idx = web_app._minfix_escalate_bump(bumped, idx)
    assert [(s["cabin"], s["amount"]) for s in bumped] == [
        ("Y", 2), ("Y", 2), ("C", 2), ("F", 2)]  # 候选 1 档
    bumped, idx = web_app._minfix_escalate_bump(bumped, idx)
    assert [(s["cabin"], s["amount"]) for s in bumped] == [
        ("Y", 3), ("Y", 3), ("C", 2), ("F", 2)]  # 回到最大档继续加
    assert all(s.get("scaled") for s in bumped if s["amount"] > 1)


def test_search_total_budget_during_refine_keeps_zeroed(client, store, monkeypatch):
    """精简轮中途搜索预算用完:不真跑,直接给当前已清零组合(全部保留项)。"""
    objects, _puts = store
    _install(objects)
    calls = _fake_trial(monkeypatch, [_trial(5), _trial(3), _trial(0)])
    state = None
    for _ in range(3):
        resp = client.post(f"/session/{SID}/board/minimal-fix",
                           json={"state": state})
        data = resp.get_json()
        assert data["done"] is False
        state = data["state"]
    assert state["phase"] == "refine"
    # 累计求解秒数推到再一步墙钟即到顶(状态随请求往返,前端带回)
    state["elapsed"] = web_app._MINFIX_TOTAL_BUDGET - web_app._MINFIX_WALL_BUDGET + 1
    resp = client.post(f"/session/{SID}/board/minimal-fix",
                       json={"state": state})
    data = resp.get_json()
    assert data["done"] is True
    assert calls["n"] == 3  # 到顶请求没有再真跑
    result = data["result"]
    assert result["zeroed"] is True  # 当前保留组合即已清零组合
    assert len(result["combo"]["supplements"]) == DEAD_CELL_COUNT
    assert "总时长到上限" in result["note"]
    assert "精简轮提前结束" in result["note"]


def test_search_step3_two_paths_picks_no_remark(client, store, monkeypatch):
    """第 3 步两路都跑:含备注未清零 → 不含备注路清零,取不含路进精简轮,
    两路证据进搜索历史,结果项带「不携带备注杠杆」依据。"""
    objects, _puts = store
    _install(objects)
    # 给北京-2 装上备注帽,验证两路真跑文档对备注帽的处理
    resources = objects[f"sessions/{SID}/resources.json"]
    for pair in resources["resources"]["flight_pair"]:
        if pair["id"] == "PAIR-北京-2":
            pair["attrs"]["备注剩余公务舱"] = 3
    # step1=5, step2=3, step3含备注=2, step3不含=0 → 精简 18 撤全 0
    calls = _fake_trial(
        monkeypatch,
        [_trial(5), _trial(3), _trial(2), _trial(0)] + [_trial(0)] * 18,
    )
    data, seen = _run_search(client)
    assert calls["n"] == 22
    result = data["result"]
    assert result["zeroed"] is True
    # 两路都跑过(证据),取不含备注杠杆一路
    phases = [s["progress"]["phase"] for s in seen]
    assert "step3" in phases and "step3_noremark" in phases
    refine_state = next(s["state"] for s in seen
                        if s["state"] and s["state"]["phase"] == "refine")
    assert refine_state["branch"] == {"remark_restore": False}
    assert result["combo"]["remark_restore"] is False
    labels = json.dumps(result["items"], ensure_ascii=False)
    assert "不携带备注杠杆" in labels and "两路试跑" in labels
    # 第 2 步(含备注)真跑文档删掉备注帽;第 3 步不含备注路原样保留
    _c, step2_doc = calls["docs"][1]
    _c, step3nr_doc = calls["docs"][3]
    p2 = {p["id"]: p for p in step2_doc["resources"]["flight_pair"]}["PAIR-北京-2"]
    assert "备注剩余公务舱" not in (p2.get("attrs") or {})
    p3 = {p["id"]: p for p in step3nr_doc["resources"]["flight_pair"]}["PAIR-北京-2"]
    assert p3["attrs"].get("备注剩余公务舱") == 3


def test_search_step3_with_remark_zeroed_skips_second_path(client, store, monkeypatch):
    """第 3 步含备注路即清零:不含备注路不再跑,直接进精简轮。"""
    objects, _puts = store
    _install(objects)
    calls = _fake_trial(
        monkeypatch, [_trial(5), _trial(3), _trial(0)] + [_trial(0)] * 18)
    data, seen = _run_search(client)
    assert calls["n"] == 21
    phases = [s["progress"]["phase"] for s in seen]
    assert "step3_noremark" not in phases
    refine_state = next(s["state"] for s in seen
                        if s["state"] and s["state"]["phase"] == "refine")
    assert refine_state["branch"] == {"remark_restore": True}


def test_search_escalates_tier_by_candidates(client, store, monkeypatch):
    """两路都未清零:取更优路上探——经过人数最大档(Y)先 x1.5,其余档不动;
    上探清零进精简轮(不再直接收尾)。"""
    objects, _puts = store
    _install(objects)
    # step1=5, step2=3, step3含=2, step3不含=1(更优) → 上探一档=0 → 精简
    calls = _fake_trial(
        monkeypatch,
        [_trial(5), _trial(3), _trial(2), _trial(1), _trial(0)]
        + [_trial(0)] * 30,
    )
    data, seen = _run_search(client)
    result = data["result"]
    assert result["zeroed"] is True
    # 取更优(不含备注杠杆)一路
    assert result["combo"]["remark_restore"] is False
    # 上探真跑文档:只加 Y 档(候选 4)量 1→2,C/F 档(候选 2/1)不动
    _c, esc_doc = calls["docs"][4]
    pairs = {p["id"]: p for p in esc_doc["resources"]["flight_pair"]}
    assert pairs["PAIR-北京-2"]["attrs"]["已预订团位"]["Y"] == 40 + 2
    assert pairs["PAIR-北京-2"]["attrs"]["已预订团位"]["C"] == 15 + 1
    assert pairs["PAIR-北京-1"]["attrs"]["已预订团位"]["F"] == 1
    # 上探清零后进精简轮(补录格逐格试探,量 2 的 Y 格先减半 2→1 再试撤)
    phases = [s["progress"]["phase"] for s in seen]
    assert "refine" in phases
    assert "精简轮" in json.dumps(result["history"], ensure_ascii=False)


def test_search_reports_best_when_never_zero(client, store, monkeypatch):
    """上探轮预算到顶仍未清零:报告当前最优组合与剩余未分。"""
    objects, _puts = store
    _install(objects)
    # 一路未分递减但不清零:step1=5, step2=3, step3含=2, step3不含=2(持平取不含), 上探=1(最优)
    calls = _fake_trial(
        monkeypatch, [_trial(5), _trial(3), _trial(2), _trial(2), _trial(1)])
    state = None
    for _ in range(5):
        resp = client.post(f"/session/{SID}/board/minimal-fix",
                           json={"state": state})
        data = resp.get_json()
        assert data["done"] is False
        state = data["state"]
    assert state["phase"] == "escalate"
    # 上探未清零会继续逐档加量,预算到顶直接给当前最优
    state["elapsed"] = web_app._MINFIX_TOTAL_BUDGET - web_app._MINFIX_WALL_BUDGET + 1
    resp = client.post(f"/session/{SID}/board/minimal-fix",
                       json={"state": state})
    data = resp.get_json()
    assert data["done"] is True
    assert calls["n"] == 5
    result = data["result"]
    assert result["zeroed"] is False
    assert result["unassigned"] == 1
    assert "总时长到上限" in result["note"]
    # 最优=上探轮组合(未分最少,Y 档已加量)
    sups = result["combo"]["supplements"]
    assert len(sups) == DEAD_CELL_COUNT
    amounts = {(s["name"], s["cabin"]): s["amount"] for s in sups}
    assert amounts[("北京-2", "Y")] == 2
    assert amounts[("北京-2", "C")] == 1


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
        "ratio": 100, "remark_restore": False, "remark_keep": [],
        "supplements": []}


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
