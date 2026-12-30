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
from pipeline.resources import Resource, allowed_cabins, resolve_cabin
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
    # JSON 端点（/api/ 前缀）鉴权失败一律给 JSON 错误;
    # 页面请求才 302/渲染 HTML。
    is_json_endpoint = request.path.startswith("/api/")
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

    # 机位看板入口:新格式任务且已求解(与看板页准入口径一致,
    # 与是否有未分配人员无关)
    board_available = False
    if step in ("done", "finished"):
        board_available = bool(_load_s3_json(f"sessions/{sid}/solve_result.json")) \
            and _is_itinerary_resources(_load_itinerary_resources(sid))

    return render_template("session.html",
                           meta=meta,
                           exec_status=exec_status,
                           step=step,
                           sid=sid,
                           failure=failure,
                           board_available=board_available,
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


# ── 决策回路借用件(看板「调整机位」链路) ──────────────────────────────────
# 断点与补齐(2026-12-30 链路核对实测):状态机「重新调整」回路只重挂规则等待
# (CheckReviewDecision loop -> WaitForConstraintReview),资源确认页在回路中
# 永远拿不到 task token(首轮的 WaitForResourceReview 不重走),完成后确认按钮
# 不可用。补齐:资源确认页在决策等待下借用 review_decision.json 的 token 进入
# 回路,确认时回传 {"action": "loop"}(与结果页「重新调整」完全同一输出),
# 状态机随后照常重挂规则等待;规则确认页再回传 constraints_json 触发 Solve。
# 两个 token 各自原生语义消费一次,状态机/solver 零改动,不借用已删除的
# _trigger_rerun / _apply_and_rerun。
def _resources_review_doc(sid):
    """资源确认页的等待文档:优先状态机写入的 review_resources.json(首轮);
    缺失且任务处于结果决策等待时,借用决策等待的 task token 合成一份
    (看板「调整机位」落点;via 标记区分,确认提交即回传 loop 动作进入
    重跑回路,先资源后规则顺序与首轮一致)。合成件不落盘,避免污染步骤推断。
    """
    review = _load_s3_json(f"sessions/{sid}/review_resources.json")
    if review:
        return review
    decision = _load_s3_json(f"sessions/{sid}/review_decision.json")
    if not decision:
        return None
    return {
        "session_id": sid,
        "step": "resources",
        "task_token": decision["task_token"],
        "via": "loop_decision_token",
    }



@app.route("/session/<sid>/review/resources", methods=["GET", "POST"])
def review_resources(sid):
    """人工审核资源：展示 LLM 提取结果，允许编辑后提交。"""
    review = _resources_review_doc(sid)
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

        # 服务端校验:已预订团位/计划追加/备注剩余公务舱只收非负整数
        # (空值视为空白,负数/小数/非数字一律拒绝)。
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
        # 首次确认留原始机位快照(弹窗改动持久标记基线;已存在不覆盖)
        _snapshot_original_resources(sid, parsed)
        task_token = review["task_token"]
        # 回路借用件(看板「调整机位」):token 属决策等待,回传 loop 动作
        # 进入重跑回路(与结果页「重新调整」同一语义);否则按首轮回传资源键。
        loop_via_decision = review.get("via") == "loop_decision_token"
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
            output = {"action": "loop"} if loop_via_decision else {
                "resources_key": resource_key,
            }
            try:
                sfn.send_task_success(
                    taskToken=task_token,
                    output=json.dumps(output, ensure_ascii=False),
                )
            except ClientError as exc:
                flash(
                    "资源已保存，但恢复工作流失败，请重试："
                    f"{exc.response['Error'].get('Code', 'AWS错误')}",
                    "error",
                )
                return redirect(url_for("review_resources", sid=sid))
            if loop_via_decision:
                # 与 decide 一致:决策 token 已消费,删除其等待文件
                _api_delete(f"sessions/{sid}/review_decision.json")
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


# ── 看板结果摘要条(拍板 2026-12-31 缺口-1) ─────────────────────────────
# 摘要条显示本次已分/未分大数(实时解析最新 solution.csv,与结果页同源),
# 以及与前次求解人数的增减徽标;前次人数在重跑触发时记录(只记人数不记
# 名单,prev_board_summary.json),重跑完成后徽标自动算出增减;无前次记录
# 时只显示本次数。点摘要条跳结果页。
_PREV_BOARD_SUMMARY_KEY = "prev_board_summary.json"


def _board_summary_counts(sid):
    """实时解析最新 solution.csv 统计已分/未分人数;产物缺失/解析失败返回 None。"""
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=f"sessions/{sid}/solution.csv")
        text = obj["Body"].read().decode("utf-8-sig")
    except Exception:
        return None
    assigned = 0
    unassigned = 0
    for rec in csv.DictReader(io.StringIO(text)):
        if _row_is_unassigned(rec):
            unassigned += 1
        else:
            assigned += 1
    return {"assigned": assigned, "unassigned": unassigned}


def _snapshot_prev_board_summary(sid):
    """重跑触发时记录前次求解人数(只记人数与时间,不记名单),供摘要条算增减。
    当前无求解产物时不动,徽标继续对照上一次成功记录。"""
    counts = _board_summary_counts(sid)
    if counts is None:
        return
    counts["recorded_at"] = datetime.now(timezone.utc).isoformat()
    _put_s3_json(f"sessions/{sid}/{_PREV_BOARD_SUMMARY_KEY}", counts)


def _prev_board_summary(sid):
    """读取前次求解人数记录;缺失/形状不对返回 None(摘要条不显示徽标)。"""
    prev = _load_s3_json(f"sessions/{sid}/{_PREV_BOARD_SUMMARY_KEY}")
    if not isinstance(prev, dict):
        return None
    if not all(isinstance(prev.get(k), int) and not isinstance(prev.get(k), bool)
               for k in ("assigned", "unassigned")):
        return None
    return prev


# ── 弹窗改动持久标记的原始值基线(拍板 2026-12-31) ─────────────────────────
# 标记基准从「当前任务现值」改为「原始上传确认的机位值」:首次确认资源时
# 留存一份快照(resources_original.json),只在首次写 resources.json 的同一
# 落点写一次,之后任何写路径(确认回路/看板弹窗)都不覆盖;老任务没有快照,
# 退回原始上传文件的提取结果(flights_llm.json 的 flight_pairs,确认/弹窗
# 写路径从不动它);两者都拿不到则不渲染基线,模板退回现值比对,不造数据。
_ORIGINAL_RESOURCES_KEY = "resources_original.json"


def _snapshot_original_resources(sid, parsed):
    """首次确认时留存原始机位快照;已存在不覆盖(保持首次口径)。"""
    if _load_s3_json(f"sessions/{sid}/{_ORIGINAL_RESOURCES_KEY}") is None:
        _put_s3_json(f"sessions/{sid}/{_ORIGINAL_RESOURCES_KEY}", parsed)


def _seat_baseline_pairs(sid):
    """弹窗持久标记的原始值基线 flight_pair 列表;拿不到可靠原始值返回 None。"""
    original = _load_s3_json(f"sessions/{sid}/{_ORIGINAL_RESOURCES_KEY}")
    pairs = ((original or {}).get("resources") or {}).get("flight_pair")
    if pairs:
        return pairs
    flights = _load_s3_json(f"sessions/{sid}/flights_llm.json")
    return (flights or {}).get("flight_pairs") or None


def _original_seat_map(pairs):
    """{方案ID: {已预订团位/计划追加机位/备注剩余公务舱}} 原始值映射(弹窗比对用)。"""
    out = {}
    for fp in pairs or []:
        attrs = fp.get("attrs") or {}
        out[str(fp.get("id"))] = {
            "已预订团位": attrs.get("已预订团位") or {},
            "计划追加机位": attrs.get("计划追加机位") or {},
            "备注剩余公务舱": attrs.get("备注剩余公务舱"),
        }
    return out


# ── 结果页候选生死矩阵(方案 x F/C/Y 三舱) ──────────────────────────────────
# 口径与求解器完全同源:有效机位复用 pipeline.effective 的计算
# (已预订+追加、空白=不可用、共享段合并 min、备注帽只帽本方案),
# 上限=floor(逐段机位 x 客座率系数),占用=stats.csv 逐航段已分配,
# 方案用量=solution.csv 逐方案舱位已分人数。重跑后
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


def _matrix_classify_cell(pair, cabin, leg_view, max_ratio, leg_used, pair_used,
                          unassigned_total=0):
    """逐格分类:空白 > 备注封死(备注=0/帽已用尽) > 占满 > 活(标剩余量)。

    返回 {status, text, shared};shared 由调用方补(共享航班标记)。
    占满格额外带 suggest_extra(死格预填建议追加量,口径见下)。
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
    binding = (0, 0, None)
    for leg_id in legs:
        cap = leg_view.by_id[leg_id].capacities.get(cabin)
        limit = int(math.floor(cap * max_ratio))
        used = leg_used.get(leg_id, {}).get(cabin, 0)
        rem = limit - used
        if worst_rem is None or rem < worst_rem:
            worst_rem = rem
            binding = (used, limit, leg_id)
    if worst_rem is not None and worst_rem <= 0:
        used, limit, bind_leg = binding
        cell = {"status": "full", "text": f"占满 {used}/{limit}", "shared": None}
        # 死格预填(占满格,拍板 2026-12-31 缺口-2):建议追加量 = 当前未分
        # 人数全部经该舱位安置所需容量缺口折算机位
        # = ceil((占用+未分)/客座率系数) − 当前容量(binding 段),至少 1。
        # 只是起点,用户可改;未考虑其他舱位/方案分流,偏上限。
        cap = leg_view.by_id[bind_leg].capacities.get(cabin) or 0
        need = math.ceil((used + unassigned_total) / max_ratio) - cap
        cell["suggest_extra"] = max(1, need)
        return cell
    remaining = worst_rem if worst_rem is not None else 0
    if remark_caps:
        remaining = min(remaining, min(remark_caps) - pair_used)
    return {"status": "alive", "text": f"剩 {remaining}", "shared": None}


def _matrix_suggest_reserved(pair, leg_view):
    """建议补录量(死格预填与一键修复同一口径,拍板 2026-12-31):
    该方案各航段该舱位总承运人数最小值 x25% 向下取整;只是起点,
    用户可改;总承运缺失的舱位不给建议。"""
    suggest = {}
    for cabin in _MATRIX_CABINS:
        totals = [
            leg_view.by_id[leg_id].total_capacities.get(cabin)
            for leg_id in leg_view.pair_legs.get(pair.id, [])
        ]
        totals = [t for t in totals
                  if isinstance(t, (int, float))
                  and not isinstance(t, bool) and t > 0]
        if totals:
            suggest[cabin] = int(min(totals) * 0.25)
    return suggest


def _result_matrix(sid):
    """结果页候选生死矩阵;任务未求解/产物缺失/旧格式/异常时返回 None(占位)。

    数据全部实时读当前任务文档:resources.json(调整后的最新机位)、
    constraints.json(当前客座率上限)、stats.csv(当前占用)、
    solution.csv(当前逐方案用量)、预检报告+确认(有效口径派生)。
    """
    docs = _session_docs(sid)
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

        # tempfile 目录仅承载 load_resources 的文件形参。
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
    unassigned_total = 0
    try:
        sol_obj = s3.get_object(Bucket=BUCKET, Key=f"sessions/{sid}/solution.csv")
        sol_text = sol_obj["Body"].read().decode("utf-8-sig")
        for rec in csv.DictReader(io.StringIO(sol_text)):
            if _row_is_unassigned(rec):
                unassigned_total += 1
                continue
            cabin = (rec.get("舱位") or "").strip()
            if cabin not in _MATRIX_CABINS:
                continue
            pair_id = f"PAIR-{rec.get('口岸', '')}-{rec.get('方案序号', '')}"
            usage = pair_usage.setdefault(pair_id, {})
            usage[cabin] = usage.get(cabin, 0) + 1
    except Exception:
        pair_usage = {}
        unassigned_total = 0
    # 跨方案共享物理航段(被两个及以上方案引用,如北京-4/上海-5 的 AF1025)
    ref_pairs: dict = {}
    for pair in resources.flight_pairs:
        for leg_id in leg_view.pair_legs.get(pair.id, []):
            ref_pairs.setdefault(leg_id, set()).add(pair.id)
    shared_legs = {lid: pids for lid, pids in ref_pairs.items() if len(pids) > 1}
    rows = []
    shared_marks: dict = {}
    # 一键修复勾选预填(拍板 2026-12-31):全部方案的建议补录量,与死格预填同一口径
    suggest_all: dict = {}
    for pair in resources.flight_pairs:
        attrs = pair.attrs if hasattr(pair, "attrs") else {}
        airlines = attrs.get("航空公司") or ""
        port = attrs.get("口岸") or ""
        plan_index = attrs.get("方案序号", "")
        name = f"{port}-{plan_index}" if port else pair.id
        suggest_all[pair.id] = _matrix_suggest_reserved(pair, leg_view)
        if _matrix_pair_all_blank(pair, leg_view):
            label = "已预订+追加全空白 -> 整案不可用"
            if "阿联酋" in airlines:
                label = f"EK {label}"
            # 死格预填(整案不可用行,拍板 2026-12-31 缺口-2):建议补录量
            # = 该方案各航段该舱位总承运人数最小值 x 25% 取整;只是起点,
            # 用户可改;总承运缺失的舱位不给建议。
            suggest_reserved = suggest_all[pair.id]
            rows.append({"pair_id": pair.id, "name": name, "airlines": airlines,
                         "all_blank": True, "blank_label": label, "cells": None,
                         "suggest_reserved": suggest_reserved})
            continue
        cells = {}
        for cabin in _MATRIX_CABINS:
            cell = _matrix_classify_cell(
                pair, cabin, leg_view, max_ratio, leg_used,
                (pair_usage.get(pair.id) or {}).get(cabin, 0),
                unassigned_total,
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
            "shared_notes": shared_notes, "suggest": suggest_all}


# ── 缺口指引条 + 未分配名单需求舱位增强(拍板 2026-12-31) ─────────────────────
# 两个痛点:看板上看不出该往哪些舱位调、未分配名单看不出每人要什么舱。
# 口径与求解器同源:需求舱位=resolve_cabin(人员职级规则的可乘坐舱位,
# 可降不可升),可坐舱位=allowed_cabins;候选=全部方案对 x 可坐舱位
# (与求解器 unit x 全部 pair 候选变量、结果页 13 候选对同一口径);
# 格子生死复用 _result_matrix/_matrix_classify_cell 同一套机位计算,
# 数字全部实时读当前任务文档,不写死。旧格式/产物缺失时不显示新内容。
_NEED_CABIN_NAMES = {"F": "头等舱", "C": "商务舱", "Y": "经济舱"}


def _person_cabin_index(resources_doc):
    """resources.json 人员职级规则:{人员ID: 可乘坐舱位原文}。"""
    persons = ((resources_doc or {}).get("resources") or {}).get("person") or []
    index = {}
    for p in persons:
        if not isinstance(p, dict):
            continue
        pid = p.get("id")
        requested = (p.get("attrs") or {}).get("可乘坐舱位")
        if pid and isinstance(requested, str) and requested.strip():
            index[str(pid)] = requested.strip()
    return index


def _cabin_need(requested):
    """从人员职级规则(可乘坐舱位)读需求舱位与可坐舱位,与求解器同口径。

    返回 {"demand": 必坐舱位, "allowed": [可坐舱位...]};无法解析返回 None。
    """
    if not requested:
        return None
    try:
        person = Resource(id="-", attrs={"可乘坐舱位": requested})
        return {"demand": resolve_cabin(person), "allowed": allowed_cabins(person)}
    except Exception:
        return None


def _need_label(requested, need):
    """需求舱位列文案:商务舱(可坐 C/Y)/经济舱(Y)/头等舱(可坐 F/C/Y)。"""
    allowed = need["allowed"]
    if len(allowed) > 1:
        return f"{requested}(可坐 {'/'.join(allowed)})"
    return f"{requested}({allowed[0]})"


def _matrix_bottleneck_cells(matrix, cabin, candidates):
    """某舱位在看板上的瓶颈格清单(占满/备注封死/空白),每格带候选经过人数。

    候选经过人数 = 可坐舱位含该舱位的待分人员数(候选=全部方案对 x 可坐
    舱位,每人在每个方案上都有该舱位候选格,故计数只随舱位变)。
    """
    cells = []
    for row in matrix["rows"]:
        if row["all_blank"]:
            cells.append({"pair": row["name"], "kind": "空白", "css": "blank",
                          "label": row["blank_label"], "candidates": candidates})
            continue
        cell = row["cells"][cabin]
        status = cell["status"]
        if status == "alive":
            continue
        if status == "full":
            kind, css = "占满", "full"
        elif status == "blank":
            kind, css = "空白", "blank"
        else:
            kind, css = "备注封死", "remark"
        cells.append({"pair": row["name"], "kind": kind, "css": css,
                      "label": cell["text"], "candidates": candidates})
    order = {"占满": 0, "备注封死": 1, "空白": 2}
    cells.sort(key=lambda c: (order[c["kind"]], c["pair"]))
    return cells


def _unassigned_cabin_reach(sid, matrix=None):
    """待分人员按可坐舱位的需求/经过计数(缺口指引与按需预填同一计算)。

    需求=resolve_cabin(人员职级规则的可乘坐舱位,可降不可升),经过=
    可坐舱位含该舱位的待分人员数(候选=全部方案对 x 可坐舱位,每人
    在每个方案上都有该舱位候选格,故计数只随舱位变)。数据全部实时
    读当前任务 solution.csv 与 resources.json;无未分人员或任务文档
    缺失返回 None。传入矩阵时附分摊口径:dead_cells=该舱位死格数
    (与面板死格同一判定),apportion=逐格分摊预填量。
    """
    unassigned = _load_unassigned_rows(sid)
    if not unassigned:
        return None
    docs = _session_docs(sid)
    if not docs:
        return None
    cabin_index = _person_cabin_index(docs["resources"])
    demand = {"F": 0, "C": 0, "Y": 0}
    reach = {"F": 0, "C": 0, "Y": 0}
    unknown = 0
    for row in unassigned:
        need = _cabin_need(cabin_index.get(row["person_id"]))
        if need is None:
            unknown += 1
            continue
        demand[need["demand"]] += 1
        for cabin in need["allowed"]:
            reach[cabin] += 1
    result = {"demand": demand, "reach": reach, "unknown": unknown}
    if matrix is not None:
        dead = _matrix_dead_cell_counts(matrix)
        result["dead_cells"] = dead
        result["apportion"] = _apportion_prefill(reach, dead)
    return result


def _gap_guide(sid, matrix, stats=None):
    """看板缺口指引条:按舱位汇总待分需求 + 每舱位瓶颈格清单。

    数据全部实时读当前任务 solution.csv(未分名单)与 resources.json
    (人员职级规则);无未分人员或矩阵占位时返回 None(指引条不显示)。
    stats 可传入已算好的 _unassigned_cabin_reach 结果(免重复读文档)。
    """
    if not matrix:
        return None
    stats = stats if stats is not None else _unassigned_cabin_reach(sid)
    if stats is None:
        return None
    demand = stats["demand"]
    reach = stats["reach"]
    unknown = stats["unknown"]
    cabins = []
    # 展示顺序 Y/C/F:待分需求通常集中在经济舱,先看大头
    for cabin in ("Y", "C", "F"):
        cabins.append({
            "cabin": cabin,
            "name": _MATRIX_CABIN_NAMES[cabin],
            "demand": demand[cabin],
            "bottlenecks": _matrix_bottleneck_cells(matrix, cabin, reach[cabin]),
        })
    return {"demand": demand, "unknown": unknown, "cabins": cabins,
            "total": sum(demand.values()) + unknown}


# ── 一键修复:按需缺口预填(分摊口径,拍板 2026-12-31 缺口-3) ─────────────
# 方案联合补录改为按需:只列有死格(占满/备注封死/空白/整案不可用)的方案,
# 每行只给死舱位的预填框;预填量=分摊量:每个未分人员只需要一个座位,
# 需求摊到他的候选格上——该格 Σ_人(1/该人在该舱位的死格候选数),逐格
# 向上取整(同一舱位内每个待分人员的死格候选=该舱位全部死格,故每格
# 取整前=候选经过人数/该舱位死格数,分摊总量取整前=各舱位经过人数合计)。
# 候选经过计数/死格判定与缺口指引条同一计算(_unassigned_cabin_reach +
# 39 格同一套机位生死),不新造数据;某人在某舱位死格候选数=0(或无待分
# 经过)时该舱位不摊量。格子生死口径与 _matrix_bottleneck_cells 一致。
_FIX_DEAD_KIND = {"full": "占满", "blank": "空白",
                  "remark0": "备注封死", "remark_full": "备注封死"}


def _matrix_dead_cell_counts(matrix):
    """每舱位死格数(K):占满/备注封死/空白/整案不可用,与面板死格同一判定。"""
    dead = {cabin: 0 for cabin in _MATRIX_CABINS}
    for row in (matrix or {}).get("rows", []):
        if row.get("all_blank"):
            for cabin in _MATRIX_CABINS:
                dead[cabin] += 1
            continue
        for cabin in _MATRIX_CABINS:
            cell = (row.get("cells") or {}).get(cabin) or {}
            if cell.get("status") in _FIX_DEAD_KIND:
                dead[cabin] += 1
    return dead


def _apportion_prefill(reach, dead):
    """逐格分摊预填量:该格 Σ_人(1/该人在该舱位死格候选数),向上取整。

    某舱位死格数=0 或没有待分人员经过时该舱位不摊量(0)。
    """
    return {
        cabin: (math.ceil(reach.get(cabin, 0) / dead[cabin])
                if dead.get(cabin) and reach.get(cabin) else 0)
        for cabin in _MATRIX_CABINS
    }


def _fix_demand_rows(matrix, stats):
    """方案联合补录的死格行:只列有死格的方案,每行只给死舱位。

    stats: _unassigned_cabin_reach(sid, matrix) 结果;每格带
    {cabin, kind, candidates(候选经过人数 N), amount(分摊预填量),
    k(该舱位死格数)}。矩阵占位(异常/旧格式)时返回 []。
    """
    stats = stats or {}
    reach = stats.get("reach") or {}
    apportion = stats.get("apportion") or {}
    dead = stats.get("dead_cells") or {}
    rows = []
    for row in (matrix or {}).get("rows", []):
        kinds = {}
        if row.get("all_blank"):
            kinds = {cabin: "空白" for cabin in _MATRIX_CABINS}
        else:
            for cabin in _MATRIX_CABINS:
                cell = (row.get("cells") or {}).get(cabin) or {}
                kind = _FIX_DEAD_KIND.get(cell.get("status"))
                if kind is not None:  # 活格不给预填框
                    kinds[cabin] = kind
        cells = [
            {"cabin": cabin, "kind": kind,
             "candidates": reach.get(cabin, 0),
             "amount": apportion.get(cabin, 0),
             "k": dead.get(cabin, 0)}
            for cabin, kind in kinds.items()
        ]
        if cells:
            rows.append({"pair_id": row["pair_id"], "name": row["name"],
                         "cells": cells})
    return rows


def _fix_demand_map(matrix, stats):
    """_fix_demand_rows 的字典形态:{方案ID: {舱位: {kind, candidates, amount, k}}}。"""
    return {
        row["pair_id"]: {
            c["cabin"]: {"kind": c["kind"], "candidates": c["candidates"],
                         "amount": c["amount"], "k": c["k"]}
            for c in row["cells"]
        }
        for row in _fix_demand_rows(matrix, stats)
    }


def _unassigned_cabin_details(sid, page_rows):
    """结果页未分配名单增强:需求舱位列 + 两段式原因首句 + 候选对 x 可坐舱位小矩阵。

    返回 {人员ID: 明细|None};旧格式/产物缺失/矩阵占位时整体返回 None,
    页面按旧样式只渲染原因长文。职级规则读不出来的人明细为 None:
    需求舱位列显示「—」,原因保持原文。
    """
    if not page_rows:
        return None
    matrix = _result_matrix(sid)
    if not matrix:
        return None
    docs = _session_docs(sid)
    if not docs:
        return None
    cabin_index = _person_cabin_index(docs["resources"])
    details = {}
    for row in page_rows:
        pid = row["person_id"]
        requested = cabin_index.get(pid)
        need = _cabin_need(requested)
        if need is None:
            details[pid] = None
            continue
        demand = need["demand"]
        allowed = need["allowed"]
        # 需求舱位候选生死统计:候选=全部方案对 x 需求舱位
        counts = {"full": 0, "remark": 0, "blank": 0, "alive": 0}
        for mrow in matrix["rows"]:
            if mrow["all_blank"]:
                counts["blank"] += 1
                continue
            status = mrow["cells"][demand]["status"]
            if status == "alive":
                counts["alive"] += 1
            elif status == "full":
                counts["full"] += 1
            elif status == "blank":
                counts["blank"] += 1
            else:
                counts["remark"] += 1
        total = len(matrix["rows"])
        parts = []
        if counts["full"]:
            parts.append(f"占满 {counts['full']}")
        if counts["remark"]:
            parts.append(f"备注封死 {counts['remark']}")
        if counts["blank"]:
            parts.append(f"空白 {counts['blank']}")
        breakdown = "、".join(parts)
        xname = _NEED_CABIN_NAMES[demand]
        if counts["alive"] == 0:
            first_reason = (
                f"需{xname}:{total} 个{xname}候选全灭({breakdown})"
            )
        else:
            dead = total - counts["alive"]
            first_reason = (
                f"需{xname}:{total} 个{xname}候选中 {dead} 死({breakdown})、"
                f"{counts['alive']} 活但机位竞争未分到"
            )
        # 小矩阵:候选对 x 可坐舱位,与看板同格同色同图例
        mini = []
        for mrow in matrix["rows"]:
            if mrow["all_blank"]:
                mini.append({"name": mrow["name"], "all_blank": True,
                             "label": mrow["blank_label"]})
                continue
            cells = [
                {"cabin": cabin, "status": mrow["cells"][cabin]["status"],
                 "text": mrow["cells"][cabin]["text"]}
                for cabin in allowed
            ]
            mini.append({"name": mrow["name"], "all_blank": False,
                         "cells": cells})
        details[pid] = {
            "demand_label": _need_label(requested, need),
            "first_reason": first_reason,
            "allowed": allowed,
            "mini": mini,
        }
    return details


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
    # 未分配名单增强(需求舱位列/两段式原因/点行展开小矩阵);旧格式或
    # 产物缺失时返回 None,名单保持旧样式
    unassigned_details = _unassigned_cabin_details(sid, unassigned_page_rows)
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
    # 候选生死矩阵已搬至独立机位看板页(/session/<sid>/matrix),
    # 结果页只放入口卡(is_new_format 控制),不再内嵌大图。
    return render_template("result.html", sid=sid, result=solve_result,
                           can_decide=can_decide, assignments=assignments,
                           total_persons=total_persons, followups=followups,
                           unassigned_rows=unassigned_rows,
                           unassigned_page_rows=unassigned_page_rows,
                           unassigned_details=unassigned_details,
                           cabin_names=_MATRIX_CABIN_NAMES,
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


@app.route("/session/<sid>/matrix")
def matrix_board(sid):
    """机位看板:独立页承载候选生死矩阵(与结果页同源 _result_matrix)。

    准入:新格式任务且已求解(与是否有未分配人员无关);旧格式/未求解
    闪回任务页。数据实时读任务最新 resources/result,重跑后图自动更新。
    「调整机位」在看板页就地弹窗(规则客座率+全部方案机位数字,与资源
    确认页同一语义),确认后走 board_adjust 借用决策令牌直接重跑;
    重跑期间(meta step=solving 且无决策等待)看板显示求解中并定时自刷。
    """
    solve_result = _load_s3_json(f"sessions/{sid}/solve_result.json")
    if not solve_result:
        flash("航班分配尚未完成", "error")
        return redirect(url_for("session_status", sid=sid))
    if not _is_itinerary_resources(_load_itinerary_resources(sid)):
        flash("机位看板仅支持新格式任务", "error")
        return redirect(url_for("session_status", sid=sid))
    # INFEASIBLE 无占用产物,矩阵按占位渲染
    matrix = None
    if solve_result.get("status") != "INFEASIBLE":
        matrix = _result_matrix(sid)
    can_decide = _load_s3_json(f"sessions/{sid}/review_decision.json") is not None
    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    solving = not can_decide and meta.get("step") == "solving"
    board_failed = False
    if solving and meta.get("execution_arn"):
        board_failed = _get_execution_status(meta["execution_arn"]) == "FAILED"
    # 弹窗现值(仅决策等待下加载,省读):机位数字取已确认 resources.json,
    # 客座率取已确认 constraints.json(与规则确认页同一来源)
    adjust_pairs = []
    adjust_resources = None
    current_ratio_pct = _MAX_RATIO_PCT_DEFAULT
    original_seats = None
    if can_decide:
        adjust_resources = _load_s3_json(f"sessions/{sid}/resources.json") or {}
        adjust_pairs = (adjust_resources.get("resources") or {}).get(
            "flight_pair", []
        )
        constraints_doc = _load_s3_json(f"sessions/{sid}/constraints.json") or {}
        current_ratio_pct = (
            _current_capacity_ratio_pct(constraints_doc.get("constraints") or [])
            or _MAX_RATIO_PCT_DEFAULT
        )
        # 持久标记基线:原始上传确认机位值(快照缺失退回上传提取,再缺则不渲染)
        original_seats = _original_seat_map(_seat_baseline_pairs(sid))
    # 结果摘要条:本次已分/未分(实时解析 solution.csv)+前次人数记录
    # (增减徽标,无记录只显示本次);INFEASIBLE 无产物不显示。
    board_summary = None
    gap_guide = None
    fix_demand = None
    if solve_result.get("status") != "INFEASIBLE":
        board_summary = _board_summary_counts(sid)
        # 待分需求/候选经过计数/分摊预填:缺口指引条与按需预填同源,只算一次
        stats = _unassigned_cabin_reach(sid, matrix) if matrix else None
        # 缺口指引条:按舱位汇总待分需求+每舱位瓶颈格(实时读任务文档,
        # 与矩阵同一套机位口径);无未分人员时不显示
        gap_guide = _gap_guide(sid, matrix, stats)
        # 一键修复方案联合补录(按需预填,分摊口径):只列有死格的方案,每行
        # 只给死舱位,预填量=分摊量(候选经过人数/该舱位死格数,逐格向上取整)
        if can_decide and matrix:
            fix_demand = _fix_demand_map(matrix, stats)
    prev_summary = _prev_board_summary(sid)
    return render_template("matrix.html", sid=sid, result=solve_result,
                           matrix=matrix, can_decide=can_decide,
                           solving=solving, board_failed=board_failed,
                           adjust_pairs=adjust_pairs,
                           adjust_resources=adjust_resources,
                           current_ratio_pct=current_ratio_pct,
                           original_seats=original_seats,
                           board_summary=board_summary,
                           prev_summary=prev_summary,
                           gap_guide=gap_guide,
                           fix_demand=fix_demand,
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
        # (清前记录前次求解人数,看板摘要条增减徽标对照用)
        _snapshot_prev_board_summary(sid)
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


# ── 看板页就地调整(弹窗「确认并重跑」,拍板 2026-12-31) ─────────────────────
# 弹窗一次提交规则参数(客座率上限)与机位数字;服务端先校验后落盘,再借用
# 决策令牌回传 {"action": "loop"}(与结果页「重新调整」完全同一输出),状态机
# 一行不动。规则等待重挂(WaitForConstraintReview)后由服务端轮询新 token
# 随即代确认规则,用户无需再进规则确认页;代确认超时/失败降级为 PR #64 的
# 手动路径(数据已写回不丢,到规则确认页点确认即自动重跑)。
# 严格边界:无试算/预计数/快照,不做备注帽开关与预设补录;入口只在决策等待
# 下出现(与看板按钮显示条件一致)。
_BOARD_ADJUST_WAIT_SECONDS = 8


@app.route("/session/<sid>/board/adjust", methods=["POST"])
def board_adjust(sid):
    """看板弹窗「确认并重跑」:写回规则参数与机位数据后直接触发重跑。"""
    decision = _load_s3_json(f"sessions/{sid}/review_decision.json")
    if not decision:
        flash("当前任务不在可调整状态(无决策等待),请刷新看板", "error")
        return redirect(url_for("matrix_board", sid=sid))

    # 1) 机位数据:与资源确认页确认完全同一解析/校验/门禁(先校验,不落盘)
    resources_json = request.form.get("resources_json", "")
    try:
        parsed = json.loads(resources_json)
    except json.JSONDecodeError as e:
        flash(f"数据格式有误：{e}", "error")
        return redirect(url_for("matrix_board", sid=sid))

    seat_error = _validate_pair_seat_values(parsed)
    if seat_error:
        flash(f"机位数据校验失败:{seat_error}", "error")
        return redirect(url_for("matrix_board", sid=sid))

    try:
        parsed = normalize_resources_document(
            parsed,
            person_required_fields=_person_required_fields_for_session(sid),
        )
        parsed = _attach_execution_config(sid, parsed)
    except ResourceValidationError as e:
        flash(f"资源校验失败:{e}", "error")
        return redirect(url_for("matrix_board", sid=sid))

    gate = _preflight_gate(sid)
    if gate:
        flash(_preflight_gate_message(gate), "error")
        return redirect(url_for("matrix_board", sid=sid))

    # 2) 规则参数:客座率上限写回已确认 constraints(与规则确认页同一语义,
    #    留空=不改动;任务缺该规则则注入一条硬规则)。校验全过才开始落盘。
    constraints_doc = _load_s3_json(f"sessions/{sid}/constraints.json") or {}
    edited_constraints = list(constraints_doc.get("constraints") or [])
    ratio_raw = (request.form.get("max_ratio_pct") or "").strip()
    if ratio_raw:
        try:
            ratio_pct = int(ratio_raw)
        except ValueError:
            flash("客座率上限必须是整数", "error")
            return redirect(url_for("matrix_board", sid=sid))
        if not (_MAX_RATIO_PCT_MIN <= ratio_pct <= _MAX_RATIO_PCT_MAX):
            flash(
                f"客座率上限必须是 {_MAX_RATIO_PCT_MIN}-{_MAX_RATIO_PCT_MAX} 的整数",
                "error",
            )
            return redirect(url_for("matrix_board", sid=sid))
        edited_constraints, _ = _apply_max_ratio_to_constraints(
            edited_constraints, ratio_pct
        )
    parsed_constraints = {
        "version": constraints_doc.get("version", 1),
        "constraints": edited_constraints,
        "validation": constraints_doc.get("validation", {}),
    }

    # 校验全部通过:先记录前次求解人数(摘要条增减徽标对照用,只记人数),
    # 再落盘新机位数据(与资源确认页同一键)
    _snapshot_prev_board_summary(sid)
    _put_s3_json(f"sessions/{sid}/resources.json", parsed)

    # 3) 借用决策令牌回传 loop(与「重新调整」同一输出),token 消费一次
    task_token = decision["task_token"]
    meta = _load_s3_json(f"sessions/{sid}/meta.json") or {}
    if task_token.startswith("fake-"):
        # 测试模式:无状态机,直接模拟 SaveApprovedConstraints 落盘
        _put_s3_json(f"sessions/{sid}/constraints.json", parsed_constraints)
        _api_delete(f"sessions/{sid}/review_decision.json")
        meta["step"] = "solving"
        _put_s3_json(f"sessions/{sid}/meta.json", meta)
        flash("测试模式:规则与机位已写回,未实际运行求解器", "success")
        return redirect(url_for("matrix_board", sid=sid))
    try:
        sfn.send_task_success(
            taskToken=task_token,
            output=json.dumps({"action": "loop"}, ensure_ascii=False),
        )
    except ClientError as exc:
        flash(
            "机位与规则已写回,但恢复工作流失败,请重试:"
            f"{exc.response['Error'].get('Code', 'AWS错误')}",
            "error",
        )
        return redirect(url_for("matrix_board", sid=sid))
    _api_delete(f"sessions/{sid}/review_decision.json")

    # 4) 状态机重挂规则等待后随即代确认;超时/失败降级为手动路径
    constraint_token = None
    deadline = time.monotonic() + _BOARD_ADJUST_WAIT_SECONDS
    while time.monotonic() < deadline:
        review = _load_s3_json(f"sessions/{sid}/review_constraints.json")
        if review and review.get("task_token"):
            constraint_token = review["task_token"]
            break
        time.sleep(0.5)
    if not constraint_token:
        meta["step"] = "review_constraints"
        _put_s3_json(f"sessions/{sid}/meta.json", meta)
        flash(
            "机位与规则已写回;状态机规则等待未就绪,"
            "请到规则确认页点确认后自动重跑",
            "info",
        )
        return redirect(url_for("review_constraints", sid=sid))
    try:
        sfn.send_task_success(
            taskToken=constraint_token,
            output=json.dumps(
                {"constraints_json": parsed_constraints}, ensure_ascii=False
            ),
        )
    except ClientError as exc:
        meta["step"] = "review_constraints"
        _put_s3_json(f"sessions/{sid}/meta.json", meta)
        flash(
            "机位与规则已写回;代确认规则失败,请到规则确认页点确认后自动重跑:"
            f"{exc.response['Error'].get('Code', 'AWS错误')}",
            "info",
        )
        return redirect(url_for("review_constraints", sid=sid))
    _api_delete(f"sessions/{sid}/review_constraints.json")

    meta["step"] = "solving"
    _put_s3_json(f"sessions/{sid}/meta.json", meta)
    flash("已确认,正在重新求解;看板将自动刷新最新矩阵", "info")
    return redirect(url_for("matrix_board", sid=sid))


# ── 最小修复(真跑求解,拍板 2026-12-31 缺口-3 修搜索) ───────────────────
# 一键修复面板内的纯内存搜索:按序真跑完整求解找最小修复组合——
# 第 1 步只客座率 100%,清零(未分=0 且阶段一证到最优)则停;
# 第 2 步加备注全恢复(与面板开关同一语义:删全部备注剩余公务舱);
# 第 3 步加全部死格分摊补录(与面板改动 1 同一数据源同一分摊口径:
# 已预订团位现值+分摊量,起始点已接近最小),未清零时再跑「不带备注
# 杠杆」的同一补录组合——两路都跑取更优(未分更低一路,持平取不带);
# 清零则进精简轮:补录项按量从小到大逐格先减半、仍 0 再撤除,直到再减
# 就破零或搜索预算用完;备注全恢复一路允许逐方案试保留备注帽(撤备注
# 恢复,按需,而非全删或全留);两路都未清零则进上探轮:从更优路出发,
# 逐档对经过人数大的格 x1.5 加量(至少 +1),清零进精简轮,直到清零或
# 总时长 6 分钟封顶,到顶报告当前最优组合与剩余未分。某步未在墙钟内
# 证到阶段一最优按「未清零」继续加码(安全方向)。
# 严格边界:不写 resources.json、不存快照、不触发状态机;搜索状态
# (阶段/当前组合/当前最优/累计求解秒数)作为 JSON 随每次请求往返,
# 服务端不落任何数据;前端停止请求即停止搜索(取消仅停止前端轮询)。
# 搜索本身不自动应用、不写任何数据;搜出的组合由前端预填进调整弹窗,
# 仍由用户点「确认并重跑」走 board_adjust 生效。
# 每步墙钟 25 秒(沿用既有试算上限:阶段一 18s 保证明,阶段二/三各 1s
# 象征性——本搜索只看未分人数);搜索总时长(累计求解秒数)上限约 6
# 分钟,到顶给出当前最优组合。求解机制与已下线的 what-if 卡同源(内存
# 试解+阶段时限+墙钟兜底+全局阶段锁),仅供本功能;cyts-solver 不动。
_MINFIX_STAGE1_LIMIT = float(os.environ.get("MINFIX_STAGE1_LIMIT_SEC", "18"))
_MINFIX_STAGE23_LIMIT = float(os.environ.get("MINFIX_STAGE23_LIMIT_SEC", "1"))
_MINFIX_WALL_BUDGET = float(os.environ.get("MINFIX_WALL_BUDGET_SEC", "25"))
_MINFIX_TOTAL_BUDGET = float(os.environ.get("MINFIX_TOTAL_BUDGET_SEC", "360"))
_MINFIX_ESCALATE_FACTOR = 1.5
_MINFIX_STAGE_LOCK = threading.Lock()
# 单任务同一时刻仅一轮搜索:内存守卫,每次请求续约 40s,前端取消/停止
# 请求后自动过期。shortcut: 跨 Lambda 容器不互斥,同容器并发足够常见。
_MINFIX_ACTIVE: dict = {}
_MINFIX_ACTIVE_TTL = 40.0
_MINFIX_PHASE_LABELS = {
    "step1": "第 1 步:仅客座率 100%",
    "step2": "第 2 步:加备注全恢复",
    "step3": "第 3 步:全部死格分摊补录(含备注全恢复)",
    "step3_noremark": "第 3 步:全部死格分摊补录(不含备注杠杆)",
    "refine": "精简轮",
    "escalate": "上探轮(经过人数大的格优先加量)",
}


def _solve_docs_trial(constraints_doc, resources_doc, preflight_report,
                      confirmations):
    """内存真跑求解一份约束+资源文档(与 Solver Lambda 同一入口 solve())。

    机制与已下线的 what-if 试算卡同源:分阶段 _configure 替换是进程级
    monkeypatch,必须全局阶段锁串行;阶段一时限保阶段一证明,阶段二/三
    象征性(本搜索只看未分人数与阶段一是否证最优,后两段结果不使用)。
    返回 {status, num_assigned, num_unassigned, headcount_optimal};
    不可行返回 status=INFEASIBLE/num_unassigned=None。
    """
    from pipeline.constraints import load_constraints
    from pipeline.resources import load_resources
    from pipeline.solver import Solution, solve

    # tempfile 目录仅承载 load_constraints/load_resources 的文件形参
    with tempfile.TemporaryDirectory(prefix="cyts-minfix-") as tmp:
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
        from pipeline.preflight import assert_gate_open

        store = confirmations or new_confirmation_store(
            preflight_report.get("file_version", "")
        )
        assert_gate_open(preflight_report, store)
        effective_config = derive_effective_config(preflight_report, store)
        if effective_config.cost_mode == COST_UNRESOLVED:
            raise ValueError(
                effective_config.cost_reason or "成本口径未确认,无法真跑求解"
            )

    # 分阶段时限:solve() 只收单一时限,三阶段各调一次模块级 _configure,
    # 与既有试算同一手法按调用次序分配 [阶段一, 阶段二/三, 阶段二/三]。
    from pipeline import solver as _solver_mod

    stage_limits = [_MINFIX_STAGE1_LIMIT, _MINFIX_STAGE23_LIMIT,
                    _MINFIX_STAGE23_LIMIT]
    calls = {"n": 0}
    orig_configure = _solver_mod._configure

    def _staged_configure(solver, _limit):
        idx = min(calls["n"], len(stage_limits) - 1)
        calls["n"] += 1
        return orig_configure(solver, stage_limits[idx])

    with _MINFIX_STAGE_LOCK:
        _solver_mod._configure = _staged_configure
        try:
            result = solve(
                constraints,
                resources,
                time_limit_sec=_MINFIX_STAGE1_LIMIT,
                effective_config=effective_config,
            )
        finally:
            _solver_mod._configure = orig_configure
    if isinstance(result, Solution):
        return {
            "status": result.status,
            "num_assigned": len(result.assignments),
            "num_unassigned": len(result.unassigned),
            "headcount_optimal": result.headcount_optimal,
        }
    return {
        "status": "INFEASIBLE",
        "message": getattr(result, "message", ""),
        "num_assigned": 0,
        "num_unassigned": None,
        "headcount_optimal": False,
    }


def _minfix_trial_docs(docs, combo):
    """按组合生成真跑文档(深拷贝,S3 原文不动)。

    客座率写回约束(与 board_adjust 同一 helper);备注全恢复=删全部
    「备注剩余公务舱」帽(与面板开关同一语义);按需补录=已预订团位
    现值+N(空白现值视为 0,与面板提交进调整弹窗的语义一致)。
    """
    constraints_doc = copy.deepcopy(docs["constraints"])
    resources_doc = copy.deepcopy(docs["resources"])
    if combo.get("ratio"):
        edited, _ = _apply_max_ratio_to_constraints(
            list(constraints_doc.get("constraints") or []), int(combo["ratio"])
        )
        constraints_doc["constraints"] = edited
    payload = resources_doc.get("resources", resources_doc) or {}
    pairs = payload.get("flight_pair", []) or []
    if combo.get("remark_restore"):
        keep = {str(pid) for pid in (combo.get("remark_keep") or [])}
        for pair in pairs:
            if str(pair.get("id")) in keep:  # 按需:该方案备注帽保留不恢复
                continue
            attrs = pair.get("attrs") or {}
            attrs.pop("备注剩余公务舱", None)
    by_id = {str(p.get("id")): p for p in pairs}
    for sup in combo.get("supplements", []):
        pair = by_id.get(str(sup.get("pid")))
        if pair is None:
            continue
        attrs = pair.setdefault("attrs", {})
        reserved = attrs.get("已预订团位")
        if not isinstance(reserved, dict):
            reserved = {}
            attrs["已预订团位"] = reserved
        cur = reserved.get(sup["cabin"])
        base = cur if isinstance(cur, int) and not isinstance(cur, bool) else 0
        reserved[sup["cabin"]] = base + int(sup["amount"])
    return constraints_doc, resources_doc


def _minfix_solve_step(docs, combo):
    """真跑一步(墙钟 _MINFIX_WALL_BUDGET 兜底,超时按未清零=安全方向)。

    返回 {trial, seconds, timed_out, error?};trial 为 None 表示墙钟超时
    或求解异常。shortcut: 超时后求解线程仍在后台跑到自身阶段上限
    (≤18+1+1s CPU),Lambda 冻结期间不算 CPU;超时频发调小
    MINFIX_STAGE1_LIMIT_SEC。
    """
    constraints_doc, resources_doc = _minfix_trial_docs(docs, combo)
    holder = {}

    def _run():
        try:
            holder["trial"] = _solve_docs_trial(
                constraints_doc, resources_doc,
                docs.get("preflight_report"), docs.get("confirmations"),
            )
        except Exception as exc:  # 求解异常按未清零处理,不炸整轮搜索
            holder["error"] = f"{type(exc).__name__}: {exc}"

    started = time.monotonic()
    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(_MINFIX_WALL_BUDGET)
    seconds = time.monotonic() - started
    if worker.is_alive():
        return {"trial": None, "seconds": seconds, "timed_out": True}
    return {"trial": holder.get("trial"), "seconds": seconds,
            "timed_out": False, "error": holder.get("error")}


def _minfix_same_sup(a, b):
    return str(a.get("pid")) == str(b.get("pid")) and a.get("cabin") == b.get("cabin")


def _minfix_un_text(un, note=""):
    if un is None:
        return note or "未清零"
    base = f"未分 {un}"
    return f"{base}({note})" if note else base


def _minfix_phase_combo(state):
    """当前阶段要真跑的组合(第 1 步只客座率,其后逐步加码;精简轮叠在途试探)。

    remark_restore:第 1 步 False、第 2 步与第 3 步含备注路 True、不含备注路
    False、上探/精简轮取两路比选后的 branch;remark_keep=逐方案保留的备注帽
    (撤备注恢复,按需)。上探轮补录量取工作清单(逐档加量后的当前量)。
    """
    phase = state["phase"]
    branch = state.get("branch") or {}
    combo = {"ratio": 100,
             "remark_restore": branch.get("remark_restore", phase != "step1"),
             "remark_keep": list(state.get("remark_keep") or []),
             "supplements": []}
    if phase == "step3":
        combo["remark_restore"] = True
        combo["supplements"] = list(state["supplements"])
    elif phase == "step3_noremark":
        combo["remark_restore"] = False
        combo["supplements"] = list(state["supplements"])
    elif phase == "escalate":
        combo["supplements"] = list(state.get("work") or state["supplements"])
    elif phase == "refine":
        # 当前保留组合叠加在途试探:减半=换上试探量,撤除(trial=0)=拿掉,
        # 备注帽试探=该方案加入保留集(不删帽)
        kept = list(state["kept"] or [])
        probe = state.get("probe")
        if probe and probe.get("type") == "remark":
            combo["remark_keep"] = sorted(
                set(combo["remark_keep"]) | {probe["pid"]})
        elif probe:
            kept = [s for s in kept if not _minfix_same_sup(s, probe["sup"])]
            if probe["trial"] > 0:
                kept.append({**probe["sup"], "amount": probe["trial"]})
        combo["supplements"] = kept
    return combo


def _minfix_escalate_bump(supplements, tier_idx):
    """上探一档:经过人数第 tier_idx 档(从大到小)的格 x1.5 加量(至少 +1)。

    逐格上探不等于统一 x1.5:每档只加经过人数最大的一档格,其余不动,
    档序循环(先大经过人数,轮完再回到最大档)。返回 (新清单, 下一档索引)。
    """
    tiers = sorted({s.get("candidates", s["amount"]) for s in supplements},
                   reverse=True)
    if not tiers:
        return list(supplements), 0
    tier = tiers[tier_idx % len(tiers)]
    bumped = [
        {**s,
         "amount": max(int(math.ceil(s["amount"] * _MINFIX_ESCALATE_FACTOR)),
                       s["amount"] + 1),
         "scaled": True}
        if s.get("candidates", s["amount"]) == tier else dict(s)
        for s in supplements
    ]
    return bumped, (tier_idx + 1) % len(tiers)


def _minfix_next_probe(state):
    """精简轮下一试探:先补录格(按量升序,先试减半,量=1 减半=0 即撤除),
    补录格探完后逐方案试保留备注帽(仅备注全恢复路,按需撤备注恢复)。

    试探组合由 _minfix_phase_combo 按 probe 叠加;结果为 0 再试撤除
    (stage=remove),破零则保留当前量并出队下一格。
    """
    if state["queue"]:
        sup = state["queue"].pop(0)
        return {"type": "sup", "sup": sup,
                "trial": sup["amount"] // 2, "stage": "half"}
    branch = state.get("branch") or {}
    if branch.get("remark_restore"):
        probed = set(state.get("remark_probed") or [])
        for rp in state.get("remark_pairs") or []:
            if rp["pid"] not in probed:
                state.setdefault("remark_probed", []).append(rp["pid"])
                return {"type": "remark", "pid": rp["pid"], "name": rp["name"]}
    return None


def _minfix_enter_refine(state, step_msg, combo):
    """某组合清零后进精简轮:补录项按量升序逐格先减半再撤除,其后逐方案
    试保留备注帽(撤备注恢复);无试探项(无补录且无帽可保留)直接收尾。"""
    kept = list(state.get("work") or state["supplements"])
    state["kept"] = kept
    state["queue"] = sorted(
        kept, key=lambda s: (s["amount"], s["name"], s["cabin"]))
    state["phase"] = "refine"
    state["probe"] = _minfix_next_probe(state)
    if state["probe"] is None:
        return state, _minfix_progress(state, f"{step_msg},已清零"), \
            _minfix_final(state, zeroed=True, combo=combo)
    return state, _minfix_progress(
        state,
        f"{step_msg},已清零;进入精简轮(按量从小到大逐格先减半、"
        "仍 0 再撤除,备注帽逐方案试保留,直到再减就破零或搜索预算用完)"), None


def _minfix_initial_state(sid):
    """新一轮搜索:全部死格按需补录项(与面板改动 1 同一数据源同一分摊口径)。

    补录量=分摊预填量(候选经过人数/该舱位死格数,逐格向上取整);分摊量
    为 0 的死格没有待分人员分摊经过,补了也没用,不进搜索项。矩阵占位
    返回 None。
    """
    matrix = _result_matrix(sid)
    if not matrix:
        return None
    stats = _unassigned_cabin_reach(sid, matrix)
    supplements = []
    for row in _fix_demand_rows(matrix, stats):
        for cell in row["cells"]:
            if cell["amount"] <= 0:
                continue
            supplements.append({
                "pid": row["pair_id"], "name": row["name"],
                "cabin": cell["cabin"], "kind": cell["kind"],
                "amount": cell["amount"], "candidates": cell["candidates"],
                "k": cell["k"],
            })
    # 备注帽方案清单(精简轮逐方案试保留用):与面板开关同一数据
    docs = _session_docs(sid) or {}
    payload = docs.get("resources") or {}
    pairs = (payload.get("resources", payload)).get("flight_pair", []) or []
    name_by_pid = {r["pair_id"]: r["name"] for r in matrix.get("rows", [])}
    remark_pairs = [
        {"pid": str(p.get("id")),
         "name": name_by_pid.get(str(p.get("id")), str(p.get("id")))}
        for p in pairs
        if (p.get("attrs") or {}).get("备注剩余公务舱") is not None
    ]
    return {"v": 1, "phase": "step1", "elapsed": 0.0, "solves": 0,
            "supplements": supplements, "kept": None, "queue": [],
            "probe": None, "branch": None, "remark_keep": [],
            "remark_pairs": remark_pairs, "remark_probed": [],
            "work": None, "esc_tier_idx": 0,
            "removed": [], "tried_kept": [], "halved": [],
            "refine_solves": 0, "best": None, "history": []}


def _minfix_zeroed(trial, timed_out):
    """清零口径:未分=0 且阶段一在墙钟内证到最优;否则按未清零(安全方向)。"""
    if timed_out or not trial:
        return False
    return (trial.get("status") != "INFEASIBLE"
            and trial.get("num_unassigned") == 0
            and bool(trial.get("headcount_optimal")))


def _minfix_final(state, *, zeroed, combo, note=None):
    """搜索结果:最小组合清单(每项带依据)+搜索历史;只读,不落盘。"""
    hist = {h["phase"]: h for h in state["history"]}
    items = []
    if combo.get("ratio"):
        h = hist.get("step1")
        if h and h["zeroed"]:
            why = "第 1 步:仅客座率 100% 即清零"
        elif h:
            why = ("第 1 步:仅客座率 100% → "
                   f"{_minfix_un_text(h['unassigned'], h['note'])},需要加码")
        else:
            why = "基础杠杆"
        items.append({"label": f"客座率上限调至 {combo['ratio']}%", "why": why})
    if combo.get("remark_restore"):
        h = hist.get("step2")
        if h and h["zeroed"]:
            why = "第 2 步:加备注全恢复后清零"
        elif h:
            why = ("第 2 步:加备注全恢复 → "
                   f"{_minfix_un_text(h['unassigned'], h['note'])},需要继续加码")
        else:
            why = "加码杠杆"
        kept_caps = combo.get("remark_keep") or []
        if kept_caps:
            items.append({"label": "备注恢复(清空其余备注剩余公务舱)",
                          "why": why})
            names = {rp["pid"]: rp["name"]
                     for rp in state.get("remark_pairs") or []}
            for pid in kept_caps:
                items.append({
                    "label": f"{names.get(pid, pid)} 备注帽保留(不恢复)",
                    "why": "精简轮试保留后仍清零,按需保留",
                })
        else:
            items.append({"label": "备注全恢复(清空全部备注剩余公务舱)",
                          "why": why})
    elif (state.get("branch") or {}).get("remark_restore") is False:
        # 两路试跑后取不带备注杠杆一路(第 3 步两路证据见搜索历史)
        h_with = hist.get("step3")
        h_without = hist.get("step3_noremark")
        why = "两路试跑取更优:不含备注杠杆"
        if h_with and h_without:
            why = (f"两路试跑:含备注全恢复 → "
                   f"{_minfix_un_text(h_with['unassigned'], h_with['note'])},"
                   f"不含备注杠杆 → "
                   f"{_minfix_un_text(h_without['unassigned'], h_without['note'])},"
                   "取更优一路")
        items.append({"label": "不携带备注杠杆(保留全部备注帽)", "why": why})
    tried_kept = {(str(s["pid"]), s["cabin"]): s
                  for s in state.get("tried_kept", [])}
    halved = {(str(h["pid"]), h["cabin"]): h for h in state.get("halved", [])}
    removed_keys = {(str(s["pid"]), s["cabin"]) for s in state["removed"]}
    for sup in combo.get("supplements", []):
        why = (f"{sup.get('candidates', sup['amount'])} 名候选经过 · "
               f"按 {sup.get('k', '?')} 格分摊(死格:{sup['kind']})")
        if sup.get("scaled"):
            why += f";按需量 x{_MINFIX_ESCALATE_FACTOR} 上探"
        key = (str(sup["pid"]), sup["cabin"])
        kept_why = tried_kept.get(key)
        h = halved.get(key)
        if h and key not in removed_keys:
            why += (f";精简轮 {h['from']}→{h['to']} 仍清零,"
                    "撤除则未分回升,保留减半量")
        elif kept_why:
            why += f";{kept_why['why']}"
        elif state["refine_solves"] and key not in removed_keys:
            why += ";精简轮未轮到试探(搜索预算用完)"
        items.append({
            "label": f"{sup['name']} {sup['cabin']} 已预订团位补录 +{sup['amount']}",
            "why": why,
        })
    removed = [{
        "label": f"{s['name']} {s['cabin']} 补录 +{s['amount']}",
        "why": "精简轮撤除后仍清零,已撤掉",
    } for s in state["removed"]]
    un = 0 if zeroed else (state["best"]["unassigned"] if state["best"] else None)
    return {
        "zeroed": zeroed,
        "unassigned": un,
        "combo": combo,
        "items": items,
        "removed": removed,
        "history": state["history"],
        "solves": state["solves"],
        "elapsed": state["elapsed"],
        "note": note,
    }


def _minfix_progress(state, message):
    return {"phase": state["phase"], "solves": state["solves"],
            "elapsed": state["elapsed"], "message": message}


def _minfix_advance(state, outcome):
    """按求解结果推进搜索状态机,返回 (state, progress, 最终结果|None)。"""
    phase = state["phase"]
    trial = outcome["trial"]
    timed_out = outcome["timed_out"]
    state["elapsed"] = round(state["elapsed"] + outcome["seconds"], 2)
    state["solves"] += 1
    zeroed = _minfix_zeroed(trial, timed_out)
    un = None
    if not timed_out and trial and trial.get("status") != "INFEASIBLE":
        un = trial.get("num_unassigned")
    proven = bool(trial and trial.get("headcount_optimal")) and not timed_out
    if timed_out:
        note = "墙钟超时未证阶段一最优"
    elif outcome.get("error"):
        note = f"求解异常:{outcome['error']}"
    elif trial and trial.get("status") == "INFEASIBLE":
        note = "不可行"
    else:
        note = "" if proven else "阶段一未证最优"
    combo = _minfix_phase_combo(state)
    state["history"].append({
        "phase": phase, "label": _MINFIX_PHASE_LABELS[phase],
        "unassigned": un, "proven": proven, "zeroed": zeroed,
        "seconds": round(outcome["seconds"], 1), "note": note,
    })
    # 当前最优(只记真实跑出人数的组合)
    if un is not None and (state["best"] is None or un < state["best"]["unassigned"]):
        state["best"] = {"unassigned": un, "combo": combo,
                         "label": _MINFIX_PHASE_LABELS[phase]}
    step_msg = f"{_MINFIX_PHASE_LABELS[phase]} → {_minfix_un_text(un, note)}"

    if phase == "step1":
        if zeroed:
            return state, _minfix_progress(state, f"{step_msg},已清零"), \
                _minfix_final(state, zeroed=True, combo=combo)
        state["phase"] = "step2"
        return state, _minfix_progress(
            state, f"{step_msg},继续加码:备注全恢复"), None
    if phase == "step2":
        if zeroed:
            return state, _minfix_progress(state, f"{step_msg},已清零"), \
                _minfix_final(state, zeroed=True, combo=combo)
        if not state["supplements"]:
            best = state["best"]
            return state, _minfix_progress(
                state, f"{step_msg};无死格可按需补录,给出当前最优组合"), \
                _minfix_final(state, zeroed=False,
                              combo=best["combo"] if best else combo,
                              note="无死格可按需补录,已到加码尽头")
        state["phase"] = "step3"
        return state, _minfix_progress(
            state, f"{step_msg},继续加码:全部死格按需补录"), None
    if phase == "step3":
        if zeroed:
            state["branch"] = {"remark_restore": True}
            return _minfix_enter_refine(state, step_msg, combo)
        # 未清零:必须再试「不带备注杠杆」的同一补录组合(两路都跑取更优)
        state["phase"] = "step3_noremark"
        return state, _minfix_progress(
            state, f"{step_msg},试不带备注杠杆的同一补录组合"), None
    if phase == "step3_noremark":
        if zeroed:
            state["branch"] = {"remark_restore": False}
            return _minfix_enter_refine(state, step_msg, combo)
        # 两路都未清零:取未分更低一路(持平取不带)进上探轮
        h_with = next((h for h in reversed(state["history"])
                       if h["phase"] == "step3"), None)
        with_un = h_with["unassigned"] if h_with else None
        if with_un is not None and (un is None or with_un < un):
            state["branch"] = {"remark_restore": True}
            better = f"含备注全恢复一路更优(未分 {with_un} vs {un})"
        else:
            state["branch"] = {"remark_restore": False}
            better = (f"不含备注杠杆一路更优(未分 {un} vs {with_un})"
                      if with_un is not None else "两路均未跑出人数,取不含备注杠杆一路")
        state["work"], state["esc_tier_idx"] = _minfix_escalate_bump(
            state["supplements"], 0)
        state["phase"] = "escalate"
        return state, _minfix_progress(
            state, f"{step_msg};{better},进入上探轮(经过人数最大档 "
            f"x{_MINFIX_ESCALATE_FACTOR} 加量)"), None
    if phase == "refine":
        state["refine_solves"] += 1
        probe = state.get("probe")
        if probe is not None and probe.get("type") == "remark":
            # 备注帽试探:试保留该方案备注帽(撤备注恢复,按需)
            if zeroed:
                state["remark_keep"] = sorted(
                    set(state.get("remark_keep") or []) | {probe["pid"]})
                step_msg = (f"精简轮:保留 {probe['name']} 备注帽后仍清零,已保留")
            else:
                step_msg = (f"精简轮:保留 {probe['name']} 备注帽 → "
                            f"{_minfix_un_text(un, note)},仍清空该帽")
            state["probe"] = _minfix_next_probe(state)
        elif probe is not None:
            sup = probe["sup"]
            if zeroed:
                if probe["trial"] <= 0:
                    # 撤除仍清零:撤掉(记原始预填量)
                    state["kept"] = [
                        s for s in (state["kept"] or [])
                        if not _minfix_same_sup(s, sup)
                    ]
                    state["removed"].append(sup)
                    step_msg = (f"精简轮:撤除 {sup['name']} {sup['cabin']} "
                                "后仍清零,已撤掉")
                    state["probe"] = _minfix_next_probe(state)
                else:
                    # 减半仍清零:采用减半量,再试撤除
                    state["kept"] = [
                        {**s, "amount": probe["trial"]}
                        if _minfix_same_sup(s, sup) else s
                        for s in (state["kept"] or [])
                    ]
                    state["halved"].append({
                        "pid": sup["pid"], "cabin": sup["cabin"],
                        "from": sup["amount"], "to": probe["trial"],
                    })
                    step_msg = (f"精简轮:{sup['name']} {sup['cabin']} 减半 "
                                f"{sup['amount']}→{probe['trial']} 仍清零,再试撤除")
                    state["probe"] = {"type": "sup", "sup": sup,
                                      "trial": 0, "stage": "remove"}
            else:
                if probe["stage"] == "remove":
                    # 撤除破零:保留已采用的减半量(kept 不动)
                    step_msg = (f"精简轮:撤除 {sup['name']} {sup['cabin']} → "
                                f"{_minfix_un_text(un, note)},保留减半量")
                elif probe["trial"] <= 0:
                    # 量已为 1,撤除破零:保留原量
                    state["tried_kept"].append(
                        {**sup, "why": "精简轮试撤后未分回升,保留"})
                    step_msg = (f"精简轮:撤除 {sup['name']} {sup['cabin']} → "
                                f"{_minfix_un_text(un, note)},保留")
                else:
                    # 减半破零:保留原量(再减就破零,本格试探结束)
                    state["tried_kept"].append(
                        {**sup, "why": "精简轮减半后未分回升,保留"})
                    step_msg = (f"精简轮:{sup['name']} {sup['cabin']} 减半 → "
                                f"{_minfix_un_text(un, note)},保留原量")
                state["probe"] = _minfix_next_probe(state)
        if state["probe"] is None:
            final_combo = {"ratio": 100,
                           "remark_restore": (state.get("branch") or {})
                           .get("remark_restore", True),
                           "remark_keep": list(state.get("remark_keep") or []),
                           "supplements": list(state["kept"] or [])}
            return state, _minfix_progress(state, step_msg + ";精简轮结束"), \
                _minfix_final(state, zeroed=True, combo=final_combo)
        return state, _minfix_progress(state, step_msg), None
    # escalate(逐档上探:经过人数大的格优先 x1.5;清零进精简轮,否则继续
    # 上探下一档,直到清零或搜索预算到顶后由预算分支给当前最优)
    if zeroed:
        return _minfix_enter_refine(state, step_msg, combo)
    state["work"], state["esc_tier_idx"] = _minfix_escalate_bump(
        state.get("work") or state["supplements"],
        state.get("esc_tier_idx", 0))
    return state, _minfix_progress(
        state, f"{step_msg},继续上探(下一档经过人数加量)"), None


@app.route("/session/<sid>/board/minimal-fix", methods=["POST"])
def board_minimal_fix(sid):
    """一键修复「最小修复(真跑求解)」:按序真跑找最小组合,纯内存不写数据。

    无状态续跑:每次请求只真跑当前阶段一步(≤25s 墙钟),搜索状态随
    响应返回、由下一次请求带回;前端停止请求即停止搜索。
    """
    if not _SESSION_ID_RE.fullmatch(sid):
        return jsonify({"error": "任务编号无效", "code": "bad_sid"}), 400
    if not _load_s3_json(f"sessions/{sid}/review_decision.json"):
        return jsonify({"error": "当前任务不在可调整状态(无决策等待),请刷新看板",
                        "code": "no_decision"}), 409
    body = request.get_json(silent=True) or {}
    state = body.get("state")
    now = time.monotonic()
    if state is None:
        if _MINFIX_ACTIVE.get(sid, 0.0) > now:
            return jsonify({"error": "该任务已有一轮最小修复搜索进行中,请稍候",
                            "code": "round_active"}), 409
    elif not isinstance(state, dict) or state.get("v") != 1:
        return jsonify({"error": "搜索状态无效,请重新开始", "code": "bad_state"}), 400
    _MINFIX_ACTIVE[sid] = now + _MINFIX_ACTIVE_TTL
    try:
        docs = _session_docs(sid)
        if not docs:
            return jsonify({"error": "任务数据缺失,无法真跑求解",
                            "code": "docs_missing"}), 500
        if state is None:
            state = _minfix_initial_state(sid)
            if state is None:
                return jsonify({"error": "矩阵或文档缺失,无法真跑求解",
                                "code": "matrix_missing"}), 500
        # 搜索总时长上限(累计求解秒数约 6 分钟):本步会超则直接收尾——
        # 精简轮中途到顶给当前保留组合(已清零,只是没探完);其余阶段给当前最优
        if state["elapsed"] + _MINFIX_WALL_BUDGET > _MINFIX_TOTAL_BUDGET:
            _MINFIX_ACTIVE.pop(sid, None)
            if state["phase"] == "refine":
                final_combo = {"ratio": 100,
                               "remark_restore": (state.get("branch") or {})
                               .get("remark_restore", True),
                               "remark_keep": list(state.get("remark_keep") or []),
                               "supplements": list(state["kept"] or [])}
                return jsonify({
                    "done": True, "state": None,
                    "progress": _minfix_progress(
                        state, "搜索总时长到上限(约 6 分钟),精简轮提前结束,"
                        "给出当前已清零组合"),
                    "result": _minfix_final(
                        state, zeroed=True, combo=final_combo,
                        note="搜索总时长到上限(约 6 分钟),精简轮提前结束"),
                })
            best = state["best"]
            return jsonify({
                "done": True, "state": None,
                "progress": _minfix_progress(
                    state, "搜索总时长到上限(约 6 分钟),给出当前最优组合"),
                "result": _minfix_final(
                    state, zeroed=False,
                    combo=best["combo"] if best else _minfix_phase_combo(state),
                    note="搜索总时长到上限(约 6 分钟),给出当前最优组合"),
            })
        outcome = _minfix_solve_step(docs, _minfix_phase_combo(state))
        state, progress, final = _minfix_advance(state, outcome)
        if final is not None:
            _MINFIX_ACTIVE.pop(sid, None)
            return jsonify({"done": True, "state": None,
                            "progress": progress, "result": final})
        return jsonify({"done": False, "state": state,
                        "progress": progress, "result": None})
    except Exception as exc:  # 任何异常也必须给 JSON(前端 fetch().json())
        _MINFIX_ACTIVE.pop(sid, None)
        print(f"[MINFIX] search failed: {type(exc).__name__}: {exc}")
        return jsonify({"error": f"最小修复搜索失败:{type(exc).__name__}: {exc}",
                        "code": "minfix_error"}), 500


# 客座率上限(%)可调范围:默认 80,可填 50-100 整数(拍板-⑥)。
_MAX_RATIO_PCT_MIN = 50
_MAX_RATIO_PCT_MAX = 100
_MAX_RATIO_PCT_DEFAULT = 80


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


def _session_docs(sid):
    """读取任务当前文档(约束/资源/预检报告/确认记录);缺关键文档返回 None。"""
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
    # 首次确认留原始机位快照(弹窗改动持久标记基线;已存在不覆盖)
    _snapshot_original_resources(sid, parsed)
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
        _snapshot_prev_board_summary(sid)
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
