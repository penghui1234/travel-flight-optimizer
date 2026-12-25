# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
AgentCore Gateway MCP Lambda

实现三个 MCP 工具，供 AgentCore Harness 通过 Gateway 调用：
  - read_excel_preview: 从 S3 读取 xlsx 指定 sheet，返回 TSV 预览
  - write_extraction:   将 LLM 提取结果写入 S3（带 JSON 校验）
  - extract_all_resources: 用 pandas 直接提取所有资源，跳过 LLM（推荐）

Gateway 调用 Lambda 时遵循 MCP 协议，事件结构：
  {"method": "tools/list"}  → 返回工具列表
  {"method": "tools/call", "params": {"name": "...", "arguments": {...}}}  → 调用工具
"""
import base64
import hashlib
import json
import os
import re
import tempfile
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from pipeline.constraint_schema import (
    ConstraintParamError,
    normalize_constraint_document,
)
from pipeline.resource_schema import (
    ResourceValidationError,
    normalize_resources_document,
)
from pipeline.specs._prompt import build_param_hints
from pipeline.itinerary import (
    FORMAT_ITINERARY,
    FORMAT_LEGACY,
    build_airline_resources,
    compute_file_version,
    detect_itinerary_plan,
    parse_itinerary_workbook,
)
from pipeline.person_semantics import resolve_person_field
from pipeline.person_extraction import (
    extract_airline_resources,
    extract_connection_resources,
    extract_persons_from_sheet,
)
from pipeline.execution import (
    apply_flight_execution_config,
    apply_person_execution_config,
    derive_execution_config,
)
from pipeline.preflight import (
    RuleContext,
    append_audit_event,
    build_preflight_report,
    invalidate_confirmations,
)


_LOG_PREVIEW_CHARS = 2000


def _safe_preview(value, limit=_LOG_PREVIEW_CHARS):
    """Return a bounded, log-safe preview without dumping large payloads."""
    text = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, separators=(",", ":")
    )
    text = re.sub(
        r"(?i)(api[_-]?key|authorization|bearer)\s*[:=]\s*[^\s,}]+",
        r"\1=<REDACTED>",
        text,
    )
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _json_default(value):
    if isinstance(value, bytes):
        return {"__base64__": base64.b64encode(value).decode("ascii")}
    return str(value)


def _json_text(value):
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), default=_json_default
    )


def _emit_full_log(record):
    """Emit complete records in reconstructable CloudWatch-safe chunks."""
    serialized = _json_text(record)
    chunk_size = 16000
    chunks = [
        serialized[index:index + chunk_size]
        for index in range(0, len(serialized), chunk_size)
    ] or [""]
    total = len(chunks)
    for index, chunk in enumerate(chunks):
        print("[MCP_FULL] " + json.dumps({
            "chunk_index": index,
            "chunk_count": total,
            "payload": chunk,
        }, ensure_ascii=False))


def _event_log_summary(event):
    """Summarize inbound events; never log complete tool data or Excel content."""
    if not isinstance(event, dict):
        return {"event_type": type(event).__name__}
    if event.get("invoke_harness"):
        prompt = event.get("prompt", "")
        return {
            "invoke_harness": True,
            "session_id": event.get("session_id"),
            "runtime_session_id": event.get("runtime_session_id"),
            "prompt_chars": len(prompt) if isinstance(prompt, str) else 0,
            "prompt_sha256": _digest(prompt) if isinstance(prompt, str) else None,
            "prompt_preview": _safe_preview(prompt, 1000),
        }
    if event.get("method") == "tools/call":
        params = event.get("params") or {}
        args = params.get("arguments") or {}
        return {
            "method": "tools/call",
            "tool": params.get("name"),
            "session_id": args.get("session_id"),
            "argument_keys": sorted(args),
            "data_chars": len(args.get("data", "")) if isinstance(args.get("data"), str) else 0,
        }
    return {
        "method": event.get("method"),
        "session_id": event.get("session_id"),
        "argument_keys": sorted(event),
        "data_chars": len(event.get("data", "")) if isinstance(event.get("data"), str) else 0,
    }

s3 = boto3.client("s3")
BUCKET = os.environ["BUCKET"]
AGENTCORE_CLIENT_CONFIG = Config(
    connect_timeout=15,
    read_timeout=840,
    tcp_keepalive=True,
    # Harness streaming calls are not blindly retried after partial events.
    retries={"mode": "standard", "max_attempts": 1},
)


def handler(event, context):
    print(f"[MCP] Received event summary: {json.dumps(_event_log_summary(event), ensure_ascii=False)}")

    # Gateway 调用格式检测
    # 1. 标准 MCP 格式: {"method": "tools/list"} 或 {"method": "tools/call", "params": {...}}
    # 2. Gateway 直接调用格式: 直接传工具参数 {"session_id": "...", "file": "...", "sheet": "..."}

    method = event.get("method")

    if event.get("invoke_harness"):
        return _invoke_harness_stream(event)

    if method == "tools/list":
        result = _tools_list()
        print(f"[MCP] tools/list returning {len(result.get('tools', []))} tools")
        return result

    if method == "tools/call":
        name = event["params"]["name"]
        args = event["params"].get("arguments", {})
        print(f"[MCP] tools/call: {name} with args keys: {list(args.keys())}")
        if name == "read_excel_preview":
            return _read_excel_preview(args)
        if name == "read_extraction":
            return _read_extraction(args)
        if name == "write_extraction":
            return _write_extraction(args)
        if name == "extract_all_resources":
            return _extract_all_resources(args)
        return _error(f"Unknown tool: {name}")

    # Gateway 直接调用格式（无 method 字段）
    # 根据参数推断调用的工具
    if "session_id" in event:
        if "extract_all" in event and event["extract_all"]:
            # extract_all_resources
            print(f"[MCP] Detected direct call: extract_all_resources")
            return _extract_all_resources(event)
        elif "file" in event and "sheet" in event:
            # read_excel_preview
            print(f"[MCP] Detected direct call: read_excel_preview")
            return _read_excel_preview(event)
        elif "kind" in event and "data" not in event:
            print(f"[MCP] Detected direct call: read_extraction")
            return _read_extraction(event)
        elif "kind" in event and "data" in event:
            # write_extraction
            print(f"[MCP] Detected direct call: write_extraction")
            return _write_extraction(event)

    print(f"[MCP] ERROR: Unknown method '{method}' or unrecognized event format")
    return _error(f"Unknown method: {method}")




def _invoke_harness_stream(args):
    """Invoke Harness, retain every stream event, and archive the full transcript."""
    harness_arn = args["harness_arn"]
    session_id = args["session_id"]
    runtime_session_id = args.get(
        "runtime_session_id", f"cyts-{session_id}-constraints-extract"
    )
    prompt = args["prompt"]
    sheet_mapping = _load_sheet_mapping(session_id)
    if not sheet_mapping:
        message = (
            "Excel 结构预检映射缺失，无法安全调用 Harness。"
            "请重新上传文件并等待 Excel 结构检查完成。"
        )
        _write_failure(session_id, "Excel结构检查", message)
        return {
            "status": "error",
            "error_type": "WorkbookLayoutError",
            "error": message,
        }
    prompt += _sheet_mapping_prompt(sheet_mapping)
    output_kind = args.get("output_kind", "constraints")
    output_file = {
        "constraints": "constraints_llm.json",
        "constraints_validated": "constraints_validated.json",
    }.get(output_kind)
    if not output_file:
        raise ValueError(f"Unsupported harness output kind: {output_kind}")
    output_key = f"sessions/{session_id}/{output_file}"
    transcript_key = (
        f"sessions/{session_id}/harness_logs/"
        f"{output_kind}/{runtime_session_id}.json"
    )
    agentcore = boto3.client(
        "bedrock-agentcore",
        region_name=os.environ.get("AWS_REGION"),
        config=AGENTCORE_CLIENT_CONFIG,
    )
    event_counts = {}
    tool_calls = []
    stop_reasons = []
    call_records = []
    invocation_number = 0

    def consume(response, call_record, call_number):
        call_event_counts = {}
        call_tool_calls = []
        call_stop_reasons = []
        text_parts = []
        reasoning_parts = []
        tool_input_parts = []

        for event_index, event in enumerate(response.get("stream", [])):
            # Preserve the exact AWS event, including reasoningContent,
            # toolResult, metadata, signatures, and redactedContent.
            call_record["events"].append(event)
            _emit_full_log({
                "record_type": "harness_stream_event",
                "session_id": session_id,
                "runtime_session_id": runtime_session_id,
                "call": call_number,
                "event_index": event_index,
                "event": event,
            })

            event_name = next(iter(event), "unknown")
            event_counts[event_name] = event_counts.get(event_name, 0) + 1
            call_event_counts[event_name] = call_event_counts.get(event_name, 0) + 1
            payload = event.get(event_name) or {}

            if event_name == "contentBlockStart":
                start = payload.get("start") or {}
                tool_use = start.get("toolUse")
                if isinstance(tool_use, dict) and tool_use.get("name"):
                    name = tool_use["name"]
                    tool_calls.append(name)
                    call_tool_calls.append(name)
            elif event_name == "contentBlockDelta":
                delta = payload.get("delta") or {}
                text = delta.get("text")
                if isinstance(text, str):
                    text_parts.append(text)
                reasoning = delta.get("reasoningContent")
                if isinstance(reasoning, dict):
                    reasoning_text = reasoning.get("text")
                    if not isinstance(reasoning_text, str):
                        reasoning_text = (reasoning.get("reasoningText") or {}).get("text")
                    if isinstance(reasoning_text, str):
                        reasoning_parts.append(reasoning_text)
                tool_use_delta = delta.get("toolUse")
                if isinstance(tool_use_delta, dict):
                    input_chunk = tool_use_delta.get("input", "")
                    if not isinstance(input_chunk, str):
                        input_chunk = _json_text(input_chunk)
                    tool_input_parts.append(input_chunk)
            elif event_name == "messageStop":
                reason = payload.get("stopReason")
                if reason:
                    stop_reasons.append(reason)
                    call_stop_reasons.append(reason)

        call_record["summary"] = {
            "event_counts": call_event_counts,
            "tool_calls": call_tool_calls,
            "stop_reasons": call_stop_reasons,
            "text": "".join(text_parts),
            "reasoning_text": "".join(reasoning_parts),
            "tool_input": "".join(tool_input_parts),
        }
        _emit_full_log({
            "record_type": "harness_call_summary",
            "session_id": session_id,
            "runtime_session_id": runtime_session_id,
            "call": call_number,
            "summary": call_record["summary"],
        })

    def invoke_and_consume(call_prompt):
        nonlocal invocation_number
        invocation_number += 1
        call_record = {
            "call": invocation_number,
            "prompt": call_prompt,
            "events": [],
        }
        _emit_full_log({
            "record_type": "harness_prompt",
            "session_id": session_id,
            "runtime_session_id": runtime_session_id,
            "call": invocation_number,
            "prompt": call_prompt,
        })
        try:
            invoke_kwargs = {
                "harnessArn": harness_arn,
                "runtimeSessionId": runtime_session_id,
                "timeoutSeconds": args.get("timeout_seconds", 840),
                "messages": [{
                    "role": "user",
                    "content": [{"text": call_prompt}],
                }],
            }
            # Harness 默认还可能暴露 shell 等内置工具。对每条工作流按需
            # 收窄工具集合，避免 Validator 通过临时文件重复检查结果。
            allowed_tools = args.get("allowed_tools")
            if allowed_tools:
                invoke_kwargs["allowedTools"] = allowed_tools
            max_iterations = args.get("max_iterations")
            if max_iterations is not None:
                invoke_kwargs["maxIterations"] = max_iterations
            response = agentcore.invoke_harness(**invoke_kwargs)
            consume(response, call_record, invocation_number)
        except Exception as exc:
            call_record["error"] = {
                "type": type(exc).__name__,
                "message": str(exc),
            }
            raise
        finally:
            call_records.append(call_record)

    def extraction_ready(key):
        try:
            data = json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise
        except (TypeError, json.JSONDecodeError):
            return False
        constraints = data.get("constraints") if isinstance(data, dict) else None
        return isinstance(constraints, list) and bool(constraints)

    def persist_transcript():
        transcript = {
            "record_type": "harness_transcript",
            "session_id": session_id,
            "runtime_session_id": runtime_session_id,
            "harness_arn": harness_arn,
            "output_kind": output_kind,
            "output_key": output_key,
            "calls": call_records,
        }
        try:
            s3.put_object(
                Bucket=BUCKET,
                Key=transcript_key,
                Body=_json_text(transcript).encode("utf-8"),
                ContentType="application/json",
            )
            return transcript_key
        except Exception as exc:
            print(f"[MCP] Full transcript archive failed: {type(exc).__name__}: {exc}")
            return None

    try:
        invoke_and_consume(prompt)
        exists = extraction_ready(output_key)
        if not exists:
            follow_up_prompt = (
                "你上一轮已经完成分析，但还没有写入结果。现在不要输出规则文本，"
                "必须立即调用 cyts-mcp-tools-target___write_extraction，参数 "
                f"kind={output_kind}，把完整结构化 JSON 放在 data 中写入；"
                "完成工具调用后只回复 DONE。"
            )
            invoke_and_consume(follow_up_prompt)
            exists = extraction_ready(output_key)

        archived_key = persist_transcript()
        return {
            "status": "completed" if exists else "missing_extraction",
            "runtime_session_id": runtime_session_id,
            "extraction_key": output_key,
            "extraction_exists": exists,
            "transcript_key": archived_key,
            "event_counts": event_counts,
            "tool_calls": tool_calls,
            "stop_reasons": stop_reasons,
            "calls": len(call_records),
        }
    except Exception as exc:
        archived_key = persist_transcript()
        print(f"[MCP] InvokeHarness wrapper failed: {type(exc).__name__}: {exc}")
        return {
            "status": "error",
            "error_type": type(exc).__name__,
            "error": str(exc)[:1000],
            "transcript_key": archived_key,
            "event_counts": event_counts,
            "tool_calls": tool_calls,
        }

# ─── tools/list ───────────────────────────────────────────────────────────────

def _tools_list():
    return {
        "tools": [
            {
                "name": "extract_all_resources",
                "description": "直接用 pandas 提取所有资源数据（人员、航班、联程、航司），跳过 LLM，100% 完整。推荐使用此工具。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "description": "Session ID"},
                        "extract_all": {"type": "boolean", "default": True, "description": "Set to true"}
                    },
                    "required": ["session_id"]
                }
            },
            {
                "name": "read_excel_preview",
                "description": "Read a preview of an xlsx sheet from S3 for the current session. Returns TSV text.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "description": "Session ID"},
                        "file":       {"type": "string", "enum": ["rules", "hb"],
                                       "description": "Which xlsx file to read"},
                        "sheet":      {"type": "string", "description": "Sheet name to read"},
                        "max_rows":   {"type": "integer", "default": 200,
                                       "description": "Max rows to return"},
                        "compact":    {"type": "boolean", "default": False,
                                       "description": "Drop completely empty rows and columns"}
                    },
                    "required": ["session_id", "file", "sheet"]
                }
            },
            {
                "name": "read_extraction",
                "description": "Read the previously extracted constraints JSON for validation.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "kind": {"type": "string", "enum": ["constraints"]},
                    },
                    "required": ["session_id", "kind"],
                }
            },
            {
                "name": "write_extraction",
                "description": "Write the extraction result JSON to S3. Call this ONCE when extraction is complete.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "description": "Session ID"},
                        "kind":       {"type": "string",
                                       "enum": ["constraints", "constraints_validated", "persons", "flights",
                                                "connections", "airlines"],
                                       "description": "Type of data being written"},
                        "data":       {"type": "string",
                                       "description": "JSON string of extracted data"}
                    },
                    "required": ["session_id", "kind", "data"]
                }
            }
        ]
    }


# ─── read_excel_preview ───────────────────────────────────────────────────────

def _read_excel_preview(args):
    import pandas as pd

    session_id = args["session_id"]
    file_key   = {"rules": "rules.xlsx", "hb": "hb.xlsx"}[args["file"]]
    sheet      = args["sheet"]
    max_rows   = args.get("max_rows", 200)
    compact    = bool(args.get("compact", False))

    s3_key = f"sessions/{session_id}/{file_key}"
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            s3.download_fileobj(BUCKET, s3_key, tmp)
            tmp_path = tmp.name

        xl = pd.ExcelFile(tmp_path, engine="openpyxl")
        if sheet not in xl.sheet_names:
            return _result(f"[Sheet '{sheet}' not found. Available: {xl.sheet_names}]")

        df = xl.parse(sheet, header=0, nrows=None if compact else max_rows)
        if compact:
            # 先去掉全空行/列，再截取 max_rows，确保 max_rows 表示非空样本数。
            df = df.dropna(axis=0, how="all").dropna(axis=1, how="all").head(max_rows)
        text = f"Sheet '{sheet}': {len(df)} rows, columns: {list(df.columns)}\n\n"
        text += df.to_csv(sep="\t", index=False)
        return _result(text)

    except Exception as e:
        return _error(str(e))


# ─── write_extraction ─────────────────────────────────────────────────────────


def _read_extraction(args):
    session_id = args["session_id"]
    kind = args.get("kind", "constraints")
    key_map = {"constraints": "constraints_llm.json"}
    if kind not in key_map:
        return _error(f"Unsupported extraction kind for reading: {kind}")
    try:
        body = s3.get_object(
            Bucket=BUCKET,
            Key=f"sessions/{session_id}/{key_map[kind]}",
        )["Body"].read()
        return _result(body.decode("utf-8"))
    except ClientError as exc:
        return _error(str(exc))

def _normalize_constraint_output(data, *, validated=False):
    # resources.json uses the canonical field "职级"; the workbook header
    # "职级分类" must be mapped before the shared constraint validator runs.
    if isinstance(data, dict) and isinstance(data.get("constraints"), list):
        for constraint in data["constraints"]:
            if not isinstance(constraint, dict) or constraint.get("type") != "cabin_min":
                continue
            params = constraint.get("params")
            condition = params.get("if") if isinstance(params, dict) else None
            if not isinstance(condition, dict):
                continue
            if "职级分类" in condition and "职级" not in condition:
                condition["职级"] = condition.pop("职级分类")
    try:
        return normalize_constraint_document(data, validated=validated)
    except ConstraintParamError as exc:
        raise ValueError(str(exc)) from exc


def _validate_constraints_validated(data):
    try:
        normalize_constraint_document(data, validated=True)
    except ConstraintParamError as exc:
        return str(exc)
    return None


# 纠错提示由 pipeline/specs 注册表生成(各 spec 的 prompt_material),
# 与提取 Harness 系统提示词同出一源,无需再手工对齐
# pipeline/constraint_schema.py 与 skills/extract-constraints/SKILL.md。
# 这些是恢复示例,不是第二个校验器:校验器仍是唯一事实源。
_CONSTRAINT_PARAM_HINTS = build_param_hints()


def _constraint_write_error(parsed, error):
    """Return actionable schema feedback without accepting invalid constraints."""
    message = str(error)
    match = re.search(r"constraints\[(\d+)\]", message)
    index = int(match.group(1)) if match else None
    item = None
    if index is not None and isinstance(parsed, dict):
        items = parsed.get("constraints")
        if isinstance(items, list) and 0 <= index < len(items):
            item = items[index]

    if isinstance(item, dict):
        constraint_id = item.get("id", "<missing>")
        constraint_type = item.get("type", "<missing>")
        params = _safe_preview(item.get("params", {}), 800)
        hint = _CONSTRAINT_PARAM_HINTS.get(
            constraint_type,
            "请只使用该 type 在 SKILL.md 中列出的字段和值，不要添加别名或自定义字段",
        )
        location = f"constraints[{index}], id={constraint_id}, type={constraint_type}"
    else:
        params = "<无法定位>"
        hint = "请先确保文档是顶层对象且 constraints 是非空数组"
        location = f"constraints[{index}]" if index is not None else "文档结构"

    return (
        "CONSTRAINT_SCHEMA_ERROR: 约束文档未写入 S3。"
        f"失败位置：{location}。"
        f"实际 params：{params}。"
        f"校验详情：{message}。"
        f"合法参数提示：{hint}。"
        "请不要重复提交原 data；必须根据上述错误和 SKILL.md 重建完整的 "
        "{constraints:[...]} 文档；若 kind=constraints_validated，还必须提供 "
        "validation.status、validation.issues 和逐条 validation.coverage，只修正错误项后再调用 write_extraction。"
    )


def _write_extraction(args):
    session_id = args["session_id"]
    kind       = args["kind"]
    data_str   = args["data"]

    # JSON 校验
    try:
        parsed = json.loads(data_str)
    except json.JSONDecodeError as e:
        return _error(f"JSON parse error: {e}. Please fix and retry.")

    if kind in {"constraints", "constraints_validated"}:
        try:
            parsed = _normalize_constraint_output(
                parsed, validated=(kind == "constraints_validated")
            )
        except ValueError as exc:
            return _error(_constraint_write_error(parsed, exc))

    # 写入 S3（文件名与 kind 对应）
    key_map = {
        "constraints": "constraints_llm.json",
        "constraints_validated": "constraints_validated.json",
        "persons":     "people_llm.json",
        "flights":     "flights_llm.json",
        "connections": "connections_llm.json",
        "airlines":    "lcc_llm.json",
    }
    s3_key = f"sessions/{session_id}/{key_map[kind]}"
    if kind == "constraints_validated":
        try:
            existing = json.loads(
                s3.get_object(Bucket=BUCKET, Key=s3_key)["Body"].read()
            )
            existing_error = _validate_constraints_validated(existing)
            if existing_error is None:
                return _result(
                    f"OK: {s3_key} already contains validated constraints; "
                    "duplicate write ignored"
                )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code not in {"404", "NoSuchKey", "NotFound"}:
                return _error(str(exc))
        except (TypeError, json.JSONDecodeError):
            pass

    s3.put_object(
        Bucket=BUCKET,
        Key=s3_key,
        Body=json.dumps(parsed, ensure_ascii=False, indent=2),
        ContentType="application/json",
    )

    if isinstance(parsed, list):
        count = len(parsed)
    elif isinstance(parsed, dict):
        collection = parsed.get("constraints")
        if not isinstance(collection, list):
            collection = next(
                (value for value in parsed.values() if isinstance(value, list)),
                [],
            )
        count = len(collection)
    else:
        count = 0
    return _result(f"OK: wrote {kind} to {s3_key} ({count} items)")


# ─── extract_all_resources ────────────────────────────────────────────────────

class WorkbookLayoutError(ValueError):
    """Raised when uploaded workbooks cannot be mapped unambiguously."""


def _clean_headers(columns):
    return {
        str(column).strip()
        for column in columns
        if str(column).strip() and not str(column).strip().startswith("Unnamed:")
    }


def _inspect_workbook(path):
    import pandas as pd

    workbook = pd.ExcelFile(path, engine="openpyxl")
    profiles = []
    for sheet in workbook.sheet_names:
        try:
            sample = workbook.parse(sheet, header=0, nrows=8)
            headers = _clean_headers(sample.columns)
            non_empty = int(sample.dropna(axis=0, how="all").dropna(axis=1, how="all").size)
        except Exception as exc:
            raise WorkbookLayoutError(
                f"无法读取 sheet“{sheet}”的表头：{exc}"
            ) from exc
        profiles.append({"name": sheet, "headers": headers, "non_empty": non_empty})
    return profiles


def _resolve_sheet(profiles, role, required_headers, preferred_names=()):
    """Resolve one role without raising, so callers can aggregate diagnostics."""
    # preferred_names is retained for call-site compatibility only.  A name must
    # never silently disambiguate multiple sheets; headers are the sole signal.
    del preferred_names
    candidates = [
        profile for profile in profiles
        if set(required_headers).issubset(profile["headers"])
    ]
    if len(candidates) == 1:
        return candidates[0], None
    if not candidates:
        return None, (
            f"{role}：未找到符合字段特征的 sheet；需要字段："
            f"{', '.join(required_headers)}。"
        )
    names = ", ".join(profile["name"] for profile in candidates)
    return None, (
        f"{role}：无法唯一识别；候选 sheet：{names}。"
        "请确保只有一个 sheet 同时包含这些字段。"
    )


def _optional_sheet(profiles, role, required_headers):
    """新格式可选资源表:0 个为显式缺失,1 个使用,多个时报歧义。"""
    candidates = [
        profile for profile in profiles
        if set(required_headers).issubset(profile["headers"])
    ]
    if not candidates:
        return None, None
    if len(candidates) == 1:
        return candidates[0]["name"], None
    names = ", ".join(profile["name"] for profile in candidates)
    return None, f"{role}：无法唯一识别；候选 sheet：{names}。"


def _resolve_rules_sheet(profiles, data_sheet, excluded_names=()):
    """Resolve the non-empty rules sheet without assuming its name or position."""
    candidates = [
        profile for profile in profiles
        if profile["name"] != data_sheet["name"]
        and profile["name"] not in set(excluded_names)
        and profile["non_empty"] > 0
    ]
    if len(candidates) == 1:
        return candidates[0], None
    if not candidates:
        return None, (
            "规则文本 sheet：未找到；人员数据源之外还需要一个包含规则文本的非空 sheet。"
        )
    names = ", ".join(profile["name"] for profile in candidates)
    return None, (
        f"规则文本 sheet：无法唯一识别；候选 sheet：{names}。"
        "请确保人员数据源之外只有一个规则文本 sheet。"
    )


def _format_workbook_profiles(label, profiles):
    lines = [f"{label}实际发现 {len(profiles)} 个 sheet："]
    if not profiles:
        lines.append("- 无可用 sheet")
        return "\n".join(lines)
    for profile in profiles:
        headers = ", ".join(sorted(profile["headers"])) or "未识别到表头"
        lines.append(f"- {profile['name']}：表头={headers}")
    return "\n".join(lines)


def _expected_workbook_structure():
    return (
        "期望的 xlsx 结构（sheet 名称和顺序不限；建议每个数据表独立使用一个 sheet，"
        "第 1 行为字段名，后续行为数据）：\n"
        "规则文件（rules 上传项）：\n"
        "- 人员数据源：至少包含 出席人姓名、城市、出席意向；"
        "其它人员属性列可继续保留。\n"
        "- 规则文本：包含需要抽取的自然语言规则，且与人员数据源分开。\n"
        "航班资源文件（hb 上传项）：\n"
        "- 航司标识表：至少包含 航空公司代码、航空公司名称、是否廉航。\n"
        "- 航班计划表：至少包含 航班号、航司、口岸、出发城市、到达城市。\n"
        "- 国内联程表：至少包含 出发城市、到达口岸、交通工具、耗时(h)、价格(元/人)。\n"
        "sheet 可以改名、调序；但每类数据仍需有可识别的字段。缺失数据不能由系统安全推断。"
    )


def _discover_sheet_mapping(rules_path, hb_path):
    rules_profiles = _inspect_workbook(rules_path)
    hb_profiles = _inspect_workbook(hb_path)
    issues = []

    # 新格式优先按表头特征识别;航司/联程 sheet 缺失是显式状态,不是错误。
    plan_sheet = detect_itinerary_plan(hb_path)
    if plan_sheet:
        data_sheet, issue = _resolve_sheet(
            rules_profiles,
            "人员数据源",
            ("出席人姓名", "城市", "出席意向"),
            ("数据源",),
        )
        if issue:
            issues.append(issue)
        optional_names = []
        airline_sheet, airline_issue = _optional_sheet(
            hb_profiles, "航司标识表",
            ("航空公司代码", "航空公司名称", "是否廉航"),
        )
        if airline_issue:
            issues.append(airline_issue)
        if airline_sheet:
            optional_names.append(airline_sheet)
            airline_source = "hb"
        else:
            airline_sheet, airline_issue = _optional_sheet(
                rules_profiles, "航司标识表",
                ("航空公司代码", "航空公司名称", "是否廉航"),
            )
            if airline_issue:
                issues.append(airline_issue)
            airline_source = "rules" if airline_sheet else None
            if airline_sheet:
                optional_names.append(airline_sheet)
        connection_sheet, connection_issue = _optional_sheet(
            hb_profiles, "国内联程表",
            ("出发城市", "到达口岸", "交通工具", "耗时(h)", "价格(元/人)"),
        )
        if connection_issue:
            issues.append(connection_issue)
        if connection_sheet:
            optional_names.append(connection_sheet)
            connection_source = "hb"
        else:
            connection_sheet, connection_issue = _optional_sheet(
                rules_profiles, "国内联程表",
                ("出发城市", "到达口岸", "交通工具", "耗时(h)", "价格(元/人)"),
            )
            if connection_issue:
                issues.append(connection_issue)
            connection_source = "rules" if connection_sheet else None
            if connection_sheet:
                optional_names.append(connection_sheet)

        rules_sheet = None
        if data_sheet:
            rules_sheet, issue = _resolve_rules_sheet(
                rules_profiles, data_sheet, excluded_names=optional_names
            )
            if issue:
                issues.append(issue)
        else:
            issues.append("规则文本 sheet：无法确认，因为人员数据源尚未被唯一识别。")
        if issues:
            details = "\n".join(f"- {issue}" for issue in issues)
            raise WorkbookLayoutError(
                "Excel 结构检查失败，系统未猜测缺失或歧义的数据：\n"
                f"{details}\n\n"
                f"{_format_workbook_profiles('规则文件（rules）', rules_profiles)}\n"
                f"{_format_workbook_profiles('航班资源文件（hb）', hb_profiles)}"
            )
        missing_resources = []
        if not airline_sheet:
            missing_resources.append("airline")
        if not connection_sheet:
            missing_resources.append("connection")
        plan_headers = next(
            p["headers"] for p in hb_profiles if p["name"] == plan_sheet
        )
        return {
            "version": 2,
            "format": FORMAT_ITINERARY,
            "rules": {
                "rules": rules_sheet["name"],
                "data": data_sheet["name"],
            },
            "hb": {
                "plan": plan_sheet,
                "airlines": airline_sheet,
                "flights": None,
                "connections": connection_sheet,
            },
            "headers": {
                "rules": sorted(rules_sheet["headers"]),
                "data": sorted(data_sheet["headers"]),
                "plan": sorted(plan_headers),
            },
            "missing_resources": missing_resources,
            "resource_status": {
                "airline": "available" if airline_sheet else "pending_confirmation",
                "connection": "available" if connection_sheet else "pending_confirmation",
            },
            "source_features": {
                "has_batch_column": "批次" in plan_headers,
                "airline_sheet": airline_sheet,
                "connection_sheet": connection_sheet,
                "airline_source": airline_source,
                "connection_source": connection_source,
            },
        }

    data_sheet, issue = _resolve_sheet(
        rules_profiles,
        "人员数据源",
        ("出席人姓名", "城市", "出席意向"),
        ("数据源",),
    )
    if issue:
        issues.append(issue)

    rules_sheet = None
    if data_sheet:
        rules_sheet, issue = _resolve_rules_sheet(rules_profiles, data_sheet)
        if issue:
            issues.append(issue)
    else:
        issues.append("规则文本 sheet：无法确认，因为人员数据源尚未被唯一识别。")

    airlines_sheet, issue = _resolve_sheet(
        hb_profiles,
        "航司标识表",
        ("航空公司代码", "航空公司名称", "是否廉航"),
        ("廉航标识表",),
    )
    if issue:
        issues.append(issue)

    flights_sheet, issue = _resolve_sheet(
        hb_profiles,
        "航班计划表",
        ("航班号", "航司", "口岸", "出发城市", "到达城市"),
        ("航班计划表",),
    )
    if issue:
        issues.append(issue)

    connections_sheet, issue = _resolve_sheet(
        hb_profiles,
        "国内联程表",
        ("出发城市", "到达口岸", "交通工具", "耗时(h)", "价格(元/人)"),
        ("国内联程航班表",),
    )
    if issue:
        issues.append(issue)

    if issues:
        details = "\n".join(f"- {issue}" for issue in issues)
        raise WorkbookLayoutError(
            "Excel 结构检查失败，系统未猜测缺失或歧义的数据：\n"
            f"{details}\n\n"
            f"{_format_workbook_profiles('规则文件（rules）', rules_profiles)}\n"
            f"{_format_workbook_profiles('航班资源文件（hb）', hb_profiles)}\n\n"
            f"{_expected_workbook_structure()}"
        )

    return {
        "version": 1,
        "format": FORMAT_LEGACY,
        "rules": {
            "rules": rules_sheet["name"],
            "data": data_sheet["name"],
        },
        "hb": {
            "airlines": airlines_sheet["name"],
            "flights": flights_sheet["name"],
            "connections": connections_sheet["name"],
        },
        "headers": {
            "rules": sorted(rules_sheet["headers"]),
            "data": sorted(data_sheet["headers"]),
            "airlines": sorted(airlines_sheet["headers"]),
            "flights": sorted(flights_sheet["headers"]),
            "connections": sorted(connections_sheet["headers"]),
        },
    }


def _persist_sheet_mapping(session_id, mapping):
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/sheet_mapping.json",
        Body=json.dumps(mapping, ensure_ascii=False, indent=2).encode("utf-8"),
        ContentType="application/json",
    )


def _load_sheet_mapping(session_id):
    try:
        body = s3.get_object(
            Bucket=BUCKET,
            Key=f"sessions/{session_id}/sheet_mapping.json",
        )["Body"].read()
        mapping = json.loads(body)
        return mapping if isinstance(mapping, dict) else None
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise


def _sheet_mapping_prompt(mapping):
    rules = mapping["rules"]
    if mapping.get("format") == FORMAT_ITINERARY:
        hb = mapping["hb"]
        return (
            "\n\n【本次上传文件的 Excel 结构预检结果】\n"
            "航班资源为新机票方案格式。必须使用实际 sheet 名称，不要使用固定示例名称。\n"
            + json.dumps(mapping, ensure_ascii=False, indent=2)
            + f"\n规则文本：file=rules、sheet={rules['rules']}；"
            f"人员数据源：file=rules、sheet={rules['data']}；"
            f"机票方案：file=hb、sheet={hb.get('plan')}。"
            "\n航司标识/国内联程是可选资源:有对应 sheet 时使用真实数据,"
            "没有时由条件执行配置显式跳过或默认,不得自行推断。"
            "航班资源由系统解析器生成预检报告，未解除阻断项前不得求解。\n"
        )
    hb = mapping["hb"]
    return (
        "\n\n【本次上传文件的 Excel 结构预检结果】\n"
        "以下是系统根据实际表头唯一识别出的 sheet 映射。必须使用这些实际名称调用 "
        "read_excel_preview，不要使用固定示例名称或按位置猜测。\n"
        + json.dumps(mapping, ensure_ascii=False, indent=2)
        + f"\n规则文本：file=rules、sheet={rules['rules']}；"
        f"人员数据源：file=rules、sheet={rules['data']}；"
        f"航司标识表：file=hb、sheet={hb['airlines']}；"
        f"航班计划表：file=hb、sheet={hb['flights']}；"
        f"国内联程表：file=hb、sheet={hb['connections']}。\n"
    )


def _session_file_version(session_id, *paths):
    """绑定上传对象版本/时间;重新上传后旧确认自动失效。"""
    stamps = []
    for filename in ("rules.xlsx", "hb.xlsx"):
        try:
            head = s3.head_object(Bucket=BUCKET, Key=f"sessions/{session_id}/{filename}")
            stamp = head.get("VersionId") or head.get("LastModified")
            stamps.append(str(stamp))
        except Exception:
            stamps.append("unknown")
    return compute_file_version(*paths, salt="|".join(stamps))


def _read_rules_text(rules_path, sheet_name):
    import pandas as pd

    frame = pd.read_excel(rules_path, sheet_name=sheet_name, header=None, engine="openpyxl")
    return "\n".join(
        str(value).strip()
        for value in frame.to_numpy().ravel()
        if value is not None and str(value).strip() and str(value).strip().lower() != "nan"
    )


def _extract_persons_for_itinerary(rules_path, sheet_name):
    persons, conflicts = extract_persons_from_sheet(rules_path, sheet_name)
    if conflicts:
        raise WorkbookLayoutError(
            "人员标准列与别名列冲突，系统未静默取值：\n"
            + "\n".join(f"- {item}" for item in conflicts[:50])
        )
    return persons


def _get_session_json(session_id, filename):
    try:
        body = s3.get_object(
            Bucket=BUCKET, Key=f"sessions/{session_id}/{filename}"
        )["Body"].read()
        data = json.loads(body)
        return data if isinstance(data, dict) else None
    except ClientError:
        return None
    except (TypeError, ValueError):
        return None


def _reset_confirmations_for_new_file(session_id, file_version, *, at=None):
    """重新上传/重提取产生新 file_version 时作废旧确认并写审计。

    同一文件版本的重跑不清确认;只有版本变化才重置,避免工作流重试误伤。
    """
    existing = _get_session_json(session_id, "preflight_confirmations.json")
    if not existing or existing.get("file_version") == file_version:
        return None
    store = invalidate_confirmations(
        existing,
        file_version,
        reason="重新上传航班文件,旧确认已失效",
        invalidated_by="system:extract",
        invalidated_at=at,
    )
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/preflight_confirmations.json",
        Body=json.dumps(store, ensure_ascii=False, indent=2),
        ContentType="application/json",
    )
    audit_log = _get_session_json(session_id, "preflight_audit.json")
    event = store["audit"][-1]
    audit_log = append_audit_event(audit_log, event)
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/preflight_audit.json",
        Body=json.dumps(audit_log, ensure_ascii=False, indent=2),
        ContentType="application/json",
    )
    return store


def _extract_itinerary_plan_resources(session_id, rules_path, hb_path, mapping):
    """新格式提取:解析 + 条件执行配置 + 预检 + 统一资源投影,不进入求解。"""
    parse_result = parse_itinerary_workbook(
        hb_path,
        sheet_name=mapping["hb"]["plan"],
        file_version=None,
    )
    persons = _extract_persons_for_itinerary(
        rules_path, mapping["rules"]["data"]
    )
    rules_text = _read_rules_text(rules_path, mapping["rules"]["rules"])
    features = mapping.get("source_features") or {}

    airline_sheet = mapping["hb"].get("airlines")
    if airline_sheet:
        airline_path = hb_path if features.get("airline_source") == "hb" else rules_path
        airlines = extract_airline_resources(airline_path, airline_sheet)
    else:
        # 没有航司标识表时只生成候选名称,廉航属性保持未知。
        airlines = build_airline_resources(parse_result)
    connection_sheet = mapping["hb"].get("connections")
    if connection_sheet:
        connection_path = (
            hb_path if features.get("connection_source") == "hb" else rules_path
        )
        connections = extract_connection_resources(connection_path, connection_sheet)
    else:
        connections = []

    has_store_city = any(
        str((person.get("attrs") or {}).get("店铺城市") or "").strip()
        for person in persons
    )
    airline_lcc_known = bool(parse_result.legs) and all(
        isinstance(
            next(
                (
                    (airline.get("attrs") or {}).get("是否廉航")
                    for airline in airlines
                    if str(airline.get("id")) == str(leg.airline_code)
                ),
                None,
            ),
            bool,
        )
        for leg in parse_result.legs
    )
    has_flight_batch = bool(
        features.get("has_batch_column")
        or parse_result.source_features.get("has_batch_column")
    )
    config = derive_execution_config(
        persons,
        rules_text=rules_text,
        connection_count=len(connections),
        has_store_city=has_store_city,
        airline_lcc_known=airline_lcc_known,
        has_flight_batch=has_flight_batch,
    )
    apply_person_execution_config(persons, config)
    apply_flight_execution_config(parse_result, airlines, config)

    base_version = _session_file_version(session_id, rules_path, hb_path)
    file_version = compute_file_version(
        rules_path, hb_path,
        salt=f"{base_version}|{config.version}|{config.fingerprint()}",
    )
    rule_context = RuleContext(
        requires_connection="国内联程" in rules_text or "联程航班" in rules_text,
        direct_only="直航" in rules_text,
        lcc_restriction="廉航" in rules_text,
        nearest_port="最近" in rules_text and "店铺" in rules_text,
        capacity_flex="机位弹性" in rules_text,
        batch_rule="批次" in rules_text,
        time_window="去程" in rules_text and "回程" in rules_text and "避免" in rules_text,
        has_connection_data=bool(connections),
        flight_batch_confirmed=config.batch_mode == "actual",
        lcc_known=airline_lcc_known,
        has_store_city=has_store_city,
    )
    report = build_preflight_report(
        parse_result,
        persons,
        file_version=file_version,
        rules_text=rules_text,
        rule_context=rule_context,
        person_sheet=mapping["rules"]["data"],
        execution_config=config,
    )
    resources = parse_result.resource_document(
        persons=persons,
        airlines=airlines,
        connections=connections,
        execution_config=config.to_dict(),
    )

    # 只校验结构/引用;活跃人员映射缺失由预检门禁表达,不在此伪造默认值。
    structural = normalize_resources_document({
        "version": 2,
        "resources": {
            "person": [],
            "leg": resources["resources"]["leg"],
            "flight": resources["resources"]["flight"],
            "flight_pair": resources["resources"]["flight_pair"],
            "connection": resources["resources"]["connection"],
            "airline": resources["resources"]["airline"],
        },
    })

    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/people_llm.json",
        Body=json.dumps(persons, ensure_ascii=False, indent=2),
        ContentType="application/json",
    )
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/flights_llm.json",
        Body=json.dumps({
            "flights": structural["resources"]["flight"],
            "flight_pairs": structural["resources"]["flight_pair"],
            "legs": structural["resources"]["leg"],
        }, ensure_ascii=False, indent=2),
        ContentType="application/json",
    )
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/connections_llm.json",
        Body=json.dumps(
            {"connections": structural["resources"]["connection"]},
            ensure_ascii=False,
            indent=2,
        ),
        ContentType="application/json",
    )
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/lcc_llm.json",
        Body=json.dumps(structural["resources"]["airline"], ensure_ascii=False, indent=2),
        ContentType="application/json",
    )
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/execution_config.json",
        Body=json.dumps(config.to_dict(), ensure_ascii=False, indent=2),
        ContentType="application/json",
    )
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/preflight_report.json",
        Body=json.dumps(report, ensure_ascii=False, indent=2, default=str),
        ContentType="application/json",
    )
    # 航班文件重新上传后,旧确认不能用于新版本;保留审计并允许按新版本重新确认。
    _reset_confirmations_for_new_file(session_id, file_version)
    s3.put_object(
        Bucket=BUCKET,
        Key=f"sessions/{session_id}/itinerary_manifest.json",
        Body=json.dumps(parse_result.manifest(), ensure_ascii=False, indent=2),
        ContentType="application/json",
    )
    summary = (
        f"✅ 新格式解析完成！\n"
        f"Leg: {len(parse_result.legs)} 条\n"
        f"Itinerary: {len(parse_result.itineraries)} 条\n"
        f"Pair: {len(parse_result.pairs)} 对\n"
        f"活跃人员: {report['summary']['active_persons']} 人\n"
        f"预检阻断: {report['summary']['blocking']} 项，"
        f"警告: {report['summary']['warning']} 项\n"
        "未解除阻断项前不得进入求解。"
    )
    return _result(summary)


def _extract_all_resources(args):
    """直接用 pandas 提取所有资源，跳过 LLM，100% 完整。"""
    import pandas as pd
    import re

    session_id = args["session_id"]

    try:
        # 下载 Excel 文件
        with tempfile.NamedTemporaryFile(suffix="_rules.xlsx", delete=False) as tmp_rules:
            s3.download_fileobj(BUCKET, f"sessions/{session_id}/rules.xlsx", tmp_rules)
            rules_path = tmp_rules.name

        with tempfile.NamedTemporaryFile(suffix="_hb.xlsx", delete=False) as tmp_hb:
            s3.download_fileobj(BUCKET, f"sessions/{session_id}/hb.xlsx", tmp_hb)
            hb_path = tmp_hb.name

        mapping = _discover_sheet_mapping(rules_path, hb_path)
        _persist_sheet_mapping(session_id, mapping)

        if mapping.get("format") == FORMAT_ITINERARY:
            return _extract_itinerary_plan_resources(
                session_id, rules_path, hb_path, mapping
            )

        # 1. 提取人员（所有行，跳过汇总行）
        df_people = pd.read_excel(
            rules_path,
            sheet_name=mapping["rules"]["data"],
            engine="openpyxl",
        )
        def _legacy_person_field(row, canonical):
            value, _source, conflicts = resolve_person_field(row, canonical)
            if conflicts:
                raise WorkbookLayoutError(
                    "人员标准列与别名列冲突，系统未静默取值：" + "；".join(conflicts)
                )
            return value

        persons = []
        for _, row in df_people.iterrows():
            raw_person_id = row.get("出席人姓名")
            if pd.isna(raw_person_id):
                continue  # 跳过姓名为空的行，避免 NaN 被转成字符串 "nan"
            person_id = str(raw_person_id).strip()
            if not person_id or person_id.lower() in {"nan", "none", "null"} or person_id.startswith("共"):
                continue  # 跳过空行和汇总行（如"共158人"）

            # 提取户籍号（前导数字）
            match = re.match(r"(\d+)", person_id)
            household_id = match.group(1) if match else ""

            persons.append({
                "id": person_id,
                "attrs": {
                    "城市群": str(row.get("城市群", "")).strip() if pd.notna(row.get("城市群")) else None,
                    "属地城市": str(row.get("城市", "")).strip() if pd.notna(row.get("城市")) else None,
                    "性质": str(row.get("性质", "")).strip() if pd.notna(row.get("性质")) else None,
                    "出席意向": str(row.get("出席意向", "")).strip() if pd.notna(row.get("出席意向")) else None,
                    "国际交通": _legacy_person_field(row, "国际交通"),
                    "餐食": str(row.get("餐食选择", "")).strip() if pd.notna(row.get("餐食选择")) else None,
                    "批次": int(float(row.get("批次", 0))) if pd.notna(row.get("批次")) and isinstance(row.get("批次"), (int, float)) else None,
                    "职级": str(row.get("职级分类", "")).strip() if pd.notna(row.get("职级分类")) else None,
                    "身份": str(row.get("身份", "")).strip() if pd.notna(row.get("身份")) else None,
                    "可乘坐舱位": _legacy_person_field(row, "可乘坐舱位"),
                    "身份备注": str(row.get("身份备注", "")).strip() if pd.notna(row.get("身份备注")) else None,
                    "出境口岸": int(float(row.get("出境口岸", 0))) if pd.notna(row.get("出境口岸")) and isinstance(row.get("出境口岸"), (int, float)) else None,
                    "户籍号": household_id,
                    "规定抵达日": str(row.get("规定抵达日期", ""))[:10] if pd.notna(row.get("规定抵达日期")) else None,
                    "规定离开日": str(row.get("规定离开日期", ""))[:10] if pd.notna(row.get("规定离开日期")) else None,
                }
            })

        # ── 先提取航司（航班提取需要用它做 名称→代码 / 是否廉航 映射）──
        df_lcc = pd.read_excel(
            hb_path,
            sheet_name=mapping["hb"]["airlines"],
            engine="openpyxl",
        )
        airlines = []
        name_to_code = {}     # 航司全名 → 代码（如 海南航空 → HU）
        name_to_islcc = {}    # 航司全名 → 是否廉航
        for _, row in df_lcc.iterrows():
            airline_code = str(row.get("航空公司代码", "")).strip()
            if not airline_code or airline_code == "nan":
                continue
            name = str(row.get("航空公司名称", "")).strip() if pd.notna(row.get("航空公司名称")) else ""
            is_lcc = str(row.get("是否廉航", "")).strip() == "是"
            if name:
                name_to_code[name] = airline_code
                name_to_islcc[name] = is_lcc
            airlines.append({
                "id": airline_code,
                "attrs": {
                    "名称": name or None,
                    "类型": str(row.get("航司类型", "")).strip() if pd.notna(row.get("航司类型")) else None,
                    "是否廉航": is_lcc,
                    "限制": str(row.get("适用限制说明", "")).strip() if pd.notna(row.get("适用限制说明")) else None,
                    # 兼容旧字段名
                    "is_lcc": is_lcc,
                }
            })

        def _num(v, cast=int, default=0):
            """安全数值转换：NaN/空 → default。"""
            if v is None or (isinstance(v, float) and pd.isna(v)) or not pd.notna(v):
                return default
            try:
                return cast(float(v))
            except (ValueError, TypeError):
                return default

        def _time_text(value):
            """Normalize Excel time/datetime/serial values to HH:MM[:SS]."""
            if value is None or (isinstance(value, float) and pd.isna(value)):
                return None
            if hasattr(value, "strftime"):
                return value.strftime("%H:%M:%S")
            if isinstance(value, (int, float)) and 0 <= float(value) < 1:
                total = int(round(float(value) * 24 * 60)) % (24 * 60)
                return f"{total // 60:02d}:{total % 60:02d}"
            return str(value).strip() or None

        def _parse_y_ladder(text):
            """解析 Y舱阶梯价格说明，如 '1-40人:¥2000/人; 41-60人:¥2200/人'
            → [[1,40,2000],[41,60,2200]]。无法解析时返回 []。"""
            if not text or not pd.notna(text):
                return []
            ladder = []
            for seg in re.split(r"[;；]", str(text)):
                m = re.search(r"(\d+)\s*-\s*(\d+)\s*人.*?[¥￥]?\s*(\d+)", seg)
                if m:
                    ladder.append([int(m.group(1)), int(m.group(2)), int(m.group(3))])
            return ladder

        # 2. 提取航班（含 口岸/方向/总机位/团队票价/税费/是否廉航）
        df_flights = pd.read_excel(
            hb_path,
            sheet_name=mapping["hb"]["flights"],
            engine="openpyxl",
        )

        # 判定「目的地」（集会地）：取最早日期那批航班的到达城市。
        # 去程 = 飞往目的地；回程 = 从目的地返回。
        _dest = None
        try:
            _df_valid = df_flights.dropna(subset=["航班号", "日期"]).copy()
            _df_valid["_d"] = _df_valid["日期"].astype(str).str[:10]
            _earliest = _df_valid["_d"].min()
            _arr = _df_valid[_df_valid["_d"] == _earliest]["到达城市"]
            if len(_arr):
                _dest = str(_arr.mode().iloc[0]).strip()
        except Exception:
            _dest = None

        flights = []
        for _, row in df_flights.iterrows():
            flight_id = str(row.get("航班号", "")).strip()
            if not flight_id or flight_id == "nan":
                continue

            airline_name = str(row.get("航司", "")).strip() if pd.notna(row.get("航司")) else ""
            port = str(row.get("口岸", "")).strip() if pd.notna(row.get("口岸")) else None
            depart = str(row.get("出发城市", "")).strip() if pd.notna(row.get("出发城市")) else ""
            arrive = str(row.get("到达城市", "")).strip() if pd.notna(row.get("到达城市")) else ""
            # 方向：飞往目的地 → 去程；从目的地返回 → 回程
            if _dest:
                direction = "去程" if arrive == _dest else "回程"
            else:
                direction = "去程" if depart == port else "回程"

            flights.append({
                "id": flight_id,
                "attrs": {
                    "航司": airline_name or None,
                    "航司类型": str(row.get("航司类型", "")).strip() if pd.notna(row.get("航司类型")) else None,
                    "口岸": port,
                    "方向": direction,
                    "日期": str(row.get("日期", ""))[:10] if pd.notna(row.get("日期")) else None,
                    "出发": depart or None,
                    "到达": str(row.get("到达城市", "")).strip() if pd.notna(row.get("到达城市")) else None,
                    "起飞": _time_text(row.get("起飞时间")),
                    "抵达": _time_text(row.get("抵达时间")),
                    "飞行时长": str(row.get("飞行时长", "")).strip() if pd.notna(row.get("飞行时长")) else None,
                    "机型": str(row.get("机型", "")).strip() if pd.notna(row.get("机型")) else None,
                    "机上餐食": str(row.get("机上餐食", "")).strip() if pd.notna(row.get("机上餐食")) else None,
                    "总机位": {
                        "F": _num(row.get("F舱总机位")),
                        "C": _num(row.get("C舱总机位")),
                        "Y": _num(row.get("Y舱总机位")),
                    },
                    "团队票价": {
                        "F": _num(row.get("F舱团队票价(元)")),
                        "C": _num(row.get("C舱团队票价(元)")),
                        "Y": _num(row.get("Y舱团队票价(元)")),
                    },
                    "Y舱阶梯": _parse_y_ladder(row.get("Y舱阶梯价格说明")),
                    "税费": _num(row.get("税费(元/人)")),
                    "是否廉航": name_to_islcc.get(airline_name, False),
                    # 兼容旧字段名
                    "出发地": depart or None,
                    "目的地": str(row.get("到达城市", "")).strip() if pd.notna(row.get("到达城市")) else None,
                    "起飞时间": _time_text(row.get("起飞时间")),
                    "到达时间": _time_text(row.get("抵达时间")),
                }
            })

        # 2b. 构造航班对：同航司，去程↔回程按口岸两端配对
        outbound = [f for f in flights if f["attrs"]["方向"] == "去程"]
        ret = [f for f in flights if f["attrs"]["方向"] == "回程"]
        flight_pairs = []
        used_ret = set()
        for ob in outbound:
            ob_air = ob["attrs"]["航司"]
            # 优先：同航司、口岸互为出发/到达的回程
            match = None
            for rf in ret:
                if rf["id"] in used_ret:
                    continue
                if rf["attrs"]["航司"] == ob_air:
                    match = rf
                    break
            if match:
                used_ret.add(match["id"])
                flight_pairs.append({
                    "id": f"PAIR-{ob['id']}-{match['id']}",
                    "outbound": ob["id"],
                    "return": match["id"],
                })

        # 3. 提取联程（含 口岸/工具/耗时/价格）
        df_connections = pd.read_excel(
            hb_path,
            sheet_name=mapping["hb"]["connections"],
            engine="openpyxl",
        )
        connections = []
        for _, row in df_connections.iterrows():
            depart = str(row.get("出发城市", "")).strip() if pd.notna(row.get("出发城市")) else None
            port = str(row.get("到达口岸", "")).strip() if pd.notna(row.get("到达口岸")) else None
            connections.append({
                "id": f"CONN-{len(connections)}",
                "attrs": {
                    "出发": depart,
                    "口岸": port,
                    "联程方式": str(row.get("联程方式", "")).strip() if pd.notna(row.get("联程方式")) else None,
                    "工具": str(row.get("交通工具", "")).strip() if pd.notna(row.get("交通工具")) else None,
                    "班次": str(row.get("班次号/车次", "")).strip() if pd.notna(row.get("班次号/车次")) else None,
                    "耗时": _num(row.get("耗时(h)"), cast=float, default=0.0),
                    "价格": _num(row.get("价格(元/人)")),
                    "备注": str(row.get("备注", "")).strip() if pd.notna(row.get("备注")) else None,
                    "是否倒飞": (str(row.get("是否倒飞", "")).strip() == "是") if pd.notna(row.get("是否倒飞")) else None,                }
            })

        # 写入 S3 前统一校验资源字段和航班对引用关系。
        normalized = normalize_resources_document({
            "version": 1,
            "resources": {
                "person": persons,
                "flight": flights,
                "flight_pair": flight_pairs,
                "connection": connections,
                "airline": airlines,
            },
        })["resources"]

        s3.put_object(
            Bucket=BUCKET,
            Key=f"sessions/{session_id}/people_llm.json",
            Body=json.dumps(normalized["person"], ensure_ascii=False, indent=2),
            ContentType="application/json"
        )

        s3.put_object(
            Bucket=BUCKET,
            Key=f"sessions/{session_id}/flights_llm.json",
            Body=json.dumps({
                "flights": normalized["flight"],
                "flight_pairs": normalized["flight_pair"]
            }, ensure_ascii=False, indent=2),
            ContentType="application/json"
        )

        s3.put_object(
            Bucket=BUCKET,
            Key=f"sessions/{session_id}/connections_llm.json",
            Body=json.dumps({"connections": normalized["connection"]}, ensure_ascii=False, indent=2),
            ContentType="application/json"
        )

        s3.put_object(
            Bucket=BUCKET,
            Key=f"sessions/{session_id}/lcc_llm.json",
            Body=json.dumps(normalized["airline"], ensure_ascii=False, indent=2),
            ContentType="application/json"
        )

        summary = (f"✅ 提取完成！\n"
                   f"人员: {len(normalized['person'])} 条\n"
                   f"航班: {len(normalized['flight'])} 条\n"
                   f"航班对: {len(normalized['flight_pair'])} 对\n"
                   f"联程: {len(normalized['connection'])} 条\n"
                   f"航司: {len(normalized['airline'])} 个")

        return _result(summary)

    except Exception as e:
        import traceback
        trace = traceback.format_exc()
        print(f"[MCP] ExtractResources failed for session {session_id}:\n{trace}")
        detail = str(e).strip() or type(e).__name__
        message = f"提取失败: {detail}"
        _write_failure(session_id, "ExtractResources", message)
        return _error(message)


# ─── helpers ──────────────────────────────────────────────────────────────────

def _result(text: str):
    return {"content": [{"type": "text", "text": text}]}

def _error(msg: str):
    return {"isError": True, "content": [{"type": "text", "text": msg}]}

def _write_failure(session_id: str, step: str, message: str):
    """Persist a bounded, user-visible failure reason for the Web UI."""
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=f"sessions/{session_id}/failure.json",
            Body=json.dumps({
                "step": step,
                "message": message[:12000],
            }, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json",
        )
    except Exception as exc:
        print(f"[MCP] Failure detail archive failed: {type(exc).__name__}: {exc}")
