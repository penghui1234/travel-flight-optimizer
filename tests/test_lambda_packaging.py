"""Lambda 打包回归测试。

mcp_tools 在 Lambda 冷启动时导入的每个 pipeline 模块都必须进入 MCP
部署包；漏打任一模块都会让整条工作流以 ImportModuleError 失败。
"""
from __future__ import annotations

import ast
from pathlib import Path

from deploy.lambda_packaging import mcp_lambda_extra_files


ROOT = Path(__file__).resolve().parent.parent


def _mcp_direct_pipeline_imports() -> set[str]:
    """提取 lambda/mcp_tools.py 直接导入的 pipeline 模块名。"""
    source = (ROOT / "lambda" / "mcp_tools.py").read_text(encoding="utf-8")
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and (node.module == "pipeline" or node.module.startswith("pipeline."))
        ):
            modules.add(node.module)
    return modules


def test_mcp_lambda_packages_every_direct_pipeline_import() -> None:
    packaged = {path.resolve() for path in mcp_lambda_extra_files()}
    missing = []
    for module in sorted(_mcp_direct_pipeline_imports()):
        module_path = ROOT.joinpath(*module.split(".")).with_suffix(".py").resolve()
        if module_path not in packaged:
            missing.append(str(module_path.relative_to(ROOT)))
    assert not missing, f"MCP Lambda 打包清单缺少: {missing}"
