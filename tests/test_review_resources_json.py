# -*- coding: utf-8 -*-
"""资源确认页 JSON 提交路径与规则确认页客座率上限的定向测试。

调整建议页整页下线(2026-12-30 拍板)后保留的覆盖:
- 资源确认页 POST resources_json 的机位值回写与非负整数服务端校验;
- 规则确认页 max_ratio 写入/注入/非法值拦截与编译生效;
- 被删的调整页路由(/session/<sid>/adjust*)一律 404。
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
from factories import demo_constraints, demo_resources  # noqa: E402

SID = "reviewjson01"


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
            if Key and Key.endswith("solution.csv"):
                text = (
                    "人员ID,求解状态,属地城市,户籍号,未分配原因\n"
                    "P009,未分配,北京,HJ-9,机位不足\n"
                )
                return {"Body": io.BytesIO(text.encode("utf-8-sig"))}
            raise AssertionError(f"unexpected S3 get_object: {Key}")

    monkeypatch.setattr(web_app, "s3", _S3Stub())
    return objects


def _constraints_doc():
    items = []
    for c in demo_constraints():
        items.append({
            "id": c.id,
            "kind": c.kind.value if hasattr(c.kind, "value") else c.kind,
            "type": c.type.value if hasattr(c.type, "value") else c.type,
            "params": dict(c.params),
            "description": c.description,
            "source": c.source,
            "weight": c.weight,
            "enabled": True,
        })
    return {"version": 1, "constraints": items, "validation": {}}


def _legacy_resources_doc():
    rs = demo_resources()
    return {
        "version": 1,
        "resources": {
            "person": [{"id": r.id, "attrs": dict(r.attrs)} for r in rs.persons],
            "flight": [{"id": r.id, "attrs": dict(r.attrs)} for r in rs.flights],
            "flight_pair": [{"id": r.id, "attrs": dict(r.attrs)} for r in rs.flight_pairs],
            "connection": [],
            "airline": [],
        },
    }


def _install_session(store):
    store[f"sessions/{SID}/meta.json"] = {
        "session_id": SID, "owner_sub": "tester",
        "step": "done", "execution_arn": "",
    }
    store[f"sessions/{SID}/constraints.json"] = _constraints_doc()
    store[f"sessions/{SID}/resources.json"] = _legacy_resources_doc()
    store[f"sessions/{SID}/solve_result.json"] = {
        "status": "OPTIMAL", "num_assigned": 4,
        "num_unassigned": 1, "convenience_score": 0, "cost_score": 0,
    }
    store[f"sessions/{SID}/review_decision.json"] = {
        "session_id": SID, "step": "decision", "task_token": "fake-token",
    }


def _constraint_form_rows(doc, *, skip_ratio=False):
    fields = {}
    rows = [
        c for c in doc["constraints"]
        if not (skip_ratio and c["type"] == "capacity_ratio")
    ]
    fields["constraint_count"] = str(len(rows))
    for i, c in enumerate(rows):
        fields[f"id_{i}"] = c["id"]
        fields[f"type_{i}"] = c["type"]
        fields[f"description_{i}"] = c["description"]
        fields[f"kind_{i}"] = c["kind"]
        fields[f"weight_{i}"] = str(c["weight"])
        fields[f"source_{i}"] = c["source"]
        fields[f"enabled_{i}"] = "1"
    return fields


# ── 资源确认页 JSON 提交:机位值回写 + 非法输入拦截 ─────────────────────────


def test_resources_json_seat_values_roundtrip(client, store):
    _install_session(store)
    store[f"sessions/{SID}/review_resources.json"] = {
        "session_id": SID, "step": "resources", "task_token": "fake-token",
    }
    doc = _legacy_resources_doc()
    pair = doc["resources"]["flight_pair"][0]
    pair["attrs"]["已预订团位"] = {"F": None, "C": 15, "Y": 40}
    pair["attrs"]["计划追加机位"] = {"F": None, "C": 3, "Y": None}
    pair["attrs"]["备注"] = "该航班剩余3个公务舱"
    resp = client.post(
        f"/session/{SID}/review/resources",
        data={"resources_json": json.dumps(doc, ensure_ascii=False)},
    )
    assert resp.status_code == 302
    written = store[f"sessions/{SID}/resources.json"]
    written_pair = written["resources"]["flight_pair"][0]["attrs"]
    assert written_pair["已预订团位"] == {"F": None, "C": 15, "Y": 40}
    assert written_pair["计划追加机位"] == {"F": None, "C": 3, "Y": None}
    assert written_pair["备注"] == "该航班剩余3个公务舱"


def test_first_confirm_snapshots_original_resources(client, store):
    """首次确认留原始机位快照(弹窗持久标记基线);再次确认不覆盖快照。"""
    _install_session(store)
    # 首轮确认前没有 resources.json;确认后快照=本次确认内容
    store.pop(f"sessions/{SID}/resources.json")
    store[f"sessions/{SID}/review_resources.json"] = {
        "session_id": SID, "step": "resources", "task_token": "fake-token",
    }
    doc = _legacy_resources_doc()
    doc["resources"]["flight_pair"][0]["attrs"]["已预订团位"] = {
        "F": None, "C": 15, "Y": 40}
    resp = client.post(
        f"/session/{SID}/review/resources",
        data={"resources_json": json.dumps(doc, ensure_ascii=False)},
    )
    assert resp.status_code == 302
    original = store[f"sessions/{SID}/resources_original.json"]
    assert original["resources"]["flight_pair"][0]["attrs"][
        "已预订团位"] == {"F": None, "C": 15, "Y": 40}
    # 二次确认(回路重审):resources.json 更新,快照保持首次口径不覆盖
    store[f"sessions/{SID}/review_resources.json"] = {
        "session_id": SID, "step": "resources", "task_token": "fake-token",
    }
    doc2 = _legacy_resources_doc()
    doc2["resources"]["flight_pair"][0]["attrs"]["已预订团位"] = {
        "F": None, "C": 99, "Y": 40}
    resp = client.post(
        f"/session/{SID}/review/resources",
        data={"resources_json": json.dumps(doc2, ensure_ascii=False)},
    )
    assert resp.status_code == 302
    assert store[f"sessions/{SID}/resources.json"]["resources"][
        "flight_pair"][0]["attrs"]["已预订团位"]["C"] == 99
    assert store[f"sessions/{SID}/resources_original.json"]["resources"][
        "flight_pair"][0]["attrs"]["已预订团位"]["C"] == 15


@pytest.mark.parametrize("bad_value", [-1, 3.5, "abc", True])
def test_invalid_seat_values_rejected(client, store, bad_value):
    _install_session(store)
    store[f"sessions/{SID}/review_resources.json"] = {
        "session_id": SID, "step": "resources", "task_token": "fake-token",
    }
    before = store[f"sessions/{SID}/resources.json"]
    doc = _legacy_resources_doc()
    doc["resources"]["flight_pair"][0]["attrs"]["已预订团位"] = {"C": bad_value}
    resp = client.post(
        f"/session/{SID}/review/resources",
        data={"resources_json": json.dumps(doc, ensure_ascii=False)},
    )
    assert resp.status_code == 200
    assert "校验失败".encode("utf-8") in resp.data
    # 非法输入不落盘:resources.json 仍是修改前内容。
    assert store[f"sessions/{SID}/resources.json"] is before


# ── 规则确认页全局参数:max_ratio 写入与注入 ────────────────────────────────


def test_review_constraints_writes_max_ratio(client, store):
    _install_session(store)
    store[f"sessions/{SID}/review_constraints.json"] = {
        "session_id": SID, "step": "constraints", "task_token": "fake-token",
    }
    form = _constraint_form_rows(_constraints_doc())
    form["max_ratio_pct"] = "95"
    resp = client.post(f"/session/{SID}/review/constraints", data=form)
    assert resp.status_code == 302
    written = store[f"sessions/{SID}/constraints.json"]
    ratio = next(c for c in written["constraints"] if c["type"] == "capacity_ratio")
    assert ratio["params"]["max_ratio"] == 0.95


def test_review_constraints_injects_missing_ratio(client, store):
    _install_session(store)
    store[f"sessions/{SID}/review_constraints.json"] = {
        "session_id": SID, "step": "constraints", "task_token": "fake-token",
    }
    form = _constraint_form_rows(_constraints_doc(), skip_ratio=True)
    form["max_ratio_pct"] = "100"
    resp = client.post(f"/session/{SID}/review/constraints", data=form)
    assert resp.status_code == 302
    written = store[f"sessions/{SID}/constraints.json"]
    injected = next(c for c in written["constraints"] if c["type"] == "capacity_ratio")
    assert injected["id"] == "GLOBAL-CAPACITY-RATIO"
    assert injected["params"]["max_ratio"] == 1.0
    assert injected["enabled"] is True


@pytest.mark.parametrize("bad", ["30", "abc", "120", "1.5"])
def test_review_constraints_rejects_bad_ratio(client, store, bad):
    _install_session(store)
    store[f"sessions/{SID}/review_constraints.json"] = {
        "session_id": SID, "step": "constraints", "task_token": "fake-token",
    }
    form = _constraint_form_rows(_constraints_doc())
    form["max_ratio_pct"] = bad
    resp = client.post(f"/session/{SID}/review/constraints", data=form)
    assert resp.status_code == 400


def test_injected_ratio_compiles_with_expected_limit():
    """注入/改写后的 max_ratio 编译生效:cap=8 时 95% → 上限 7,100% → 8。"""
    from ortools.sat.python import cp_model

    from factories import make_person, make_resources
    from pipeline.compiler import compile_model
    from pipeline.constraints import ConstraintIR

    base = demo_resources()
    # 8 名经济舱人员(户籍号各不相同,避免同组约束干扰),需求足够顶到上限。
    persons = [
        make_person(f"Y{i:02d}", cabin="经济舱", household=f"HJ-{i}")
        for i in range(8)
    ]
    resources = make_resources(persons, base.flights, base.flight_pairs)

    def _max_y(ratio):
        rule = ConstraintIR(
            id="GLOBAL-CAPACITY-RATIO", kind="hard", type="capacity_ratio",
            params={"target": "flight", "by_cabin": True, "max_ratio": ratio},
            description=f"客座率上限 {ratio:.0%}", source="全局参数",
        )
        ctx = compile_model([rule], resources)
        y_var = ctx.seats_used["CA1234"]["Y"]
        ctx.model.maximize(y_var)
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 5
        status = solver.solve(ctx.model)
        assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        return int(solver.value(y_var))

    assert _max_y(0.95) == 7
    assert _max_y(1.0) == 8


# ── 调整建议页整页下线:被删路由一律 404 ────────────────────────────────────


def test_adjust_page_route_removed(client, store):
    _install_session(store)
    resp = client.get(f"/session/{SID}/adjust")
    assert resp.status_code == 404


@pytest.mark.parametrize("path", [
    "/adjust/whatif",
    "/adjust/apply",
    "/adjust/topup/whatif",
    "/adjust/topup/apply",
    "/adjust/dismiss",
    "/adjust/rollback",
])
def test_adjust_api_routes_removed(client, store, path):
    _install_session(store)
    resp = client.post(f"/session/{SID}{path}", data={})
    assert resp.status_code == 404


def test_result_page_has_no_adjust_entry(client, store):
    _install_session(store)
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    assert f"/session/{SID}/adjust".encode("utf-8") not in resp.data
    assert "在线调整".encode("utf-8") not in resp.data
