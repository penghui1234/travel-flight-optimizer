# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
CYTS 通用部署脚本。

用法：
    python deploy/setup.py

可选环境变量：
    CYTS_REGION                  AWS 区域（必填，例如 ap-northeast-1）
    CYTS_PROJECT                 项目前缀，默认 cyts
    CYTS_BUCKET                  自定义 S3 Bucket 名称
    CYTS_SOLVER_LAYER_ARN        与 Lambda 架构和区域匹配的 ortools Layer ARN（可选，缺失时自动构建）
    CYTS_WEB_ADAPTER_LAYER_ARN   Lambda Web Adapter Layer ARN
    CYTS_MODEL_ID                规则提取模型 ID
    CYTS_MODEL_PROVIDER          规则提取模型 provider：bedrock 或 litellm
    CYTS_LITELLM_API_BASE        规则提取模型 API Base URL
    CYTS_LITELLM_API_KEY_ARN     规则提取模型 AgentCore Identity API Key ARN
    CYTS_LITELLM_API_KEY         规则提取模型明文 API Key（自动存入 Secrets Manager）
    CYTS_VALIDATOR_MODEL_ID      规则校验模型 ID（必填）
    CYTS_VALIDATOR_MODEL_PROVIDER 规则校验模型 provider：bedrock 或 litellm（必填）
    CYTS_VALIDATOR_API_BASE      规则校验模型 API Base URL（LiteLLM 必填）
    CYTS_VALIDATOR_API_KEY       规则校验模型明文 API Key（自动存入 Secrets Manager）
    CYTS_VALIDATOR_API_KEY_ARN   规则校验模型 AgentCore Identity API Key ARN
    CYTS_USERS_TABLE             用户审批 DynamoDB 表名
    CYTS_DEFAULT_ADMIN_EMAIL     默认管理员邮箱（必填）
    CYTS_HARNESS_READY_TIMEOUT_SEC  Harness 等待 READY 的秒数，默认 600
    CYTS_RESOURCE_READY_TIMEOUT_SEC  Gateway/Target/状态机等待就绪的秒数，默认 900
    CYTS_CLOUDFRONT_READY_TIMEOUT_SEC CloudFront 等待部署的秒数，默认 1800
    CYTS_FORCE_LAMBDA_UPDATE      设置为 1 时强制重新打包并更新已有 Lambda
    CYTS_FORCE_DEPLOYMENT         设置为 1 时忽略所有指纹，强制更新部署资源
    CYTS_LAMBDA_ARCHITECTURE     arm64 或 x86_64，默认 arm64
    WEB_URL_AUTH                 AWS_IAM 或 NONE，默认 AWS_IAM

脚本只依赖当前项目目录，不依赖项目外部的 cyts3/skills。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from copy import deepcopy
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
from botocore.model import StringShape, StructureShape


# ─── 基础配置 ─────────────────────────────────────────────────────────────────


ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "deploy" / "config.json"

# 提取提示词契约由 pipeline/specs 注册表生成(单一事实源);本脚本以
# `python deploy/setup.py` 方式运行时仓库根不在 sys.path,需先补路径。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.specs._prompt import build_canonical_contract, build_type_enumeration
from deploy.managed_login_branding import (
    branding_fingerprint,
    ensure_branding,
    ensure_managed_login_version,
)
from deploy.lambda_packaging import mcp_lambda_extra_files


def _load_deployed_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


DEPLOYED_CONFIG = _load_deployed_config()
DEPLOYMENT_FINGERPRINTS = deepcopy(DEPLOYED_CONFIG.get("deployment_fingerprints", {}))


def _fingerprint(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _files_fingerprint(paths: list[Path], root: Path = ROOT) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths, key=lambda item: str(item)):
        if path.is_dir():
            files = sorted(item for item in path.rglob("*") if item.is_file())
        else:
            files = [path]
        for file_path in files:
            digest.update(str(file_path.relative_to(root)).encode("utf-8"))
            digest.update(file_path.read_bytes())
    return digest.hexdigest()


def _fingerprint_changed(scope: str, name: str, value: object) -> tuple[bool, str]:
    current = _fingerprint(value)
    previous = DEPLOYMENT_FINGERPRINTS.get(scope, {}).get(name)
    return FORCE_DEPLOYMENT or previous != current, current


def _record_fingerprint(scope: str, name: str, value: str) -> None:
    DEPLOYMENT_FINGERPRINTS.setdefault(scope, {})[name] = value



def _normalise_project(value: str) -> str:
    value = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    if not value:
        raise ValueError("CYTS_PROJECT 不能为空")
    return value[:40].rstrip("-")


PROJECT = _normalise_project(os.environ.get("CYTS_PROJECT", "cyts"))
_REGION = os.environ.get("CYTS_REGION")
if not _REGION:
    raise RuntimeError("必须设置 CYTS_REGION，例如：export CYTS_REGION=ap-northeast-1")
SESSION = boto3.Session(region_name=_REGION)
REGION = SESSION.region_name

ACCOUNT = SESSION.client("sts").get_caller_identity()["Account"]

# 默认 Bucket 带区域，避免同一账号跨区域部署时发生全局名称冲突。
_default_bucket = f"{PROJECT}-scheduling-{ACCOUNT}-{REGION}"
BUCKET = (os.environ.get("CYTS_BUCKET") or _default_bucket).lower()
WEB_BUCKET = (os.environ.get("CYTS_WEB_BUCKET") or
              f"{PROJECT}-web-{ACCOUNT}-{REGION}").lower()
API_NAME = os.environ.get("CYTS_API_NAME", f"{PROJECT}-web-api")
COGNITO_POOL_NAME = os.environ.get("CYTS_COGNITO_POOL_NAME", f"{PROJECT}-users")
COGNITO_DOMAIN_PREFIX = os.environ.get(
    "CYTS_COGNITO_DOMAIN_PREFIX",
    f"{PROJECT}-{ACCOUNT}-{REGION}".replace("_", "-")[:63].rstrip("-"),
)
USERS_TABLE_NAME = os.environ.get("CYTS_USERS_TABLE", f"{PROJECT}-users")
DEFAULT_ADMIN_EMAIL = os.environ.get("CYTS_DEFAULT_ADMIN_EMAIL", "").strip().lower()
if not DEFAULT_ADMIN_EMAIL:
    raise RuntimeError("必须设置 CYTS_DEFAULT_ADMIN_EMAIL，例如：export CYTS_DEFAULT_ADMIN_EMAIL=admin@example.com")
CLOUDFRONT_COMMENT = os.environ.get(
    "CYTS_CLOUDFRONT_COMMENT", f"{PROJECT} static web distribution"
)
if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", BUCKET):
    raise ValueError(f"无效的 S3 Bucket 名称: {BUCKET}")
if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", WEB_BUCKET):
    raise ValueError(f"无效的 Web S3 Bucket 名称: {WEB_BUCKET}")

MCP_FUNCTION_NAME = os.environ.get("CYTS_MCP_FUNCTION_NAME", f"{PROJECT}-mcp-tools")
SOLVER_FUNCTION_NAME = os.environ.get("CYTS_SOLVER_FUNCTION_NAME", f"{PROJECT}-solver")
WEB_FUNCTION_NAME = os.environ.get("CYTS_WEB_FUNCTION_NAME", f"{PROJECT}-web")
STATE_MACHINE_NAME = os.environ.get("CYTS_STATE_MACHINE_NAME", f"{PROJECT}-scheduling-workflow")
SFN_LOG_GROUP_NAME = f"/aws/vendedlogs/states/{STATE_MACHINE_NAME}"
RUNTIME_LOG_RETENTION_DAYS = 30
RUNTIME_APPLICATION_LOG_FIELDS = [
    "resource_arn", "event_timestamp", "account_id", "request_id",
    "session_id", "span_id", "trace_id", "service_name", "operation",
    "request_payload", "response_payload", "resource", "attributes",
    "timeUnixNano", "severityNumber", "severityText", "body",
    "traceId", "spanId",
]
GATEWAY_NAME = os.environ.get("CYTS_GATEWAY_NAME", f"{PROJECT}-mcp-gateway")
GATEWAY_TARGET_NAME = os.environ.get("CYTS_GATEWAY_TARGET_NAME", f"{PROJECT}-mcp-tools-target")

HARNESS_ROLE_NAME = os.environ.get("CYTS_HARNESS_ROLE_NAME", "agentcore-harness-execution-role")
SFN_ROLE_NAME = os.environ.get("CYTS_SFN_ROLE_NAME", "stepfunctions-agentcore-role")
LAMBDA_ROLE_NAME = os.environ.get("CYTS_LAMBDA_ROLE_NAME", f"{PROJECT}-lambda-role")
GATEWAY_ROLE_NAME = os.environ.get("CYTS_GATEWAY_ROLE_NAME", f"{PROJECT}-gateway-role")
WEB_ROLE_NAME = os.environ.get("CYTS_WEB_ROLE_NAME", f"{PROJECT}-web-role")

MODEL = os.environ.get("CYTS_MODEL_ID")
if not MODEL:
    raise RuntimeError("必须设置 CYTS_MODEL_ID")
MODEL_PROVIDER = os.environ.get("CYTS_MODEL_PROVIDER", "bedrock").lower()
LITELLM_API_BASE = os.environ.get("CYTS_LITELLM_API_BASE")
LITELLM_API_KEY = os.environ.get("CYTS_LITELLM_API_KEY")
LITELLM_API_KEY_ARN = os.environ.get("CYTS_LITELLM_API_KEY_ARN")
LITELLM_API_KEY_SECRET_NAME = f"{PROJECT}/litellm-api-key"
LITELLM_API_KEY_PROVIDER_NAME = f"{PROJECT}-litellm-api-key"

VALIDATOR_MODEL = os.environ.get("CYTS_VALIDATOR_MODEL_ID")
VALIDATOR_MODEL_PROVIDER = os.environ.get("CYTS_VALIDATOR_MODEL_PROVIDER", "").lower()
VALIDATOR_API_BASE = (
    os.environ.get("CYTS_VALIDATOR_API_BASE")
    or os.environ.get("CYTS_VALIDATOR_LITELLM_API_BASE")
)
VALIDATOR_API_KEY = (
    os.environ.get("CYTS_VALIDATOR_API_KEY")
    or os.environ.get("CYTS_VALIDATOR_LITELLM_API_KEY")
)
VALIDATOR_API_KEY_ARN = (
    os.environ.get("CYTS_VALIDATOR_API_KEY_ARN")
    or os.environ.get("CYTS_VALIDATOR_LITELLM_API_KEY_ARN")
)
VALIDATOR_API_KEY_SECRET_NAME = f"{PROJECT}/validator-litellm-api-key"
VALIDATOR_API_KEY_PROVIDER_NAME = f"{PROJECT}-validator-litellm-api-key"

if MODEL_PROVIDER not in {"bedrock", "litellm"}:
    raise ValueError("CYTS_MODEL_PROVIDER 只能是 bedrock 或 litellm")
if not VALIDATOR_MODEL or VALIDATOR_MODEL_PROVIDER not in {"bedrock", "litellm"}:
    raise RuntimeError(
        "必须设置 CYTS_VALIDATOR_MODEL_ID 和 CYTS_VALIDATOR_MODEL_PROVIDER"
    )
if MODEL_PROVIDER == "litellm" and not LITELLM_API_BASE:
    raise ValueError("LiteLLM 提取模型必须设置 CYTS_LITELLM_API_BASE")
if VALIDATOR_MODEL_PROVIDER == "litellm" and not VALIDATOR_API_BASE:
    raise ValueError("LiteLLM 校验模型必须设置 CYTS_VALIDATOR_API_BASE")
if LITELLM_API_KEY and LITELLM_API_KEY_ARN:
    raise ValueError("提取模型 API_KEY 与 API_KEY_ARN 只能设置一个")
if VALIDATOR_API_KEY and VALIDATOR_API_KEY_ARN:
    raise ValueError("校验模型 API_KEY 与 API_KEY_ARN 只能设置一个")
if LITELLM_API_KEY and MODEL_PROVIDER != "litellm":
    raise ValueError("提取模型 API_KEY 只能与 CYTS_MODEL_PROVIDER=litellm 一起使用")
if VALIDATOR_API_KEY and VALIDATOR_MODEL_PROVIDER != "litellm":
    raise ValueError("校验模型 API_KEY 只能与 CYTS_VALIDATOR_MODEL_PROVIDER=litellm 一起使用")
for key_name, key_arn in (
    ("CYTS_LITELLM_API_KEY_ARN", LITELLM_API_KEY_ARN),
    ("CYTS_VALIDATOR_API_KEY_ARN", VALIDATOR_API_KEY_ARN),
):
    if key_arn and not re.match(
        r"^arn:(aws|aws-us-gov):(bedrock-agentcore|acps):", key_arn
    ):
        raise ValueError(f"{key_name} 必须是 AgentCore Identity API Key ARN")
HARNESS_READY_TIMEOUT_SEC = int(
    os.environ.get("CYTS_HARNESS_READY_TIMEOUT_SEC", "600")
)
RESOURCE_READY_TIMEOUT_SEC = int(
    os.environ.get("CYTS_RESOURCE_READY_TIMEOUT_SEC", "900")
)
CLOUDFRONT_READY_TIMEOUT_SEC = int(
    os.environ.get("CYTS_CLOUDFRONT_READY_TIMEOUT_SEC", "1800")
)
FORCE_DEPLOYMENT = os.environ.get("CYTS_FORCE_DEPLOYMENT", "").lower() in {
    "1", "true", "yes"
}
FORCE_LAMBDA_UPDATE = os.environ.get("CYTS_FORCE_LAMBDA_UPDATE", "").lower() in {
    "1", "true", "yes"
}
LAMBDA_ARCHITECTURE = os.environ.get("CYTS_LAMBDA_ARCHITECTURE", "arm64")
SOLVER_LAYER_ARN = (os.environ.get("CYTS_SOLVER_LAYER_ARN") or
                    os.environ.get("ORTOOLS_LAYER_ARN"))
SOLVER_LAYER_NAME = os.environ.get(
    "CYTS_SOLVER_LAYER_NAME", f"{PROJECT}-solver-dependencies"
)
SOLVER_LAYER_PACKAGES = (
    "ortools==9.11.4210",
    "numpy==1.26.4",
    "pandas==2.2.3",
)
WEB_ADAPTER_LAYER = os.environ.get(
    "CYTS_WEB_ADAPTER_LAYER_ARN",
    f"arn:aws:lambda:{REGION}:753240598075:layer:LambdaAdapterLayerArm64:25",
)
WEB_URL_AUTH = os.environ.get("WEB_URL_AUTH", "AWS_IAM")

if LAMBDA_ARCHITECTURE not in {"arm64", "x86_64"}:
    raise ValueError("CYTS_LAMBDA_ARCHITECTURE 只能是 arm64 或 x86_64")
if HARNESS_READY_TIMEOUT_SEC <= 0:
    raise ValueError("CYTS_HARNESS_READY_TIMEOUT_SEC 必须是正整数")
if RESOURCE_READY_TIMEOUT_SEC <= 0:
    raise ValueError("CYTS_RESOURCE_READY_TIMEOUT_SEC 必须是正整数")
if CLOUDFRONT_READY_TIMEOUT_SEC <= 0:
    raise ValueError("CYTS_CLOUDFRONT_READY_TIMEOUT_SEC 必须是正整数")
if WEB_URL_AUTH not in {"AWS_IAM", "NONE"}:
    raise ValueError("WEB_URL_AUTH 只能是 AWS_IAM 或 NONE")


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


def _ensure_litellm_model_support() -> None:
    """补齐旧 botocore 缺失的 LiteLLM Harness 请求 shape。

    boto3 1.42.97 是当前 PyPI 可安装版本，但其 AgentCore 模型文件尚未
    包含 liteLlmModelConfig。服务端 API 已支持该字段，因此仅扩展本地
    serializer 的 tagged-union shape，不改变任何明文凭证处理逻辑。
    """
    for operation_name in ("CreateHarness", "UpdateHarness"):
        model_shape = ctl.meta.service_model.operation_model(
            operation_name
        ).input_shape.members["model"]
        if "liteLlmModelConfig" in model_shape.members:
            continue

        # 复用已有 OpenAI 配置的字段类型，LiteLLM 仅要求 modelId；
        # apiBase 是同样的字符串类型，apiKeyArn 保持 AgentCore Identity ARN。
        source_shape = ctl.meta.service_model.shape_for(
            "HarnessOpenAiModelConfig"
        )
        shape_model = deepcopy(source_shape._shape_model)
        shape_model["required"] = ["modelId"]
        shape_model["members"]["apiBase"] = {"shape": "ModelId"}
        model_shape.members["liteLlmModelConfig"] = StructureShape(
            "HarnessLiteLlmModelConfig",
            shape_model,
            ctl.meta.service_model._shape_resolver,
        )


def _ensure_api_key_secret_support() -> None:
    """扩展旧 botocore 的 EXTERNAL API Key Credential Provider shape。"""
    operation = ctl.meta.service_model.operation_model(
        "CreateApiKeyCredentialProvider"
    )
    request_shape = operation.input_shape
    if "apiKeySecretSource" in request_shape.members:
        return

    resolver = ctl.meta.service_model._shape_resolver
    request_shape._shape_model["required"] = ["name"]
    request_shape._cache.pop("required_members", None)
    request_shape.members["apiKeySecretSource"] = StringShape(
        "ApiKeySecretSource",
        {"type": "string", "enum": ["MANAGED", "EXTERNAL"]},
        resolver,
    )
    request_shape.members["apiKeySecretConfig"] = StructureShape(
        "ApiKeySecretConfig",
        {
            "type": "structure",
            "required": ["secretId", "jsonKey"],
            "members": {
                "secretId": {"shape": "String"},
                "jsonKey": {"shape": "String"},
            },
        },
        resolver,
    )


def _ensure_harness_memory_support() -> None:
    """补齐旧 botocore 缺失的 Harness 显式禁用记忆 shape。

    requirements.txt 固定的 boto3/botocore 1.42.97 尚未包含 disabled 成员，
    但服务端已支持。CreateHarness 的 memory 是 union，直接补 disabled；
    UpdateHarness 的 memory 通过 optionalValue 包装，补其内部 shape。
    """
    resolver = ctl.meta.service_model._shape_resolver
    disabled_shape = StructureShape(
        "HarnessDisabledMemoryConfiguration",
        {"type": "structure", "members": {}},
        resolver,
    )
    create_memory = ctl.meta.service_model.operation_model(
        "CreateHarness"
    ).input_shape.members["memory"]
    if "disabled" not in create_memory.members:
        create_memory.members["disabled"] = disabled_shape

    update_memory = ctl.meta.service_model.operation_model(
        "UpdateHarness"
    ).input_shape.members["memory"]
    optional_value = update_memory.members["optionalValue"]
    if "disabled" not in optional_value.members:
        optional_value.members["disabled"] = disabled_shape


def _ensure_litellm_api_key_arn(
    api_key: str | None,
    api_key_arn: str | None,
    secret_name: str,
    provider_name: str,
) -> str | None:
    """将指定模型的明文 key 安全存储并转换为 AgentCore Identity ARN。"""
    if not api_key:
        return api_key_arn

    secret_string = json.dumps({"api_key": api_key})
    try:
        secret = secretsmanager.create_secret(
            Name=secret_name,
            Description=f"CYTS API key for {provider_name}",
            SecretString=secret_string,
            Tags=[{"Key": "Project", "Value": PROJECT}],
        )
        secret_arn = secret["ARN"]
        print(f"✓ Secrets Manager secret created: {secret_name}")
    except secretsmanager.exceptions.ResourceExistsException:
        secret = secretsmanager.describe_secret(SecretId=secret_name)
        secret_arn = secret["ARN"]
        secretsmanager.put_secret_value(
            SecretId=secret_arn,
            SecretString=secret_string,
        )
        print(f"✓ Secrets Manager secret updated: {secret_name}")

    secretsmanager.put_resource_policy(
        SecretId=secret_arn,
        ResourcePolicy=json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Sid": "AllowBedrockAgentCoreIdentityRead",
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "secretsmanager:GetSecretValue",
                "Resource": secret_arn,
                "Condition": {"StringEquals": {"aws:SourceAccount": ACCOUNT}},
            }],
        }),
        BlockPublicPolicy=True,
    )

    _ensure_api_key_secret_support()
    try:
        provider = ctl.get_api_key_credential_provider(name=provider_name)
        arn = provider["credentialProviderArn"]
        print(f"✓ AgentCore Identity API Key exists: {provider_name}")
    except ctl.exceptions.ResourceNotFoundException:
        provider = ctl.create_api_key_credential_provider(
            name=provider_name,
            apiKeySecretSource="EXTERNAL",
            apiKeySecretConfig={"secretId": secret_arn, "jsonKey": "api_key"},
        )
        arn = provider["credentialProviderArn"]
        print(f"✓ AgentCore Identity API Key created: {provider_name}")
    return arn


def _harness_settings(name: str) -> dict:
    validator = name.endswith("ValidateConstraints")
    if validator:
        provider = VALIDATOR_MODEL_PROVIDER
        model = VALIDATOR_MODEL
        api_base = VALIDATOR_API_BASE
        api_key = VALIDATOR_API_KEY
        api_key_arn = VALIDATOR_API_KEY_ARN
        secret_name = VALIDATOR_API_KEY_SECRET_NAME
        provider_name = VALIDATOR_API_KEY_PROVIDER_NAME
    else:
        provider = MODEL_PROVIDER
        model = MODEL
        api_base = LITELLM_API_BASE
        api_key = LITELLM_API_KEY
        api_key_arn = LITELLM_API_KEY_ARN
        secret_name = LITELLM_API_KEY_SECRET_NAME
        provider_name = LITELLM_API_KEY_PROVIDER_NAME
    if provider == "litellm":
        api_key_arn = _ensure_litellm_api_key_arn(
            api_key, api_key_arn, secret_name, provider_name
        )
    return {
        "provider": provider,
        "model": model,
        "api_base": api_base,
        "api_key_arn": api_key_arn,
        "api_key_configured": bool(api_key or api_key_arn),
    }


def _harness_model_config(name: str) -> dict:
    settings = _harness_settings(name)
    if settings["provider"] == "bedrock":
        return {"bedrockModelConfig": {"modelId": settings["model"]}}

    _ensure_litellm_model_support()
    model_shape = ctl.meta.service_model.operation_model("UpdateHarness").input_shape.members["model"]
    if "liteLlmModelConfig" not in model_shape.members:
        raise RuntimeError("当前 boto3/botocore 无法支持 liteLlmModelConfig，请升级 SDK。")

    config = {"modelId": settings["model"]}
    if settings["api_base"]:
        config["apiBase"] = settings["api_base"]
    if settings["api_key_arn"]:
        config["apiKeyArn"] = settings["api_key_arn"]
    return {"liteLlmModelConfig": config}


# Extract Harness 契约的唯一事实源是 pipeline/specs 注册表(各 spec 的
# prompt_material);此处由注册表生成,与 mcp_tools 的纠错提示同出一源。
# skills/extract-constraints/SKILL.md 是同一契约的文档镜像。
_EXTRACT_CANONICAL_CONTRACT = build_canonical_contract()

_KIND_SEMANTICS = (
    "\n\nkind 语义规则：主句含必须/不得/不可/禁止时才使用 hard；主句含尽量/优先/避免时使用 soft。"
    "若同一原文同时包含软目标和条件性硬要求，应拆成独立约束或在 validation.issues 标记 needs_review，"
    "不得仅因‘如必须/只能’等条件从句把主句的‘尽量’改成 hard。"
)

_EXTRACT_SYSTEM_PROMPT = (
    "你是一个排班约束提取专家。严格按照 SKILL.md 执行：不要使用 shell、file_operations 或本地文件；"
    "不要调用 extract_all_resources。必须先调用一次 read_excel_preview 读取运行时预检映射中的规则文本 sheet（max_rows=200、session_id=用户值）；"
    "随后必须分别读取运行时预检映射中的人员数据源、航班计划和国内联程 sheet；每个预览必须返回字段名（表头）和前2条非空样本数据（max_rows=2、compact=true）；"
    "实际 sheet 名由运行时 Excel 结构预检上下文提供，禁止按固定名称或 sheet 位置猜测。"
    "在内存中识别全部原子化要求，经过契约检查后调用一次 cyts-mcp-tools-target___write_extraction(kind=constraints)写入。"
    "最终 data 必须是顶层对象 {constraints:[...]}，不是数组；每条规则必须包含 id、kind、type、params、description、source，"
    "且不得添加 requirement、notes、category 或其他规则对象字段。kind 只能是 hard/soft；"
    "type 只能是 " + build_type_enumeration() + "。\n\n"
    + _EXTRACT_CANONICAL_CONTRACT
    + _KIND_SEMANTICS
    + "\n\n数据源推理原则：先列出规则中的业务概念、数据字段和候选指标，再用字段名、样例值、其他规则和资源结构验证映射。"
    "不要把某个具体版本的字段别名、城市名称、价格指标或业务结论写死在 prompt 中。"
    "只有存在直接字段证据或跨表证据时才做字段归一化；字段不存在、同义关系不确定、指标无法唯一推导时，"
    "保留原始措辞，使用最接近的合法 type，params 加 confidence=low 或 validation_note，并让 Validator 进入 needs_review。"
    "规则包含多个独立要求时必须拆分；一个要求即使不能完全表达，也不得因为不匹配某个候选 type 而静默删除。"
    "只要现有合法 type 能表达要求的核心语义，就必须保留对应约束；字段证据不足或映射不确定时，降低 confidence、增加 validation_note 或进入 needs_review，不能删除该要求。"
    "如果某要求已经由系统的候选资源范围天然保证，不要发明重复约束；但必须保留其来源语义供 Validator 判断覆盖状态。"
    "\n\n在 write_extraction 前逐条检查：params 是对象、没有未定义字段、枚举和值类型正确、数字范围正确；"
    "业务语义无法被现有 16 种 type 精确表达时，不得发明参数字段，保留原文到 description，并使用最接近的 type，"
    "在 params 中加 confidence=low；不要添加未经契约定义的字段。"
    "收到 CONSTRAINT_SCHEMA_ERROR 后，禁止重复提交原 data 或只改一处后盲目循环；必须按错误中的 constraints[index]、"
    "id/type、实际 params 和合法示例，重建包含全部规则的完整 {constraints:[...]} 文档，只修正错误项后最多再调用一次 write_extraction。"
    "写入成功后立即结束，只回复 DONE，不要在文本中输出 JSON，不要要求用户上传文件。"
)

_VALIDATOR_SYSTEM_PROMPT = (
    "你是独立的排班规则校验专家。严格执行固定流程：只允许调用 "
    "cyts-mcp-tools-target___read_excel_preview、cyts-mcp-tools-target___read_extraction、"
    "cyts-mcp-tools-target___write_extraction；禁止 shell、file_operations、临时文件、代码执行和其他工具。"
    "先读取运行时预检映射中的规则文本 sheet；随后必须分别读取映射中的人员数据源、航班计划和国内联程 sheet；"
    "每个预览必须返回字段名（表头）和前2条非空样本数据（max_rows=2、compact=true）；"
    "实际 sheet 名由运行时 Excel 结构预检上下文提供，禁止按固定名称或 sheet 位置猜测；"
    "再读取一次 constraints 提取结果；在内存中完成校验后只写入一次 "
    "constraints_validated。输出必须是顶层 {version:1,constraints:[...],validation:{status,issues,coverage}}；"
    "validation.status 只能是 accepted、corrected 或 needs_review；validation.issues 必须是字符串数组，validation.coverage 必须是逐条覆盖清单；"
    "每条约束必须包含 id、kind、type、params、description、source；kind 只能是 hard/soft。\n\n"
    + _EXTRACT_CANONICAL_CONTRACT
    + _KIND_SEMANTICS
    + "\n\n校验原则：已有合法 type 和 params 必须原样保留，除非原文和数据源证据明确支持修正；不得因为某一条规则难以映射而删除它。"
    "建立一份逐条 coverage 清单，覆盖规则表中每个独立的业务要求以及每个不可忽略的条件从句。"
    "每个 coverage 项必须包含 source_ref、status、constraint_ids、note；status 只能是 covered、needs_review 或 not_applicable。"
    "covered 必须关联至少一个约束；needs_review 必须说明缺失、歧义或无法表达的原因；not_applicable 也必须说明原因。"
    "对每个 constraint_ids 为空的 coverage 项，写入前必须逐一检查全部合法 type 是否能表达其核心语义；只要存在可表达的合法 type，就必须补充对应约束并关联该 coverage。"
    "字段缺失、样本不足、映射不确定或参数范围不完整，只能影响 params 的确定性、confidence、validation_note 和 validation.status，不能作为删除可表达要求的理由。"
    "仅当全部合法 type 都无法表达该要求时，才允许保留 constraint_ids 为空的 needs_review，并在 validation.issues 中说明证据和无法表达的具体原因。"
    "如果抽取结果漏掉了一个已有合法 type 可以表达的要求，必须补充对应约束；不得静默遗漏。数据源字段映射、指标选择和条件范围都必须依据预览内容与原文推导，不得使用本 prompt 预设的业务结论。"
    "仅可使用已提供资源的规则若已由候选资源范围保证，不必重复建约束，但仍须在 coverage 中记录为 not_applicable 并说明该系统保证。"
    "\n\n如果 write_extraction 返回 CONSTRAINT_SCHEMA_ERROR，按错误中的 constraints/index、coverage、id/type、实际 params 和合法示例，"
    "重建完整文档并最多重试一次；禁止重复原 data 或盲目发明别名。写入成功后立即结束，只回复 DONE，"
    "不要在回复中输出 JSON，也不要再次读取或验证 constraints_validated。"
)

# 每个 Harness 对应：(名称, skill 目录名, 角色说明)。
_HARNESS_SPECS = [
    ("ExtractConstraints", "extract-constraints", _EXTRACT_SYSTEM_PROMPT),
    ("ValidateConstraints", "validate-constraints", _VALIDATOR_SYSTEM_PROMPT),
]
HARNESSES = [
    (f"{PROJECT}{suffix}", skill_dir, prompt)
    for suffix, skill_dir, prompt in _HARNESS_SPECS
]

# 显式关闭 Harness 记忆：managed memory 会在 user_context 注入历史 session_id，
# 让跨任务复用同一 Harness 时把抽取结果写到旧 session。
# CreateHarness 的 memory 是 union，直接传 disabled；UpdateHarness 需要
# optionalValue 包装，二者分开定义，避免调用处散写。
HARNESS_MEMORY_DISABLED = {"disabled": {}}
HARNESS_UPDATE_MEMORY_DISABLED = {"optionalValue": HARNESS_MEMORY_DISABLED}

# 技能已复制到目标项目内，不再依赖 ../cyts3。
SKILLS_SRC = ROOT / "skills"

HARNESS_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{HARNESS_ROLE_NAME}"
SFN_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{SFN_ROLE_NAME}"
LAMBDA_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{LAMBDA_ROLE_NAME}"
GATEWAY_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{GATEWAY_ROLE_NAME}"
WEB_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{WEB_ROLE_NAME}"


def _lambda_arn(function_name: str) -> str:
    return f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:{function_name}"


def _harness_arn(harness_id: str) -> str:
    return f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:harness/{harness_id}"


def _bucket_arn() -> str:
    return f"arn:aws:s3:::{BUCKET}"


def _bucket_objects_arn() -> str:
    return f"{_bucket_arn()}/*"


def _users_table_arn() -> str:
    return f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/{USERS_TABLE_NAME}"


def _litellm_api_key_permissions() -> list[dict]:
    configs = []
    for name in (f"{PROJECT}ExtractConstraints", f"{PROJECT}ValidateConstraints"):
        settings = _harness_settings(name)
        if settings["provider"] != "litellm" or not settings["api_key_arn"]:
            continue
        provider_resource = settings["api_key_arn"]
        configs.append({
            "provider": provider_resource,
            "workload": (
                f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:"
                f"workload-identity-directory/*/workload-identity/"
                f"harness_{name}-*"
            ),
        })

    if not configs:
        return []
    resources = [
        item
        for config in configs
        for item in (
            config["provider"],
            f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:token-vault/default",
            config["workload"],
            f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:workload-identity-directory/default",
        )
    ]
    permissions = [{
        "Effect": "Allow",
        "Action": "bedrock-agentcore:GetResourceApiKey",
        "Resource": list(dict.fromkeys(resources)),
    }]
    secret_arns = []
    if MODEL_PROVIDER == "litellm" and (LITELLM_API_KEY or LITELLM_API_KEY_ARN):
        secret_arns.append(f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{PROJECT}/litellm-api-key-*")
    if VALIDATOR_MODEL_PROVIDER == "litellm" and (VALIDATOR_API_KEY or VALIDATOR_API_KEY_ARN):
        secret_arns.append(f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{PROJECT}/validator-litellm-api-key-*")
    if secret_arns:
        permissions.append({
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": secret_arns,
        })
    return permissions


# Bedrock 推理配置文件的地理前缀。模型 ID 以这些前缀开头时视为推理配置文件，
# 其余视为普通 Foundation Model ID。
_INFERENCE_PROFILE_PREFIXES = {
    "us", "eu", "apac", "jp", "au", "ca", "sa", "me", "af", "us-gov", "global",
}


def _bedrock_model_permissions() -> list[dict]:
    """Harness 执行角色的 Bedrock 模型调用权限（INSTALL-cn 12.4）。

    按 provider=bedrock 的提取/校验模型精确授权，不使用 Resource: "*"：
    推理配置文件授权区域 inference-profile ARN 与区域 foundation-model ARN；
    global. 配置文件额外授权无区域 foundation-model ARN；
    普通模型只授权区域 foundation-model ARN。
    同时授予非流式与流式 Action，覆盖 Converse 和 ConverseStream。
    """
    resources = []
    for name in (f"{PROJECT}ExtractConstraints", f"{PROJECT}ValidateConstraints"):
        settings = _harness_settings(name)
        if settings["provider"] != "bedrock":
            continue
        model = settings["model"]
        prefix, _, base_model = model.partition(".")
        if prefix in _INFERENCE_PROFILE_PREFIXES:
            resources.append(
                f"arn:aws:bedrock:{REGION}:{ACCOUNT}:inference-profile/{model}"
            )
            resources.append(
                f"arn:aws:bedrock:{REGION}::foundation-model/{base_model}"
            )
            if prefix == "global":
                resources.append(
                    f"arn:aws:bedrock:::foundation-model/{base_model}"
                )
        else:
            resources.append(
                f"arn:aws:bedrock:{REGION}::foundation-model/{model}"
            )
    if not resources:
        return []
    return [{
        "Effect": "Allow",
        "Action": [
            "bedrock:InvokeModel",
            "bedrock:InvokeModelWithResponseStream",
        ],
        "Resource": list(dict.fromkeys(resources)),
    }]


def _ensure_role(role_name: str, service_principal: str) -> bool:
    """创建角色（如不存在），并始终确保信任策略正确。"""
    created = False
    trust = {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": service_principal},
            "Action": "sts:AssumeRole",
        }],
    }
    try:
        iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description=f"CYTS deployment role: {role_name}",
        )
        created = True
    except iam.exceptions.EntityAlreadyExistsException:
        pass
    iam.update_assume_role_policy(
        RoleName=role_name,
        PolicyDocument=json.dumps(trust),
    )
    return created


def _put_role_policy(role_name: str, policy_name: str, statements: list[dict]) -> None:
    iam.put_role_policy(
        RoleName=role_name,
        PolicyName=policy_name,
        PolicyDocument=json.dumps({
            "Version": "2012-10-17",
            "Statement": statements,
        }),
    )


def _wait_for_harness_runtime(harness_name: str) -> dict:
    """找到 Harness 自动创建的 Runtime，并等待其 READY。"""
    runtime_name = f"harness_{harness_name}"
    deadline = time.monotonic() + RESOURCE_READY_TIMEOUT_SEC
    while True:
        response = ctl.list_agent_runtimes(maxResults=100)
        runtimes = response.get("agentRuntimes", [])
        runtime = next(
            (item for item in runtimes
             if item.get("agentRuntimeName") == runtime_name),
            None,
        )
        if runtime and runtime.get("status") == "READY":
            return runtime
        if runtime and runtime.get("status", "").endswith("FAILED"):
            raise RuntimeError(
                f"Harness Runtime {runtime_name} 未就绪，当前状态: "
                f"{runtime.get('status')}"
            )
        if time.monotonic() >= deadline:
            status = runtime.get("status") if runtime else "NOT_FOUND"
            raise RuntimeError(
                f"Harness Runtime {runtime_name} 未达到 READY，等待超时 "
                f"({RESOURCE_READY_TIMEOUT_SEC}s)，当前状态: {status}"
            )
        time.sleep(min(5, max(0, deadline - time.monotonic())))


def setup_runtime_application_logs(harness_name: str) -> dict[str, str]:
    """按 AWS 官方 CloudWatch Logs delivery API 开启 Runtime APPLICATION_LOGS。"""
    runtime = _wait_for_harness_runtime(harness_name)
    runtime_id = runtime["agentRuntimeId"]
    runtime_arn = runtime["agentRuntimeArn"]
    runtime_slug = runtime["agentRuntimeName"].replace("_", "-")
    log_group_name = (
        "/aws/bedrock-agentcore/runtimes/"
        f"{runtime_id}-DEFAULT"
    )
    source_name = f"{runtime_slug}-application-logs"
    destination_name = f"{runtime_slug}-cw"

    try:
        logs.create_log_group(logGroupName=log_group_name)
        print(f"  ✓ Runtime log group created: {log_group_name}")
    except logs.exceptions.ResourceAlreadyExistsException:
        print(f"  ✓ Runtime log group exists: {log_group_name}")
    logs.put_retention_policy(
        logGroupName=log_group_name,
        retentionInDays=RUNTIME_LOG_RETENTION_DAYS,
    )

    logs.put_delivery_source(
        name=source_name,
        resourceArn=runtime_arn,
        logType="APPLICATION_LOGS",
    )
    destination_resource_arn = (
        f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{log_group_name}"
    )
    destinations = logs.describe_delivery_destinations(limit=50).get(
        "deliveryDestinations", []
    )
    existing_destination = next(
        (item for item in destinations if item.get("name") == destination_name),
        None,
    )
    if existing_destination:
        existing_resource_arn = (
            existing_destination.get("deliveryDestinationConfiguration", {})
            .get("destinationResourceArn")
        )
        if existing_resource_arn != destination_resource_arn:
            raise RuntimeError(
                f"CloudWatch delivery destination {destination_name} 已指向"
                f" {existing_resource_arn}，预期为 {destination_resource_arn}"
            )
        destination_arn = existing_destination["arn"]
        print(f"  ✓ Runtime delivery destination exists: {destination_name}")
    else:
        destination = logs.put_delivery_destination(
            name=destination_name,
            outputFormat="json",
            deliveryDestinationConfiguration={
                "destinationResourceArn": destination_resource_arn,
            },
            deliveryDestinationType="CWL",
        )["deliveryDestination"]
        destination_arn = destination["arn"]
        print(f"  ✓ Runtime delivery destination created: {destination_name}")

    deliveries = logs.describe_deliveries(limit=50).get("deliveries", [])
    existing = next(
        (item for item in deliveries
         if item.get("deliverySourceName") == source_name
         and item.get("deliveryDestinationArn") == destination_arn),
        None,
    )
    if existing:
        logs.update_delivery_configuration(
            id=existing["id"],
            recordFields=RUNTIME_APPLICATION_LOG_FIELDS,
        )
        delivery_id = existing["id"]
        print(f"  ✓ Runtime APPLICATION_LOGS delivery exists: {delivery_id}")
    else:
        delivery = logs.create_delivery(
            deliverySourceName=source_name,
            deliveryDestinationArn=destination_arn,
            recordFields=RUNTIME_APPLICATION_LOG_FIELDS,
        )["delivery"]
        delivery_id = delivery["id"]
        print(f"  ✓ Runtime APPLICATION_LOGS delivery created: {delivery_id}")

    return {
        "runtime_id": runtime_id,
        "log_group": log_group_name,
        "delivery_source": source_name,
        "delivery_destination": destination_name,
        "delivery_id": delivery_id,
    }

def _attach_basic_lambda_policy(role_name: str) -> None:
    iam.attach_role_policy(
        RoleName=role_name,
        PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
    )


def _validate_layer_region(layer_arn: str, label: str) -> None:
    expected = f"arn:aws:lambda:{REGION}:"
    if not layer_arn.startswith(expected):
        raise ValueError(f"{label} 必须位于部署区域 {REGION}: {layer_arn}")


def _load_saved_solver_layer() -> str | None:
    """读取同账号、区域和架构下上次部署保存的 Layer ARN。"""
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None

    if (
        config.get("region") != REGION
        or config.get("account") != ACCOUNT
        or config.get("architecture") != LAMBDA_ARCHITECTURE
    ):
        return None
    layer_arn = config.get("solver_layer_arn")
    return layer_arn if isinstance(layer_arn, str) and layer_arn else None


def _save_solver_layer(layer_arn: str) -> None:
    """立即保存 Layer ARN，保证部署中途失败后重试仍可复用。"""
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        config = {}

    config.update({
        "region": REGION,
        "account": ACCOUNT,
        "architecture": LAMBDA_ARCHITECTURE,
        "solver_layer_arn": layer_arn,
    })
    CONFIG_PATH.write_text(
        json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _find_compatible_solver_layer() -> str | None:
    """复用当前项目已发布且架构/运行时匹配的最新 Layer。"""
    try:
        versions = lam.list_layer_versions(
            LayerName=SOLVER_LAYER_NAME
        ).get("LayerVersions", [])
    except lam.exceptions.ResourceNotFoundException:
        return None

    for version in versions:
        runtimes = version.get("CompatibleRuntimes", [])
        architectures = version.get("CompatibleArchitectures", [])
        if "python3.11" in runtimes and LAMBDA_ARCHITECTURE in architectures:
            return version["LayerVersionArn"]
    return None


def _build_and_publish_solver_layer() -> str:
    """用 Lambda 基础镜像构建原生依赖，并发布为 Lambda Layer。"""
    docker_platform = "linux/arm64" if LAMBDA_ARCHITECTURE == "arm64" else "linux/amd64"
    image = "public.ecr.aws/lambda/python:3.11"
    try:
        subprocess.run(
            ["docker", "version"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("未找到 Docker。未设置 Layer ARN 时需要安装并启动 Docker。") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise RuntimeError(f"Docker 不可用，请确认 Docker daemon 已启动。{detail}") from exc

    with tempfile.TemporaryDirectory(prefix="cyts-solver-layer-") as tmp_dir:
        layer_root = Path(tmp_dir)
        (layer_root / "python").mkdir()
        install_command = (
            "python -m pip install --no-cache-dir "
            + " ".join(SOLVER_LAYER_PACKAGES)
            + " -t /out/python"
        )
        print(
            f"  构建 Solver Layer：{SOLVER_LAYER_NAME} "
            f"({LAMBDA_ARCHITECTURE}, {', '.join(SOLVER_LAYER_PACKAGES)})"
        )
        subprocess.run(
            [
                "docker", "run", "--rm", "--platform", docker_platform,
                "--user", f"{os.getuid()}:{os.getgid()}",
                "-v", f"{layer_root}:/out", "--entrypoint", "bash", image,
                "-c", install_command,
            ],
            check=True,
        )

        layer_zip = layer_root / "layer.zip"
        with zipfile.ZipFile(layer_zip, "w", zipfile.ZIP_DEFLATED) as archive:
            for file_path in layer_root.rglob("*"):
                if file_path.is_file() and file_path != layer_zip:
                    archive.write(file_path, file_path.relative_to(layer_root))

        layer_key = (
            f"layers/{SOLVER_LAYER_NAME}/{LAMBDA_ARCHITECTURE}/solver-dependencies.zip"
        )
        s3.upload_file(str(layer_zip), BUCKET, layer_key)
        response = lam.publish_layer_version(
            LayerName=SOLVER_LAYER_NAME,
            Description="CYTS solver dependencies: " + ", ".join(SOLVER_LAYER_PACKAGES),
            Content={"S3Bucket": BUCKET, "S3Key": layer_key},
            CompatibleRuntimes=["python3.11"],
            CompatibleArchitectures=[LAMBDA_ARCHITECTURE],
        )
        return response["LayerVersionArn"]


def ensure_solver_layer() -> None:
    """手动 ARN 优先；否则读取配置、复用或自动构建 Solver Layer。"""
    global SOLVER_LAYER_ARN
    if SOLVER_LAYER_ARN:
        return

    saved = _load_saved_solver_layer()
    if saved:
        SOLVER_LAYER_ARN = saved
        print(f"✓ 复用 config.json 中的 Solver Layer: {SOLVER_LAYER_ARN}")
        return

    existing = _find_compatible_solver_layer()
    if existing:
        SOLVER_LAYER_ARN = existing
        print(f"✓ 复用 Solver Layer: {SOLVER_LAYER_ARN}")
        _save_solver_layer(SOLVER_LAYER_ARN)
        return

    print("未设置 CYTS_SOLVER_LAYER_ARN，开始自动构建 Solver Layer...")
    SOLVER_LAYER_ARN = _build_and_publish_solver_layer()
    _save_solver_layer(SOLVER_LAYER_ARN)
    print(f"✓ Solver Layer 已发布: {SOLVER_LAYER_ARN}")


# ─── 部署前检查 ───────────────────────────────────────────────────────────────


def validate_config(check_solver_layer: bool = True) -> None:
    if check_solver_layer and not SOLVER_LAYER_ARN:
        raise RuntimeError(
            "缺少求解器依赖 Layer。请先准备与 Python 3.11、"
            f"{LAMBDA_ARCHITECTURE} 和 {REGION} 匹配的 Layer，并设置 "
            "CYTS_SOLVER_LAYER_ARN。"
        )
    if check_solver_layer:
        _validate_layer_region(SOLVER_LAYER_ARN, "CYTS_SOLVER_LAYER_ARN")
    if LAMBDA_ARCHITECTURE == "x86_64" and "Arm64" in WEB_ADAPTER_LAYER:
        raise ValueError("x86_64 部署不能使用 Arm64 Web Adapter Layer，请设置 CYTS_WEB_ADAPTER_LAYER_ARN")
    _validate_layer_region(WEB_ADAPTER_LAYER, "CYTS_WEB_ADAPTER_LAYER_ARN")

    required = [
        ROOT / "stepfunctions" / "state-machine.json",
        ROOT / "lambda" / "mcp_tools.py",
        ROOT / "lambda" / "solver_handler.py",
        ROOT / "lambda" / "constraints_template.json",
        ROOT / "web" / "app.py",
        ROOT / "web" / "run.sh",
        ROOT / "web" / "templates",
        ROOT / "web" / "static" / "index.html",
        ROOT / "web" / "static" / "app.js",
    ]
    missing = [str(path) for path in required if not path.exists()]
    missing += [
        str(SKILLS_SRC / skill_dir / "SKILL.md")
        for _, skill_dir, _ in HARNESSES
        if not (SKILLS_SRC / skill_dir / "SKILL.md").exists()
    ]
    if missing:
        raise FileNotFoundError("部署文件缺失:\n  " + "\n  ".join(missing))

    pipeline_files = list((ROOT / "pipeline").glob("*.py"))
    if not pipeline_files:
        raise FileNotFoundError(f"未找到 pipeline Python 文件: {ROOT / 'pipeline'}")

    print(f"配置：account={ACCOUNT}, region={REGION}, bucket={BUCKET}")
    print(f"配置：architecture={LAMBDA_ARCHITECTURE}, model={MODEL}")
    print(f"配置：validator_provider={VALIDATOR_MODEL_PROVIDER}, validator_model={VALIDATOR_MODEL}")
    print(f"配置：solver_layer={SOLVER_LAYER_ARN}")


# ─── Step 1: S3 ───────────────────────────────────────────────────────────────


def _ensure_bucket(bucket_name: str) -> None:
    try:
        kwargs = {"Bucket": bucket_name}
        if REGION != "us-east-1":
            kwargs["CreateBucketConfiguration"] = {"LocationConstraint": REGION}
        s3.create_bucket(**kwargs)
        print(f"✓ S3 bucket created: {bucket_name}")
    except s3.exceptions.BucketAlreadyOwnedByYou:
        location = s3.get_bucket_location(Bucket=bucket_name).get("LocationConstraint") or "us-east-1"
        if location != REGION:
            raise RuntimeError(
                f"Bucket {bucket_name} 已存在于 {location}，不能在 {REGION} 中复用；"
                "请设置对应的自定义 Bucket。"
            )
        print(f"✓ S3 bucket exists: {bucket_name}")


def setup_s3() -> None:
    _ensure_bucket(BUCKET)
    _ensure_bucket(WEB_BUCKET)


def setup_user_table() -> None:
    try:
        dynamodb.describe_table(TableName=USERS_TABLE_NAME)
        print(f"✓ User table exists: {USERS_TABLE_NAME}")
        return
    except dynamodb.exceptions.ResourceNotFoundException:
        pass
    dynamodb.create_table(
        TableName=USERS_TABLE_NAME,
        KeySchema=[{"AttributeName": "sub", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "sub", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
        Tags=[
            {"Key": "Project", "Value": PROJECT},
            {"Key": "Purpose", "Value": "CYTS user approval and roles"},
        ],
    )
    dynamodb.get_waiter("table_exists").wait(TableName=USERS_TABLE_NAME)
    print(f"✓ User table created: {USERS_TABLE_NAME}")


# ─── Step 2: IAM ──────────────────────────────────────────────────────────────


def setup_iam() -> None:
    created = False
    created |= _ensure_role(LAMBDA_ROLE_NAME, "lambda.amazonaws.com")
    created |= _ensure_role(HARNESS_ROLE_NAME, "bedrock-agentcore.amazonaws.com")
    created |= _ensure_role(SFN_ROLE_NAME, "states.amazonaws.com")
    if created:
        time.sleep(10)

    _attach_basic_lambda_policy(LAMBDA_ROLE_NAME)
    _put_role_policy(LAMBDA_ROLE_NAME, "s3-sfn-bedrock-access", [
        {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": _bucket_arn()},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
         "Resource": _bucket_objects_arn()},
        {"Effect": "Allow", "Action": "states:SendTaskSuccess", "Resource": "*"},
        {"Effect": "Allow", "Action": [
            "bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream",
            "bedrock-agentcore:InvokeHarness",
            "bedrock-agentcore:InvokeAgentRuntime",
        ], "Resource": "*"},
    ])

    # Harness 需要读取技能和会话文件，并通过 Gateway 调用 MCP 工具。
    _put_role_policy(HARNESS_ROLE_NAME, "s3-gateway-access", [
        {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": _bucket_arn()},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
         "Resource": _bucket_objects_arn()},
        {"Effect": "Allow", "Action": "bedrock-agentcore:InvokeGateway", "Resource": "*"},
        # Harness 自动创建的 Memory 名称以项目 Harness 名称开头。
        {"Effect": "Allow", "Action": [
            "bedrock-agentcore:ListEvents",
            "bedrock-agentcore:CreateEvent",
            "bedrock-agentcore:RetrieveMemoryRecords",
        ],
         "Resource": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:memory/{PROJECT}*"},
        *_litellm_api_key_permissions(),
        *_bedrock_model_permissions(),
    ])

    _put_role_policy(HARNESS_ROLE_NAME, "agentcore-runtime-observability", [
        {"Effect": "Allow", "Action": [
            "logs:DescribeLogStreams", "logs:CreateLogGroup",
            "logs:PutResourcePolicy", "logs:DescribeLogGroups",
            "logs:CreateLogStream", "logs:PutLogEvents",
            "xray:PutTraceSegments", "xray:PutTelemetryRecords",
            "xray:GetSamplingRules", "xray:GetSamplingTargets",
        ], "Resource": "*"},
        {"Effect": "Allow", "Action": "cloudwatch:PutMetricData",
         "Resource": "*",
         "Condition": {"StringEquals": {
             "cloudwatch:namespace": "bedrock-agentcore"
         }}},
    ])

    # 具体 Harness ARN 在下一步创建后才知道，先用 *，避免角色无法启动工作流。
    _put_role_policy(SFN_ROLE_NAME, "cyts-workflow-access", [
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
         "Resource": _bucket_objects_arn()},
        {"Effect": "Allow", "Action": "lambda:InvokeFunction",
         "Resource": [_lambda_arn(MCP_FUNCTION_NAME), _lambda_arn(SOLVER_FUNCTION_NAME)]},
        {"Effect": "Allow", "Action": [
            "bedrock-agentcore:InvokeHarness",
            "bedrock-agentcore:InvokeAgentRuntime",
        ], "Resource": "*"},
        {"Effect": "Allow", "Action": [
            "logs:CreateLogDelivery", "logs:CreateLogStream",
            "logs:GetLogDelivery", "logs:UpdateLogDelivery",
            "logs:DeleteLogDelivery", "logs:ListLogDeliveries",
            "logs:PutLogEvents", "logs:PutResourcePolicy",
            "logs:DescribeResourcePolicies", "logs:DescribeLogGroups"
        ], "Resource": "*"},
    ])
    print(f"✓ IAM roles ready: {LAMBDA_ROLE_NAME}, {HARNESS_ROLE_NAME}, {SFN_ROLE_NAME}")


# ─── Step 3: AgentCore Harnesses ──────────────────────────────────────────────


def _wait_for_harness_ready(name: str, harness_id: str) -> None:
    deadline = time.monotonic() + HARNESS_READY_TIMEOUT_SEC
    last_status = None
    while True:
        last_status = ctl.get_harness(harnessId=harness_id)["harness"]["status"]
        if last_status == "READY":
            return
        if last_status == "FAILED" or last_status.endswith("_FAILED"):
            raise RuntimeError(f"Harness {name} 更新失败，当前状态: {last_status}")
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Harness {name} 未回到 READY，等待超时 "
                f"({HARNESS_READY_TIMEOUT_SEC}s)，当前状态: {last_status}"
            )
        time.sleep(min(5, max(0, deadline - time.monotonic())))


def _wait_for_gateway_ready(gateway_id: str) -> None:
    deadline = time.monotonic() + RESOURCE_READY_TIMEOUT_SEC
    last_status = None
    while True:
        last_status = ctl.get_gateway(gatewayIdentifier=gateway_id)["status"]
        if last_status == "READY":
            return
        if last_status == "FAILED" or last_status.endswith("_FAILED"):
            raise RuntimeError(f"Gateway {gateway_id} 未就绪，当前状态: {last_status}")
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Gateway {gateway_id} 未达到 READY，等待超时 "
                f"({RESOURCE_READY_TIMEOUT_SEC}s)，当前状态: {last_status}"
            )
        time.sleep(min(5, max(0, deadline - time.monotonic())))


def _wait_for_gateway_target_ready(gateway_id: str, target_id: str) -> None:
    deadline = time.monotonic() + RESOURCE_READY_TIMEOUT_SEC
    last_status = None
    failed_statuses = {"FAILED", "UPDATE_UNSUCCESSFUL", "SYNCHRONIZE_UNSUCCESSFUL"}
    while True:
        last_status = ctl.get_gateway_target(
            gatewayIdentifier=gateway_id, targetId=target_id
        )["status"]
        if last_status == "READY":
            return
        if last_status in failed_statuses:
            raise RuntimeError(
                f"Gateway Target {target_id} 未就绪，当前状态: {last_status}"
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Gateway Target {target_id} 未达到 READY，等待超时 "
                f"({RESOURCE_READY_TIMEOUT_SEC}s)，当前状态: {last_status}"
            )
        time.sleep(min(5, max(0, deadline - time.monotonic())))


def _wait_for_state_machine_active(state_machine_arn: str) -> None:
    deadline = time.monotonic() + RESOURCE_READY_TIMEOUT_SEC
    last_status = None
    while True:
        last_status = sfn.describe_state_machine(
            stateMachineArn=state_machine_arn
        )["status"]
        if last_status == "ACTIVE":
            return
        if last_status in {"DELETING", "DELETED"}:
            raise RuntimeError(
                f"State machine {state_machine_arn} 不可用，当前状态: {last_status}"
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"State machine {state_machine_arn} 未达到 ACTIVE，等待超时 "
                f"({RESOURCE_READY_TIMEOUT_SEC}s)，当前状态: {last_status}"
            )
        time.sleep(min(5, max(0, deadline - time.monotonic())))


def setup_harnesses() -> dict[str, str]:
    harness_ids = {}

    _ensure_harness_memory_support()

    print("  Uploading SKILL.md files to S3...")
    for _, skill_dir, _ in HARNESSES:
        skill_src = SKILLS_SRC / skill_dir / "SKILL.md"
        skill_hash = _files_fingerprint([skill_src])
        skill_changed, _ = _fingerprint_changed("skills", skill_dir, skill_hash)
        if skill_changed:
            s3.upload_file(str(skill_src), BUCKET, f"skills/{skill_dir}/SKILL.md")
            _record_fingerprint("skills", skill_dir, skill_hash)
            print(f"  ✓ s3://{BUCKET}/skills/{skill_dir}/SKILL.md")
        else:
            print(f"  ✓ Skill unchanged, skip upload: {skill_dir}")

    for name, _, _ in HARNESSES:
        try:
            response = ctl.create_harness(
                harnessName=name,
                executionRoleArn=HARNESS_ROLE_ARN,
                memory=HARNESS_MEMORY_DISABLED,
            )
            harness_id = response["harness"]["harnessId"]
            print(f"  Creating {name} ({harness_id})...")
        except ctl.exceptions.ConflictException:
            existing = next(
                (item for item in ctl.list_harnesses().get("harnesses", [])
                 if item["harnessName"] == name),
                None,
            )
            if not existing:
                raise RuntimeError(f"Harness 已存在但无法查询: {name}")
            harness_id = existing["harnessId"]
            print(f"  Exists: {name} ({harness_id})")
        harness_ids[name] = harness_id

    print(
        "  Waiting for Harness READY "
        f"(timeout={HARNESS_READY_TIMEOUT_SEC}s)..."
    )
    for name, harness_id in harness_ids.items():
        _wait_for_harness_ready(name, harness_id)

    for name, skill_dir, system_prompt in HARNESSES:
        _wait_for_harness_ready(name, harness_ids[name])
        skill_src = SKILLS_SRC / skill_dir / "SKILL.md"
        model_settings = _harness_settings(name)
        harness_config = {
            "model_provider": model_settings["provider"],
            "model": model_settings["model"],
            "api_base": model_settings["api_base"],
            "api_key_arn": model_settings["api_key_arn"],
            "memory": HARNESS_MEMORY_DISABLED,
            "system_prompt": system_prompt,
            "skill_hash": _files_fingerprint([skill_src]),
        }
        harness_changed, harness_hash = _fingerprint_changed(
            "harnesses", name, harness_config
        )
        if not harness_changed:
            print(f"✓ Harness unchanged, skip update: {name}")
            setup_runtime_application_logs(name)
            continue
        ctl.update_harness(
            harnessId=harness_ids[name],
            model=_harness_model_config(name),
            memory=HARNESS_UPDATE_MEMORY_DISABLED,
            systemPrompt=[{"text": system_prompt}],
            skills=[{"path": f"s3://{BUCKET}/skills/{skill_dir}/"}],
        )
        _record_fingerprint("harnesses", name, harness_hash)
        _wait_for_harness_ready(name, harness_ids[name])
        print(f"✓ Harness configured: {name} → skill={skill_dir}")
        setup_runtime_application_logs(name)

    return harness_ids


# ─── Step 4: Lambda Functions ─────────────────────────────────────────────────


def _install_python_dependencies(destination: Path, requirements: list[str], architecture: str) -> None:
    platform = "manylinux2014_aarch64" if architecture == "arm64" else "manylinux2014_x86_64"
    # 优先 PYTHON 环境变量,否则用当前解释器(sys.executable):
    # 不能回退到裸 "python3",未激活 venv 时它会落到无 pip 的系统 Python。
    subprocess.run([
        os.environ.get("PYTHON") or sys.executable, "-m", "pip", "install",
        "--target", str(destination), "--no-cache-dir",
        "--platform", platform,
        "--implementation", "cp",
        "--python-version", "3.11",
        "--only-binary=:all:",
        *requirements,
    ], check=True)


def _zip_lambda(
    src_file: Path,
    zip_path: Path,
    extra_files: list[Path] | None = None,
    requirements: list[str] | None = None,
    architecture: str = "arm64",
) -> None:
    """打包 Lambda 源码、pipeline 文件和可选的第三方依赖。"""
    extra_files = extra_files or []
    requirements = requirements or []
    with tempfile.TemporaryDirectory() as tmp_dir:
        dependency_dir = Path(tmp_dir)
        if requirements:
            _install_python_dependencies(dependency_dir, requirements, architecture)

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path in dependency_dir.rglob("*"):
                if file_path.is_file():
                    zf.write(file_path, file_path.relative_to(dependency_dir))

            zf.write(src_file, src_file.name)
            if extra_files:
                zf.writestr("pipeline/__init__.py", "")
                for file_path in extra_files:
                    if file_path.suffix == ".py":
                        # specs/ 与 domains/ 子包保持目录结构(constraint_schema 依赖
                        # pipeline.specs,resource_schema 依赖 pipeline.domains);
                        # 子包的 __init__.py 含注册逻辑,必须真实写入。
                        if file_path.parent.name in ("specs", "domains"):
                            zf.write(file_path, f"pipeline/{file_path.parent.name}/{file_path.name}")
                        elif file_path.name != "__init__.py":
                            zf.write(file_path, f"pipeline/{file_path.name}")
                    else:
                        zf.write(file_path, file_path.name)


def setup_lambda(_: dict[str, str]) -> str:
    # 约束校验已收拢到 pipeline/specs 注册表,两个 Lambda 都需同步打包该子包;
    # 资源 schema 具体化在 pipeline/domains 领域包(resource_schema 运行期惰性
    # 导入),domains 子包与 domain_pack.py 同样需同步入包。
    spec_files = sorted((ROOT / "pipeline" / "specs").glob("*.py"))
    domain_files = sorted((ROOT / "pipeline" / "domains").glob("*.py"))
    pipeline_files = list((ROOT / "pipeline").glob("*.py")) + spec_files + domain_files
    lambdas = [
        {
            "name": MCP_FUNCTION_NAME,
            "src": ROOT / "lambda" / "mcp_tools.py",
            "desc": "MCP tools via AgentCore Gateway",
            "env": {"BUCKET": BUCKET},
            "timeout": 900,
            "memory": 512,
            "architecture": LAMBDA_ARCHITECTURE,
            # mcp_tools 与 Solver 共用 params Schema；仅打包该校验侧(注册表随之入包)。
            "extra": mcp_lambda_extra_files(),
            "requirements": ["numpy==1.26.4", "pandas==2.2.3", "openpyxl==3.1.5"],
        },
        {
            "name": SOLVER_FUNCTION_NAME,
            "src": ROOT / "lambda" / "solver_handler.py",
            "desc": "Run CP-SAT solver and write results to S3",
            "env": {"BUCKET": BUCKET, "SOLVER_TIME_LIMIT_SEC": "300"},
            "timeout": 900,
            "memory": 10240,
            "architecture": LAMBDA_ARCHITECTURE,
            "layers": [SOLVER_LAYER_ARN],
            "extra": pipeline_files,
        },
    ]

    for function in lambdas:
        fingerprint_files = [function["src"]] + function.get("extra", [])
        lambda_config = {
            "files_hash": _files_fingerprint(fingerprint_files),
            "requirements": function.get("requirements", []),
            "env": function["env"],
            "layers": function.get("layers", []),
            "architecture": function["architecture"],
            "timeout": function["timeout"],
            "memory": function["memory"],
        }
        lambda_changed, lambda_hash = _fingerprint_changed(
            "lambdas", function["name"], lambda_config
        )
        if not FORCE_LAMBDA_UPDATE and not lambda_changed:
            try:
                lam.get_function(FunctionName=function["name"])
                print(f"✓ Lambda unchanged, skip update: {function['name']}")
                continue
            except lam.exceptions.ResourceNotFoundException:
                pass

        zip_path = ROOT / "deploy" / f"{function['name']}.zip"
        _zip_lambda(
            function["src"],
            zip_path,
            function.get("extra"),
            function.get("requirements"),
            function["architecture"],
        )
        kwargs = {
            "FunctionName": function["name"],
            "Runtime": "python3.11",
            "Role": LAMBDA_ROLE_ARN,
            "Handler": f"{function['src'].stem}.handler",
            "Timeout": function["timeout"],
            "MemorySize": function["memory"],
            "Architectures": [function["architecture"]],
            "Environment": {"Variables": function["env"]},
            "Layers": function.get("layers", []),
        }
        try:
            lam.create_function(
                **kwargs,
                Code={"ZipFile": zip_path.read_bytes()},
                Description=function["desc"],
            )
            print(f"✓ Lambda created: {function['name']}")
            lam.get_waiter("function_active").wait(
                FunctionName=function["name"],
                WaiterConfig={"Delay": 2, "MaxAttempts": 150},
            )
        except lam.exceptions.ResourceConflictException:
            lam.update_function_code(
                FunctionName=function["name"],
                ZipFile=zip_path.read_bytes(),
            )
            lam.get_waiter("function_updated").wait(
                FunctionName=function["name"],
                WaiterConfig={"Delay": 2, "MaxAttempts": 150},
            )
            lam.update_function_configuration(**{
                key: value for key, value in kwargs.items()
                if key != "Architectures"
            })
            lam.get_waiter("function_updated").wait(
                FunctionName=function["name"],
                WaiterConfig={"Delay": 2, "MaxAttempts": 150},
            )
            print(f"✓ Lambda updated: {function['name']}")
        _record_fingerprint("lambdas", function["name"], lambda_hash)
        time.sleep(3)

    return _lambda_arn(MCP_FUNCTION_NAME)


# ─── Step 5: AgentCore Gateway ────────────────────────────────────────────────


def setup_gateway(mcp_lambda_arn: str, harness_ids: dict[str, str]) -> str:
    created = _ensure_role(GATEWAY_ROLE_NAME, "bedrock-agentcore.amazonaws.com")
    _put_role_policy(GATEWAY_ROLE_NAME, "invoke-mcp-lambda", [
        {"Effect": "Allow", "Action": "lambda:InvokeFunction", "Resource": mcp_lambda_arn},
    ])
    if created:
        time.sleep(10)

    gateway_response = ctl.list_gateways()
    gateway_items = gateway_response.get("items") or gateway_response.get("gateways", [])
    existing = next(
        (item for item in gateway_items if item["name"] == GATEWAY_NAME),
        None,
    )
    created = False
    if existing:
        gateway_id = existing["gatewayId"]
        gateway_arn = ctl.get_gateway(gatewayIdentifier=gateway_id)["gatewayArn"]
        print(f"✓ Gateway exists: {gateway_id}")
    else:
        try:
            response = ctl.create_gateway(
                name=GATEWAY_NAME,
                roleArn=GATEWAY_ROLE_ARN,
                protocolType="MCP",
                authorizerType="AWS_IAM",
                description="MCP gateway for CYTS extraction tools",
            )
            gateway_id = response["gatewayId"]
            gateway_arn = response["gatewayArn"]
            created = True
            print(f"✓ Gateway created: {gateway_id}")
        except ctl.exceptions.ConflictException:
            # 处理并发部署或列表延迟：创建冲突时重新查询并复用已有 Gateway。
            gateway_response = ctl.list_gateways()
            gateway_items = gateway_response.get("items") or gateway_response.get("gateways", [])
            existing = next(
                (item for item in gateway_items if item["name"] == GATEWAY_NAME),
                None,
            )
            if not existing:
                raise
            gateway_id = existing["gatewayId"]
            gateway_arn = ctl.get_gateway(gatewayIdentifier=gateway_id)["gatewayArn"]
            print(f"✓ Gateway exists after conflict: {gateway_id}")

    _wait_for_gateway_ready(gateway_id)

    target_schema = {
        "inlinePayload": [
            {
                "name": "extract_all_resources",
                "description": "Use pandas to extract all resource data from the uploaded workbooks.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "extract_all": {"type": "boolean"},
                    },
                    "required": ["session_id"],
                },
            },
            {
                "name": "read_excel_preview",
                "description": "Read a preview of an xlsx sheet from S3.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "file": {"type": "string"},
                        "sheet": {"type": "string"},
                        "max_rows": {"type": "integer"},
                        "compact": {"type": "boolean"},
                    },
                    "required": ["session_id", "file", "sheet"],
                },
            },
            {
                "name": "read_extraction",
                "description": "Read a previously written constraint extraction result from S3.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "kind": {"type": "string"},
                    },
                    "required": ["session_id", "kind"],
                },
            },
            {
                "name": "write_extraction",
                "description": "Write a validated extraction result JSON to S3.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "kind": {"type": "string"},
                        "data": {"type": "string"},
                    },
                    "required": ["session_id", "kind", "data"],
                },
            },
        ]
    }
    target_configuration = {"mcp": {"lambda": {
        "lambdaArn": mcp_lambda_arn,
        "toolSchema": target_schema,
    }}}
    target_response = ctl.list_gateway_targets(gatewayIdentifier=gateway_id)
    targets = target_response.get("items") or target_response.get("targets", [])
    existing_target = next(
        (item for item in targets if item["name"] == GATEWAY_TARGET_NAME),
        None,
    )
    gateway_config = {
        "gateway_arn": gateway_arn,
        "lambda_arn": mcp_lambda_arn,
        "target_schema": target_schema,
        "harnesses": {
            name: {
                **_harness_settings(name),
                "system_prompt": system_prompt,
                "skill_hash": _files_fingerprint([
                    SKILLS_SRC / skill_dir / "SKILL.md"
                ]),
            }
            for name, skill_dir, system_prompt in HARNESSES
        },
    }
    gateway_changed, gateway_hash = _fingerprint_changed(
        "gateway", GATEWAY_NAME, gateway_config
    )
    if existing_target:
        target_id = existing_target["targetId"]
        if gateway_changed:
            ctl.update_gateway_target(
                gatewayIdentifier=gateway_id,
                targetId=target_id,
                name=GATEWAY_TARGET_NAME,
                description="MCP tools backed by the CYTS Lambda",
                credentialProviderConfigurations=[
                    {"credentialProviderType": "GATEWAY_IAM_ROLE"},
                ],
                targetConfiguration=target_configuration,
            )
            print(f"✓ Gateway target updated: {GATEWAY_TARGET_NAME}")
        else:
            print(f"✓ Gateway target unchanged, skip update: {GATEWAY_TARGET_NAME}")
    else:
        target_response = ctl.create_gateway_target(
            gatewayIdentifier=gateway_id,
            name=GATEWAY_TARGET_NAME,
            description="MCP tools backed by the CYTS Lambda",
            credentialProviderConfigurations=[
                {"credentialProviderType": "GATEWAY_IAM_ROLE"},
            ],
            targetConfiguration=target_configuration,
        )
        target_id = target_response["targetId"]
        print(f"✓ Gateway target created: {GATEWAY_TARGET_NAME}")
    _record_fingerprint("gateway", GATEWAY_NAME, gateway_hash)
    _wait_for_gateway_target_ready(gateway_id, target_id)

    # Gateway target 与 Harness 的工具绑定是两个独立资源；即使 target 未变化，
    # Harness 也可能因历史部署、重建或状态漂移而缺少 Gateway 工具，因此每次部署都校准绑定。
    for name, skill_dir, system_prompt in HARNESSES:
        _wait_for_harness_ready(name, harness_ids[name])
        ctl.update_harness(
            harnessId=harness_ids[name],
            model=_harness_model_config(name),
            systemPrompt=[{"text": system_prompt}],
            skills=[{"path": f"s3://{BUCKET}/skills/{skill_dir}/"}],
            tools=[{
                "type": "agentcore_gateway",
                "name": "pipeline",
                "config": {"agentCoreGateway": {
                    "gatewayArn": gateway_arn,
                    "outboundAuth": {"awsIam": {}},
                }},
            }],
        )
        _wait_for_harness_ready(name, harness_ids[name])
        print(f"✓ Harness {name}: Gateway tool attached")

    # Gateway ARN 已知后，将 Harness 权限收窄到当前 Gateway。
    _put_role_policy(HARNESS_ROLE_NAME, "s3-gateway-access", [
        {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": _bucket_arn()},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
         "Resource": _bucket_objects_arn()},
        {"Effect": "Allow", "Action": "bedrock-agentcore:InvokeGateway", "Resource": gateway_arn},
        # Harness 自动创建的 Memory 名称以项目 Harness 名称开头。
        {"Effect": "Allow", "Action": [
            "bedrock-agentcore:ListEvents",
            "bedrock-agentcore:CreateEvent",
            "bedrock-agentcore:RetrieveMemoryRecords",
        ],
         "Resource": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:memory/{PROJECT}*"},
        *_litellm_api_key_permissions(),
        *_bedrock_model_permissions(),
    ])
    return gateway_arn


# ─── Step 6: Step Functions 状态机 ────────────────────────────────────────────


def _render_state_machine(harness_ids: dict[str, str], mcp_lambda_arn: str,
                          solver_lambda_arn: str) -> str:
    """渲染状态机，同时兼容占位符模板和旧版硬编码模板。"""
    template_path = ROOT / "stepfunctions" / "state-machine.json"
    raw = template_path.read_text(encoding="utf-8")

    replacements = {
        "ACCOUNT": ACCOUNT,
        "REGION": REGION,
        "BUCKET": BUCKET,
        "MCP_LAMBDA_ARN": mcp_lambda_arn,
        "SOLVER_LAMBDA_ARN": solver_lambda_arn,
    }
    for name, skill_dir, _ in HARNESSES:
        replacements[f"HARNESS_{name.upper()}"] = _harness_arn(harness_ids[name])
    for key, value in replacements.items():
        raw = raw.replace(f"__{key}__", value)

    try:
        definition = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"状态机 JSON 无效: {exc}") from exc

    states = definition.get("States", {})
    required_states = {"ExtractResources", "ExtractConstraints", "ValidateConstraints", "Solve"}
    missing = required_states - states.keys()
    if missing:
        raise ValueError(f"状态机缺少必要状态: {sorted(missing)}")

    # 直接设置关键资源引用，覆盖旧模板中写死的账号、区域、Bucket 和 ARN。
    states["ExtractResources"]["Arguments"]["FunctionName"] = mcp_lambda_arn
    extract_arguments = states["ExtractConstraints"]["Arguments"]
    extract_arguments["FunctionName"] = mcp_lambda_arn
    extract_payload = extract_arguments.get("Payload", {})
    extract_payload["harness_arn"] = _harness_arn(
        harness_ids[f"{PROJECT}ExtractConstraints"]
    )
    # The workflow prompt must use the same canonical contract as the Harness
    # system prompt.  Append the runtime session id without duplicating the
    # contract in stepfunctions/state-machine.json.
    extract_payload["prompt"] = (
        "{% "
        + json.dumps(
            _EXTRACT_SYSTEM_PROMPT + "\n本次任务的 session_id 是 ",
            ensure_ascii=False,
        )
        + " & $sessionId %}"
    )
    extract_arguments["Payload"] = extract_payload
    validate_arguments = states.get("ValidateConstraints", {}).get("Arguments", {})
    validate_payload = validate_arguments.get("Payload", {})
    validate_payload["harness_arn"] = _harness_arn(
        harness_ids[f"{PROJECT}ValidateConstraints"]
    )
    validate_payload["prompt"] = (
        "{% "
        + json.dumps(
            _VALIDATOR_SYSTEM_PROMPT + "\n本次任务的 session_id 是 ",
            ensure_ascii=False,
        )
        + " & $sessionId %}"
    )
    validate_arguments["Payload"] = validate_payload
    if "ValidateConstraints" in states:
        states["ValidateConstraints"]["Arguments"] = validate_arguments
    states["Solve"]["Arguments"]["FunctionName"] = solver_lambda_arn

    # 所有 AWS SDK S3 Task 的 Bucket 字段统一使用当前 Bucket。
    for state in states.values():
        arguments = state.get("Arguments") if isinstance(state, dict) else None
        if isinstance(arguments, dict) and "Bucket" in arguments:
            arguments["Bucket"] = BUCKET

    return json.dumps(definition, ensure_ascii=False, separators=(",", ":"))


def setup_state_machine(harness_ids: dict[str, str], mcp_lambda_arn: str,
                        solver_lambda_arn: str) -> str:
    try:
        logs.create_log_group(logGroupName=SFN_LOG_GROUP_NAME)
    except logs.exceptions.ResourceAlreadyExistsException:
        pass
    logs.put_retention_policy(logGroupName=SFN_LOG_GROUP_NAME, retentionInDays=30)
    definition = _render_state_machine(harness_ids, mcp_lambda_arn, solver_lambda_arn)
    logging_configuration = {
        "level": "ALL",
        "includeExecutionData": False,
        "destinations": [{"cloudWatchLogsLogGroup": {
            "logGroupArn": f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{SFN_LOG_GROUP_NAME}:*"
        }}],
    }
    state_machine_config = {
        "definition": definition,
        "role_arn": SFN_ROLE_ARN,
        "logging": logging_configuration,
    }
    state_machine_changed, state_machine_hash = _fingerprint_changed(
        "state_machine", STATE_MACHINE_NAME, state_machine_config
    )
    try:
        response = sfn.create_state_machine(
            name=STATE_MACHINE_NAME,
            roleArn=SFN_ROLE_ARN,
            definition=definition,
            loggingConfiguration=logging_configuration,
        )
        arn = response["stateMachineArn"]
        print(f"✓ State machine created: {arn}")
    except sfn.exceptions.StateMachineAlreadyExists:
        existing = next(
            item for item in sfn.list_state_machines().get("stateMachines", [])
            if item["name"] == STATE_MACHINE_NAME
        )
        arn = existing["stateMachineArn"]
        if not state_machine_changed:
            print(f"✓ State machine unchanged, skip update: {arn}")
            return arn
        sfn.update_state_machine(
            stateMachineArn=arn,
            definition=definition,
            loggingConfiguration=logging_configuration,
        )
        print(f"✓ State machine updated: {arn}")
    _record_fingerprint("state_machine", STATE_MACHINE_NAME, state_machine_hash)
    _wait_for_state_machine_active(arn)
    print(f"✓ State machine ready: {arn}")
    return arn


# ─── Step 7: Web Lambda ────────────────────────────────────────────────────────


def _setup_web_role(sm_arn: str) -> str:
    created = _ensure_role(WEB_ROLE_NAME, "lambda.amazonaws.com")
    _attach_basic_lambda_policy(WEB_ROLE_NAME)
    _put_role_policy(WEB_ROLE_NAME, "web-s3-sfn", [
        {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": _bucket_arn()},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
         "Resource": _bucket_objects_arn()},
        {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Scan", "dynamodb:DescribeTable"],
         "Resource": _users_table_arn()},
        {"Effect": "Allow", "Action": "states:StartExecution", "Resource": sm_arn},
        {"Effect": "Allow", "Action": ["states:DescribeExecution", "states:SendTaskSuccess", "states:StopExecution"],
         "Resource": "*"},
        # 管理员在用户管理页新增用户(AdminCreateUser),限定到已部署的用户池 ARN
        {"Effect": "Allow", "Action": "cognito-idp:AdminCreateUser",
         "Resource": f"arn:aws:cognito-idp:{REGION}:{ACCOUNT}:userpool/"
                     f"{DEPLOYED_CONFIG.get('cognito_user_pool_id') or '*'}"},
    ])
    if created:
        time.sleep(10)
    return WEB_ROLE_ARN


def _web_packaged_files() -> list[Path]:
    """Web Lambda 需要打包的仓库文件清单(app/rule_platform/pipeline 全量)。

    app.py 顶层导入 rule_platform,rule_platform 依赖 pipeline 的
    rule_store/rule_templates/domains/specs 等模块,必须全量入包,
    否则 Lambda 启动即 ModuleNotFoundError。
    """
    pipeline_files = (
        list((ROOT / "pipeline").glob("*.py"))
        + sorted((ROOT / "pipeline" / "specs").glob("*.py"))
        + sorted((ROOT / "pipeline" / "domains").glob("*.py"))
    )
    return [ROOT / "web" / "app.py", ROOT / "web" / "rule_platform.py", *pipeline_files]


def _build_web_zip(zip_path: Path) -> None:
    web_dir = ROOT / "web"
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        _install_python_dependencies(
            tmp,
            ["flask==3.0.3", "gunicorn==22.0.0", "PyJWT==2.10.1", "cryptography==43.0.3"],
            LAMBDA_ARCHITECTURE,
        )
        shutil.copy(web_dir / "app.py", tmp / "app.py")
        shutil.copy(web_dir / "rule_platform.py", tmp / "rule_platform.py")
        shutil.copy(web_dir / "run.sh", tmp / "run.sh")
        os.chmod(tmp / "run.sh", 0o755)
        shutil.copytree(web_dir / "templates", tmp / "templates")
        (tmp / "pipeline").mkdir()
        for file_path in _web_packaged_files():
            if file_path.parent.name == "web":
                continue  # web 顶层文件已单独复制
            if file_path.parent.name in ("specs", "domains"):
                (tmp / "pipeline" / file_path.parent.name).mkdir(exist_ok=True)
                shutil.copy(file_path, tmp / "pipeline" / file_path.parent.name / file_path.name)
            else:
                shutil.copy(file_path, tmp / "pipeline" / file_path.name)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path in tmp.rglob("*"):
                if file_path.is_file():
                    zf.write(file_path, file_path.relative_to(tmp))


def _resolve_web_solver_layer() -> str:
    """web what-if 试算在函数内现场跑求解器，必须挂求解依赖层。

    主流程 ensure_solver_layer() 已先行解析；单独部署 web 时回退到
    config.json 记录或已发布的兼容层。
    """
    layer_arn = SOLVER_LAYER_ARN or _load_saved_solver_layer() or _find_compatible_solver_layer()
    if not layer_arn:
        raise RuntimeError(
            "缺少求解器依赖层：cyts-web 的 what-if 试算需要该层提供 ortools，"
            "请先执行 ensure_solver_layer 或设置 CYTS_SOLVER_LAYER_ARN。"
        )
    _validate_layer_region(layer_arn, "cyts-web solver layer")
    return layer_arn


def setup_web(sm_arn: str, cognito_info: dict[str, str] | None = None) -> str:
    cognito_info = cognito_info or {}
    role_arn = _setup_web_role(sm_arn)
    web_solver_layer = _resolve_web_solver_layer()
    web_dir = ROOT / "web"
    web_files_hash = _files_fingerprint([
        web_dir / "run.sh",
        web_dir / "templates",
        *_web_packaged_files(),
    ])
    env = {
        "BUCKET": BUCKET,
        "STATE_MACHINE_ARN": sm_arn,
        "REGION": REGION,
        "USERS_TABLE": USERS_TABLE_NAME,
        "COGNITO_REGION": REGION,
        "COGNITO_USER_POOL_ID": cognito_info.get("user_pool_id", ""),
        "COGNITO_CLIENT_ID": cognito_info.get("client_id", ""),
        "COGNITO_DOMAIN": cognito_info.get("domain", ""),
        # CloudFront 域名在 setup_web 之后才知道:首次部署取上次写入的
        # config.json,首次部署留空时页面登录跳转回退请求 Host。
        "WEB_ORIGIN": DEPLOYED_CONFIG.get("cloudfront_url", ""),
        "DEFAULT_ADMIN_EMAIL": DEFAULT_ADMIN_EMAIL,
        "AWS_LAMBDA_EXEC_WRAPPER": "/opt/bootstrap",
        "AWS_LWA_PORT": "8000",
        "PORT": "8000",
    }
    web_config = {
        "files_hash": web_files_hash,
        "env": env,
        "role_arn": role_arn,
        "adapter_layer": WEB_ADAPTER_LAYER,
        "solver_layer": web_solver_layer,
        "auth": WEB_URL_AUTH,
    }
    web_changed, web_hash = _fingerprint_changed(
        "lambdas", WEB_FUNCTION_NAME, web_config
    )
    try:
        lam.get_function(FunctionName=WEB_FUNCTION_NAME)
        web_exists = True
    except lam.exceptions.ResourceNotFoundException:
        web_exists = False

    if FORCE_LAMBDA_UPDATE or web_changed or not web_exists:
        zip_path = ROOT / "deploy" / f"{WEB_FUNCTION_NAME}.zip"
        print("  打包 Web 依赖（固定版本 flask + gunicorn）...")
        _build_web_zip(zip_path)
        kwargs = {
            "FunctionName": WEB_FUNCTION_NAME,
            "Runtime": "python3.11",
            "Role": role_arn,
            "Handler": "run.sh",
            "Timeout": 60,
            # 1024MB:vCPU 翻倍,冷启动约减半(实测 512MB 冷启动 ~1.5s)
            "MemorySize": 1024,
            "Architectures": [LAMBDA_ARCHITECTURE],
            # what-if 试算在 web 函数内现场跑求解器：除 Web Adapter 层外
            # 必须同时挂求解依赖层（ortools/numpy/pandas）。
            "Layers": [WEB_ADAPTER_LAYER, web_solver_layer],
            "Environment": {"Variables": env},
        }
        try:
            lam.create_function(
                **kwargs,
                Code={"ZipFile": zip_path.read_bytes()},
                Description="CYTS Web interface via Lambda Web Adapter",
            )
            print(f"✓ Lambda created: {WEB_FUNCTION_NAME}")
            lam.get_waiter("function_active").wait(
                FunctionName=WEB_FUNCTION_NAME,
                WaiterConfig={"Delay": 2, "MaxAttempts": 150},
            )
        except lam.exceptions.ResourceConflictException:
            lam.update_function_code(
                FunctionName=WEB_FUNCTION_NAME,
                ZipFile=zip_path.read_bytes(),
            )
            lam.get_waiter("function_updated").wait(
                FunctionName=WEB_FUNCTION_NAME,
                WaiterConfig={"Delay": 2, "MaxAttempts": 150},
            )
            lam.update_function_configuration(**{
                key: value for key, value in kwargs.items()
                if key != "Architectures"
            })
            lam.get_waiter("function_updated").wait(
                FunctionName=WEB_FUNCTION_NAME,
                WaiterConfig={"Delay": 2, "MaxAttempts": 150},
            )
            print(f"✓ Lambda updated: {WEB_FUNCTION_NAME}")
        _record_fingerprint("lambdas", WEB_FUNCTION_NAME, web_hash)
        time.sleep(5)
    else:
        print(f"✓ Lambda unchanged, skip update: {WEB_FUNCTION_NAME}")

    if not (web_exists and not web_changed and not FORCE_LAMBDA_UPDATE):
        try:
            url_response = lam.create_function_url_config(
                FunctionName=WEB_FUNCTION_NAME,
                AuthType=WEB_URL_AUTH,
            )
        except lam.exceptions.ResourceConflictException:
            current_url_config = lam.get_function_url_config(
                FunctionName=WEB_FUNCTION_NAME
            )
            if current_url_config.get("AuthType") == WEB_URL_AUTH:
                url_response = current_url_config
            else:
                url_response = lam.update_function_url_config(
                    FunctionName=WEB_FUNCTION_NAME,
                    AuthType=WEB_URL_AUTH,
                )
    else:
        url_response = lam.get_function_url_config(FunctionName=WEB_FUNCTION_NAME)

    if WEB_URL_AUTH == "NONE":
        try:
            lam.add_permission(
                FunctionName=WEB_FUNCTION_NAME,
                StatementId="FunctionURLAllowPublicAccess",
                Action="lambda:InvokeFunctionUrl",
                Principal="*",
                FunctionUrlAuthType="NONE",
            )
        except lam.exceptions.ResourceConflictException:
            pass
    else:
        # 从公开切换回 AWS_IAM 时删除旧的公开权限。
        try:
            lam.remove_permission(
                FunctionName=WEB_FUNCTION_NAME,
                StatementId="FunctionURLAllowPublicAccess",
            )
        except ClientError:
            pass

    url = url_response["FunctionUrl"]
    print(f"✓ Web URL: {url} (auth: {WEB_URL_AUTH})")
    return url


# ─── Step 8: Cognito + API Gateway + CloudFront ───────────────────────────────


def setup_cognito() -> dict[str, str]:
    pools = cognito.list_user_pools(MaxResults=60).get("UserPools", [])
    pool = next((p for p in pools if p["Name"] == COGNITO_POOL_NAME), None)
    if pool:
        user_pool_id = pool["Id"]
    else:
        response = cognito.create_user_pool(
            PoolName=COGNITO_POOL_NAME,
            AutoVerifiedAttributes=["email"],
            UsernameAttributes=["email"],
            Policies={"PasswordPolicy": {
                "MinimumLength": 8,
                "RequireUppercase": True,
                "RequireLowercase": True,
                "RequireNumbers": True,
                "RequireSymbols": False,
                "TemporaryPasswordValidityDays": 7,
            }},
        )
        user_pool_id = response["UserPool"]["Id"]
        print(f"✓ Cognito User Pool created: {user_pool_id}")

    clients = cognito.list_user_pool_clients(
        UserPoolId=user_pool_id, MaxResults=60
    ).get("UserPoolClients", [])
    client = next((c for c in clients if c["ClientName"] == PROJECT), None)
    client_kwargs = {
        "UserPoolId": user_pool_id,
        "ClientName": PROJECT,
        "GenerateSecret": False,
        "ExplicitAuthFlows": ["ALLOW_USER_PASSWORD_AUTH", "ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
        "AllowedOAuthFlowsUserPoolClient": True,
        "AllowedOAuthFlows": ["code"],
        "AllowedOAuthScopes": ["openid", "email", "profile"],
        "SupportedIdentityProviders": ["COGNITO"],
        "CallbackURLs": ["http://localhost:8800/"],
        "LogoutURLs": ["http://localhost:8800/"],
    }
    if client:
        client_id = client["ClientId"]
        cognito.update_user_pool_client(
            UserPoolId=user_pool_id,
            ClientId=client_id,
            **{
                key: value for key, value in client_kwargs.items()
                if key not in {"UserPoolId", "GenerateSecret"}
            },
        )
    else:
        client_id = cognito.create_user_pool_client(**client_kwargs)["UserPoolClient"]["ClientId"]

    try:
        domain_description = cognito.describe_user_pool_domain(
            Domain=COGNITO_DOMAIN_PREFIX
        ).get("DomainDescription", {})
    except cognito.exceptions.ResourceNotFoundException:
        domain_description = {}

    # 不存在的 domain 可能以空 DomainDescription 成功返回，而不是抛出异常。
    if not domain_description:
        try:
            cognito.create_user_pool_domain(
                UserPoolId=user_pool_id,
                Domain=COGNITO_DOMAIN_PREFIX,
            )
            print(f"✓ Cognito domain created: {COGNITO_DOMAIN_PREFIX}")
        except cognito.exceptions.InvalidParameterException as create_error:
            # 创建竞争或域名已存在时，按官方 API 重新查询并校验归属。
            try:
                domain_description = cognito.describe_user_pool_domain(
                    Domain=COGNITO_DOMAIN_PREFIX
                ).get("DomainDescription", {})
            except cognito.exceptions.ResourceNotFoundException:
                raise create_error
            if not domain_description:
                raise create_error
            if domain_description.get("UserPoolId") != user_pool_id:
                raise RuntimeError(
                    f"Cognito domain 已被其他 User Pool 占用: "
                    f"{COGNITO_DOMAIN_PREFIX}"
                )
            print(f"✓ Cognito domain exists: {COGNITO_DOMAIN_PREFIX}")
    else:
        if domain_description.get("UserPoolId") != user_pool_id:
            raise RuntimeError(
                f"Cognito domain 已被其他 User Pool 占用: {COGNITO_DOMAIN_PREFIX}"
            )
        print(f"✓ Cognito domain exists: {COGNITO_DOMAIN_PREFIX}")

    for _ in range(30):
        domain_status = cognito.describe_user_pool_domain(
            Domain=COGNITO_DOMAIN_PREFIX
        ).get("DomainDescription", {}).get("Status")
        if domain_status == "ACTIVE":
            break
        time.sleep(5)
    if domain_status != "ACTIVE":
        raise RuntimeError(f"Cognito domain 未达到 ACTIVE，当前状态: {domain_status}")

    # Managed Login v2 品牌定制(中文登录页配套):升级域版本;
    # 品牌样式(settings+logo)按部署指纹幂等创建/更新。
    ensure_managed_login_version(
        cognito, user_pool_id=user_pool_id, domain_prefix=COGNITO_DOMAIN_PREFIX
    )
    branding_changed, branding_fp = _fingerprint_changed(
        "cognito-branding", "managed-login", branding_fingerprint()
    )
    if branding_changed:
        ensure_branding(cognito, user_pool_id=user_pool_id, client_id=client_id)
        _record_fingerprint("cognito-branding", "managed-login", branding_fp)
    else:
        print("✓ Managed Login 品牌样式未变化，跳过")

    domain = f"https://{COGNITO_DOMAIN_PREFIX}.auth.{REGION}.amazoncognito.com"
    print(f"✓ Cognito ready: pool={user_pool_id}, client={client_id}")
    return {"user_pool_id": user_pool_id, "client_id": client_id, "domain": domain}


def _find_api(api_name: str):
    response = apigw.get_apis(MaxResults="100")
    return next((item for item in response.get("Items", [])
                 if item.get("Name") == api_name), None)


def setup_api_gateway(web_lambda_arn: str, cognito_info: dict[str, str]) -> dict[str, str]:
    cors = {
        "AllowOrigins": ["*"],
        "AllowHeaders": ["Authorization", "Content-Type"],
        "AllowMethods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        "MaxAge": 600,
    }
    api = _find_api(API_NAME)
    api_config = {
        "cors": cors,
        "web_lambda_arn": web_lambda_arn,
        "user_pool_id": cognito_info["user_pool_id"],
        "client_id": cognito_info["client_id"],
    }
    api_changed, api_hash = _fingerprint_changed("api_gateway", API_NAME, api_config)
    if api and not api_changed:
        api_id = api["ApiId"]
        endpoint = api.get("ApiEndpoint") or f"https://{api_id}.execute-api.{REGION}.amazonaws.com"
        print(f"✓ API Gateway unchanged, skip update: {endpoint}")
        return {"api_id": api_id, "endpoint": endpoint}

    if api:
        api_id = api["ApiId"]
        apigw.update_api(ApiId=api_id, CorsConfiguration=cors)
    else:
        api = apigw.create_api(
            Name=API_NAME,
            ProtocolType="HTTP",
            CorsConfiguration=cors,
            Description="CYTS JSON API behind Cognito",
        )
        api_id = api["ApiId"]

    issuer = f"https://cognito-idp.{REGION}.amazonaws.com/{cognito_info['user_pool_id']}"
    authorizers = apigw.get_authorizers(ApiId=api_id).get("Items", [])
    authorizer = next((item for item in authorizers if item.get("Name") == PROJECT), None)
    authorizer_kwargs = {
        "ApiId": api_id,
        "AuthorizerType": "JWT",
        "AuthorizerResultTtlInSeconds": 0,
        "IdentitySource": ["$request.header.Authorization"],
        "JwtConfiguration": {
            "Audience": [cognito_info["client_id"]],
            "Issuer": issuer,
        },
    }
    if authorizer:
        authorizer_id = authorizer["AuthorizerId"]
        authorizer_fields = (
            "AuthorizerType",
            "AuthorizerResultTtlInSeconds",
            "IdentitySource",
            "JwtConfiguration",
        )
        if any(authorizer.get(key) != authorizer_kwargs[key] for key in authorizer_fields):
            apigw.update_authorizer(
                ApiId=api_id,
                AuthorizerId=authorizer_id,
                **{
                    key: value
                    for key, value in authorizer_kwargs.items()
                    if key != "ApiId"
                },
            )
        else:
            print(f"✓ API Authorizer exists and is unchanged: {authorizer_id}")
    else:
        authorizer_id = apigw.create_authorizer(
            Name=PROJECT, **authorizer_kwargs
        )["AuthorizerId"]

    integrations = apigw.get_integrations(ApiId=api_id).get("Items", [])
    integration = next((item for item in integrations
                        if item.get("IntegrationUri") == web_lambda_arn), None)
    if integration:
        integration_id = integration["IntegrationId"]
        apigw.update_integration(
            ApiId=api_id,
            IntegrationId=integration_id,
            IntegrationType="AWS_PROXY",
            IntegrationUri=web_lambda_arn,
            IntegrationMethod="POST",
            PayloadFormatVersion="2.0",
        )
    else:
        integration_id = apigw.create_integration(
            ApiId=api_id,
            IntegrationType="AWS_PROXY",
            IntegrationUri=web_lambda_arn,
            IntegrationMethod="POST",
            PayloadFormatVersion="2.0",
        )["IntegrationId"]

    routes = apigw.get_routes(ApiId=api_id).get("Items", [])
    route_target = f"integrations/{integration_id}"
    # JWT 只压 JSON API;浏览器页面不带 Authorization 头,catch-all 在网关放行,
    # 由 Flask before_request 做 Cookie 鉴权与 /login 跳转(等效强度,UX 可登录)。
    route_specs = [
        {
            "RouteKey": "ANY /api/{proxy+}",
            "Target": route_target,
            "AuthorizationType": "JWT",
            "AuthorizerId": authorizer_id,
        },
        {
            "RouteKey": "ANY /{proxy+}",
            "Target": route_target,
            "AuthorizationType": "NONE",
        },
    ]
    for spec in route_specs:
        existing = next((item for item in routes if item.get("RouteKey") == spec["RouteKey"]), None)
        if existing:
            apigw.update_route(ApiId=api_id, RouteId=existing["RouteId"], **spec)
        else:
            apigw.create_route(ApiId=api_id, **spec)

    options_route = next((item for item in routes if item.get("RouteKey") == "OPTIONS /{proxy+}"), None)
    options_kwargs = {
        "ApiId": api_id,
        "RouteKey": "OPTIONS /{proxy+}",
        "Target": route_target,
        "AuthorizationType": "NONE",
    }
    if options_route:
        apigw.update_route(ApiId=api_id, RouteId=options_route["RouteId"], **{
            key: value for key, value in options_kwargs.items() if key != "ApiId"
        })
    else:
        apigw.create_route(**options_kwargs)

    stages = apigw.get_stages(ApiId=api_id).get("Items", [])
    if not any(stage.get("StageName") == "$default" for stage in stages):
        apigw.create_stage(ApiId=api_id, StageName="$default", AutoDeploy=True)

    statement_id = f"AllowApiGateway-{api_id}"
    try:
        lam.add_permission(
            FunctionName=WEB_FUNCTION_NAME,
            StatementId=statement_id,
            Action="lambda:InvokeFunction",
            Principal="apigateway.amazonaws.com",
            SourceArn=f"arn:aws:execute-api:{REGION}:{ACCOUNT}:{api_id}/*/*",
        )
    except lam.exceptions.ResourceConflictException:
        pass

    endpoint = api.get("ApiEndpoint") or f"https://{api_id}.execute-api.{REGION}.amazonaws.com"
    _record_fingerprint("api_gateway", API_NAME, api_hash)
    print(f"✓ API Gateway ready: {endpoint}")
    return {"api_id": api_id, "endpoint": endpoint}


def _cloudfront_oac() -> str:
    controls = cloudfront.list_origin_access_controls().get("OriginAccessControlList", {}).get("Items", [])
    existing = next((item for item in controls if item.get("Name") == PROJECT), None)
    if existing:
        return existing["Id"]
    response = cloudfront.create_origin_access_control(
        OriginAccessControlConfig={
            "Name": PROJECT,
            "Description": "CYTS private S3 static frontend",
            "SigningProtocol": "sigv4",
            "SigningBehavior": "always",
            "OriginAccessControlOriginType": "s3",
        }
    )
    return response["OriginAccessControl"]["Id"]


def _cloudfront_default_behavior() -> dict:
    """默认行为 → API Gateway(Flask 服务端页面)。

    静态 SPA 已退役,默认入口不再指向 S3。动态页面禁用缓存;
    转发查询串、登录 Cookie(cyts_token)与 Flask 会话 Cookie(session,flash 用)
    及 API 所需请求头。
    """
    return {
        "TargetOriginId": "api-gateway",
        "ViewerProtocolPolicy": "redirect-to-https",
        "AllowedMethods": {
            "Quantity": 7,
            "Items": ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"],
            "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]},
        },
        "Compress": True,
        "ForwardedValues": {
            "QueryString": True,
            # QueryString=true 时 schema 必填;空列表即不按具体键拆分缓存
            "QueryStringCacheKeys": {"Quantity": 0, "Items": []},
            "Headers": {"Quantity": 3, "Items": ["Authorization", "Content-Type", "Origin"]},
            "Cookies": {
                "Forward": "whitelist",
                "WhitelistedNames": {"Quantity": 2, "Items": ["cyts_token", "session"]},
            },
        },
        "MinTTL": 0, "DefaultTTL": 0, "MaxTTL": 0,
    }


def _cloudfront_config(
    api_endpoint: str,
    oac_id: str,
    caller_reference: str,
    logging=None,
    web_acl_id: str = "",
) -> dict:
    api_domain = api_endpoint.replace("https://", "").split("/", 1)[0]
    return {
        "CallerReference": caller_reference,
        "Comment": CLOUDFRONT_COMMENT,
        "Logging": logging or {
            "Enabled": False,
            "IncludeCookies": False,
            "Bucket": "",
            "Prefix": "",
        },
        "Enabled": True,
        "IsIPV6Enabled": True,
        "HttpVersion": "http2",
        "Aliases": {"Quantity": 0, "Items": []},
        "Origins": {
            "Quantity": 2,
            "Items": [
                {
                    "Id": "s3-static",
                    "DomainName": f"{WEB_BUCKET}.s3.{REGION}.amazonaws.com",
                    "OriginPath": "",
                    "CustomHeaders": {"Quantity": 0, "Items": []},
                    "S3OriginConfig": {"OriginAccessIdentity": ""},
                    "OriginAccessControlId": oac_id,
                },
                {
                    "Id": "api-gateway",
                    "DomainName": api_domain,
                    "OriginPath": "",
                    "CustomHeaders": {"Quantity": 0, "Items": []},
                    "CustomOriginConfig": {
                        "HTTPPort": 80,
                        "HTTPSPort": 443,
                        "OriginProtocolPolicy": "https-only",
                        "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]},
                    },
                },
            ],
        },
        "DefaultCacheBehavior": _cloudfront_default_behavior(),
        "CacheBehaviors": {
            "Quantity": 1,
            "Items": [{
                "PathPattern": "/api/*",
                "TargetOriginId": "api-gateway",
                "ViewerProtocolPolicy": "https-only",
                "AllowedMethods": {
                    "Quantity": 7,
                    "Items": ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"],
                    "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]},
                },
                "Compress": True,
                "ForwardedValues": {
                    "QueryString": True,
                    "Cookies": {"Forward": "none"},
                    "Headers": {"Quantity": 3, "Items": ["Authorization", "Content-Type", "Origin"]},
                },
                "MinTTL": 0, "DefaultTTL": 0, "MaxTTL": 0,
            }],
        },
        "PriceClass": "PriceClass_100",
        "ViewerCertificate": {"CloudFrontDefaultCertificate": True},
        "Restrictions": {"GeoRestriction": {"RestrictionType": "none", "Quantity": 0}},
        "WebACLId": web_acl_id,
    }


def _cloudfront_update_config(current_config: dict, api_endpoint: str, oac_id: str) -> dict:
    """Preserve the complete AWS config and change only managed origin fields."""
    config = deepcopy(current_config)
    api_domain = api_endpoint.replace("https://", "").split("/", 1)[0]

    for origin in config.get("Origins", {}).get("Items", []):
        origin_id = origin.get("Id")
        if origin_id == "s3-static":
            origin["DomainName"] = f"{WEB_BUCKET}.s3.{REGION}.amazonaws.com"
            origin["OriginAccessControlId"] = oac_id
        elif origin_id == "api-gateway":
            origin["DomainName"] = api_domain

        origin_config = origin.get("S3OriginConfig") or origin.get("CustomOriginConfig")
        if origin_config is not None:
            # AWS documents 30 seconds as the default when this value is absent.
            origin_config.setdefault("OriginReadTimeout", 30)

    # 默认入口收敛到 Flask(API Gateway);/api/* 行为保持原样。
    # 以现有默认行为为底打补丁:update 必须回传 CloudFront 返回的全部字段,
    # 只覆盖目标源/方法/转发/TTL;去掉与 ForwardedValues 互斥的托管策略 ID。
    default_behavior = dict(config.get("DefaultCacheBehavior") or {})
    default_behavior.update(_cloudfront_default_behavior())
    default_behavior.pop("CachePolicyId", None)
    default_behavior.pop("OriginRequestPolicyId", None)
    config["DefaultCacheBehavior"] = default_behavior
    # CloudFront 要求字段存在:置空串即「无默认根对象」。
    config["DefaultRootObject"] = ""

    return config


def _wait_for_cloudfront_deployed(distribution_id: str) -> None:
    cloudfront.get_waiter("distribution_deployed").wait(
        Id=distribution_id,
        WaiterConfig={
            "Delay": 30,
            "MaxAttempts": max(1, CLOUDFRONT_READY_TIMEOUT_SEC // 30),
        },
    )


def setup_cloudfront(api_endpoint: str) -> dict[str, str]:
    oac_id = _cloudfront_oac()
    distributions = cloudfront.list_distributions().get("DistributionList", {}).get("Items", [])
    distribution = next((item for item in distributions
                         if item.get("Comment") == CLOUDFRONT_COMMENT), None)
    cloudfront_needs_wait = False
    if distribution:
        distribution_id = distribution["Id"]
        if distribution.get("Status") != "Deployed":
            _wait_for_cloudfront_deployed(distribution_id)
        current = cloudfront.get_distribution_config(Id=distribution_id)
        config = _cloudfront_update_config(
            current["DistributionConfig"], api_endpoint, oac_id
        )
        if config == current["DistributionConfig"]:
            distribution_arn = distribution["ARN"]
            domain_name = distribution["DomainName"]
            print(f"✓ CloudFront unchanged: https://{domain_name}")
        else:
            cloudfront_needs_wait = True
            response = cloudfront.update_distribution(
                Id=distribution_id,
                IfMatch=current["ETag"],
                DistributionConfig=config,
            )
            distribution_arn = response["Distribution"]["ARN"]
            domain_name = response["Distribution"]["DomainName"]
            print(f"✓ CloudFront updated: https://{domain_name}")
    else:
        cloudfront_needs_wait = True
        config = _cloudfront_config(api_endpoint, oac_id, f"{PROJECT}-{time.time_ns()}")
        response = cloudfront.create_distribution(DistributionConfig=config)
        distribution_id = response["Distribution"]["Id"]
        distribution_arn = response["Distribution"]["ARN"]
        domain_name = response["Distribution"]["DomainName"]
        print(f"✓ CloudFront created: https://{domain_name}")

    if cloudfront_needs_wait:
        _wait_for_cloudfront_deployed(distribution_id)
    policy = {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "AllowCloudFrontReadOnly",
            "Effect": "Allow",
            "Principal": {"Service": "cloudfront.amazonaws.com"},
            "Action": "s3:GetObject",
            "Resource": f"arn:aws:s3:::{WEB_BUCKET}/*",
            "Condition": {"StringEquals": {"AWS:SourceArn": distribution_arn}},
        }],
    }
    s3.put_bucket_policy(Bucket=WEB_BUCKET, Policy=json.dumps(policy))
    return {
        "distribution_id": distribution_id,
        "distribution_arn": distribution_arn,
        "domain": f"https://{domain_name}",
    }


def configure_cognito_redirect(cognito_info: dict[str, str], web_origin: str) -> None:
    # 静态 SPA 已退役:回调与登出地址只保留 Flask 服务端页面的托管 UI 流程。
    cognito.update_user_pool_client(
        UserPoolId=cognito_info["user_pool_id"],
        ClientId=cognito_info["client_id"],
        ClientName=PROJECT,
        ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH", "ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
        AllowedOAuthFlowsUserPoolClient=True,
        AllowedOAuthFlows=["code"],
        AllowedOAuthScopes=["openid", "email", "profile"],
        SupportedIdentityProviders=["COGNITO"],
        CallbackURLs=[f"{web_origin}/auth/callback"],
        LogoutURLs=[f"{web_origin}/login"],
    )


def _sync_web_origin_env(web_origin: str, cognito_info: dict[str, str]) -> None:
    """setup_web 执行时 CloudFront 域名未知;CloudFront 就绪后回填 WEB_ORIGIN。"""
    current = lam.get_function_configuration(FunctionName=WEB_FUNCTION_NAME)
    env = current.get("Environment", {}).get("Variables", {})
    if env.get("WEB_ORIGIN") == web_origin:
        return
    env["WEB_ORIGIN"] = web_origin
    env.setdefault("COGNITO_DOMAIN", cognito_info.get("domain", ""))
    lam.update_function_configuration(
        FunctionName=WEB_FUNCTION_NAME,
        Environment={"Variables": env},
    )
    print(f"✓ Web Lambda WEB_ORIGIN 已回填: {web_origin}")


# 静态 SPA 已退役:不再上传 web/static 到 S3,CloudFront 默认行为直接指向
# API Gateway(Flask 服务端页面)。S3 web bucket 与存量文件保留不动,
# 仅不再被 CloudFront 默认行为引用;「static_frontend」指纹不再更新。


# ─── Main ──────────────────────────────────────────────────────────────────────


def main() -> None:
    # 先检查源码和配置文件；Solver Layer 在 S3 bucket 准备好后自动处理。
    validate_config(check_solver_layer=False)
    if SOLVER_LAYER_ARN:
        # 保持手动 ARN 路径原有的早期区域校验行为。
        _validate_layer_region(SOLVER_LAYER_ARN, "CYTS_SOLVER_LAYER_ARN")
    print("=== CYTS 部署：CloudFront + S3 + Cognito + API Gateway + AgentCore ===\n")

    print("1. S3...")
    setup_s3()

    print("\n1b. Solver Layer...")
    ensure_solver_layer()
    _validate_layer_region(SOLVER_LAYER_ARN, "CYTS_SOLVER_LAYER_ARN")
    print(f"配置：solver_layer={SOLVER_LAYER_ARN}")

    print("\n2. IAM...")
    setup_iam()

    print("\n3. AgentCore Harnesses...")
    harness_ids = setup_harnesses()

    print("\n4. Lambda...")
    mcp_lambda_arn = setup_lambda(harness_ids)
    solver_lambda_arn = _lambda_arn(SOLVER_FUNCTION_NAME)

    print("\n5. AgentCore Gateway (MCP)...")
    gateway_arn = setup_gateway(mcp_lambda_arn, harness_ids)

    print("\n6. Step Functions...")
    state_machine_arn = setup_state_machine(
        harness_ids, mcp_lambda_arn, solver_lambda_arn
    )

    print("\n7. Cognito...")
    cognito_info = setup_cognito()
    print("\n7b. User approval table...")
    setup_user_table()

    print("\n8. Web Lambda（兼容入口 + API Gateway 后端）...")
    legacy_web_url = setup_web(state_machine_arn, cognito_info)
    web_lambda_arn = _lambda_arn(WEB_FUNCTION_NAME)

    print("\n9. API Gateway...")
    api_info = setup_api_gateway(web_lambda_arn, cognito_info)

    print("\n10. CloudFront...")
    cloudfront_info = setup_cloudfront(api_info["endpoint"])
    cloudfront_url = cloudfront_info["domain"]
    configure_cognito_redirect(cognito_info, cloudfront_url)
    _sync_web_origin_env(cloudfront_url, cognito_info)

    config = {
        "region": REGION,
        "account": ACCOUNT,
        "bucket": BUCKET,
        "web_bucket": WEB_BUCKET,
        "state_machine_arn": state_machine_arn,
        "gateway_arn": gateway_arn,
        "harness_ids": harness_ids,
        "web_url": legacy_web_url,
        "web_auth": WEB_URL_AUTH,
        "cloudfront_url": cloudfront_url,
        "api_url": api_info["endpoint"],
        "api_id": api_info["api_id"],
        "cloudfront_distribution_id": cloudfront_info["distribution_id"],
        "users_table": USERS_TABLE_NAME,
        "default_admin_email": DEFAULT_ADMIN_EMAIL,
        "cognito_user_pool_id": cognito_info["user_pool_id"],
        "cognito_client_id": cognito_info["client_id"],
        "cognito_domain": cognito_info["domain"],
        "architecture": LAMBDA_ARCHITECTURE,
        "solver_layer_arn": SOLVER_LAYER_ARN,
        "deployment_fingerprints": DEPLOYMENT_FINGERPRINTS,
    }
    config_path = CONFIG_PATH
    config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"\n✓ 部署完成！")
    print(f"🌐 CloudFront Web 地址：{cloudfront_url}")
    print(f"🔐 Cognito 登录域：{cognito_info['domain']}")
    print(f"（旧 Function URL 兼容地址：{legacy_web_url}）")


if __name__ == "__main__":
    main()
