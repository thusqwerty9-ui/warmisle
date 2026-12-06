"""本地 mock 知乎开放平台 —— 只给自测用，线上不跑。

为什么要它：
    知乎 OAuth 的回调参数名、是否回传 state、业务码 20000 这些细节，光看文档
    不敢写死。先用 mock 把「start → 授权页 → 回调 → 换票 → 取用户 → 种 cookie」
    整条链路跑通，真拿到 app_id/app_key 之后只剩换域名这一步。

启动：
    MOCK_CODE=fixed-code-123 MOCK_PORT=8799 python3 tools/mock_zhihu.py

可选环境变量：
    MOCK_DENY=1        模拟用户点「拒绝授权」
    MOCK_STATE=1       模拟知乎把 state 原样带回来（线上实测是不带的）
    MOCK_CODE=xxx      固定授权码，方便测重放
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict

APP_ID = "mock-app"
APP_KEY = "mock-key"
TOKENS: set = set()
USER = {
    "hash_id": "zh_test_001",
    "name": "测试知乎用户",
    "avatar_url": "https://pic1.zhimg.com/v2-mock-avatar.jpg",
    "url_token": "test-zhihu-user",
}


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, obj: Dict[str, Any]) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/authorize":
            ruri = (q.get("redirect_uri") or [""])[0]
            if not ruri:
                return self._json(400, {"error": "missing redirect_uri"})
            if os.environ.get("MOCK_DENY") == "1":
                loc = ruri + "?" + urllib.parse.urlencode({"error": "access_denied"})
            else:
                code = os.environ.get("MOCK_CODE") or ("mockcode-" + os.urandom(6).hex())
                qs = {"authorization_code": code}
                if os.environ.get("MOCK_STATE") == "1" and q.get("state"):
                    qs["state"] = q["state"][0]
                loc = ruri + "?" + urllib.parse.urlencode(qs)
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if u.path == "/user":
            auth = self.headers.get("Authorization") or ""
            tok = auth[7:].strip() if auth.startswith("Bearer ") else ""
            if tok not in TOKENS:
                return self._json(401, {"code": 40100, "message": "invalid token"})
            return self._json(200, USER)
        return self._json(404, {"error": "not found", "path": u.path})

    def do_POST(self):  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8") if n else ""
        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        if u.path == "/access_token":
            if form.get("app_id") != APP_ID or form.get("app_key") != APP_KEY:
                return self._json(200, {"code": 40001, "message": "invalid app"})
            if form.get("grant_type") != "authorization_code" or not form.get("code"):
                return self._json(200, {"code": 40002, "message": "invalid request"})
            tok = "mock-at-" + os.urandom(8).hex()
            TOKENS.add(tok)
            return self._json(200, {"access_token": tok, "token_type": "Bearer",
                                    "expires_in": 3600, "code": 20000})
        return self._json(404, {"error": "not found", "path": u.path})

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[mock-zhihu] " + (fmt % args) + "\n")


def main() -> int:
    port = int(os.environ.get("MOCK_PORT") or 8799)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"[mock-zhihu] listening 127.0.0.1:{port}", file=sys.stderr, flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
