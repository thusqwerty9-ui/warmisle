"""暖屿 · 说话闸口（v1.42）

web.py 里的 /api/turn 是不校验登录的：游客拿 curl 直接打就能聊。
前端那道闸口（__nuanyuChatGate）只是不让他看见输入框，绕过去太容易。
这一层是真正的墙，也是唯一扣额度的地方。

为什么单独一层、而不是改 web.py：
    server.py 换 Handler 的套路已经跑了几个版本，web.py 一直是零改动。
    这里沿用同一条路：插在 family 之后、web 之前，只拦 POST /api/turn，
    其余路径原样 super() 交给 web。

两个必须小心的地方：
    1. 不能提前读 body。web.Handler.do_POST 自己要 self._body()，这里先读
       一次后面就读到空字符串了。闸口只看 path 和 cookie。
    2. 额度是「先扣后跑」。模型超时/内核抛错时 web 会回 500，人白掉一条。
       所以把实例的 self._json 包一层：见到 >=400 就退一条，只退一次。
       包装还顺带解决第二件事——200 时往回包里补最新的 quota，前端不用
       再拉一次 /api/auth/me 就能把「7 条」刷成「6 条」。
"""

from __future__ import annotations

import sys
from typing import Any, Dict, Optional

import quota

TURN_PATH = "/api/turn"

# v1.48：一句话的上限。真正判字数的是 web.py（按解码后的 text 数），
# 这里只按 Content-Length 粗筛，防止有人把几十 MB 的请求体灌进来白占一次
# 额度和内存。两个数必须一致 —— server.py 启动时会比对，不一致会打警告。
# 64 KB 的信封够装 2000 字中文（UTF-8 三字节，JSON 转义最多翻一倍）。
TURN_MAX_CHARS = 2000
TURN_MAX_BYTES = 64_000


class GateMixin:
    """只拦 POST /api/turn。其余请求直接交给下一层。"""

    def do_POST(self):  # noqa: N802
        path = (self.path or "").split("?")[0]
        if path != TURN_PATH:
            return super().do_POST()

        # 注意：这里不读 body
        # v1.48：先看信封。超了直接回 413，不读 body、不扣额度 ——
        # 否则一条刻意构造的巨长输入会先吃掉一次额度再去解析。
        try:
            clen = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            clen = 0
        if clen > TURN_MAX_BYTES:
            return self._auth_json(413, {
                "error": "too_long",
                "limit": TURN_MAX_CHARS,
                "hint": f"一次最多 {TURN_MAX_CHARS} 字，长了可以分两次说。",
            })

        u = self._authed_user()
        if not u:
            return self._auth_json(401, {
                "error": "login_required",
                "hint": "登录之后才能说话。循证指南和危机预案不用登录也能看。",
            })

        uid = str(u.get("uid") or "")
        kind = quota.kind_of(u)
        ch = quota.charge(uid, kind)
        if not ch.get("ok"):
            return self._auth_json(429, {
                "error": "quota_exceeded",
                "limit": ch.get("limit"),
                "used": ch.get("used"),
                "left": 0,
                "reset_at": ch.get("reset_at"),
                "quota": quota.snapshot(uid, kind),
                "message": f"今天的 {ch.get('limit')} 条用完了，0 点自动恢复",
            })

        charged = {"uid": uid, "kind": kind, "refunded": False}
        original = self._json

        def wrapped(code: int, obj: Any, cookie: Optional[str] = None) -> None:
            try:
                if code >= 400 and not charged["refunded"]:
                    # 请求没跑成，不该扣这一条
                    quota.refund(uid)
                    charged["refunded"] = True
                elif code == 200 and isinstance(obj, dict):
                    obj.setdefault("quota", quota.snapshot(uid, kind))
            except Exception as exc:  # noqa: BLE001
                print(f"[gate] 回包处理失败：{exc}", file=sys.stderr)
            return original(code, obj, cookie=cookie)

        self._json = wrapped      # 实例属性遮蔽类方法，只影响这一次请求
        try:
            return super().do_POST()
        finally:
            self._json = original
