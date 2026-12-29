# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
本地签名代理：浏览器访问 http://localhost:8800，
代理自动用 AWS 凭证给每个请求做 SigV4 签名，转发到 IAM 鉴权的 Function URL。

用途：账户 SCP 禁止公开 Function URL（只能 AWS_IAM），但团队要用浏览器操作界面。
在本机（或一台有 AWS 凭证的跳板机）跑此代理即可。

用法：
    pip install boto3
    export FUNCTION_URL=https://xxxx.lambda-url.<region>.on.aws/
    python web/proxy.py            # 然后浏览器开 http://localhost:8800

安全注意（2026-12-30 审查建议-6）：本代理无认证且继承本机 AWS 凭证，
任何能访问该端口的人都能以你的身份调用后端。启动行默认绑 0.0.0.0
是为「浏览器在另一台机器、代理跑在跳板机」的场景；本机自用务必把
启动行改为 ("127.0.0.1", LISTEN_PORT)，切勿在不受信网络里绑 0.0.0.0。
"""
import http.server
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.endpoint import URLLib3Session


_CONFIG_PATH = Path(__file__).resolve().parent.parent / "deploy" / "config.json"


def _config_region():
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8")).get("region")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


REGION = os.environ.get("AWS_REGION") or os.environ.get("REGION") or _config_region()
if not REGION:
    raise RuntimeError("无法确定 AWS 区域，请设置 AWS_REGION 或准备 deploy/config.json")
FUNCTION_URL = os.environ["FUNCTION_URL"].rstrip("/")
LISTEN_PORT = int(os.environ.get("PROXY_PORT", "8800"))

_session = boto3.Session(region_name=REGION)
_origin_host = urlsplit(FUNCTION_URL).netloc
_http = URLLib3Session()


def _sign_and_forward(method, path, headers, body):
    """对目标 Function URL 请求做 SigV4 签名并转发，返回 (status, headers, body)。"""
    target = FUNCTION_URL + path
    creds = _session.get_credentials().get_frozen_credentials()

    # 只保留必要头；Host 必须是 Function URL 的域名（IAM 签名要求）
    fwd = {"Host": _origin_host}
    ctype = headers.get("Content-Type")
    if ctype:
        fwd["Content-Type"] = ctype

    payload = body if body is not None else b""
    aws_req = AWSRequest(method=method, url=target, data=payload, headers=fwd)
    SigV4Auth(creds, "lambda", REGION).add_auth(aws_req)

    # 必须用 botocore 自己的 sender 发送，保证发出的请求与签名完全一致
    resp = _http.send(aws_req.prepare())
    return resp.status_code, resp.headers, resp.content


class Handler(http.server.BaseHTTPRequestHandler):
    def _proxy(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else None
        status, headers, data = _sign_and_forward(
            self.command, self.path, self.headers, body)
        self.send_response(status)
        for k, v in headers.items():
            if k.lower() in ("content-length", "transfer-encoding", "connection"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _proxy

    def log_message(self, *a):
        pass  # 安静


if __name__ == "__main__":
    print(f"签名代理已启动： http://localhost:{LISTEN_PORT}")
    print(f"转发到（IAM 鉴权）： {FUNCTION_URL}")
    print("浏览器打开上面的 localhost 地址即可正常使用界面。Ctrl+C 退出。")
    # 绑 0.0.0.0 仅适用于跳板机场景；本机自用改 127.0.0.1（见模块 docstring）。
    http.server.HTTPServer(("0.0.0.0", LISTEN_PORT), Handler).serve_forever()
