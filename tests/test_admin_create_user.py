# -*- coding: utf-8 -*-
"""POST /admin/users/create 与用户管理页「新增用户」模态框的测试。

覆盖:新路由(成功/邮箱已存在/用户表写库失败/参数校验/未配用户池)、
模板(新增按钮、居中模态结构、说明文案)、权限守卫(非 admin 被拒)。

运行方式(仓库根目录): .venv\\Scripts\\python.exe -m pytest tests/test_admin_create_user.py
"""

from __future__ import annotations

import os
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

from botocore.exceptions import ClientError  # noqa: E402

import web.app as web_app  # noqa: E402  (环境变量须先就位)


def _fake_auth_admin():
    """绕过 Cognito:注入一个 active 管理员身份。"""
    web_app.g.current_user = {
        "sub": "tester", "email": "tester@example.com",
        "role": "admin", "status": "active",
    }
    return None


def _client_error(code, message="boom"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "TestOp")


class _FakeCognito:
    """mock cognito-idp:记录 admin_create_user 调用,按需抛错。"""

    def __init__(self, *, sub="sub-new-001", error=None):
        self.sub = sub
        self.error = error
        self.calls = []

    def admin_create_user(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        attrs = []
        if self.sub is not None:
            attrs.append({"Name": "sub", "Value": self.sub})
        return {"User": {"Attributes": attrs}}


class _FakeUserTable:
    """mock 用户表:记录 put_item、支持 scan 渲染列表页,按需抛错。"""

    def __init__(self, *, error=None):
        self.error = error
        self.items = []

    def put_item(self, Item, **_kwargs):
        if self.error is not None:
            raise self.error
        self.items.append(Item)

    def scan(self, **_kwargs):
        return {"Items": list(self.items)}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(web_app, "_authenticate_request", _fake_auth_admin)
    web_app.app.config["TESTING"] = True
    return web_app.app.test_client()


def _wire(monkeypatch, cognito=None, table=None):
    cognito = cognito if cognito is not None else _FakeCognito()
    table = table if table is not None else _FakeUserTable()
    monkeypatch.setattr(web_app, "cognito_idp", cognito)
    monkeypatch.setattr(web_app, "user_table", table)
    return cognito, table


# ─── 新路由单元测试 ─────────────────────────────────────────────────────────

def test_create_user_success(client, monkeypatch):
    cognito, table = _wire(monkeypatch)
    resp = client.post("/admin/users/create", data={"email": "New@Example.com", "role": "admin"})
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "email": "new@example.com", "sub": "sub-new-001"}

    call = cognito.calls[0]
    assert call["Username"] == "new@example.com"  # 归一化为小写
    assert call["UserPoolId"] == web_app.COGNITO_USER_POOL_ID
    assert {a["Name"]: a["Value"] for a in call["UserAttributes"]} == {
        "email": "new@example.com", "email_verified": "true",
    }
    # AWS 枚举要求大写 EMAIL;小写会被服务端校验拒绝(线上实测报错)
    assert call["DesiredDeliveryMediums"] == ["EMAIL"]

    item = table.items[0]
    assert item["sub"] == "sub-new-001"
    assert item["email"] == "new@example.com"
    assert item["role"] == "admin"
    assert item["status"] == "active"  # 管理员显式添加无需待激活
    assert item["created_at"] and item["updated_at"]


def test_create_user_default_role_is_user(client, monkeypatch):
    _, table = _wire(monkeypatch)
    resp = client.post("/admin/users/create", data={"email": "plain@example.com"})
    assert resp.status_code == 200
    assert table.items[0]["role"] == "user"


def test_create_user_email_exists(client, monkeypatch):
    cognito, table = _wire(
        monkeypatch,
        cognito=_FakeCognito(error=_client_error("UsernameExistsException", "exists")),
    )
    resp = client.post("/admin/users/create", data={"email": "dup@example.com"})
    assert resp.status_code == 409
    body = resp.get_json()
    assert "已存在" in body["error"] and "dup@example.com" in body["error"]
    assert table.items == []  # 未写用户表


def test_create_user_table_write_fails(client, monkeypatch):
    _, table = _wire(
        monkeypatch,
        table=_FakeUserTable(error=_client_error("AccessDeniedException", "denied")),
    )
    resp = client.post("/admin/users/create", data={"email": "x@example.com"})
    assert resp.status_code == 502
    body = resp.get_json()
    # Cognito 已成功但写库失败:响应须如实说明两者状态
    assert "Cognito 用户已创建" in body["error"]
    assert "用户表写入失败" in body["error"]


def test_create_user_cognito_other_error(client, monkeypatch):
    _wire(monkeypatch, cognito=_FakeCognito(
        error=_client_error("InvalidParameterException", "bad param")))
    resp = client.post("/admin/users/create", data={"email": "x@example.com"})
    assert resp.status_code == 502
    assert "Cognito 创建用户失败" in resp.get_json()["error"]


def test_create_user_cognito_missing_sub(client, monkeypatch):
    _wire(monkeypatch, cognito=_FakeCognito(sub=None))
    resp = client.post("/admin/users/create", data={"email": "x@example.com"})
    assert resp.status_code == 502
    assert "sub" in resp.get_json()["error"]


def test_create_user_invalid_email(client, monkeypatch):
    cognito, _ = _wire(monkeypatch)
    resp = client.post("/admin/users/create", data={"email": "not-an-email"})
    assert resp.status_code == 400
    assert "邮箱格式无效" in resp.get_json()["error"]
    assert cognito.calls == []


def test_create_user_invalid_role(client, monkeypatch):
    cognito, _ = _wire(monkeypatch)
    resp = client.post("/admin/users/create", data={"email": "x@example.com", "role": "superuser"})
    assert resp.status_code == 400
    assert cognito.calls == []


def test_create_user_pool_not_configured(client, monkeypatch):
    _wire(monkeypatch)
    monkeypatch.setattr(web_app, "COGNITO_USER_POOL_ID", None)
    resp = client.post("/admin/users/create", data={"email": "x@example.com"})
    assert resp.status_code == 500
    assert "未配置 Cognito 用户池" in resp.get_json()["error"]


def test_create_user_params_validated_by_stubber(client, monkeypatch):
    """用 botocore Stubber 拦截入参:expected_params 与实参不一致即测试失败。

    背景:botocore 客户端不校验枚举取值(「email」这类小写要到 AWS 服务端才被拒),
    普通 mock 又照单全收——线上实测 DesiredDeliveryMediums=["email"] 因此漏过。
    Stubber 的 expected_params 逐一比对实参,任何漂移抛 StubAssertionError,
    且响应体按 cognito-idp 服务模型输出形状校验。
    """
    import boto3
    from botocore.stub import Stubber

    cognito = boto3.client(
        "cognito-idp", region_name="cn-north-1",
        aws_access_key_id="testing", aws_secret_access_key="testing",
    )
    stubber = Stubber(cognito)
    stubber.add_response(
        "admin_create_user",
        {"User": {
            "Username": "stub@example.com",
            "Attributes": [{"Name": "sub", "Value": "sub-stub-001"}],
            "Enabled": True,
            "UserStatus": "FORCE_CHANGE_PASSWORD",
        }},
        expected_params={
            "UserPoolId": web_app.COGNITO_USER_POOL_ID,
            "Username": "stub@example.com",
            "UserAttributes": [
                {"Name": "email", "Value": "stub@example.com"},
                {"Name": "email_verified", "Value": "true"},
            ],
            "DesiredDeliveryMediums": ["EMAIL"],
        },
    )
    stubber.activate()
    monkeypatch.setattr(web_app, "cognito_idp", cognito)
    table = _FakeUserTable()
    monkeypatch.setattr(web_app, "user_table", table)
    try:
        # 入参若与 expected_params 不符,Stubber 在路由内抛错,TESTING 模式上抛即红
        resp = client.post("/admin/users/create", data={"email": "stub@example.com"})
    finally:
        stubber.deactivate()
    assert resp.status_code == 200
    assert resp.get_json()["sub"] == "sub-stub-001"
    assert table.items[0]["sub"] == "sub-stub-001"
    stubber.assert_no_pending_responses()


# ─── 模板测试:按钮、模态结构、文案 ───────────────────────────────────────────

def test_users_page_copy_and_create_entry(client, monkeypatch):
    _wire(monkeypatch)
    resp = client.get("/admin/users")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    # 新说明文案,旧的「自助注册」表述已移除
    assert "新用户由管理员在下方创建" in html
    assert "自助注册" not in html
    # 新增用户入口
    assert "新增用户" in html
    assert "openCreateUserModal" in html


def test_users_page_modal_structure(client, monkeypatch):
    _wire(monkeypatch)
    html = client.get("/admin/users").data.decode("utf-8")
    # 复用居中模态组件:半透明遮罩 + 白卡片,点遮罩可关闭(base.html 提供)
    assert "modal-overlay" in html
    assert "if(event.target===this)closeModal()" in html
    # 模态字段:邮箱 + 角色(默认普通用户) + 邀请说明
    assert 'type="email" name="email" required' in html
    assert '<option value="user" selected>普通用户</option>' in html
    assert '<option value="admin">管理员</option>' in html
    assert "邀请邮件将发送到该邮箱，含临时密码，首次登录需改密" in html
    # 取消在左、主按钮在右;错误容器在框内
    assert html.index("取消") < html.index("创建并发送邀请")
    assert "createUserError" in html
    # 严禁浏览器原生弹窗
    assert "window.confirm(" not in html
    assert "window.prompt(" not in html


# ─── 权限守卫:非 admin 被拒 ─────────────────────────────────────────────────

def test_non_admin_rejected(monkeypatch):
    monkeypatch.setattr(web_app, "_decode_bearer_token", lambda: {"sub": "u-plain"})
    monkeypatch.setattr(web_app, "_ensure_user_record", lambda claims: {
        "sub": "u-plain", "email": "plain@example.com", "role": "user", "status": "active",
    })
    web_app.app.config["TESTING"] = True
    c = web_app.app.test_client()
    resp = c.post("/admin/users/create", data={"email": "x@example.com"})
    # 页面路由非管理员:flash 后重定向回首页,不执行创建
    assert resp.status_code == 302
    assert "/admin/users" not in resp.headers["Location"]


def test_pending_user_rejected(monkeypatch):
    monkeypatch.setattr(web_app, "_decode_bearer_token", lambda: {"sub": "u-pending"})
    monkeypatch.setattr(web_app, "_ensure_user_record", lambda claims: {
        "sub": "u-pending", "email": "p@example.com", "role": "user", "status": "pending",
    })
    web_app.app.config["TESTING"] = True
    c = web_app.app.test_client()
    resp = c.post("/admin/users/create", data={"email": "x@example.com"})
    assert resp.status_code == 403  # 待激活账号
