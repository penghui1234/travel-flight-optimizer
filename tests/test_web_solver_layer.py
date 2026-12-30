# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""cyts-web what-if 试算依赖求解层可用性的固化测试。

回归背景：cyts-web 以 Lambda Web Adapter exec-wrapper 模式运行，Python
运行时初始化不执行，层解包目录 /opt/python 默认不在 gunicorn 进程的
sys.path 中；线上表现为 what-if 试算报「No module named 'ortools'」。
修复：run.sh 显式导出 PYTHONPATH；setup.py 给 cyts-web 同时挂求解依赖层。
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_SH = ROOT / "web" / "run.sh"
SETUP_PY = ROOT / "deploy" / "setup.py"


def _setup_web_body(setup_source: str) -> str:
    match = re.search(r"\ndef setup_web\(.*?\n(?=def |\Z)", setup_source, re.S)
    assert match, "setup.py 中未找到 setup_web 定义"
    return match.group(0)


def test_run_sh_exports_layer_path_before_gunicorn():
    """run.sh 必须在启动 gunicorn 前把 /opt/python 加进 PYTHONPATH。"""
    lines = RUN_SH.read_text(encoding="utf-8").splitlines()
    export_idx = next(
        (i for i, line in enumerate(lines) if line.startswith("export PYTHONPATH=")),
        None,
    )
    assert export_idx is not None, "run.sh 缺少 export PYTHONPATH"
    assert "/opt/python" in lines[export_idx]
    exec_idx = next(
        i for i, line in enumerate(lines) if line.startswith("exec python -m gunicorn")
    )
    assert export_idx < exec_idx, "PYTHONPATH 导出必须早于 gunicorn 启动"


def test_setup_web_attaches_solver_layer():
    """setup_web 创建/更新 cyts-web 时必须同时挂求解依赖层与 Adapter 层。"""
    body = _setup_web_body(SETUP_PY.read_text(encoding="utf-8"))
    assert "WEB_ADAPTER_LAYER, web_solver_layer" in body, (
        "setup_web 的 Layers 未包含求解依赖层，全量部署会把层从 cyts-web 上剥掉"
    )


def test_setup_web_solver_layer_has_fallback_resolution():
    """求解层 ARN 解析：全局变量 → config.json 记录 → 已发布兼容层。"""
    source = SETUP_PY.read_text(encoding="utf-8")
    match = re.search(r"\ndef _resolve_web_solver_layer\(.*?\n(?=def |\Z)", source, re.S)
    assert match, "setup.py 缺少 _resolve_web_solver_layer"
    body = match.group(0)
    assert "_load_saved_solver_layer()" in body
    assert "_find_compatible_solver_layer()" in body
