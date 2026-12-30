# -*- coding: utf-8 -*-
"""机位看板独立页与「调整机位」闭环入口的定向测试。

覆盖:
- 看板页渲染:39 格与 _result_matrix 数据源逐格对账、口径说明/图例/共享段 ▲ 标记
  与去重说明、EK 合并格、占位(stats.csv 缺失 / INFEASIBLE);
- 准入:新格式+已求解即可进入(与是否有未分配人员无关),旧格式/未求解闪回任务页,
  未登录按 web 层习惯 302 到登录页;
- 入口:任务页 done/finished 卡片有入口、旧格式/未求解无入口(结果页入口断言在
  test_result_matrix.py);
- 调整机位:看板直达资源确认页;该页在决策等待下借用 decision token 合成
  等待件(不落盘),确认提交回传 loop 动作进入重跑回路(先资源后规则),
  资源确认页机位编辑列渲染与改数回写;
- 改数后 _result_matrix 数字跟变(看板图自动更新的服务端依据)。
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
    _install,
    _preflight_docs,
    _resources_doc,
    _solution_csv,
    _stats_csv,
)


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


def _install_solved_session(store, *, step="done", legacy=False, solved=True):
    report, confirmations = _preflight_docs()
    store[f"sessions/{SID}/meta.json"] = {
        "session_id": SID, "owner_sub": "tester",
        "step": step, "execution_arn": "",
    }
    if solved:
        store[f"sessions/{SID}/solve_result.json"] = {
            "status": "OPTIMAL", "num_assigned": 79, "num_unassigned": 1,
            "convenience_score": 0, "cost_score": 0,
        }
    store[f"sessions/{SID}/constraints.json"] = _constraints_doc()
    store[f"sessions/{SID}/resources.json"] = (
        {"version": 1, "resources": {"flight_pair": []}} if legacy
        else _resources_doc()
    )
    if not legacy:
        store[f"sessions/{SID}/preflight_report.json"] = report
        store[f"sessions/{SID}/preflight_confirmations.json"] = confirmations
    store[f"sessions/{SID}/review_decision.json"] = {
        "session_id": SID, "step": "decision", "task_token": "fake-token",
    }


# ── 看板页渲染与 39 格对账 ─────────────────────────────────────────────────


def test_board_page_cells_match_matrix_data(client, monkeypatch):
    _install(monkeypatch)
    matrix = web_app._result_matrix(SID)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "机位看板" in html
    # 口径说明、图例、共享段 ▲ 标记与去重说明(与结果页同源)
    assert "已预订团位+计划追加机位" in html
    assert "当前客座率上限 80%" in html
    assert "图例" in html
    assert "▲共享航班 AF1025" in html
    assert "同一批机位与同一批人" in html and "去重" in html
    # 行数与数据源一致,逐格文案全量对账(含 EK 合并格)
    assert html.count('<td class="pair">') == len(matrix["rows"])
    for row in matrix["rows"]:
        assert row["name"] in html
        if row["all_blank"]:
            assert row["blank_label"].replace("->", "-&gt;") in html
            continue
        for cabin in ("F", "C", "Y"):
            cell = row["cells"][cabin]
            assert cell["text"] in html
            if cell["shared"]:
                assert f"▲共享航班 {cell['shared']}" in html
    # 「调整机位」入口:就地弹窗(不再跳转资源确认页;弹窗断言详见
    # test_board_adjust_modal.py)
    assert "调整机位" in html
    assert 'onclick="openAdjustModal()"' in html
    assert f'href="/session/{SID}/review/resources"' not in html


def test_board_placeholder_when_stats_missing(client, monkeypatch):
    """产物缺失(stats.csv):友好占位,不 500。"""
    _install(monkeypatch, stats=False)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "机位状态待求解后生成" in html
    assert '<table class="matrix-table">' not in html


def test_board_placeholder_when_infeasible(client, store):
    """INFEASIBLE 无占用产物:看板照常打开,矩阵按占位渲染。"""
    _install_solved_session(store)
    store[f"sessions/{SID}/solve_result.json"] = {
        "status": "INFEASIBLE", "num_assigned": 0, "num_unassigned": 80,
        "convenience_score": 0, "cost_score": 0,
    }
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "机位状态待求解后生成" in html
    assert '<table class="matrix-table">' not in html


# ── 准入 ──────────────────────────────────────────────────────────────────


def test_board_redirects_for_legacy(client, monkeypatch):
    """旧格式任务:无看板,闪回任务页。"""
    _install(monkeypatch, legacy=True)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 302
    assert f"/session/{SID}" in resp.headers["Location"]


def test_board_redirects_when_unsolved(client, store):
    store[f"sessions/{SID}/meta.json"] = {
        "session_id": SID, "owner_sub": "tester",
        "step": "extracting", "execution_arn": "",
    }
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 302
    assert f"/session/{SID}" in resp.headers["Location"]


def test_board_requires_login(monkeypatch):
    """未登录访问按 web 层习惯 302 到登录页,不出现 500。"""
    def _no_token():
        raise ValueError("no token")

    monkeypatch.setattr(web_app, "_decode_bearer_token", _no_token)
    web_app.app.config["TESTING"] = True
    resp = web_app.app.test_client().get(f"/session/{SID}/matrix")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_board_adjust_button_disabled_when_finished(client, store):
    """任务已结束(无决策等待):看板可进,调整机位置灰不可点。"""
    _install_solved_session(store, step="finished")
    store.pop(f"sessions/{SID}/review_decision.json", None)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "调整机位" in html
    assert "disabled" in html
    assert f'href="/session/{SID}/review/resources"' not in html


# ── 任务页入口 ─────────────────────────────────────────────────────────────


def test_session_page_board_entry_done_and_finished(client, store):
    _install_solved_session(store, step="done")
    html = client.get(f"/session/{SID}").data.decode("utf-8")
    assert f'href="/session/{SID}/matrix"' in html
    assert "机位看板" in html

    _install_solved_session(store, step="finished")
    store.pop(f"sessions/{SID}/review_decision.json", None)
    html = client.get(f"/session/{SID}").data.decode("utf-8")
    assert f'href="/session/{SID}/matrix"' in html
    assert "机位看板" in html


def test_session_page_no_entry_for_legacy(client, store):
    _install_solved_session(store, step="done", legacy=True)
    html = client.get(f"/session/{SID}").data.decode("utf-8")
    assert f'/session/{SID}/matrix' not in html


def test_session_page_no_entry_when_unsolved(client, store):
    store[f"sessions/{SID}/meta.json"] = {
        "session_id": SID, "owner_sub": "tester",
        "step": "reviewing_constraints", "execution_arn": "",
    }
    store[f"sessions/{SID}/review_constraints.json"] = {
        "session_id": SID, "step": "constraints", "task_token": "fake-token",
    }
    html = client.get(f"/session/{SID}").data.decode("utf-8")
    assert f'/session/{SID}/matrix' not in html


# ── 调整机位:资源确认页借用决策 token 进入重跑回路 ─────────────────────────


def test_resources_page_armed_from_decision_wait(client, store):
    """决策等待下资源确认页直接可开(借用 token 合成等待件),合成件不落盘。"""
    _install_solved_session(store, step="done")
    resp = client.get(f"/session/{SID}/review/resources")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'class="seat-edit"' in html
    # 合成件不落盘:步骤推断不受污染(任务页仍显示 done)
    assert f"sessions/{SID}/review_resources.json" not in store


def test_resources_page_unarmed_without_any_wait(client, store):
    """无任何等待件(任务已结束):资源确认页仍 302 未就绪。"""
    _install_solved_session(store, step="finished")
    store.pop(f"sessions/{SID}/review_decision.json", None)
    resp = client.get(f"/session/{SID}/review/resources")
    assert resp.status_code == 302


def test_resources_post_loop_sends_loop_action(client, store, monkeypatch):
    """借用件确认提交:回传 {"action": "loop"}(与结果页「重新调整」同一输出),
    决策 token 消费一次并删除其等待文件,回规则审核步。"""
    calls = []

    class _SfnStub:
        def send_task_success(self, taskToken=None, output=None):
            calls.append({"taskToken": taskToken, "output": json.loads(output)})

    monkeypatch.setattr(web_app, "sfn", _SfnStub())
    _install_solved_session(store, step="done")
    # 提交走预检完整门禁:换一份无阻断项的报告,等价于线上全部确认后的状态
    store[f"sessions/{SID}/preflight_report.json"] = {
        "version": 1, "file_version": "fv-open", "issues": [],
    }
    store[f"sessions/{SID}/preflight_confirmations.json"] = {
        "version": 1, "file_version": "fv-open", "confirmations": {},
    }
    store[f"sessions/{SID}/review_decision.json"] = {
        "session_id": SID, "step": "decision", "task_token": "real-token-loop",
    }
    doc = _resources_doc()
    resp = client.post(
        f"/session/{SID}/review/resources",
        data={"resources_json": json.dumps(doc, ensure_ascii=False)},
    )
    assert resp.status_code == 302
    assert calls == [{"taskToken": "real-token-loop", "output": {"action": "loop"}}]
    assert f"sessions/{SID}/review_decision.json" not in store
    assert f"sessions/{SID}/resources.json" in store
    assert store[f"sessions/{SID}/meta.json"]["step"] == "review_constraints"


# ── 资源确认页机位编辑列 ───────────────────────────────────────────────────


def test_resources_page_renders_seat_editor_columns(client, store):
    _install_solved_session(store, step="done")
    store[f"sessions/{SID}/review_resources.json"] = {
        "session_id": SID, "step": "resources", "task_token": "fake-token",
    }
    resp = client.get(f"/session/{SID}/review/resources")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'class="seat-edit"' in html
    assert "已预订团位 F/C/Y" in html
    assert "计划追加机位 F/C/Y" in html
    # 现值预填:北京-2 已预订 C=15
    assert 'data-pid="PAIR-北京-2" data-field="已预订团位" data-cabin="C"' in html
    assert 'value="15"' in html


def test_resources_post_seat_edit_roundtrip(client, store):
    """改机位数字提交:回写 resources.json(服务端校验与回写链路保留)。"""
    _install_solved_session(store, step="done")
    # 提交走预检完整门禁:换一份无阻断项的报告,等价于线上全部确认后的状态
    store[f"sessions/{SID}/preflight_report.json"] = {
        "version": 1, "file_version": "fv-open", "issues": [],
    }
    store[f"sessions/{SID}/preflight_confirmations.json"] = {
        "version": 1, "file_version": "fv-open", "confirmations": {},
    }
    store[f"sessions/{SID}/review_resources.json"] = {
        "session_id": SID, "step": "resources", "task_token": "fake-token",
    }
    doc = _resources_doc()
    pair = next(p for p in doc["resources"]["flight_pair"]
                if p["id"] == "PAIR-香港-3")
    pair["attrs"]["已预订团位"]["C"] = 10
    resp = client.post(
        f"/session/{SID}/review/resources",
        data={"resources_json": json.dumps(doc, ensure_ascii=False)},
    )
    assert resp.status_code == 302
    written = store[f"sessions/{SID}/resources.json"]
    wpair = next(p for p in written["resources"]["flight_pair"]
                 if p["id"] == "PAIR-香港-3")
    assert wpair["attrs"]["已预订团位"]["C"] == 10


# ── 改数后看板数据跟变(图自动更新的服务端依据) ─────────────────────────────


def test_matrix_follows_resources_after_seat_edit(client, store):
    _install_solved_session(store, step="done")
    before = web_app._result_matrix(SID)
    cell = next(r for r in before["rows"] if r["name"] == "香港-3")["cells"]["C"]
    assert (cell["status"], cell["text"]) == ("alive", "剩 7")
    # 调整机位:香港-3 已预订 C 20 → 10;floor(10×0.8)=8 < 占用 9 -> 占满 9/8
    doc = store[f"sessions/{SID}/resources.json"]
    pair = next(p for p in doc["resources"]["flight_pair"]
                if p["id"] == "PAIR-香港-3")
    pair["attrs"]["已预订团位"]["C"] = 10
    after = web_app._result_matrix(SID)
    cell = next(r for r in after["rows"] if r["name"] == "香港-3")["cells"]["C"]
    assert (cell["status"], cell["text"]) == ("full", "占满 9/8")
