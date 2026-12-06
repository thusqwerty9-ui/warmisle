"""暖屿 · 知乎账号登录（OAuth 2.0 Authorization Code）

只做协议，不碰账号表 —— 建号/取号在 auth.find_or_create_oauth()，
因为账号表要加锁、要原子落盘，那摊事已经在 auth.py 里了。

知乎开放平台的实际协议（2026-05 线上实测，见开放平台 OAuth 文档）：

    授权页  GET  https://openapi.zhihu.com/authorize
                 ?redirect_uri=<urlencoded>&app_id=<app_id>&response_type=code
    回调    <redirect_uri>?authorization_code=<code>      ← 参数名不是 code
    换票    POST https://openapi.zhihu.com/access_token   （form-urlencoded）
                 app_id, app_key, grant_type=authorization_code, redirect_uri, code
    用户    GET  https://openapi.zhihu.com/user           （Authorization: Bearer <token>）

三个坑，代码里都绕开了：
    1. 回调参数叫 authorization_code，不是 RFC 6749 的 code。两个都收，优先前者。
    2. 回调**不回传 state**。所以 state 只能靠一次性 HttpOnly cookie + 服务端
       pending 表自校验：这个 code 必须由「发起过授权的这个浏览器」来兑换。
    3. 换票成功的业务码是 20000，不是 0；判断成功一律看有没有 access_token。

安全边界：
    · app_key 只在本进程里读环境变量，任何接口都不回显、不写日志、不下发前端。
    · access_token 换到后只在内存里活到「拉到用户信息」那一刻，不落盘。
      账号表里只留 hash_id（知乎的稳定身份）/ 昵称 / 头像，够显示，够认人。
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

AUTHORIZE_URL = "https://openapi.zhihu.com/authorize"
TOKEN_URL = "https://openapi.zhihu.com/access_token"
USER_URL = "https://openapi.zhihu.com/user"
TIMEOUT = 8.0
STATE_TTL = 600          # 授权页停留 10 分钟足够
USED_TTL = 3600          # code 防重放窗口

_LOCK = threading.Lock()
_PENDING: Dict[str, float] = {}     # state -> 发起时刻
_USED: Dict[str, float] = {}        # sha256(code) -> 用过时刻

STATE_COOKIE = "wy_oauth_state"
NEXT_COOKIE = "wy_oauth_next"      # 回来还要落在原来那一页，知乎不会帮我们带这个


# ---------------------------------------------------------------- 配置
def _env(*names: str) -> str:
    for n in names:
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return ""


def config() -> Dict[str, Any]:
    """每次现读环境变量：.env 可能比本模块晚加载，不能缓存。"""
    app_id = _env("ZHIHU_OAUTH_APP_ID", "ZHIHU_APP_ID")
    app_key = _env("ZHIHU_OAUTH_APP_KEY", "ZHIHU_APP_KEY")
    redirect = _env("ZHIHU_OAUTH_REDIRECT_URI", "ZHIHU_REDIRECT_URI")
    return {
        "app_id": app_id,
        "app_key": app_key,
        "redirect_uri": redirect,
        "configured": bool(app_id and app_key),
    }


def endpoint(name: str, default: str) -> str:
    """端点可覆盖：本地联调指到 mock，线上不设就走知乎正式域名。"""
    return _env(f"ZHIHU_OAUTH_{name}_URL") or default


def redirect_uri_for(host: str, secure: bool) -> str:
    """登记过的回调地址优先；没有就用当前请求的站点拼一个。

    知乎要求回调地址与后台登记值逐字一致，所以线上必须配
    ZHIHU_OAUTH_REDIRECT_URI，不能靠猜 Host。
    """
    cfg = config()
    if cfg["redirect_uri"]:
        return cfg["redirect_uri"]
    scheme = "https" if secure else "http"
    return f"{scheme}://{host}/api/auth/zhihu/callback"


# ---------------------------------------------------------------- 协议
def build_authorize_url(redirect_uri: str) -> Tuple[str, str]:
    """返回 (跳转地址, state)。state 交给调用方写 cookie。"""
    cfg = config()
    state = secrets.token_urlsafe(24)
    q = urllib.parse.urlencode({
        "redirect_uri": redirect_uri,
        "app_id": cfg["app_id"],
        "response_type": "code",
    })
    now = time.time()
    with _LOCK:
        _prune(now)
        _PENDING[state] = now
    return f"{endpoint('AUTHORIZE', AUTHORIZE_URL)}?{q}&state={urllib.parse.quote(state)}", state


def _prune(now: float) -> None:
    for k, ts in list(_PENDING.items()):
        if now - ts > STATE_TTL:
            _PENDING.pop(k, None)
    for k, ts in list(_USED.items()):
        if now - ts > USED_TTL:
            _USED.pop(k, None)


def consume_state(state: str) -> bool:
    """一次性消费 state。没有、过期、用过，都算失败。"""
    if not state:
        return False
    now = time.time()
    with _LOCK:
        _prune(now)
        ts = _PENDING.pop(state, None)
    return bool(ts) and (now - ts) <= STATE_TTL


def _seen_code(code: str) -> bool:
    """code 只能用一次。已经兑换过就直接拒，避免重放。"""
    import hashlib

    key = hashlib.sha256(code.encode("utf-8")).hexdigest()[:32]
    now = time.time()
    with _LOCK:
        _prune(now)
        if key in _USED:
            return True
        _USED[key] = now
    return False


class ZhihuError(Exception):
    def __init__(self, msg: str, detail: str = ""):
        super().__init__(msg)
        self.msg = msg
        self.detail = detail


def _post_form(url: str, form: Dict[str, str]) -> Dict[str, Any]:
    body = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read(64 * 1024)
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read(4096)
        except Exception:  # noqa: BLE001
            pass
        raise ZhihuError("换票被知乎拒绝", f"HTTP {exc.code} {raw[:400]!r}") from exc
    except Exception as exc:  # noqa: BLE001
        raise ZhihuError("连不上知乎，稍后再试", str(exc)) from exc
    return _json(raw, "换票")


def _get_json(url: str, token: str) -> Dict[str, Any]:
    req = urllib.request.Request(url, method="GET", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "warmisle/1.33 (+oauth)",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read(64 * 1024)
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read(4096)
        except Exception:  # noqa: BLE001
            pass
        raise ZhihuError("知乎没给用户信息", f"HTTP {exc.code} {raw[:400]!r}") from exc
    except Exception as exc:  # noqa: BLE001
        raise ZhihuError("连不上知乎，稍后再试", str(exc)) from exc
    return _json(raw, "用户信息")


def _json(raw: bytes, stage: str) -> Dict[str, Any]:
    try:
        d = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception as exc:  # noqa: BLE001
        raise ZhihuError(f"{stage}返回的不是 JSON", repr(raw[:300])) from exc
    if not isinstance(d, dict):
        raise ZhihuError(f"{stage}返回格式不对", repr(raw[:300]))
    return d


def exchange_code(code: str, redirect_uri: str) -> str:
    cfg = config()
    if not cfg["configured"]:
        raise ZhihuError("知乎登录还没配置", "缺 ZHIHU_OAUTH_APP_ID / ZHIHU_OAUTH_APP_KEY")
    if _seen_code(code):
        raise ZhihuError("这个授权码已经用过了", "重放")
    d = _post_form(endpoint("TOKEN", TOKEN_URL), {
        "app_id": cfg["app_id"],
        "app_key": cfg["app_key"],
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
        "code": code,
    })
    tok = str(d.get("access_token") or "").strip()
    if not tok:
        # 知乎的错误一律 HTTP 200 + {code, data}，20000 才是成功（实测）
        raise ZhihuError("知乎没发访问令牌",
                         f"code={d.get('code')} {d.get('data') or d.get('message') or ''}"
                         .strip()[:300])
    return tok


def _pick(d: Dict[str, Any], *names: str) -> str:
    for n in names:
        v = d.get(n)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def fetch_user(token: str) -> Dict[str, str]:
    """归一成 {open_id, nickname, avatar}。字段名按实测 + 常见变体都认。"""
    d = _get_json(endpoint("USER", USER_URL), token)
    # 有的版本包一层 data / user
    for wrap in ("data", "user", "result"):
        inner = d.get(wrap)
        if isinstance(inner, dict) and (_pick(inner, "hash_id", "id", "uid", "user_id")):
            d = inner
            break
    open_id = _pick(d, "hash_id", "uid", "id", "user_id")
    if not open_id:
        # 令牌无效时知乎同样回 HTTP 200 + {"code":20005,"data":"..."}，不是 401
        raise ZhihuError("知乎没返回可用的账号标识",
                         f"code={d.get('code')} {d.get('data') or d.get('message') or ''}".strip()[:300])
    nick = _pick(d, "name", "nickname", "user_name", "screen_name")
    avatar = _pick(d, "avatar_url", "avatar", "avatarUrl", "head_url")
    if not avatar:
        av = d.get("avatar")
        if isinstance(av, dict):
            avatar = _pick(av, "url", "src")
    return {"open_id": open_id, "nickname": nick or "知乎用户", "avatar": avatar}
