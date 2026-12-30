# -*- coding: utf-8 -*-
"""看板弹窗取消残留修复 + 一键修复按钮 + 修改标记的定向测试(拍板 2026-12-31)。

覆盖:
- 取消残留修复:弹窗每次打开先恢复服务端渲染现值(defaultValue),上次
  输入/预填/修改标记不残留;死格预填只在当次打开生效;一键修复面板
  每次打开恢复初始(不勾不填无标记);两个入口同一弹窗组件同一提交回路;
- 一键修复面板:位置在「调整机位」旁;居中弹窗规范(遮罩点关/取消在左
  主按钮在右);规则杠杆客座率快捷档 90/95/100+自定义;方案联合补录
  按需版(拍板 2026-12-31 缺口-3,分摊口径):只列有死格的方案、每行
  只给死舱位预填框、预填量=分摊量(候选经过人数/该舱位死格数,逐格
  向上取整,与缺口指引条同一计算)、补录=现值+预填量,数字可改;
  备注恢复开关=清空全部备注剩余公务舱;
  确认并重跑走 submitAdjust 同一校验同一 POST /board/adjust,不加新
  写路径;一项都不选不许直接重跑;
- 服务端建议量:matrix["suggest"] 覆盖全部方案,与死格预填同一口径;
- 修改标记:与现值不同的输入格红框(.modified)+格下小字「原值 -> 新值」;
  值恢复现值标记即消;客座率留空=不改动不标;取消重开无残留标记;
- 严格边界:无试算类字样;无决策等待不渲染两个弹窗与按钮。
"""

from __future__ import annotations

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
    _solution_csv,
    _stats_csv,
)

PAIR_COUNT = len(_resources_doc()["resources"]["flight_pair"])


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


@pytest.fixture()
def store(monkeypatch):
    """单字典伪 S3:_load_s3_json/_put_s3_json 同源,保存落盘对后续读取可见。"""
    objects = {}

    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    monkeypatch.setattr(
        web_app, "_put_s3_json", lambda key, data: objects.__setitem__(key, data)
    )

    class _S3Stub:
        def delete_object(self, Bucket=None, Key=None, **kwargs):
            objects.pop(Key, None)
            return None

        def get_object(self, Bucket=None, Key=None, **kwargs):
            if Key.endswith("stats.csv"):
                return {"Body": io.BytesIO(_stats_csv().encode("utf-8"))}
            if Key.endswith("solution.csv"):
                return {"Body": io.BytesIO(_solution_csv().encode("utf-8"))}
            raise AssertionError(f"unexpected S3 get_object: {Key}")

    monkeypatch.setattr(web_app, "s3", _S3Stub())
    return objects


def _install_solved_session(store, *, step="done"):
    """决策等待中的已求解新格式任务(容量口径已确认,与矩阵测试同一口径)。"""
    report, confirmations = _preflight_docs()
    store[f"sessions/{SID}/meta.json"] = {
        "session_id": SID, "owner_sub": "tester",
        "step": step, "execution_arn": "",
    }
    store[f"sessions/{SID}/solve_result.json"] = {
        "status": "OPTIMAL", "num_assigned": 79, "num_unassigned": 1,
        "convenience_score": 0, "cost_score": 0,
    }
    store[f"sessions/{SID}/constraints.json"] = _constraints_doc()
    store[f"sessions/{SID}/resources.json"] = _resources_doc()
    store[f"sessions/{SID}/preflight_report.json"] = report
    store[f"sessions/{SID}/preflight_confirmations.json"] = confirmations
    store[f"sessions/{SID}/review_decision.json"] = {
        "session_id": SID, "step": "decision", "task_token": "fake-token",
    }


def _board_html(client, store):
    _install_solved_session(store)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    return resp.data.decode("utf-8")


# ── 取消残留修复(打开即恢复现值) ──────────────────────────────────────────


def test_open_resets_inputs_to_current_values(client, store):
    """弹窗每次打开先把全部输入恢复服务端渲染现值,再显示、再套预填。"""
    html = _board_html(client, store)
    assert "function resetAdjustModal()" in html
    assert "inp.value = inp.defaultValue" in html
    body = html[html.index("function openAdjustModal"):]
    assert body.index("resetAdjustModal();") < body.index("style.display = 'flex'")
    # 取消/遮罩关闭只隐藏不写状态;重开由 reset 兜底,无残留
    assert "function closeAdjustModal()" in html
    close = html[html.index("function closeAdjustModal"):]
    close = close[:close.index("}")]
    assert "style.display = 'none'" in close
    assert "value" not in close.replace("style.display = 'none'", "")


def test_dead_cell_prefill_only_for_current_open(client, store):
    """死格预填只当次打开生效:reset 在显示前,预填后重算一次修改标记。"""
    html = _board_html(client, store)
    body = html[html.index("function openAdjustModal"):]
    assert body.index("resetAdjustModal();") < body.index("prefill.kind")
    # 预填结束重算标记:带出的建议量立即红框+原值 -> 新值
    assert body.rindex("refreshAdjustMarks();") > body.index("prefill.kind")


def test_fix_panel_resets_on_open(client, store):
    """一键修复面板每次打开恢复初始:不勾不填无标记(取消重开无残留)。"""
    html = _board_html(client, store)
    body = html[html.index("function openFixModal"):]
    assert "cb.checked = false" in body
    assert "inp.value = ''" in body
    assert "inp.disabled = true" in body
    assert "ratio.value = ''" in body
    assert "remark.checked = false" in body
    assert body.index("refreshFixMarks();") < body.index("style.display = 'flex'")


# ── 一键修复面板渲染 ──────────────────────────────────────────────────────


def test_fix_button_next_to_adjust_button(client, store):
    """「一键修复」在「调整机位」旁,同为可点主按钮。"""
    html = _board_html(client, store)
    assert 'onclick="openFixModal()"' in html
    assert html.index('onclick="openAdjustModal()"') < html.index('onclick="openFixModal()"')


def test_fix_panel_structure_and_modal_convention(client, store):
    """面板规范:遮罩点关、取消在左主按钮在右、快捷档 90/95/100、备注恢复开关不变。"""
    html = _board_html(client, store)
    assert 'id="fixModal"' in html
    assert "if(event.target===this)closeFixModal()" in html
    panel = html[html.index('id="fixModal"'):html.index('id="fixDemand"')]
    # 底部按钮区:取消在左、确认并重跑在右(取最后一次出现,避开正文提及)
    assert panel.rindex("取消") < panel.rindex("确认并重跑")
    # 规则杠杆:快捷档 + 自定义输入(带当前值比对基线)
    assert 'class="fix-ratio-pick" data-ratio="90"' in panel
    assert 'data-ratio="95"' in panel
    assert 'data-ratio="100"' in panel
    assert 'id="fixRatio"' in panel
    assert 'data-current="80"' in panel  # constraints.json 0.8 -> 80
    # 备注恢复开关不变
    assert 'id="fixRemarkClear"' in panel
    assert "清空全部备注剩余公务舱" in panel


def test_fix_suggest_payload_all_pairs(client, store):
    """服务端建议量覆盖全部方案,与死格预填同一口径(总机位 F8/C42/Y304 -> 2/10/76)。"""
    _install_solved_session(store)
    matrix = web_app._result_matrix(SID)
    assert matrix is not None
    expected = {"F": 2, "C": 10, "Y": 76}
    assert set(matrix["suggest"]) == {
        p["id"] for p in _resources_doc()["resources"]["flight_pair"]
    }
    for pid, suggest in matrix["suggest"].items():
        assert suggest == expected, f"{pid}: {suggest}"
    # 与死格预填同值(EK 北京-1)
    ek = next(r for r in matrix["rows"] if r["name"] == "北京-1")
    assert ek["suggest_reserved"] == matrix["suggest"]["PAIR-北京-1"]


def test_fix_demand_json_rendered_for_panel(client, store):
    """面板拿到按需预填量 JSON(只含死格,含分摊量/死格数,与缺口指引同一计算)。"""
    html = _board_html(client, store)
    assert 'id="fixDemand" type="application/json"' in html
    assert '"candidates"' in html and '"kind"' in html
    assert '"amount"' in html and '"k"' in html


# ── 一键修复接线(同一弹窗组件同一写路径) ──────────────────────────────────


def test_fix_prefill_wiring(client, store):
    """勾选预填(服务端给分摊量/数字可改/取消勾选清空停用)、快捷档写入客座率。"""
    html = _board_html(client, store)
    assert "FIX_DEMAND[pid]" in html
    assert "cell.amount" in html
    assert "cb.addEventListener('change'" in html
    assert "inp.disabled = !cb.checked" in html
    assert "btn.addEventListener('click'" in html
    assert "document.getElementById('fixRatio').value = btn.getAttribute('data-ratio')" in html


def test_fix_demand_map_no_unassigned_amounts_zero(store):
    """无人未分路径:无未分人员(stats=None)时,死格行仍列出但分摊量=0。"""
    _install_solved_session(store)
    matrix = web_app._result_matrix(SID)
    assert matrix is not None
    stats = web_app._unassigned_cabin_reach(SID, matrix)
    # 无未分人员或全缺失职级规则:stats 为 None 或经过全 0,分摊量一律 0
    m = web_app._fix_demand_map(matrix, stats)
    assert m  # 死格仍列出
    for cabins in m.values():
        for cell in cabins.values():
            assert cell["amount"] == 0
            assert cell["candidates"] == 0
            assert cell["k"] > 0


def test_fix_confirm_goes_through_same_submit_path(client, store):
    """确认并重跑:先恢复现值再按需补录(现值+预填量)进调整弹窗,走
    submitAdjust 同一回路;面板自身不带表单(不加新写路径);备注恢复=
    清空全部备注帽;一项不选不重跑。"""
    html = _board_html(client, store)
    assert "function submitFix()" in html
    body = html[html.index("function submitFix()"):]
    assert body.index("resetAdjustModal();") < body.index("submitAdjust();")
    assert "请先选择修复项" in body
    assert 'document.getElementById(\'adjustRatio\').value = ratioRaw' in body
    assert 'data-field="已预订团位"' in body
    assert "seat-edit[data-field=\"备注剩余公务舱\"]" in body
    # 补录语义=现值+预填量(非负整数校验拦截非法输入)
    assert "base + parseInt(raw, 10)" in body
    assert "补录量必须是非负整数" in body
    # 面板无独立表单;全页只有 board/adjust 一个提交落点
    panel = html[html.index('id="fixModal"'):html.index('id="fixDemand"')]
    assert "<form" not in panel
    assert html.count(f'action="/session/{SID}/board/adjust"') == 1


# ── 修改标记(红框+原值 -> 新值) ───────────────────────────────────────────


def test_dirty_marks_css_and_hint_slots(client, store):
    """红框样式一致(.modified);每个输入格带 dirty-hint 小字槽。"""
    html = _board_html(client, store)
    assert ".seat-edit.modified" in html
    assert "#dc2626" in html
    assert ".dirty-hint:empty" in html
    # 提示槽数量 = 调整弹窗(每方案 7 格+客座率) + 一键修复(死舱位格+客座率;
    # 本数据 18 个死舱位:Y6+C5+F7)
    assert html.count('<span class="dirty-hint"></span>') == (
        PAIR_COUNT * 7 + 1 + 18 + 1
    )


def test_dirty_mark_logic(client, store):
    """同一套实时比对:值不同于现值即标,恢复现值即消;提示「原值 -> 新值」,
    原值为空显示 空 -> N;客座率留空=不改动不标;输入事件实时重算。"""
    html = _board_html(client, store)
    assert "function _markDirty(inp, current, blankIsClean)" in html
    assert "classList.toggle('modified', dirty)" in html
    assert "+ ' -> ' +" in html
    assert "(cur === '' ? '空' : cur)" in html
    assert "if (blankIsClean && v === '') dirty = false;" in html
    assert "addEventListener('input', refreshAdjustMarks)" in html
    assert "addEventListener('input', refreshFixMarks)" in html
    # 打开时重算(无残留标记);勾选变化后重算
    assert "function refreshAdjustMarks()" in html
    assert "function refreshFixMarks()" in html


# ── 边界 ──────────────────────────────────────────────────────────────────


def test_no_fix_panel_without_decision_wait(client, store):
    """任务已结束(无决策等待):两个弹窗都不渲染,一键修复只余置灰按钮。"""
    _install_solved_session(store, step="finished")
    store.pop(f"sessions/{SID}/review_decision.json", None)
    html = client.get(f"/session/{SID}/matrix").data.decode("utf-8")
    assert 'id="fixModal"' not in html
    assert 'id="adjustModal"' not in html
    assert 'onclick="openFixModal()"' not in html
    assert "一键修复" in html  # 置灰按钮仍在(与调整机位一致)
    assert "disabled" in html


def test_banned_words_still_absent(client, store):
    """严格边界不变:无试算/预计数/快照字样。"""
    html = _board_html(client, store)
    for banned in ("试算", "预计", "快照"):
        assert banned not in html
