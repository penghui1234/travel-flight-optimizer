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


def _assert_preflight_allows_solve(session_id, tmpdir):
    """服务端求解门禁:预检报告存在时,未解除阻断项不得求解。"""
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
            return  # 旧格式任务没有预检报告。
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
        assert_can_solve(report, store)
    except PreflightBlockedError as exc:
        raise ValueError(f"预检阻断项未解除，Solver 拒绝执行：{exc}") from exc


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

        _assert_preflight_allows_solve(session_id, tmpdir)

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

        # 每阶段求解时间上限（两阶段，总耗时约 2x + 模型构建/上传开销）。
        # 默认 300s/阶段，配合 Lambda 900s 超时为大数据集留足空间；
        # 可用环境变量 SOLVER_TIME_LIMIT_SEC 调整。
        time_limit = float(os.environ.get("SOLVER_TIME_LIMIT_SEC", "300"))
        result = solve(constraints, resources, time_limit_sec=time_limit)

        if isinstance(result, InfeasibilityReport):
            sol_path = tmpdir / "solution.csv"
            stats_path = tmpdir / "stats.csv"
            write_infeasible_solution_csv(result, resources, sol_path)
            write_stats_csv(Solution([], 0, 0, "INFEASIBLE"), resources, stats_path)

            solution_key = f"{prefix}/solution.csv"
            stats_key = f"{prefix}/stats.csv"
            s3.upload_file(str(sol_path), BUCKET, solution_key)
            s3.upload_file(str(stats_path), BUCKET, stats_key)
            reasons_text = "；".join(
                part.replace("\\", "／").replace('"', "“").replace("\\n", "；")
                for part in result.reasons
            )
            return {
                "status": "INFEASIBLE",
                "message": result.message,
                "violated": result.violated_constraints,
                "reasons_text": reasons_text,
                "num_assigned": 0,
                "convenience_score": 0,
                "cost_score": 0,
                "solution_key": solution_key,
                "stats_key": stats_key,
            }

        # 写 CSV 到 /tmp，再上传 S3
        sol_path = tmpdir / "solution.csv"
        stats_path = tmpdir / "stats.csv"
        write_solution_csv(
            result,
            resources,
            sol_path,
            constraints=constraints,
            constraints_source=constraints_source,
        )
        write_stats_csv(result, resources, stats_path)

        solution_key = f"{prefix}/solution.csv"
        stats_key = f"{prefix}/stats.csv"
        s3.upload_file(str(sol_path), BUCKET, solution_key)
        s3.upload_file(str(stats_path), BUCKET, stats_key)

        return {
            "status": result.status,
            "num_assigned": len(result.assignments),
            "convenience_score": result.convenience_score,
            "cost_score": result.cost_score,
            "solution_key": solution_key,
            "stats_key": stats_key,
        }
