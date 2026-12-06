"""暖屿 · 自建账号（手机号 + 验证码 / 手机号 + 密码）

为什么不用原来的 WorkBuddy 云登录：
    那个云服务端点没把发布域名加进 CORS 白名单，线上预检返回 403，
    短信与微信登录在浏览器这一层就被拦下（Failed to fetch），代码侧无法绕开。

本模块只依赖标准库：
    · 账号表 data/auth/users.json        —— 原子写（tmp → os.replace）
    · 历史   data/auth/history/<uid>.jsonl —— 追加 + 超限裁剪
    · 密钥   data/auth/secret.key（0600） 或环境变量 AUTH_SECRET
    · 登录态 wy_auth cookie：HMAC-SHA256 签名，无状态、不落表

挂载方式（server.py）：
    class Handler(auth.AuthMixin, family.FamilyMixin, gate.GateMixin, web.Handler): ...
    MRO 顺序 = auth → family → gate → web，未命中的路径原样交回。

验证码默认“演示模式”：AUTH_DEV_CODE=1 时接口会把验证码带回来给页面显示。
正式环境必须设 0（并接真短信），否则任何人知道手机号即可登录该账号。
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
DATA = HERE / "data" / "auth"
USERS_FILE = DATA / "users.json"
HIST_DIR = DATA / "history"
SECRET_FILE = DATA / "secret.key"
JUDGE_FILE = HERE / "config" / "judges.json"

COOKIE = "wy_auth"
COOKIE_MAX_AGE = 30 * 24 * 3600
# 知乎授权要整页跳出再跳回，回来时得把分享凭据还给地址栏，
# 否则用户手里的链接从此不再完整（线上网关只认 __wb_rsc cookie）。
SHARE_COOKIE = "wy_share"

CODE_TTL = 300          # 验证码有效期 5 分钟
CODE_COOLDOWN = 60      # 同一手机号重发冷却
CODE_MAX_TRIES = 5      # 错 5 次锁
CODE_LOCK_SEC = 900     # 锁 15 分钟
MAX_CODES = 2000

PW_ITERS = 200_000
PW_MIN, PW_MAX = 6, 72
PW_MAX_TRIES = 5
PW_LOCK_SEC = 900

MAX_USERS = 5000
MAX_HISTORY = 2000
KEEP_HISTORY = 1200

# v1.42：手机号账号的保留期。到期整个账号删掉，再登录就是新号。
PHONE_TTL_DAYS = 3
PHONE_TTL_SEC = PHONE_TTL_DAYS * 86400

ACCOUNT_TYPES = ("phone", "zhihu", "judge")

PHONE_RE = re.compile(r"^1\d{10}$")

_LOCK = threading.RLock()          # 账号表
_HLOCK = threading.Lock()          # 历史文件
_CLOCK = threading.Lock()          # 验证码表
_PLOCK = threading.Lock()          # 密码失败计数

_USERS: Optional[Dict[str, Any]] = None
_CODES: Dict[str, Dict[str, Any]] = {}
_PW_FAILS: Dict[str, Dict[str, Any]] = {}
_IP_HITS: Dict[str, List[float]] = {}
_STATS_CACHE: Dict[str, Any] = {}   # uid -> (算的时刻, 结果)，60s


# ---------------------------------------------------------------- 环境
def _load_env(path: Path) -> None:
    """极简 .env：只认 KEY=VALUE，不覆盖已有环境变量。

    必须自己读一次：nuanyu 的 _load_env 只在第一次 load_config()（第一个 /api/turn）
    时才执行，登录接口可能先到，那时 AUTH_DEV_CODE/AUTH_SECRET 还读不到。
    """
    if not path.exists():
        return
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except Exception:  # noqa: BLE001
        pass


_load_env(HERE / "nuanyu" / ".env")


def dev_code_enabled() -> bool:
    return (os.environ.get("AUTH_DEV_CODE") or "").strip() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- 评委通道
# 为什么放在 config 里而不是环境变量：评委是「临时开、赛后就关」的东西，
# 改一个 json 就能生效，不用重发服务。每次登录现读，不缓存。
def judge_config() -> Dict[str, Any]:
    """读 config/judges.json。读不到就是没配，不猜、不兜底发号。

    返回 {accounts:[{account,password,password_hash,name,expires_at}], phones:[], expires_at, error}
    """
    out: Dict[str, Any] = {"accounts": [], "phones": [], "expires_at": 0, "error": ""}
    try:
        if not JUDGE_FILE.exists():
            out["error"] = "config/judges.json 不存在"
            return out
        d = json.loads(JUDGE_FILE.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"config/judges.json 读不了：{exc}"
        return out
    if not isinstance(d, dict):
        out["error"] = "config/judges.json 顶层要是对象"
        return out
    accs = d.get("accounts")
    if isinstance(accs, list):
        for a in accs:
            if not isinstance(a, dict):
                continue
            name = str(a.get("account") or "").strip()
            if not name:
                continue
            out["accounts"].append({
                "account": name,
                "password": str(a.get("password") or ""),
                "password_hash": str(a.get("password_hash") or ""),
                "name": str(a.get("name") or name),
                "expires_at": int(a.get("expires_at") or 0),
            })
    ph = d.get("phones")
    if isinstance(ph, list):
        out["phones"] = [str(x).strip() for x in ph if str(x).strip()]
    out["expires_at"] = int(d.get("expires_at") or 0)
    if not out["accounts"] and not out["phones"]:
        out["error"] = "评委账号表是空的"
    return out


def judge_phones() -> set:
    return set(judge_config().get("phones") or [])


def _judge_uid(account: str) -> str:
    """评委 uid 由账号名派生，固定不变：换个浏览器登录还是同一个号。"""
    return "u_j_" + hashlib.sha256(f"judge:{account.lower()}".encode("utf-8")).hexdigest()[:14]


def _secret() -> bytes:
    env = (os.environ.get("AUTH_SECRET") or "").strip()
    if env:
        return env.encode("utf-8")
    with _LOCK:
        try:
            if SECRET_FILE.exists() and SECRET_FILE.stat().st_size >= 32:
                return SECRET_FILE.read_bytes()
        except Exception:  # noqa: BLE001
            pass
        DATA.mkdir(parents=True, exist_ok=True)
        key = secrets.token_bytes(32)
        try:
            SECRET_FILE.write_bytes(key)
            os.chmod(SECRET_FILE, 0o600)
        except Exception:  # noqa: BLE001
            pass
        return key


# ---------------------------------------------------------------- 编解码
def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign_token(uid: str, ttl: int = COOKIE_MAX_AGE) -> str:
    exp = int(time.time()) + max(60, int(ttl))
    body = _b64e(json.dumps({"u": uid, "e": exp}, separators=(",", ":")).encode("utf-8"))
    mac = hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    return body + "." + mac


def verify_token(tok: str) -> Optional[str]:
    body, _, mac = (tok or "").partition(".")
    if not body or not mac:
        return None
    want = hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(mac, want):
        return None
    try:
        d = json.loads(_b64d(body).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if int(d.get("e") or 0) <= time.time():
        return None
    return str(d.get("u") or "") or None


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, PW_ITERS, dklen=32)
    return "pbkdf2_sha256${}${}${}".format(PW_ITERS, _b64e(salt), _b64e(dk))


def check_password(pw: str, stored: str) -> bool:
    try:
        algo, iters, salt, want = str(stored).split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", pw.encode("utf-8"), _b64d(salt), int(iters), dklen=32
        )
        return hmac.compare_digest(dk, _b64d(want))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 账号表
def _blank() -> Dict[str, Any]:
    return {"schema": "warmisle-users/1", "rev": 0, "users": {}, "phones": {},
            "oauth": {"zhihu": {}}}


def load_users() -> Dict[str, Any]:
    global _USERS
    with _LOCK:
        if _USERS is not None:
            return _USERS
        if USERS_FILE.exists():
            try:
                d = json.loads(USERS_FILE.read_text(encoding="utf-8"))
                if isinstance(d, dict) and isinstance(d.get("users"), dict):
                    d.setdefault("phones", {})
                    d.setdefault("rev", 0)
                    # v1.33：老账号表没有 oauth 索引，读的时候补上，不要求迁移脚本
                    if not isinstance(d.get("oauth"), dict):
                        d["oauth"] = {}
                    d["oauth"].setdefault("zhihu", {})
                    _USERS = d
                    return _USERS
            except Exception:  # noqa: BLE001
                pass
        _USERS = _blank()
        return _USERS


def save_users(d: Dict[str, Any]) -> None:
    global _USERS
    with _LOCK:
        d["rev"] = int(d.get("rev") or 0) + 1
        _USERS = d
        try:
            DATA.mkdir(parents=True, exist_ok=True)
            tmp = USERS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, USERS_FILE)
        except Exception as exc:  # noqa: BLE001
            print(f"[auth] 账号表落盘失败：{exc}", file=sys.stderr)


def get_user(uid: str) -> Optional[Dict[str, Any]]:
    return load_users().get("users", {}).get(uid or "")


def user_view(u: Dict[str, Any]) -> Dict[str, Any]:
    p = str(u.get("phone") or "")
    masked = (p[:3] + "****" + p[-4:]) if len(p) == 11 else ""
    nick = str(u.get("name") or "")
    view = {
        "id": u.get("uid"),
        # phone_masked 保留老字段，前端多处还在读；知乎账号这里是空串
        "phone_masked": masked,
        # v1.33：头像位上显示的人名。手机号账号仍是掩码，知乎账号是昵称
        "display_name": nick or masked or "已登录",
        "nickname": nick,
        "avatar": str(u.get("avatar") or ""),
        "provider": str(u.get("provider") or ("phone" if p else "")),
        "has_phone": bool(p),
        "has_password": bool(u.get("pw")),
        "created": int(u.get("created") or 0),
    }
    # v1.42：account_type / quota / retention。前端只认这三个字段名，
    # 由 quota 模块统一算，这里不重复实现上限与保留期。
    try:
        import quota as _quota

        view.update(_quota.for_view(u))
    except Exception as exc:  # noqa: BLE001
        print(f"[auth] 额度字段计算失败：{exc}", file=sys.stderr)
    return view


def find_or_create_oauth(provider: str, open_id: str, nickname: str = "",
                         avatar: str = "") -> tuple:
    """知乎这类三方账号：按 open_id 找号，没有就建。

    uid 由 provider + open_id 派生，是确定的：同一个人从哪台设备登录都落到
    同一个号上，历史、家属绑定不会分叉。不存 access_token —— 只留显示要用的
    昵称和头像，换票拿到的令牌用完即弃。
    """
    provider = re.sub(r"[^a-z]", "", (provider or "").lower()) or "oauth"
    open_id = str(open_id or "").strip()
    if not open_id:
        raise RuntimeError("缺少三方账号标识")
    with _LOCK:
        d = load_users()
        idx = d["oauth"].setdefault(provider, {})
        uid = idx.get(open_id)
        if uid and uid in d["users"]:
            u = d["users"][uid]
            changed = False
            if nickname and u.get("name") != nickname:
                u["name"] = nickname
                changed = True
            if avatar and u.get("avatar") != avatar:
                u["avatar"] = avatar
                changed = True
            if changed:
                save_users(d)
            return u, False
        if len(d["users"]) >= MAX_USERS:
            raise RuntimeError("账号数量已达上限")
        uid = "u_" + hashlib.sha256(f"{provider}:{open_id}".encode("utf-8")).hexdigest()[:16]
        u = {
            "uid": uid,
            "phone": "",
            "pw": "",
            "created": int(time.time()),
            "pw_ts": 0,
            "provider": provider,
            "name": nickname or "",
            "avatar": avatar or "",
            # v1.42：知乎账号额度 50 条、记录长期保存，不参与 3 天清理
            "account_type": "zhihu" if provider == "zhihu" else "phone",
            "expires_at": 0,
            "oauth": {provider: {"id": open_id, "linked": int(time.time())}},
        }
        d["users"][uid] = u
        idx[open_id] = uid
        save_users(d)
        return u, True


def find_or_create(phone: str) -> tuple:
    """返回 (user, is_new)。不存在的手机号直接建号。

    v1.42：建号即写 3 天保留期。手机号在 config/judges.json 的 phones 里时，
    直接按评委待遇发（不限额度、永不过期）——比赛用的那两个号走这条路。
    """
    with _LOCK:
        d = load_users()
        uid = d["phones"].get(phone)
        if uid and uid in d["users"]:
            u = d["users"][uid]
            if phone in judge_phones() and u.get("account_type") != "judge":
                u["account_type"] = "judge"
                u["expires_at"] = 0
                u["warned_at"] = 0
                save_users(d)
            return u, False
        if len(d["users"]) >= MAX_USERS:
            raise RuntimeError("账号数量已达上限")
        now = int(time.time())
        is_judge = phone in judge_phones()
        uid = "u_" + secrets.token_hex(8)
        u = {
            "uid": uid, "phone": phone, "pw": "", "created": now, "pw_ts": 0,
            "provider": "judge" if is_judge else "phone",
            "account_type": "judge" if is_judge else "phone",
            "expires_at": 0 if is_judge else now + PHONE_TTL_SEC,
            "warned_at": 0,
        }
        d["users"][uid] = u
        d["phones"][phone] = uid
        save_users(d)
        return u, True


# ---------------------------------------------------------------- 历史
def history_path(uid: str) -> Path:
    return HIST_DIR / (re.sub(r"[^0-9A-Za-z_\-]", "", uid) + ".jsonl")


def append_history(uid: str, rows: List[Dict[str, Any]]) -> int:
    p = history_path(uid)
    clean = []
    for r in rows[:20]:
        role = "me" if str(r.get("role")) == "me" else "ai"
        text = str(r.get("text") or "")[:4000]
        if not text.strip():
            continue
        clean.append({"ts": int(time.time() * 1000), "role": role, "text": text,
                      "mode": str(r.get("mode") or "")[:40]})
    if not clean:
        return 0
    with _HLOCK:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                for r in clean:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            _trim_history(p)
        except Exception as exc:  # noqa: BLE001
            print(f"[auth] 历史落盘失败：{exc}", file=sys.stderr)
            return 0
    _STATS_CACHE.pop(uid, None)
    return len(clean)


def _read_lines(p: Path) -> List[str]:
    try:
        return p.read_text(encoding="utf-8").splitlines()
    except Exception:  # noqa: BLE001
        return []


def _trim_history(p: Path) -> None:
    try:
        size = p.stat().st_size
    except OSError:
        return
    if size <= 2 * 1024 * 1024:
        lines = _read_lines(p)
        if len(lines) <= MAX_HISTORY:
            return
    else:
        lines = _read_lines(p)
    keep = lines[-KEEP_HISTORY:]
    tmp = p.with_suffix(".tmp")
    tmp.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
    os.replace(tmp, p)


def read_history(uid: str, limit: int) -> List[Dict[str, Any]]:
    p = history_path(uid)
    if not p.exists():
        return []
    lines = _read_lines(p)[-limit:]
    out = []
    for ln in lines:
        try:
            d = json.loads(ln)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(d, dict) and d.get("text"):
            out.append({"role": d.get("role") or "ai", "text": d.get("text"),
                        "ts": d.get("ts") or 0, "mode": d.get("mode") or ""})
    return out


# ---------------------------------------------------------------- 真正的删除
def clear_history(uid: str) -> int:
    """清空这个账号的全部对话存档，返回删掉的行数。不删账号本身。"""
    p = history_path(uid)
    n = 0
    with _HLOCK:
        if p.exists():
            n = len(_read_lines(p))
            try:
                p.unlink()
            except OSError as exc:
                print(f"[auth] 历史删除失败：{exc}", file=sys.stderr)
                return 0
    _STATS_CACHE.pop(uid, None)
    return n


def delete_user(uid: str, purge_family: bool = True) -> bool:
    """永久删号：账号表 + 对话存档 + 家属绑定关系一起清掉。

    家属那边必须一起断，否则对方还能通过 bond 读到一个已经不存在的人的
    分享，等于删了留下一条活链。family 模块不存在时只清本模块自己的数据。

    purge_family=False 只用于「账号到期」这一条路径：那时家属端不该看到
    「查无此人」，而要看到「她已离开暖屿」，所以 bond 行由 family.mark_gone
    打了 tombstone 之后必须留着，不能被这里删掉。
    """
    with _LOCK:
        d = load_users()
        u = d.get("users", {}).pop(uid, None)
        if not u:
            return False
        phone = str(u.get("phone") or "")
        if phone and d.get("phones", {}).get(phone) == uid:
            d["phones"].pop(phone, None)
        # v1.33：三方账号索引也要断，否则删号后 open_id 还指向一个空号
        for _prov, _idx in (d.get("oauth") or {}).items():
            if isinstance(_idx, dict):
                for _oid, _ouid in list(_idx.items()):
                    if _ouid == uid:
                        _idx.pop(_oid, None)
        save_users(d)

    with _HLOCK:
        try:
            p = history_path(uid)
            if p.exists():
                p.unlink()
        except OSError as exc:  # noqa: BLE001
            print(f"[auth] 删号时清历史失败：{exc}", file=sys.stderr)

    _STATS_CACHE.pop(uid, None)

    if not purge_family:
        return True

    # 家属侧：她绑过的人、绑过她的人，全部断开
    try:
        import family as _family  # noqa: WPS433

        fn = getattr(_family, "purge_user", None)
        if callable(fn):
            fn(uid)
    except Exception as exc:  # noqa: BLE001
        print(f"[auth] 删号时清家属关系失败：{exc}", file=sys.stderr)
    return True


# ---------------------------------------------------------------- v1.42 存量迁移
def ensure_account_fields() -> Dict[str, int]:
    """给老账号补 account_type / expires_at，并把评委手机号提上来。

    保留期起算按「上线起算」：老号的 expires_at = max(created+3d, now+3d)。
    否则最早那几个 12 月 2 日建的测试号会在第一次清理时立刻消失——
    上线当天删数据，谁都会以为是 bug。

    幂等：只补缺失字段，跑多少次都一样。
    """
    now = int(time.time())
    jphones = judge_phones()
    added = promoted = 0
    with _LOCK:
        d = load_users()
        changed = False
        for uid, u in d.get("users", {}).items():
            phone = str(u.get("phone") or "")
            prov = str(u.get("provider") or "").strip().lower()
            if phone and phone in jphones:
                if u.get("account_type") != "judge" or int(u.get("expires_at") or 0):
                    u["account_type"] = "judge"
                    u["expires_at"] = 0
                    u["warned_at"] = 0
                    if not prov:
                        u["provider"] = "judge"
                    promoted += 1
                    changed = True
                continue
            if not u.get("account_type"):
                kind = "zhihu" if prov == "zhihu" else ("judge" if prov == "judge" else "phone")
                u["account_type"] = kind
                if kind == "phone":
                    born = int(u.get("created") or now)
                    u["expires_at"] = max(born + PHONE_TTL_SEC, now + PHONE_TTL_SEC)
                else:
                    u["expires_at"] = 0
                u.setdefault("warned_at", 0)
                added += 1
                changed = True
        if changed:
            save_users(d)
    if added or promoted:
        print(f"[auth] 账号字段迁移：补类型 {added} 个，提为评委 {promoted} 个", file=sys.stderr)
    return {"typed": added, "promoted": promoted}


def _stats_of(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """把历史条目折成今天页的四个数字。

    ts 存的是毫秒。夜里（22:00-06:00）按本地日历日去重——同一个凌晨说了十句，
    也只算一个夜晚。streak 从今天往回数；今天还没说话就从昨天起算，免得
    「零点过后还没开口」就把连续天数清零。
    """
    tz = datetime.datetime.now().astimezone().tzinfo
    talks = 0
    night_days = set()
    all_days = set()
    since = 0
    for m in items:
        try:
            ts = int(m.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if ts <= 0:
            continue
        dt = datetime.datetime.fromtimestamp(ts / 1000.0, tz)
        all_days.add(dt.date())
        if dt.hour >= 22 or dt.hour < 6:
            night_days.add(dt.date())
        if m.get("role") == "me":
            talks += 1
        if not since or ts < since:
            since = ts

    today = datetime.datetime.now(tz).date()
    streak = 0
    if all_days:
        d = today if today in all_days else today - datetime.timedelta(days=1)
        while d in all_days:
            streak += 1
            d -= datetime.timedelta(days=1)

    days = 0
    if since:
        d0 = datetime.datetime.fromtimestamp(since / 1000.0, tz).date()
        days = max(1, (today - d0).days + 1)

    return {"nights": len(night_days), "talks": talks,
            "streak": streak, "days": days, "since": since}


# ---------------------------------------------------------------- 验证码
def _purge_codes() -> None:
    now = time.time()
    for k in [k for k, v in _CODES.items() if v.get("exp", 0) < now - 600]:
        _CODES.pop(k, None)
    if len(_CODES) > MAX_CODES:
        for k, _ in sorted(_CODES.items(), key=lambda kv: kv[1].get("sent", 0))[: len(_CODES) - MAX_CODES]:
            _CODES.pop(k, None)


def issue_code(phone: str) -> Dict[str, Any]:
    now = time.time()
    with _CLOCK:
        _purge_codes()
        cur = _CODES.get(phone)
        if cur:
            wait = CODE_COOLDOWN - (now - float(cur.get("sent") or 0))
            if wait > 0:
                return {"ok": False, "code": 429, "error": "刚发过，等一会儿再试",
                        "retry_after": int(wait) + 1}
            if float(cur.get("lock_until") or 0) > now:
                return {"ok": False, "code": 423, "error": "试错太多次，稍后再试",
                        "retry_after": int(float(cur["lock_until"]) - now) + 1}
        code = "{:06d}".format(secrets.randbelow(1_000_000))
        _CODES[phone] = {"code": code, "exp": now + CODE_TTL, "sent": now,
                         "tries": 0, "lock_until": 0}
        return {"ok": True, "ttl": CODE_TTL, "cooldown": CODE_COOLDOWN}


def check_code(phone: str, code: str) -> Dict[str, Any]:
    now = time.time()
    with _CLOCK:
        cur = _CODES.get(phone)
        if not cur:
            return {"ok": False, "code": 401, "error": "先点一下获取验证码"}
        if float(cur.get("lock_until") or 0) > now:
            return {"ok": False, "code": 423, "error": "试错太多次，稍后再试",
                    "retry_after": int(float(cur["lock_until"]) - now) + 1}
        if float(cur.get("exp") or 0) < now:
            _CODES.pop(phone, None)
            return {"ok": False, "code": 410, "error": "验证码过期了，重新获取一个"}
        if str(code) != str(cur.get("code")):
            cur["tries"] = int(cur.get("tries") or 0) + 1
            left = CODE_MAX_TRIES - cur["tries"]
            if left <= 0:
                cur["lock_until"] = now + CODE_LOCK_SEC
                return {"ok": False, "code": 423, "error": "错太多次，15 分钟后再试",
                        "retry_after": CODE_LOCK_SEC}
            return {"ok": False, "code": 401, "error": f"验证码不对，还能试 {left} 次"}
        _CODES.pop(phone, None)
        return {"ok": True}


def _pw_guard(phone: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    with _PLOCK:
        cur = _PW_FAILS.get(phone)
        if cur and float(cur.get("lock_until") or 0) > now:
            return {"ok": False, "code": 423, "error": "密码错太多次，15 分钟后再试",
                    "retry_after": int(float(cur["lock_until"]) - now) + 1}
    return None


def _pw_fail(phone: str) -> None:
    with _PLOCK:
        cur = _PW_FAILS.setdefault(phone, {"n": 0, "lock_until": 0})
        cur["n"] = int(cur.get("n") or 0) + 1
        if cur["n"] >= PW_MAX_TRIES:
            cur["lock_until"] = time.time() + PW_LOCK_SEC
            cur["n"] = 0


def _pw_ok(phone: str) -> None:
    with _PLOCK:
        _PW_FAILS.pop(phone, None)


def _is_inner_ip(ip: str) -> bool:
    """对端地址是不是内网/回环——用来判断「前面有没有一层反向代理」。

    只影响「信不信 X-Forwarded-For」，不参与任何权限判断。
    解析不出来（如 "unknown"）一律当外网：宁可少信一个头，也不要多信。
    """
    try:
        addr = ipaddress.ip_address(str(ip).split("%")[0])
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local)


def ip_allowed(ip: str) -> bool:
    now = time.time()
    with _CLOCK:
        hits = [t for t in _IP_HITS.get(ip, []) if now - t < 3600]
        if len(hits) >= 10:
            _IP_HITS[ip] = hits
            return False
        hits.append(now)
        _IP_HITS[ip] = hits
        if len(_IP_HITS) > 5000:
            for k in list(_IP_HITS)[:1000]:
                _IP_HITS.pop(k, None)
    return True


# ---------------------------------------------------------------- HTTP 层
class AuthMixin:
    """账号与历史路由。命中即处理，未命中 super() 交给 family / web。"""

    # ---- 小工具
    def _auth_body(self) -> Dict[str, Any]:
        try:
            return self._body() or {}
        except Exception:  # noqa: BLE001
            return {}

    def _auth_json(self, code: int, obj: Dict[str, Any], cookies: Optional[List[str]] = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:  # noqa: BLE001
            pass

    def _auth_secure(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        return proto == "https"

    def _public_host(self) -> str:
        """对外域名。线上躲在反向代理后面，Host 是容器内网地址（3000-xxxx），
        直接拿它拼回调地址会让知乎把用户送回一个打不开的地方。
        所以先看代理给的 X-Forwarded-Host，再退回 Host。"""
        for k in ("X-Forwarded-Host", "X-Original-Host"):
            v = (self.headers.get(k) or "").split(",")[0].strip()
            if v:
                return v
        return (self.headers.get("Host") or "localhost").strip()

    def _cookie(self, value: str, max_age: int = COOKIE_MAX_AGE) -> str:
        parts = [f"{COOKIE}={value}", "Path=/", f"Max-Age={max_age}", "HttpOnly", "SameSite=Lax"]
        if self._auth_secure():
            parts.append("Secure")
        return "; ".join(parts)

    def _client_ip(self) -> str:
        """请求者的地址，用于发码/邀请码这类限流。

        v1.48：不再取 X-Forwarded-For 的**第一段**。
        ─────────────────────────────────────────────
        第一段是客户端自己写的：`curl -H "X-Forwarded-For: 1.2.3.4"`，
        每次换一个假 IP，10 次/小时的限制就形同虚设，手机号验证码可以无限刷。
        反向代理的做法是**在右边追加**真实对端，所以最后一段才是它看见的那一个。

        但也不能无条件信这个头：如果没有代理、攻击者直连，整个头都是他编的。
        所以先看 TCP 对端：对端是内网/回环地址（说明前面确实有一层代理）才读
        XFF 的最后一段；否则一律用对端地址。这样两种部署（直连 / 代理）都对。
        """
        peer = (self.client_address[0] if self.client_address else "") or ""
        if peer and _is_inner_ip(peer):
            xff = self.headers.get("X-Forwarded-For") or ""
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                return parts[-1]
        return peer or "?"

    def _uid(self) -> Optional[str]:
        try:
            tok = (self._cookies() or {}).get(COOKIE) or ""
        except Exception:  # noqa: BLE001
            tok = ""
        return verify_token(tok)

    def _authed_user(self) -> Optional[Dict[str, Any]]:
        uid = self._uid()
        if not uid:
            return None
        # v1.42 惰性到期：后台清理线程 10 分钟才扫一次，中间这段空档不能让
        # 过期账号继续说话。ensure_alive 里查到过期就当场清掉，当作没登录。
        try:
            import quota as _quota

            if not _quota.ensure_alive(uid):
                return None
        except Exception as exc:  # noqa: BLE001
            print(f"[auth] 惰性过期检查失败：{exc}", file=sys.stderr)
        return get_user(uid)

    # ---- 路由
    def do_GET(self):  # noqa: N802
        path = (self.path or "").split("?")[0]
        if path == "/api/auth/me":
            return self.api_me()
        if path == "/api/history":
            return self.api_history_get()
        if path == "/api/stats":
            return self.api_stats_get()
        if path == "/api/timeline":
            return self.api_timeline_get()
        if path == "/api/auth/zhihu/status":
            return self.api_zhihu_status()
        if path == "/api/auth/zhihu/start":
            return self.api_zhihu_start()
        if path == "/api/auth/zhihu/callback":
            return self.api_zhihu_callback()
        return super().do_GET()

    def do_POST(self):  # noqa: N802
        path = (self.path or "").split("?")[0]
        if path == "/api/auth/send-code":
            return self.api_send_code()
        if path == "/api/auth/login-code":
            return self.api_login_code()
        if path == "/api/auth/login-password":
            return self.api_login_password()
        if path == "/api/auth/set-password":
            return self.api_set_password()
        if path == "/api/auth/logout":
            return self.api_logout()
        if path == "/api/auth/judge/login":
            return self.api_judge_login()
        if path == "/api/history":
            return self.api_history_post()
        if path == "/api/history/clear":
            return self.api_history_clear()
        if path == "/api/account/delete":
            return self.api_account_delete()
        return super().do_POST()

    # ---- 知乎 OAuth（v1.33）
    # 为什么不用弹窗 iframe：知乎授权页禁止被嵌，只能用整页跳转。
    # 所以 start / callback 都是 302，前端只负责「点一下」和「回来看结果」。
    _NEXT_RE = re.compile(r"^#/[A-Za-z0-9_\-/]{0,120}$")

    def _redirect(self, location: str, cookies: Optional[List[str]] = None) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()

    def _query(self) -> Dict[str, str]:
        raw = (self.path or "").split("?", 1)[1] if "?" in (self.path or "") else ""
        out: Dict[str, str] = {}
        try:
            for k, v in urllib.parse.parse_qsl(raw, keep_blank_values=True):
                out.setdefault(k, v)
        except Exception:  # noqa: BLE001
            pass
        return out

    def _safe_next(self, raw: str) -> str:
        """只接受站内 hash 路由，别让人拿 next 做开放跳转。"""
        raw = str(raw or "").strip()
        return raw if self._NEXT_RE.match(raw) else ""

    def api_zhihu_status(self):
        import zhihu_oauth as zo

        cfg = zo.config()
        host = self._public_host()
        return self._auth_json(200, {
            "ok": True,
            "provider": "zhihu",
            "configured": cfg["configured"],
            "appIdTail": cfg["app_id"][-4:] if cfg["app_id"] else "",
            # 给运维对账用：这个值必须和知乎后台登记的回调地址逐字一致
            "redirectUri": zo.redirect_uri_for(host, self._auth_secure()),
            "hint": "" if cfg["configured"] else "还没填 ZHIHU_OAUTH_APP_ID / ZHIHU_OAUTH_APP_KEY",
        })

    def api_zhihu_start(self):
        import zhihu_oauth as zo

        q = self._query()
        nxt = self._safe_next(q.get("next") or "")
        # v1.45：把 sharecode 一起存住。知乎是整页跳转，回来时地址栏是我们
        # 自己拼的 "/?oauth=ok"，原来这里把分享凭据丢了 —— 用户从知乎回来，
        # 链接就不再完整，网关只认那条 __wb_rsc cookie，cookie 一失效整个
        # 页面就"能打开但全哑"。存一下，回来时原样还给地址栏。
        share = str(q.get("sharecode") or "").strip()
        if not zo.config()["configured"]:
            return self._redirect("/?oauth_err=unconfigured"
                                  + (f"&next={urllib.parse.quote(nxt)}" if nxt else "")
                                  + (f"&sharecode={urllib.parse.quote(share)}" if share else ""))
        host = self._public_host()
        ruri = zo.redirect_uri_for(host, self._auth_secure())
        url, state = zo.build_authorize_url(ruri)
        cookies = [
            f"{zo.STATE_COOKIE}={state}; Path=/; Max-Age={zo.STATE_TTL}; HttpOnly; SameSite=Lax"
            + ("; Secure" if self._auth_secure() else "")
        ]
        if nxt:
            # 知乎回调只回 authorization_code，不带我们的 next，只能自己存
            cookies.append(
                f"{zo.NEXT_COOKIE}={urllib.parse.quote(nxt)}; Path=/; Max-Age={zo.STATE_TTL}; "
                "HttpOnly; SameSite=Lax" + ("; Secure" if self._auth_secure() else "")
            )
        if share:
            cookies.append(
                f"{SHARE_COOKIE}={urllib.parse.quote(share)}; Path=/; Max-Age={zo.STATE_TTL}; "
                "HttpOnly; SameSite=Lax" + ("; Secure" if self._auth_secure() else "")
            )
        return self._redirect(url, cookies)

    def api_zhihu_callback(self):
        """知乎回调。成功种登录态再回首页，失败回首页带一个错误码。

        三个必须校验的东西：
            1. 这个浏览器发起过授权（state cookie 在、且服务端 pending 里有）；
            2. URL 里若带回 state，必须与 cookie 一致；
            3. code 只能兑换一次（zhihu_oauth 内部记账）。
        知乎目前不回传 state，第 1 条就是这里唯一能做的事 —— 没有它，别人把
        自己的 code 塞给受害者，受害者就会登进别人的账号。
        """
        import zhihu_oauth as zo

        q = self._query()
        try:
            ck = self._cookies() or {}
        except Exception:  # noqa: BLE001
            ck = {}
        # 知乎不会把 next 带回来，只能读 start 时种下的那个 cookie
        nxt = self._safe_next(urllib.parse.unquote(str(ck.get(zo.NEXT_COOKIE) or "")))
        # v1.45：分享凭据同理，回来要原样还给地址栏
        share = urllib.parse.unquote(str(ck.get(SHARE_COOKIE) or "")).strip()
        tail = (f"&next={urllib.parse.quote(nxt)}" if nxt else "") \
             + (f"&sharecode={urllib.parse.quote(share)}" if share else "")

        def bad(slug: str) -> None:
            self._redirect(f"/?oauth_err={slug}{tail}", [
                f"{zo.STATE_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax",
                f"{zo.NEXT_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax",
                f"{SHARE_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax",
            ])

        code = (q.get("authorization_code") or q.get("code") or "").strip()
        if not code:
            return bad("denied")          # 用户点了「拒绝授权」也会走到这里
        if not zo.config()["configured"]:
            return bad("unconfigured")

        state_c = str(ck.get(zo.STATE_COOKIE) or "").strip()
        state_q = str(q.get("state") or "").strip()
        if not state_c or (state_q and state_q != state_c):
            return bad("bad_state")
        if not zo.consume_state(state_c):
            return bad("bad_state")       # 过期或已经用过

        host = self._public_host()
        ruri = zo.redirect_uri_for(host, self._auth_secure())
        tok = ""
        try:
            tok = zo.exchange_code(code, ruri)
            info = zo.fetch_user(tok)
        except zo.ZhihuError as exc:
            print(f"[auth] 知乎登录失败：{exc.msg} {exc.detail}", file=sys.stderr)
            return bad("exchange")
        except Exception as exc:  # noqa: BLE001
            print(f"[auth] 知乎登录异常：{exc}", file=sys.stderr)
            return bad("exchange")
        finally:
            tok = ""   # 令牌只活到「拉到用户信息」为止，不落盘也不带出这个函数

        try:
            u, is_new = find_or_create_oauth("zhihu", info["open_id"], info["nickname"], info["avatar"])
        except RuntimeError as exc:
            print(f"[auth] 知乎建号失败：{exc}", file=sys.stderr)
            return bad("limit")

        print(f"[auth] 知乎登录成功 uid={u['uid']} new={int(is_new)}", file=sys.stderr)
        # 知乎也是登录，登录前那段游客对话同样不该跟进账号
        self._after_login()
        return self._redirect(f"/?oauth=ok{'&new=1' if is_new else ''}{tail}", [
            self._cookie(sign_token(u["uid"])),
            f"{zo.STATE_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax",
            f"{zo.NEXT_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax",
            f"{SHARE_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax",
        ])

    # ---- 接口
    def api_send_code(self):
        body = self._auth_body()
        phone = str(body.get("phone") or "").strip()
        if not PHONE_RE.match(phone):
            return self._auth_json(400, {"ok": False, "error": "手机号要 11 位，1 开头"})
        if not ip_allowed(self._client_ip()):
            return self._auth_json(429, {"ok": False, "error": "这个网络请求太频繁，等会儿再试",
                                         "retry_after": 600})
        try:
            is_new = phone not in load_users().get("phones", {})
        except Exception:  # noqa: BLE001
            is_new = True
        out = issue_code(phone)
        if not out.get("ok"):
            return self._auth_json(int(out.get("code") or 429), out)
        rec = _CODES.get(phone) or {}
        payload = {"ok": True, "ttl": CODE_TTL, "cooldown": CODE_COOLDOWN, "is_new": bool(is_new)}
        if dev_code_enabled():
            payload["demo_code"] = rec.get("code")
            print(f"[auth] 演示码 {phone[:3]}****{phone[-4:]} code={rec.get('code')}", file=sys.stderr)
        else:
            print(f"[auth] 验证码 {phone[:3]}****{phone[-4:]} code={rec.get('code')}", file=sys.stderr)
        return self._auth_json(200, payload)

    def api_login_code(self):
        body = self._auth_body()
        phone = str(body.get("phone") or "").strip()
        code = str(body.get("code") or "").strip()
        if not PHONE_RE.match(phone):
            return self._auth_json(400, {"ok": False, "error": "手机号不对"})
        if not re.match(r"^\d{6}$", code):
            return self._auth_json(400, {"ok": False, "error": "验证码是 6 位数字"})
        chk = check_code(phone, code)
        if not chk.get("ok"):
            return self._auth_json(int(chk.get("code") or 401), chk)
        try:
            u, is_new = find_or_create(phone)
        except RuntimeError as exc:
            return self._auth_json(503, {"ok": False, "error": str(exc)})
        tok = sign_token(u["uid"])
        return self._auth_json(200, {"ok": True, "is_new": is_new, "user": user_view(u)},
                               [self._cookie(tok)])

    def api_login_password(self):
        body = self._auth_body()
        phone = str(body.get("phone") or "").strip()
        pw = str(body.get("password") or "")
        if not PHONE_RE.match(phone):
            return self._auth_json(400, {"ok": False, "error": "手机号不对"})
        guard = _pw_guard(phone)
        if guard:
            return self._auth_json(423, guard)
        d = load_users()
        uid = d.get("phones", {}).get(phone)
        u = d.get("users", {}).get(uid) if uid else None
        if not u or not u.get("pw"):
            _pw_fail(phone)
            return self._auth_json(401, {"ok": False, "error": "这个号还没设过密码，先用验证码登录"})
        if not check_password(pw, u["pw"]):
            _pw_fail(phone)
            return self._auth_json(401, {"ok": False, "error": "密码不对"})
        _pw_ok(phone)
        return self._auth_json(200, {"ok": True, "user": user_view(u)},
                               self._login_cookies(u["uid"]))

    def api_set_password(self):
        u = self._authed_user()
        if not u:
            return self._auth_json(401, {"ok": False, "error": "先登录"})
        body = self._auth_body()
        pw = str(body.get("password") or "")
        n = len(pw.encode("utf-8"))
        if n < PW_MIN or n > PW_MAX:
            return self._auth_json(400, {"ok": False, "error": f"密码要 {PW_MIN}–{PW_MAX} 位"})
        if pw == str(u.get("phone") or ""):
            return self._auth_json(400, {"ok": False, "error": "密码别用手机号本身"})
        with _LOCK:
            d = load_users()
            rec = d["users"].get(u["uid"])
            if not rec:
                return self._auth_json(401, {"ok": False, "error": "账号没了，重新登录"})
            rec["pw"] = hash_password(pw)
            rec["pw_ts"] = int(time.time())
            save_users(d)
        return self._auth_json(200, {"ok": True, "has_password": True})

    def api_judge_login(self):
        """评委登录。账号密码来自 config/judges.json，不开放注册。

        为什么要 constant-time 比较：评委是无限额度的号，一旦被猜到就是
        公开链接上的无限调用。密码用 hmac.compare_digest，失败计数与手机号
        密码共用一套（5 次锁 15 分钟）。
        """
        body = self._auth_body()
        acc = str(body.get("account") or "").strip()
        pw = str(body.get("password") or "")
        if not acc or not pw:
            return self._auth_json(400, {"ok": False, "error": "账号和密码都要填"})

        cfg = judge_config()
        if cfg.get("error") and not cfg["accounts"]:
            return self._auth_json(503, {"ok": False, "error": "评委通道还没配置好"})
        gexp = int(cfg.get("expires_at") or 0)
        if gexp and gexp <= time.time():
            return self._auth_json(403, {"ok": False, "error": "评委通道已关闭"})

        guard = _pw_guard("judge:" + acc.lower())
        if guard:
            return self._auth_json(423, guard)

        hit = None
        for a in cfg["accounts"]:
            if hmac.compare_digest(a["account"].lower(), acc.lower()):
                hit = a
                break
        ok = False
        if hit:
            if int(hit.get("expires_at") or 0) and int(hit["expires_at"]) <= time.time():
                return self._auth_json(403, {"ok": False, "error": "这个评委账号已失效"})
            if hit.get("password_hash"):
                ok = check_password(pw, hit["password_hash"])
            else:
                ok = hmac.compare_digest(str(hit.get("password") or ""), pw)
        if not ok:
            _pw_fail("judge:" + acc.lower())
            return self._auth_json(401, {"ok": False, "error": "账号或密码不对"})
        _pw_ok("judge:" + acc.lower())

        uid = _judge_uid(hit["account"])
        with _LOCK:
            d = load_users()
            u = d["users"].get(uid)
            is_new = u is None
            if is_new:
                if len(d["users"]) >= MAX_USERS:
                    return self._auth_json(503, {"ok": False, "error": "账号数量已达上限"})
                u = {"uid": uid, "phone": "", "pw": "", "created": int(time.time()),
                     "pw_ts": 0, "judge": hit["account"]}
                d["users"][uid] = u
            u["provider"] = "judge"
            u["name"] = hit.get("name") or hit["account"]
            u["account_type"] = "judge"
            u["expires_at"] = 0
            u["warned_at"] = 0
            save_users(d)

        print(f"[auth] 评委登录 {hit['account']} uid={uid} new={int(is_new)}", file=sys.stderr)
        return self._auth_json(200, {"ok": True, "is_new": is_new, "user": user_view(u)},
                               self._login_cookies(u["uid"]))

    def _login_cookies(self, uid: str) -> List[str]:
        """登录成功要种的两个 cookie：先用掉游客槽位，再种签名。

        顺序有意义：`_after_login()` 里读的是"这次请求带来的旧 wy_sid"，
        必须在 `_session()` 之外提前执行，不能等到下次请求——下次请求的
        wy_sid 可能已经被浏览器换掉了。
        """
        self._after_login()
        return [self._cookie(sign_token(uid))]

    def _after_login(self) -> None:
        """登录成功后的收尾：丢掉登录前那个游客槽位。

        v1.43：先以游客说了几句，再登录，如果不清，那几句会直接进入新账号的
        上下文——对手机号账号来说等于"账号里凭空多了一段别人的话"，而它本该
        只有自己登录之后说的内容。丢弃之后前端会按本账号历史重建。
        """
        try:
            import web as _web  # noqa: WPS433

            _web.drop_session(self._cookies().get("wy_sid") or "")
        except Exception:  # noqa: BLE001
            pass

    def api_logout(self):
        """退出登录：账号态、对话上下文、浏览器会话三样一起断。

        v1.43 修的坑：以前只种一个空签名 cookie，前端把用户态抹了就算完，
        服务端那个带对话记忆的 orch 槽位原样留着。于是「退出→换个号登录」
        之后，新账号问一句「你知道我叫什么吗」，它会答上一个人的名字。
        界面看起来干净，上下文一点没走。

        现在做三件事，缺一不可：
          1. `forget_uid()` 丢掉这个账号的 orch 槽位 —— 上下文随退出一起走；
          2. `wy_sid` 种空值 —— 让这台浏览器不再指向任何旧槽位；
          3. 发一个新的 `wy_sid` —— 退出后是游客，游客也需要一个干净槽位，
             否则下一次说话又会捡起"刚才那个未登录会话"的残留。

        历史存档（data/auth/history/<uid>.jsonl）**不动**：那是账号数据，
        下次登录还要按它重建上下文。删它等于删聊天记录，跟「退出」不是一回事。
        """
        u = self._authed_user()
        uid = str((u or {}).get("uid") or "")
        if uid:
            try:
                import web as _web  # noqa: WPS433

                _web.forget_uid(uid)
            except Exception as exc:  # noqa: BLE001
                print(f"[auth] 退出时清会话槽位失败：{exc}", file=sys.stderr)
            print(f"[auth] 退出登录 uid={uid} 槽位已丢弃", file=sys.stderr)

        # 顺手丢掉游客槽位：退出后从"干净的一张白纸"开始
        try:
            import web as _web

            _web.drop_session(self._cookies().get("wy_sid") or "")
        except Exception:  # noqa: BLE001
            pass

        return self._auth_json(200, {"ok": True}, [
            self._cookie("", 0),
            f"wy_sid={secrets.token_hex(16)}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax",
        ])

    def api_me(self):
        u = self._authed_user()
        if not u:
            return self._auth_json(200, {"ok": True, "logged_in": False})
        return self._auth_json(200, {"ok": True, "logged_in": True, "user": user_view(u)})

    def api_history_get(self):
        u = self._authed_user()
        if not u:
            return self._auth_json(401, {"ok": False, "error": "先登录"})
        try:
            limit = int((self.path.split("limit=")[1].split("&")[0]) if "limit=" in self.path else 300)
        except Exception:  # noqa: BLE001
            limit = 300
        limit = max(1, min(500, limit))
        items = read_history(u["uid"], limit)
        return self._auth_json(200, {"ok": True, "count": len(items), "items": items})

    def api_stats_get(self):
        """今天页四个环。只读，不改历史。"""
        u = self._authed_user()
        if not u:
            return self._auth_json(200, {"ok": True, "logged_in": False, "nights": 0,
                                         "talks": 0, "streak": 0, "days": 0, "since": 0})
        uid = u["uid"]
        now = time.time()
        hit = _STATS_CACHE.get(uid)
        if hit and now - hit[0] < 60:
            return self._auth_json(200, hit[1])
        out = _stats_of(read_history(uid, 500))
        out.update({"ok": True, "logged_in": True})
        _STATS_CACHE[uid] = (now, out)
        return self._auth_json(200, out)

    def api_timeline_get(self):
        """档案时间线：按天折叠聊天存档，返回「一句总结 + 几句原话」。

        纯本地规则，不调模型（见 timeline.py）。每次打开现算，不落缓存——
        用户刚说完一句就切到档案，这里必须立刻反映出来。
        """
        u = self._authed_user()
        if not u:
            return self._auth_json(401, {"ok": False, "error": "先登录"})
        try:
            days = int((self.path.split("days=")[1].split("&")[0]) if "days=" in self.path else 14)
        except Exception:  # noqa: BLE001
            days = 14
        import timeline as tl

        out = tl.build(u["uid"], days)
        out["ok"] = True
        out["logged_in"] = True
        return self._auth_json(200, out)

    def api_history_post(self):
        u = self._authed_user()
        if not u:
            return self._auth_json(401, {"ok": False, "error": "先登录"})
        body = self._auth_body()
        msgs = body.get("messages")
        if not isinstance(msgs, list) or not msgs:
            return self._auth_json(400, {"ok": False, "error": "messages 要是数组"})
        saved = append_history(u["uid"], [m for m in msgs if isinstance(m, dict)])
        return self._auth_json(200, {"ok": True, "saved": saved})

    def api_history_clear(self):
        """清空全部对话存档。账号还在，只是历史清零。"""
        u = self._authed_user()
        if not u:
            return self._auth_json(401, {"ok": False, "error": "先登录"})
        n = clear_history(u["uid"])
        return self._auth_json(200, {"ok": True, "deleted": n})

    def api_account_delete(self):
        """永久删号。要求请求体带 confirm:"删除"，避免误触或跨站表单直接打进来。"""
        u = self._authed_user()
        if not u:
            return self._auth_json(401, {"ok": False, "error": "先登录"})
        body = self._auth_body()
        if str(body.get("confirm") or "") != "删除":
            return self._auth_json(
                400, {"ok": False, "error": '真的要删就在 confirm 里写「删除」'}
            )
        uid = u["uid"]
        gone = delete_user(uid)
        if not gone:
            return self._auth_json(404, {"ok": False, "error": "这个账号已经不在了"})
        # cookie 一并作废，否则下次请求还会带着一个指向空号的签名
        return self._auth_json(200, {"ok": True, "deleted": True}, [self._cookie("", 0)])
