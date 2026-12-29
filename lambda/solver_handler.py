# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Lambda: 从 S3 加载 constraints.json + resources.json，
运行 CP-SAT 求解，将 solution.csv + stats.csv 写回 S3。
"""
import json
import os
import sys
import tempfile
import boto3
from botocore.exceptions import ClientError
from pathlib import Path

s3 = boto3.client("s3")
BUCKET = os.environ["BUCKET"]

# pipeline 模块与本文件同级打包
sys.path.insert(0, "/var/task")


def _upload_solve_result(session_id, payload):
    """solve_result.json 由 Solver 用 json.dumps 落盘(2026-12-30 审查应修-3)。

    状态机不再字符串拼接该文件:原因文本(用户可编辑的规则描述)含引号/
    换行时旧拼接会产出非法 JSON,拖垮结果页;json.dumps 全量转义根治。
    """
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/solve_result.json",
        Body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        ContentType="application/json",
    )


def _assert_preflight_allows_solve(session_id, tmpdir):
    """服务端求解门禁:预检报告存在时,未解除阻断项/缺价模式不得求解。

    返回同一 file_version 派生的有效求解配置;旧格式任务没有报告时返回 None。
    """
    from pipeline.effective import (
        COST_UNRESOLVED,
        derive_effective_config,
    )
    from pipeline.preflight import (
        PreflightBlockedError,
        assert_can_solve,
        new_confirmation_store,
    )

    prefix = f"sessions/{session_id}"
    report_path = Path(tmpdir) / "preflight_report.json"
    try:
        s3.download_file(BUCKET, f"{prefix}/preflight_report.json", str(report_path))
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in {"404", "NoSuchKey", "NotFound"}:
            return None  # 旧格式任务没有预检报告。
        raise
    report = json.loads(report_path.read_text(encoding="utf-8"))
    store = None
    confirmations_path = Path(tmpdir) / "preflight_confirmations.json"
    try:
        s3.download_file(
            BUCKET, f"{prefix}/preflight_confirmations.json", str(confirmations_path)
        )
        store = json.loads(confirmations_path.read_text(encoding="utf-8"))
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code not in {"404", "NoSuchKey", "NotFound"}:
            raise
    if store is None:
        store = new_confirmation_store(report.get("file_version", ""))
    try:
        state = assert_can_solve(report, store)
    except PreflightBlockedError as exc:
        raise ValueError(f"预检阻断项未解除，Solver 拒绝执行：{exc}") from exc

    for issue in state.get("gate_issues", []):
        if issue.get("severity") != "warning":
            continue
        if issue.get("code") == "price_incomplete":
            raise ValueError(
                "缺票价模式未确认，Solver 拒绝执行:"
                "请先补齐价格或确认在缺少成本目标的情况下继续求解"
            )
        raise ValueError(
            "预检待确认项未解除，Solver 拒绝执行:"
            f"{issue.get('message', issue.get('code'))}"
            f"({issue.get('resolution', '请确认')})"
        )

    config = derive_effective_config(report, store)
    if config.capacity_basis not in {"total_only", "reserved_plus_extra_remark_priority"}:
        raise ValueError(
            f"容量公式未启用或未确认:{config.capacity_basis};"
            "只支持 total_only 或客户确认的 reserved_plus_extra_remark_priority"
            "(2026-12-29 新口径:可用机位=已预订+计划追加,备注优先,空舱位排除;"
            "旧口径 total_minus_reserved_plus_extra 已停用,请重新确认)"
        )
    if config.cost_mode == COST_UNRESOLVED:
        raise ValueError(config.cost_reason or "缺价模式未确认,禁止求解")
    return config


def handler(event, context):
    """
    Input:  {"session_id": "uuid"}
    Output: {"status": "OPTIMAL"|"FEASIBLE"|"INFEASIBLE",
             "num_assigned": 83,
             "convenience_score": 0,
             "cost_score": 14070,
             "solution_key": "sessions/{id}/solution.csv",
             "stats_key": "sessions/{id}/stats.csv"}
    """
    session_id = event["session_id"]
    prefix = f"sessions/{session_id}"

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        # 下载 constraints.json + resources.json
        for fname in ["constraints.json", "resources.json"]:
            s3.download_file(BUCKET, f"{prefix}/{fname}", str(tmpdir / fname))

        effective_config = _assert_preflight_allows_solve(session_id, tmpdir)

        # 动态导入（打包在 Lambda zip 中）
        from pipeline.constraints import load_constraints
        from pipeline.resources import load_resources
        from pipeline.solver import solve, Solution, InfeasibilityReport
        from pipeline.csv_writer import write_infeasible_solution_csv, write_solution_csv, write_stats_csv

        try:
            constraints = load_constraints(tmpdir / "constraints.json")
            constraints_source = "核对后的启用规则"
        except Exception as e:
            raise ValueError(
                f"核对规则不是标准结构化 schema，Solver 拒绝执行：{e}"
            ) from e

        try:
            resources = load_resources(tmpdir / "resources.json")
        except Exception as e:
            raise ValueError(
                f"审核资源不是有效的标准资源 schema，Solver 拒绝执行：{e}"
            ) from e

        # 每阶段求解时间上限（人数/便利度/成本三阶段，总耗时约 3x + 模型构建/上传开销）。
        # 默认 300s/阶段，配合 Lambda 900s 超时为大数据集留足空间；
        # 可用环境变量 SOLVER_TIME_LIMIT_SEC 调整。
        time_limit = float(os.environ.get("SOLVER_TIME_LIMIT_SEC", "300"))
        result = solve(
            constraints,
            resources,
            time_limit_sec=time_limit,
            effective_config=effective_config,
        )

        if isinstance(result, InfeasibilityReport):
            sol_path = tmpdir / "solution.csv"
            stats_path = tmpdir / "stats.csv"
            write_infeasible_solution_csv(result, resources, sol_path)
            write_stats_csv(
                Solution([], 0, 0, "INFEASIBLE"),
                resources,
                stats_path,
                effective_config=effective_config,
            )

            solution_key = f"{prefix}/solution.csv"
            stats_key = f"{prefix}/stats.csv"
            s3.upload_file(str(sol_path), BUCKET, solution_key)
            s3.upload_file(str(stats_path), BUCKET, stats_key)
            # 原因文本无需再为字符串拼接转义:json.dumps 全量转义。
            reasons_text = "；".join(result.reasons)
            _upload_solve_result(session_id, {
                "status": "INFEASIBLE",
                "num_assigned": 0,
                "num_unassigned": 0,
                "unassigned": [],
                "convenience_score": 0,
                "cost_score": 0,
                "cost_complete": True,
                "cost_optimization": "not_run_infeasible",
                "cost_reason": "",
                "message": result.message,
                "infeasible_reasons": reasons_text,
                "violated_constraints": result.violated_constraints,
                "solution_key": solution_key,
                "stats_key": stats_key,
            })
            return {
                "status": "INFEASIBLE",
                "message": result.message,
                "violated": result.violated_constraints,
                "reasons_text": reasons_text,
                "num_assigned": 0,
                "convenience_score": 0,
                "cost_score": 0,
                "cost_complete": True,
                "cost_optimization": "not_run_infeasible",
                "cost_reason": "",
                "solution_key": solution_key,
                "stats_key": stats_key,
            }

        # 写 CSV 到 /tmp，再上传 S3
        unassigned_payload = [
            {"person_id": u.person_id, "unit_id": u.unit_id, "reason": u.reason}
            for u in result.unassigned
        ]
        sol_path = tmpdir / "solution.csv"
        stats_path = tmpdir / "stats.csv"
        write_solution_csv(
            result,
            resources,
            sol_path,
            constraints=constraints,
            constraints_source=constraints_source,
            effective_config=effective_config,
        )
        write_stats_csv(
            result,
            resources,
            stats_path,
            effective_config=effective_config,
        )

        solution_key = f"{prefix}/solution.csv"
        stats_key = f"{prefix}/stats.csv"
        s3.upload_file(str(sol_path), BUCKET, solution_key)
        s3.upload_file(str(stats_path), BUCKET, stats_key)

        _upload_solve_result(session_id, {
            "status": result.status,
            # 阶段一超时只得 FEASIBLE 时为 False:「阶段一未证最优」标记
            # (2026-12-30 审查建议-8),结果页据此提示。
            "headcount_optimal": result.headcount_optimal,
            "num_assigned": len(result.assignments),
            "num_unassigned": len(result.unassigned),
            "unassigned": unassigned_payload,
            "convenience_score": result.convenience_score,
            "cost_score": result.cost_score,
            "cost_complete": result.cost_complete,
            "cost_optimization": result.cost_optimization,
            "cost_reason": result.cost_reason,
            "solution_key": solution_key,
            "stats_key": stats_key,
        })

        return {
            "status": result.status,
            "headcount_optimal": result.headcount_optimal,
            "num_assigned": len(result.assignments),
            "num_unassigned": len(result.unassigned),
            "unassigned": unassigned_payload,
            "convenience_score": result.convenience_score,
            "cost_score": result.cost_score,
            "cost_complete": result.cost_complete,
            "cost_optimization": result.cost_optimization,
            "cost_reason": result.cost_reason,
            "solution_key": solution_key,
            "stats_key": stats_key,
        }
