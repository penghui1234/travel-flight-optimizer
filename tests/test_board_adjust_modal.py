# -*- coding: utf-8 -*-
"""看板页「调整机位」就地弹窗与确认重跑端点的定向测试(拍板 2026-12-31)。

覆盖:
- 弹窗渲染:决策等待下看板按钮开弹窗(不再跳资源确认页);规则区客座率
  上限预填当前值;机位区全部方案 F/C/Y 已预订/计划追加+备注剩余公务舱
  预填现值(与资源确认页同一语义);取消在左主按钮在右、点遮罩可关闭;
  严格边界:无试算/预计数/快照字样;无决策等待不出弹窗;
- 端点 POST /session/<sid>/board/adjust:
  · 校验:机位非法/客座率越界不落盘;无决策等待不写回;
  · fake token:机位+客座率落盘、决策等待消费、meta=solving;
  · 真实 token 全回路:回传 {"action":"loop"}(与「重新调整」同一输出)->
    状态机重挂规则等待 -> 服务端代确认 constraints_json -> meta=solving;
  · 降级:规则等待超时未就绪 -> 数据已写回,转规则确认页手动确认;
- 重跑期间看板显示求解中+定时自刷;执行失败显示失败提示。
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
    """决策等待中的已求解新格式任务;预检门禁已解除(等价线上全部确认后)。"""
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
    store[f"sessions/{SID}/preflight_report.json"] = {
        "version": 1, "file_version": "fv-open", "issues": [],
    }
    store[f"sessions/{SID}/preflight_confirmations.json"] = {
        "version": 1, "file_version": "fv-open", "confirmations": {},
    }
    store[f"sessions/{SID}/review_decision.json"] = {
        "session_id": SID, "step": "decision", "task_token": "fake-token",
    }


def _edited_resources_doc():
    """香港-3 已预订 C 20 → 10(改一个机位数字)。"""
    doc = _resources_doc()
    pair = next(p for p in doc["resources"]["flight_pair"]
                if p["id"] == "PAIR-香港-3")
    pair["attrs"]["已预订团位"]["C"] = 10
    return doc


# ── 弹窗渲染 ──────────────────────────────────────────────────────────────


def test_board_renders_adjust_modal(client, store):
    _install_solved_session(store)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    # 按钮开弹窗,不再跳资源确认页
    assert 'onclick="openAdjustModal()"' in html
    assert f'href="/session/{SID}/review/resources"' not in html
    # 弹窗结构:遮罩点关、取消在左主按钮在右
    assert 'id="adjustModal"' in html
    assert "if(event.target===this)closeAdjustModal()" in html
    modal = html[html.index('id="adjustModal"'):]
    assert modal.index("取消") < modal.index("确认并重跑")
    # 规则区:客座率上限预填当前值(constraints.json 0.8 -> 80)
    assert 'id="adjustRatio"' in html
    assert 'value="80"' in html
    # 机位区:全部方案预填现值(与资源确认页同一语义)
    assert html.count('class="adj-pair"') == len(
        _resources_doc()["resources"]["flight_pair"]
    )
    assert 'data-pid="PAIR-北京-2" data-field="已预订团位" data-cabin="C"' in html
    assert "已预订团位 F/C/Y" in html
    assert "计划追加机位 F/C/Y" in html
    assert "备注剩余公务舱" in html
    # 提交落点:确认并重跑端点
    assert f'action="/session/{SID}/board/adjust"' in html
    # 严格边界:无试算/预计数/快照
    for banned in ("试算", "预计", "快照"):
        assert banned not in html


def test_board_no_modal_without_decision_wait(client, store):
    """任务已结束(无决策等待):按钮置灰,不渲染弹窗。"""
    _install_solved_session(store, step="finished")
    store.pop(f"sessions/{SID}/review_decision.json", None)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "调整机位" in html
    assert "disabled" in html
    assert 'id="adjustModal"' not in html
    assert "确认并重跑" not in html


def test_board_shows_solving_state(client, store):
    """重跑期间(meta=solving 且无决策等待):求解中提示+定时自刷+按钮置灰。"""
    _install_solved_session(store, step="solving")
    store.pop(f"sessions/{SID}/review_decision.json", None)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "正在重新求解" in html
    assert "location.reload()" in html
    assert "disabled" in html
    assert 'id="adjustModal"' not in html


def test_board_shows_failed_state(client, store, monkeypatch):
    """重跑执行失败:失败提示,不再自刷。"""
    _install_solved_session(store, step="solving")
    store.pop(f"sessions/{SID}/review_decision.json", None)
    store[f"sessions/{SID}/meta.json"]["execution_arn"] = "arn:aws:states:cn-north-1:1:execution:x"
    monkeypatch.setattr(web_app, "_get_execution_status", lambda arn: "FAILED")
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "重新求解执行失败" in html
    assert "location.reload()" not in html


# ── 端点:校验(不落盘) ────────────────────────────────────────────────────


def test_adjust_requires_decision_wait(client, store):
    """无决策等待:不写回任何东西。"""
    _install_solved_session(store, step="finished")
    store.pop(f"sessions/{SID}/review_decision.json", None)
    before = store[f"sessions/{SID}/resources.json"]
    resp = client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(_edited_resources_doc(),
                                           ensure_ascii=False),
              "max_ratio_pct": "90"},
    )
    assert resp.status_code == 302
    assert store[f"sessions/{SID}/resources.json"] is before
    assert store[f"sessions/{SID}/constraints.json"]["constraints"][0][
        "params"]["max_ratio"] == 0.8


def test_adjust_rejects_bad_seat_value(client, store):
    """机位非法(负数):报错,不落盘,决策等待仍在。"""
    _install_solved_session(store)
    doc = _edited_resources_doc()
    pair = next(p for p in doc["resources"]["flight_pair"]
                if p["id"] == "PAIR-香港-3")
    pair["attrs"]["已预订团位"]["C"] = -1
    before = store[f"sessions/{SID}/resources.json"]
    resp = client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(doc, ensure_ascii=False),
              "max_ratio_pct": "90"},
    )
    assert resp.status_code == 302
    assert store[f"sessions/{SID}/resources.json"] is before
    assert f"sessions/{SID}/review_decision.json" in store


def test_adjust_rejects_bad_ratio(client, store):
    """客座率越界(49):报错,机位数据也不落盘(先校验后落盘)。"""
    _install_solved_session(store)
    before = store[f"sessions/{SID}/resources.json"]
    resp = client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(_edited_resources_doc(),
                                           ensure_ascii=False),
              "max_ratio_pct": "49"},
    )
    assert resp.status_code == 302
    assert store[f"sessions/{SID}/resources.json"] is before
    assert store[f"sessions/{SID}/constraints.json"]["constraints"][0][
        "params"]["max_ratio"] == 0.8
    assert f"sessions/{SID}/review_decision.json" in store


# ── 端点:fake token 写回 ──────────────────────────────────────────────────


def test_adjust_fake_token_writes_back(client, store, monkeypatch):
    """fake token:机位+客座率落盘、决策等待消费、meta=solving、不触 sfn。"""
    class _SfnStub:
        def send_task_success(self, **kwargs):
            raise AssertionError("fake token 不应调用 sfn")

    monkeypatch.setattr(web_app, "sfn", _SfnStub())
    _install_solved_session(store)
    resp = client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(_edited_resources_doc(),
                                           ensure_ascii=False),
              "max_ratio_pct": "90"},
    )
    assert resp.status_code == 302
    assert f"/session/{SID}/matrix" in resp.headers["Location"]
    # 机位回写:香港-3 已预订 C 20 -> 10
    written = store[f"sessions/{SID}/resources.json"]
    wpair = next(p for p in written["resources"]["flight_pair"]
                 if p["id"] == "PAIR-香港-3")
    assert wpair["attrs"]["已预订团位"]["C"] == 10
    # 客座率回写:0.8 -> 0.9
    assert store[f"sessions/{SID}/constraints.json"]["constraints"][0][
        "params"]["max_ratio"] == 0.9
    # 决策等待消费,进入求解中
    assert f"sessions/{SID}/review_decision.json" not in store
    assert store[f"sessions/{SID}/meta.json"]["step"] == "solving"


def test_adjust_blank_ratio_keeps_constraints(client, store):
    """客座率留空=不改动,仍触发重跑(机位修改单独成立)。"""
    _install_solved_session(store)
    resp = client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(_edited_resources_doc(),
                                           ensure_ascii=False),
              "max_ratio_pct": ""},
    )
    assert resp.status_code == 302
    assert store[f"sessions/{SID}/constraints.json"]["constraints"][0][
        "params"]["max_ratio"] == 0.8
    assert store[f"sessions/{SID}/meta.json"]["step"] == "solving"


# ── 端点:真实 token 全回路与降级 ──────────────────────────────────────────


def test_adjust_real_token_full_loop(client, store, monkeypatch):
    """借用决策令牌走与「重新调整」完全相同的回路:
    loop -> 状态机重挂规则等待 -> 服务端代确认 constraints_json -> solving。"""
    calls = []

    class _SfnStub:
        def send_task_success(self, taskToken=None, output=None):
            calls.append({"taskToken": taskToken, "output": json.loads(output)})
            payload = json.loads(output)
            if payload.get("action") == "loop":
                # 模拟状态机:loop 后重挂规则等待(写入新 token)
                store[f"sessions/{SID}/review_constraints.json"] = {
                    "session_id": SID, "step": "constraints",
                    "task_token": "real-token-constraints",
                }

    monkeypatch.setattr(web_app, "sfn", _SfnStub())
    _install_solved_session(store)
    store[f"sessions/{SID}/review_decision.json"] = {
        "session_id": SID, "step": "decision", "task_token": "real-token-loop",
    }
    resp = client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(_edited_resources_doc(),
                                           ensure_ascii=False),
              "max_ratio_pct": "90"},
    )
    assert resp.status_code == 302
    assert f"/session/{SID}/matrix" in resp.headers["Location"]
    # 两次回传:loop(决策 token) -> constraints_json(规则等待 token)
    assert calls[0] == {"taskToken": "real-token-loop",
                        "output": {"action": "loop"}}
    assert calls[1]["taskToken"] == "real-token-constraints"
    constraints_json = calls[1]["output"]["constraints_json"]
    assert constraints_json["constraints"][0]["params"]["max_ratio"] == 0.9
    # 两个 token 各自消费一次,等待文件都删除
    assert f"sessions/{SID}/review_decision.json" not in store
    assert f"sessions/{SID}/review_constraints.json" not in store
    assert store[f"sessions/{SID}/meta.json"]["step"] == "solving"
    # 机位已写回
    written = store[f"sessions/{SID}/resources.json"]
    wpair = next(p for p in written["resources"]["flight_pair"]
                 if p["id"] == "PAIR-香港-3")
    assert wpair["attrs"]["已预订团位"]["C"] == 10


def test_adjust_degrades_when_constraint_wait_not_ready(client, store, monkeypatch):
    """规则等待超时未就绪:数据已写回不丢,转规则确认页手动确认(PR #64 路径)。"""
    calls = []

    class _SfnStub:
        def send_task_success(self, taskToken=None, output=None):
            calls.append({"taskToken": taskToken, "output": json.loads(output)})
            # 不写 review_constraints.json:模拟状态机重挂延迟

    monkeypatch.setattr(web_app, "sfn", _SfnStub())
    monkeypatch.setattr(web_app, "_BOARD_ADJUST_WAIT_SECONDS", 0.2)
    _install_solved_session(store)
    store[f"sessions/{SID}/review_decision.json"] = {
        "session_id": SID, "step": "decision", "task_token": "real-token-loop",
    }
    resp = client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(_edited_resources_doc(),
                                           ensure_ascii=False),
              "max_ratio_pct": "90"},
    )
    assert resp.status_code == 302
    assert f"/session/{SID}/review/constraints" in resp.headers["Location"]
    # 只回传了 loop;机位与规则已写回(用户到规则页确认即可)
    assert calls == [{"taskToken": "real-token-loop",
                      "output": {"action": "loop"}}]
    assert f"sessions/{SID}/review_decision.json" not in store
    assert store[f"sessions/{SID}/meta.json"]["step"] == "review_constraints"
    written = store[f"sessions/{SID}/resources.json"]
    wpair = next(p for p in written["resources"]["flight_pair"]
                 if p["id"] == "PAIR-香港-3")
    assert wpair["attrs"]["已预订团位"]["C"] == 10


# ── 弹窗改动持久标记:原始值基线渲染(拍板 2026-12-31) ──────────────────────


def _original_seats_block(html):
    marker = html.index('id="originalSeats"')
    block = html[marker:html.index("</script>", marker)]
    return json.loads(block[block.index(">") + 1:])


def test_board_renders_original_seat_baseline(client, store):
    """持久标记基线取首次确认快照:现值已被弹窗改过(C 20->10),
    originalSeats 仍是快照原始值 20,输入格照常渲染现值 10。"""
    _install_solved_session(store)
    store[f"sessions/{SID}/resources_original.json"] = _resources_doc()
    store[f"sessions/{SID}/resources.json"] = _edited_resources_doc()
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    data = _original_seats_block(html)
    assert data["PAIR-香港-3"]["已预订团位"]["C"] == 20
    # 输入格渲染现值(10),标记由前端按基线实时算
    tag_at = html.index('data-pid="PAIR-香港-3" data-field="已预订团位" data-cabin="C"')
    assert 'value="10"' in html[tag_at:tag_at + 120]
    # 前端持久标记逻辑到位:基线表 + _baselineFor 参与 seat-edit 比对
    assert 'id="originalSeats"' in html
    assert "_baselineFor(inp, inp.defaultValue)" in html


def test_board_baseline_falls_back_to_flights_llm(client, store):
    """老任务无快照:基线退回原始上传提取(flights_llm.json 的 flight_pairs)。"""
    _install_solved_session(store)
    doc = _resources_doc()
    pairs = doc["resources"]["flight_pair"]
    pair = next(p for p in pairs if p["id"] == "PAIR-香港-3")
    pair["attrs"]["已预订团位"] = {"F": None, "C": 33, "Y": None}
    store[f"sessions/{SID}/flights_llm.json"] = {"flight_pairs": pairs}
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    data = _original_seats_block(resp.data.decode("utf-8"))
    assert data["PAIR-香港-3"]["已预订团位"]["C"] == 33


def test_board_baseline_absent_renders_empty(client, store):
    """快照与上传提取都缺:originalSeats 为空(前端退回现值比对,不造数据)。"""
    _install_solved_session(store)
    resp = client.get(f"/session/{SID}/matrix")
    assert resp.status_code == 200
    assert _original_seats_block(resp.data.decode("utf-8")) == {}


def test_board_adjust_does_not_touch_original_snapshot(client, store):
    """弹窗确认重跑写 resources.json,原始快照不被覆盖(持久标记不失锚)。"""
    _install_solved_session(store)
    store[f"sessions/{SID}/resources_original.json"] = _resources_doc()
    resp = client.post(
        f"/session/{SID}/board/adjust",
        data={"resources_json": json.dumps(_edited_resources_doc(),
                                           ensure_ascii=False),
              "max_ratio_pct": "90"},
    )
    assert resp.status_code == 302
    original = store[f"sessions/{SID}/resources_original.json"]
    pair = next(p for p in original["resources"]["flight_pair"]
                if p["id"] == "PAIR-香港-3")
    assert pair["attrs"]["已预订团位"]["C"] == 20
    # 现值已更新
    written = store[f"sessions/{SID}/resources.json"]
    wpair = next(p for p in written["resources"]["flight_pair"]
                 if p["id"] == "PAIR-香港-3")
    assert wpair["attrs"]["已预订团位"]["C"] == 10
