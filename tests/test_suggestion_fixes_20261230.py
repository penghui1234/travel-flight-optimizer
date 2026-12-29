# -*- coding: utf-8 -*-
"""2026-12-30 代码审查建议项的定向测试。

对应审查报告「建议」1-10:
1. web/app.py open(config_path) 显式 encoding="utf-8";
2. app.run 的 debug/host 环境变量驱动(默认关调试、绑 127.0.0.1);
3. _api_cors 收敛为显式域名名单(默认 CloudFront 域名,环境变量覆盖);
4. decide() 页面路由 action 白名单,非法值 400;
5. review_constraints POST 非法 int 输入 400 + constraint_count 上限 clamp;
6. web/proxy.py 文档强调勿绑 0.0.0.0(源码注释断言);
7. deploy/config.json 真实配置不入库(读取方缺失时给清晰指引);
8. 阶段一 FEASIBLE(超时未证最优)结果标记 headcount_optimal=False;
9. _extract_assignments 舱位缺失显式异常,不再静默兜底 "Y";
10. 人员表隐藏行排除,口径与航班表一致。
"""

import io
import json
import os
import types

import pytest

# 注意:不要像 test_review_fixes_20261230 那样 pop botocore 再重导入——
# 重导入会生成新的 ClientError 类,web.app 的 except 捕不到它,全量运行时必挂。
os.environ.setdefault("AWS_REGION", "cn-north-1")
os.environ.setdefault("BUCKET", "test-bucket")
os.environ.setdefault("STATE_MACHINE_ARN", "arn:aws:states:cn-north-1:123:stateMachine:test")
os.environ.setdefault("DEFAULT_ADMIN_EMAIL", "admin@example.com")

from ortools.sat.python import cp_model  # noqa: E402

import web.app as web_app  # noqa: E402
from pipeline import solver as solver_module  # noqa: E402
from pipeline.person_extraction import extract_persons_from_sheet  # noqa: E402
from pipeline.solver import Solution, solve  # noqa: E402

from factories import (  # noqa: E402
    make_constraint,
    make_person,
    make_resources,
    make_two_leg_pair,
)

SOLVE_SEC = 15
SID = "suggestfix01"
CLOUDFRONT_ORIGIN = "https://d12hphhmjcrnp4.cloudfront.net"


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


class _FakeS3:
    """按 key printemps 的极简 S3:get_object 命中 valid,未命中 NoSuchKey;

    put/delete 记录到 puts/deletes 供断言。
    """

    def __init__(self, valid: dict):
        self.valid = valid
        self.puts = {}
        self.deletes = []

    def get_object(self, Bucket, Key, **kwargs):
        if Key in self.valid:
            payload = self.valid[Key]
            if isinstance(payload, (dict, list)):
                payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            return {"Body": io.BytesIO(payload)}
        # 必须用 web.app 自己 import 的那个 ClientError 类:全量运行时
        # test_solver_preflight_gate 会给 sys.modules 塞 botocore stub,
        # 本文件再 import 到的 ClientError 与 web.app except 的不是同一个类。
        raise web_app.ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.puts[Key] = Body

    def delete_object(self, Bucket, Key, **kwargs):
        self.deletes.append(Key)


def _saved_json(fake, key):
    body = fake.puts[key]
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    return json.loads(body)


# ── 建议-10:人员表隐藏行排除 ──────────────────────────────────────────────


def test_person_sheet_hidden_rows_excluded(tmp_path):
    """隐藏行整行不参与提取,口径与航班表一致。

    3 行数据,第 2 行(Excel 第 3 行)隐藏:只应提取 2 人,
    隐藏行的李四不出现。
    """
    import openpyxl

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "人员名单"
    sheet.append(["出席人姓名", "批次"])
    sheet.append(["张三", 1])
    sheet.append(["李四", 1])
    sheet.append(["王五", 2])
    sheet.row_dimensions[3].hidden = True
    path = tmp_path / "persons.xlsx"
    workbook.save(path)

    persons, conflicts = extract_persons_from_sheet(str(path), "人员名单")
    ids = [p["id"] for p in persons]
    assert ids == ["张三", "王五"]
    assert "李四" not in ids
    assert conflicts == []


def test_person_sheet_without_hidden_rows_unchanged(tmp_path):
    """无隐藏行时提取结果与旧行为一致(回归保护)。"""
    import openpyxl

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "人员名单"
    sheet.append(["出席人姓名", "批次"])
    sheet.append(["张三", 1])
    sheet.append(["李四", 2])
    path = tmp_path / "persons.xlsx"
    workbook.save(path)

    persons, _ = extract_persons_from_sheet(str(path), "人员名单")
    assert [p["id"] for p in persons] == ["张三", "李四"]


# ── 建议-4:decide() 页面路由 action 白名单 ────────────────────────────────


def test_decide_page_invalid_action_400(client, monkeypatch):
    """非法 action 返回 400,不再默许按 finish 处理。"""
    resp = client.post(f"/session/{SID}/decide", data={"action": "hack"})
    assert resp.status_code == 400


def test_decide_page_valid_action_still_works(client, monkeypatch):
    """合法 action(loop/finish)走原流程:fake token + 清理 + 302。"""
    fake = _FakeS3({
        f"sessions/{SID}/review_decision.json": {"task_token": "fake-token"},
        f"sessions/{SID}/meta.json": {"execution_arn": "", "step": "done"},
    })
    monkeypatch.setattr(web_app, "s3", fake)
    resp = client.post(f"/session/{SID}/decide", data={"action": "finish"})
    assert resp.status_code == 302
    assert _saved_json(fake, f"sessions/{SID}/meta.json")["step"] == "finished"


# ── 建议-5:review_constraints POST 非法输入 400 + clamp ───────────────────


def _review_s3():
    return _FakeS3({
        f"sessions/{SID}/review_constraints.json": {
            "task_token": "fake-token",
            "constraints": [
                {"category": "时间", "description": "尽量白天到",
                 "kind": "soft", "weight": 50},
            ],
        },
        f"sessions/{SID}/meta.json": {"execution_arn": "", "step": "reviewing_constraints"},
    })


def test_review_constraints_invalid_count_400(client, monkeypatch):
    """constraint_count 非整数:友好 400,不再 500。"""
    monkeypatch.setattr(web_app, "s3", _review_s3())
    resp = client.post(
        f"/session/{SID}/review/constraints",
        data={"constraint_count": "abc"},
    )
    assert resp.status_code == 400


def test_review_constraints_invalid_weight_400(client, monkeypatch):
    """weight_i 非整数:友好 400,不再 500。"""
    monkeypatch.setattr(web_app, "s3", _review_s3())
    resp = client.post(
        f"/session/{SID}/review/constraints",
        data={"constraint_count": "1", "weight_0": "abc"},
    )
    assert resp.status_code == 400


def test_review_constraints_count_clamped(client, monkeypatch):
    """超大 constraint_count 被钳到上限,不会按伪造行数空转。"""
    fake = _review_s3()
    monkeypatch.setattr(web_app, "s3", fake)
    resp = client.post(
        f"/session/{SID}/review/constraints",
        data={"constraint_count": "1000000000"},
    )
    assert resp.status_code == 302
    saved = _saved_json(fake, f"sessions/{SID}/constraints.json")
    assert len(saved["constraints"]) == web_app._MAX_CONSTRAINT_ROWS


def test_review_constraints_normal_post_unchanged(client, monkeypatch):
    """正常提交(1 行合法数据)走原成功路径(回归保护)。"""
    fake = _review_s3()
    monkeypatch.setattr(web_app, "s3", fake)
    resp = client.post(
        f"/session/{SID}/review/constraints",
        data={
            "constraint_count": "1",
            "id_0": "R1", "type_0": "prefer_attr_window",
            "description_0": "尽量白天到", "kind_0": "soft",
            "weight_0": "50", "source_0": "测试", "enabled_0": "1",
        },
    )
    assert resp.status_code == 302
    saved = _saved_json(fake, f"sessions/{SID}/constraints.json")
    assert len(saved["constraints"]) == 1
    assert saved["constraints"][0]["weight"] == 50


# ── 建议-9:舱位缺失显式异常 ───────────────────────────────────────────────


def test_extract_assignments_missing_cabin_raises():
    """已分配人员所有舱位变量都未取值:显式 RuntimeError,不再兜底 "Y"。"""
    pair = types.SimpleNamespace(id="PAIR-A", attrs={"outbound": "F1", "return": "F2"})
    ctx = types.SimpleNamespace(
        units=[types.SimpleNamespace(person_ids=["P001"])],
        flight_pairs=[pair],
        x=[["x00"]],
        cabin_x={("P001", 0, "Y"): "cvar"},
        pair_port={0: "北京"},
    )

    class _Solver:
        def value(self, var):
            # x 取 1(已分配),舱位变量全部 0 → 模拟提取出错。
            return 1 if var == "x00" else 0

    with pytest.raises(RuntimeError, match="舱位"):
        solver_module._extract_assignments(ctx, _Solver())


# ── 建议-8:阶段一未证最优标记 ─────────────────────────────────────────────


def _tiny_case():
    persons = [make_person("P001", cabin="经济舱", household="HJ-A")]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": 1}, prices={"Y": 1000}
    )
    resources = make_resources(persons, flights, [pair])
    constraints = [make_constraint("R-ELIG", "hard", "cabin_eligibility")]
    return constraints, resources


def test_headcount_optimal_true_on_normal_solve():
    """小规模秒解:阶段一证到最优,headcount_optimal=True。"""
    constraints, resources = _tiny_case()
    result = solve(constraints, resources, time_limit_sec=SOLVE_SEC)
    assert isinstance(result, Solution)
    assert result.status == "OPTIMAL"
    assert result.headcount_optimal is True


def test_headcount_optimal_false_when_stage1_feasible(monkeypatch):
    """阶段一只得 FEASIBLE(超时未证最优):结果标记 headcount_optimal=False。"""

    class _FeasibleOnlySolver(cp_model.CpSolver):
        def solve(self, model):
            super().solve(model)
            return cp_model.FEASIBLE

    monkeypatch.setattr(solver_module.cp_model, "CpSolver", _FeasibleOnlySolver)
    constraints, resources = _tiny_case()
    result = solve(constraints, resources, time_limit_sec=SOLVE_SEC)
    assert isinstance(result, Solution)
    assert result.headcount_optimal is False


def test_solve_from_session_result_includes_marker(tmp_path):
    """solve_result 口径:结果字典带 headcount_optimal 字段。"""
    (tmp_path / "constraints.json").write_text(
        json.dumps({"version": 1, "constraints": [
            {"id": "R-ELIG", "kind": "hard", "type": "cabin_eligibility",
             "params": {}, "description": "必须按可乘坐舱位分配", "source": "测试"},
        ], "validation": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    persons = [make_person("P001", cabin="经济舱", household="HJ-A")]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": 1}, prices={"Y": 1000}
    )
    resources = make_resources(persons, flights, [pair])
    from pipeline.resources import save_resources

    save_resources(resources, tmp_path / "resources.json")
    result = solver_module.solve_from_session(str(tmp_path))
    assert "headcount_optimal" in result
    assert result["headcount_optimal"] is True


def test_solver_handler_payload_includes_headcount_optimal():
    """solver_handler 落盘 solve_result.json 带 headcount_optimal 标记。"""
    import importlib
    import inspect

    handler_module = importlib.import_module("lambda.solver_handler")
    source = inspect.getsource(handler_module)
    assert "headcount_optimal" in source


# ── 建议-3:CORS 收敛为显式域名名单 ────────────────────────────────────────


def test_cors_default_cloudfront_origin(client, monkeypatch):
    """缺省放行 deploy/config.json 的 CloudFront 域名(WEB_ORIGIN)。"""
    monkeypatch.setattr(web_app, "WEB_ORIGIN", CLOUDFRONT_ORIGIN)
    monkeypatch.delenv("WEB_ALLOWED_ORIGIN", raising=False)
    monkeypatch.setattr(web_app, "s3", _FakeS3({}))
    resp = client.get(
        f"/api/status/{SID}", headers={"Origin": CLOUDFRONT_ORIGIN}
    )
    assert resp.status_code == 200
    assert resp.headers.get("Access-Control-Allow-Origin") == CLOUDFRONT_ORIGIN


def test_cors_rejects_unknown_origin(client, monkeypatch):
    """未知 Origin 不再被反射:不发 Allow-Origin 头。"""
    monkeypatch.setattr(web_app, "WEB_ORIGIN", CLOUDFRONT_ORIGIN)
    monkeypatch.delenv("WEB_ALLOWED_ORIGIN", raising=False)
    monkeypatch.setattr(web_app, "s3", _FakeS3({}))
    resp = client.get(
        f"/api/status/{SID}", headers={"Origin": "https://evil.example.com"}
    )
    assert resp.status_code == 200
    assert "Access-Control-Allow-Origin" not in resp.headers


def test_cors_env_override_list(client, monkeypatch):
    """WEB_ALLOWED_ORIGIN 环境变量覆盖,支持逗号分隔名单。"""
    monkeypatch.setattr(web_app, "WEB_ORIGIN", "")
    monkeypatch.setenv(
        "WEB_ALLOWED_ORIGIN", "https://a.example.com, https://b.example.com"
    )
    monkeypatch.setattr(web_app, "s3", _FakeS3({}))
    resp = client.get(
        f"/api/status/{SID}", headers={"Origin": "https://b.example.com"}
    )
    assert resp.headers.get("Access-Control-Allow-Origin") == "https://b.example.com"
    resp = client.get(
        f"/api/status/{SID}", headers={"Origin": "https://evil.example.com"}
    )
    assert "Access-Control-Allow-Origin" not in resp.headers


# ── 建议-1/2/6/7:源码断言(与应修-7 同一模式) ──────────────────────────────


def test_config_open_uses_utf8_and_clear_missing_error():
    """open(config_path) 显式 utf-8;缺文件时给 config.example.json 指引。"""
    import inspect

    source = inspect.getsource(web_app)
    assert 'open(config_path, encoding="utf-8")' in source
    assert "config.example.json" in source


def test_app_run_env_driven_safe_defaults():
    """app.run:debug 默认关、默认绑 127.0.0.1,均环境变量驱动。"""
    import inspect
    import pathlib

    source = pathlib.Path(inspect.getsourcefile(web_app)).read_text(encoding="utf-8")
    assert 'os.environ.get("FLASK_HOST", "127.0.0.1")' in source
    assert 'os.environ.get("FLASK_DEBUG", "")' in source
    assert 'app.run(host="0.0.0.0", port=5001, debug=True)' not in source


def test_proxy_doc_warns_against_public_bind():
    """proxy.py 注释强调无认证风险,本机自用应改 127.0.0.1。"""
    import pathlib

    source = (
        pathlib.Path(__file__).resolve().parent.parent / "web" / "proxy.py"
    ).read_text(encoding="utf-8")
    assert "无认证" in source
    assert "127.0.0.1" in source


def test_example_config_has_no_real_values():
    """config.example.json 全占位符:不含真实账号/桶名/ARN。"""
    import pathlib

    example = json.loads(
        (pathlib.Path(__file__).resolve().parent.parent
         / "deploy" / "config.example.json").read_text(encoding="utf-8")
    )
    assert example["account"] == "<aws-account-id>"
    assert "example.com" in example["default_admin_email"]
    assert "828414850215" not in json.dumps(example)
