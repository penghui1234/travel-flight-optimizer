# -*- coding: utf-8 -*-
"""pytest 公共装置。

只负责一件事:把仓库根目录加入 sys.path,让测试可以导入
pipeline 包与 lambda/mcp_tools(lambda 目录名是 Python 关键字,
测试里用 importlib.import_module("lambda.mcp_tools") 导入)。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
