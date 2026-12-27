# -*- coding: utf-8 -*-
"""阶段 1b 规则平台页面的冒烟测试:四个新路由 GET 200 + 关键 POST。

覆盖:常驻规则(列表/编辑/删除/导入/导出)、模板管理页下线、档案管理
(新增/重命名/删除/快照保存)、新增规则向导(预览/提交)、审核中心单审
(待审核/试算/通过即生效/退回)、任务审核页冻结层合并与冲突裁决、
未适配规则标注与人工跟进清单、工作台档案选择器与上传 meta.profile、
任务流程入口 /task、侧边导航(管理员项/角标)、CSV 下载 BOM 透传、
模板内嵌 JS 的 node --check 校验。

运行方式(仓库根目录): .venv\\Scripts\\python.exe -m pytest tests/test_web_rule_pages.py
"""

from __future__ import annotations

import datetime
import io
import json
import os
import re
import subprocess
import sys

import pytest

# tests/test_mcp_tools.py 在导入时用内存 stub 替换 sys.modules 里的 boto3/botocore
# (setdefault 语义,全 pytest 进程生效);本模块需要真实 boto3 来导入 web.app,
# 因此导入前把 stub 换出——stub 只有 client 没有 resource,据此识别。
_boto3 = sys.modules.get("boto3")
if _boto3 is not None and not hasattr(_boto3, "resource"):
    for _name in ("boto3", "botocore", "botocore.config", "botocore.exceptions"):
        sys.modules.pop(_name, None)

# web.app 导入期要求部署配置存在(环境变量优先, boto3 客户端惰性无网络)。
os.environ.setdefault("AWS_REGION", "cn-north-1")
os.environ.setdefault("BUCKET", "test-bucket")
os.environ.setdefault("STATE_MACHINE_ARN", "arn:aws:states:cn-north-1:123:stateMachine:test")
os.environ.setdefault("DEFAULT_ADMIN_EMAIL", "admin@example.com")

import web.app as web_app  # noqa: E402  (环境变量须先就位)
import rule_platform  # noqa: E402  (与 web.app 内部导入的是同一模块实例)


def _fake_auth():
    """绕过 Cognito:注入一个 active 管理员身份。"""
    web_app.g.current_user = {
        "sub": "tester", "email": "tester@example.com",
        "role": "admin", "status": "active",
    }
    return None


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RULE_STORE_DIR", str(tmp_path))
    rule_platform.reset_rule_store_cache()
    web_app._clear_read_caches()
    monkeypatch.setattr(web_app, "_authenticate_request", _fake_auth)
    web_app.app.config["TESTING"] = True
    yield web_app.app.test_client()
    rule_platform.reset_rule_store_cache()
    web_app._clear_read_caches()


@pytest.fixture()
def store(client):
    return rule_platform.get_rule_store()


def _make_rule(store, *, status="pending", kind="hard", max_ratio=0.85):
    return store.create_rule(
        {
            "template_id": "threshold",
            "template_version": 1,
            "slot_values": {"max_ratio": max_ratio, "by_cabin": True, "target": "flight"},
            "kind": kind,
            "weight": 0 if kind == "hard" else 80,
            "label": "测试阈值规则",
            "desc": f"每个航班各舱位分配不超过机位的 {max_ratio:.0%}",
            "population": "全员",
            "source": "页面新建",
            "status": status,
        },
        created_by="tester@example.com",
    )


# ─── GET 200 冒烟 ────────────────────────────────────────────────────────────

def test_rules_page_empty(client):
    resp = client.get("/rules")
    assert resp.status_code == 200
    assert "暂无规则".encode() in resp.data
    # 方案 B 命名:页面更名为「常驻规则」
    assert "常驻规则".encode() in resp.data
    # 导入/导出入口
    assert "导出".encode() in resp.data
    assert "导入".encode() in resp.data


def test_templates_page_removed(client):
    # 模板管理页已下线(模板引擎保留,向导仍用):路由不存在
    resp = client.get("/templates")
    assert resp.status_code == 404


def test_modal_submit_buttons_submit_before_close(client, store):
    """防回归:弹窗提交按钮必须先 submit 后关窗。

    closeModal() 会销毁 modal 内输入框(form 属性关联随之失效),
    先 closeModal 再 submit 会把空表单交给服务端(「档案名称不能为空」事故)。
    """
    _make_rule(store)
    for page in ("/profiles", "/rules"):
        resp = client.get(page)
        assert resp.status_code == 200
        assert b"closeModal();document.getElementById" not in resp.data


def test_profiles_page_empty(client):
    resp = client.get("/profiles")
    assert resp.status_code == 200
    assert "暂无档案".encode() in resp.data


def test_wizard_page_lists_templates(client):
    resp = client.get("/rules/wizard")
    assert resp.status_code == 200
    assert "threshold".encode() in resp.data
    assert "第一步".encode() in resp.data


def test_review_center_empty(client):
    resp = client.get("/review")
    assert resp.status_code == 200
    assert "暂无待审核规则".encode() in resp.data


# ─── 规则管理:新增(向导)→ 编辑 → 删除 ───────────────────────────────────────

def test_wizard_preview_and_submit(client, store):
    resp = client.post(
        "/rules/wizard/preview",
        json={"template_id": "threshold", "slot_values": {"max_ratio": 0.85}},
    )
    assert resp.status_code == 200
    assert resp.get_json()["sentence"] == "每个航班各舱位分配不超过机位的 85%"

    # 槽位非法(未知槽位键)→ 400
    resp = client.post(
        "/rules/wizard/preview",
        json={"template_id": "threshold", "slot_values": {"max_ratio": 0.85, "nope": 1}},
    )
    assert resp.status_code == 400

    resp = client.post(
        "/rules/wizard/submit",
        data={
            "template_id": "threshold",
            "slot_values": json.dumps({"max_ratio": 0.85}),
            "kind": "soft",
            "weight": "60",
            "population": "国内航班乘客",
        },
    )
    assert resp.status_code == 302
    assert "/review" in resp.headers["Location"]
    rules = store.list_rules(status="pending")
    assert len(rules) == 1
    record = rules[0]
    assert record["status"] == "pending"
    assert record["source"] == "页面新建"
    assert record["kind"] == "soft"
    assert record["weight"] == 60
    assert record["desc"] == "每个航班各舱位分配不超过机位的 85%"
    assert record["template_version"] == 1

    # 列表页可见 + 统计
    resp = client.get("/rules")
    assert resp.status_code == 200
    assert "每个航班各舱位分配不超过机位的 85%".encode() in resp.data
    assert "待审核".encode() in resp.data


def test_rule_edit_and_history(client, store):
    record = _make_rule(store, kind="soft")
    rid = record["rule_id"]
    resp = client.post(
        f"/rules/{rid}/edit",
        data={"desc": "新描述", "weight": "120", "population": "职级 M5+ 乘客"},
    )
    assert resp.status_code == 302
    updated = store.get_rule(rid)
    assert updated["desc"] == "新描述"
    assert updated["weight"] == 120
    assert updated["population"] == "职级 M5+ 乘客"
    assert any("编辑规则" in h["change"] for h in updated["history"])


def test_rule_delete_syncs_profiles(client, store):
    record = _make_rule(store, status="active")
    rid = record["rule_id"]
    store.create_profile("标准档")
    store.set_profile_override("标准档", rid, {"enabled": False, "weight": 30})
    resp = client.post(f"/rules/{rid}/delete")
    assert resp.status_code == 302
    with pytest.raises(KeyError):
        store.get_rule(rid)
    assert rid not in store.get_profile("标准档")["overrides"]


# ─── 档案管理 ────────────────────────────────────────────────────────────────

def test_profile_lifecycle_and_snapshot(client, store):
    record = _make_rule(store, status="active", kind="soft")
    rid = record["rule_id"]

    # 新增
    resp = client.post("/profiles/create", data={"name": "春运保障档"})
    assert resp.status_code == 302
    assert store.get_profile("春运保障档")["overrides"] == {}

    # 快照页:全量已生效规则都在(缺省启用 + 跟随规则库)
    resp = client.get("/profiles?name=春运保障档")
    assert resp.status_code == 200
    assert "每个航班各舱位分配不超过机位的 85%".encode() in resp.data

    # 保存快照:停用 + 改权重
    resp = client.post(
        "/profiles/春运保障档/overrides",
        data={f"weight_{rid}": "99"},  # enabled 未勾选 → 停用
    )
    assert resp.status_code == 302
    override = store.get_profile("春运保障档")["overrides"][rid]
    assert override == {"enabled": False, "weight": 99}

    # 重命名(快照保留)
    resp = client.post("/profiles/春运保障档/rename", data={"name": "春运档"})
    assert resp.status_code == 302
    assert store.get_profile("春运档")["overrides"][rid] == {"enabled": False, "weight": 99}
    with pytest.raises(KeyError):
        store.get_profile("春运保障档")

    # 删除(至少保留一个档案 → 拒绝)
    resp = client.post("/profiles/春运档/delete", follow_redirects=True)
    assert "至少保留一个档案".encode() in resp.data
    store.create_profile("淡季宽松档")
    resp = client.post("/profiles/春运档/delete")
    assert resp.status_code == 302
    with pytest.raises(KeyError):
        store.get_profile("春运档")


def test_profile_override_weight_ignored_for_hard(client, store):
    record = _make_rule(store, status="active", kind="hard")
    rid = record["rule_id"]
    store.create_profile("标准档")
    client.post(
        "/profiles/标准档/overrides",
        data={f"enabled_{rid}": "1", f"weight_{rid}": "500"},
    )
    # 硬约束权重禁用:服务端忽略硬约束的权重输入,保持跟随规则库
    assert store.get_profile("标准档")["overrides"][rid] == {"enabled": True, "weight": None}


# ─── 审核中心:试算 / 一审 → 复核 → 生效 / 退回 ───────────────────────────────

def test_review_flow_single_approve(client, store):
    """单审:通过即生效;无待双人复核队列;生效后进入档案快照。"""
    record = _make_rule(store)
    rid = record["rule_id"]

    resp = client.get("/review")
    assert resp.status_code == 200
    assert record["desc"].encode() in resp.data

    # 单审通过:直接生效,审核队列清空
    resp = client.post(f"/review/{rid}/approve")
    assert resp.status_code == 302
    after = store.get_rule(rid)
    assert after["status"] == "active"
    resp = client.get("/review")
    assert "待双人复核".encode() not in resp.data
    assert "暂无待审核规则".encode() in resp.data

    # 生效后进入档案全量快照(缺省启用)
    store.create_profile("标准档")
    resp = client.get("/profiles?name=标准档")
    assert record["desc"].encode() in resp.data


def test_review_reject_removes_pending(client, store):
    record = _make_rule(store)
    rid = record["rule_id"]
    resp = client.post(f"/review/{rid}/reject")
    assert resp.status_code == 302
    with pytest.raises(KeyError):
        store.get_rule(rid)


def test_review_trial_runs_solver(client, store):
    # 软约束时间窗候选规则:真实求解器小样本应可行
    record = store.create_rule(
        {
            "template_id": "time_window",
            "template_version": 1,
            "slot_values": {
                "direction": "去程", "field": "抵达",
                "window_start": "06:00", "window_end": "23:00", "weight": 80,
            },
            "kind": "soft",
            "weight": 80,
            "label": "测试时间窗",
            "desc": "去程尽量在 06:00–23:00 抵达",
            "population": "全员",
            "source": "页面新建",
            "status": "pending",
        },
        created_by="tester@example.com",
    )
    resp = client.post(f"/review/{record['rule_id']}/trial")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["feasible"] is True
    assert data["sample"] == 4
    assert data["assigned"] == 4
    assert data["status"] in ("OPTIMAL", "FEASIBLE")


# ─── 规则库导入 / 导出 ───────────────────────────────────────────────────────

def _export_payload(client):
    resp = client.get("/rules/export")
    assert resp.status_code == 200
    assert "application/json" in resp.headers["Content-Type"]
    return json.loads(resp.data.decode("utf-8"))


def test_rules_export_and_import_roundtrip(client, store):
    _make_rule(store, status="active", kind="soft", max_ratio=0.8)
    payload = _export_payload(client)
    assert payload["version"] == 1
    assert len(payload["rules"]) == 1
    assert payload["rules"][0]["slot_values"]["max_ratio"] == pytest.approx(0.8)

    # 导入同一份(状态强制 pending,重新分配 id)
    resp = client.post(
        "/rules/import",
        data={"file": (io.BytesIO(json.dumps(payload).encode("utf-8")), "rules.json")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    assert "/review" in resp.headers["Location"]
    pending = store.list_rules(status="pending")
    assert len(pending) == 1
    assert pending[0]["template_id"] == "threshold"
    assert pending[0]["slot_values"]["max_ratio"] == pytest.approx(0.8)
    assert pending[0]["rule_id"] != payload["rules"][0].get("rule_id")


def test_rules_import_all_or_nothing(client, store):
    bad_payload = {
        "version": 1,
        "rules": [
            {"template_id": "threshold", "template_version": 1,
             "slot_values": {"max_ratio": 0.85}, "kind": "hard", "label": "合法"},
            {"template_id": "no-such-template", "template_version": 1,
             "slot_values": {}, "kind": "hard", "label": "模板不存在"},
        ],
    }
    resp = client.post(
        "/rules/import",
        data={"file": (io.BytesIO(json.dumps(bad_payload).encode("utf-8")), "rules.json")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "导入失败，未写入任何规则".encode() in resp.data
    # 全有或全无:合法那条也不能写入
    assert store.list_rules() == []


# ─── 未适配规则标注与人工跟进清单 ─────────────────────────────────────────────

def _fake_session_unfit(monkeypatch):
    objects = {
        f"sessions/{SID}/meta.json": {
            "session_id": SID, "step": "reviewing_constraints", "owner_sub": "tester",
        },
        f"sessions/{SID}/review_constraints.json": {"task_token": "fake-token"},
        f"sessions/{SID}/constraints_validated.json": {
            "version": 1,
            "constraints": [
                {
                    "id": "rule-1", "type": "prefer_match", "kind": "soft", "weight": 50,
                    "params": {
                        "prefer": "同属地城市尽量同航班", "weight": 50,
                        "confidence": "low",
                        "validation_note": "原文「尽量照顾年长旅客」无年龄字段,按同属地近似映射",
                    },
                    "description": "尽量照顾年长旅客",
                    "source": "规则表提取",
                }
            ],
            "validation": {},
        },
    }
    written = {}
    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    monkeypatch.setattr(
        web_app, "_put_s3_json", lambda key, data: written.__setitem__(key, data)
    )

    class _S3Stub:
        def delete_object(self, **kwargs):
            return None

    monkeypatch.setattr(web_app, "s3", _S3Stub())
    return objects, written


def test_review_constraints_marks_unfit_rules(client, store, monkeypatch):
    _fake_session_unfit(monkeypatch)
    resp = client.get(f"/session/{SID}/review/constraints")
    assert resp.status_code == 200
    # 行级「未适配」chip(带存疑原因) + 顶部横幅
    assert "未适配".encode() in resp.data
    assert "未能完全自动适配".encode() in resp.data
    assert "尽量照顾年长旅客".encode() in resp.data


def test_manual_followups_written_and_shown_on_result(client, store, monkeypatch):
    objects, written = _fake_session_unfit(monkeypatch)
    # 提交审核:停用该未适配规则 → 未参与求解,进人工跟进清单
    form = {
        "constraint_count": "1",
        "id_0": "rule-1", "type_0": "prefer_match",
        "description_0": "尽量照顾年长旅客",
        "kind_0": "soft", "weight_0": "50", "source_0": "规则表提取",
        "deleted_0": "0",  # enabled_0 不提交 = 停用
    }
    resp = client.post(f"/session/{SID}/review/constraints", data=form)
    assert resp.status_code == 302
    followups = written[f"sessions/{SID}/manual_followups.json"]["rules"]
    assert len(followups) == 1
    assert followups[0]["disposition"] == "未参与求解"
    assert "年长旅客" in followups[0]["description"]

    # 结果页展示「需人工处理的规则」卡片
    objects[f"sessions/{SID}/solve_result.json"] = {
        "status": "OPTIMAL", "num_assigned": 4,
        "convenience_score": 0, "cost_score": 0,
    }
    objects[f"sessions/{SID}/manual_followups.json"] = {"version": 1, "rules": followups}
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    assert "需人工处理的规则".encode() in resp.data
    assert "未参与求解".encode() in resp.data
    assert "尽量照顾年长旅客".encode() in resp.data


# ─── 工作台 / 任务流程入口 / 侧边导航(原型对齐) ───────────────────────────────

class _S3ListStub:
    """工作台列表用:无会话、可上传。"""

    def list_objects_v2(self, **kwargs):
        return {}

    def upload_fileobj(self, *args, **kwargs):
        return None


def test_index_profile_selector_and_sidebar(client, store, monkeypatch):
    monkeypatch.setattr(web_app, "s3", _S3ListStub())
    store.create_profile("标准档")
    _make_rule(store)  # 待审核 → 审核中心角标
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.data
    # 档案选择器(原型工作台「规则配置档案」)
    assert "规则配置档案".encode() in html
    assert "标准档".encode() in html
    assert 'name="profile"'.encode() in html
    # 侧边导航:任务流程入口 + 用户管理(管理员)+ 审核中心角标
    assert "任务流程".encode() in html
    assert "用户管理".encode() in html
    assert "nav-badge".encode() in html
    # 档案管理入口保留(选择器留默认空);模板管理页已下线,导航无此项
    assert "档案管理".encode() in html
    assert 'href="/templates"'.encode() not in html
    # 删除任务走居中模态框,不再是原生 confirm
    assert b"return confirm(" not in html


def test_sidebar_hides_admin_entry_for_normal_user(client, monkeypatch):
    def _fake_user():
        web_app.g.current_user = {
            "sub": "u2", "email": "user@example.com", "role": "user", "status": "active",
        }
        return None

    monkeypatch.setattr(web_app, "_authenticate_request", _fake_user)
    monkeypatch.setattr(web_app, "s3", _S3ListStub())
    resp = client.get("/")
    assert resp.status_code == 200
    assert "用户管理".encode() not in resp.data


def _stub_upload_aws(monkeypatch):
    """upload 路由依赖:S3 上传/写 JSON、Step Functions 启动。"""

    class _SfnStub:
        calls = []

        def start_execution(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "executionArn": "arn:aws:states:cn-north-1:123:execution:cyts-test",
                "startDate": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
            }

    written = {}
    sfn = _SfnStub()
    monkeypatch.setattr(web_app, "s3", _S3ListStub())
    monkeypatch.setattr(web_app, "sfn", sfn)
    monkeypatch.setattr(
        web_app, "_put_s3_json", lambda key, data: written.__setitem__(key, data)
    )
    return written, sfn


def _upload_form(profile=""):
    return {
        "rules": (io.BytesIO(b"rules"), "rules.xlsx"),
        "hb": (io.BytesIO(b"hb"), "hb.xlsx"),
        "profile": profile,
    }


def test_upload_with_profile_records_meta(client, store, monkeypatch):
    store.create_profile("标准档")
    written, sfn = _stub_upload_aws(monkeypatch)
    resp = client.post("/upload", data=_upload_form("标准档"),
                       content_type="multipart/form-data")
    assert resp.status_code == 302
    assert len(sfn.calls) == 1
    meta = next(v for k, v in written.items() if k.endswith("meta.json"))
    assert meta["profile"] == "标准档"
    assert meta["step"] == "extracting"


def test_upload_without_profile_omits_meta_key(client, store, monkeypatch):
    written, sfn = _stub_upload_aws(monkeypatch)
    resp = client.post("/upload", data=_upload_form(""),
                       content_type="multipart/form-data")
    assert resp.status_code == 302
    assert len(sfn.calls) == 1
    meta = next(v for k, v in written.items() if k.endswith("meta.json"))
    assert "profile" not in meta


def test_upload_unknown_profile_rejected(client, store, monkeypatch):
    written, sfn = _stub_upload_aws(monkeypatch)
    resp = client.post("/upload", data=_upload_form("不存在档"),
                       content_type="multipart/form-data")
    # 档案不存在:回工作台,不启动状态机
    assert resp.status_code == 302
    assert "/session/" not in resp.headers["Location"]
    assert sfn.calls == []
    assert not written


def test_task_entry_redirects_to_latest_unfinished(client, monkeypatch):
    monkeypatch.setattr(web_app, "_list_sessions", lambda user=None: [
        {"session_id": "s-new", "step": "reviewing_constraints"},
        {"session_id": "s-old", "step": "finished"},
    ])
    resp = client.get("/task")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/session/s-new")


def test_list_sessions_parallel_and_cached(client, monkeypatch):
    """工作台列表:并行加载 + 30s 读缓存,第二次调用不产生新的 AWS 读。"""
    calls = {"meta": 0, "exec": 0}
    metas = {
        f"sessions/s{i}/meta.json": {
            "session_id": f"s{i}", "owner_sub": "tester",
            "step": "finished", "created_at": f"2026-01-0{i}T00:00:00+00:00",
            "execution_arn": f"arn:aws:states:cn-north-1:123:execution:cyts-s{i}",
        }
        for i in range(1, 6)
    }

    def _fake_load(key):
        calls["meta"] += 1
        return metas.get(key)

    def _fake_exec(arn):
        calls["exec"] += 1
        return "SUCCEEDED"

    class _S3ListOnly:
        def list_objects_v2(self, **kwargs):
            return {"CommonPrefixes": [{"Prefix": f"sessions/s{i}/"} for i in range(1, 6)]}

    monkeypatch.setattr(web_app, "s3", _S3ListOnly())
    monkeypatch.setattr(web_app, "_load_s3_json", _fake_load)
    monkeypatch.setattr(web_app, "_get_execution_status", _fake_exec)

    sessions = web_app._list_sessions({"sub": "tester", "role": "user"})
    assert len(sessions) == 5
    assert all(s["step"] == "finished" for s in sessions)
    assert calls["meta"] == 5 and calls["exec"] == 5

    # 第二次:30s 读缓存命中,零新增调用
    web_app._list_sessions({"sub": "tester", "role": "user"})
    assert calls["meta"] == 5 and calls["exec"] == 5


def test_list_sessions_survives_malformed_result_artifact(monkeypatch):
    """单个任务结果 JSON 损坏时，工作台仍应列出其他任务。"""
    good_meta = {
        "session_id": "s-good", "owner_sub": "tester",
        "step": "finished", "created_at": "2026-01-02T00:00:00+00:00",
    }
    bad_meta = {
        "session_id": "s-bad", "owner_sub": "tester",
        "step": "solving", "created_at": "2026-01-01T00:00:00+00:00",
        "execution_arn": "arn:aws:states:cn-north-1:123:execution:s-bad",
    }

    def _fake_load(key):
        if key == "sessions/s-good/meta.json":
            return dict(good_meta)
        if key == "sessions/s-bad/meta.json":
            return dict(bad_meta)
        if key == "sessions/s-bad/solve_result.json":
            raise json.JSONDecodeError("Expecting ',' delimiter", "doc", 158)
        return None

    class _S3ListOnly:
        def list_objects_v2(self, **kwargs):
            return {"CommonPrefixes": [
                {"Prefix": "sessions/s-good/"},
                {"Prefix": "sessions/s-bad/"},
            ]}

    monkeypatch.setattr(web_app, "s3", _S3ListOnly())
    monkeypatch.setattr(web_app, "_load_s3_json_cached", _fake_load)
    monkeypatch.setattr(web_app, "_exec_status_cached", lambda arn: "SUCCEEDED")

    sessions = web_app._list_sessions({"sub": "tester", "role": "user"})
    assert [item["session_id"] for item in sessions] == ["s-good", "s-bad"]
    assert sessions[0]["step"] == "finished"
    assert sessions[1]["step"] == "failed"
    assert sessions[1]["artifact_error"] == "结果产物无法解析"


def test_task_entry_falls_back_when_none_unfinished(client, monkeypatch):
    monkeypatch.setattr(web_app, "_list_sessions", lambda user=None: [
        {"session_id": "s1", "step": "finished"},
        {"session_id": "s2", "step": "failed"},
    ])
    resp = client.get("/task")
    assert resp.status_code == 302
    assert "/session/" not in resp.headers["Location"]


def test_download_streams_csv_bytes_with_bom(client, monkeypatch):
    """CSV 下载必须二进制透传(BOM 不丢):Excel 打开中文不乱码的前提。"""
    payload = b"\xef\xbb\xbf" + "人员ID,舱位\nP001,Y\n".encode("utf-8")

    class _S3DLStub:
        def get_object(self, **kwargs):
            return {"Body": io.BytesIO(payload)}

    monkeypatch.setattr(web_app, "s3", _S3DLStub())
    monkeypatch.setattr(web_app, "_load_s3_json",
                        lambda key: {"session_id": SID, "owner_sub": "someone"})
    resp = client.get(f"/session/{SID}/download/solution.csv")
    assert resp.status_code == 200
    assert resp.data == payload
    assert resp.data.startswith(b"\xef\xbb\xbf")
    assert resp.headers["Content-Type"].startswith("application/octet-stream")


# ─── 任务审核页:冻结层合并 + 冲突裁决 ─────────────────────────────────────────

def _stub_sfn_noop(monkeypatch):
    class _SfnStub:
        def describe_execution(self, **kwargs):
            return {"status": "RUNNING"}
    monkeypatch.setattr(web_app, "sfn", _SfnStub())


def test_session_page_shows_profile_in_task_card(client, store, monkeypatch):
    _, _ = _fake_session_s3(monkeypatch, store)  # meta 含 profile=标准档
    _stub_sfn_noop(monkeypatch)
    resp = client.get(f"/session/{SID}")
    assert resp.status_code == 200
    assert "规则配置档案".encode() in resp.data
    assert "标准档".encode() in resp.data
    assert "创建时冻结".encode() in resp.data


def test_review_constraints_coverage_bar(client, store, monkeypatch):
    _fake_session_s3(monkeypatch, store)
    resp = client.get(f"/session/{SID}/review/constraints")
    assert resp.status_code == 200
    # 覆盖条:16 类标准约束的 ✓/○ 标记(含冻结层 + 提取层的 capacity_ratio)
    assert "标准约束类型覆盖".encode() in resp.data
    assert "chip-cov-ok".encode() in resp.data
    assert "chip-cov-miss".encode() in resp.data
    # 行级操作按钮(原型:通过/编辑/退回/删除)
    for label in (">通过<", ">编辑<", ">退回<", ">删除<"):
        assert label.encode() in resp.data


def test_result_page_renders_assignments_table(client, monkeypatch):
    csv_text = (
        "人员ID,口岸,舱位,去程航班,去程票价,去程税费,回程航班,回程票价,回程税费\n"
        "P001,深圳(PEK),Y,CA1234,1200,90,CA4321,1200,90\n"
    )
    objects = {
        f"sessions/{SID}/solve_result.json": {
            "status": "OPTIMAL", "num_assigned": 1,
            "convenience_score": 0, "cost_score": 2580,
        },
        f"sessions/{SID}/review_decision.json": {"task_token": "fake-token"},
    }
    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))

    class _S3ResultStub:
        def get_object(self, **kwargs):
            return {"Body": io.BytesIO(csv_text.encode("utf-8"))}

    monkeypatch.setattr(web_app, "s3", _S3ResultStub())
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    # 明细表格行(原型结果页)
    assert "CA1234".encode() in resp.data
    assert "CA4321".encode() in resp.data
    assert "2,580".encode() in resp.data  # 费用=票价+税费×往返
    assert "已安排人数".encode() in resp.data
    # 完成任务走居中模态框,不再用原生 confirm
    assert "完成任务".encode() in resp.data
    assert b"return confirm(" not in resp.data
    assert "返回工作台".encode() in resp.data
    # 无 people_llm 数据时不显示总人数卡
    assert "总人数（数据源）".encode() not in resp.data


def test_result_page_paginates_assignments(client, monkeypatch):
    """结果明细分页:每页 50 条,页码越界收敛到最后一页。"""
    header = "人员ID,口岸,舱位,去程航班,去程票价,去程税费,回程航班,回程票价,回程税费\n"
    body = "".join(
        f"P{i:03d},北京,Y,CA1000,1200,90,CA2000,1200,90\n" for i in range(1, 121)
    )
    objects = {
        f"sessions/{SID}/solve_result.json": {
            "status": "OPTIMAL", "num_assigned": 120,
            "convenience_score": 0, "cost_score": 0,
        },
        f"sessions/{SID}/review_decision.json": {"task_token": "fake-token"},
    }
    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))

    class _S3ResultStub:
        def get_object(self, **kwargs):
            return {"Body": io.BytesIO((header + body).encode("utf-8"))}

    monkeypatch.setattr(web_app, "s3", _S3ResultStub())

    # 第 1 页:P001-P050
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    assert "P001".encode() in resp.data
    assert "P050".encode() in resp.data
    assert "P051".encode() not in resp.data
    assert "第 1 / 3 页".encode() in resp.data
    assert "仅展示前".encode() not in resp.data

    # 第 2 页:P051-P100
    resp = client.get(f"/session/{SID}/result?page=2")
    assert resp.status_code == 200
    assert "P051".encode() in resp.data
    assert "P100".encode() in resp.data
    assert "P001".encode() not in resp.data
    assert "P101".encode() not in resp.data
    assert "第 2 / 3 页".encode() in resp.data

    # 第 3 页:P101-P120
    resp = client.get(f"/session/{SID}/result?page=3")
    assert resp.status_code == 200
    assert "P101".encode() in resp.data
    assert "P120".encode() in resp.data
    assert "P100".encode() not in resp.data
    assert "第 3 / 3 页".encode() in resp.data

    # 页码越界重定向到最后一页
    resp = client.get(f"/session/{SID}/result?page=9")
    assert resp.status_code == 302
    assert "page=3" in resp.headers["Location"]

SID = "testsid01"


def _fake_session_s3(monkeypatch, store):
    """冻结层:标准档 + capacity_ratio 0.8;提取层:capacity_ratio 0.75(同语义冲突)。"""
    record = _make_rule(store, status="active", max_ratio=0.8)
    store.create_profile("标准档")
    objects = {
        f"sessions/{SID}/meta.json": {
            "session_id": SID, "step": "reviewing_constraints",
            "profile": "标准档", "owner_sub": "tester",
        },
        f"sessions/{SID}/review_constraints.json": {"task_token": "fake-token"},
        f"sessions/{SID}/constraints_validated.json": {
            "version": 1,
            "constraints": [
                {
                    "id": "rule-1", "type": "capacity_ratio", "kind": "hard",
                    "weight": 100,
                    "params": {"max_ratio": 0.75, "by_cabin": True, "target": "flight"},
                    "description": "各舱分配不得超过机位的 75%",
                    "source": "规则表提取",
                }
            ],
            "validation": {},
        },
    }
    written = {}
    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    monkeypatch.setattr(
        web_app, "_put_s3_json", lambda key, data: written.__setitem__(key, data)
    )

    class _S3Stub:
        def delete_object(self, **kwargs):
            return None

    monkeypatch.setattr(web_app, "s3", _S3Stub())
    return record, written


def _row_form(i, entry, enabled="1"):
    return {
        f"id_{i}": entry["id"],
        f"type_{i}": entry["type"],
        f"description_{i}": entry["description"],
        f"kind_{i}": entry["kind"],
        f"weight_{i}": str(entry["weight"]),
        f"source_{i}": entry["source"],
        f"deleted_{i}": "0",
        f"enabled_{i}": enabled,
    }


def test_review_constraints_merges_frozen_and_conflicts(client, store, monkeypatch):
    record, _ = _fake_session_s3(monkeypatch, store)
    resp = client.get(f"/session/{SID}/review/constraints")
    assert resp.status_code == 200
    # 冻结层(档案 0.8)与提取层(规则表 0.75)合并展示,来源标签区分
    assert "每个航班各舱位分配不超过机位的 80%".encode() in resp.data
    assert "各舱分配不得超过机位的 75%".encode() in resp.data
    assert "页面新建".encode() in resp.data
    assert "规则表提取".encode() in resp.data
    # 冲突裁决横幅:同语义参数不同 → 二选一
    assert "冲突裁决(1 对)".encode() in resp.data
    assert "采用档案版本".encode() in resp.data
    assert "采用规则表版本".encode() in resp.data
    assert record["rule_id"].encode() in resp.data


def test_review_constraints_adjudicate_frozen(client, store, monkeypatch):
    record, written = _fake_session_s3(monkeypatch, store)
    frozen_entry = {
        "id": record["rule_id"], "type": "capacity_ratio",
        "description": record["desc"], "kind": "hard", "weight": 0,
        "source": "页面新建",
    }
    extracted_entry = {
        "id": "rule-1", "type": "capacity_ratio",
        "description": "各舱分配不得超过机位的 75%", "kind": "hard", "weight": 100,
        "source": "规则表提取",
    }
    form = {"constraint_count": "2", "conflict_0": "frozen"}
    form.update(_row_form(0, extracted_entry))
    form.update(_row_form(1, frozen_entry))
    resp = client.post(f"/session/{SID}/review/constraints", data=form)
    assert resp.status_code == 302
    saved = written[f"sessions/{SID}/constraints.json"]["constraints"]
    # 采用档案版本 → 提取层(0.75)被删,只剩冻结层(0.8)
    assert len(saved) == 1
    assert saved[0]["id"] == record["rule_id"]
    assert saved[0]["params"]["max_ratio"] == pytest.approx(0.8)
    assert saved[0]["enabled"] is True


def test_review_constraints_adjudicate_extracted(client, store, monkeypatch):
    record, written = _fake_session_s3(monkeypatch, store)
    frozen_entry = {
        "id": record["rule_id"], "type": "capacity_ratio",
        "description": record["desc"], "kind": "hard", "weight": 0,
        "source": "页面新建",
    }
    extracted_entry = {
        "id": "rule-1", "type": "capacity_ratio",
        "description": "各舱分配不得超过机位的 75%", "kind": "hard", "weight": 100,
        "source": "规则表提取",
    }
    form = {"constraint_count": "2", "conflict_0": "extracted"}
    form.update(_row_form(0, extracted_entry))
    form.update(_row_form(1, frozen_entry))
    resp = client.post(f"/session/{SID}/review/constraints", data=form)
    assert resp.status_code == 302
    saved = written[f"sessions/{SID}/constraints.json"]["constraints"]
    # 采用规则表版本 → 冻结层(0.8)被删,只剩提取层(0.75)
    assert len(saved) == 1
    assert saved[0]["id"] == "rule-1"
    assert saved[0]["params"]["max_ratio"] == pytest.approx(0.75)


def test_review_constraints_no_profile_no_frozen(client, store, monkeypatch):
    objects = {
        f"sessions/{SID}/meta.json": {"session_id": SID, "step": "reviewing_constraints"},
        f"sessions/{SID}/review_constraints.json": {"task_token": "fake-token"},
        f"sessions/{SID}/constraints_validated.json": {
            "version": 1,
            "constraints": [
                {
                    "id": "rule-1", "type": "must_attend", "kind": "hard",
                    "weight": 100, "params": {},
                    "description": "仅出席且公司安排的人必须进入分配",
                    "source": "规则表提取",
                }
            ],
        },
    }
    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    resp = client.get(f"/session/{SID}/review/constraints")
    assert resp.status_code == 200
    assert "冲突裁决".encode() not in resp.data
    assert "冻结层不可用".encode() not in resp.data


# ─── 模板内嵌 JS:node --check ────────────────────────────────────────────────

NODE = rule_platform.node_executable()


@pytest.mark.skipif(NODE is None, reason="未找到 node 可执行文件")
def test_inline_js_passes_node_check(client, store, tmp_path):
    _make_rule(store)
    store.create_profile("标准档")
    pages = ["/rules", "/profiles", "/rules/wizard", "/review"]
    script_blocks = []
    for page in pages:
        resp = client.get(page)
        assert resp.status_code == 200
        html = resp.data.decode("utf-8")
        script_blocks += re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert script_blocks, "页面应包含内嵌 JS"
    for index, block in enumerate(script_blocks):
        js_file = tmp_path / f"inline_{index}.js"
        js_file.write_text(block, encoding="utf-8")
        result = subprocess.run(
            [NODE, "--check", str(js_file)], capture_output=True, text=True,
        )
        assert result.returncode == 0, f"第 {index} 段内嵌 JS 语法错误: {result.stderr}"
