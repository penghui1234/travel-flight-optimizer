# -*- coding: utf-8 -*-
"""在线调整+重新匹配(2026-12-30 拍板):机位表格编辑/客座率参数/what-if 试算/
一键应用重跑/快照回退/结果页入口的定向测试。"""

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
from factories import demo_constraints, demo_resources  # noqa: E402

SID = "adjustsid01"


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
    """单字典伪 S3:_load_s3_json/_put_s3_json 同源,应用落盘对后续读取可见。"""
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


def _install_session(store, *, baseline_assigned=4):
    store[f"sessions/{SID}/meta.json"] = {
        "session_id": SID, "owner_sub": "tester",
        "step": "done", "execution_arn": "",
    }
    store[f"sessions/{SID}/constraints.json"] = _constraints_doc()
    store[f"sessions/{SID}/resources.json"] = _legacy_resources_doc()
    store[f"sessions/{SID}/solve_result.json"] = {
        "status": "OPTIMAL", "num_assigned": baseline_assigned,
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


# ── 单元级:场景补丁 ────────────────────────────────────────────────────────


def _itinerary_doc():
    legs = [
        {"id": "L1", "attrs": {"航班号": "EK1", "总机位": {"F": 8, "C": 42, "Y": 304}}},
        {"id": "L2", "attrs": {"航班号": "EK2", "总机位": {"F": 8, "C": 42, "Y": 304}}},
    ]
    flights = [
        {"id": "IT-O", "attrs": {"行程类型": "itinerary", "leg_ids": ["L1"]}},
        {"id": "IT-R", "attrs": {"行程类型": "itinerary", "leg_ids": ["L2"]}},
    ]
    pairs = [
        {"id": "PAIR-EK", "attrs": {
            "outbound": "IT-O", "return": "IT-R", "航空公司": "阿联酋航空",
            "已预订团位": {"F": None, "C": 5, "Y": None},
            "计划追加机位": {"F": None, "C": None, "Y": None}}},
        {"id": "PAIR-AF", "attrs": {
            "outbound": "IT-O", "return": "IT-R", "航空公司": "法国航空",
            "已预订团位": {"F": None, "C": None, "Y": None},
            "计划追加机位": {"F": None, "C": 10, "Y": None}}},
    ]
    return {"version": 2, "resources": {
        "leg": legs, "flight": flights, "flight_pair": pairs}}


def test_ek_topup_fills_extra_by_min_total_ratio():
    doc, changes = web_app._apply_ek_topup(_itinerary_doc(), 80)
    payload = doc["resources"]["flight_pair"]
    ek = next(p for p in payload if p["id"] == "PAIR-EK")["attrs"]
    # floor(42*0.8)=33,已预订 5 → 追加 28;F floor(8*0.8)=6;Y floor(304*0.8)=243。
    assert ek["计划追加机位"] == {"F": 6, "C": 28, "Y": 243}
    af = next(p for p in payload if p["id"] == "PAIR-AF")["attrs"]
    assert af["计划追加机位"] == {"F": None, "C": 10, "Y": None}
    assert any("PAIR-EK" in c for c in changes)
    # 只补录不下调:已按 80% 补录后再按 50% 试算,原值保持不变。
    doc2, changes2 = web_app._apply_ek_topup(doc, 50)
    ek2 = next(p for p in doc2["resources"]["flight_pair"]
               if p["id"] == "PAIR-EK")["attrs"]
    assert ek2["计划追加机位"] == {"F": 6, "C": 28, "Y": 243}
    assert not any("PAIR-EK" in c for c in changes2)


def test_remark_restore_clears_attr_and_text():
    doc = _itinerary_doc()
    pair = doc["resources"]["flight_pair"][0]["attrs"]
    pair["备注剩余公务舱"] = 3
    pair["备注"] = "该航班剩余3个公务舱"
    pair2 = doc["resources"]["flight_pair"][1]["attrs"]
    pair2["备注剩余公务舱"] = 0
    pair2["备注"] = "该航班已没有公务舱"
    new_doc, changes = web_app._apply_remark_restore(doc)
    p1 = new_doc["resources"]["flight_pair"][0]["attrs"]
    p2 = new_doc["resources"]["flight_pair"][1]["attrs"]
    assert p1["备注剩余公务舱"] is None
    assert p1["备注"] is None or "公务舱" not in p1["备注"]
    assert p2["备注剩余公务舱"] is None
    assert p2["备注"] is None or "公务舱" not in p2["备注"]
    assert len(changes) == 2


def test_max_ratio_update_and_inject():
    doc = _constraints_doc()
    new_doc, changes = web_app._apply_max_ratio(doc, 95)
    ratio = next(c for c in new_doc["constraints"] if c["type"] == "capacity_ratio")
    assert ratio["params"]["max_ratio"] == 0.95
    assert changes
    # 缺该规则则注入。
    doc["constraints"] = [c for c in doc["constraints"] if c["type"] != "capacity_ratio"]
    new_doc2, changes2 = web_app._apply_max_ratio(doc, 100)
    injected = next(c for c in new_doc2["constraints"] if c["type"] == "capacity_ratio")
    assert injected["id"] == "GLOBAL-CAPACITY-RATIO"
    assert injected["params"]["max_ratio"] == 1.0
    assert any("注入" in c for c in changes2)


# ── 机位表格保存回写 + 非法输入拦截 ────────────────────────────────────────


def test_seat_table_save_roundtrip(client, store):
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


# ── what-if 预计数与 fake 重跑一致 ─────────────────────────────────────────


def test_whatif_estimate_matches_fake_rerun(client, store):
    _install_session(store)
    resp = client.post(f"/session/{SID}/adjust/whatif", data={"scenario": "ratio100"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["estimated"]["status"] in ("OPTIMAL", "FEASIBLE")
    estimated = data["estimated"]["num_assigned"]

    resp = client.post(
        f"/session/{SID}/adjust/apply", data={"scenario": "ratio100"}
    )
    assert resp.status_code == 302
    result = store[f"sessions/{SID}/solve_result.json"]
    # 预计数与重跑必须同一求解器同一路径:两次人数一致。
    assert result["num_assigned"] == estimated
    # 一键应用跳过逐步确认页:决策等待态清除,任务直接到 done。
    assert f"sessions/{SID}/review_decision.json" not in store
    assert store[f"sessions/{SID}/meta.json"]["step"] == "done"


def test_whatif_does_not_touch_session_data(client, store):
    _install_session(store)
    before_constraints = store[f"sessions/{SID}/constraints.json"]
    before_resources = store[f"sessions/{SID}/resources.json"]
    resp = client.post(f"/session/{SID}/adjust/whatif", data={"scenario": "ratio95"})
    assert resp.status_code == 200
    assert store[f"sessions/{SID}/constraints.json"] is before_constraints
    assert store[f"sessions/{SID}/resources.json"] is before_resources


# ── 快照留痕与一键回退 ─────────────────────────────────────────────────────


def test_snapshot_saved_and_rollback_restores(client, store):
    _install_session(store)
    original_resources = store[f"sessions/{SID}/resources.json"]

    # 详细修改:PAIR-CA 已预订团位 C → 3 并重新匹配。
    edited = _legacy_resources_doc()
    pair = next(p for p in edited["resources"]["flight_pair"] if p["id"] == "PAIR-CA")
    pair["attrs"]["已预订团位"] = {"F": None, "C": 3, "Y": None}
    resp = client.post(f"/session/{SID}/adjust/apply", data={
        "scenario": "custom",
        "resources_json": json.dumps(edited, ensure_ascii=False),
        "max_ratio_pct": "80",
    })
    assert resp.status_code == 302
    assert store[f"sessions/{SID}/resources.json"] != original_resources

    index = store[f"sessions/{SID}/adjust_history/index.json"]
    kinds = [v["kind"] for v in index["versions"]]
    assert kinds == ["baseline", "manual"]
    assert index["versions"][0]["time"]
    assert index["versions"][1]["changes"]
    assert any("PAIR-CA" in c for c in index["versions"][1]["changes"])

    # 一键回退到基线:数据恢复,重跑回到原结果。
    baseline_id = index["versions"][0]["id"]
    resp = client.post(
        f"/session/{SID}/adjust/rollback", data={"version_id": baseline_id}
    )
    assert resp.status_code == 302
    restored = store[f"sessions/{SID}/resources.json"]
    pair_restored = next(
        p for p in restored["resources"]["flight_pair"] if p["id"] == "PAIR-CA"
    )
    assert pair_restored["attrs"].get("已预订团位") is None
    result = store[f"sessions/{SID}/solve_result.json"]
    assert result["num_assigned"] == 4
    kinds_after = [v["kind"] for v in store[f"sessions/{SID}/adjust_history/index.json"]["versions"]]
    assert kinds_after[-1] == "rollback"


def test_custom_apply_rejects_invalid_seats(client, store):
    _install_session(store)
    edited = _legacy_resources_doc()
    edited["resources"]["flight_pair"][0]["attrs"]["已预订团位"] = {"C": -2}
    resp = client.post(f"/session/{SID}/adjust/apply", data={
        "scenario": "custom",
        "resources_json": json.dumps(edited, ensure_ascii=False),
        "max_ratio_pct": "80",
    })
    assert resp.status_code == 302
    assert f"sessions/{SID}/adjust_history/index.json" not in store


# ── 结果页入口与调整页基线 ─────────────────────────────────────────────────


def test_result_page_has_adjust_entry(client, store):
    _install_session(store)
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    assert f"/session/{SID}/adjust".encode("utf-8") in resp.data
    assert "在线调整".encode("utf-8") in resp.data


def test_adjust_page_renders_baseline(client, store):
    _install_session(store)
    resp = client.get(f"/session/{SID}/adjust")
    assert resp.status_code == 200
    assert "当前基线".encode("utf-8") in resp.data
    assert "以重跑结果为准".encode("utf-8") in resp.data
    assert "whatifProgress".encode("utf-8") in resp.data


def test_dismiss_records_state(client, store):
    _install_session(store)
    resp = client.post(f"/session/{SID}/adjust/dismiss", data={"scenario": "topup"})
    assert resp.status_code == 200
    assert store[f"sessions/{SID}/adjust_state.json"]["dismissed"] == ["topup"]
    resp = client.get(f"/session/{SID}/adjust")
    assert "已忽略".encode("utf-8") in resp.data


# ── 试算路由 JSON 契约:未登录/无效会话/超时一律 JSON,永不 HTML ─────────────
# 回归背景(2026-12-30):浏览器 fetch 拿到 302 登录页/网关 504 HTML 时
# resp.json() 报「is not valid JSON」,页面显示「试算请求失败:SyntaxError」。


def _anon_client():
    """不注入伪鉴权的裸客户端:走真实 _authenticate_request。"""
    web_app._clear_read_caches()
    web_app.app.config["TESTING"] = True
    return web_app.app.test_client()


def test_whatif_route_exists_and_unauthenticated_gets_json_401():
    """未携带登录 Cookie 的 XHR:路由必须存在,且返回 JSON 401 而非 302 HTML。"""
    anon = _anon_client()
    resp = anon.post(f"/session/{SID}/adjust/whatif", data={"scenario": "ratio95"})
    assert resp.status_code == 401  # 路由存在(非 404),且不是 302 跳登录页
    assert resp.content_type.startswith("application/json")
    assert resp.get_json()["code"] == "unauthorized"


def test_whatif_invalid_session_cookie_gets_json_401():
    """携带无效会话 Cookie:同样返回 JSON 401 而非 HTML 登录页。"""
    anon = _anon_client()
    anon.set_cookie(web_app.AUTH_COOKIE_NAME, "not-a-real-jwt")
    resp = anon.post(f"/session/{SID}/adjust/whatif", data={"scenario": "ratio95"})
    assert resp.status_code == 401
    assert resp.content_type.startswith("application/json")
    assert resp.get_json()["code"] == "unauthorized"


def test_whatif_overrun_returns_json_504(client, store, monkeypatch):
    """求解超过墙钟预算:返回 JSON 504,浏览器永远不会拿到网关 HTML 超时页。"""
    _install_session(store)

    def _slow_solve(*args, **kwargs):
        time.sleep(2)
        return {"status": "OPTIMAL", "num_assigned": 1,
                "num_unassigned": 0, "convenience_score": 0}

    monkeypatch.setattr(web_app, "_solve_docs_in_memory", _slow_solve)
    monkeypatch.setattr(web_app, "_WHATIF_WALL_BUDGET", 0.2)
    resp = client.post(f"/session/{SID}/adjust/whatif", data={"scenario": "ratio95"})
    assert resp.status_code == 504
    assert resp.content_type.startswith("application/json")
    assert resp.get_json()["code"] == "whatif_timeout"


# ── 阶段时限按阶段分配(2026-12-30):阶段1 给足保预计数,阶段2/3 压缩守墙钟 ────


def _record_configure(monkeypatch):
    """把 pipeline.solver._configure 换成记录器,返回各阶段实际收到的上限列表。"""
    from pipeline import solver as solver_mod

    seen = []
    orig = solver_mod._configure

    def _recorder(solver, limit):
        seen.append(limit)
        return orig(solver, limit)

    monkeypatch.setattr(solver_mod, "_configure", _recorder)
    return seen


def test_whatif_stage_limits_assigned_per_stage(client, store, monkeypatch):
    """whatif 路径:阶段1 收 stage1 上限,阶段2/3 收 stage23 压缩上限。"""
    _install_session(store)
    seen = _record_configure(monkeypatch)
    monkeypatch.setattr(web_app, "_WHATIF_STAGE1_LIMIT", 15.0)
    monkeypatch.setattr(web_app, "_WHATIF_STAGE23_LIMIT", 3.0)
    resp = client.post(f"/session/{SID}/adjust/whatif", data={"scenario": "ratio100"})
    assert resp.status_code == 200
    # 至少阶段1+阶段3 两次 _configure(有便利度项则阶段2 亦一次)。
    assert len(seen) >= 2
    assert seen[0] == 15.0
    assert all(limit == 3.0 for limit in seen[1:])


def test_whatif_stage_limit_defaults():
    """阶段时限默认 15s/3s:最坏 21s 求解,低于 25s 墙钟与网关 ~30s。"""
    assert web_app._WHATIF_STAGE1_LIMIT == 15.0
    assert web_app._WHATIF_STAGE23_LIMIT == 3.0
    assert (web_app._WHATIF_STAGE1_LIMIT + 2 * web_app._WHATIF_STAGE23_LIMIT
            < web_app._WHATIF_WALL_BUDGET)


def test_rerun_path_keeps_uniform_limit(monkeypatch):
    """fake 重跑路径(不传 stage23 形参):各阶段仍统一时限,不受分段影响。"""
    seen = _record_configure(monkeypatch)
    result = web_app._solve_docs_in_memory(
        _constraints_doc(), _legacy_resources_doc(), None, None, 30.0)
    assert result["status"] in ("OPTIMAL", "FEASIBLE")
    assert seen
    assert all(limit == 30.0 for limit in seen)


# ── 自定义补录试算卡:叠加语义(空白方案/多行/多舱位)与输入校验 ────────────────


def test_custom_topup_stacks_on_blank_and_existing():
    """补录 N = 计划追加机位现有值 +N(空白视为 0);多行多方案多舱位按顺序叠加。"""
    doc, changes = web_app._apply_custom_topup(_itinerary_doc(), [
        {"pair_id": "PAIR-EK", "cabin": "Y", "qty": 76},
        {"pair_id": "PAIR-EK", "cabin": "C", "qty": 10},
        {"pair_id": "PAIR-AF", "cabin": "C", "qty": 20},
    ])
    payload = doc["resources"]["flight_pair"]
    ek = next(p for p in payload if p["id"] == "PAIR-EK")["attrs"]
    assert ek["计划追加机位"] == {"F": None, "C": 10, "Y": 76}
    af = next(p for p in payload if p["id"] == "PAIR-AF")["attrs"]
    assert af["计划追加机位"] == {"F": None, "C": 30, "Y": None}
    assert any("PAIR-EK 计划追加机位 Y 舱:空白 → 76" in c for c in changes)
    assert any("PAIR-AF 计划追加机位 C 舱:10 → 30" in c for c in changes)


def test_custom_topup_same_pair_cabin_rows_accumulate():
    """同方案同舱两行按顺序叠加(第二行在第一行结果上继续 +N)。"""
    doc, changes = web_app._apply_custom_topup(_itinerary_doc(), [
        {"pair_id": "PAIR-EK", "cabin": "Y", "qty": 5},
        {"pair_id": "PAIR-EK", "cabin": "Y", "qty": 3},
    ])
    ek = next(p for p in doc["resources"]["flight_pair"]
              if p["id"] == "PAIR-EK")["attrs"]
    assert ek["计划追加机位"]["Y"] == 8
    assert any("空白 → 5" in c for c in changes)
    assert any("5 → 8" in c for c in changes)


def test_custom_topup_does_not_touch_original_doc():
    doc = _itinerary_doc()
    web_app._apply_custom_topup(doc, [{"pair_id": "PAIR-EK", "cabin": "Y", "qty": 76}])
    ek = next(p for p in doc["resources"]["flight_pair"]
              if p["id"] == "PAIR-EK")["attrs"]
    assert ek["计划追加机位"] == {"F": None, "C": None, "Y": None}


@pytest.mark.parametrize("raw,needle", [
    ("not-json", "合法 JSON"),
    ("{}", "格式不正确"),
    ("[]", "至少添加一行"),
    ('[{"pair_id": "", "cabin": "Y", "qty": ""}]', "至少添加一行"),
    ('[{"pair_id": "", "cabin": "Y", "qty": 5}]', "请选择方案"),
    ('[{"pair_id": "NOPE", "cabin": "Y", "qty": 5}]', "不存在"),
    ('[{"pair_id": "PAIR-EK", "cabin": "Q", "qty": 5}]', "舱位无效"),
    ('[{"pair_id": "PAIR-EK", "cabin": "Y", "qty": 0}]', "1-2000"),
    ('[{"pair_id": "PAIR-EK", "cabin": "Y", "qty": -1}]', "1-2000"),
    ('[{"pair_id": "PAIR-EK", "cabin": "Y", "qty": 2001}]', "1-2000"),
    ('[{"pair_id": "PAIR-EK", "cabin": "Y", "qty": 1.5}]', "1-2000"),
    ('[{"pair_id": "PAIR-EK", "cabin": "Y", "qty": true}]', "1-2000"),
    ('[{"pair_id": "PAIR-EK", "cabin": "Y", "qty": "abc"}]', "1-2000"),
    ('[{"pair_id": "PAIR-EK", "cabin": "Y"}]', "1-2000"),
])
def test_parse_custom_topups_rejects_bad_input(raw, needle):
    topups, error = web_app._parse_custom_topups(raw, _itinerary_doc())
    assert topups is None
    assert needle in error


def test_parse_custom_topups_accepts_string_qty_and_skips_blank_rows():
    topups, error = web_app._parse_custom_topups(
        '[{"pair_id": "", "cabin": "Y", "qty": ""},'
        ' {"pair_id": "PAIR-EK", "cabin": "y", "qty": "76"},'
        ' {"pair_id": "PAIR-AF", "cabin": "C", "qty": 20}]',
        _itinerary_doc(),
    )
    assert error is None
    assert topups == [
        {"pair_id": "PAIR-EK", "cabin": "Y", "qty": 76},
        {"pair_id": "PAIR-AF", "cabin": "C", "qty": 20},
    ]


# ── 自定义补录试算/应用端点:JSON 契约、落盘字段、快照留痕 ────────────────────


def _fake_estimate(*args, **kwargs):
    return {"status": "OPTIMAL", "num_assigned": 9,
            "num_unassigned": 0, "convenience_score": 0}


def test_topup_whatif_success_json_contract(client, store, monkeypatch):
    _install_session(store)
    monkeypatch.setattr(web_app, "_solve_docs_in_memory", _fake_estimate)
    resp = client.post(f"/session/{SID}/adjust/topup/whatif", data={
        "topups": json.dumps([{"pair_id": "PAIR-CA", "cabin": "Y", "qty": 76}]),
    })
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["scenario"] == "custom_topup"
    assert data["estimated"]["num_assigned"] == 9
    assert data["baseline_assigned"] == 4
    assert data["delta_assigned"] == 5
    assert data["topups"] == [{"pair_id": "PAIR-CA", "cabin": "Y", "qty": 76}]
    assert any("PAIR-CA 计划追加机位 Y 舱" in c for c in data["changes"])


def test_topup_whatif_does_not_touch_session_data(client, store, monkeypatch):
    _install_session(store)
    monkeypatch.setattr(web_app, "_solve_docs_in_memory", _fake_estimate)
    before = store[f"sessions/{SID}/resources.json"]
    resp = client.post(f"/session/{SID}/adjust/topup/whatif", data={
        "topups": json.dumps([{"pair_id": "PAIR-CA", "cabin": "Y", "qty": 76}]),
    })
    assert resp.status_code == 200
    assert store[f"sessions/{SID}/resources.json"] is before


def test_topup_whatif_empty_rows_gets_friendly_json_error(client, store):
    _install_session(store)
    resp = client.post(f"/session/{SID}/adjust/topup/whatif", data={"topups": "[]"})
    assert resp.status_code == 400
    assert resp.content_type.startswith("application/json")
    assert "至少添加一行" in resp.get_json()["error"]


def test_topup_whatif_route_exists_and_unauthenticated_gets_json_401():
    anon = _anon_client()
    resp = anon.post(f"/session/{SID}/adjust/topup/whatif",
                     data={"topups": "[]"})
    assert resp.status_code == 401  # 路由存在(非 404),且不是 302 跳登录页
    assert resp.content_type.startswith("application/json")
    assert resp.get_json()["code"] == "unauthorized"


def test_topup_whatif_overrun_returns_json_504(client, store, monkeypatch):
    _install_session(store)

    def _slow_solve(*args, **kwargs):
        time.sleep(2)
        return _fake_estimate()

    monkeypatch.setattr(web_app, "_solve_docs_in_memory", _slow_solve)
    monkeypatch.setattr(web_app, "_WHATIF_WALL_BUDGET", 0.2)
    resp = client.post(f"/session/{SID}/adjust/topup/whatif", data={
        "topups": json.dumps([{"pair_id": "PAIR-CA", "cabin": "Y", "qty": 76}]),
    })
    assert resp.status_code == 504
    assert resp.content_type.startswith("application/json")
    assert resp.get_json()["code"] == "whatif_timeout"


def test_topup_apply_writes_extra_snapshot_and_reruns(client, store):
    _install_session(store)
    edited = _legacy_resources_doc()
    pair = next(p for p in edited["resources"]["flight_pair"] if p["id"] == "PAIR-CA")
    pair["attrs"]["计划追加机位"] = {"F": None, "C": 10, "Y": None}
    store[f"sessions/{SID}/resources.json"] = edited
    resp = client.post(f"/session/{SID}/adjust/topup/apply", data={
        "topups": json.dumps([
            {"pair_id": "PAIR-CA", "cabin": "C", "qty": 5},
            {"pair_id": "PAIR-CA", "cabin": "Y", "qty": 76},
        ]),
    })
    assert resp.status_code == 302
    written = store[f"sessions/{SID}/resources.json"]
    written_pair = next(
        p for p in written["resources"]["flight_pair"] if p["id"] == "PAIR-CA"
    )
    # 与机位表格编辑器同一字段同一语义:C 10+5=15,Y 空白+76=76。
    assert written_pair["attrs"]["计划追加机位"] == {"F": None, "C": 15, "Y": 76}
    index = store[f"sessions/{SID}/adjust_history/index.json"]
    kinds = [v["kind"] for v in index["versions"]]
    assert kinds == ["baseline", "custom_topup"]
    assert any("10 → 15" in c for c in index["versions"][1]["changes"])
    assert any("空白 → 76" in c for c in index["versions"][1]["changes"])
    # fake-token 重跑落盘,任务直接到 done(跳过逐步确认页)。
    assert store[f"sessions/{SID}/solve_result.json"]["num_assigned"] >= 0
    assert f"sessions/{SID}/review_decision.json" not in store
    assert store[f"sessions/{SID}/meta.json"]["step"] == "done"


def test_topup_apply_rejects_invalid_rows(client, store):
    _install_session(store)
    before = store[f"sessions/{SID}/resources.json"]
    resp = client.post(f"/session/{SID}/adjust/topup/apply", data={
        "topups": json.dumps([{"pair_id": "PAIR-CA", "cabin": "Y", "qty": 0}]),
    })
    assert resp.status_code == 302
    assert store[f"sessions/{SID}/resources.json"] is before
    assert f"sessions/{SID}/adjust_history/index.json" not in store


def test_adjust_page_renders_custom_topup_card(client, store):
    _install_session(store)
    resp = client.get(f"/session/{SID}/adjust")
    assert resp.status_code == 200
    assert "自定义补录试算".encode("utf-8") in resp.data
    assert "adjust/topup/whatif".encode("utf-8") in resp.data
    assert "addTopupRow".encode("utf-8") in resp.data
