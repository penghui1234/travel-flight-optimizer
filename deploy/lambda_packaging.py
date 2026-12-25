"""Lambda 打包清单。

独立于 deploy/setup.py 的 AWS 环境初始化，供部署脚本和回归测试共用。
"""
from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def mcp_lambda_extra_files() -> list[Path]:
    """返回 MCP Lambda 需要的 pipeline 文件。

    mcp_tools 直接导入这些模块；漏打任一文件都会在 Lambda 冷启动时
    ImportModuleError。tests/test_lambda_packaging.py 会按 mcp_tools 的
    直接导入逐项校验本清单。
    """
    spec_files = sorted((ROOT / "pipeline" / "specs").glob("*.py"))
    domain_files = sorted((ROOT / "pipeline" / "domains").glob("*.py"))
    return [
        ROOT / "pipeline" / "constraint_schema.py",
        ROOT / "pipeline" / "resource_schema.py",
        ROOT / "pipeline" / "itinerary.py",
        ROOT / "pipeline" / "person_semantics.py",
        ROOT / "pipeline" / "person_extraction.py",
        ROOT / "pipeline" / "execution.py",
        ROOT / "pipeline" / "preflight.py",
        ROOT / "pipeline" / "domain_pack.py",
        *spec_files,
        *domain_files,
    ]
