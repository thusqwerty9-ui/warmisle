"""暖屿的网站服务：把 design/demo-helpy 那套界面接上真内核。

为什么不用 FastAPI：内核（warmisle/）是零第三方依赖的，这一层也保持零依赖。
一个文件、一条命令就能起，发布到沙箱时少一个「装依赖失败」的点。

路由：
    GET  /                  → warmisle.html（应用本体）
    GET  /<静态文件>         → design/demo-helpy 下的文件
    GET  /api/status        → 现在挂的是哪个内核
    POST /api/turn          → {text} → 回复 + 事件 + 卡片
    POST /api/reset         → 清空这一局
    POST /api/seed          → {kind:"day3"|"day6"}

会话隔离：cookie `wy_sid` 一个会话一个编排器实例。
和 Streamlit 版同一个坑——单例会让所有访客共用一个「产后第 N 天」。
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

HERE = Path(__file__).resolve().parent          # warmisle/
STATIC = HERE / "design" / "demo-helpy"
for p in (str(HERE),):
    if p not in sys.path:
        sys.path.insert(0, p)

# 线上沙箱无法设置 WARMISLE_ORCH，这里给默认值；本机仍可用环境变量覆盖。
os.environ.setdefault("WARMISLE_ORCH", "nuanyu_bridge:get_orchestrator")

from app import engine_adapter as A             # noqa: E402
from app.contract import card_blocks, card_meta, coerce  # noqa: E402

# v1.48：登录槽位和游客槽位分开记账。
# 原来只有一个 64 的池子，游客（不花任何成本、cookie 随便造）能把池子灌满，
# 淘汰逻辑再按 LRU 走，被挤掉的往往是聊了几轮、中间停顿超过 60 秒的登录用户。
# 分池之后，游客再闹也只在自己那 24 个里轮转，动不到登录用户的上下文。
MAX_USER_SESSIONS = 64     # 登录用户（按 uid）
MAX_GUEST_SESSIONS = 24    # 游客（按浏览器 cookie）
SESSION_IDLE_GRACE = 60    # 秒。这段时间内说过话的槽位，宁可超上限也不淘汰
MAX_SESSIONS_HARD = (MAX_USER_SESSIONS + MAX_GUEST_SESSIONS) * 3   # 全局兜底
SESSIONS: Dict[str, Dict[str, Any]] = {}
SESSIONS_LOCK = threading.Lock()

DEFAULT_SEED = "day6"   # 界面上顶栏写的就是「产后第 96 天」，状态要跟它一致
# /api/seed 只认这两个。原来是 `str(data.get("kind"))` 直通内核，
# 传什么由调用方决定；这个入口在公网上，不该让外部探测「内核支持什么」。
SEED_KINDS = ("day3", "day6")

# 一句话最多多少字（v1.48）。不是产品限制，是资源限制：
# 单条对话会进上下文、进历史 jsonl、进模型计费，没有上限时一条几万字的输入
# 能把一次调用的成本和延迟放大几十倍。2000 字 ≈ 一篇长信，够她说清楚。
MAX_TURN_CHARS = 2000


def _seed_orch(slot: Dict[str, Any]) -> None:
    try:
        slot["orch"].seed(DEFAULT_SEED)
    except Exception:  # noqa: BLE001
        pass


def _evict_locked(now: float, prefix: str, cap: int) -> None:
    """腾位置：按 LRU 淘汰 `prefix` 这一类，但**不动正在说话的人**。

    原来是 `SESSIONS.pop(next(iter(SESSIONS)))` —— 字典的插入顺序，
    也就是「最早建的」先被删。一个妈妈聊了半小时、正好是最早那个槽位，
    第 65 个人一进来，她的上下文连同「刚才说到哪」直接没了，下一句它就不认人。
    淘汰的判据应该是「最久没用」，而不是「建得最早」。

    规则：
      · 只看同一类（u: 登录 / g: 游客），游客闹不垮登录用户；
      · 60 秒内访问过的跳过——正在打字、正在等回复的人不该被踢；
      · 剩下的里面挑 last 最小的；
      · 如果这一类全都在 60 秒内，就不淘汰（长度暂时超过软上限）；
      · 全局涨到硬上限就没得选了，最久未用的必须走，防止无限增长。
    """
    while sum(1 for k in SESSIONS if k.startswith(prefix)) >= cap:
        victim = ""
        victim_at = float("inf")
        for k, s in SESSIONS.items():
            if not k.startswith(prefix):
                continue
            at = float(s.get("last") or 0.0)
            if now - at < SESSION_IDLE_GRACE:
                continue
            if at < victim_at:
                victim, victim_at = k, at
        if not victim:
            break
        SESSIONS.pop(victim, None)
    while len(SESSIONS) >= MAX_SESSIONS_HARD:
        oldest = min(SESSIONS, key=lambda k: float(SESSIONS[k].get("last") or 0.0))
        SESSIONS.pop(oldest, None)


def get_session(sid: Optional[str], uid: str = "") -> tuple:
    """取（或建）会话，返回 (sid, slot)。slot 里有 orch 和一把锁。

    v1.43：槽位必须归账号所有，不能归浏览器。
    ────────────────────────────────────────────
    原来只按 `wy_sid`（浏览器 cookie）分配，`orch` 里带着对话记忆，于是
    同一个浏览器换个账号登录，新账号问一句「你知道我叫什么吗」，它会答上
    一个人的名字——A 的上下文原封不动留给了 B。退出登录同样不清，因为
    `wy_sid` 没变。这是真串号，不只是界面残留。

    现在槽位名 = `u:{uid}`（已登录）或 `g:{sid}`（游客）。换号即换槽位，
    退出即换槽位，两件事都不需要额外"清理"动作，天然隔离。

    uid 由调用方传入，不在这里从 cookie 反推：`_authed_user()` 已经做了
    到期检查与惰性清理，这里再签一次 token 等于把同一套校验写两遍，迟早不一致。

    v1.48：每次命中刷新 `last`，淘汰按它做 LRU（见 _evict_locked）。
    """
    key = f"u:{uid}" if uid else f"g:{sid}"
    now = time.time()
    with SESSIONS_LOCK:
        slot = SESSIONS.get(key)
        if slot is not None:
            slot["last"] = now
            return str(slot.get("sid") or sid), slot
        if not sid:
            sid = secrets.token_hex(16)
        _evict_locked(now, "u:" if uid else "g:",
                      MAX_USER_SESSIONS if uid else MAX_GUEST_SESSIONS)
        slot = {"orch": A.new_orch(), "lock": threading.Lock(), "sid": sid,
                "uid": uid, "last": now}
        SESSIONS[key] = slot
    _seed_orch(slot)
    return sid, slot


def drop_session(sid: str) -> bool:
    """把这个浏览器会话的槽位丢掉（游客槽位）。

    登录时调用：登录成功之后不该还留着「刚才以游客身份说的那些话」。
    不传 uid 是因为此时要清的是未登录那一段，与账号无关。
    """
    if not sid:
        return False
    with SESSIONS_LOCK:
        return SESSIONS.pop(f"g:{sid}", None) is not None


def forget_uid(uid: str) -> bool:
    """账号退出/删号时丢掉它的槽位，下一次说话从干净状态开始。

    ui_extra 里可能存着这一轮的用户名、情绪、阶段等记忆，属于"账号数据"，
    退出时跟着走，才对得上「退出时同时退去聊天记录」这个要求。
    """
    if not uid:
        return False
    with SESSIONS_LOCK:
        return SESSIONS.pop(f"u:{uid}", None) is not None


# ---------------------------------------------------------------- 了解页入口
# 用户在对话里问到「挂什么科 / 留不留记录 / 多少钱 / 医保报不报」时，
# 回复末尾要追加一行「在『了解』里看完整版」。这里只做「有没有问到」的粗匹配，
# 不参与意图路由、不影响任何风险分级——路由和危机门在 nuanyu/app/core 里，别在这重叠。
_LEARN_CUES = (
    "挂什么科", "挂哪个科", "看什么科", "哪个科室", "什么科室", "挂哪科",
    "留不留", "留记录", "留病历", "病历", "记录会不会留", "会不会留",
    "多少钱", "要花多少", "花多少", "费用", "贵不贵", "挂号费",
    "医保", "报销", "能不能报", "能报吗",
)


def wants_learn_detail(text: str) -> bool:
    """问到就医流程/费用/记录/医保任一个话题，就该把「了解」那篇递给她。"""
    t = str(text or "")
    return any(cue in t for cue in _LEARN_CUES)


# 「了解」栏两个可展开条目的 id（warmisle.html 里 #k-doctor-visit / #k-never-told）
LEARN_DOCTOR = "k-doctor-visit"
LEARN_NEVER_TOLD = "k-never-told"

# 产前信息空白：没人提前告诉你的事（恶露 / 胀奶 / 盗汗 / 宫缩痛 / 情绪落差 / 侧切刀口）
_LEARN_NEVER_TOLD_CUES = (
    "没人跟我说", "没人告诉我", "没人提前", "没人讲", "不知道会", "以为是出血",
    "恶露", "还在流血", "一直流血", "流一个多月", "盗汗", "出汗湿透", "一直出汗",
    "胀奶", "硬得像石头", "下奶", "宫缩痛", "肚子一阵阵抽", "侧切", "刀口",
    "baby blues", "情绪落差", "莫名想哭",
)

# 自伤表达在场时，一律不挂「看完整版」这种往下引的入口——
# 那一刻屏幕上只该有号码和她现在能做的事，不该多一个链接。
# 这里单独列一遍、不复用 crisis 的判定，是因为关键词可能漏（见交付说明里的 P0），
# 宁可把这个入口压掉，也不能让它出现在一句「我想死」后面。
_SELFHARM_HOLD = (
    "想死", "去死", "死了算了", "自杀", "不想活", "活不下去", "不想醒来",
    "伤害自己", "伤害孩子", "结束生命", "了结自己", "割腕", "跳楼", "上吊",
)


def _selfharm_present(text: str) -> bool:
    t = str(text or "")
    return any(w in t for w in _SELFHARM_HOLD)


def learn_target(r, text: str) -> str:
    """回复末尾那句「在『了解』里看完整版」该指向哪一条。

    优先用内核给的 hint（它知道 T 分支、知道哪些模式该压制）；
    内核没给时用本层的粗匹配兜底——只影响入口显不显示，不参与任何风险判定。
    返回 "" 表示不挂入口。
    """
    if bool(r.crisis) or _selfharm_present(text):
        return ""
    hint = str(getattr(r, "learn_hint", "") or "").strip()
    if hint in (LEARN_DOCTOR, LEARN_NEVER_TOLD):
        return hint
    if hint:  # 内核给了别的值，一律当「有入口」，落到就医那篇
        return LEARN_DOCTOR
    t = str(text or "")
    if any(c in t for c in _LEARN_NEVER_TOLD_CUES):
        return LEARN_NEVER_TOLD
    if wants_learn_detail(t):
        return LEARN_DOCTOR
    return ""


def payload(r, text: str = "") -> Dict[str, Any]:
    fam = r.family_card
    med = r.medical_summary_card
    layers = [str(e.get("layer") or "?") for e in r.events if e.get("type") == "degrade"]
    return {
        "reply": r.text,
        "mode": r.mode,
        "mode_label": r.mode_label,
        "crisis": bool(r.crisis),
        "degraded": bool(r.degraded),
        "latency_ms": int(r.latency_ms or 0),
        # 代述文本与号码：队长后端专有，接口返回后原样展示，前端不改写
        "proxy_text": r.proxy_text or "",
        "helpline": r.helpline or {},
        # risk 只给调试面板用，前端**不展示分数**（口径红线：分级是内部用的）
        "risk": {},  # 分级仅供内部决策，分数/等级不出接口
        "events": r.events,
        "degrade_layers": layers,
        "family": {
            "blocks": [{"k": k, "v": v} for k, v in card_blocks(fam)],
            "meta": {k: v for k, v in card_meta(fam).items() if isinstance(v, (str, int, float))},
        } if fam else None,
        "medical": {
            "text": str((med or {}).get("text") or (med or {}).get("summary") or ""),
            "blocks": [{"k": k, "v": v} for k, v in card_blocks(med, kind="med")],
        } if med else None,
        # 对话里问到就医四件套 / 产前信息空白时，给「了解」条目 id（不是布尔值）。
        # 危机、家暴、自伤在场时一律为 ""：那一刻屏幕上只该有号码和她能做的事。
        "learn_hint": learn_target(r, text),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "WarmIsle/1.0"

    # 不想在控制台刷每条请求
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        """v1.48：日志里不留 query。

        前端为了过网关，每个请求都挂 `?sharecode=...`，原样打日志等于把
        访问凭据抄进 stderr，容器日志谁都能看。只保留 path，丢掉整段 query。
        """
        try:
            line = fmt % args
        except Exception:  # noqa: BLE001
            line = str(fmt)
        line = re.sub(r"\?[^\s\"]*", "", line)
        sys.stderr.write("[web] %s\n" % line)

    def end_headers(self) -> None:  # noqa: N802
        """所有响应统一补三个安全头（v1.48）。

        放在 end_headers 这一个出口上，auth / family / web 三条链路就都覆盖了，
        不用在每处 _json 里各写一遍（写三遍迟早漏一遍）。

        Referrer-Policy 是这里最要紧的一个：页面地址带 `?sharecode=...`，
        她点开一个外链（热线页、知乎、医院官网）时，浏览器默认会把完整
        来源地址塞进 Referer 送给对方 —— 等于把入口凭据沿途撒出去。
        """
        if not getattr(self, "_sec_headers_sent", False):
            self._sec_headers_sent = True
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    # ---------- 工具 ----------
    def _cookies(self) -> Dict[str, str]:
        raw = self.headers.get("Cookie") or ""
        out = {}
        for part in raw.split(";"):
            if "=" in part:
                k, _, v = part.partition("=")
                out[k.strip()] = v.strip()
        return out

    def _json(self, code: int, obj: Any, cookie: Any = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # v1.43：cookie 两种形态都从这里出去。
        #   会话 id        → 包成 wy_sid=<id>; Path=/; Max-Age=30天
        #   "wy_sid=..."   → 原样当作完整 Set-Cookie 值（退出时用它种空值清掉）
        if cookie:
            raw = str(cookie)
            if raw.startswith("wy_sid="):
                value = raw
            else:
                value = f"wy_sid={raw}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax"
            self.send_header("Set-Cookie", value)
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> Dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if n <= 0 or n > 1_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return {}

    def _session(self) -> tuple:
        """取会话槽位。v1.43 起槽位跟着**账号**走，不再跟着浏览器走。

        已登录 → `u:{uid}`；未登录 → `g:{sid}`。所以换账号、退出登录都会
        自然落到不同槽位，不会把上一个人的对话记忆带过来。

        uid 从 `_authed_user()` 取（它已处理到期检查），这里只做兜底：
        拿不到就按游客处理，绝不退化成"沿用上一个槽位"。
        """
        sid = self._cookies().get("wy_sid") or ""
        uid = ""
        try:
            u = self._authed_user()
            uid = str((u or {}).get("uid") or "")
        except Exception:  # noqa: BLE001
            uid = ""
        sid, slot = get_session(sid or None, uid)
        return sid, slot

    def _new_sid(self) -> str:
        """给一个全新的会话 id（登录时换号、退出时断开都要用）。"""
        return secrets.token_hex(16)

    # ---------- 路由 ----------
    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]

        if path == "/api/status":
            sid, slot = self._session()
            info = A.status(slot["orch"])
            self._json(200, {"ok": True, "kernel": info}, cookie=sid)
            return

        rel = "warmisle.html" if path in ("/", "") else path.lstrip("/")
        target = (STATIC / rel).resolve()
        try:
            target.relative_to(STATIC.resolve())
        except ValueError:
            self._json(404, {"error": "not found"})
            return
        if not target.is_file():
            self._json(404, {"error": "not found", "path": rel})
            return

        data = target.read_bytes()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        data = self._body()
        sid, slot = self._session()
        orch, lock = slot["orch"], slot["lock"]

        try:
            if path == "/api/turn":
                text = str(data.get("text") or "").strip()
                if not text:
                    self._json(400, {"error": "empty"}, cookie=sid)
                    return
                # v1.48：精确长度检查放在这里（闸口只按 Content-Length 粗筛）。
                # 返回 400 会触发 gate 的 wrapped 退额度，人不会白掉一条。
                if len(text) > MAX_TURN_CHARS:
                    self._json(400, {"error": "too_long", "limit": MAX_TURN_CHARS,
                                     "length": len(text),
                                     "hint": f"一次最多 {MAX_TURN_CHARS} 字，长了可以分两次说"},
                                cookie=sid)
                    return
                with lock:
                    raw, secs = A.call(orch, text)
                r = coerce(raw)
                if not r.latency_ms:
                    r.latency_ms = int(secs * 1000)
                out = payload(r, text)
                self._json(200, out, cookie=sid)
                return

            if path == "/api/context/replay":
                # v1.43：登录后按账号历史重建对话记忆。
                # 只写 memory，不调模型、不计额度、不追加存档 —— 这些消息本来
                # 就在 data/auth/history/<uid>.jsonl 里，再存一遍历史就翻倍了。
                # 必须登录：游客没有账号历史，也绝不允许把别人的对话灌进来。
                u = None
                try:
                    u = self._authed_user()
                except Exception:  # noqa: BLE001
                    u = None
                if not u:
                    self._json(401, {"ok": False, "error": "先登录"}, cookie=sid)
                    return
                msgs = data.get("messages")
                if not isinstance(msgs, list):
                    self._json(400, {"ok": False, "error": "messages 要是数组"}, cookie=sid)
                    return
                fn = getattr(orch, "replay", None)
                if not callable(fn):
                    self._json(200, {"ok": True, "replayed": 0,
                                     "note": "当前内核不支持回放"}, cookie=sid)
                    return
                with lock:
                    n = int(fn(msgs) or 0)
                self._json(200, {"ok": True, "replayed": n}, cookie=sid)
                return

            if path == "/api/session/reset":
                # v1.43：把当前槽位的对话记忆清干净，但**不换 sid**。
                # 用于「登录后同步历史」：清掉上下文再按账号历史重建，
                # 这样她说「记住我叫阿青」之后重新登录，暖屿还记得 —— 记的是
                # 账号存档，不是上一个浏览器会话。换号/退出的隔离由 _session()
                # 按 uid 分槽位保证，两者互补，谁也替不了谁。
                with lock:
                    orch.reset()
                    try:
                        orch.seed(DEFAULT_SEED)
                    except Exception:  # noqa: BLE001
                        pass
                self._json(200, {"ok": True}, cookie=sid)
                return

            if path == "/api/reset":
                with lock:
                    orch.reset()
                    try:
                        orch.seed(DEFAULT_SEED)
                    except Exception:  # noqa: BLE001
                        pass
                self._json(200, {"ok": True}, cookie=sid)
                return

            if path == "/api/daily":
                with lock:
                    fn = getattr(orch, "daily_question", None)
                    q = str(fn() if callable(fn) else "") or ""
                self._json(200, {"ok": bool(q), "question": q}, cookie=sid)
                return

            if path == "/api/seed":
                # v1.48：这个接口原来**完全不校验登录**。它会把当前槽位的
                # 对话状态整个重置成预置剧本（第 1 天 / 第 96 天），
                # 等于任何人都能替别人「翻到开头」。现在要求登录，
                # 且只接受白名单里的 kind。
                if not slot.get("uid"):
                    self._json(401, {"ok": False, "error": "login_required"}, cookie=sid)
                    return
                kind = str(data.get("kind") or DEFAULT_SEED)
                if kind not in SEED_KINDS:
                    self._json(400, {"ok": False, "error": "unknown_kind",
                                     "allowed": list(SEED_KINDS)}, cookie=sid)
                    return
                with lock:
                    orch.seed(kind)
                self._json(200, {"ok": True, "kind": kind,
                                 "note": orch.seed_note(kind)}, cookie=sid)
                return
        except Exception as exc:  # noqa: BLE001
            # v1.48：异常原文只进日志，不回给浏览器。
            # 原来直接把 `type(exc).__name__: exc` 塞进 error 字段，而前端多处会
            # 把 error 原样显示/弹出来 —— 里面常见绝对路径、SQL 片段、依赖版本，
            # 等于给探测的人免费画一张内部结构图。给一句人话 + 一个短 ref 对账。
            ref = secrets.token_hex(4)
            print(f"[web] {ref} {type(exc).__name__}: {exc}", file=sys.stderr)
            self._json(500, {"error": "服务刚才出了点岔子，稍后再试", "ref": ref}, cookie=sid)
            return

        self._json(404, {"error": "not found"}, cookie=sid)


def main() -> int:
    # 端口来源优先级：命令行 --port > 环境变量 PORT > 8616。
    # 线上发布平台通过 PORT 注入端口，且不会执行 start.sh（那里写死了 8616），
    # 所以这里必须优先认 PORT，否则平台探 3000、服务却在 8616，表现为 504。
    argv_port = ""
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--port" and i + 1 < len(argv):
            argv_port = argv[i + 1]
        elif a.startswith("--port="):
            argv_port = a.split("=", 1)[1]
    port = (argv_port or os.environ.get("PORT") or "8616").strip()
    if not port.isdigit():
        print(f"[web] PORT 不是整数：{port!r}", file=sys.stderr)
        return 2
    if not STATIC.is_dir():
        print(f"[web] 找不到界面目录：{STATIC}", file=sys.stderr)
        return 2

    info = A.status(A.new_orch())
    print(f"[web] kernel = {info['name']} · live={info['live']} · {info['note'] or 'ok'}", flush=True)
    print("[web] 模型 key：由真内核自行管理（nuanyu/.env，界面不回显）", flush=True)
    print(f"[web] listening on 0.0.0.0:{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", int(port)), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
