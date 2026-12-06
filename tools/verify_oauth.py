"""知乎 OAuth 链路自测 —— 打本地服务 + 本地 mock，不碰线上、不碰真知乎。

覆盖六种情况：
    1. status 反映配置状态
    2. 正常授权：start → 授权页 → 回调 → 种 wy_auth → /api/auth/me 认人
    3. 同一 state 再回调一次：拒绝（state 一次性）
    4. 换新 state、拿旧 code 再兑一次：拒绝（code 一次性）
    5. 没有 state cookie 直接打回调：拒绝
    6. 已登录后 /api/auth/me 的显示名是昵称，不是空手机号

用法：
    BASE=http://127.0.0.1:3100 python3 tools/verify_oauth.py
"""

from __future__ import annotations

import json
import os
import sys

from urllib.parse import parse_qs, urlparse

import requests

BASE = os.environ.get("BASE") or "http://127.0.0.1:3100"
OK = []
BAD = []


def check(name: str, cond: bool, detail: str = "") -> None:
    (OK if cond else BAD).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   [{detail}]" if detail else ""))


def start(sess: requests.Session, nxt: str = "#/settings"):
    r = sess.get(f"{BASE}/api/auth/zhihu/start", params={"next": nxt}, allow_redirects=False)
    return r


def main() -> int:
    s = requests.Session()

    # 1. status
    st = s.get(f"{BASE}/api/auth/zhihu/status").json()
    check("status 报已配置", st.get("configured") is True, json.dumps(st, ensure_ascii=False))

    # 2. 正常授权
    r = start(s)
    check("start 返回 302", r.status_code == 302, str(r.status_code))
    loc = r.headers.get("Location") or ""
    check("start 跳到授权页", "/authorize" in loc, loc[:90])
    state_c = s.cookies.get("wy_oauth_state")
    check("start 种下 state cookie", bool(state_c), str(state_c)[:8])

    # 授权页自己 302 回我们的 callback（mock 用固定 code）
    r2 = s.get(loc, allow_redirects=False)
    loc2 = r2.headers.get("Location") or ""
    check("授权页跳回 callback", "/api/auth/zhihu/callback" in loc2, loc2[:110])
    qs2 = parse_qs(urlparse(loc2).query)
    code = (qs2.get("authorization_code") or qs2.get("code") or [""])[0]
    check("回调带回 authorization_code", bool(code), code)

    r3 = s.get(loc2, allow_redirects=False)
    back = r3.headers.get("Location") or ""
    check("回调回到站内 oauth=ok", back.startswith("/?oauth=ok"), back)
    check("回调种下 wy_auth", bool(s.cookies.get("wy_auth")))
    check("回跳保留了 next", "next=%23/settings" in back, back)

    me = s.get(f"{BASE}/api/auth/me").json()
    u = me.get("user") or {}
    check("/api/auth/me 已登录", me.get("logged_in") is True)
    check("显示名是知乎昵称", u.get("display_name") == "测试知乎用户", str(u.get("display_name")))
    check("provider=zhihu", u.get("provider") == "zhihu", str(u.get("provider")))
    check("has_phone=false", u.get("has_phone") is False, str(u.get("has_phone")))
    check("头像有值", bool(u.get("avatar")))

    uid = u.get("id")

    # 3. 同一 state 再来一次
    r4 = s.get(loc2, allow_redirects=False)
    check("state 复用被拒", "oauth_err=bad_state" in (r4.headers.get("Location") or ""),
          r4.headers.get("Location") or "")

    # 4. 新 state + 旧 code
    s2 = requests.Session()
    r5 = start(s2)
    loc_b = r5.headers.get("Location") or ""
    cb = f"{BASE}/api/auth/zhihu/callback?authorization_code={code}"
    r6 = s2.get(cb, allow_redirects=False)
    check("code 重放被拒", "oauth_err=exchange" in (r6.headers.get("Location") or ""),
          r6.headers.get("Location") or "")

    # 5. 无 cookie 直接打回调
    s3 = requests.Session()
    r7 = s3.get(cb, allow_redirects=False)
    check("无 state cookie 被拒", "oauth_err=bad_state" in (r7.headers.get("Location") or ""),
          r7.headers.get("Location") or "")

    # 6. 同一个知乎账号再登录，应该落到同一个 uid（幂等）
    s4 = requests.Session()
    r8 = start(s4)
    loc_c = r8.headers.get("Location") or ""
    r9 = s4.get(loc_c, allow_redirects=False)
    r10 = s4.get(r9.headers.get("Location") or "", allow_redirects=False)
    me2 = s4.get(f"{BASE}/api/auth/me").json()
    check("二次登录仍是同一个号", (me2.get("user") or {}).get("id") == uid,
          str((me2.get("user") or {}).get("id")))

    print(f"\n{len(OK)} passed / {len(BAD)} failed")
    if BAD:
        print("失败项：" + "、".join(BAD))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
