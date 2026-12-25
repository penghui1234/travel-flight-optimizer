"""Harness 记忆隔离回归测试。

managed memory 会在 user_context 注入历史 session_id，导致跨任务复用同一
Harness 时把抽取结果写到旧 session。setup.py 必须在 create/update 两个路径
显式禁用记忆，并把该期望配置纳入 harness fingerprint。

setup.py 顶层会校验环境变量、创建 boto3 客户端并访问 STS，因此这里不导入它：
用 AST 提取常量和调用参数；再用本地 botocore service model 验证禁用配置
能被 SDK 接受（只建客户端，不发 AWS 请求）。
"""
from __future__ import annotations

import ast
from pathlib import Path

import boto3
from botocore.model import StructureShape
from botocore.validate import validate_parameters


ROOT = Path(__file__).resolve().parent.parent
SETUP_PATH = ROOT / "deploy" / "setup.py"


def _setup_tree() -> ast.Module:
    return ast.parse(SETUP_PATH.read_text(encoding="utf-8"))


def _eval(node: ast.AST, names: dict[str, object]) -> object:
    """求值测试关心的字面量；名字引用从已提取常量中解析。"""
    if isinstance(node, ast.Dict):
        return {
            _eval(key, names): _eval(value, names)
            for key, value in zip(node.keys, node.values)
        }
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_eval(item, names) for item in node.elts]
    if isinstance(node, ast.Name):
        return names[node.id]
    return ast.literal_eval(node)


def _memory_constants() -> dict[str, object]:
    values: dict[str, object] = {}
    for node in _setup_tree().body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        if target.id.startswith("HARNESS_") and "MEMORY" in target.id:
            values[target.id] = _eval(node.value, values)
    return values


def _setup_harnesses() -> ast.FunctionDef:
    return next(
        node
        for node in _setup_tree().body
        if isinstance(node, ast.FunctionDef) and node.name == "setup_harnesses"
    )


def _call(function: ast.FunctionDef, name: str) -> ast.Call:
    return next(
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and (
            isinstance(node.func, ast.Attribute) and node.func.attr == name
            or isinstance(node.func, ast.Name) and node.func.id == name
        )
    )


def _keyword(call: ast.Call, name: str) -> ast.AST:
    return next(keyword.value for keyword in call.keywords if keyword.arg == name)


def test_create_harness_passes_memory_disabled() -> None:
    constants = _memory_constants()
    assert constants["HARNESS_MEMORY_DISABLED"] == {"disabled": {}}
    memory = _eval(
        _keyword(_call(_setup_harnesses(), "create_harness"), "memory"),
        constants,
    )
    assert memory == {"disabled": {}}


def test_update_harness_passes_memory_disabled_via_optional_value() -> None:
    constants = _memory_constants()
    assert constants["HARNESS_UPDATE_MEMORY_DISABLED"] == {
        "optionalValue": {"disabled": {}}
    }
    memory = _eval(
        _keyword(_call(_setup_harnesses(), "update_harness"), "memory"),
        constants,
    )
    assert memory == {"optionalValue": {"disabled": {}}}


def test_harness_fingerprint_contains_memory_disabled() -> None:
    constants = _memory_constants()
    config = next(
        node.value
        for node in ast.walk(_setup_harnesses())
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "harness_config"
            for target in node.targets
        )
    )
    entries = {
        _eval(key, constants): value
        for key, value in zip(config.keys, config.values)
    }
    assert _eval(entries["memory"], constants) == {"disabled": {}}
    fingerprint_call = next(
        node
        for node in ast.walk(_setup_harnesses())
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_fingerprint_changed"
        and _eval(node.args[0], constants) == "harnesses"
    )
    assert isinstance(fingerprint_call.args[2], ast.Name)
    assert fingerprint_call.args[2].id == "harness_config"


def test_both_harnesses_are_configured_through_shared_loops() -> None:
    specs = next(
        node.value
        for node in _setup_tree().body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "_HARNESS_SPECS"
            for target in node.targets
        )
    )
    assert [item.elts[0].value for item in specs.elts] == [
        "ExtractConstraints",
        "ValidateConstraints",
    ]
    loops = [
        node
        for node in ast.walk(_setup_harnesses())
        if isinstance(node, ast.For)
        and isinstance(node.iter, ast.Name)
        and node.iter.id == "HARNESSES"
    ]
    # create/update 都在遍历 HARNESSES 的循环里，两个 Harness 都会生效。
    assert len(loops) >= 2


def _load_memory_support(ctl: object) -> object:
    helper = next(
        node
        for node in _setup_tree().body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_ensure_harness_memory_support"
    )
    namespace = {"StructureShape": StructureShape, "ctl": ctl}
    exec(  # noqa: S102 - 只执行 setup.py 中提取的纯 shape 补齐函数
        compile(ast.Module(body=[helper], type_ignores=[]), str(SETUP_PATH), "exec"),
        namespace,
    )
    return namespace["_ensure_harness_memory_support"]


def test_disabled_memory_is_accepted_by_pinned_botocore() -> None:
    ctl = boto3.client(
        "bedrock-agentcore-control",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    _load_memory_support(ctl)()
    service_model = ctl.meta.service_model

    create_memory = service_model.operation_model(
        "CreateHarness"
    ).input_shape.members["memory"]
    update_memory = service_model.operation_model(
        "UpdateHarness"
    ).input_shape.members["memory"]
    validate_parameters({"disabled": {}}, create_memory)
    validate_parameters({"optionalValue": {"disabled": {}}}, update_memory)