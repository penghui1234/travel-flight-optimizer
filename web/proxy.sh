#!/bin/bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
# 启动本地签名代理：浏览器经 http://localhost:8800 访问 IAM 鉴权的 Function URL。
# Function URL 从 deploy/config.json 读取（部署后自动写入）。
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export FUNCTION_URL="$(jq -r .web_url "$ROOT/deploy/config.json")"
echo "Function URL: $FUNCTION_URL"
python "$ROOT/web/proxy.py"
