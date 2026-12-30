# -*- coding: utf-8 -*-
"""看板结果摘要条与死格点击预填的定向测试(拍板 2026-12-31 两缺口)。

覆盖:
- 摘要条:看板顶部显示本次已分/未分大数(实时解析 solution.csv,与结果页
  同源);无前次记录时无增减徽标;有记录时显示 上次 a/b → 本次 c/d 与
  已分/未分增减;摘要条跳结果页;INFEASIBLE/产物缺失不显示;
- 前次人数记录:board_adjust 与结果页 decide loop 触发重跑时各记录一次
  (只记人数与时间,不记名单);重跑后看板徽标自动算出增减;
- 死格预填数据:整案不可用行 suggest_reserved=总承运最小值 x25% 取整
  (F=2/C=10/Y=76);占满格 suggest_extra=ceil((占用+未分)/客座率)−容量
  (占用 32 未分 1 客座率 0.8 容量 40 → 2);备注封死/空白格不带建议数字;
- 点击接线:决策等待下死格带 m-click 与 data 属性,无决策等待不带;
  严格边界不变(无试算/预计/快照字样)。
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


def _open_preflight(store):
    """提交走预检完整门禁:换一份无阻断项的报告,等价线上全部确认后的状态。"""
    store[f"sessions/{SID}/preflight_report.json"] = {
        "version": 1, "file_version": "fv-open", "issues": [],
    }
    store[f"sessions/{SID}/preflight_confirmations.json"] = {
        "version": 1, "file_version": "fv-open", "confirmations": {},
    }


def _edited_resources_doc():
    doc = _resources_doc()
    pair = next(p for p in doc["resources"]["flight_pair"]
                if p["id"] == "PAIR-香港-3")
    pair["attrs"]["已预订团位"]["C"] = 10
    return doc


# ── 摘要条 ────────────────────────────────────────────────────────────────


def test_summary_bar_current_counts_without_badge(client, store):
    """首次进看板(无前次记录):只显示本次大数,无增减徽标;点击跳结果页。"""
    _install_solved_session(store)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'class="board-summary"' in html
    assert f'href="/session/{SID}/result"' in html
    bar = html[html.index('class="board-summary"'):]
    bar = bar[:bar.index("</a>")]
    assert ">79<" in bar and ">1<" in bar
    assert "已分" in bar and "未分" in bar
    # 无前次记录:无徽标
    assert "bs-badge" not in bar
    assert "上次" not in bar


def test_summary_bar_badge_against_prev_record(client, store):
    """有前次记录(77/3):徽标显示 上次 77/3 → 本次 79/1,已分 +2 未分 -2。"""
    _install_solved_session(store)
    store[f"sessions/{SID}/prev_board_summary.json"] = {
        "assigned": 77, "unassigned": 3,
        "recorded_at": "2026-12-31T00:00:00+00:00",
    }
    html = client.get(f"/session/{SID}/matrix").data.decode("utf-8")
    assert "上次 77/3" in html
    assert "本次 79/1" in html
    assert "已分 +2" in html
    assert "未分 -2" in html
    # 已分增加:徽标为正向样式
    assert "bs-badge bs-up" in html


def test_summary_bar_hidden_when_infeasible(client, store):
    """INFEASIBLE 无产物:不显示摘要条,看板照常占位。"""
    _install_solved_session(store)
    store[f"sessions/{SID}/solve_result.json"] = {
        "status": "INFEASIBLE", "num_assigned": 0, "num_unassigned": 80,
        "convenience_score": 0, "cost_score": 0,
    }
    html = client.get(f"/session/{SID}/matrix").data.decode("utf-8")
    assert 'class="board-summary"' not in html
    assert "机位状态待求解后生成" in html


def test_summary_bar_bad_prev_record_ignored(client, store):
    """前次记录形状不对(缺键/非整数):按无记录处理,只显示本次数。"""
    _install_solved_session(store)
    store[f"sessions/{SID}/prev_board_summary.json"] = {"assigned": "79"}
    html = client.get(f"/session/{SID}/matrix").data.decode("utf-8")
    assert 'class="board-summary"' in html
    assert "上次" not in html


# ── 前次人数记录(重跑触发时) ──────────────────────────────────────────────


def test_adjust_records_prev_counts(client, store):
    """board_adjust 触发重跑:记录前次人数(79/1),只记人数与时间,不记名单。"""
    _install_solved_session(store)
    _open_preflight(store)
    resp = client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(_edited_resources_doc(),
                                           ensure_ascii=False),
              "max_ratio_pct": "90"},
    )
    assert resp.status_code == 302
    prev = store[f"sessions/{SID}/prev_board_summary.json"]
    assert prev["assigned"] == 79
    assert prev["unassigned"] == 1
    assert set(prev) == {"assigned", "unassigned", "recorded_at"}


def test_badge_after_adjust_rerun(client, store):
    """重跑后看板:徽标自动对照刚记录的前次人数(产物未变时增减为 0)。"""
    _install_solved_session(store)
    _open_preflight(store)
    client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(_edited_resources_doc(),
                                           ensure_ascii=False),
              "max_ratio_pct": "90"},
    )
    html = client.get(f"/session/{SID}/matrix").data.decode("utf-8")
    assert "上次 79/1" in html
    assert "本次 79/1" in html
    assert "bs-badge bs-flat" in html


def test_decide_loop_records_prev_counts(client, store, monkeypatch):
    """结果页「重新调整」(decide loop)触发重跑:同样记录前次人数。"""
    class _SfnStub:
        def send_task_success(self, **kwargs):
            return None

    monkeypatch.setattr(web_app, "sfn", _SfnStub())
    _install_solved_session(store)
    store[f"sessions/{SID}/review_decision.json"]["task_token"] = "real-token"
    resp = client.post(f"/session/{SID}/decide", data={"action": "loop"})
    assert resp.status_code == 302
    prev = store.get(f"sessions/{SID}/prev_board_summary.json")
    assert prev is not None
    assert prev["assigned"] == 79
    assert prev["unassigned"] == 1
    assert set(prev) == {"assigned", "unassigned", "recorded_at"}
    # 旧求解产物清理行为不变
    assert f"sessions/{SID}/solve_result.json" not in store


# ── 死格预填数据(服务端口径) ──────────────────────────────────────────────


def test_dead_cell_suggestion_payloads(client, store):
    _install_solved_session(store)
    matrix = web_app._result_matrix(SID)
    assert matrix is not None
    by_name = {r["name"]: r for r in matrix["rows"]}
    # 整案不可用行(EK):建议补录量 = 各航段该舱位总承运最小值 x25% 取整
    # (总机位 F8/C42/Y304 → 2/10/76)
    ek = by_name["北京-1"]
    assert ek["all_blank"] is True
    assert ek["suggest_reserved"] == {"F": 2, "C": 10, "Y": 76}
    # 占满格:建议追加量 = ceil((占用+未分)/客座率) − 容量
    # (北京-2 Y:占用 32 未分 1 客座率 0.8 容量 40 → ceil(41.25)-40=2)
    y = by_name["北京-2"]["cells"]["Y"]
    assert y["status"] == "full"
    assert y["suggest_extra"] == 2
    # 共享段占满格:容量 12,占用 9 → ceil(10/0.8)-12=1
    c = by_name["北京-4"]["cells"]["C"]
    assert c["status"] == "full"
    assert c["suggest_extra"] == 1
    # 备注封死格:不带建议数字(预填=清空,由前端按 status 处理)
    rk = by_name["上海-2"]["cells"]["C"]
    assert rk["status"] == "remark0"
    assert "suggest_extra" not in rk
    rk2 = by_name["北京-2"]["cells"]["C"]
    assert rk2["status"] == "remark_full"
    assert "suggest_extra" not in rk2
    # 空白格:不带建议数字(只聚焦,不预填)
    bl = by_name["北京-2"]["cells"]["F"]
    assert bl["status"] == "blank"
    assert "suggest_extra" not in bl


# ── 死格点击接线(模板) ────────────────────────────────────────────────────


def test_dead_cells_clickable_with_data_attrs(client, store):
    """决策等待下:死格带 m-click 与预填所需 data 属性;活格不带。"""
    _install_solved_session(store)
    html = client.get(f"/session/{SID}/matrix").data.decode("utf-8")
    # EK 合并格:pid/status + 建议补录量 JSON
    assert 'data-pid="PAIR-北京-1" data-cabin="" data-status="ek"' in html
    assert "data-suggest='{" in html
    assert '"F": 2' in html and '"C": 10' in html and '"Y": 76' in html
    # 占满格:建议追加量
    assert 'data-pid="PAIR-北京-2" data-cabin="Y" data-status="full"' in html
    assert 'data-suggest-extra="2"' in html
    # 备注封死格(=0 与帽用尽)
    assert 'data-pid="PAIR-上海-2" data-cabin="C" data-status="remark0"' in html
    assert 'data-pid="PAIR-北京-2" data-cabin="C" data-status="remark_full"' in html
    # 空白格
    assert 'data-pid="PAIR-北京-2" data-cabin="F" data-status="blank"' in html
    # 死格可点,活格(香港-3 C 剩 7)不可点
    assert ' m-click"' in html
    assert "m-alive m-click" not in html
    # 严格边界不变:无试算/预计数/快照字样
    for banned in ("试算", "预计", "快照"):
        assert banned not in html


def test_dead_cells_not_clickable_without_decision_wait(client, store):
    """任务已结束(无决策等待):死格不带 m-click,不渲染弹窗。"""
    _install_solved_session(store, step="finished")
    store.pop(f"sessions/{SID}/review_decision.json", None)
    html = client.get(f"/session/{SID}/matrix").data.decode("utf-8")
    assert ' m-click"' not in html
    assert 'id="adjustModal"' not in html
