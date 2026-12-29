# -*- coding: utf-8 -*-
"""2026-12-30 代码审查应修项的定向测试。

对应审查报告「应修」1-7:
1/2. solver 真两阶段词典序(人数优先不依赖 1e6 权重)+ total_conv 上界
     按各罚分项实际上限求和(不再硬编码 1e7);
3. 损坏 solve_result.json 按产物损坏降级,详情页/结果页不再 500;
4. 备注兜底分支:共享段公式全空白时不取备注 min,各方案独立约束不连坐;
5. 未分配原因取自候选阻断明细(容量不足仍走兜底文案);
6. 证据列池口径按 (口岸, 批次) 全方向聚池,与编译器同分组;
7. web/app.py return 后死代码已删除(以源码断言语句不存在为准)。
"""

import csv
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

from botocore.exceptions import ClientError  # noqa: E402

import web.app as web_app  # noqa: E402
from pipeline.compiler import compile_model  # noqa: E402
from pipeline.constraints import ConstraintIR, ConstraintType  # noqa: E402
from pipeline.csv_writer import build_rule_evidence, write_solution_csv  # noqa: E402
from pipeline.effective import (  # noqa: E402
    CAPACITY_RESERVED_PLUS_EXTRA,
    EffectiveConfig,
    build_effective_leg_view,
)
from pipeline.resources import Resource, ResourceSet  # noqa: E402
from pipeline.solver import Assignment, Solution, solve  # noqa: E402

from factories import (  # noqa: E402
    make_constraint,
    make_connection,
    make_flight,
    make_pair,
    make_person,
    make_resources,
    make_two_leg_pair,
    max_assigned_units,
)

SOLVE_SEC = 15
SID = "reviewfix3001"


# ── 应修-1/2:真两阶段词典序 + total_conv 上界放宽 ──────────────────────────


def _soft_connection_case(person_count, seats_y):
    """person_count 个单人组,唯一航班对 Y 舱 seats_y 个机位,无联程数据。

    每个单元被分配即吃 1e5 软罚(connection_required 缺联程分支)。
    """
    persons = [
        make_person(f"P{i:03d}", cabin="经济舱", household=f"H{i:03d}")
        for i in range(person_count)
    ]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": seats_y}, prices={"Y": 1000}, port="深圳(PEK)"
    )
    resources = make_resources(persons, flights, [pair])
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-CAP", "hard", "capacity"),
        make_constraint("R-CONN", "soft", "connection_required",
                        params={"missing_is_hard": False}),
    ]
    return constraints, resources


def test_two_stage_12_units_soft_penalty_keeps_headcount():
    """12 单元各吃 1e5 软罚(合计 1.2e6,超旧 1e6/人权重摆幅):仍全员分配。

    旧加权目标下便利度总摆幅可超 1e6,词典序不再依赖该权重;
    真两阶段必须先保分配人数,再优化便利度。
    """
    constraints, resources = _soft_connection_case(12, 12)
    result = solve(constraints, resources, time_limit_sec=SOLVE_SEC)
    assert isinstance(result, Solution)
    assert len(result.assignments) == 12
    assert not result.unassigned
    assert result.convenience_score == 12 * 100000


def test_two_stage_conv_ub_above_legacy_1e7_still_feasible():
    """120 单元各吃 1e5 软罚(合计 1.2e7,超旧 1e7 硬上界):不误报不可行。

    旧 total_conv 上界 1e7 是硬约束,罚分总和超界即整模型 INFEASIBLE;
    新上界按各罚分项实际上限求和(=1.2e7),模型正常求解。
    """
    constraints, resources = _soft_connection_case(120, 120)
    result = solve(constraints, resources, time_limit_sec=SOLVE_SEC)
    assert isinstance(result, Solution)
    assert len(result.assignments) == 120
    assert not result.unassigned
    assert result.convenience_score == 120 * 100000


def test_two_stage_headcount_dominates_penalty_above_1e6():
    """边际单元罚分 2e6(>旧 1e6 权重):旧加权目标会少分 1 人,两阶段不会。

    2 个单元、2 个航班对各 1 机位;近口岸软偏好下 PAIR-B 罚 2e6/单元。
    加权目标:分 2 人=罚 2e6 vs 分 1 人=1e6,旧实现选少分 1 人;
    真两阶段必须 2 人全分,便利度 2e6。
    """
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-A"),
        make_person("P002", cabin="经济舱", household="HJ-B"),
    ]
    flights_a, pair_a = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": 1}, prices={"Y": 1000}, port="深圳(PEK)"
    )
    flights_b, pair_b = make_two_leg_pair(
        "PAIR-B", "MU", seats={"Y": 1}, prices={"Y": 1000},
        port="上海(PVG)", airline="MU",
    )
    connections = [
        make_connection("C-SZ", origin="北京", port="深圳", price=500),
        make_connection("C-SH", origin="北京", port="上海", price=20500),
    ]
    resources = make_resources(
        persons, flights_a + flights_b, [pair_a, pair_b], connections
    )
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-CAP", "hard", "capacity"),
        make_constraint("R-NEAR", "soft", "nearest_port",
                        params={"metric": "价格", "weight": 100}),
    ]
    result = solve(constraints, resources, time_limit_sec=SOLVE_SEC)
    assert isinstance(result, Solution)
    assert len(result.assignments) == 2
    assert not result.unassigned
    assert result.convenience_score == 2_000_000


# ── 应修-4:备注兜底分支共享段不连坐 ────────────────────────────────────────


def _leg(leg_id, flight_no, *, shared, direction="去程"):
    return Resource(leg_id, {
        "航班号": flight_no,
        "日期": "2026-05-24",
        "方向": direction,
        "口岸": "北京",
        "出发": "北京",
        "到达": "里斯本",
        "起飞": "08:00",
        "抵达": "18:00",
        "航司": "LX",
        "是否廉航": False,
        "总机位": {"F": 0, "C": 50, "Y": 200},
        "共享航段ID": shared,
        "来源工作表": "机票方案",
        "来源行": 1,
    })


def _itinerary(iid, direction, leg_ids):
    return Resource(iid, {
        "行程类型": "itinerary",
        "leg_ids": list(leg_ids),
        "口岸": "北京",
        "方向": direction,
        "日期": "2026-05-24",
        "批次": 1,
    })


def _blank_pair(pid, outbound, returning, remark):
    """已预订/追加公式全空白、只有备注的方案。"""
    return Resource(pid, {
        "outbound": outbound,
        "return": returning,
        "口岸": "北京",
        "批次": 1,
        "已预订团位": {"F": None, "C": None, "Y": None},
        "计划追加机位": {"F": None, "C": None, "Y": None},
        "备注": remark,
    })


def _biz_person(pid):
    return Resource(pid, {
        "出席意向": "出席", "国际交通": "公司安排", "户籍号": f"H-{pid}",
        "可乘坐舱位": "商务舱", "身份": "ABO", "职级": "总监",
        "属地城市": "北京", "城市群": "北京群", "批次": 1,
    })


def _shared_blank_resources(persons):
    """LX138 去程被 PAIR-A/PAIR-B 共享,两方案公式全空白、备注不同。"""
    legs = [
        _leg("L-S", "LX138", shared="PLEG-LX138"),
        _leg("R-A", "LX100", shared="PLEG-LX100", direction="回程"),
        _leg("R-B", "LX200", shared="PLEG-LX200", direction="回程"),
    ]
    flights = [
        _itinerary("IT-A-O", "去程", ["L-S"]),
        _itinerary("IT-B-O", "去程", ["L-S"]),
        _itinerary("IT-A-R", "回程", ["R-A"]),
        _itinerary("IT-B-R", "回程", ["R-B"]),
    ]
    pair_a = _blank_pair("PAIR-A", "IT-A-O", "IT-A-R", "回程已没有公务舱")
    pair_b = _blank_pair("PAIR-B", "IT-B-O", "IT-B-R", "该航班剩余5个公务舱")
    return ResourceSet(persons=persons, legs=legs, flights=flights,
                       flight_pairs=[pair_a, pair_b])


def _biz_only_eligibility():
    return ConstraintIR(
        id="CABIN", kind="hard", type="cabin_eligibility",
        params={"mapping": {"商务舱": ["C"]}},
        description="舱位匹配", source="测试",
    )


def test_remark_fallback_shared_segment_no_min_drag():
    """共享段公式全空白:池容量不取备注 min(0),一方案售罄不连坐另一方案。

    PAIR-A 备注「已没有公务舱」(帽 0)、PAIR-B 备注「剩余 5」(帽 5):
    池容量取 max=5,PAIR-B 公务舱最多用 5;旧实现池被 min 拖到 0,
    两方案公务舱全部不可用。
    """
    persons = [_biz_person(f"P{i}") for i in range(1, 7)]
    resources = _shared_blank_resources(persons)
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    view = build_effective_leg_view(resources, config)
    shared = next(p for p in view.physical_legs if p.attrs.get("航班号") == "LX138")
    assert shared.capacities["C"] == 5
    assert shared.usage_caps["C"] == {"PAIR-A": 0, "PAIR-B": 5}

    ctx = compile_model([_biz_only_eligibility()], resources, config)
    # 6 个公务舱需求:PAIR-B 被帽 5,分出 5 人,1 人未分配;不连坐为 0。
    assert max_assigned_units(ctx) == 5


def test_remark_fallback_single_pair_segment_keeps_min():
    """单一方案引用的物理段公式全空白:备注 min 兜底行为不变(=3)。"""
    legs = [
        _leg("L-O", "LX300", shared="PLEG-LX300"),
        _leg("L-R", "LX301", shared="PLEG-LX301", direction="回程"),
    ]
    flights = [
        _itinerary("IT-O", "去程", ["L-O"]),
        _itinerary("IT-R", "回程", ["L-R"]),
    ]
    pair = _blank_pair("PAIR1", "IT-O", "IT-R", "该航班剩余3个公务舱")
    persons = [_biz_person(f"P{i}") for i in range(1, 6)]
    resources = ResourceSet(persons=persons, legs=legs, flights=flights,
                            flight_pairs=[pair])
    config = EffectiveConfig(capacity_basis=CAPACITY_RESERVED_PLUS_EXTRA)
    view = build_effective_leg_view(resources, config)
    for physical in view.physical_legs:
        assert physical.capacities["C"] == 3
        assert physical.usage_caps["C"] == {"PAIR1": 3}

    ctx = compile_model([_biz_only_eligibility()], resources, config)
    assert max_assigned_units(ctx) == 3


# ── 应修-3:损坏 solve_result.json 降级不 500 ──────────────────────────────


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


def _corrupt_s3(valid: dict):
    """按 key 返回 valid 中的合法 JSON;solve_result.json 返回损坏字节。"""

    class _S3:
        def get_object(self, Bucket, Key, **kwargs):
            if Key.endswith("solve_result.json"):
                broken = b'{"status":"OPTIMAL","cost_reason":"\xe7\xbc\xba\xe4\xbb\xb7\n\xe6\x8d\xa2\xe8\xa1\x8c"}'
                return {"Body": io.BytesIO(broken)}
            if Key in valid:
                return {"Body": io.BytesIO(
                    json.dumps(valid[Key], ensure_ascii=False).encode("utf-8"))}
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

    return _S3()


def test_load_s3_json_corrupt_returns_none(monkeypatch):
    """_load_s3_json 对非法 JSON(原因文本含裸换行)返回 None,不再抛出。"""
    monkeypatch.setattr(web_app, "s3", _corrupt_s3({}))
    assert web_app._load_s3_json(f"sessions/{SID}/solve_result.json") is None
    # 双重编码层同样容错:外层合法、内层损坏。
    class _S3Double:
        def get_object(self, **kwargs):
            payload = json.dumps('{"status": "broken\njson"}')
            return {"Body": io.BytesIO(payload.encode("utf-8"))}

    monkeypatch.setattr(web_app, "s3", _S3Double())
    assert web_app._load_s3_json(f"sessions/{SID}/solve_result.json") is None


def test_result_page_corrupt_solve_result_degrades(client, monkeypatch):
    """结果页遇损坏 solve_result.json 按产物损坏降级(引导回状态页),不 500。"""
    monkeypatch.setattr(web_app, "s3", _corrupt_s3({}))
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 302
    assert f"/session/{SID}" in resp.headers["Location"]


def test_session_detail_corrupt_solve_result_not_500(client, monkeypatch):
    """详情页 _derive_step 遇损坏 solve_result.json 回退 meta 步骤,页面正常。"""
    valid = {f"sessions/{SID}/meta.json": {"execution_arn": "", "step": "solving"}}
    monkeypatch.setattr(web_app, "s3", _corrupt_s3(valid))
    monkeypatch.setattr(web_app, "_get_execution_status", lambda arn: "")
    resp = client.get(f"/session/{SID}")
    assert resp.status_code == 200


def test_api_status_corrupt_solve_result_not_500(client, monkeypatch):
    """api_status 遇损坏 solve_result.json 仍返回 JSON 状态,不 500。"""
    valid = {f"sessions/{SID}/meta.json": {"execution_arn": "", "step": "solving"}}
    monkeypatch.setattr(web_app, "s3", _corrupt_s3(valid))
    monkeypatch.setattr(web_app, "_get_execution_status", lambda arn: "")
    resp = client.get(f"/api/status/{SID}")
    assert resp.status_code == 200
    assert resp.get_json().get("step") == "extracting"


def test_state_machine_no_string_concatenation_for_solve_result():
    """状态机模板不再字符串拼接 solve_result.json:Solve 直接进决策等待。"""
    import pathlib

    template_text = (pathlib.Path(__file__).resolve().parent.parent
                     / "stepfunctions" / "state-machine.json"
                     ).read_text(encoding="utf-8")
    states = json.loads(template_text)["States"]
    assert "SaveSolveStatus" not in states
    assert "SaveInfeasibleStatus" not in states
    assert states["Solve"]["Next"] == "WaitForReviewDecision"
    # 模板任何角落都不再手写 solve_result.json 的 JSON 拼接。
    assert "solveStatus" not in template_text
    assert "solveReasons" not in template_text


def test_solver_handler_writes_solve_result_with_json_dumps():
    """solver_handler 用 json.dumps 落盘 solve_result.json(根治拼接)。"""
    import importlib
    import inspect

    handler_module = importlib.import_module("lambda.solver_handler")
    source = inspect.getsource(handler_module)
    assert "json.dumps" in source
    assert "_upload_solve_result" in source


def test_web_app_has_no_dead_code_after_before_request_return():
    """应修-7:_before_request_auth 的 return 之后不再残留死代码。"""
    import inspect

    source = inspect.getsource(web_app._before_request_auth)
    assert "return _authenticate_request()" in source
    assert "execution_arn" not in source
    assert "describe_execution" not in source


# ── 应修-5:未分配原因取自候选阻断明细 ──────────────────────────────────────


def test_unassigned_reason_lists_real_blocking_details(tmp_path):
    """候选全被硬规则阻断的未分配人员:reason 带真实阻断明细,CSV 同步显示。"""
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-A", batch=1),
        make_person("P002", cabin="经济舱", household="HJ-B", batch=2),
    ]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": 1}, prices={"Y": 1000}, batch=2
    )
    resources = make_resources(persons, flights, [pair])
    constraints = [make_constraint("R-ELIG", "hard", "cabin_eligibility")]
    config = EffectiveConfig(batch_rule_enabled=True, batch_default=1)
    result = solve(constraints, resources, time_limit_sec=SOLVE_SEC,
                   effective_config=config)
    assert isinstance(result, Solution)
    assert {a.person_id for a in result.assignments} == {"P002"}
    assert [u.person_id for u in result.unassigned] == ["P001"]
    reason = result.unassigned[0].reason
    assert "批次匹配" in reason
    assert "PAIR-A" in reason
    assert "均被硬规则阻断" in reason

    path = tmp_path / "solution.csv"
    write_solution_csv(result, resources, path, constraints=constraints,
                       constraints_source="核对后的启用规则")
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    un = [r for r in rows if r["求解状态"] == "未分配"]
    assert len(un) == 1
    assert "批次匹配" in un[0]["未分配原因"]


def test_unassigned_reason_falls_back_when_capacity_short(tmp_path):
    """机位不足(无逐人阻断记录)仍走兜底文案。"""
    persons = [
        make_person(f"P{i:03d}", cabin="经济舱", household=f"H{i:03d}")
        for i in range(3)
    ]
    flights, pair = make_two_leg_pair(
        "PAIR-A", "CA", seats={"Y": 2}, prices={"Y": 1000}, port="北京"
    )
    resources = make_resources(persons, flights, [pair])
    constraints = [
        make_constraint("R-ELIG", "hard", "cabin_eligibility"),
        make_constraint("R-CAP", "hard", "capacity"),
    ]
    result = solve(constraints, resources, time_limit_sec=SOLVE_SEC)
    assert isinstance(result, Solution)
    assert len(result.unassigned) == 1
    assert result.unassigned[0].reason == ""

    path = tmp_path / "solution.csv"
    write_solution_csv(result, resources, path, constraints=constraints,
                       constraints_source="核对后的启用规则")
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    un = [r for r in rows if r["求解状态"] == "未分配"]
    assert un[0]["未分配原因"] == "机位不足或候选均被阻断,未能分配"


# ── 应修-6:证据列池口径全方向聚池 ──────────────────────────────────────────


def test_evidence_pool_capacity_counts_both_directions():
    """证据评估与编译器同按 (口岸, 批次) 全方向聚池。

    去程 Y=1、回程 Y=3,2 人均分 PAIR-A:池总量 1+3=4、占用 2+2=4,
    求解口径 4<=4 满足;旧证据只计去程池(总量 1、占用 2)会误判未通过。
    """
    persons = [
        make_person("P001", cabin="经济舱", household="HJ-A"),
        make_person("P002", cabin="经济舱", household="HJ-B"),
    ]
    outbound = make_flight("CA-OUT", "去程", seats={"Y": 1}, prices={"Y": 1000})
    returning = make_flight("CA-RET", "回程", seats={"Y": 3}, prices={"Y": 1000})
    pair = make_pair("PAIR-A", "CA-OUT", "CA-RET")
    resources = make_resources(persons, [outbound, returning], [pair])
    solution = Solution(
        assignments=[
            Assignment("P001", "PAIR-A", "CA-OUT", "CA-RET", "Y", "深圳"),
            Assignment("P002", "PAIR-A", "CA-OUT", "CA-RET", "Y", "深圳"),
        ],
        convenience_score=0,
        cost_score=0,
        status="OPTIMAL",
    )
    constraint = make_constraint(
        "R-POOL", "hard", "pool_capacity_with_tolerance", params={"tolerance": 0}
    )
    evidence = build_rule_evidence(
        solution, resources, [constraint], "核对后的启用规则", EffectiveConfig()
    )
    ref = ConstraintType.POOL_CAPACITY_WITH_TOLERANCE.value
    for pid in ("P001", "P002"):
        assert ref in evidence[pid]["matched"].split("；")
        assert evidence[pid]["failed"] == ""
