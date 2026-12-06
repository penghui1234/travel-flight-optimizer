#!/usr/bin/env python3
"""CYTS 资源删除脚本(teardown)。

默认 dry-run:只用 describe/list/get 只读调用列出将删除的资源清单,不执行任何删除。
带 --yes 才真实删除,并且仍需交互输入项目名二次确认。

用法:
    python deploy/teardown.py            # dry-run,只读,安全
    python deploy/teardown.py --yes      # 真实删除(需二次输入项目名确认)

环境变量与 deploy/setup.py 保持一致:
    CYTS_REGION                  AWS 区域(必填,例如 ap-northeast-1)
    CYTS_PROJECT                 项目前缀,默认 cyts
    CYTS_BUCKET / CYTS_WEB_BUCKET / CYTS_API_NAME / CYTS_COGNITO_POOL_NAME /
    CYTS_COGNITO_DOMAIN_PREFIX / CYTS_USERS_TABLE / CYTS_CLOUDFRONT_COMMENT /
    CYTS_MCP_FUNCTION_NAME / CYTS_SOLVER_FUNCTION_NAME / CYTS_WEB_FUNCTION_NAME /
    CYTS_STATE_MACHINE_NAME / CYTS_GATEWAY_NAME / CYTS_GATEWAY_TARGET_NAME /
    CYTS_HARNESS_ROLE_NAME / CYTS_SFN_ROLE_NAME / CYTS_LAMBDA_ROLE_NAME /
    CYTS_GATEWAY_ROLE_NAME / CYTS_WEB_ROLE_NAME / CYTS_SOLVER_LAYER_NAME
    CYTS_CLOUDFRONT_READY_TIMEOUT_SEC  CloudFront 禁用后等待部署完成的秒数,默认 1800

脚本不导入项目代码,只依赖 boto3。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

import boto3
from botocore.exceptions import ClientError


# ─── 命名(与 deploy/setup.py 保持一致,均可被同名环境变量覆盖) ──────────────────


def _normalise_project(value: str) -> str:
    value = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    if not value:
        raise SystemExit("CYTS_PROJECT 不能为空")
    return value[:40].rstrip("-")


PROJECT = _normalise_project(os.environ.get("CYTS_PROJECT", "cyts"))
_REGION = os.environ.get("CYTS_REGION")
if not _REGION:
    raise SystemExit("必须设置 CYTS_REGION,例如: export CYTS_REGION=ap-northeast-1")
SESSION = boto3.Session(region_name=_REGION)
REGION = SESSION.region_name
try:
    ACCOUNT = SESSION.client("sts").get_caller_identity()["Account"]
except ClientError as exc:
    raise SystemExit(f"无法获取 AWS 身份,请检查凭证: {exc}") from exc

BUCKET = (os.environ.get("CYTS_BUCKET") or
          f"{PROJECT}-scheduling-{ACCOUNT}-{REGION}").lower()
WEB_BUCKET = (os.environ.get("CYTS_WEB_BUCKET") or
              f"{PROJECT}-web-{ACCOUNT}-{REGION}").lower()
API_NAME = os.environ.get("CYTS_API_NAME", f"{PROJECT}-web-api")
COGNITO_POOL_NAME = os.environ.get("CYTS_COGNITO_POOL_NAME", f"{PROJECT}-users")
COGNITO_DOMAIN_PREFIX = os.environ.get(
    "CYTS_COGNITO_DOMAIN_PREFIX",
    f"{PROJECT}-{ACCOUNT}-{REGION}".replace("_", "-")[:63].rstrip("-"),
)
USERS_TABLE_NAME = os.environ.get("CYTS_USERS_TABLE", f"{PROJECT}-users")
CLOUDFRONT_COMMENT = os.environ.get(
    "CYTS_CLOUDFRONT_COMMENT", f"{PROJECT} static web distribution"
)
MCP_FUNCTION_NAME = os.environ.get("CYTS_MCP_FUNCTION_NAME", f"{PROJECT}-mcp-tools")
SOLVER_FUNCTION_NAME = os.environ.get("CYTS_SOLVER_FUNCTION_NAME", f"{PROJECT}-solver")
WEB_FUNCTION_NAME = os.environ.get("CYTS_WEB_FUNCTION_NAME", f"{PROJECT}-web")
STATE_MACHINE_NAME = os.environ.get(
    "CYTS_STATE_MACHINE_NAME", f"{PROJECT}-scheduling-workflow"
)
SFN_LOG_GROUP_NAME = f"/aws/vendedlogs/states/{STATE_MACHINE_NAME}"
GATEWAY_NAME = os.environ.get("CYTS_GATEWAY_NAME", f"{PROJECT}-mcp-gateway")
GATEWAY_TARGET_NAME = os.environ.get(
    "CYTS_GATEWAY_TARGET_NAME", f"{PROJECT}-mcp-tools-target"
)
HARNESS_ROLE_NAME = os.environ.get(
    "CYTS_HARNESS_ROLE_NAME", "agentcore-harness-execution-role"
)
SFN_ROLE_NAME = os.environ.get("CYTS_SFN_ROLE_NAME", "stepfunctions-agentcore-role")
LAMBDA_ROLE_NAME = os.environ.get("CYTS_LAMBDA_ROLE_NAME", f"{PROJECT}-lambda-role")
GATEWAY_ROLE_NAME = os.environ.get("CYTS_GATEWAY_ROLE_NAME", f"{PROJECT}-gateway-role")
WEB_ROLE_NAME = os.environ.get("CYTS_WEB_ROLE_NAME", f"{PROJECT}-web-role")
SOLVER_LAYER_NAME = os.environ.get(
    "CYTS_SOLVER_LAYER_NAME", f"{PROJECT}-solver-dependencies"
)
CLOUDFRONT_TIMEOUT_SEC = int(
    os.environ.get("CYTS_CLOUDFRONT_READY_TIMEOUT_SEC", "1800")
)

HARNESS_NAMES = [f"{PROJECT}ExtractConstraints", f"{PROJECT}ValidateConstraints"]
RUNTIME_NAMES = [f"harness_{name}" for name in HARNESS_NAMES]
SECRET_NAMES = [
    f"{PROJECT}/litellm-api-key",
    f"{PROJECT}/validator-litellm-api-key",
]
IDENTITY_PROVIDER_NAMES = [
    f"{PROJECT}-litellm-api-key",
    f"{PROJECT}-validator-litellm-api-key",
]
ROLE_NAMES = [
    LAMBDA_ROLE_NAME,
    HARNESS_ROLE_NAME,
    SFN_ROLE_NAME,
    GATEWAY_ROLE_NAME,
    WEB_ROLE_NAME,
]
LAMBDA_FUNCTION_NAMES = [MCP_FUNCTION_NAME, SOLVER_FUNCTION_NAME, WEB_FUNCTION_NAME]
LAMBDA_LOG_GROUPS = [f"/aws/lambda/{name}" for name in LAMBDA_FUNCTION_NAMES]

iam = SESSION.client("iam")
s3 = SESSION.client("s3")
lam = SESSION.client("lambda")
sfn = SESSION.client("stepfunctions")
logs = SESSION.client("logs")
ctl = SESSION.client("bedrock-agentcore-control")
apigw = SESSION.client("apigatewayv2")
cognito = SESSION.client("cognito-idp")
dynamodb = SESSION.client("dynamodb")
secretsmanager = SESSION.client("secretsmanager")
cloudfront = SESSION.client("cloudfront", region_name="us-east-1")


# ─── 通用工具 ─────────────────────────────────────────────────────────────────


def _is_not_found(exc: ClientError) -> bool:
    code = exc.response.get("Error", {}).get("Code", "")
    return any(
        token in code
        for token in ("NotFound", "NoSuch", "NotExist", "DoesNotExist")
    )


def _paginate(client, method: str, result_key: str, **kwargs) -> list:
    """统一处理 nextToken/NextToken 与 Marker/NextMarker 两种分页风格。"""
    items = []
    while True:
        response = getattr(client, method)(**kwargs)
        items.extend(response.get(result_key) or response.get("items") or [])
        token = response.get("nextToken") or response.get("NextToken")
        if token:
            kwargs["nextToken"] = token
            continue
        marker = response.get("NextMarker")
        is_truncated = response.get("IsTruncated")
        if is_truncated is None:
            body = next(
                (v for v in response.values() if isinstance(v, dict)), {}
            )
            is_truncated = body.get("IsTruncated")
            marker = marker or body.get("NextMarker")
        if is_truncated and marker:
            kwargs["Marker"] = marker
            continue
        return items


class Report:
    """删除执行结果汇总。"""

    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.skipped: list[str] = []
        self.failed: list[tuple[str, str]] = []

    def ok(self, label: str) -> None:
        self.deleted.append(label)
        print(f"  [已删除] {label}")

    def skip(self, label: str, reason: str = "不存在") -> None:
        self.skipped.append(label)
        print(f"  [跳过] {label}({reason})")

    def fail(self, label: str, exc: Exception) -> None:
        message = exc.response.get("Error", {}).get("Message", str(exc)) \
            if isinstance(exc, ClientError) else str(exc)
        self.failed.append((label, message))
        print(f"  [失败] {label}: {message}")


def _delete(report: Report, label: str, action) -> None:
    """执行单个删除动作;ClientError 记为失败并继续后续步骤。"""
    try:
        action()
        report.ok(label)
    except ClientError as exc:
        if _is_not_found(exc):
            report.skip(label, "删除时已不存在")
        else:
            report.fail(label, exc)


# ─── 只读探测(dry-run 与删除前共用,仅 describe/list/get) ──────────────────────


def probe_cloudfront() -> dict:
    distributions = []
    kwargs = {}
    while True:
        response = cloudfront.list_distributions(**kwargs)
        body = response.get("DistributionList", {})
        distributions.extend(body.get("Items", []))
        if not body.get("IsTruncated"):
            break
        kwargs["Marker"] = body.get("NextMarker")
    distribution = next(
        (d for d in distributions if d.get("Comment") == CLOUDFRONT_COMMENT), None
    )
    controls = []
    kwargs = {}
    while True:
        response = cloudfront.list_origin_access_controls(**kwargs)
        body = response.get("OriginAccessControlList", {})
        controls.extend(body.get("Items", []))
        if not body.get("IsTruncated"):
            break
        kwargs["Marker"] = body.get("NextMarker")
    oac = next((c for c in controls if c.get("Name") == PROJECT), None)
    return {"distribution": distribution, "oac": oac}


def probe_s3() -> dict:
    found = {}
    for bucket in (BUCKET, WEB_BUCKET):
        try:
            s3.head_bucket(Bucket=bucket)
            found[bucket] = True
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchBucket") or "NotFound" in code:
                found[bucket] = False
            else:
                # 403 等情况按存在处理,让删除步骤报告真实错误。
                found[bucket] = True
    return found


def probe_api_gateway() -> dict | None:
    apis = []
    kwargs = {"MaxResults": "100"}
    while True:
        response = apigw.get_apis(**kwargs)
        apis.extend(response.get("Items", []))
        token = response.get("NextToken")
        if not token:
            break
        kwargs["NextToken"] = token
    return next((a for a in apis if a.get("Name") == API_NAME), None)


def probe_agentcore() -> dict:
    gateways = _paginate(ctl, "list_gateways", "items")
    gateway = next((g for g in gateways if g.get("name") == GATEWAY_NAME), None)
    target = None
    if gateway:
        targets = _paginate(
            ctl, "list_gateway_targets", "items",
            gatewayIdentifier=gateway["gatewayId"],
        )
        target = next(
            (t for t in targets if t.get("name") == GATEWAY_TARGET_NAME), None
        )
    memories = [
        m for m in _paginate(ctl, "list_memories", "memories")
        if f":memory/{PROJECT}" in m.get("arn", "")
    ]
    harnesses = [
        h for h in _paginate(ctl, "list_harnesses", "harnesses")
        if h.get("harnessName") in HARNESS_NAMES
    ]
    runtimes = [
        r for r in _paginate(ctl, "list_agent_runtimes", "agentRuntimes")
        if r.get("agentRuntimeName") in RUNTIME_NAMES
    ]
    providers = []
    for name in IDENTITY_PROVIDER_NAMES:
        try:
            provider = ctl.get_api_key_credential_provider(name=name)
            providers.append({
                "name": name,
                "arn": provider.get("credentialProviderArn", ""),
            })
        except ClientError as exc:
            if not _is_not_found(exc):
                raise
    return {
        "gateway": gateway,
        "target": target,
        "memories": memories,
        "harnesses": harnesses,
        "runtimes": runtimes,
        "providers": providers,
    }


def probe_state_machine() -> dict | None:
    machines = _paginate(sfn, "list_state_machines", "stateMachines")
    return next(
        (m for m in machines if m.get("name") == STATE_MACHINE_NAME), None
    )


def probe_lambda() -> dict:
    functions = {}
    for name in LAMBDA_FUNCTION_NAMES:
        try:
            lam.get_function(FunctionName=name)
            functions[name] = True
        except ClientError as exc:
            if not _is_not_found(exc):
                raise
            functions[name] = False
    versions = []
    kwargs = {"LayerName": SOLVER_LAYER_NAME}
    try:
        while True:
            response = lam.list_layer_versions(**kwargs)
            versions.extend(response.get("LayerVersions", []))
            marker = response.get("NextMarker")
            if not marker:
                break
            kwargs["Marker"] = marker
    except ClientError as exc:
        if not _is_not_found(exc):
            raise
    return {"functions": functions, "layer_versions": versions}


def probe_cognito() -> dict:
    pools = []
    kwargs = {"MaxResults": 60}
    while True:
        response = cognito.list_user_pools(**kwargs)
        pools.extend(response.get("UserPools", []))
        token = response.get("NextToken")
        if not token:
            break
        kwargs["NextToken"] = token
    pool = next((p for p in pools if p.get("Name") == COGNITO_POOL_NAME), None)
    domain = None
    try:
        description = cognito.describe_user_pool_domain(
            Domain=COGNITO_DOMAIN_PREFIX
        ).get("DomainDescription", {})
        if description:
            domain = description
    except ClientError as exc:
        if not _is_not_found(exc):
            raise
    return {"pool": pool, "domain": domain}


def probe_dynamodb() -> bool:
    try:
        dynamodb.describe_table(TableName=USERS_TABLE_NAME)
        return True
    except ClientError as exc:
        if not _is_not_found(exc):
            raise
        return False


def probe_iam() -> dict:
    roles = {}
    for name in ROLE_NAMES:
        try:
            iam.get_role(RoleName=name)
        except ClientError as exc:
            if not _is_not_found(exc):
                raise
            roles[name] = None
            continue
        inline = _paginate(iam, "list_role_policies", "PolicyNames", RoleName=name)
        attached = _paginate(
            iam, "list_attached_role_policies", "AttachedPolicies", RoleName=name
        )
        roles[name] = {
            "inline": inline,
            "attached": [p["PolicyArn"] for p in attached],
        }
    return roles


def probe_secrets() -> dict:
    found = {}
    for name in SECRET_NAMES:
        try:
            secretsmanager.describe_secret(SecretId=name)
            found[name] = True
        except ClientError as exc:
            if not _is_not_found(exc):
                raise
            found[name] = False
    return found


def probe_logs(runtimes: list) -> dict:
    """Runtime 日志组与 APPLICATION_LOGS delivery;以及 Lambda/状态机日志组。

    delivery 资源(Source/Destination/Delivery)按名称发现:名字由 Runtime 名
    (下划线转连字符)推导,与 Runtime 是否存活无关。不能只从现存 Runtime 反推,
    否则 Runtime 先删后,残留 delivery 成孤儿漏删(实测发生:再次部署时
    put_delivery_source 撞同名报 ConflictException)。
    """
    runtime_ids = {r.get("agentRuntimeId") for r in runtimes}
    runtime_slugs = {
        r.get("agentRuntimeName", "").replace("_", "-") for r in runtimes
    }
    # 孤儿 delivery 兜底:项目全部 Runtime 名的 slug 一并纳入发现范围。
    runtime_slugs |= {name.replace("_", "-") for name in RUNTIME_NAMES}
    log_groups = list(LAMBDA_LOG_GROUPS) + [SFN_LOG_GROUP_NAME] + [
        f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT"
        for runtime_id in sorted(runtime_ids or [])
    ]
    existing_groups = []
    for group in log_groups:
        response = logs.describe_log_groups(logGroupNamePrefix=group, limit=1)
        if any(g.get("logGroupName") == group
               for g in response.get("logGroups", [])):
            existing_groups.append(group)

    source_names = {f"{slug}-application-logs" for slug in runtime_slugs}
    destination_names = {f"{slug}-cw" for slug in runtime_slugs}
    deliveries = [
        d for d in _paginate(logs, "describe_deliveries", "deliveries", limit=50)
        if d.get("deliverySourceName") in source_names
    ]
    sources = [
        s for s in _paginate(
            logs, "describe_delivery_sources", "deliverySources", limit=50
        )
        if s.get("name") in source_names
    ]
    destinations = [
        d for d in _paginate(
            logs, "describe_delivery_destinations", "deliveryDestinations",
            limit=50,
        )
        if d.get("name") in destination_names
    ]
    return {
        "log_groups": existing_groups,
        "deliveries": deliveries,
        "sources": sources,
        "destinations": destinations,
    }


def collect_plan() -> dict:
    """只读探测全部资源;单类查询失败不中断,记入 errors。"""
    plan: dict = {"errors": []}

    def guard(key, fn):
        try:
            plan[key] = fn()
        except ClientError as exc:
            plan[key] = None
            plan["errors"].append((key, exc))

    guard("cloudfront", probe_cloudfront)
    guard("s3", probe_s3)
    guard("api", probe_api_gateway)
    guard("agentcore", probe_agentcore)
    guard("state_machine", probe_state_machine)
    guard("lambda", probe_lambda)
    guard("cognito", probe_cognito)
    guard("dynamodb", probe_dynamodb)
    guard("iam", probe_iam)
    guard("secrets", probe_secrets)
    runtimes = (plan.get("agentcore") or {}).get("runtimes", [])
    guard("logs", lambda: probe_logs(runtimes))
    return plan


# ─── 计划打印 ─────────────────────────────────────────────────────────────────


def _line(exists: bool, label: str, detail: str = "") -> None:
    suffix = f"({detail})" if detail else ""
    if exists:
        print(f"  [将删除] {label}{suffix}")
    else:
        print(f"  [不存在] {label},将跳过")


def print_plan(plan: dict) -> int:
    """打印资源清单,返回将删除的资源项数。"""
    count = 0

    def mark(exists: bool) -> int:
        return 1 if exists else 0

    print("\n[CloudFront]")
    cf = plan.get("cloudfront") or {}
    dist = cf.get("distribution")
    if dist:
        _line(True, f"Distribution {dist['Id']}",
              f"comment=\"{CLOUDFRONT_COMMENT}\", {dist.get('Status')}, "
              f"Enabled={dist.get('Enabled')}, domain={dist.get('DomainName')}")
        count += 1
    else:
        _line(False, f"Distribution(comment=\"{CLOUDFRONT_COMMENT}\")")
    _line(bool(cf.get("oac")), f"OAC {PROJECT}",
          (cf.get("oac") or {}).get("Id", ""))
    count += mark(bool(cf.get("oac")))

    print("\n[S3]")
    for bucket, exists in (plan.get("s3") or {}).items():
        _line(exists, f"Bucket {bucket}", "先清空对象与版本再删桶")
        count += mark(exists)

    print("\n[API Gateway]")
    api = plan.get("api")
    _line(bool(api), f"HTTP API {API_NAME}", (api or {}).get("ApiId", ""))
    count += mark(bool(api))

    print("\n[AgentCore]")
    ac = plan.get("agentcore") or {}
    target = ac.get("target")
    _line(bool(target), f"Gateway Target {GATEWAY_TARGET_NAME}",
          (target or {}).get("targetId", ""))
    count += mark(bool(target))
    gateway = ac.get("gateway")
    _line(bool(gateway), f"Gateway {GATEWAY_NAME}",
          (gateway or {}).get("gatewayId", ""))
    count += mark(bool(gateway))
    for memory in ac.get("memories", []):
        _line(True, f"Memory {memory.get('id')}", memory.get("status", ""))
        count += 1
    if not ac.get("memories"):
        _line(False, f"Memory(memory/{PROJECT}*)")
    for runtime in ac.get("runtimes", []):
        _line(True, f"Agent Runtime {runtime.get('agentRuntimeName')}",
              f"{runtime.get('agentRuntimeId')}, {runtime.get('status')}")
        count += 1
    if not ac.get("runtimes"):
        for name in RUNTIME_NAMES:
            _line(False, f"Agent Runtime {name}")
    for harness in ac.get("harnesses", []):
        _line(True, f"Harness {harness.get('harnessName')}",
              f"{harness.get('harnessId')}, {harness.get('status')}")
        count += 1
    if not ac.get("harnesses"):
        for name in HARNESS_NAMES:
            _line(False, f"Harness {name}")
    for provider in ac.get("providers", []):
        _line(True, f"Identity Provider {provider['name']}")
        count += 1
    if not ac.get("providers"):
        for name in IDENTITY_PROVIDER_NAMES:
            _line(False, f"Identity Provider {name}")

    print("\n[Step Functions]")
    sm = plan.get("state_machine")
    _line(bool(sm), f"State Machine {STATE_MACHINE_NAME}",
          (sm or {}).get("stateMachineArn", ""))
    count += mark(bool(sm))

    print("\n[Lambda]")
    lb = plan.get("lambda") or {}
    for name, exists in (lb.get("functions") or {}).items():
        _line(exists, f"Function {name}")
        count += mark(exists)
    versions = lb.get("layer_versions") or []
    if versions:
        _line(True, f"Layer {SOLVER_LAYER_NAME}",
              f"{len(versions)} 个版本: "
              + ", ".join(str(v.get('Version')) for v in versions))
        count += 1
    else:
        _line(False, f"Layer {SOLVER_LAYER_NAME}")

    print("\n[Cognito]")
    cg = plan.get("cognito") or {}
    _line(bool(cg.get("domain")), f"User Pool Domain {COGNITO_DOMAIN_PREFIX}")
    count += mark(bool(cg.get("domain")))
    pool = cg.get("pool")
    _line(bool(pool), f"User Pool {COGNITO_POOL_NAME}", (pool or {}).get("Id", ""))
    count += mark(bool(pool))

    print("\n[DynamoDB]")
    exists = bool(plan.get("dynamodb"))
    _line(exists, f"Table {USERS_TABLE_NAME}")
    count += mark(exists)

    print("\n[IAM]")
    for name, info in (plan.get("iam") or {}).items():
        if info is None:
            _line(False, f"Role {name}")
        else:
            detail = (f"内联策略 {len(info['inline'])} 个,"
                      f"托管策略 {len(info['attached'])} 个")
            _line(True, f"Role {name}", detail)
            count += 1

    print("\n[Secrets Manager]")
    for name, exists in (plan.get("secrets") or {}).items():
        _line(exists, f"Secret {name}", "强制删除,无恢复期")
        count += mark(exists)

    print("\n[CloudWatch Logs]")
    lg = plan.get("logs") or {}
    for delivery in lg.get("deliveries", []):
        _line(True, f"Log Delivery {delivery.get('id')}",
              delivery.get("deliverySourceName", ""))
        count += 1
    for source in lg.get("sources", []):
        _line(True, f"Delivery Source {source.get('name')}")
        count += 1
    for destination in lg.get("destinations", []):
        _line(True, f"Delivery Destination {destination.get('name')}")
        count += 1
    for group in lg.get("log_groups", []):
        _line(True, f"Log Group {group}")
        count += 1
    if not any(lg.get(key) for key in
               ("deliveries", "sources", "destinations", "log_groups")):
        _line(False, "Log Group(Lambda/状态机/AgentCore Runtime)")

    if plan.get("errors"):
        print("\n[查询失败](以下类别探测出错,删除时对应步骤可能同样失败)")
        for key, exc in plan["errors"]:
            code = exc.response.get("Error", {}).get("Code", "")
            print(f"  [查询失败] {key}: {code}")

    return count


# ─── 删除执行(仅 --yes 路径调用) ──────────────────────────────────────────────


def delete_cloudfront(plan: dict, report: Report) -> None:
    cf = plan.get("cloudfront") or {}
    dist = cf.get("distribution")
    if not dist:
        report.skip(f"Distribution(comment=\"{CLOUDFRONT_COMMENT}\")")
    else:
        dist_id = dist["Id"]
        label = f"Distribution {dist_id}"
        try:
            current = cloudfront.get_distribution_config(Id=dist_id)
            config = current["DistributionConfig"]
            etag = current["ETag"]
            if config.get("Enabled"):
                config["Enabled"] = False
                response = cloudfront.update_distribution(
                    Id=dist_id, IfMatch=etag, DistributionConfig=config
                )
                etag = response["ETag"]
                print(f"  Distribution {dist_id} 已禁用,等待部署完成"
                      f"(最长 {CLOUDFRONT_TIMEOUT_SEC}s)...")
                cloudfront.get_waiter("distribution_deployed").wait(
                    Id=dist_id,
                    WaiterConfig={
                        "Delay": 30,
                        "MaxAttempts": max(1, CLOUDFRONT_TIMEOUT_SEC // 30),
                    },
                )
                etag = cloudfront.get_distribution_config(Id=dist_id)["ETag"]
            cloudfront.delete_distribution(Id=dist_id, IfMatch=etag)
            report.ok(label)
        except ClientError as exc:
            if _is_not_found(exc):
                report.skip(label, "删除时已不存在")
            else:
                report.fail(label, exc)
    oac = cf.get("oac")
    if not oac:
        report.skip(f"OAC {PROJECT}")
    else:
        oac_id = oac["Id"]

        def _delete_oac():
            etag = cloudfront.get_origin_access_control(Id=oac_id)["ETag"]
            cloudfront.delete_origin_access_control(Id=oac_id, IfMatch=etag)

        _delete(report, f"OAC {PROJECT} ({oac_id})", _delete_oac)


def _empty_bucket(bucket: str) -> None:
    paginator = s3.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket):
        batch = [
            {"Key": v["Key"], "VersionId": v["VersionId"]}
            for v in page.get("Versions", [])
        ]
        batch += [
            {"Key": d["Key"], "VersionId": d["VersionId"]}
            for d in page.get("DeleteMarkers", [])
        ]
        for index in range(0, len(batch), 1000):
            s3.delete_objects(
                Bucket=bucket,
                Delete={"Objects": batch[index:index + 1000], "Quiet": True},
            )


def delete_s3(plan: dict, report: Report) -> None:
    for bucket, exists in (plan.get("s3") or {}).items():
        if not exists:
            report.skip(f"Bucket {bucket}")
            continue

        def _delete_bucket(bucket=bucket):
            _empty_bucket(bucket)
            s3.delete_bucket(Bucket=bucket)

        _delete(report, f"Bucket {bucket}(含全部对象)", _delete_bucket)


def delete_api_gateway(plan: dict, report: Report) -> None:
    api = plan.get("api")
    if not api:
        report.skip(f"HTTP API {API_NAME}")
        return
    _delete(
        report,
        f"HTTP API {API_NAME} ({api['ApiId']})",
        lambda: apigw.delete_api(ApiId=api["ApiId"]),
    )


def delete_agentcore(plan: dict, report: Report) -> None:
    """删除 AgentCore 资源。

    顺序要点:
    1. 先删 Harness:Agent Runtime 与 Memory 是 Harness 的托管资源,
       直接删除会被拒绝(报错 managed/cannot be deleted directly),
       随 Harness 删除而级联清除。
    2. Runtime / Memory 再试删:若已被级联或正在级联(DELETING),
       按跳过处理而非失败。
    3. Gateway Target 删除存在传播延迟,Gateway 删除遇
       "has targets associated" 错误时等待重试。
    """
    ac = plan.get("agentcore") or {}
    gateway = ac.get("gateway")
    target = ac.get("target")

    def _cascade_message(exc: ClientError) -> bool:
        """托管资源级联中/删除中的错误特征,按跳过而非失败处理。"""
        message = exc.response.get("Error", {}).get("Message", "")
        return (
            "cannot be deleted directly" in message
            or "DELETING" in message
            or "being deleted" in message
        )

    def _delete_or_cascade(label: str, action) -> None:
        try:
            action()
            report.ok(label)
        except ClientError as exc:
            if _is_not_found(exc):
                report.skip(label, "删除时已不存在")
            elif _cascade_message(exc):
                report.skip(label, "由 Harness 级联删除中")
            else:
                report.fail(label, exc)

    # 1) Harness 先行:级联清除其托管的 Runtime 与 Memory
    if not ac.get("harnesses"):
        for name in HARNESS_NAMES:
            report.skip(f"Harness {name}")
    for harness in ac.get("harnesses", []):
        harness_id = harness["harnessId"]
        _delete_or_cascade(
            f"Harness {harness.get('harnessName')} ({harness_id})",
            lambda harness_id=harness_id: ctl.delete_harness(
                harnessId=harness_id
            ),
        )

    # 2) Runtime / Memory:尝试直删;被托管拒绝或已在 DELETING 视为级联成功
    if not ac.get("runtimes"):
        for name in RUNTIME_NAMES:
            report.skip(f"Agent Runtime {name}")
    for runtime in ac.get("runtimes", []):
        runtime_id = runtime["agentRuntimeId"]
        _delete_or_cascade(
            f"Agent Runtime {runtime.get('agentRuntimeName')} ({runtime_id})",
            lambda runtime_id=runtime_id: ctl.delete_agent_runtime(
                agentRuntimeId=runtime_id
            ),
        )
    if not ac.get("memories"):
        report.skip(f"Memory(memory/{PROJECT}*)")
    for memory in ac.get("memories", []):
        memory_id = memory["id"]
        _delete_or_cascade(
            f"Memory {memory_id}",
            lambda memory_id=memory_id: ctl.delete_memory(memoryId=memory_id),
        )

    # 3) Identity Provider(LiteLLM 路径才有,bedrock 模式通常不存在)
    if not ac.get("providers"):
        for name in IDENTITY_PROVIDER_NAMES:
            report.skip(f"Identity Provider {name}")
    for provider in ac.get("providers", []):
        name = provider["name"]
        _delete(
            report,
            f"Identity Provider {name}",
            lambda name=name: ctl.delete_api_key_credential_provider(name=name),
        )

    # 4) Gateway Target
    if not target:
        report.skip(f"Gateway Target {GATEWAY_TARGET_NAME}")
    else:
        _delete(
            report,
            f"Gateway Target {GATEWAY_TARGET_NAME} ({target['targetId']})",
            lambda: ctl.delete_gateway_target(
                gatewayIdentifier=gateway["gatewayId"],
                targetId=target["targetId"],
            ),
        )

    # 5) Gateway:目标删除有传播延迟,"has targets associated" 等待重试
    if not gateway:
        report.skip(f"Gateway {GATEWAY_NAME}")
    else:
        label = f"Gateway {GATEWAY_NAME} ({gateway['gatewayId']})"
        for attempt in range(4):
            try:
                ctl.delete_gateway(gatewayIdentifier=gateway["gatewayId"])
                report.ok(label)
                break
            except ClientError as exc:
                message = exc.response.get("Error", {}).get("Message", "")
                if _is_not_found(exc):
                    report.skip(label, "删除时已不存在")
                    break
                if "targets associated" in message and attempt < 3:
                    time.sleep(10)
                    continue
                report.fail(label, exc)
                break


def delete_state_machine(plan: dict, report: Report) -> None:
    sm = plan.get("state_machine")
    if not sm:
        report.skip(f"State Machine {STATE_MACHINE_NAME}")
        return
    _delete(
        report,
        f"State Machine {STATE_MACHINE_NAME}",
        lambda: sfn.delete_state_machine(
            stateMachineArn=sm["stateMachineArn"]
        ),
    )


def delete_lambda(plan: dict, report: Report) -> None:
    lb = plan.get("lambda") or {}
    for name, exists in (lb.get("functions") or {}).items():
        if not exists:
            report.skip(f"Function {name}")
            continue
        _delete(
            report,
            f"Function {name}",
            lambda name=name: lam.delete_function(FunctionName=name),
        )
    versions = lb.get("layer_versions") or []
    if not versions:
        report.skip(f"Layer {SOLVER_LAYER_NAME}")
    for version in versions:
        number = version["Version"]
        _delete(
            report,
            f"Layer {SOLVER_LAYER_NAME} 版本 {number}",
            lambda number=number: lam.delete_layer_version(
                LayerName=SOLVER_LAYER_NAME, VersionNumber=number
            ),
        )


def delete_cognito(plan: dict, report: Report) -> None:
    cg = plan.get("cognito") or {}
    pool = cg.get("pool")
    domain = cg.get("domain")
    if not domain:
        report.skip(f"User Pool Domain {COGNITO_DOMAIN_PREFIX}")
    elif not pool:
        report.skip(
            f"User Pool Domain {COGNITO_DOMAIN_PREFIX}",
            "所属 User Pool 未找到,需手工处理",
        )
        report.failed.append((
            f"User Pool Domain {COGNITO_DOMAIN_PREFIX}",
            "域名存在但找不到同名 User Pool,无法自动删除",
        ))
    else:
        _delete(
            report,
            f"User Pool Domain {COGNITO_DOMAIN_PREFIX}",
            lambda: cognito.delete_user_pool_domain(
                Domain=COGNITO_DOMAIN_PREFIX, UserPoolId=pool["Id"]
            ),
        )
    if not pool:
        report.skip(f"User Pool {COGNITO_POOL_NAME}")
    else:
        _delete(
            report,
            f"User Pool {COGNITO_POOL_NAME} ({pool['Id']})",
            lambda: cognito.delete_user_pool(UserPoolId=pool["Id"]),
        )


def delete_dynamodb(plan: dict, report: Report) -> None:
    if not plan.get("dynamodb"):
        report.skip(f"Table {USERS_TABLE_NAME}")
        return
    _delete(
        report,
        f"Table {USERS_TABLE_NAME}",
        lambda: dynamodb.delete_table(TableName=USERS_TABLE_NAME),
    )


def delete_iam(plan: dict, report: Report) -> None:
    for name, info in (plan.get("iam") or {}).items():
        if info is None:
            report.skip(f"Role {name}")
            continue

        def _delete_role(name=name, info=info):
            for policy_name in info["inline"]:
                iam.delete_role_policy(RoleName=name, PolicyName=policy_name)
            for policy_arn in info["attached"]:
                iam.detach_role_policy(RoleName=name, PolicyArn=policy_arn)
            iam.delete_role(RoleName=name)

        _delete(
            report,
            f"Role {name}(内联 {len(info['inline'])} + 托管 {len(info['attached'])})",
            _delete_role,
        )


def delete_secrets(plan: dict, report: Report) -> None:
    for name, exists in (plan.get("secrets") or {}).items():
        if not exists:
            report.skip(f"Secret {name}")
            continue
        _delete(
            report,
            f"Secret {name}(强制删除)",
            lambda name=name: secretsmanager.delete_secret(
                SecretId=name, ForceDeleteWithoutRecovery=True
            ),
        )


def delete_logs(plan: dict, report: Report) -> None:
    lg = plan.get("logs") or {}
    for delivery in lg.get("deliveries", []):
        delivery_id = delivery["id"]
        _delete(
            report,
            f"Log Delivery {delivery_id}",
            lambda delivery_id=delivery_id: logs.delete_delivery(id=delivery_id),
        )
    for source in lg.get("sources", []):
        name = source["name"]
        _delete(
            report,
            f"Delivery Source {name}",
            lambda name=name: logs.delete_delivery_source(name=name),
        )
    for destination in lg.get("destinations", []):
        name = destination["name"]
        _delete(
            report,
            f"Delivery Destination {name}",
            lambda name=name: logs.delete_delivery_destination(name=name),
        )
    if not lg.get("log_groups"):
        report.skip("Log Group(Lambda/状态机/AgentCore Runtime)")
    for group in lg.get("log_groups", []):
        _delete(
            report,
            f"Log Group {group}",
            lambda group=group: logs.delete_log_group(logGroupName=group),
        )


# 删除顺序:先停/删 CloudFront(含 OAC)-> 空 S3 再删桶 -> API Gateway ->
# AgentCore(target -> gateway -> memory -> runtime -> harness -> identity)
# -> 状态机 -> Lambda 函数 -> Layer 版本 -> Cognito 域 -> 用户池 ->
# DynamoDB -> IAM(内联策略 -> 角色)-> Secrets -> 日志组。
DELETE_STEPS = [
    ("CloudFront", delete_cloudfront),
    ("S3", delete_s3),
    ("API Gateway", delete_api_gateway),
    ("AgentCore", delete_agentcore),
    ("Step Functions", delete_state_machine),
    ("Lambda", delete_lambda),
    ("Cognito", delete_cognito),
    ("DynamoDB", delete_dynamodb),
    ("IAM", delete_iam),
    ("Secrets Manager", delete_secrets),
    ("CloudWatch Logs", delete_logs),
]


def print_summary(report: Report) -> None:
    print("\n=== 删除汇总 ===")
    print(f"已删除: {len(report.deleted)} 项")
    for label in report.deleted:
        print(f"  [已删除] {label}")
    print(f"已跳过(不存在): {len(report.skipped)} 项")
    for label in report.skipped:
        print(f"  [跳过] {label}")
    print(f"失败: {len(report.failed)} 项")
    for label, message in report.failed:
        print(f"  [失败] {label}: {message}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="CYTS 资源删除脚本。默认 dry-run 只读;--yes 才真实删除。"
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="真实执行删除(默认 dry-run,只列出清单)",
    )
    args = parser.parse_args()

    mode = "真实删除" if args.yes else "dry-run(只读,不执行任何删除)"
    print(f"=== CYTS 资源删除计划 [{mode}] ===")
    print(f"账号: {ACCOUNT}  区域: {REGION}  项目: {PROJECT}")

    plan = collect_plan()
    total = print_plan(plan)
    print(f"\n合计: 将删除 {total} 项"
          + (f",查询失败 {len(plan['errors'])} 类" if plan["errors"] else ""))

    if not args.yes:
        print("\ndry-run 结束:未执行任何删除。")
        print("确认清单无误后,真实删除请运行: "
              "python deploy/teardown.py --yes")
        return 0

    if total == 0:
        print("\n没有发现任何项目资源,无需删除。")
        return 0

    print("\n警告:即将永久删除以上全部资源,包括 S3 业务数据、DynamoDB "
          "用户表、Secrets(无恢复期),操作不可恢复!")
    print(f"账号: {ACCOUNT}  区域: {REGION}  项目: {PROJECT}")
    try:
        typed = input(f'请输入项目名 "{PROJECT}" 确认删除: ').strip()
    except (EOFError, KeyboardInterrupt):
        print("\n未输入确认,已取消,未执行任何删除。")
        return 1
    if typed != PROJECT:
        print("项目名不匹配,已取消,未执行任何删除。")
        return 1

    report = Report()
    for index, (name, step) in enumerate(DELETE_STEPS, start=1):
        print(f"\n{index}. 删除 {name}...")
        try:
            step(plan, report)
        except ClientError as exc:
            report.fail(f"{name}(步骤级)", exc)

    print_summary(report)
    if report.failed:
        print("\n存在失败项,请按上面的错误信息手工处理。")
        return 1
    print("\n全部项目资源已删除。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
