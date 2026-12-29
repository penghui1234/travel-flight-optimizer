# -*- coding: utf-8 -*-
"""结果页未分配名单分页 + 两表每页条数选择器。

覆盖:未分配切片、page/size/upage/usize 四维独立、切条数回第 1 页、
页码越界按当前条数收敛、总数显示不变、非法条数回落默认 50。
"""

from __future__ import annotations

import csv
import io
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

SID = "upageresult01"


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


def _csv_text(assigned: int, unassigned: int) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "人员ID", "口岸", "舱位", "去程航班", "回程航班", "总费用", "成本完整",
        "成本说明", "方案序号", "去程航段列表", "回程航段列表", "航司列表",
        "求解状态", "属地城市", "户籍号", "未分配原因",
    ])
    for i in range(1, assigned + 1):
        writer.writerow([
            f"A{i:03d}", "北京", "Y", "CA1000", "CA2000", "1000", "true",
            "", "1", "", "", "", "已分配", "", "", "",
        ])
    for i in range(1, unassigned + 1):
        writer.writerow([
            f"U{i:03d}", "", "", "", "", "", "",
            "", "", "", "", "", "未分配", "上海", f"HH{i:03d}", "机位不足",
        ])
    return buf.getvalue()


def _install(monkeypatch, assigned: int, unassigned: int):
    objects = {
        f"sessions/{SID}/solve_result.json": {
            "status": "OPTIMAL", "num_assigned": assigned,
            "convenience_score": 0, "cost_score": 0,
        },
        f"sessions/{SID}/review_decision.json": {"task_token": "fake-token"},
    }
    csv_text = _csv_text(assigned, unassigned)

    class _S3ResultStub:
        def get_object(self, **kwargs):
            return {"Body": io.BytesIO(csv_text.encode("utf-8"))}

    monkeypatch.setattr(web_app, "_load_s3_json", lambda key: objects.get(key))
    monkeypatch.setattr(web_app, "s3", _S3ResultStub())


def test_unassigned_default_pagination_slice(client, monkeypatch):
    """未分配名单默认每页 50 条,分页条显示「共 N 人 · 第 x / y 页」。"""
    _install(monkeypatch, assigned=3, unassigned=120)
    resp = client.get(f"/session/{SID}/result")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    # 头部人数统计显示总数而非当前页条数
    assert "未分配名单（120 人）" in html
    assert "共 120 人 · 第 1 / 3 页" in html
    # 第 1 页只渲染 U001-U050
    assert "U001" in html and "U050" in html
    assert "U051" not in html
    # 下一页链接带全四参数;上一页在边界置灰
    assert 'href="?page=1&size=50&upage=2&usize=50"' in html
    assert 'class="pager-btn disabled" href="?page=1&size=50&upage=0&usize=50"' in html


def test_four_params_independent(client, monkeypatch):
    """page/size/upage/usize 四维独立:两表各自切片,链接互带对方参数。"""
    _install(monkeypatch, assigned=120, unassigned=120)
    resp = client.get(f"/session/{SID}/result?page=2&size=10&upage=3&usize=20")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    # 分配明细:size=10 共 12 页,第 2 页渲染 A011-A020
    assert "共 120 条 · 第 2 / 12 页" in html
    assert "A011" in html and "A020" in html
    assert "A010" not in html and "A021" not in html
    # 未分配名单:usize=20 共 6 页,第 3 页渲染 U041-U060
    assert "共 120 人 · 第 3 / 6 页" in html
    assert "U041" in html and "U060" in html
    assert "U040" not in html and "U061" not in html
    # 翻页链接保持当前条数并互带另一张表的页码与条数
    assert 'href="?page=3&size=10&upage=3&usize=20"' in html  # 明细下一页
    assert 'href="?page=2&size=10&upage=2&usize=20"' in html  # 未分配上一页


def test_size_switch_resets_own_page_keeps_other(client, monkeypatch):
    """切条数回第 1 页:自己的页码重置,另一张表的页码与条数原样保留。"""
    _install(monkeypatch, assigned=120, unassigned=120)
    resp = client.get(f"/session/{SID}/result?page=2&size=10&upage=3&usize=20")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    # 明细切到 20 条:page 回 1,upage/usize 保持
    assert 'href="?page=1&size=20&upage=3&usize=20"' in html
    # 未分配切到 50 条:upage 回 1,page/size 保持
    assert 'href="?page=2&size=10&upage=1&usize=50"' in html
    # 当前条数高亮
    assert 'class="size-btn active" href="?page=1&size=10&upage=3&usize=20"' in html
    assert 'class="size-btn active" href="?page=2&size=10&upage=1&usize=20"' in html


def test_upage_overflow_converges_and_keeps_assignment_params(client, monkeypatch):
    """upage 越界按 usize 收敛到末页,分配明细 page/size 原样保留。"""
    _install(monkeypatch, assigned=120, unassigned=120)
    resp = client.get(f"/session/{SID}/result?page=2&size=10&upage=99&usize=20")
    assert resp.status_code == 302
    location = resp.headers["Location"]
    assert "upage=6" in location  # 120 / 20 = 6 页
    assert "page=2" in location and "size=10" in location and "usize=20" in location
    # 跟随重定向:末页渲染最后 20 人,下一页置灰
    resp = client.get(f"/session/{SID}/result?page=2&size=10&upage=6&usize=20")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "共 120 人 · 第 6 / 6 页" in html
    assert "U101" in html and "U120" in html
    assert "U100" not in html
    assert 'class="pager-btn disabled" href="?page=2&size=10&upage=7&usize=20"' in html


def test_page_overflow_keeps_unassigned_params(client, monkeypatch):
    """page 越界按 size 收敛到末页,未分配 upage/usize 原样保留。"""
    _install(monkeypatch, assigned=120, unassigned=120)
    resp = client.get(f"/session/{SID}/result?page=99&size=10&upage=3&usize=20")
    assert resp.status_code == 302
    location = resp.headers["Location"]
    assert "page=12" in location  # 120 / 10 = 12 页
    assert "upage=3" in location and "usize=20" in location


def test_totals_unchanged_across_unassigned_pages(client, monkeypatch):
    """翻未分配页时头部总数与「已分/应分」统计卡不变。"""
    _install(monkeypatch, assigned=120, unassigned=120)
    resp = client.get(f"/session/{SID}/result?upage=2")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "未分配名单（120 人）" in html
    assert "共 120 人 · 第 2 / 3 页" in html
    assert "U051" in html and "U100" in html
    assert "U050" not in html and "U101" not in html
    # 应分 = 已分 120 + 未分 120 = 240
    assert "120/240" in html


def test_invalid_size_falls_back_to_default(client, monkeypatch):
    """非法条数(不在 10/20/50/100 内)回落默认 50,不产生重定向。"""
    _install(monkeypatch, assigned=3, unassigned=120)
    resp = client.get(f"/session/{SID}/result?size=7&usize=0")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'class="size-btn active" href="?page=1&size=50&upage=1&usize=50"' in html
    assert "共 120 人 · 第 1 / 3 页" in html
