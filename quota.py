"""暖屿 · 额度与账号生命周期（v1.42）

三件事，只做这三件：
    1. 扣额度 —— 每次 /api/turn 一句 = 一条，按账号类型给不同上限；
    2. 每日重置 —— 按东八区 0 点切日，不跑定时任务，换个 day 键就是新的一天；
    3. 到期清理 —— 手机号账号 3 天后整个删掉（含聊天记录与家属绑定内容）。

为什么额度落在 sqlite 而不是 users.json：
    users.json 每次保存都是全量重写 + 进程锁串行。扣额度是「每句话都要写」的
    高频动作，账号多了会把整张表反复序列化。sqlite 一条 UPSERT 就能既判定又
    自增，见 _CHARGE_SQL —— 判定和扣减在同一条语句里，并发双击也不会超发。

为什么不依赖系统时区：
    「每天 0 点重置」对中国用户只能是北京时间 0 点。容器现在是
    Asia/Shanghai，但换个镜像就不一定。这里固定 UTC+8，不读 TZ、不依赖 tzdata。

和 auth 的关系：
    auth 管「谁是谁」，这里管「谁还能说几句、什么时候该走」。
    两边互相 import 都放在函数内，避免模块级循环依赖。
"""

from __future__ import annotations

import datetime
import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Optional

HERE = Path(__file__).resolve().parent
DATA = HERE / "data" / "auth"
DB_PATH = DATA / "quota.db"

TZ = datetime.timezone(datetime.timedelta(hours=8))   # 北京时区，写死

# 每日上限。None = 不限（评委）。
KIND_LIMITS: Dict[str, Optional[int]] = {"phone": 10, "zhihu": 50, "judge": None}

# 保留策略。前端按这三个字段渲染额度卡。
KIND_RETENTION: Dict[str, Dict[str, Any]] = {
    "guest": {"kind": "none"},
    "phone": {"kind": "days", "days": 3},
    "zhihu": {"kind": "forever"},
    "judge": {"kind": "forever"},
}

PHONE_TTL_DAYS = 3
WARN_BEFORE_SEC = 24 * 3600      # 到期前 24 小时提醒两端
SWEEP_INTERVAL = 600             # 10 分钟扫一次
USAGE_KEEP_DAYS = 7              # usage 行只留 7 天（手机号账号本身只活 3 天）

# 一条语句同时完成「判定 + 扣减」：
#   · 首次说话 → INSERT，rowcount=1；
#   · 没到上限 → DO UPDATE 命中，rowcount=1；
#   · 到上限   → WHERE used < ? 不成立，DO UPDATE 被跳过，rowcount=0。
# 没有「先查后写」的窗口，所以不需要进程锁。
_CHARGE_SQL = (
    "INSERT INTO usage(uid, day, used) VALUES(?, ?, 1) "
    "ON CONFLICT(uid, day) DO UPDATE SET used = used + 1 WHERE used < ?"
)

_lock = threading.RLock()
_sweeper: Optional[threading.Thread] = None


# ---------------------------------------------------------------- 时间
def _now() -> float:
    return time.time()


def today_str() -> str:
    """东八区的今天，形如 2026-12-06。跨 0 点即换键，不需要重置任务。"""
    return datetime.datetime.now(TZ).strftime("%Y-%m-%d")


def reset_at() -> int:
    """下一个 0 点（东八区）的时间戳，交给前端显示「几点恢复」。"""
    now = datetime.datetime.now(TZ)
    nxt = (now + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(nxt.timestamp())


def _hours_left(expires_at: int) -> int:
    if not expires_at:
        return 0
    left = expires_at - _now()
    if left <= 0:
        return 0
    return int(-(-left // 3600))     # 向上取整：还有 20 分钟也说「1 小时」


# ---------------------------------------------------------------- 数据库
@contextmanager
def _conn():
    """短连接，用完就关（v1.48）。

    原来返回 `sqlite3.Connection`，而 `with conn as c` 只提交不关闭 ——
    每个请求漏一个 fd，服务跑久了 `too many open files`，还是那种查不出原因的
    「忽然谁都连不上」。改成 contextmanager 后 `with _conn() as c:` 的调用点
    一行都不用动，退出时一定 close（异常也关）。

    isolation_level=None 仍是自动提交，所以 close 之前不需要 commit；
    PRAGMA 放在 yield 之前，只对本连接生效。
    """
    DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB_PATH), timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=15000")
        yield c
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


def init_db() -> None:
    with _lock, _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS usage (
                uid  TEXT NOT NULL,
                day  TEXT NOT NULL,
                used INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (uid, day)
            );
            /* 删号/到期是不可逆动作，留一条流水便于事后对账（不含任何说话内容） */
            CREATE TABLE IF NOT EXISTS events (
                id     INTEGER PRIMARY KEY AUTOINCREMENT,
                uid    TEXT NOT NULL,
                kind   TEXT NOT NULL,
                at     TEXT NOT NULL,
                detail TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_usage_day ON usage(day);
            """
        )


# ---------------------------------------------------------------- 账号类型
def kind_of(u: Optional[Dict[str, Any]]) -> str:
    """账号记录 → guest / phone / zhihu / judge。

    优先读 account_type（migration 会补齐），读不到就按 provider/phone 猜，
    保证老账号表没有迁移脚本也能跑。
    """
    if not u:
        return "guest"
    t = str(u.get("account_type") or "").strip().lower()
    if t in KIND_LIMITS:
        return t
    prov = str(u.get("provider") or "").strip().lower()
    if prov == "judge":
        return "judge"
    if prov == "zhihu":
        return "zhihu"
    if u.get("phone"):
        return "phone"
    return "zhihu" if prov else "phone"


# ---------------------------------------------------------------- 扣减
def _read_used(c: sqlite3.Connection, uid: str, day: str) -> int:
    row = c.execute("SELECT used FROM usage WHERE uid=? AND day=?", (uid, day)).fetchone()
    return int(row["used"]) if row else 0


def charge(uid: str, kind: str) -> Dict[str, Any]:
    """扣一条。返回 {ok, used, left, reset_at, limit, kind}。

    ok=False 表示今天已经用满，调用方应当返回 429 而不是继续调模型。
    """
    limit = KIND_LIMITS.get(kind)
    if limit is None:
        # 评委不计量：不落 usage 行，也不占任何存储
        return {"ok": True, "kind": "unlimited", "limit": None, "used": 0,
                "left": None, "reset_at": 0}

    day = today_str()
    with _conn() as c:
        cur = c.execute(_CHARGE_SQL, (uid, day, int(limit)))
        ok = cur.rowcount == 1
        used = _read_used(c, uid, day)
    left = max(0, int(limit) - used)
    return {"ok": ok, "kind": "daily", "limit": int(limit), "used": used,
            "left": left, "reset_at": reset_at()}


def refund(uid: str) -> bool:
    """退一条。模型超时/内核报错时用，别让人白掉一次额度。"""
    if not uid:
        return False
    with _conn() as c:
        cur = c.execute(
            "UPDATE usage SET used = used - 1 WHERE uid=? AND day=? AND used > 0",
            (uid, today_str()),
        )
    return cur.rowcount == 1


def snapshot(uid: str, kind: str) -> Dict[str, Any]:
    """只读额度，给 /api/auth/me 和 /api/turn 回包用。不产生写入。"""
    limit = KIND_LIMITS.get(kind)
    if limit is None:
        return {"kind": "unlimited", "limit": None, "used": 0, "left": None, "reset_at": 0}
    with _conn() as c:
        used = _read_used(c, uid, today_str())
    return {"kind": "daily", "limit": int(limit), "used": used,
            "left": max(0, int(limit) - used), "reset_at": reset_at()}


def for_view(u: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """拼进 user_view 的三个字段。前端只认这三个，字段名不能改。"""
    kind = kind_of(u)
    uuid_ = str((u or {}).get("uid") or "")
    base = KIND_RETENTION.get(kind, {"kind": "none"})
    ret = dict(base)
    if base.get("kind") == "days":
        exp = int((u or {}).get("expires_at") or 0)
        ret["expires_at"] = exp
        ret["hours_left"] = _hours_left(exp)
    if kind == "guest":
        quota = {"kind": "none", "limit": 0, "used": 0, "left": 0, "reset_at": 0}
    else:
        quota = snapshot(uuid_, kind) if uuid_ else {"kind": "none", "limit": 0,
                                                     "used": 0, "left": 0, "reset_at": 0}
    return {"account_type": kind, "quota": quota, "retention": ret}


# ---------------------------------------------------------------- 生命周期
def _event(uid: str, kind: str, detail: str = "") -> None:
    try:
        with _conn() as c:
            c.execute(
                "INSERT INTO events(uid, kind, at, detail) VALUES(?,?,?,?)",
                (uid, kind, datetime.datetime.now(TZ).isoformat(timespec="seconds"), detail),
            )
    except Exception:  # noqa: BLE001
        pass


def ensure_alive(uid: str) -> bool:
    """这个号还在不在。已经到期的当场清掉再返回 False。

    为什么需要它：清理线程 10 分钟才扫一次。这中间有两个空档必须补：
      · 过期的她还在发消息（auth._authed_user 会调这里）；
      · 她已经不来了，但家属还在看她的档案（family_home 会调这里）。
    第二个空档最要命：家属看到的是一个已经该消失的人的分享。
    """
    import auth

    u = auth.get_user(uid)
    if not u:
        return False
    exp = int(u.get("expires_at") or 0)
    if exp and exp <= _now():
        expire_account(uid, "expired")
        return False
    return True


def expire_account(uid: str, reason: str = "expired") -> bool:
    """把到期账号清掉。顺序不能反：

        1. 先让家属端看见「已离开」（mark_gone 打 tombstone，删分享内容）；
        2. 再删账号与聊天存档。

    反过来的话，第 1 步和第 2 步之间家属端会读到一个空用户，显示成
    「查无此人」——那会被理解成自己被人踢了，不是「账号到期」。
    """
    import auth  # 函数内 import：避免 auth ↔ quota 模块级循环

    u = auth.get_user(uid)
    if not u:
        return False
    try:
        import family

        fn = getattr(family, "mark_gone", None)
        if callable(fn):
            fn(uid, reason)
    except Exception as exc:  # noqa: BLE001
        print(f"[quota] 到期时打家属标记失败：{exc}", file=sys.stderr)

    # purge_family=False：bond 行必须留着，那是家属端「她已离开」的唯一凭据
    ok = auth.delete_user(uid, purge_family=False)
    if ok:
        _event(uid, "expired", reason)
        print(f"[quota] 账号到期已清理 uid={uid} reason={reason}", file=sys.stderr)
    return ok


def sweep() -> Dict[str, int]:
    """扫一遍：到期清理 + 24 小时提醒标记 + usage 回收。"""
    import auth

    d = auth.load_users()
    now = _now()
    expired = warned = 0
    for uid, u in list(d.get("users", {}).items()):
        if kind_of(u) != "phone":
            continue
        exp = int(u.get("expires_at") or 0)
        if not exp:
            continue
        if exp <= now:
            if expire_account(uid, "expired"):
                expired += 1
            continue
        if exp - now <= WARN_BEFORE_SEC and not int(u.get("warned_at") or 0):
            with auth._LOCK:                     # noqa: SLF001 —— 同包内部，直接复用那把锁
                d2 = auth.load_users()
                rec = d2.get("users", {}).get(uid)
                if rec and not int(rec.get("warned_at") or 0):
                    rec["warned_at"] = int(now)
                    auth.save_users(d2)
                    warned += 1

    # usage 回收：只留最近 7 天
    cut = (datetime.datetime.now(TZ) - datetime.timedelta(days=USAGE_KEEP_DAYS)).strftime("%Y-%m-%d")
    try:
        with _conn() as c:
            c.execute("DELETE FROM usage WHERE day < ?", (cut,))
    except Exception:  # noqa: BLE001
        pass

    return {"expired": expired, "warned": warned}


def _loop() -> None:
    # 启动后先等 20 秒再扫，别和「服务刚起来」抢 IO
    time.sleep(20)
    while True:
        try:
            sweep()
        except Exception as exc:  # noqa: BLE001
            print(f"[quota] 清理线程出错：{exc}", file=sys.stderr)
        time.sleep(SWEEP_INTERVAL)


def start_sweeper() -> None:
    """后台清理线程。daemon=True：进程退出时不阻塞。"""
    global _sweeper
    if _sweeper is not None:
        return
    init_db()
    _sweeper = threading.Thread(target=_loop, name="quota-sweeper", daemon=True)
    _sweeper.start()
    print("[quota] 清理线程已启动（每 10 分钟一次）", flush=True)


# ---------------------------------------------------------------- 自查
if __name__ == "__main__":
    init_db()
    print("today =", today_str(), "reset_at =", reset_at())
    fake = "u_selftest"
    for i in range(12):
        r = charge(fake, "phone")
        print(i + 1, r["ok"], r["used"], r["left"])
    print("refund ->", refund(fake), snapshot(fake, "phone"))
