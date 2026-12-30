#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
# Lambda Web Adapter 启动脚本：在容器内拉起 Flask（gunicorn），监听 8000。
# Web Adapter 会把 Lambda 事件转成 HTTP 请求转发到这里。
# exec-wrapper 模式下 Python 运行时初始化不会执行，层解包目录 /opt/python
# 不在 sys.path 中，必须显式导出，否则 what-if 试算 import ortools 失败。
export PYTHONPATH="/opt/python${PYTHONPATH:+:$PYTHONPATH}"
exec python -m gunicorn -b 0.0.0.0:8000 -w 1 -t 120 app:app
