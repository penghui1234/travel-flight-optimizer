# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
CYTS 排班系统 Web 界面
Step Functions 编排后端，Flask 负责：
1. 上传 xlsx 文件 → 启动 Step Functions 执行
2. 展示提取进度
3. human-in-the-loop 约束/资源审核界面
4. 查看和下载求解结果
"""
import copy
import csv
import json
import math
import tempfile
import threading
import uuid
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from flask import Flask, render_template, request, redirect, url_for, flash, send_file, jsonify, g
try:
    import jwt
except ImportError:  # 本地未安装部署时依赖时，保留可编译性；生产包会固定安装 PyJWT。
    jwt = None
import sys, os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))  # 供 rule_platform 以顶层模块导入
from pipeline.resource_schema import ResourceValidationError, normalize_resources_document
from pipeline.preflight import (
    StaleConfirmationError,
    append_audit_event,
    confirm_issue,
    evaluate_preflight,
    invalidate_confirmations,
    new_confirmation_store,
)
from pipeline.rule_store import ProfileNotFoundError
from rule_platform import (
    FREEZE_ERRORS,
    adjudicated_deletions,
    frozen_entries_for_merge,
    get_rule_store,
    rule_platform_bp,
    safe_detect_conflicts,
)
import io
import re

# 加载部署配置：优先用环境变量（Lambda 场景），否则回退到 deploy/config.json（本地开发）
CONFIG = {}
REGION = os.environ.get("AWS_REGION") or os.environ.get("REGION")
BUCKET = os.environ.get("BUCKET")
SM_ARN = os.environ.get("STATE_MACHINE_ARN")
config_path = os.path.join(os.path.dirname(__file__), "..", "deploy", "config.json")
if not (REGION and BUCKET and SM_ARN):
    try:
        with open(config_path, encoding="utf-8") as f:
            CONFIG = json.load(f)
    except FileNotFoundError:
        raise RuntimeError(
            "缺少 deploy/config.json：真实环境配置已不入库，请复制 "
            "deploy/config.example.json 为 deploy/config.json 并填入真实值"
            "（或改用环境变量 AWS_REGION/BUCKET/STATE_MACHINE_ARN）"
        ) from None
    REGION = REGION or CONFIG["region"]
    BUCKET = BUCKET or CONFIG["bucket"]
    SM_ARN = SM_ARN or CONFIG["state_machine_arn"]
else:
    try:
        with open(config_path, encoding="utf-8") as f:
            CONFIG = json.load(f)
    except (OSError, json.JSONDecodeError):
        CONFIG = {}

USERS_TABLE = os.environ.get("USERS_TABLE") or CONFIG.get("users_table") or "cyts-users"
COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID") or CONFIG.get("cognito_user_pool_id")
COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID") or CONFIG.get("cognito_client_id")
COGNITO_REGION = os.environ.get("COGNITO_REGION") or CONFIG.get("region") or REGION
DEFAULT_ADMIN_EMAIL = (
    os.environ.get("DEFAULT_ADMIN_EMAIL")
    or CONFIG.get("default_admin_email")
    or ""
).strip().lower()
if not DEFAULT_ADMIN_EMAIL:
    raise RuntimeError("未配置默认管理员邮箱，请设置 DEFAULT_ADMIN_EMAIL")
COGNITO_ISSUER = (
    f"https://cognito-idp.{COGNITO_REGION}.amazonaws.com/{COGNITO_USER_POOL_ID}"
    if COGNITO_USER_POOL_ID else None
)
# 托管 UI 登录域（如 https://xxx.auth.ap-northeast-1.amazoncognito.com）与
# 站点对外地址：CloudFront→API Gateway 链路不转发浏览器 Host，
# 服务端拼登录跳转/回调地址必须以配置为准，不能取 request.host。
COGNITO_DOMAIN = (os.environ.get("COGNITO_DOMAIN") or CONFIG.get("cognito_domain", "")).rstrip("/")
WEB_ORIGIN = (os.environ.get("WEB_ORIGIN") or CONFIG.get("cloudfront_url", "")).rstrip("/")
AUTH_COOKIE_NAME = "cyts_token"
_PUBLIC_PATHS = frozenset({"/login", "/auth/callback", "/logout"})
# 返回 JSON 的 XHR 端点（非 /api/ 前缀）：鉴权失败/越权时必须给 JSON 错误，
# 302 跳登录页会让浏览器 fetch().json() 拿到 HTML 报「is not valid JSON」。
_XHR_JSON_PATH_RE = re.compile(r"^/session/[^/]+/adjust/(?:whatif|topup/whatif)$")

# 强制使用当前区域的标准 S3 虚拟主机端点和 SigV4，避免旧式
# s3-<region> 端点生成 SigV2 预签名 URL 后发生区域重定向。
s3 = boto3.client(
    "s3",
    region_name=REGION,
    endpoint_url=f"https://s3.{REGION}.amazonaws.com",
    config=Config(
        signature_version="s3v4",
        s3={"addressing_style": "virtual"},
    ),
)
sfn = boto3.client("stepfunctions", region_name=REGION)
dynamodb = boto3.resource("dynamodb", region_name=REGION)
user_table = dynamodb.Table(USERS_TABLE)
cognito_idp = boto3.client("cognito-idp", region_name=COGNITO_REGION)

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or os.urandom(32)
app.register_blueprint(rule_platform_bp)
_JWKS_CACHE = None
_JWKS_CACHE_EXPIRES = 0


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _load_s3_json(key):
    """Load and JSON-parse an S3 object. Returns None if not found.

    产物损坏(非法 JSON)同样按 None 降级,与首页 _list_sessions 的容错对齐,
    详情页/结果页/API 不再因损坏 solve_result.json 抛 500(2026-12-30 审查应修)。
    """
    try:
        body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        data = json.loads(body)
        if isinstance(data, str):
            data = json.loads(data)
        return data
    except (ClientError, json.JSONDecodeError):
        return None


# ── 列表读路径的进程内缓存(30s TTL) ──────────────────────────────────────────
# 工作台/任务入口每渲染一次要对每个会话做 meta 读取 + describe_execution +
# 最多 3 次产物探测,任务一多就是几十次串行调用(实测 1.2~1.6s)。
# 热实例缓存后 30s 内重复渲染接近零成本;仅列表/派生状态读路径使用,
# 详情页与审核流仍走实时读取,状态延迟最多 30s(可接受)。
_JSON_CACHE: dict = {}
_EXEC_CACHE: dict = {}
_READ_CACHE_TTL = 30.0


def _load_s3_json_cached(key):
    now = time.time()
    hit = _JSON_CACHE.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = _load_s3_json(key)
    _JSON_CACHE[key] = (now + _READ_CACHE_TTL, value)
    return value


def _exec_status_cached(arn):
    if not arn:
        return ""
    now = time.time()
    hit = _EXEC_CACHE.get(arn)
    if hit and hit[0] > now:
        return hit[1]
    value = _get_execution_status(arn)
    _EXEC_CACHE[arn] = (now + _READ_CACHE_TTL, value)
    return value


def _clear_read_caches():
    """测试用:清空列表读路径的两个进程内缓存。"""
    _JSON_CACHE.clear()
    _EXEC_CACHE.clear()


def _put_s3_json(key, data):
    s3.put_object(Bucket=BUCKET, Key=key,
                  Body=json.dumps(data, ensure_ascii=False, indent=2),
                  ContentType="application/json")


def _preflight_state(sid):
    """读取预检报告与确认记录;无报告(旧格式)返回 None。"""
    report = _load_s3_json(f"sessions/{sid}/preflight_report.json")
    if not report:
        return None
    store = _load_s3_json(f"sessions/{sid}/preflight_confirmations.json")
    if not store:
        store = new_confirmation_store(report.get("file_version", ""))
    state = evaluate_preflight(report, store)
    state["report"] = report
    return state


def _preflight_block(sid):
    """服务端门禁:返回未解除的预检状态;可求解/旧格式返回 None。"""
    state = _preflight_state(sid)
    if state and not state["can_solve"]:
        return state
    return None


def _preflight_gate(sid):
    """Web 规则/资源/求解入口门禁:阻断项、缺价模式、转机时间差异均须解除。"""
    state = _preflight_state(sid)
    if state and not state["gate_can_pass"]:
        return state
    return None


def _preflight_gate_message(state):
    """面向审核人员的中文阻断原因,不只返回问题代码。"""
    reasons = state.get("gate_reasons") or [
        f"{item.get('message', item.get('code'))}"
        f"（处理：{item.get('resolution', '请确认或补充数据')}）"
        for item in state.get("gate_issues", [])
    ]
    return "预检未通过，不能继续：" + "；".join(reasons)


def _execution_config_for_session(sid):
    """读取服务端生成的条件执行配置;不信任客户端自带的跳过声明。"""
    config = _load_s3_json(f"sessions/{sid}/execution_config.json")
    return config if isinstance(config, dict) else None


def _person_required_fields_for_session(sid):
    config = _execution_config_for_session(sid) or {}
    if config.get("household_mode") == "skip_missing_data":
        return ("可乘坐舱位", "属地城市", "城市群", "身份")
    return None


def _attach_execution_config(sid, document):
    config = _execution_config_for_session(sid)
    if config is not None:
        document["execution_config"] = config
    return document


def _append_preflight_audit(sid, event):
    """确认/失效审计写入会话产物 preflight_audit.json。"""
    log = _load_s3_json(f"sessions/{sid}/preflight_audit.json")
    log = append_audit_event(log, event)
    _put_s3_json(f"sessions/{sid}/preflight_audit.json", log)
    return log


def _ensure_current_confirmation_store(sid, report, store, *, actor):
    """确认前确保存储属于当前文件版本;旧版本确认作废并保留审计。"""
    if store and store.get("file_version") == report.get("file_version"):
        return store, False
    store = invalidate_confirmations(
        store,
        str(report.get("file_version") or ""),
        reason="重新上传航班文件,旧确认已失效",
        invalidated_by=actor,
    )
    _put_s3_json(f"sessions/{sid}/preflight_confirmations.json", store)
    if store.get("audit"):
        _append_preflight_audit(sid, store["audit"][-1])
    return store, True


def _is_itinerary_resources(resources):
    """新格式统一资源含 leg/行程;旧格式没有这些字段。"""
    if not isinstance(resources, dict):
        return False
    payload = resources.get("resources", resources)
    if payload.get("leg"):
        return True
    for flight in payload.get("flight", []) or []:
        attrs = flight.get("attrs", flight) or {}
        if attrs.get("行程类型") == "itinerary" or attrs.get("leg_ids"):
            return True
    return False


def _itinerary_resource_view(resources, preflight=None):
    """把新格式 leg/flight/flight_pair 投影为页面方案分组;旧格式返回空视图。"""
    empty = {"is_itinerary": False, "ports": [], "counts": {}}
    if not _is_itinerary_resources(resources):
        return empty
    payload = resources.get("resources", resources)
    legs = {
        str(item.get("id")): (item.get("attrs") or {})
        for item in payload.get("leg", []) or []
    }
    flights = {
        str(item.get("id")): (item.get("attrs") or {})
        for item in payload.get("flight", []) or []
    }
    issues = (preflight or {}).get("issues", []) or []
    ports = []
    port_index = {}

    def _leg_rows(flight_id):
        attrs = flights.get(str(flight_id), {})
        rows = []
        for leg_id in attrs.get("leg_ids", []) or []:
            leg = legs.get(str(leg_id), {})
            rows.append({
                "id": leg_id,
                "flight_no": leg.get("航班号") or leg_id,
                "date": leg.get("日期") or "",
                "origin": leg.get("出发") or leg.get("归一化出发") or "",
                "destination": leg.get("到达") or leg.get("归一化到达") or "",
                "dep": leg.get("起飞") or leg.get("起飞时间") or "",
                "arr": leg.get("抵达") or leg.get("到达时间") or "",
                "transfer": leg.get("转机时间") or "",
                "airline": leg.get("航空公司") or leg.get("航司") or "",
                "capacities": leg.get("总机位") or {},
                "source_row": leg.get("来源行") or "",
                "origin_terminal": leg.get("出发航站楼") or "",
                "destination_terminal": leg.get("到达航站楼") or "",
            })
        return rows, attrs

    for pair in payload.get("flight_pair", []) or []:
        attrs = pair.get("attrs") or {}
        port = attrs.get("口岸") or pair.get("口岸") or "未标注口岸"
        plan_index = attrs.get("方案序号", pair.get("方案序号", ""))
        outbound_id = attrs.get("outbound") or pair.get("outbound") or ""
        return_id = attrs.get("return") or pair.get("return") or ""
        outbound, outbound_attrs = _leg_rows(outbound_id)
        returning, return_attrs = _leg_rows(return_id)
        plan = {
            "pair_id": pair.get("id", ""),
            "index": plan_index,
            "port": port,
            "airlines": attrs.get("航空公司") or "",
            "reserved": attrs.get("已预订团位") or {},
            "extra": attrs.get("计划追加机位") or {},
            "remark": attrs.get("备注") or "",
            "source_rows": attrs.get("来源行") or [],
            "outbound_id": outbound_id,
            "return_id": return_id,
            "outbound": outbound,
            "return": returning,
            "outbound_summary": outbound_attrs,
            "return_summary": return_attrs,
            "issues": [
                issue for issue in issues
                if (issue.get("evidence") or {}).get("port") == port
                and (issue.get("evidence") or {}).get("plan_index") == plan_index
            ],
        }
        if port not in port_index:
            port_index[port] = len(ports)
            ports.append({"port": port, "plans": []})
        ports[port_index[port]]["plans"].append(plan)

    return {
        "is_itinerary": True,
        "ports": ports,
        "counts": {
            "legs": len(legs),
            "itineraries": len(flights),
            "pairs": len(payload.get("flight_pair", []) or []),
            "ports": len(ports),
        },
    }


def _load_itinerary_resources(sid):
    """读取新格式统一资源:优先已审核 resources.json,否则用提取产物。"""
    approved = _load_s3_json(f"sessions/{sid}/resources.json")
    if _is_itinerary_resources(approved):
        return approved
    flights = _load_s3_json(f"sessions/{sid}/flights_llm.json")
    if isinstance(flights, dict):
        candidate = {
            "version": 2,
            "resources": {
                "leg": flights.get("legs", []) or [],
                "flight": flights.get("flights", []) or [],
                "flight_pair": flights.get("flight_pairs", []) or [],
            },
        }
        if _is_itinerary_resources(candidate):
            return candidate
    return {}


def _get_execution_status(execution_arn):
    try:
        r = sfn.describe_execution(executionArn=execution_arn)
        return r["status"]
    except Exception:
        return "UNKNOWN"


def _auth_error(message="请先登录", status=401, code="unauthorized"):
    return jsonify({"error": message, "code": code}), status


def _load_cognito_jwks():
    global _JWKS_CACHE, _JWKS_CACHE_EXPIRES
    if _JWKS_CACHE and time.time() < _JWKS_CACHE_EXPIRES:
        return _JWKS_CACHE
    if not COGNITO_ISSUER:
        raise RuntimeError("未配置 Cognito User Pool")
    with urllib.request.urlopen(
        f"{COGNITO_ISSUER}/.well-known/jwks.json", timeout=5
    ) as response:
        data = json.loads(response.read().decode("utf-8"))
    _JWKS_CACHE = data.get("keys", [])
    _JWKS_CACHE_EXPIRES = time.time() + 3600
    return _JWKS_CACHE


def _decode_bearer_token():
    if jwt is None:
        raise RuntimeError("生产 Web Lambda 未安装 JWT 验证依赖")
    if not COGNITO_USER_POOL_ID or not COGNITO_CLIENT_ID or not COGNITO_ISSUER:
        raise RuntimeError("未配置 Cognito User Pool、Client 或 Issuer")
    authorization = request.headers.get("Authorization", "")
    if authorization.startswith("Bearer "):
        token = authorization[7:].strip()
    else:
        # 服务端页面（浏览器直接导航）无法附 Authorization 头，
        # 登录态由 /auth/callback 写入的 HttpOnly Cookie 携带。
        token = request.cookies.get(AUTH_COOKIE_NAME, "")
    if not token:
        raise ValueError("缺少 Bearer token")
    header = jwt.get_unverified_header(token)
    key = next((item for item in _load_cognito_jwks() if item.get("kid") == header.get("kid")), None)
    if not key:
        raise ValueError("无法找到 JWT 签名密钥")
    public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(key))
    claims = jwt.decode(
        token,
        public_key,
        algorithms=["RS256"],
        issuer=COGNITO_ISSUER,
        options={"verify_aud": False},
    )
    token_use = claims.get("token_use")
    if token_use == "id":
        if claims.get("aud") != COGNITO_CLIENT_ID:
            raise ValueError("JWT audience 无效")
    elif token_use == "access":
        if claims.get("client_id") != COGNITO_CLIENT_ID:
            raise ValueError("JWT client_id 无效")
    else:
        raise ValueError("JWT token_use 无效")
    if not claims.get("sub"):
        raise ValueError("JWT 缺少用户标识")
    return claims


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _load_user_record(sub):
    response = user_table.get_item(Key={"sub": sub}, ConsistentRead=True)
    return response.get("Item")


def _ensure_user_record(claims):
    sub = claims["sub"]
    email = str(claims.get("email") or "").strip().lower()
    email_verified = claims.get("email_verified") is True or str(
        claims.get("email_verified", "")
    ).lower() == "true"
    record = _load_user_record(sub)
    if record is None:
        is_default_admin = email == DEFAULT_ADMIN_EMAIL and email_verified
        record = {
            "sub": sub,
            "email": email,
            "status": "active" if is_default_admin else "pending",
            "role": "admin" if is_default_admin else "user",
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        try:
            user_table.put_item(
                Item=record,
                ConditionExpression="attribute_not_exists(#sub)",
                ExpressionAttributeNames={"#sub": "sub"},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            record = _load_user_record(sub)
    elif email == DEFAULT_ADMIN_EMAIL and email_verified and (
        record.get("status") != "active" or record.get("role") != "admin"
    ):
        user_table.update_item(
            Key={"sub": sub},
            UpdateExpression="SET #status = :active, #role = :admin, updated_at = :now",
            ExpressionAttributeNames={"#status": "status", "#role": "role"},
            ExpressionAttributeValues={":active": "active", ":admin": "admin", ":now": _now_iso()},
        )
        record = _load_user_record(sub)
    if not record:
        raise RuntimeError("无法建立用户审批记录")
    return record


def _is_admin(user):
    return bool(user and user.get("role") == "admin" and user.get("status") == "active")


def _session_is_allowed(meta, user):
    return bool(meta and user and (
        _is_admin(user) or meta.get("owner_sub") == user.get("sub")
    ))


def _list_user_records():
    records = []
    kwargs = {}
    while True:
        response = user_table.scan(**kwargs)
        records.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return sorted(records, key=lambda item: (item.get("status", ""), item.get("email", "")))


def _require_session_access(sid):
    if not _SESSION_ID_RE.fullmatch(sid):
        return None
    meta = _load_s3_json(f"sessions/{sid}/meta.json")
    return meta if _session_is_allowed(meta, g.get("current_user")) else None


def _authenticate_request():
    if request.method == "OPTIONS" or request.path.startswith("/static/"):
        return None
    if request.path in _PUBLIC_PATHS:
        return None
    # JSON 端点（/api/ 与返回 JSON 的 XHR 路由）鉴权失败一律给 JSON 错误;
    # 页面请求才 302/渲染 HTML。
    is_json_endpoint = request.path.startswith("/api/") or bool(
        _XHR_JSON_PATH_RE.match(request.path)
    )
    try:
        claims = _decode_bearer_token()
        user = _ensure_user_record(claims)
    except Exception as exc:
        # Do not expose token/JWKS internals to the browser.
        print(f"[AUTH] request rejected: {type(exc).__name__}: {exc}")
        if not is_json_endpoint:
            # 页面请求未登录/登录过期 → 引导到托管 UI 登录
            return redirect(url_for("login"))
        return _auth_error("登录状态无效，请重新登录", 401, "unauthorized")
    g.current_user = {**user, "claims": claims}

    # /api/auth/me is intentionally available to pending users so the UI can
    # explain why access is blocked instead of treating approval as a login error.
    if request.path != "/api/auth/me" and user.get("status") != "active":
        if is_json_endpoint:
            return _auth_error("账号正在等待管理员激活", 403, "account_pending")
        return render_template("account_pending.html", user=user), 403
    if (request.path.startswith("/api/admin/") or request.path.startswith("/admin/")) \
            and not _is_admin(user):
        if is_json_endpoint:
            return _auth_error("仅管理员可以执行此操作", 403, "admin_required")
        flash("仅管理员可以访问该页面", "error")
        return redirect(url_for("index"))

    session_match = re.match(r"^/(?:api/)?(?:session|status)/([^/]+)", request.path)
    if session_match and not _require_session_access(session_match.group(1)):
        if is_json_endpoint:
            return _auth_error("任务不存在或无权访问", 404, "not_found")
        return redirect(url_for("index"))
    return None


@app.before_request
def _before_request_auth():
    return _authenticate_request()


def _get_failure_info(sid, meta):
    failure = _load_s3_json(f"sessions/{sid}/failure.json")
    if isinstance(failure, dict) and failure.get("message"):
        return failure
    try:
        execution = sfn.describe_execution(
            executionArn=meta.get("execution_arn", "")
        )
        if execution.get("status") == "FAILED":
            error = execution.get("error") or "未知错误"
            cause = execution.get("cause") or "未提供失败原因"
            return {"step": "工作流", "message": f"{error}: {cause}"}
    except Exception:
        pass
    return None


def _derive_step(sid, meta, *, loader=None, exec_status=None):
    """根据 S3 文件 + Step Functions 状态推断 session 的真实步骤。

    meta.json 的 step 字段不可靠（Step Functions 直接写 solution.csv，
    不回写 meta），所以以实际产物文件 + 执行状态为准。首页和 session 详情页共用。
    loader/exec_status 可注入缓存版(列表页);缺省实时读取(详情页/审核流)。
    """
    loader = loader or _load_s3_json
    exec_status = exec_status or _get_execution_status
    if exec_status(meta.get("execution_arn", "")) == "FAILED":
        return "failed"
    step = meta.get("step", "extracting")
    # 用户已点「结束流程」→ 终态（即使 solve_result 仍在）
    if step == "finished":
        return "finished"
    # 审核文件优先于 solve_result：循环回到审核时，新 review 文件出现即代表回到审核步
    if loader(f"sessions/{sid}/review_resources.json"):
        return "review_resources"
    if loader(f"sessions/{sid}/review_constraints.json"):
        return "review_constraints"
    if loader(f"sessions/{sid}/solve_result.json"):
        return "done"
    return step


def _list_sessions(user=None):
    """列出当前用户可见的 session；管理员可查看全部任务。

    每会话的 meta 读取/执行状态/产物探测并行化 + 30s 读缓存:
    任务数较多时从「串行之和」降为「并行最大」(实测首页 1.2~1.6s → 约 300ms)。
    """
    resp = s3.list_objects_v2(Bucket=BUCKET, Prefix="sessions/", Delimiter="/")
    sids = [
        prefix_obj["Prefix"].rstrip("/").split("/")[-1]
        for prefix_obj in resp.get("CommonPrefixes", [])
    ]

    def _load_one(sid):
        meta = _load_s3_json_cached(f"sessions/{sid}/meta.json")
        if not meta or (user is not None and not _session_is_allowed(meta, user)):
            return None
        try:
            meta["step"] = _derive_step(
                sid, meta, loader=_load_s3_json_cached, exec_status=_exec_status_cached,
            )
        except (ValueError, TypeError) as exc:
            # 单个任务的结果产物损坏时只降级该任务，不能拖垮整个工作台。
            app.logger.warning("session %s result artifact unreadable: %s", sid, exc)
            meta["step"] = "failed"
            meta["artifact_error"] = "结果产物无法解析"
        return meta

    sessions = []
    if sids:
        with ThreadPoolExecutor(max_workers=min(8, len(sids))) as pool:
            for meta in pool.map(_load_one, sids):
                if meta:
                    sessions.append(meta)
    sessions.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return sessions


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _delete_session_objects(sid):
    """Delete every object under one validated session prefix."""
    if not _SESSION_ID_RE.fullmatch(sid):
        raise ValueError("无效的任务编号")

    prefix = f"sessions/{sid}/"
    paginator = s3.get_paginator("list_objects_v2")
    deleted = 0
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        for start in range(0, len(objects), 1000):
            batch = objects[start:start + 1000]
            if not batch:
                continue
            result = s3.delete_objects(
                Bucket=BUCKET,
                Delete={"Objects": batch, "Quiet": True},
            )
            errors = result.get("Errors", [])
            if errors:
                raise RuntimeError(f"S3 删除失败：{errors[0].get('Key', '')}")
            deleted += len(batch)
    return deleted


# ─── Routes ───────────────────────────────────────────────────────────────────

# ── Cognito 托管 UI 登录：浏览器页面用 HttpOnly Cookie 携带访问令牌 ────────────
# /login → 托管 UI 授权页；/auth/callback 用授权码换令牌并写 Cookie；
# /logout 清 Cookie 并跳转托管 UI 注销（否则 Cognito 侧会话会让 /login 自动重登）。

def _web_origin():
    return WEB_ORIGIN or request.host_url.rstrip("/")


@app.route("/login")
def login():
    if not (COGNITO_DOMAIN and COGNITO_CLIENT_ID):
        return _auth_error("认证服务尚未配置，请联系系统管理员", 503, "auth_not_configured")
    params = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": COGNITO_CLIENT_ID,
        "redirect_uri": f"{_web_origin()}/auth/callback",
        "scope": "openid email profile",
        # Managed Login 文案语言由 lang 参数驱动(Accept-Language 不生效),
        # 登录页固定以中文展示
        "lang": "zh-CN",
    })
    return redirect(f"{COGNITO_DOMAIN}/oauth2/authorize?{params}")


@app.route("/auth/callback")
def auth_callback():
    code = request.args.get("code", "")
    if not code or not COGNITO_DOMAIN:
        flash("登录失败：未获得授权码", "error")
        return redirect(url_for("login"))
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "client_id": COGNITO_CLIENT_ID,
        "code": code,
        "redirect_uri": f"{_web_origin()}/auth/callback",
    }).encode()
    token_req = urllib.request.Request(
        f"{COGNITO_DOMAIN}/oauth2/token", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(token_req, timeout=10) as resp:
            tokens = json.loads(resp.read().decode())
    except Exception as exc:
        print(f"[AUTH] 授权码交换失败: {type(exc).__name__}: {exc}")
        flash("登录失败：授权码交换被拒绝，请重试", "error")
        return redirect(url_for("login"))
    response = redirect(url_for("index"))
    # 页面链路存 ID token:带 email/email_verified 等身份 claims(access token 没有),
    # 供 _ensure_user_record 建档与页面展示;aud 校验与 access token 等价。
    response.set_cookie(
        AUTH_COOKIE_NAME, tokens["id_token"],
        max_age=int(tokens.get("expires_in", 3600)),
        httponly=True, secure=True, samesite="Lax", path="/",
    )
    return response


@app.route("/logout")
def logout():
    if COGNITO_DOMAIN and COGNITO_CLIENT_ID:
        target = f"{COGNITO_DOMAIN}/logout?" + urllib.parse.urlencode({
            "client_id": COGNITO_CLIENT_ID,
            "logout_uri": f"{_web_origin()}/login",
        })
    else:
        target = url_for("login")
    response = redirect(target)
    response.delete_cookie(AUTH_COOKIE_NAME, path="/")
    return response


@app.context_processor
def _inject_nav_badge():
    """侧边导航「审核中心」待办角标:待审核(含待复核)规则数。

    存储不可用时静默为 0,不影响页面主流程。
    """
    pending = 0
    try:
        if getattr(g, "current_user", None):
            pending = len(get_rule_store().list_rules(status="pending"))
    except Exception:
        pending = 0
    return {"nav_review_pending": pending}


@app.route("/")
def index():
    sessions = _list_sessions(g.current_user)
    try:
        profiles = get_rule_store().list_profiles()
    except Exception:
        profiles = []  # 规则存储不可用时档案下拉为空，不影响工作台主流程
    return render_template("index.html", sessions=sessions, profiles=profiles)


@app.route("/upload", methods=["POST"])
def upload():
    rules_file = request.files.get("rules")
    hb_file = request.files.get("hb")
    if not rules_file or not hb_file:
        flash("请同时上传规则表和航班表", "error")
        return redirect(url_for("index"))

    # 规则配置档案(原型工作台「规则配置档案」选择):选用后按档案冻结本任务的常驻规则
    profile = (request.form.get("profile") or "").strip()
    if profile:
        try:
            get_rule_store().get_profile(profile)
        except ProfileNotFoundError:
            flash(f"规则配置档案不存在：{profile}", "error")
            return redirect(url_for("index"))

    sid = uuid.uuid4().hex[:12]

    # 上传 xlsx 到 S3
    s3.upload_fileobj(rules_file, BUCKET, f"sessions/{sid}/rules.xlsx")
    s3.upload_fileobj(hb_file, BUCKET, f"sessions/{sid}/hb.xlsx")

    # 启动 Step Functions
    exec_resp = sfn.start_execution(
        stateMachineArn=SM_ARN,
        name=f"cyts-{sid}",
        input=json.dumps({"session_id": sid}),
    )
    execution_arn = exec_resp["executionArn"]

    # 保存 meta
    meta = {
        "session_id": sid,
        "owner_sub": g.current_user["sub"],
        "owner_email": g.current_user.get("email", ""),
        "execution_arn": execution_arn,
        "step": "extracting",
        "created_at": exec_resp["startDate"].isoformat(),
    }
    if profile:
        meta["profile"] = profile
    _put_s3_json(f"sessions/{sid}/meta.json", meta)

    flash("任务已创建，正在准备数据（约 30 秒）…", "info")
    return redirect(url_for("session_status", sid=sid))


@app.route("/task")
def task_entry():
    """侧边导航「任务流程」入口:跳到最近一个未结束的任务,没有则回工作台。

    未结束 = 非 finished/failed/aborted;done(待确认结果)仍需用户处理,视为未结束。
    会话列表按创建时间倒序,第一个未结束即最近任务。
    """
    for session in _list_sessions(g.current_user):
        if session.get("step") not in ("finished", "failed", "aborted"):
            return redirect(url_for("session_status", sid=session["session_id"]))
    flash("暂无进行中的任务，请在工作台新建任务", "info")
    return redirect(url_for("index"))


@app.route("/session/<sid>")
def session_status(sid):
    meta = _load_s3_json(f"sessions/{sid}/meta.json")
    if not meta:
        flash("任务不存在", "error")
        return redirect(url_for("index"))

    exec_status = _get_execution_status(meta.get("execution_arn", ""))
    step = _derive_step(sid, meta)
    failure = _get_failure_info(sid, meta)

    return render_template("session.html",
                           meta=meta,
                           exec_status=exec_status,
                           step=step,
                           sid=sid,
                           failure=failure,
                           active_page="task")


@app.route("/session/<sid>/delete", methods=["POST"])
def delete_session(sid):
    """Stop a running execution and delete only this session's S3 objects."""
    if not _SESSION_ID_RE.fullmatch(sid):
        flash("任务编号无效", "error")
        return redirect(url_for("index"))

    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    execution_arn = meta.get("execution_arn")
    if execution_arn and _get_execution_status(execution_arn) == "RUNNING":
        try:
            sfn.stop_execution(
                executionArn=execution_arn,
                cause="用户删除历史任务",
            )
        except ClientError as exc:
            flash(f"停止任务失败，未删除数据：{exc.response.get('Error', {}).get('Code', 'AWS错误')}", "error")
            return redirect(url_for("index"))

    try:
        deleted = _delete_session_objects(sid)
    except (ClientError, ValueError, RuntimeError) as exc:
        flash(f"删除任务失败：{exc}", "error")
        return redirect(url_for("index"))

    flash(f"任务 {sid} 已删除，共清理 {deleted} 个文件", "success")
    return redirect(url_for("index"))


def _frozen_rules_for_session(sid, meta):
    """任务冻结层:优先读创建时物化的 ruleset_frozen.json;否则按 meta.profile 实时冻结。

    返回 (冻结规则列表, 错误信息或 None)。档案已删除按空冻结层处理;
    模板失效/槽位非法等按设计绝不静默丢弃,转为页面红色横幅。
    """
    frozen_doc = _load_s3_json(f"sessions/{sid}/ruleset_frozen.json")
    if isinstance(frozen_doc, list):
        return frozen_doc, None
    profile = (meta or {}).get("profile")
    if not profile:
        return [], None
    try:
        return get_rule_store().freeze_ruleset(profile), None
    except ProfileNotFoundError:
        return [], f"任务选用的档案「{profile}」已被删除,本任务不含常驻规则"
    except FREEZE_ERRORS as exc:
        return [], f"规则库冻结层渲染失败(请到「规则管理」处理失效模板):{exc}"


# 约束审核表单的行数上限:真实规则数十条,2000 已远超合理范围,
# 仅用于钳制客户端伪造的超大 constraint_count(2026-12-30 审查建议-5)。
_MAX_CONSTRAINT_ROWS = 2000


@app.route("/session/<sid>/review/constraints", methods=["GET", "POST"])
def review_constraints(sid):
    """人工审核约束：展示 LLM 提取结果 + 规则库已生效规则(冻结层)，允许表格编辑后提交。"""
    review = _load_s3_json(f"sessions/{sid}/review_constraints.json")
    if not review:
        flash("规则数据尚未就绪，请稍后刷新", "error")
        return redirect(url_for("session_status", sid=sid))

    preflight = _preflight_state(sid)
    itinerary_view = _itinerary_resource_view(
        _load_itinerary_resources(sid), preflight
    )

    # 循环重审时优先展示已审核结果；首轮优先使用独立 Validator 的结果。
    approved = _load_s3_json(f"sessions/{sid}/constraints.json")
    validated = _load_s3_json(f"sessions/{sid}/constraints_validated.json")
    llm_constraints = approved or validated or _load_s3_json(f"sessions/{sid}/constraints_llm.json") or {}
    if approved and not llm_constraints.get("validation") and isinstance(validated, dict):
        llm_constraints = dict(llm_constraints)
        llm_constraints["validation"] = validated.get("validation", {})

    # 处理不同的约束数据格式
    constraints = llm_constraints.get("constraints", [])

    # 如果 constraints 为空，尝试从嵌套格式中提取
    if not constraints:
        extracted = []

        # 提取核心约束
        core = llm_constraints.get("核心约束", {})
        for name, details in core.items():
            extracted.append({
                "category": name,
                "description": details.get("规则描述", ""),
                "kind": "hard",
                "weight": 100
            })

        # 提取特殊规则
        special = llm_constraints.get("特殊规则", [])
        for rule in special:
            if isinstance(rule, dict):
                priority = rule.get("优先级", "中")
                kind = "hard" if priority == "高" else "soft"
                weight = 100 if priority == "高" else 50
                extracted.append({
                    "category": "特殊规则",
                    "description": rule.get("规则", ""),
                    "kind": kind,
                    "weight": weight
                })

        constraints = extracted

    # ── 阶段 1b:合并规则库已生效规则(冻结层),来源标签区分;冲突处人工裁决 ──
    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    frozen_rules, frozen_error = _frozen_rules_for_session(sid, meta)
    conflicts = safe_detect_conflicts(frozen_rules, constraints) if frozen_rules else []
    extracted_count = len(constraints)
    merged = list(constraints) + frozen_entries_for_merge(frozen_rules)

    if request.method == "POST":
        gate = _preflight_gate(sid)
        if gate:
            message = _preflight_gate_message(gate)
            flash(message, "error")
            return render_template(
                "review_constraints.html",
                sid=sid,
                constraints=merged,
                constraints_json=json.dumps(
                    llm_constraints, ensure_ascii=False, indent=2
                ),
                validation=llm_constraints.get("validation", {}),
                conflicts=conflicts,
                frozen_error=frozen_error,
                preflight=gate,
                gate_message=message,
                itinerary_view=itinerary_view,
                max_ratio_pct=_current_capacity_ratio_pct(merged) or _MAX_RATIO_PCT_DEFAULT,
                active_page="task",
            )
        # 从表格提交的数据重建约束 JSON（支持删除 + 启用/禁用 + 软约束权重）
        try:
            count = int(request.form.get("constraint_count", 0))
        except (TypeError, ValueError):
            return _auth_error(
                "constraint_count 必须是整数", 400, "invalid_constraint_count"
            )
        # 行数由客户端表单控制,钳制上限,防止伪造的超大 count 拖慢服务端
        # (2026-12-30 审查建议-5)。
        count = max(0, min(count, _MAX_CONSTRAINT_ROWS))
        # 冲突裁决:「采用档案版本」删提取层行,「采用规则表版本」删冻结层行;只影响本任务。
        adjudicated = adjudicated_deletions(request.form, conflicts, extracted_count, merged)
        edited_constraints = []

        for i in range(count):
            # 跳过被删除的约束
            if request.form.get(f"deleted_{i}", "0") == "1" or i in adjudicated:
                continue
            try:
                weight = int(request.form.get(f"weight_{i}", 1))
            except (TypeError, ValueError):
                return _auth_error(
                    f"第 {i + 1} 条规则的权重必须是整数", 400, "invalid_weight"
                )
            c = {
                "id": request.form.get(f"id_{i}", ""),
                "type": request.form.get(f"type_{i}", ""),
                "description": request.form.get(f"description_{i}", ""),
                "kind": request.form.get(f"kind_{i}", "hard"),
                "weight": weight,
                "source": request.form.get(f"source_{i}", ""),
                # 页面只编辑展示字段，保留 Validator 生成的类型参数。
                "params": merged[i].get("params", {}) if i < len(merged) else {},
                # 复选框未勾选时表单不提交该字段 → enabled=False
                "enabled": request.form.get(f"enabled_{i}", "") == "1",
            }
            edited_constraints.append(c)

        # 未适配规则(提取/校验存疑:confidence=low 或 validation_note)连同最终处置落盘,
        # 供结果页「需人工处理」清单展示;每轮审核重写,避免旧清单残留。
        manual = []
        for i in range(count):
            if i >= len(merged):
                continue
            src_params = merged[i].get("params", {}) or {}
            if src_params.get("confidence") != "low" and not src_params.get("validation_note"):
                continue
            removed = (
                request.form.get(f"deleted_{i}", "0") == "1"
                or i in adjudicated
                or request.form.get(f"enabled_{i}", "") != "1"
            )
            manual.append({
                "id": request.form.get(f"id_{i}", "") or merged[i].get("id", ""),
                "description": request.form.get(f"description_{i}", "")
                               or merged[i].get("description", ""),
                "source": merged[i].get("source", ""),
                "note": src_params.get("validation_note") or "提取置信度低，按近似语义映射",
                "disposition": "未参与求解" if removed else "近似执行",
            })
        _put_s3_json(f"sessions/{sid}/manual_followups.json", {"version": 1, "rules": manual})

        # 全局参数:客座率上限(50-100 整数;留空不改动,2026-12-30 拍板)。
        # 写入 CAPACITY_RATIO 规则 params(compiler 已读 params.max_ratio,求解器不改);
        # 任务缺该规则则注入一条硬规则。
        ratio_raw = (request.form.get("max_ratio_pct") or "").strip()
        if ratio_raw:
            try:
                ratio_pct = int(ratio_raw)
            except ValueError:
                return _auth_error(
                    "客座率上限必须是整数", 400, "invalid_max_ratio"
                )
            if not (_MAX_RATIO_PCT_MIN <= ratio_pct <= _MAX_RATIO_PCT_MAX):
                return _auth_error(
                    f"客座率上限必须是 {_MAX_RATIO_PCT_MIN}-{_MAX_RATIO_PCT_MAX} 的整数",
                    400, "invalid_max_ratio",
                )
            edited_constraints, _ratio_changes = _apply_max_ratio_to_constraints(
                edited_constraints, ratio_pct
            )

        parsed = {
            "version": llm_constraints.get("version", 1),
            "constraints": edited_constraints,
            "validation": llm_constraints.get("validation", {}),
        }

        # 检查是否是测试 token
        task_token = review["task_token"]
        if task_token.startswith("fake-"):
            # 测试模式：规则是最后一道审核，模拟进入求解。
            flash("规则已保存", "success")
            _put_s3_json(f"sessions/{sid}/constraints.json", parsed)
            _put_s3_json(f"sessions/{sid}/solve_result.json", {
                "status": "TEST_MODE",
                "message": "测试模式：未实际运行求解器",
                "num_assigned": 0,
                "convenience_score": 0,
                "cost_score": 0,
            })
            meta["step"] = "done"
        else:
            # 真实 token，提交到 Step Functions；状态机随后保存规则并求解。
            sfn.send_task_success(
                taskToken=task_token,
                output=json.dumps({"constraints_json": parsed}, ensure_ascii=False),
            )
            flash("规则已确认，开始求解分配…", "info")
            meta["step"] = "solving"

        # 删除 review_constraints.json，避免重复显示审核页面
        try:
            s3.delete_object(Bucket=BUCKET, Key=f"sessions/{sid}/review_constraints.json")
        except:
            pass

        # 更新 meta
        _put_s3_json(f"sessions/{sid}/meta.json", meta)

        return redirect(url_for("session_status", sid=sid))

    constraints_json = json.dumps(llm_constraints, ensure_ascii=False, indent=2) if llm_constraints else "{}"
    return render_template("review_constraints.html",
                           sid=sid,
                           constraints=merged,
                           constraints_json=constraints_json,
                           validation=llm_constraints.get("validation", {}),
                           conflicts=conflicts,
                           frozen_error=frozen_error,
                           preflight=preflight,
                           itinerary_view=itinerary_view,
                           max_ratio_pct=_current_capacity_ratio_pct(merged) or _MAX_RATIO_PCT_DEFAULT,
                           active_page="task")


@app.route("/session/<sid>/review/resources", methods=["GET", "POST"])
def review_resources(sid):
    """人工审核资源：展示 LLM 提取结果，允许编辑后提交。"""
    review = _load_s3_json(f"sessions/{sid}/review_resources.json")
    if not review:
        flash("资源数据尚未就绪，请稍后刷新", "error")
        return redirect(url_for("session_status", sid=sid))

    preflight = _preflight_state(sid)

    # 合并 4 个资源提取结果（State Machine 分别保存）
    def _safe(d, key):
        # people_llm.json 与 lcc_llm.json 都可能以数组形式存储。
        if isinstance(d, list):
            return d if key in {"persons", "airlines"} else []
        return (d or {}).get(key, [])

    # 循环重审时优先展示上一轮已审核的 resources.json（保留用户编辑）
    approved_res = _load_s3_json(f"sessions/{sid}/resources.json")
    if approved_res and approved_res.get("resources"):
        llm_resources = approved_res
    else:
        people  = _load_s3_json(f"sessions/{sid}/people_llm.json")
        flights = _load_s3_json(f"sessions/{sid}/flights_llm.json")
        conns   = _load_s3_json(f"sessions/{sid}/connections_llm.json")
        lcc     = _load_s3_json(f"sessions/{sid}/lcc_llm.json")
        llm_resources = {
            "version": 1,
            "resources": {
                "person":      _safe(people,  "persons"),
                "flight":      _safe(flights, "flights"),
                "flight_pair": _safe(flights, "flight_pairs"),
                "connection":  _safe(conns,   "connections"),
                "airline":     _safe(lcc,     "airlines"),
            }
        }
        legs = _safe(flights, "legs")
        if legs:
            llm_resources["resources"]["leg"] = legs

    itinerary_view = _itinerary_resource_view(llm_resources, preflight)

    if request.method == "POST":
        resources_json = request.form.get("resources_json", "")
        try:
            parsed = json.loads(resources_json)
        except json.JSONDecodeError as e:
            flash(f"数据格式有误：{e}", "error")
            return render_template("review_resources.html",
                                   sid=sid, llm_resources=llm_resources,
                                   resources_json=resources_json,
                                   preflight=preflight,
                                   itinerary_view=itinerary_view,
                                   active_page="task")

        # 机位表格编辑的服务端拦截:已预订团位/计划追加/备注剩余公务舱只收非负整数
        # (2026-12-30 拍板-⑥,空值视为空白,负数/小数/非数字一律拒绝)。
        seat_error = _validate_pair_seat_values(parsed)
        if seat_error:
            flash(f"机位数据校验失败：{seat_error}", "error")
            return render_template("review_resources.html",
                                   sid=sid, llm_resources=llm_resources,
                                   resources_json=resources_json,
                                   preflight=preflight,
                                   itinerary_view=itinerary_view,
                                   active_page="task")

        try:
            parsed = normalize_resources_document(
                parsed,
                person_required_fields=_person_required_fields_for_session(sid),
            )
            parsed = _attach_execution_config(sid, parsed)
        except ResourceValidationError as e:
            flash(f"资源校验失败：{e}", "error")
            return render_template("review_resources.html",
                                   sid=sid, llm_resources=llm_resources,
                                   resources_json=resources_json,
                                   preflight=preflight,
                                   itinerary_view=itinerary_view,
                                   active_page="task")

        gate = _preflight_gate(sid)
        if gate:
            message = _preflight_gate_message(gate)
            flash(message, "error")
            return render_template("review_resources.html",
                                   sid=sid, llm_resources=llm_resources,
                                   resources_json=resources_json,
                                   preflight=gate,
                                   gate_message=message,
                                   itinerary_view=_itinerary_resource_view(
                                       parsed, gate
                                   ),
                                   active_page="task")

        # 审核资源可能很大，不能放进 Step Functions task token 的回调负载。
        # 先将完整文档写入会话 S3 前缀，再仅回传小型控制消息。
        resource_key = f"sessions/{sid}/resources.json"
        _put_s3_json(resource_key, parsed)
        task_token = review["task_token"]
        if task_token.startswith("fake-"):
            # 测试模式:资源确认后进入规则审核。
            flash("资源已保存,请继续核对规则…", "success")
            _put_s3_json(f"sessions/{sid}/review_constraints.json", {
                "session_id": sid,
                "step": "constraints",
                "task_token": "fake-token",
            })
            meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
            meta["step"] = "review_constraints"
            _put_s3_json(f"sessions/{sid}/meta.json", meta)
        else:
            try:
                sfn.send_task_success(
                    taskToken=task_token,
                    output=json.dumps({"resources_key": resource_key}),
                )
            except ClientError as exc:
                flash(
                    "资源已保存，但恢复工作流失败，请重试："
                    f"{exc.response['Error'].get('Code', 'AWS错误')}",
                    "error",
                )
                return redirect(url_for("review_resources", sid=sid))
            flash("资源已确认，请继续核对规则…", "info")

            meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
            meta["step"] = "review_constraints"
            _put_s3_json(f"sessions/{sid}/meta.json", meta)

        _api_delete(f"sessions/{sid}/review_resources.json")
        return redirect(url_for("session_status", sid=sid))

    resources_json = json.dumps(llm_resources, ensure_ascii=False, indent=2) if llm_resources else "{}"
    return render_template("review_resources.html",
                           sid=sid,
                           llm_resources=llm_resources,
                           resources_json=resources_json,
                           preflight=preflight,
                           itinerary_view=itinerary_view,
                           active_page="task")


_LEG_DATE_RE = re.compile(r"^(\S+)\s+(\d{4})-(\d{2})-(\d{2})\s+(.+)$")
_LEG_TIME_RE = re.compile(
    r"^(.+)\s+(\d{1,2}:\d{2})(?::\d{2})?-(\d{1,2}:\d{2})(?::\d{2})?$"
)


def _format_leg_segments(text):
    """航段列表原文 -> 每段一行的紧凑展示串列表(仅结果页展示用,CSV 不动)。

    「CA907 2026-05-24 北京首都T3→马德里T1 02:00:00-08:00:00 | TP1013 …」
    -> ["CA907 05-24 北京首都T3 02:00 -> 马德里T1 08:00", …]
    解析不出的段原样保留,任何历史数据都能展示。
    """
    segments = []
    for raw in (text or "").split("|"):
        leg = raw.strip()
        if not leg:
            continue
        m = _LEG_DATE_RE.match(leg)
        if not m:
            segments.append(leg)
            continue
        flight_no, _yyyy, mm, dd, od = m.groups()
        od_parts = re.split(r"→|->", od, maxsplit=1)
        if len(od_parts) != 2:
            segments.append(leg)
            continue
        origin = od_parts[0].strip()
        dest_part = od_parts[1].strip()
        tm = _LEG_TIME_RE.match(dest_part)
        if tm:
            dest, dep, arr = tm.groups()
            segments.append(f"{flight_no} {mm}-{dd} {origin} {dep} -> {dest} {arr}")
        else:
            segments.append(f"{flight_no} {mm}-{dd} {origin} -> {dest_part}")
    return segments


def _load_solution_rows(sid, offset=0, limit=50):
    """解析 solution.csv 为结果页明细行(原型结果页表格)。

    返回 (rows, total):rows 为第 offset 条起的最多 limit 条;total 为 CSV 总人数。
    CSV 不存在或解析失败时返回 ([], 0),页面退化为仅统计卡。
    """
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=f"sessions/{sid}/solution.csv")
        text = obj["Body"].read().decode("utf-8-sig")
    except Exception:
        return [], 0
    rows = []
    total = 0
    for rec in csv.DictReader(io.StringIO(text)):
        if _row_is_unassigned(rec):
            # 未分配名单走独立区块,不进已安排明细分页。
            continue
        total += 1
        if total <= offset or len(rows) >= limit:
            continue
        raw_total = rec.get("总费用")
        cost_complete = rec.get("成本完整", "true") != "false"
        if not cost_complete:
            cost = None
        elif raw_total not in (None, ""):
            try:
                cost = float(raw_total)
                if cost.is_integer():
                    cost = int(cost)
            except (TypeError, ValueError):
                cost = None
        else:
            try:
                cost = sum(
                    int(float(rec.get(k) or 0))
                    for k in ("去程票价", "去程税费", "回程票价", "回程税费")
                )
            except (TypeError, ValueError):
                cost = None
        rows.append({
            "person_id": rec.get("人员ID", ""),
            "port": rec.get("口岸", ""),
            "cabin": rec.get("舱位", ""),
            "outbound": rec.get("去程航班", ""),
            "return": rec.get("回程航班", ""),
            "cost": cost,
            "cost_complete": cost_complete,
            "cost_reason": rec.get("成本说明", ""),
            "plan_index": rec.get("方案序号", ""),
            "outbound_legs": rec.get("去程航段列表", ""),
            "return_legs": rec.get("回程航段列表", ""),
            "outbound_legs_display": _format_leg_segments(rec.get("去程航段列表", "")),
            "return_legs_display": _format_leg_segments(rec.get("回程航段列表", "")),
            "airlines": rec.get("航司列表", ""),
        })
    return rows, total


def _row_is_unassigned(rec):
    """solution.csv 行是否未分配:求解状态列优先,兼容旧结果(航班/口岸留空)。"""
    status = (rec.get("求解状态") or "").strip()
    if status:
        return status == "未分配"
    return not (rec.get("去程航班") or "").strip() and not (
        rec.get("口岸") or ""
    ).strip()


def _load_unassigned_rows(sid):
    """解析 solution.csv 中的未分配名单(求解状态=未分配的行)。"""
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=f"sessions/{sid}/solution.csv")
        text = obj["Body"].read().decode("utf-8-sig")
    except Exception:
        return []
    rows = []
    for rec in csv.DictReader(io.StringIO(text)):
        if not _row_is_unassigned(rec):
            continue
        rows.append({
            "person_id": rec.get("人员ID", ""),
            "city": rec.get("属地城市", ""),
            "household": rec.get("户籍号", ""),
            "reason": rec.get("未分配原因", ""),
        })
    return rows


# 结果页两张表的分页条数选项与默认值
PAGE_SIZE_OPTIONS = (10, 20, 50, 100)
PAGE_SIZE_DEFAULT = 50


def _page_size_arg(name):
    """解析每页条数参数,不在选项内(含非法值)回落默认 50。"""
    size = request.args.get(name, PAGE_SIZE_DEFAULT, type=int) or PAGE_SIZE_DEFAULT
    return size if size in PAGE_SIZE_OPTIONS else PAGE_SIZE_DEFAULT


# ── 结果页候选生死矩阵(方案 x F/C/Y 三舱) ──────────────────────────────────
# 口径与求解器/调整页试算完全同源:有效机位复用 pipeline.effective 的计算
# (已预订+追加、空白=不可用、共享段合并 min、备注帽只帽本方案),
# 上限=floor(逐段机位 x 客座率系数),占用=stats.csv 逐航段已分配,
# 方案用量=solution.csv 逐方案舱位已分人数。调整应用/回退 -> 重跑后
# resources.json/stats.csv/solution.csv 全部换新,矩阵数据驱动自动跟着变。
_MATRIX_CABINS = ("F", "C", "Y")
_MATRIX_CABIN_NAMES = {"F": "头等舱", "C": "公务舱", "Y": "经济舱"}


def _matrix_capacity_ratio(constraints_doc):
    """与编译器同口径的客座率系数:启用的 capacity_ratio 规则 params.max_ratio
    (规则缺参按编译器默认 0.8);无该规则 = 不设限 1.0。"""
    for c in (constraints_doc or {}).get("constraints", []):
        if c.get("type") != "capacity_ratio" or not c.get("enabled", True):
            continue
        ratio = (c.get("params") or {}).get("max_ratio", 0.8)
        if isinstance(ratio, (int, float)) and not isinstance(ratio, bool):
            return float(ratio)
        return 0.8
    return 1.0


def _matrix_pair_all_blank(pair, leg_view):
    """方案全部航段全部舱位有效机位均不可用(已预订+追加全空白)。"""
    for leg_id in leg_view.pair_legs.get(pair.id, []):
        phys = leg_view.by_id[leg_id]
        for cabin in _MATRIX_CABINS:
            cap = phys.capacities.get(cabin)
            if cap is not None and cap > 0:
                return False
    return True


def _matrix_classify_cell(pair, cabin, leg_view, max_ratio, leg_used, pair_used):
    """逐格分类:空白 > 备注封死(备注=0/帽已用尽) > 占满 > 活(标剩余量)。

    返回 {status, text, shared};shared 由调用方补(共享航班标记)。
    """
    legs = leg_view.pair_legs.get(pair.id, [])
    if not legs:
        return {"status": "blank", "text": "空白", "shared": None}
    for leg_id in legs:
        cap = leg_view.by_id[leg_id].capacities.get(cabin)
        if cap is None or cap <= 0:
            return {"status": "blank", "text": "空白", "shared": None}
    remark_caps = []
    for leg_id in legs:
        cap = (leg_view.by_id[leg_id].usage_caps.get(cabin) or {}).get(pair.id)
        if cap is not None:
            remark_caps.append(cap)
    if remark_caps:
        eff_cap = min(remark_caps)
        if eff_cap <= 0:
            # 备注「已没有公务舱」=0
            return {"status": "remark0", "text": "备注封死", "shared": None}
        if pair_used >= eff_cap:
            return {"status": "remark_full",
                    "text": f"备注封死 {pair_used}/{eff_cap}", "shared": None}
    worst_rem = None
    binding = (0, 0)
    for leg_id in legs:
        cap = leg_view.by_id[leg_id].capacities.get(cabin)
        limit = int(math.floor(cap * max_ratio))
        used = leg_used.get(leg_id, {}).get(cabin, 0)
        rem = limit - used
        if worst_rem is None or rem < worst_rem:
            worst_rem = rem
            binding = (used, limit)
    if worst_rem is not None and worst_rem <= 0:
        used, limit = binding
        return {"status": "full", "text": f"占满 {used}/{limit}", "shared": None}
    remaining = worst_rem if worst_rem is not None else 0
    if remark_caps:
        remaining = min(remaining, min(remark_caps) - pair_used)
    return {"status": "alive", "text": f"剩 {remaining}", "shared": None}


def _result_matrix(sid):
    """结果页候选生死矩阵;任务未求解/产物缺失/旧格式/异常时返回 None(占位)。

    数据全部实时读当前任务文档:resources.json(调整后的最新机位)、
    constraints.json(当前客座率上限)、stats.csv(当前占用)、
    solution.csv(当前逐方案用量)、预检报告+确认(有效口径派生)。
    """
    docs = _adjust_session_docs(sid)
    if not docs or not _is_itinerary_resources(docs["resources"]):
        return None
    if not isinstance(docs.get("preflight_report"), dict):
        return None
    try:
        stats_obj = s3.get_object(Bucket=BUCKET, Key=f"sessions/{sid}/stats.csv")
        stats_text = stats_obj["Body"].read().decode("utf-8-sig")
    except Exception:
        return None
    try:
        from pipeline.resources import load_resources
        from pipeline.effective import (
            build_effective_leg_view,
            derive_effective_config,
        )

        # tempfile 目录仅承载 load_resources 的文件形参(与 _solve_docs_in_memory 同法)。
        with tempfile.TemporaryDirectory(prefix="cyts-matrix-") as tmp:
            rpath = Path(tmp) / "resources.json"
            with open(rpath, "w", encoding="utf-8") as f:
                json.dump(docs["resources"], f, ensure_ascii=False)
            resources = load_resources(rpath)
        report = docs["preflight_report"]
        store = docs.get("confirmations") or new_confirmation_store(
            str(report.get("file_version", ""))
        )
        effective_config = derive_effective_config(report, store)
        leg_view = build_effective_leg_view(resources, effective_config)
    except Exception:
        return None
    max_ratio = _matrix_capacity_ratio(docs["constraints"])
    leg_used: dict = {}
    for rec in csv.DictReader(io.StringIO(stats_text)):
        leg_id = (rec.get("物理航段ID") or "").strip()
        if not leg_id:
            continue
        cabin_used = {}
        for cabin in _MATRIX_CABINS:
            raw = (rec.get(f"{cabin}舱已分配") or "").strip()
            cabin_used[cabin] = int(raw) if raw else 0
        leg_used[leg_id] = cabin_used
    pair_usage: dict = {}
    try:
        sol_obj = s3.get_object(Bucket=BUCKET, Key=f"sessions/{sid}/solution.csv")
        sol_text = sol_obj["Body"].read().decode("utf-8-sig")
        for rec in csv.DictReader(io.StringIO(sol_text)):
            if _row_is_unassigned(rec):
                continue
            cabin = (rec.get("舱位") or "").strip()
            if cabin not in _MATRIX_CABINS:
                continue
            pair_id = f"PAIR-{rec.get('口岸', '')}-{rec.get('方案序号', '')}"
            usage = pair_usage.setdefault(pair_id, {})
            usage[cabin] = usage.get(cabin, 0) + 1
    except Exception:
        pair_usage = {}
    # 跨方案共享物理航段(被两个及以上方案引用,如北京-4/上海-5 的 AF1025)
    ref_pairs: dict = {}
    for pair in resources.flight_pairs:
        for leg_id in leg_view.pair_legs.get(pair.id, []):
            ref_pairs.setdefault(leg_id, set()).add(pair.id)
    shared_legs = {lid: pids for lid, pids in ref_pairs.items() if len(pids) > 1}
    rows = []
    shared_marks: dict = {}
    for pair in resources.flight_pairs:
        attrs = pair.attrs if hasattr(pair, "attrs") else {}
        airlines = attrs.get("航空公司") or ""
        port = attrs.get("口岸") or ""
        plan_index = attrs.get("方案序号", "")
        name = f"{port}-{plan_index}" if port else pair.id
        if _matrix_pair_all_blank(pair, leg_view):
            label = "已预订+追加全空白 -> 整案不可用"
            if "阿联酋" in airlines:
                label = f"EK {label}"
            rows.append({"pair_id": pair.id, "name": name, "airlines": airlines,
                         "all_blank": True, "blank_label": label, "cells": None})
            continue
        cells = {}
        for cabin in _MATRIX_CABINS:
            cell = _matrix_classify_cell(
                pair, cabin, leg_view, max_ratio, leg_used,
                (pair_usage.get(pair.id) or {}).get(cabin, 0),
            )
            if cell["status"] != "blank":
                for leg_id in leg_view.pair_legs.get(pair.id, []):
                    if leg_id not in shared_legs:
                        continue
                    phys = leg_view.by_id[leg_id]
                    if phys.capacities.get(cabin) is None:
                        continue
                    flight_no = phys.attrs.get("航班号") or leg_id
                    cell["shared"] = flight_no
                    mark = shared_marks.setdefault(
                        leg_id, {"flight_no": flight_no,
                                 "pairs": [], "cabins": set()})
                    if name not in mark["pairs"]:
                        mark["pairs"].append(name)
                    mark["cabins"].add(cabin)
                    break
            cells[cabin] = cell
        rows.append({"pair_id": pair.id, "name": name, "airlines": airlines,
                     "all_blank": False, "cells": cells})
    shared_notes = []
    for mark in shared_marks.values():
        cabins = "、".join(
            _MATRIX_CABIN_NAMES[c] for c in _MATRIX_CABINS if c in mark["cabins"]
        )
        shared_notes.append({
            "flight_no": mark["flight_no"],
            "text": (f"{' 与 '.join(sorted(mark['pairs']))} 的{cabins}共用同一物理航班 "
                     f"{mark['flight_no']}(共享航段):两格显示的是同一批机位与同一批人,"
                     "横向相加人数时须去重。"),
        })
    return {"rows": rows, "ratio_pct": round(max_ratio * 100),
            "shared_notes": shared_notes}


@app.route("/session/<sid>/result")
def result(sid):
    solve_result = _load_s3_json(f"sessions/{sid}/solve_result.json")
    if not solve_result:
        flash("航班分配尚未完成", "error")
        return redirect(url_for("session_status", sid=sid))
    # 是否还在等待用户决策（review_decision.json 存在 = 可「重新调整/结束流程」）
    can_decide = _load_s3_json(f"sessions/{sid}/review_decision.json") is not None
    assignments: list = []
    total_persons = 0
    # 结果明细分页:每页条数可选,超出范围页码收敛到最后一页
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    size = _page_size_arg("size")
    # 未分配名单独立分页(upage/usize),与明细 page/size 互不影响
    upage = max(request.args.get("upage", 1, type=int) or 1, 1)
    usize = _page_size_arg("usize")
    unassigned_rows = []
    if solve_result.get("status") != "INFEASIBLE":
        assignments, total_persons = _load_solution_rows(
            sid, offset=(page - 1) * size, limit=size
        )
        unassigned_rows = _load_unassigned_rows(sid)
    total_pages = (total_persons + size - 1) // size if total_persons else 0
    unassigned_total = len(unassigned_rows)
    unassigned_total_pages = (
        (unassigned_total + usize - 1) // usize if unassigned_total else 0
    )
    # 页码越界按当前条数收敛到末页,并原样保留另一张表的页码与条数
    if (total_pages and page > total_pages) or (
        unassigned_total_pages and upage > unassigned_total_pages
    ):
        return redirect(url_for(
            "result", sid=sid,
            page=min(page, total_pages) if total_pages else page,
            size=size,
            upage=min(upage, unassigned_total_pages) if unassigned_total_pages else upage,
            usize=usize,
        ))
    unassigned_page_rows = unassigned_rows[(upage - 1) * usize: upage * usize]
    # 应分人数 = 已分 + 未分,用于「已安排 N/M」统计卡语义(N=已分、M=应分)。
    expected_persons = total_persons + unassigned_total
    # 数据源总人数(提取产物 people_llm.json 行数),统计卡展示用;缺失时不展示
    people_llm = _load_s3_json(f"sessions/{sid}/people_llm.json")
    total_source_persons = len(people_llm) if isinstance(people_llm, list) else 0
    # 未适配规则人工跟进清单(审核阶段落盘;无清单时为空,卡片不展示)
    followups = (_load_s3_json(f"sessions/{sid}/manual_followups.json") or {}).get("rules", [])
    preflight = _preflight_state(sid)
    itinerary_view = _itinerary_resource_view(
        _load_itinerary_resources(sid), preflight
    )
    # 候选生死矩阵:INFEASIBLE 无占用产物,不计算(模板只渲染不可行诊断卡)
    matrix = None
    if solve_result.get("status") != "INFEASIBLE":
        matrix = _result_matrix(sid)
    return render_template("result.html", sid=sid, result=solve_result,
                           matrix=matrix,
                           can_decide=can_decide, assignments=assignments,
                           total_persons=total_persons, followups=followups,
                           unassigned_rows=unassigned_rows,
                           unassigned_page_rows=unassigned_page_rows,
                           unassigned_total=unassigned_total,
                           expected_persons=expected_persons,
                           total_source_persons=total_source_persons,
                           page=page, size=size, total_pages=total_pages,
                           upage=upage, usize=usize,
                           unassigned_total_pages=unassigned_total_pages,
                           size_options=PAGE_SIZE_OPTIONS,
                           preflight=preflight,
                           itinerary_view=itinerary_view,
                           is_new_format=bool(preflight) or itinerary_view["is_itinerary"],
                           active_page="task")


@app.route("/session/<sid>/decide", methods=["POST"])
def decide(sid):
    """结果页决策：loop=重新调整(回到审核约束) / finish=结束流程。"""
    action = request.form.get("action", "")
    # 与 API 版(api_decide)一致的白名单校验:非法 action 返回 400,
    # 不再默许任何非 loop 值按 finish 处理(2026-12-30 审查建议-4)。
    if action not in {"loop", "finish"}:
        return _auth_error("action 必须是 loop 或 finish", 400, "invalid_action")
    decision = _load_s3_json(f"sessions/{sid}/review_decision.json")
    if not decision:
        flash("当前任务无法执行该操作", "error")
        return redirect(url_for("session_status", sid=sid))

    task_token = decision["task_token"]
    if not task_token.startswith("fake-"):
        sfn.send_task_success(
            taskToken=task_token,
            output=json.dumps({"action": action}, ensure_ascii=False),
        )

    # 决策态结束，删除其等待文件
    for key in ["review_decision.json"]:
        try:
            s3.delete_object(Bucket=BUCKET, Key=f"sessions/{sid}/{key}")
        except ClientError:
            pass

    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    if action == "loop":
        # 回到步骤3：清掉旧求解结果，使 _derive_step 回到审核约束
        for key in ["solve_result.json", "solution.csv", "stats.csv"]:
            try:
                s3.delete_object(Bucket=BUCKET, Key=f"sessions/{sid}/{key}")
            except ClientError:
                pass
        meta["step"] = "reviewing_constraints"
        flash("已返回核对环节，可调整规则与资源后重新分配", "info")
    else:
        meta["step"] = "finished"
        flash("任务已完成", "success")
    _put_s3_json(f"sessions/{sid}/meta.json", meta)

    return redirect(url_for("session_status", sid=sid))


# ─── 在线调整(what-if 试算 + 一键应用重跑,2026-12-30 拍板) ────────────────────
# 口径:
# - what-if 只在内存试算,不写任何任务数据(拍板-④);「应用」才把参数落盘并触发重跑;
# - 试算与重跑用同一求解器(pipeline.solver.solve)、同一预检派生路径,
#   页面注明「预计数以重跑结果为准」;
# - 每次应用/回退留存修改前后完整快照(时间/修改值),调整页可一键回退到任一历史版;
# - 确认/报错一律页面居中模态框(沿用 base.html 的 uiConfirm/openModal);
# - 试算与重跑有进度指示;重跑口径超 300 秒按现有 SOLVER_TIME_LIMIT_SEC 兜底(拍板-⑦)。

# 客座率上限(%)可调范围:默认 80,可填 50-100 整数(拍板-⑥)。
_MAX_RATIO_PCT_MIN = 50
_MAX_RATIO_PCT_MAX = 100
_MAX_RATIO_PCT_DEFAULT = 80

# what-if 试算在 Web 请求内同步完成,而浏览器链路 CloudFront→API Gateway 有
# ~30s 硬上限,超时网关会返回 HTML 错误页(fetch 解析 JSON 报 is not valid JSON)。
# 阶段时限按阶段分配(2026-12-30 拍板):页面预计数只取决于阶段1(最小化未分配
# 人数,阶段2/3 锁定未分数后只优化便利度/成本),容量放开场景统一 6s 证不到
# 最优会低估预计数,故阶段1 给足 15s、阶段2/3 各压到 3s,最坏 21s 求解
# +建模/IO 开销,仍留足 30s 余量(预计数仅供决策参考,以重跑结果为准)。
_WHATIF_STAGE1_LIMIT = float(os.environ.get("WHATIF_STAGE1_LIMIT_SEC", "15"))
_WHATIF_STAGE23_LIMIT = float(os.environ.get("WHATIF_STAGE23_LIMIT_SEC", "3"))
# 试算路由整体墙钟兜底:超时返回 JSON 504,保证浏览器永远拿到 JSON 而非网关 HTML。
_WHATIF_WALL_BUDGET = float(os.environ.get("WHATIF_WALL_BUDGET_SEC", "25"))
# 分阶段时限注入锁:solve() 的阶段上限经包装 pipeline.solver._configure 按
# 阶段次序注入,包装是进程级临时替换,须串行化(Lambda 单实例单并发本无竞争,
# 本地 threaded 调试下两个试算并发时各自串行等待)。
_WHATIF_STAGE_LOCK = threading.Lock()

# EK 方案识别:方案「航空公司」字段含该关键字即视为 EK(阿联酋航空)方案。
_EK_AIRLINE_KEYWORD = "阿联酋"

# what-if 场景目录(建议卡,顺序即页面展示顺序)。
_ADJUST_SCENARIOS = [
    {"key": "topup", "title": "EK 三方案补录机位", "editable_pct": True,
     "summary": "按总承运的 80%(可改)为 EK(阿联酋航空)三个方案补录计划追加机位"},
    {"key": "ratio95", "title": "客座率上限放宽到 95%", "editable_pct": False,
     "summary": "客座率上限(CAPACITY_RATIO.max_ratio)调整为 95%"},
    {"key": "ratio100", "title": "客座率上限放宽到 100%", "editable_pct": False,
     "summary": "客座率上限(CAPACITY_RATIO.max_ratio)调整为 100%"},
    {"key": "remark_restore", "title": "备注公务舱恢复公式值", "editable_pct": False,
     "summary": "移除方案备注中的公务舱用量上限,恢复按公式值(已预订团位+计划追加机位)"},
    {"key": "combo", "title": "组合调整", "editable_pct": True,
     "summary": "EK 补录机位 + 客座率上限 95% + 备注公务舱恢复公式值,三项同时应用"},
]
_ADJUST_SCENARIO_KEYS = {item["key"] for item in _ADJUST_SCENARIOS}


def _current_capacity_ratio_pct(constraints):
    """当前启用 CAPACITY_RATIO 规则的客座率上限(%);无该规则返回 None。"""
    for c in constraints or []:
        if c.get("type") != "capacity_ratio" or not c.get("enabled", True):
            continue
        ratio = (c.get("params") or {}).get("max_ratio")
        if isinstance(ratio, (int, float)) and not isinstance(ratio, bool):
            return round(float(ratio) * 100)
    return None


def _apply_max_ratio_to_constraints(constraints, pct):
    """客座率上限写入 CAPACITY_RATIO 规则 params;任务缺该规则则注入一条硬规则。

    返回 (新约束列表, 修改明细)。compiler.py 已读 params.max_ratio,求解器不改。
    """
    ratio = pct / 100.0
    result = []
    changes = []
    found = False
    for c in constraints or []:
        c = dict(c)
        if c.get("type") == "capacity_ratio":
            found = True
            params = dict(c.get("params") or {})
            old = params.get("max_ratio")
            if old != ratio:
                params["max_ratio"] = ratio
                c["params"] = params
                old_pct = round(float(old) * 100) if isinstance(old, (int, float)) else "未设置"
                changes.append(f"客座率上限:{old_pct}% → {pct}%")
        result.append(c)
    if not found:
        result.append({
            "id": "GLOBAL-CAPACITY-RATIO",
            "type": "capacity_ratio",
            "description": f"客座率上限:同一航班分配机位不可超过机位的 {pct}%(全局参数注入)",
            "kind": "hard",
            "weight": 100,
            "source": "全局参数",
            "params": {"target": "flight", "by_cabin": True, "max_ratio": ratio},
            "enabled": True,
        })
        changes.append(f"客座率上限:任务缺该规则,已注入 {pct}% 硬规则")
    return result, changes


def _apply_max_ratio(constraints_doc, pct):
    """文档版客座率上限写入(见 _apply_max_ratio_to_constraints)。"""
    doc = copy.deepcopy(constraints_doc or {"version": 1, "constraints": []})
    new_list, changes = _apply_max_ratio_to_constraints(doc.get("constraints", []), pct)
    doc["constraints"] = new_list
    return doc, changes


def _pair_leg_totals(resources_doc, pair_attrs):
    """方案全部航段的按舱位总承运(总机位):{舱位: [各段总数]}。"""
    payload = resources_doc.get("resources", resources_doc) or {}
    legs = {str(l.get("id")): (l.get("attrs") or {}) for l in payload.get("leg", []) or []}
    flights = {str(f.get("id")): (f.get("attrs") or {}) for f in payload.get("flight", []) or []}
    totals = {"F": [], "C": [], "Y": []}
    for key in ("outbound", "return"):
        itinerary = flights.get(str(pair_attrs.get(key, "")), {})
        for leg_id in itinerary.get("leg_ids", []) or []:
            caps = legs.get(str(leg_id), {}).get("总机位") or {}
            for cabin in ("F", "C", "Y"):
                value = caps.get(cabin)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals[cabin].append(int(value))
    return totals


def _apply_ek_topup(resources_doc, pct):
    """EK 三方案按总承运 pct% 补录机位:计划追加 = max(原值, floor(最小总承运×pct%) - 已预订)。

    只补录(上调)不下调;总承运取该方案全部航段的最小值(保守口径)。
    返回 (新资源文档, 修改明细)。
    """
    doc = copy.deepcopy(resources_doc)
    payload = doc.get("resources", doc) or {}
    changes = []
    for pair in payload.get("flight_pair", []) or []:
        attrs = pair.get("attrs") or {}
        if _EK_AIRLINE_KEYWORD not in str(attrs.get("航空公司") or ""):
            continue
        totals = _pair_leg_totals(doc, attrs)
        reserved = dict(attrs.get("已预订团位") or {})
        extra = dict(attrs.get("计划追加机位") or {})
        touched = []
        for cabin in ("F", "C", "Y"):
            if not totals[cabin]:
                continue
            target = math.floor(min(totals[cabin]) * pct / 100)
            if target <= 0:
                continue
            need = target - int(reserved.get(cabin) or 0)
            if need > int(extra.get(cabin) or 0):
                extra[cabin] = need
                touched.append(f"{cabin} 舱计划追加机位 → {need}")
        if touched:
            attrs["计划追加机位"] = extra
            changes.append(f"{pair.get('id')}:" + "、".join(touched))
    return doc, changes


# 与 pipeline/effective.py 同口径的备注公务舱识别;恢复时同步清结构化属性与原文表述。
_REMARK_BUSINESS_REMAINING_RE = re.compile(r"剩余\s*\d+\s*个\s*公务舱")
_REMARK_BUSINESS_SOLD_OUT_RE = re.compile(r"(?:已(?:经)?)?(?:没有|无)\s*公务舱")


def _apply_remark_restore(resources_doc):
    """备注公务舱恢复公式值:移除备注用量上限,公务舱回到 已预订+计划追加 公式。

    返回 (新资源文档, 修改明细)。
    """
    doc = copy.deepcopy(resources_doc)
    payload = doc.get("resources", doc) or {}
    changes = []
    for pair in payload.get("flight_pair", []) or []:
        attrs = pair.get("attrs") or {}
        has_attr = attrs.get("备注剩余公务舱") is not None
        remark = str(attrs.get("备注") or "")
        has_text = bool(
            _REMARK_BUSINESS_REMAINING_RE.search(remark)
            or _REMARK_BUSINESS_SOLD_OUT_RE.search(remark)
        )
        if not (has_attr or has_text):
            continue
        if has_attr:
            attrs["备注剩余公务舱"] = None
        if has_text:
            new_remark = _REMARK_BUSINESS_REMAINING_RE.sub("", remark)
            new_remark = _REMARK_BUSINESS_SOLD_OUT_RE.sub("", new_remark)
            attrs["备注"] = new_remark.strip(" ;；,。") or None
        changes.append(f"{pair.get('id')}:备注公务舱上限已移除,恢复按公式值")
    return doc, changes


# 自定义补录试算:单行补录数量上限(防误填),舱位只收 F/C/Y。
_CUSTOM_TOPUP_MAX_QTY = 2000
_CUSTOM_TOPUP_CABINS = ("F", "C", "Y")


def _parse_custom_topups(raw, resources_doc):
    """解析自定义补录行:JSON 数组 [{pair_id, cabin, qty}];返回 (规范行列表, 错误)。

    整行空白(未选方案且未填数量)跳过;全部为空、半填或值非法给友好错误。
    qty 收 1.._CUSTOM_TOPUP_MAX_QTY 的整数(字符串数字一并收纳)。
    """
    try:
        rows = json.loads(raw or "")
    except json.JSONDecodeError:
        return None, "补录数据不是合法 JSON"
    if not isinstance(rows, list):
        return None, "补录数据格式不正确"
    cleaned = []
    for r in rows:
        if not isinstance(r, dict):
            return None, "补录数据格式不正确"
        pair_id = str(r.get("pair_id") or "").strip()
        qty_raw = r.get("qty")
        if not pair_id and (qty_raw is None or str(qty_raw).strip() == ""):
            continue  # 整行空白跳过
        cleaned.append(r)
    if not cleaned:
        return None, "请至少添加一行有效补录(方案 + 舱位 + 数量)"
    payload = (resources_doc or {}).get("resources", resources_doc) or {}
    pair_ids = {str(p.get("id")) for p in payload.get("flight_pair", []) or []}
    topups = []
    for i, r in enumerate(cleaned, 1):
        pair_id = str(r.get("pair_id") or "").strip()
        if not pair_id:
            return None, f"第 {i} 行:请选择方案"
        if pair_id not in pair_ids:
            return None, f"第 {i} 行:方案 {pair_id} 不存在"
        cabin = str(r.get("cabin") or "").strip().upper()
        if cabin not in _CUSTOM_TOPUP_CABINS:
            return None, f"第 {i} 行:舱位无效(只收 F/C/Y)"
        qty = r.get("qty")
        if isinstance(qty, str):
            qty = qty.strip()
            if not re.fullmatch(r"\d+", qty):
                return None, f"第 {i} 行:补录数量必须是 1-{_CUSTOM_TOPUP_MAX_QTY} 的整数"
            qty = int(qty)
        if (isinstance(qty, bool) or not isinstance(qty, int)
                or not (1 <= qty <= _CUSTOM_TOPUP_MAX_QTY)):
            return None, f"第 {i} 行:补录数量必须是 1-{_CUSTOM_TOPUP_MAX_QTY} 的整数"
        topups.append({"pair_id": pair_id, "cabin": cabin, "qty": qty})
    return topups, None


def _apply_custom_topup(resources_doc, topups):
    """自定义补录:每行在该方案该舱位「计划追加机位」现有值上叠加 +N(空白视为 0)。

    只改内存副本;其余数据(备注、上限、隐藏行排除)保持任务现状,
    空白方案补了数就自然变为可用,不另行特判。多行按顺序叠加。
    返回 (新资源文档, 修改明细)。
    """
    doc = copy.deepcopy(resources_doc)
    payload = doc.get("resources", doc) or {}
    pairs = {str(p.get("id")): p for p in payload.get("flight_pair", []) or []}
    changes = []
    for row in topups:
        attrs = pairs[row["pair_id"]].setdefault("attrs", {})
        extra = dict(attrs.get("计划追加机位") or {})
        cabin = row["cabin"]
        old = extra.get(cabin)
        base = old if isinstance(old, int) and not isinstance(old, bool) else 0
        new = base + row["qty"]
        extra[cabin] = new
        attrs["计划追加机位"] = extra
        fmt = "空白" if old is None else old
        changes.append(f"{row['pair_id']} 计划追加机位 {cabin} 舱:{fmt} → {new}")
    return doc, changes


def _adjust_scenario_patch(scenario, pct, constraints_doc, resources_doc):
    """按场景生成试算补丁:返回 (新约束, 新资源, 修改明细)。只改内存副本(拍板-④)。"""
    constraints_new = copy.deepcopy(constraints_doc)
    resources_new = copy.deepcopy(resources_doc)
    changes = []
    if scenario in ("topup", "combo"):
        resources_new, c = _apply_ek_topup(resources_new, pct)
        changes += c
    if scenario == "ratio95":
        constraints_new, c = _apply_max_ratio(constraints_new, 95)
        changes += c
    if scenario == "ratio100":
        constraints_new, c = _apply_max_ratio(constraints_new, 100)
        changes += c
    if scenario in ("remark_restore", "combo"):
        resources_new, c = _apply_remark_restore(resources_new)
        changes += c
    if scenario == "combo":
        constraints_new, c = _apply_max_ratio(constraints_new, 95)
        changes += c
    return constraints_new, resources_new, changes


def _seat_number_error(pair_id, field, cabin, value):
    return f"方案 {pair_id} 的{field}({cabin} 舱)必须是非负整数,收到:{value!r}"


def _validate_pair_seat_values(doc):
    """机位编辑服务端校验:已预订团位/计划追加机位/备注剩余公务舱只收非负整数或空。

    返回第一条错误信息;全部合法返回 None。
    """
    payload = (doc or {}).get("resources", doc) or {}
    for pair in payload.get("flight_pair", []) or []:
        attrs = pair.get("attrs") or {}
        pair_id = pair.get("id", "?")
        for field in ("已预订团位", "计划追加机位", "已预订团位数量", "计划追加机位数量"):
            values = attrs.get(field)
            if not isinstance(values, dict):
                continue
            for cabin, value in values.items():
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    return _seat_number_error(pair_id, field, cabin, value)
        value = attrs.get("备注剩余公务舱")
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            return _seat_number_error(pair_id, "备注剩余公务舱", "C", value)
    return None


def _diff_resources_seats(old_doc, new_doc):
    """对比两版资源文档的方案机位差异,生成「参数明细」行(手动修改确认用)。"""
    def _pair_map(doc):
        payload = (doc or {}).get("resources", doc) or {}
        return {
            str(p.get("id")): (p.get("attrs") or {})
            for p in payload.get("flight_pair", []) or []
        }
    old_pairs = _pair_map(old_doc)
    new_pairs = _pair_map(new_doc)
    changes = []
    for pair_id, new_attrs in new_pairs.items():
        old_attrs = old_pairs.get(pair_id, {})
        for field in ("已预订团位", "计划追加机位"):
            old_values = old_attrs.get(field) or {}
            new_values = new_attrs.get(field) or {}
            for cabin in ("F", "C", "Y"):
                old_v = old_values.get(cabin)
                new_v = new_values.get(cabin)
                if old_v != new_v:
                    fmt = lambda v: "空白" if v is None else v
                    changes.append(f"{pair_id} {field} {cabin} 舱:{fmt(old_v)} → {fmt(new_v)}")
        old_remark = old_attrs.get("备注剩余公务舱")
        new_remark = new_attrs.get("备注剩余公务舱")
        if old_remark != new_remark:
            fmt = lambda v: "无" if v is None else v
            changes.append(f"{pair_id} 备注剩余公务舱:{fmt(old_remark)} → {fmt(new_remark)}")
        old_note = str(old_attrs.get("备注") or "")
        new_note = str(new_attrs.get("备注") or "")
        if old_note != new_note:
            changes.append(f"{pair_id} 备注已修改")
    return changes


def _solve_docs_in_memory(constraints_doc, resources_doc, preflight_report,
                          confirmations, time_limit_sec, stage23_limit_sec=None):
    """用任务文档在内存中跑求解(与 Solver Lambda 同一求解器、同一预检派生)。

    what-if 试算与 fake-token 测试任务的重跑共用;不写任何任务数据。
    stage23_limit_sec 为空:各阶段统一 time_limit_sec(重跑路径);
    否则阶段1 用 time_limit_sec、阶段2/3 用 stage23_limit_sec(what-if 路径)。
    """
    from pipeline.constraints import load_constraints
    from pipeline.resources import load_resources
    from pipeline.solver import Solution, solve

    # tempfile 目录仅承载 load_constraints/load_resources 的文件形参。
    with tempfile.TemporaryDirectory(prefix="cyts-whatif-") as tmp:
        cpath = Path(tmp) / "constraints.json"
        rpath = Path(tmp) / "resources.json"
        with open(cpath, "w", encoding="utf-8") as f:
            json.dump(constraints_doc, f, ensure_ascii=False)
        with open(rpath, "w", encoding="utf-8") as f:
            json.dump(resources_doc, f, ensure_ascii=False)
        constraints = load_constraints(cpath)
        resources = load_resources(rpath)

    effective_config = None
    if preflight_report:
        from pipeline.effective import COST_UNRESOLVED, derive_effective_config
        from pipeline.preflight import assert_gate_open, new_confirmation_store

        store = confirmations or new_confirmation_store(
            preflight_report.get("file_version", "")
        )
        assert_gate_open(preflight_report, store)
        effective_config = derive_effective_config(preflight_report, store)
        if effective_config.cost_mode == COST_UNRESOLVED:
            raise ValueError(effective_config.cost_reason or "缺价模式未确认,禁止求解")

    if stage23_limit_sec is None:
        result = solve(
            constraints,
            resources,
            time_limit_sec=time_limit_sec,
            effective_config=effective_config,
        )
    else:
        # 分阶段时限(不改求解器代码):solve() 对阶段1→2→3 各调一次 pipeline.solver
        # 模块级 _configure,按调用次序注入 [阶段1, 阶段2/3, 阶段2/3] 上限。
        # shortcut: 依赖 solve() 的阶段调用次序,求解器阶段结构变化时需同步此处。
        from pipeline import solver as _solver_mod

        stage_limits = [time_limit_sec, stage23_limit_sec, stage23_limit_sec]
        calls = {"n": 0}
        orig_configure = _solver_mod._configure

        def _staged_configure(solver, _limit):
            idx = min(calls["n"], len(stage_limits) - 1)
            calls["n"] += 1
            return orig_configure(solver, stage_limits[idx])

        with _WHATIF_STAGE_LOCK:
            _solver_mod._configure = _staged_configure
            try:
                result = solve(
                    constraints,
                    resources,
                    time_limit_sec=time_limit_sec,
                    effective_config=effective_config,
                )
            finally:
                _solver_mod._configure = orig_configure
    if isinstance(result, Solution):
        return {
            "status": result.status,
            "num_assigned": len(result.assignments),
            "num_unassigned": len(result.unassigned),
            "convenience_score": result.convenience_score,
        }
    return {
        "status": "INFEASIBLE",
        "message": result.message,
        "num_assigned": 0,
        "num_unassigned": 0,
        "convenience_score": 0,
    }


def _adjust_session_docs(sid):
    """读取在线调整所需的任务文档;缺关键文档(constraints/resources)返回 None。"""
    constraints = _load_s3_json(f"sessions/{sid}/constraints.json")
    resources = _load_s3_json(f"sessions/{sid}/resources.json")
    if not constraints or not resources:
        return None
    return {
        "constraints": constraints,
        "resources": resources,
        "preflight_report": _load_s3_json(f"sessions/{sid}/preflight_report.json"),
        "confirmations": _load_s3_json(f"sessions/{sid}/preflight_confirmations.json"),
    }


def _adjust_history_index(sid):
    index = _load_s3_json(f"sessions/{sid}/adjust_history/index.json")
    if not isinstance(index, dict) or not isinstance(index.get("versions"), list):
        return {"version": 1, "versions": []}
    return index


def _save_adjust_version(sid, *, kind, summary, changes, constraints_doc,
                         resources_doc, actor):
    """留存一版完整快照(拍板-③):时间/操作人/修改明细 + 约束与资源全文。"""
    index = _adjust_history_index(sid)
    vid = (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
           + "-" + uuid.uuid4().hex[:6])
    entry = {
        "id": vid,
        "time": _now_iso(),
        "kind": kind,
        "summary": summary,
        "changes": changes,
        "actor": actor,
    }
    _put_s3_json(f"sessions/{sid}/adjust_history/{vid}.json", {
        **entry,
        "constraints": constraints_doc,
        "resources": resources_doc,
    })
    index["versions"].append(entry)
    _put_s3_json(f"sessions/{sid}/adjust_history/index.json", index)
    return vid


def _load_adjust_version(sid, vid):
    if not re.fullmatch(r"[A-Za-z0-9-]{8,40}", vid or ""):
        return None
    return _load_s3_json(f"sessions/{sid}/adjust_history/{vid}.json")


def _ensure_baseline_version(sid, docs, actor):
    """首次应用/回退前把当前任务数据留为「调整前基线」版,保证任何上一版可回退。"""
    if _adjust_history_index(sid)["versions"]:
        return
    _save_adjust_version(
        sid, kind="baseline", summary="调整前基线", changes=[],
        constraints_doc=docs["constraints"], resources_doc=docs["resources"],
        actor=actor,
    )


def _adjust_state(sid):
    state = _load_s3_json(f"sessions/{sid}/adjust_state.json")
    if not isinstance(state, dict) or not isinstance(state.get("dismissed"), list):
        return {"dismissed": []}
    return state


def _trigger_rerun(sid, constraints_doc):
    """触发新一轮求解:复用 decide/重新调整回路的服务端逻辑,自动代确认规则,
    跳过逐步确认页(拍板-效果1)。调用前须已写好 resources.json/constraints.json。

    返回 (错误信息或 None, 是否已自动代确认)。
    """
    decision = _load_s3_json(f"sessions/{sid}/review_decision.json")
    if not decision:
        return "当前任务不在待决策状态,无法重新匹配", False
    task_token = decision.get("task_token", "")
    if task_token.startswith("fake-"):
        # 测试任务:本地直接重跑求解并落盘(与 Solver 同一路径)。
        docs = _adjust_session_docs(sid)
        try:
            result_doc = _solve_docs_in_memory(
                docs["constraints"], docs["resources"],
                docs["preflight_report"], docs["confirmations"],
                float(os.environ.get("SOLVER_TIME_LIMIT_SEC", "300")),
            )
        except Exception as exc:
            return f"重新求解失败:{exc}", False
        _put_s3_json(f"sessions/{sid}/solve_result.json", result_doc)
        _api_delete(f"sessions/{sid}/review_decision.json")
        meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
        meta["step"] = "done"
        _put_s3_json(f"sessions/{sid}/meta.json", meta)
        return None, True
    try:
        sfn.send_task_success(
            taskToken=task_token,
            output=json.dumps({"action": "loop"}, ensure_ascii=False),
        )
    except ClientError as exc:
        return (f"恢复工作流失败:{exc.response['Error'].get('Code', 'AWS错误')}",
                False)
    # 等状态机进入规则确认(写出新一轮 review_constraints.json),再代用户确认。
    # 超时不阻断:任务停在规则审核页,用户手动确认同样生效(资源/规则已落盘)。
    review = None
    deadline = time.time() + 24
    while time.time() < deadline:
        review = _load_s3_json(f"sessions/{sid}/review_constraints.json")
        if review and review.get("task_token"):
            break
        time.sleep(2)
    auto_confirmed = False
    if review and review.get("task_token"):
        try:
            sfn.send_task_success(
                taskToken=review["task_token"],
                output=json.dumps(
                    {"constraints_json": constraints_doc}, ensure_ascii=False
                ),
            )
            auto_confirmed = True
        except ClientError:
            auto_confirmed = False
    # 清掉旧结果与决策等待态,任务页进度进入求解。
    for key in ("solve_result.json", "solution.csv", "stats.csv",
                "review_decision.json"):
        _api_delete(f"sessions/{sid}/{key}")
    if auto_confirmed:
        _api_delete(f"sessions/{sid}/review_constraints.json")
    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    meta["step"] = "solving" if auto_confirmed else "reviewing_constraints"
    _put_s3_json(f"sessions/{sid}/meta.json", meta)
    return None, auto_confirmed


def _parse_pct(raw, *, default, lo, hi):
    """解析百分比参数;非法值返回 default 并钳制到 [lo, hi]。"""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


@app.route("/session/<sid>/adjust")
def adjust_page(sid):
    """在线调整建议页:基线条 + what-if 建议卡 + 详细修改区 + 历史快照。"""
    solve_result = _load_s3_json(f"sessions/{sid}/solve_result.json")
    if not solve_result:
        flash("航班分配尚未完成,无法在线调整", "error")
        return redirect(url_for("session_status", sid=sid))
    docs = _adjust_session_docs(sid)
    if not docs:
        flash("任务数据不完整,无法在线调整", "error")
        return redirect(url_for("result", sid=sid))
    can_rerun = _load_s3_json(f"sessions/{sid}/review_decision.json") is not None
    itinerary_view = _itinerary_resource_view(
        docs["resources"], _preflight_state(sid)
    )
    baseline = {
        "assigned": solve_result.get("num_assigned", 0),
        "unassigned": solve_result.get("num_unassigned", 0),
    }
    return render_template(
        "adjust.html",
        sid=sid,
        baseline=baseline,
        can_rerun=can_rerun,
        scenarios=_ADJUST_SCENARIOS,
        ratio_pct=_current_capacity_ratio_pct(
            docs["constraints"].get("constraints", [])
        ) or _MAX_RATIO_PCT_DEFAULT,
        ratio_min=_MAX_RATIO_PCT_MIN,
        ratio_max=_MAX_RATIO_PCT_MAX,
        topup_pct_default=80,
        history=list(reversed(_adjust_history_index(sid)["versions"])),
        dismissed=_adjust_state(sid)["dismissed"],
        itinerary_view=itinerary_view,
        resources_obj=docs["resources"],
        active_page="task",
    )


def _custom_patch_from_form(sid, docs):
    """详细修改区提交:解析表格化机位编辑 + 全局客座率,返回 (约束, 资源, 明细, 错误)。"""
    raw = request.form.get("resources_json", "")
    try:
        resources_new = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, None, None, f"机位数据不是合法 JSON:{exc}"
    seat_error = _validate_pair_seat_values(resources_new)
    if seat_error:
        return None, None, None, seat_error
    try:
        resources_new = normalize_resources_document(
            resources_new,
            person_required_fields=_person_required_fields_for_session(sid),
        )
        resources_new = _attach_execution_config(sid, resources_new)
    except ResourceValidationError as exc:
        return None, None, None, f"资源校验失败:{exc}"
    ratio_pct = _parse_pct(
        request.form.get("max_ratio_pct"),
        default=_MAX_RATIO_PCT_DEFAULT,
        lo=_MAX_RATIO_PCT_MIN, hi=_MAX_RATIO_PCT_MAX,
    )
    constraints_new, ratio_changes = _apply_max_ratio(
        docs["constraints"], ratio_pct
    )
    changes = _diff_resources_seats(docs["resources"], resources_new) + ratio_changes
    return constraints_new, resources_new, changes, None


@app.route("/session/<sid>/adjust/whatif", methods=["POST"])
def adjust_whatif(sid):
    """单场景 what-if 试算:只在内存跑求解,不写任务数据(拍板-④)。

    页面按场景串行调用,逐卡显示「预计多分 N 人」(拍板-⑦进度指示)。
    """
    scenario = request.form.get("scenario", "")
    try:
        docs = _adjust_session_docs(sid)
    except Exception as exc:
        # S3/Dynamo 抖动也必须给 JSON:浏览器 fetch().json() 拿到 HTML 会报
        # is not valid JSON。
        return jsonify({"error": f"任务数据读取失败:{exc}"}), 500
    if not docs:
        return jsonify({"error": "任务数据不完整,无法试算"}), 400
    if scenario == "custom":
        constraints_new, resources_new, changes, error = _custom_patch_from_form(sid, docs)
        if error:
            return jsonify({"error": error}), 400
    else:
        if scenario not in _ADJUST_SCENARIO_KEYS:
            return jsonify({"error": "未知场景"}), 400
        pct = _parse_pct(request.form.get("pct"), default=80, lo=1, hi=100)
        constraints_new, resources_new, changes = _adjust_scenario_patch(
            scenario, pct, docs["constraints"], docs["resources"]
        )
    # 墙钟兜底线程:求解超过 _WHATIF_WALL_BUDGET 即返回 JSON 504,避免网关
    # ~30s 超时把 HTML 错误页甩给浏览器。shortcut: 超时后求解线程仍在后台
    # 跑到自身阶段上限(≤_WHATIF_STAGE1_LIMIT+2×_WHATIF_STAGE23_LIMIT),
    # Lambda 冻结期间不耗 CPU;若超时频发,调小 WHATIF_STAGE*_LIMIT_SEC。
    holder = {}

    def _run_trial():
        try:
            holder["estimate"] = _solve_docs_in_memory(
                constraints_new, resources_new,
                docs["preflight_report"], docs["confirmations"],
                _WHATIF_STAGE1_LIMIT, _WHATIF_STAGE23_LIMIT,
            )
        except Exception as exc:  # noqa: BLE001 - 统一落 JSON 错误
            holder["error"] = exc

    worker = threading.Thread(target=_run_trial, daemon=True)
    worker.start()
    worker.join(_WHATIF_WALL_BUDGET)
    if worker.is_alive():
        return jsonify({
            "error": f"试算超时(超过 {int(_WHATIF_WALL_BUDGET)}s),请稍后重试",
            "code": "whatif_timeout",
        }), 504
    if "error" in holder:
        return jsonify({"error": f"试算失败:{holder['error']}"}), 500
    estimate = holder["estimate"]
    baseline = _load_s3_json(f"sessions/{sid}/solve_result.json") or {}
    base_assigned = baseline.get("num_assigned", 0)
    return jsonify({
        "scenario": scenario,
        "changes": changes,
        "estimated": estimate,
        "baseline_assigned": base_assigned,
        "delta_assigned": estimate.get("num_assigned", 0) - base_assigned,
    })


def _apply_and_rerun(sid, docs, constraints_new, resources_new, changes, *,
                     kind, summary):
    """应用落盘 + 留快照 + 触发重跑(建议卡应用与详细修改重跑共用)。

    返回重定向响应;错误经 flash 呈现(页面居中模态框/toast)。
    """
    actor = (g.current_user or {}).get("email", "")
    _ensure_baseline_version(sid, docs, actor)
    _put_s3_json(f"sessions/{sid}/resources.json", resources_new)
    # constraints.json 同步落盘:状态机 SaveApprovedConstraints 会以同一内容覆盖;
    # 自动代确认失败时规则审核页以本版为基线。
    _put_s3_json(f"sessions/{sid}/constraints.json", constraints_new)
    _save_adjust_version(
        sid, kind=kind, summary=summary, changes=changes,
        constraints_doc=constraints_new, resources_doc=resources_new, actor=actor,
    )
    error, auto_confirmed = _trigger_rerun(sid, constraints_new)
    if error:
        flash(f"调整已保存,但触发重新匹配失败:{error}", "error")
        return redirect(url_for("adjust_page", sid=sid))
    if auto_confirmed:
        flash("已应用调整并触发重新匹配,正在求解…", "info")
    else:
        flash("调整已保存;请在规则审核页确认后开始求解", "info")
    return redirect(url_for("session_status", sid=sid))


@app.route("/session/<sid>/adjust/apply", methods=["POST"])
def adjust_apply(sid):
    """建议卡「应用并重跑」:写入任务数据并直接触发重新求解(跳过逐步确认页)。"""
    scenario = request.form.get("scenario", "")
    docs = _adjust_session_docs(sid)
    if not docs:
        flash("任务数据不完整,无法应用调整", "error")
        return redirect(url_for("result", sid=sid))
    if scenario == "custom":
        constraints_new, resources_new, changes, error = _custom_patch_from_form(sid, docs)
        if error:
            flash(f"详细修改校验失败:{error}", "error")
            return redirect(url_for("adjust_page", sid=sid))
        summary = "手动详细修改"
        kind = "manual"
    else:
        if scenario not in _ADJUST_SCENARIO_KEYS:
            flash("未知调整场景", "error")
            return redirect(url_for("adjust_page", sid=sid))
        pct = _parse_pct(request.form.get("pct"), default=80, lo=1, hi=100)
        constraints_new, resources_new, changes = _adjust_scenario_patch(
            scenario, pct, docs["constraints"], docs["resources"]
        )
        summary = next(
            item["title"] for item in _ADJUST_SCENARIOS if item["key"] == scenario
        )
        if scenario in ("topup", "combo"):
            summary += f"({pct}%)"
        kind = "apply"
    return _apply_and_rerun(
        sid, docs, constraints_new, resources_new, changes,
        kind=kind, summary=summary,
    )


@app.route("/session/<sid>/adjust/topup/whatif", methods=["POST"])
def adjust_topup_whatif(sid):
    """自定义补录试算:叠加计划追加机位后内存真实求解,不写任务数据(拍板-④)。

    时限沿用阶段1 15s/阶段2/3 各 3s + 25s 墙钟(网关 ~30s),与预设场景卡一致;
    未登录经 _XHR_JSON_PATH_RE 返回 JSON 401,超时/异常返回 JSON 可读错误。
    """
    try:
        docs = _adjust_session_docs(sid)
    except Exception as exc:
        # S3/Dynamo 抖动也必须给 JSON(见 adjust_whatif 同源说明)。
        return jsonify({"error": f"任务数据读取失败:{exc}"}), 500
    if not docs:
        return jsonify({"error": "任务数据不完整,无法试算"}), 400
    topups, error = _parse_custom_topups(
        request.form.get("topups", ""), docs["resources"]
    )
    if error:
        return jsonify({"error": error}), 400
    resources_new, changes = _apply_custom_topup(docs["resources"], topups)
    holder = {}

    def _run_trial():
        try:
            holder["estimate"] = _solve_docs_in_memory(
                docs["constraints"], resources_new,
                docs["preflight_report"], docs["confirmations"],
                _WHATIF_STAGE1_LIMIT, _WHATIF_STAGE23_LIMIT,
            )
        except Exception as exc:  # noqa: BLE001 - 统一落 JSON 错误
            holder["error"] = exc

    worker = threading.Thread(target=_run_trial, daemon=True)
    worker.start()
    worker.join(_WHATIF_WALL_BUDGET)
    if worker.is_alive():
        return jsonify({
            "error": f"试算超时(超过 {int(_WHATIF_WALL_BUDGET)}s),请稍后重试",
            "code": "whatif_timeout",
        }), 504
    if "error" in holder:
        return jsonify({"error": f"试算失败:{holder['error']}"}), 500
    estimate = holder["estimate"]
    baseline = _load_s3_json(f"sessions/{sid}/solve_result.json") or {}
    base_assigned = baseline.get("num_assigned", 0)
    return jsonify({
        "scenario": "custom_topup",
        "topups": topups,
        "changes": changes,
        "estimated": estimate,
        "baseline_assigned": base_assigned,
        "delta_assigned": estimate.get("num_assigned", 0) - base_assigned,
    })


@app.route("/session/<sid>/adjust/topup/apply", methods=["POST"])
def adjust_topup_apply(sid):
    """自定义补录「应用并重跑」:计划追加机位叠加写回 + 留快照 + 触发重跑。

    写回字段与机位表格编辑器同一语义同一字段(计划追加机位),规则保持任务现状。
    """
    docs = _adjust_session_docs(sid)
    if not docs:
        flash("任务数据不完整,无法应用调整", "error")
        return redirect(url_for("result", sid=sid))
    topups, error = _parse_custom_topups(
        request.form.get("topups", ""), docs["resources"]
    )
    if error:
        flash(f"自定义补录校验失败:{error}", "error")
        return redirect(url_for("adjust_page", sid=sid))
    resources_new, changes = _apply_custom_topup(docs["resources"], topups)
    return _apply_and_rerun(
        sid, docs, docs["constraints"], resources_new, changes,
        kind="custom_topup", summary=f"自定义补录机位({len(topups)} 行)",
    )


@app.route("/session/<sid>/adjust/dismiss", methods=["POST"])
def adjust_dismiss(sid):
    """建议卡「忽略」:记录后该卡不再提示(只写忽略状态,不改任务数据)。"""
    scenario = request.form.get("scenario", "")
    if scenario not in _ADJUST_SCENARIO_KEYS:
        return jsonify({"error": "未知场景"}), 400
    state = _adjust_state(sid)
    if scenario not in state["dismissed"]:
        state["dismissed"].append(scenario)
    _put_s3_json(f"sessions/{sid}/adjust_state.json", state)
    return jsonify({"ok": True, "dismissed": state["dismissed"]})


@app.route("/session/<sid>/adjust/rollback", methods=["POST"])
def adjust_rollback(sid):
    """一键回退到任一历史版本:恢复快照数据并触发重跑(拍板-③)。"""
    vid = request.form.get("version_id", "")
    version = _load_adjust_version(sid, vid)
    if not version:
        flash("历史版本不存在,无法回退", "error")
        return redirect(url_for("adjust_page", sid=sid))
    docs = _adjust_session_docs(sid)
    if not docs:
        flash("任务数据不完整,无法回退", "error")
        return redirect(url_for("adjust_page", sid=sid))
    constraints_new = version["constraints"]
    resources_new = version["resources"]
    changes = _diff_resources_seats(docs["resources"], resources_new) or ["恢复为快照版本"]
    return _apply_and_rerun(
        sid, docs, constraints_new, resources_new, changes,
        kind="rollback",
        summary=f"回退到 {version.get('time', '')} 的版本({version.get('summary', '')})",
    )


@app.route("/session/<sid>/download/<filename>")
def download(sid, filename):
    """下载 solution.csv 或 stats.csv"""
    allowed = {"solution.csv", "stats.csv"}
    if filename not in allowed:
        flash("文件不存在", "error")
        return redirect(url_for("result", sid=sid))
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=f"sessions/{sid}/{filename}")
        content = obj["Body"].read()
        # 必须用 octet-stream 让 LWA/API Gateway 按二进制透传:
        # text/csv 会被按文本重编码,UTF-8 BOM 在传输中丢失,Excel 打开中文乱码。
        return send_file(io.BytesIO(content), download_name=filename,
                         as_attachment=True, mimetype="application/octet-stream")
    except ClientError:
        flash("文件尚未生成", "error")
        return redirect(url_for("result", sid=sid))


@app.route("/api/status/<sid>")
def api_status(sid):
    """AJAX 轮询接口，返回当前步骤状态"""
    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    exec_status = _get_execution_status(meta.get("execution_arn", ""))

    review_constraints = _load_s3_json(f"sessions/{sid}/review_constraints.json")
    review_resources = _load_s3_json(f"sessions/{sid}/review_resources.json")
    solve_result = _load_s3_json(f"sessions/{sid}/solve_result.json")

    step = "extracting"
    if review_resources:
        step = "review_resources"
    elif review_constraints:
        step = "review_constraints"
    elif solve_result:
        step = "done"

    return {"step": step, "exec_status": exec_status}


# ─── API Gateway JSON API ──────────────────────────────────────────────────────


def _api_constraints(sid):
    review = _load_s3_json(f"sessions/{sid}/review_constraints.json")
    if not review:
        return None, None
    approved = _load_s3_json(f"sessions/{sid}/constraints.json")
    validated = _load_s3_json(f"sessions/{sid}/constraints_validated.json")
    data = approved or validated or _load_s3_json(f"sessions/{sid}/constraints_llm.json") or {}
    if approved and not data.get("validation") and isinstance(validated, dict):
        data = dict(data)
        data["validation"] = validated.get("validation", {})
    constraints = data.get("constraints", [])
    if not constraints:
        extracted = []
        for name, details in data.get("核心约束", {}).items():
            extracted.append({
                "category": name,
                "description": details.get("规则描述", ""),
                "kind": "hard",
                "weight": 100,
            })
        for rule in data.get("特殊规则", []):
            if isinstance(rule, dict):
                priority = rule.get("优先级", "中")
                extracted.append({
                    "category": "特殊规则",
                    "description": rule.get("规则", ""),
                    "kind": "hard" if priority == "高" else "soft",
                    "weight": 100 if priority == "高" else 50,
                })
        constraints = extracted
    return review, {
        "version": data.get("version", 1),
        "constraints": constraints,
        "validation": data.get("validation", {}),
    }


def _api_resources(sid):
    review = _load_s3_json(f"sessions/{sid}/review_resources.json")
    if not review:
        return None, None
    approved = _load_s3_json(f"sessions/{sid}/resources.json")
    if approved and approved.get("resources"):
        return review, approved

    def safe(data, key):
        # people_llm.json 与 lcc_llm.json 都可能以数组形式存储。
        if isinstance(data, list):
            return data if key in {"persons", "airlines"} else []
        return (data or {}).get(key, [])

    people = _load_s3_json(f"sessions/{sid}/people_llm.json")
    flights = _load_s3_json(f"sessions/{sid}/flights_llm.json")
    conns = _load_s3_json(f"sessions/{sid}/connections_llm.json")
    lcc = _load_s3_json(f"sessions/{sid}/lcc_llm.json")
    resources = {
        "version": 1,
        "resources": {
            "person": safe(people, "persons"),
            "flight": safe(flights, "flights"),
            "flight_pair": safe(flights, "flight_pairs"),
            "connection": safe(conns, "connections"),
            "airline": safe(lcc, "airlines"),
        },
    }
    legs = safe(flights, "legs")
    if legs:
        resources["resources"]["leg"] = legs
    return review, resources


def _api_delete(key):
    try:
        s3.delete_object(Bucket=BUCKET, Key=key)
    except ClientError:
        pass


def _cors_allowed_origins():
    """API 跨域放行名单(2026-12-30 审查建议-3)。

    缺省只放行 deploy/config.json 的 CloudFront 域名(WEB_ORIGIN);
    WEB_ALLOWED_ORIGIN(逗号分隔)可显式覆盖;不再缺省 `*` 反射任意 Origin。
    无任何放行配置时不发 Allow-Origin 头,浏览器跨域调用默认被拒绝。
    """
    raw = os.environ.get("WEB_ALLOWED_ORIGIN", "")
    origins = [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]
    if not origins and WEB_ORIGIN:
        origins = [WEB_ORIGIN]
    return origins


@app.after_request
def _api_cors(response):
    if request.path.startswith("/api/"):
        origin = request.headers.get("Origin", "").rstrip("/")
        if origin and origin in _cors_allowed_origins():
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Authorization,Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET,POST,PUT,DELETE,OPTIONS"
        response.headers["Access-Control-Max-Age"] = "600"
    return response


@app.route("/api/<path:_path>", methods=["OPTIONS"])
def api_options(_path):
    return ("", 204)


@app.route("/api/auth/me")
def api_auth_me():
    user = g.current_user
    return jsonify({
        "sub": user.get("sub"),
        "email": user.get("email", ""),
        "status": user.get("status", "pending"),
        "role": user.get("role", "user"),
        "is_admin": _is_admin(user),
        "default_admin": user.get("email", "").lower() == DEFAULT_ADMIN_EMAIL,
    })


_USER_ACTIONS = {
    "activate": ("status", "active"),
    "disable": ("status", "disabled"),
    "grant_admin": ("role", "admin"),
    "revoke_admin": ("role", "user"),
}


def _validate_user_action(record, action, actor_sub):
    """校验用户管理操作；返回错误消息，None 表示可执行。页面与 API 共用。"""
    protected = record.get("email", "").lower() == DEFAULT_ADMIN_EMAIL
    if protected and action in {"disable", "revoke_admin"}:
        return "默认管理员不能被停用或取消管理员权限"
    if record.get("sub") == actor_sub and action in {"disable", "revoke_admin"}:
        return "不能移除当前登录管理员自己的权限"
    if action not in _USER_ACTIONS:
        return "action 必须是 activate、disable、grant_admin 或 revoke_admin"
    return None


def _apply_user_action(sub, action):
    field, value = _USER_ACTIONS[action]
    user_table.update_item(
        Key={"sub": sub},
        UpdateExpression=f"SET #{field} = :value, updated_at = :now",
        ExpressionAttributeNames={f"#{field}": field},
        ExpressionAttributeValues={":value": value, ":now": _now_iso()},
    )


@app.route("/admin/users")
def admin_users():
    return render_template(
        "admin_users.html",
        users=_list_user_records(),
        default_admin_email=DEFAULT_ADMIN_EMAIL,
        current_sub=g.current_user.get("sub"),
        active_page="admin",
    )


@app.route("/admin/users/<sub>", methods=["POST"])
def admin_update_user(sub):
    if not re.fullmatch(r"[A-Za-z0-9-]{10,128}", sub):
        flash("用户标识无效", "error")
        return redirect(url_for("admin_users"))
    record = _load_user_record(sub)
    if not record:
        flash("用户不存在", "error")
        return redirect(url_for("admin_users"))
    action = request.form.get("action", "")
    error = _validate_user_action(record, action, g.current_user.get("sub"))
    if error:
        flash(error, "error")
        return redirect(url_for("admin_users"))
    _apply_user_action(sub, action)
    flash(f"已对 {record.get('email', sub)} 执行操作：{action}", "success")
    return redirect(url_for("admin_users"))


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.route("/admin/users/create", methods=["POST"])
def admin_create_user():
    """管理员新增用户：Cognito 建号并发邀请邮件(含临时密码),用户表直接置为已激活。

    用户池已收紧为仅管理员可创建(AllowAdminCreateUserOnly),自助注册入口关闭。
    返回 JSON,由页面模态框 fetch 提交并把错误显示在框内。
    """
    email = (request.form.get("email") or "").strip().lower()
    role = request.form.get("role", "user")
    if not _EMAIL_RE.fullmatch(email):
        return jsonify({"error": "邮箱格式无效"}), 400
    if role not in {"user", "admin"}:
        return jsonify({"error": "角色必须是 user 或 admin"}), 400
    if not COGNITO_USER_POOL_ID:
        return jsonify({"error": "未配置 Cognito 用户池，无法创建用户"}), 500
    try:
        resp = cognito_idp.admin_create_user(
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=email,
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
            ],
            # AWS 枚举要求大写 EMAIL;小写会被服务端校验拒绝(用户未创建)
            DesiredDeliveryMediums=["EMAIL"],
        )
    except ClientError as exc:
        error = exc.response.get("Error", {})
        if error.get("Code") == "UsernameExistsException":
            return jsonify({"error": f"邮箱 {email} 已存在（Cognito 中已有该用户），可直接在列表中管理"}), 409
        return jsonify({"error": f"Cognito 创建用户失败：{error.get('Message') or error.get('Code')}"}), 502
    attributes = {a["Name"]: a["Value"] for a in resp.get("User", {}).get("Attributes", [])}
    sub = attributes.get("sub")
    if not sub:
        return jsonify({"error": "Cognito 已创建用户但未返回用户标识(sub)，请到 Cognito 控制台核对"}), 502
    now = _now_iso()
    try:
        # 管理员显式添加无需再走待激活审批,直接激活;注册时间取当前
        user_table.put_item(Item={
            "sub": sub,
            "email": email,
            "status": "active",
            "role": role,
            "created_at": now,
            "updated_at": now,
        })
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        return jsonify({
            "error": f"Cognito 用户已创建并发出邀请邮件，但本系统用户表写入失败（{code}），"
                     "请检查 DynamoDB 权限后到 Cognito 控制台核对，必要时重新创建",
        }), 502
    return jsonify({"ok": True, "email": email, "sub": sub})


@app.route("/api/admin/users")
def api_admin_users():
    return jsonify({
        "users": [
            {
                "sub": item.get("sub"),
                "email": item.get("email", ""),
                "status": item.get("status", "pending"),
                "role": item.get("role", "user"),
                "created_at": item.get("created_at", ""),
                "updated_at": item.get("updated_at", ""),
                "default_admin": item.get("email", "").lower() == DEFAULT_ADMIN_EMAIL,
            }
            for item in _list_user_records()
        ]
    })


@app.route("/api/admin/users/<sub>", methods=["POST"])
def api_admin_update_user(sub):
    if not re.fullmatch(r"[A-Za-z0-9-]{10,128}", sub):
        return jsonify({"error": "用户标识无效"}), 400
    record = _load_user_record(sub)
    if not record:
        return jsonify({"error": "用户不存在"}), 404
    action = (request.get_json(silent=True) or {}).get("action", "")
    error = _validate_user_action(record, action, g.current_user.get("sub"))
    if error:
        return jsonify({"error": error}), 400
    _apply_user_action(sub, action)
    return jsonify({"ok": True, "user": _load_user_record(sub)})


@app.route("/api/sessions")
def api_sessions():
    return jsonify(_list_sessions(g.current_user))


@app.route("/api/upload", methods=["POST"])
def api_upload():
    rules_file = request.files.get("rules")
    hb_file = request.files.get("hb")
    if not rules_file or not hb_file:
        return jsonify({"error": "请同时上传规则表和航班表"}), 400

    sid = uuid.uuid4().hex[:12]
    s3.upload_fileobj(rules_file, BUCKET, f"sessions/{sid}/rules.xlsx")
    s3.upload_fileobj(hb_file, BUCKET, f"sessions/{sid}/hb.xlsx")
    exec_resp = sfn.start_execution(
        stateMachineArn=SM_ARN,
        name=f"cyts-{sid}",
        input=json.dumps({"session_id": sid}),
    )
    _put_s3_json(f"sessions/{sid}/meta.json", {
        "session_id": sid,
        "owner_sub": g.current_user["sub"],
        "owner_email": g.current_user.get("email", ""),
        "execution_arn": exec_resp["executionArn"],
        "step": "extracting",
        "created_at": exec_resp["startDate"].isoformat(),
    })
    return jsonify({"session_id": sid}), 201


@app.route("/api/session/<sid>")
def api_session(sid):
    meta = _load_s3_json(f"sessions/{sid}/meta.json")
    if not meta:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({
        "meta": meta,
        "exec_status": _get_execution_status(meta.get("execution_arn", "")),
        "step": _derive_step(sid, meta),
        "failure": _get_failure_info(sid, meta),
        "session_id": sid,
    })


@app.route("/api/session/<sid>/delete", methods=["POST", "DELETE"])
def api_delete_session(sid):
    """API endpoint for the static frontend to delete one session."""
    if not _SESSION_ID_RE.fullmatch(sid):
        return jsonify({"error": "任务编号无效"}), 400

    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    execution_arn = meta.get("execution_arn")
    if execution_arn and _get_execution_status(execution_arn) == "RUNNING":
        try:
            sfn.stop_execution(
                executionArn=execution_arn,
                cause="用户删除历史任务",
            )
        except ClientError as exc:
            return jsonify({
                "error": "停止任务失败，未删除数据",
                "code": exc.response.get("Error", {}).get("Code", "AWS错误"),
            }), 409

    try:
        deleted = _delete_session_objects(sid)
    except (ClientError, ValueError, RuntimeError) as exc:
        return jsonify({"error": f"删除任务失败：{exc}"}), 500
    return jsonify({"ok": True, "deleted": deleted})


@app.route("/api/session/<sid>/review/constraints", methods=["GET", "POST"])
def api_review_constraints(sid):
    review, data = _api_constraints(sid)
    if not review:
        return jsonify({"error": "规则数据尚未就绪"}), 404
    if request.method == "GET":
        return jsonify({
            "constraints": data["constraints"],
            "version": data["version"],
            "validation": data.get("validation", {}),
        })

    payload = request.get_json(silent=True) or {}
    parsed = {
        "version": payload.get("version", data.get("version", 1)),
        "constraints": payload.get("constraints", []),
        "validation": data.get("validation", {}),
    }
    gate = _preflight_gate(sid)
    if gate:
        return jsonify({
            "error": _preflight_gate_message(gate),
            "code": "preflight_blocked",
            "preflight": gate,
        }), 409
    task_token = review["task_token"]
    if task_token.startswith("fake-"):
        _put_s3_json(f"sessions/{sid}/constraints.json", parsed)
        _put_s3_json(f"sessions/{sid}/solve_result.json", {
            "status": "TEST_MODE", "message": "测试模式：未实际运行求解器",
            "num_assigned": 0, "convenience_score": 0, "cost_score": 0,
        })
        step = "done"
    else:
        sfn.send_task_success(
            taskToken=task_token,
            output=json.dumps({"constraints_json": parsed}, ensure_ascii=False),
        )
        step = "solving"
    _api_delete(f"sessions/{sid}/review_constraints.json")
    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    meta["step"] = step
    _put_s3_json(f"sessions/{sid}/meta.json", meta)
    return jsonify({"ok": True})


@app.route("/api/session/<sid>/review/resources", methods=["GET", "POST"])
def api_review_resources(sid):
    review, data = _api_resources(sid)
    if not review:
        return jsonify({"error": "资源数据尚未就绪"}), 404
    if request.method == "GET":
        payload = dict(data)
        payload["preflight"] = _preflight_state(sid)
        payload["itinerary"] = _itinerary_resource_view(data, payload["preflight"])
        return jsonify(payload)

    parsed = request.get_json(silent=True)
    if not isinstance(parsed, dict):
        return jsonify({"error": "资源数据必须是 JSON 对象"}), 400
    try:
        parsed = normalize_resources_document(
            parsed,
            person_required_fields=_person_required_fields_for_session(sid),
        )
        parsed = _attach_execution_config(sid, parsed)
    except ResourceValidationError as exc:
        return jsonify({"error": f"资源校验失败：{exc}"}), 400

    blocked = _preflight_gate(sid)
    if blocked:
        return jsonify({
            "error": _preflight_gate_message(blocked),
            "code": "preflight_blocked",
            "preflight": blocked,
        }), 409

    # 完整资源直接持久化到 S3；Step Functions callback 仅传递控制信息。
    resource_key = f"sessions/{sid}/resources.json"
    _put_s3_json(resource_key, parsed)
    task_token = review["task_token"]
    if task_token.startswith("fake-"):
        _put_s3_json(f"sessions/{sid}/review_constraints.json", {
            "session_id": sid,
            "step": "constraints",
            "task_token": "fake-token",
        })
        step = "review_constraints"
    else:
        try:
            sfn.send_task_success(
                taskToken=task_token,
                output=json.dumps({"resources_key": resource_key}),
            )
        except ClientError as exc:
            return jsonify({
                "error": "资源已保存，但恢复工作流失败，请重试",
                "code": exc.response["Error"].get("Code", "AWS错误"),
            }), 409
        step = "review_constraints"
    _api_delete(f"sessions/{sid}/review_resources.json")
    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    meta["step"] = step
    _put_s3_json(f"sessions/{sid}/meta.json", meta)
    return jsonify({"ok": True})


@app.route("/api/session/<sid>/preflight")
def api_preflight(sid):
    state = _preflight_state(sid)
    if not state:
        return jsonify({"error": "该任务没有预检报告"}), 404
    return jsonify(state)


# 页面路由由网关 catch-all 放行后校验 HttpOnly Cookie；API 路由保留给带 Bearer token 的 SPA。
@app.route("/session/<sid>/preflight/confirm", methods=["POST"])
@app.route("/api/session/<sid>/preflight/confirm", methods=["POST"])
def api_preflight_confirm(sid):
    report = _load_s3_json(f"sessions/{sid}/preflight_report.json")
    if not report:
        return jsonify({"error": "该任务没有预检报告"}), 404
    payload = request.get_json(silent=True) or {}
    issue_id = str(payload.get("issue_id") or "").strip()
    value = str(payload.get("value") or "").strip()
    if not issue_id or not value:
        return jsonify({"error": "issue_id 和 value 不能为空"}), 400
    store = _load_s3_json(f"sessions/{sid}/preflight_confirmations.json")
    if not store:
        store = new_confirmation_store(report.get("file_version", ""))
    actor = (g.current_user or {}).get("email", "unknown")
    store, _ = _ensure_current_confirmation_store(
        sid, report, store, actor=actor
    )
    try:
        store = confirm_issue(
            store,
            report,
            issue_id,
            confirmed_by=actor,
            value=value,
            note=str(payload.get("note") or ""),
        )
    except StaleConfirmationError as exc:
        return jsonify({"error": str(exc), "code": "stale_confirmation"}), 409
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    _put_s3_json(f"sessions/{sid}/preflight_confirmations.json", store)
    if store.get("audit"):
        _append_preflight_audit(sid, store["audit"][-1])
    state = evaluate_preflight(report, store)
    state["report"] = report
    return jsonify(state)


@app.route("/api/session/<sid>/result")
def api_result(sid):
    solve_result = _load_s3_json(f"sessions/{sid}/solve_result.json")
    if not solve_result:
        return jsonify({"error": "航班分配尚未完成"}), 404
    preflight = _preflight_state(sid)
    itinerary_view = _itinerary_resource_view(
        _load_itinerary_resources(sid), preflight
    )
    return jsonify({
        "result": solve_result,
        "can_decide": _load_s3_json(f"sessions/{sid}/review_decision.json") is not None,
        "preflight": preflight,
        "itinerary": itinerary_view,
        "is_new_format": bool(preflight) or itinerary_view["is_itinerary"],
    })


@app.route("/api/session/<sid>/decide", methods=["POST"])
def api_decide(sid):
    decision = _load_s3_json(f"sessions/{sid}/review_decision.json")
    if not decision:
        return jsonify({"error": "当前任务无法执行该操作"}), 404
    payload = request.get_json(silent=True) or {}
    action = payload.get("action", "")
    if action not in {"loop", "finish"}:
        return jsonify({"error": "action 必须是 loop 或 finish"}), 400

    task_token = decision["task_token"]
    if not task_token.startswith("fake-"):
        sfn.send_task_success(
            taskToken=task_token,
            output=json.dumps({"action": action}, ensure_ascii=False),
        )
    _api_delete(f"sessions/{sid}/review_decision.json")
    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    if action == "loop":
        for key in ["solve_result.json", "solution.csv", "stats.csv"]:
            _api_delete(f"sessions/{sid}/{key}")
        meta["step"] = "reviewing_constraints"
    else:
        meta["step"] = "finished"
    _put_s3_json(f"sessions/{sid}/meta.json", meta)
    return jsonify({"ok": True, "action": action})


@app.route("/api/session/<sid>/download/<filename>")
def api_download(sid, filename):
    if filename not in {"solution.csv", "stats.csv"}:
        return jsonify({"error": "文件不存在"}), 404
    key = f"sessions/{sid}/{filename}"
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        url = s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": BUCKET, "Key": key},
            ExpiresIn=900,
        )
        return jsonify({"url": url})
    except ClientError:
        return jsonify({"error": "文件尚未生成"}), 404


if __name__ == "__main__":
    # 默认安全:仅绑回环地址、关闭调试器;需要局域网访问或调试时显式用
    # 环境变量打开(2026-12-30 审查建议-2),避免直接运行时暴露 Werkzeug
    # 调试器并监听全网卡。
    _debug = os.environ.get("FLASK_DEBUG", "").lower() in {"1", "true", "yes"}
    _host = os.environ.get("FLASK_HOST", "127.0.0.1")
    _port = int(os.environ.get("FLASK_PORT", "5001"))
    app.run(host=_host, port=_port, debug=_debug)
