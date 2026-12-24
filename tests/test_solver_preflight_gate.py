# -*- coding: utf-8 -*-
"""Solver Lambda 的服务端预检门禁(不能只靠页面按钮)。"""

import importlib
import json
import os
import sys
import types
from unittest.mock import MagicMock

import pytest


def _install_aws_stubs():
    boto3 = types.ModuleType("boto3")
    boto3.client = lambda *args, **kwargs: MagicMock(name="aws_client")
    botocore = types.ModuleType("botocore")
    botocore_config = types.ModuleType("botocore.config")
    botocore_exceptions = types.ModuleType("botocore.exceptions")

    class Config:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class ClientError(Exception):
        def __init__(self, response=None, operation_name=None):
            super().__init__(str(response))
            self.response = response or {}
            self.operation_name = operation_name

    botocore_config.Config = Config
    botocore_exceptions.ClientError = ClientError
    botocore.config = botocore_config
    botocore.exceptions = botocore_exceptions
    sys.modules["boto3"] = boto3
    sys.modules["botocore"] = botocore
    sys.modules["botocore.config"] = botocore_config
    sys.modules["botocore.exceptions"] = botocore_exceptions
    return ClientError


ClientError = _install_aws_stubs()
os.environ.setdefault("BUCKET", "test-bucket")
solver_handler = importlib.import_module("lambda.solver_handler")


def _report(blocking=True):
    issues = []
    if blocking:
        issues.append({
            "severity": "blocking",
            "code": "flight_date_outside_person_window",
            "issue_id": "date:1",
            "confirmable": True,
            "requires_data": False,
        })
    return {
        "version": 1,
        "file_version": "v1",
        "issues": issues,
        "summary": {"blocking": len(issues)},
    }


def _patch_download(monkeypatch, payload_by_suffix, missing_suffixes=()):
    def fake_download(bucket, key, path):
        if key.endswith(missing_suffixes):
            raise ClientError({"Error": {"Code": "NoSuchKey"}})
        payload = payload_by_suffix[key.rsplit("/", 1)[-1]]
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    monkeypatch.setattr(
        solver_handler.s3, "download_file", fake_download, raising=False
    )


def test_solver_gate_blocks_when_report_has_unresolved_issue(tmp_path, monkeypatch):
    _patch_download(
        monkeypatch,
        {"preflight_report.json": _report(blocking=True)},
        missing_suffixes=("preflight_confirmations.json",),
    )
    with pytest.raises(ValueError, match="Solver 拒绝执行"):
        solver_handler._assert_preflight_allows_solve("s1", tmp_path)


def test_solver_gate_allows_confirmed_report(tmp_path, monkeypatch):
    report = _report(blocking=True)
    store = {
        "version": 1,
        "file_version": "v1",
        "confirmations": {
            "date:1": {
                "issue_id": "date:1",
                "code": "flight_date_outside_person_window",
                "file_version": "v1",
                "confirmed_by": "tester",
                "confirmed_at": "2026-12-25T00:00:00+00:00",
                "value": "other",
                "note": "",
            }
        },
    }
    _patch_download(
        monkeypatch,
        {
            "preflight_report.json": report,
            "preflight_confirmations.json": store,
        },
    )
    solver_handler._assert_preflight_allows_solve("s1", tmp_path)


def test_solver_gate_ignores_legacy_session_without_report(tmp_path, monkeypatch):
    def fake_download(bucket, key, path):
        raise ClientError({"Error": {"Code": "404"}})

    monkeypatch.setattr(
        solver_handler.s3, "download_file", fake_download, raising=False
    )
    solver_handler._assert_preflight_allows_solve("legacy", tmp_path)


def _price_report():
    report = _report(blocking=False)
    report["issues"].append({
        "severity": "warning",
        "code": "price_incomplete",
        "issue_id": "price:1",
        "confirmable": True,
        "requires_data": False,
    })
    return report


def test_solver_gate_blocks_unconfirmed_price_mode(tmp_path, monkeypatch):
    _patch_download(
        monkeypatch,
        {"preflight_report.json": _price_report()},
        missing_suffixes=("preflight_confirmations.json",),
    )
    with pytest.raises(ValueError, match="缺票价模式未确认"):
        solver_handler._assert_preflight_allows_solve("s1", tmp_path)


def test_solver_gate_accepts_confirmed_non_cost_mode(tmp_path, monkeypatch):
    report = _price_report()
    store = {
        "version": 1,
        "file_version": "v1",
        "confirmations": {
            "price:1": {
                "issue_id": "price:1",
                "code": "price_incomplete",
                "file_version": "v1",
                "confirmed_by": "tester",
                "confirmed_at": "2026-12-25T00:00:00+00:00",
                "value": "solve_without_cost_objective",
                "note": "",
            }
        },
    }
    _patch_download(
        monkeypatch,
        {
            "preflight_report.json": report,
            "preflight_confirmations.json": store,
        },
    )
    config = solver_handler._assert_preflight_allows_solve("s1", tmp_path)
    assert config.cost_mode == "not_run_confirmed_without_cost"