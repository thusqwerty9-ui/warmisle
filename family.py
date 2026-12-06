"""暖屿 · 家属端 / 产妇端「主动分享」模块（v4，并入主站）

与独立后端 v3 的差别（v3 是 family_service.py，独立 8620 端口、前端传 id）：

  1. **身份从 cookie 来**。v3 让前端在 body 里传 mother_id / family_id，知道别人
     的 id 就能读别人的分享——那是演示级的做法。并进主站后直接用 wy_auth
     的登录态，谁都不用传 id，服务端也拒收。
  2. **家属也是主站账号**。有手机号、有密码、能换设备。一个家属号同一时间只
     绑一位产妇（换绑先退出），一位产妇可以绑任意多个家属——这是「家属端可以
     有多个」真正的落法。
  3. **两份内容、两套开关**。日报是她自己填的（逐项选发哪几项）；概况是从她
     的聊天里提炼的（她确认才发）。两者都和「诉求」一样走草稿→确认→可撤回。
  4. **未绑定即空白**。家属端拿不到任何一位产妇的存在痕迹，连角色都不给。

安全边界（服务端写死，不改由前端控制）：
  * 家属只能读到「明确发给他本人」且「产妇已确认」且「未撤回」且「未暂停」的条目
  * 家属读到的是翻译后的委婉话；她的原话只存产妇端（除非她自己选择把某句原话发出去）
  * 不含 EPDS 分数 / 风险等级 / 自伤家暴预警——这些只留在产妇端和热线
  * 邀请码 6 位、30 分钟、一次性；同一个号每小时最多试 10 次
  * 解绑、撤回、暂停都由产妇端发起，家属端只有「退出」一个写操作

挂载（server.py）：
    class Handler(auth.AuthMixin, family.FamilyMixin, gate.GateMixin, web.Handler)

独立调试（无 cookie 时）：
    FAMILY_DEV_BODY_ID=1 python family.py --port 8620
  只有显式打开这个环境变量，才允许从 body 读 family_id/mother_id。

数据：data/family/family.db（SQLite，标准库，WAL）
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import auth  # noqa: E402

DATA = HERE / "data" / "family"
DB_PATH = DATA / "family.db"
PORT = int(os.environ.get("FAMILY_PORT") or os.environ.get("PORT") or "8620")

CODE_TTL_MIN = 30          # 邀请码有效期。老人要念、要登录，10 分钟不够用
CODE_LEN = 6
TRY_WINDOW = 3600          # 限试窗口：1 小时
TRY_MAX_UID = 10           # 同一个号 1 小时最多试 10 次
TRY_MAX_IP = 30            # 同一个 IP 1 小时最多试 30 次
MAX_BONDS = 12             # 一位产妇最多绑 12 个家属，防刷
MAX_OUTBOX = 100

DEV_BODY_ID = (os.environ.get("FAMILY_DEV_BODY_ID") or "").strip() in ("1", "true", "yes", "on")

# ---------------------------------------------------------------- 角色
ROLES: Dict[str, str] = {
    "husband": "丈夫",
    "mother_in_law": "婆婆",
    "parent": "自己的父母",
    "elder": "其他长辈",
    "friend": "朋友",
}

# 同一个 bind 关系，两头的叫法不一样：
#   产妇那边存的是「来人是谁」—— husband 就是我们说的「丈夫」；
#   家属自己登录后看到的应该是「我是谁」—— 他是她的丈夫，她是他的妻子。
# 直接复用 ROLES 会让家属端显示「丈夫 · 已绑定」，等于把他叫成她自己。
# 这张表只用于「当前查看者是家属本人」的接口，产妇端一律仍走 ROLES。
COUNTERPART_LABEL: Dict[str, str] = {
    "husband": "妻子",           # 他是丈夫，她是他的妻子
    "mother_in_law": "儿媳",     # 她是婆婆，对方是她的儿媳
    "parent": "女儿",            # 她是（女方的）父母，对方是女儿
    "elder": "晚辈",             # 长辈对晚辈
    "friend": "朋友",            # 平辈，两边一样
}


def label_for(role: str, viewer: str = "mother") -> str:
    """给称谓时永远先问「谁在看」。

    viewer="mother" —— 产妇看自己绑的家人，用 ROLES；
    viewer="family" —— 家属看自己绑的是谁，用 COUNTERPART_LABEL。
    """
    if viewer == "family":
        return COUNTERPART_LABEL.get(role) or ROLES.get(role, "家人")
    return ROLES.get(role, "家人")


def who_of(u: Dict[str, Any]) -> Dict[str, str]:
    """对方「怎么显示」。

    手机号账号给掩码 138****2881；知乎账号没有手机号，给昵称。
    v1.33 之前这里写死「（已注销）」—— 知乎登录的人一个手机号都没有，
    这个兜底会把活人显示成已注销账号，所以改成「昵称 → 掩码 → 已注销」。
    """
    p = str(u.get("phone") or "")
    masked = (p[:3] + "****" + p[-4:]) if len(p) == 11 else ""
    nick = str(u.get("name") or "")
    return {"name": nick, "phoneMasked": masked, "who": nick or masked or "（已注销）"}


# 家属视角下，他该怎么称呼产妇本人。front 端所有「她……」的句子用这个替换。
MOTHER_LABEL: Dict[str, str] = {
    "husband": "她",
    "mother_in_law": "儿媳",
    "parent": "女儿",
    "elder": "晚辈",
    "friend": "她",
}

# ---------------------------------------------------------------- 诉求库
# 产妇从这些里选，也可以自己写；自己写的按关键词归到最接近的一条。
# 每个诉求对每个角色有独立措辞——同一条「替我值夜奶」，给丈夫和给婆婆的话不一样。
NEEDS: Dict[str, Dict[str, Any]] = {
    "night_feed": {
        "label": "希望有人替我值一次夜奶，让我睡整觉",
        "keywords": ["夜奶", "睡整", "夜醒", "喂奶", "起夜"],
        "translations": {
            "husband": "今晚你来一次夜奶，让她连着睡四小时，别问她要不要。",
            "mother_in_law": "她这几天睡得少，你白天能搭把手就搭把手，别问她怎么带。",
            "parent": "她最近太累了，你来了帮着做点饭、搭把手，别一直问她。",
            "elder": "她最近休息不够，多体谅，少评价。",
            "friend": "她累得够呛，能帮就帮一把，别光劝。",
        },
    },
    "company": {
        "label": "想有人陪我说说话，别急着给办法",
        "keywords": ["陪", "说话", "聊天", "孤独", "没人听"],
        "translations": {
            "husband": "今晚手机放一边，陪她聊十分钟，先听她说完，别急着出主意。",
            "mother_in_law": "她想有人陪着说说话，你来了多坐坐，少问她怎么带娃。",
            "parent": "她想有人陪陪，多听她说，别急着教她该怎么做。",
            "elder": "她想有人陪着聊聊天，少点评就好。",
            "friend": "她想有人听她说说心里话，有空陪她聊聊。",
        },
    },
    "housework": {
        "label": "希望有人搭把手做家务，别什么都不做",
        "keywords": ["家务", "洗碗", "做饭", "打扫", "搭把手"],
        "translations": {
            "husband": "今晚碗你洗、地你拖，让她歇着，别等她开口。",
            "mother_in_law": "来了就做饭洗碗，让她歇会儿，别坐等她伺候。",
            "parent": "你来了搭把手做家务，别让她忙前忙后。",
            "elder": "多帮忙，少添乱。",
            "friend": "能帮忙就搭把手，别光坐着聊天。",
        },
    },
    "no_judge": {
        "label": "不想被评价怎么带孩子",
        "keywords": ["评价", "指责", "说教", "想太多", "怎么带"],
        "translations": {
            "husband": "她带娃的方式你别纠正，先夸一句她已经做得很好。",
            "mother_in_law": "她的带法你别评价，来了帮忙就好，别讲「我们那时候」。",
            "parent": "她怎么带都有自己的道理，你多帮少说。",
            "elder": "别评价她怎么带孩子，帮忙就好。",
            "friend": "她需要的是被认可，不是被指点。",
        },
    },
    "rest": {
        "label": "想安静补个觉，别一直问我",
        "keywords": ["安静", "补觉", "别问", "一个人待", "清净"],
        "translations": {
            "husband": "让她补个觉，这一两个小时家里你兜着，别叫她。",
            "mother_in_law": "她想睡会儿，你先替一下，别一直敲门问她。",
            "parent": "让她多睡会儿，别打扰，有事你先处理。",
            "elder": "她需要休息，别一直围着她问。",
            "friend": "她想安静会儿，别一直找她。",
        },
    },
    "listen": {
        "label": "有话想说，先听完别急着给建议",
        "keywords": ["听我说", "先听", "别建议", "理解", "我在"],
        "translations": {
            "husband": "她说话时你先听完，别急着给办法，说一句「我在」就行。",
            "mother_in_law": "她想说说心里话，你听着就好，别急着讲道理。",
            "parent": "多听她说，别急着教，她需要的是被听见。",
            "elder": "听她说完，少打断。",
            "friend": "她需要有人听，你多听着，别急着劝。",
        },
    },
    "low_mood": {
        "label": "最近情绪有点低，别再说「想开点」",
        "keywords": ["难过", "情绪", "低落", "想哭", "撑不住", "没意思"],
        "translations": {
            "husband": "她这几天情绪低，多陪着、少讲道理。她要是说撑不住，陪她打 12356。",
            "mother_in_law": "她最近心情不太好，你少说两句、多帮忙，别给她压力。",
            "parent": "她情绪有点低，多陪陪，别急着让她振作。",
            "elder": "她最近心情不好，别多问，帮忙就好。",
            "friend": "她有点撑不住，多陪她聊聊，别让她一个人扛。",
        },
    },
    "sleep_less": {
        "label": "最近睡不好",
        "keywords": ["睡不好", "失眠", "睡不着", "睡眠", "熬夜"],
        "translations": {
            "husband": "她这周睡得少，晚上你多顶一顶，让她多睡会儿。",
            "mother_in_law": "她最近没睡好，你来了多帮忙，少问她。",
            "parent": "她睡眠不够，你搭把手让她歇，别添乱。",
            "elder": "她休息不好，多体谅。",
            "friend": "她睡得少，能替就替一把。",
        },
    },
    "body_hurt": {
        "label": "身上还疼，没法像以前那样干活",
        "keywords": ["伤口", "腰疼", "腰酸", "疼", "涨奶"],
        "translations": {
            "husband": "她身上还疼，重的活你接过去，别让她抱太久。",
            "mother_in_law": "她伤口还没好利索，重的活别让她干。",
            "parent": "她身上还没恢复，多让她躺着。",
            "elder": "她身体还没复原，别让她太累。",
            "friend": "她身体还没恢复，别约她出门。",
        },
    },
}

GENERIC_FAMILY = "她有些话想让你知道：多陪陪她，少评价，能搭把手就搭把手。"

HOTLINES = [
    {"name": "心理援助热线", "tel": "12356"},
    {"name": "妇女维权热线", "tel": "12338"},
    {"name": "紧急情况", "tel": "110 / 120"},
]

# ---------------------------------------------------------------- 日报字段
DAILY_FIELDS: Dict[str, str] = {
    "sleep": "睡眠",
    "mood": "情绪",
    "body": "身体",
    "feed": "喂养",
    "note": "想说的话",
}

MOODS: Dict[str, str] = {
    "good": "还行",
    "flat": "有点低",
    "low": "很想哭",
    "hard": "撑不住",
}

BODY_PARTS: Dict[str, str] = {
    "wound": "伤口还疼",
    "back": "腰酸",
    "head": "头疼",
    "breast": "涨奶",
    "lochia": "恶露还没干净",
    "none": "没什么特别的",
}

FEEDS: Dict[str, str] = {
    "breast": "母乳",
    "mixed": "混合喂养",
    "formula": "奶粉",
}

# 她自己在「想说的话」里写到这些词时，给一句提示，但**不阻断发送**。
# 判断权归她：是她要把这句话说给家人听，不是系统在报警。
CRISIS_CUES = ("想死", "不想活", "活着没意思", "自杀", "伤害自己", "跳下去", "结束这一切")

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---------------------------------------------------------------- 数据库
_lock = threading.RLock()
_TRY: Dict[str, List[float]] = {}


@contextmanager
def _conn():
    """短连接，用完就关（v1.48，同 quota._conn）。

    `with sqlite3.Connection` 只提交不关闭，家属端每次轮询（feed / voices）
    都漏一个 fd。改 contextmanager 后调用点不用改，异常路径也会关。

    注意：这里 foreign_keys=ON 是连接级设置，新建连接必须再设一次，
    所以它留在 yield 之前，不能提到模块级。
    """
    DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB_PATH), timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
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
            CREATE TABLE IF NOT EXISTS invites (
                code       TEXT PRIMARY KEY,
                mother_id  TEXT NOT NULL,
                role       TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used       INTEGER NOT NULL DEFAULT 0
            );
            /* 一个家属号同一时间只绑一位产妇：family_id 唯一。
               要换绑先自己退出，避免「同时是两家人的家属」这种越权歧义。 */
            CREATE TABLE IF NOT EXISTS bonds (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                mother_id  TEXT NOT NULL,
                family_id  TEXT NOT NULL,
                role       TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(family_id)
            );
            CREATE TABLE IF NOT EXISTS prefs (
                mother_id  TEXT PRIMARY KEY,
                paused     INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS daily (
                mother_id   TEXT NOT NULL,
                day         TEXT NOT NULL,
                sleep_hours REAL,
                sleep_parts INTEGER,
                mood        TEXT,
                body_json   TEXT,
                feed        TEXT,
                feed_times  INTEGER,
                note        TEXT,
                updated_at  TEXT NOT NULL,
                PRIMARY KEY(mother_id, day)
            );
            CREATE TABLE IF NOT EXISTS shares (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                mother_id  TEXT NOT NULL,
                kind       TEXT NOT NULL,
                title      TEXT NOT NULL,
                status     TEXT NOT NULL DEFAULT 'draft',
                created_at TEXT NOT NULL,
                sent_at    TEXT
            );
            CREATE TABLE IF NOT EXISTS share_items (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                share_id INTEGER NOT NULL,
                bond_id  INTEGER NOT NULL,
                text     TEXT NOT NULL,
                UNIQUE(share_id, bond_id)
            );
            /* 家属自己清掉的条目：软删，只影响这位家属看到的列表。
               产妇端的发件箱、撤回状态一律不受影响——她发过什么，她那边照旧。 */
            CREATE TABLE IF NOT EXISTS family_hidden (
                bond_id   INTEGER NOT NULL,
                share_id  INTEGER NOT NULL,
                hidden_at TEXT NOT NULL,
                PRIMARY KEY(bond_id, share_id)
            );
            /* v1.46：她自己写给家人的话。
               单开一张表，不塞进 shares —— shares 是「已经发出去的记录」，
               有 status / sent_at，写进去就进了发件箱和家属可见范围。
               这里是还没发的草稿语料，混进去会污染发件箱逻辑。 */
            CREATE TABLE IF NOT EXISTS family_phrases (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                mother_id  TEXT NOT NULL,
                text       TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_bonds_mother ON bonds(mother_id);
            CREATE INDEX IF NOT EXISTS idx_shares_mother ON shares(mother_id, status);
            CREATE INDEX IF NOT EXISTS idx_items_bond ON share_items(bond_id);
            CREATE INDEX IF NOT EXISTS idx_phrase_mother ON family_phrases(mother_id);
            """
        )
        # 老库补列：CREATE TABLE IF NOT EXISTS 不会给已存在的表加字段，单独迁一次。
        cols = {r["name"] for r in c.execute("PRAGMA table_info(bonds)")}
        if "cleared_at" not in cols:
            c.execute("ALTER TABLE bonds ADD COLUMN cleared_at TEXT")
        # v1.42：账号到期（手机号 3 天）后，bond 行不删，打个墓碑让家属端
        # 看到「她已离开暖屿」。删干净会显示成「查无此人」，那会被理解成
        # 自己被人踢了，不是账号到期。
        if "gone_at" not in cols:
            c.execute("ALTER TABLE bonds ADD COLUMN gone_at TEXT")
        if "gone_reason" not in cols:
            c.execute("ALTER TABLE bonds ADD COLUMN gone_reason TEXT")


def _now() -> datetime:
    """本地时区的 aware 时间。

    存 UTC 也能跑，但「今天」是按她的本地日历算的：晚上 11 点发的分享，
    在 UTC 里已经是第二天，家属端就会显示成昨天的条目。统一用本地时区，
    落库的 ISO 串前 10 位就是她那里的日期。
    """
    return datetime.now().astimezone()


def _iso(dt: Optional[datetime] = None) -> str:
    return (dt or _now()).isoformat(timespec="seconds")


def _today() -> str:
    """按服务器本地时区算「今天」。产后日记的「今天」必须是她的今天。"""
    return datetime.now().astimezone().strftime("%Y-%m-%d")


# ================================================================ 产妇端
def _prefs(c: sqlite3.Connection, mother_id: str) -> Dict[str, Any]:
    row = c.execute("SELECT paused FROM prefs WHERE mother_id=?", (mother_id,)).fetchone()
    return {"paused": bool(row["paused"]) if row else False}


def set_paused(mother_id: str, paused: bool) -> Dict[str, Any]:
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO prefs(mother_id,paused,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(mother_id) DO UPDATE SET paused=excluded.paused, updated_at=excluded.updated_at",
            (mother_id, 1 if paused else 0, _iso()),
        )
    return {"paused": bool(paused),
            "hint": "已暂停，家属端现在什么都看不到" if paused else "已恢复分享"}


def create_invite(mother_id: str, role: str) -> Dict[str, Any]:
    role = role if role in ROLES else "friend"
    with _lock, _conn() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM bonds WHERE mother_id=?", (mother_id,)).fetchone()["n"]
        if n >= MAX_BONDS:
            return {"error": f"最多绑 {MAX_BONDS} 位家属，先解绑一位再加"}
        # 同一角色只留最新一个未用的码，旧的作废；不同角色各留各的
        c.execute("UPDATE invites SET used=1 WHERE mother_id=? AND role=? AND used=0",
                  (mother_id, role))
        while True:
            code = "".join(secrets.choice("23456789") for _ in range(CODE_LEN))
            if not c.execute("SELECT 1 FROM invites WHERE code=?", (code,)).fetchone():
                break
        created = _now()
        expires = created + timedelta(minutes=CODE_TTL_MIN)
        c.execute("INSERT INTO invites(code,mother_id,role,created_at,expires_at,used) VALUES(?,?,?,?,?,0)",
                  (code, mother_id, role, _iso(created), _iso(expires)))
    return {"code": code, "role": role, "roleLabel": ROLES[role],
            "expiresAt": _iso(expires), "expiresInMinutes": CODE_TTL_MIN}


def cancel_invite(mother_id: str, code: str) -> Dict[str, Any]:
    with _lock, _conn() as c:
        cur = c.execute("UPDATE invites SET used=1 WHERE code=? AND mother_id=? AND used=0",
                        ((code or "").strip(), mother_id))
    return {"canceled": cur.rowcount > 0}


def list_invites(mother_id: str) -> Dict[str, Any]:
    with _lock, _conn() as c:
        inv = [dict(r) for r in c.execute(
            "SELECT code,role,created_at,expires_at,used FROM invites "
            "WHERE mother_id=? ORDER BY created_at DESC LIMIT 12", (mother_id,))]
        bonds = [dict(r) for r in c.execute(
            "SELECT id,family_id,role,created_at,gone_at,gone_reason FROM bonds "
            "WHERE mother_id=? ORDER BY created_at DESC", (mother_id,))]
        prefs = _prefs(c, mother_id)

    now = _now()
    out_inv = []
    for r in inv:
        try:
            expired = datetime.fromisoformat(r["expires_at"]) < now
        except Exception:  # noqa: BLE001
            expired = True
        out_inv.append({
            "code": r["code"], "role": r["role"], "roleLabel": ROLES.get(r["role"], "家人"),
            "createdAt": r["created_at"], "expiresAt": r["expires_at"],
            "used": bool(r["used"]), "expired": expired,
            "usable": (not r["used"]) and (not expired),
        })

    out_bonds = []
    with _lock, _conn() as c2:
        for r in bonds:
            u = auth.get_user(r["family_id"]) or {}
            who = who_of(u)
            # 每位家属发过几条（sent 状态、且这一条确实发给了他）
            n_sent = c2.execute(
                "SELECT COUNT(DISTINCT s.id) FROM shares s "
                "JOIN share_items si ON si.share_id=s.id "
                "WHERE s.mother_id=? AND si.bond_id=? AND s.status='sent'",
                (mother_id, r["id"])).fetchone()[0]
            n_draft = c2.execute(
                "SELECT COUNT(DISTINCT s.id) FROM shares s "
                "JOIN share_items si ON si.share_id=s.id "
                "WHERE s.mother_id=? AND si.bond_id=? AND s.status='draft'",
                (mother_id, r["id"])).fetchone()[0]
            out_bonds.append({
                "id": r["id"], "role": r["role"], "roleLabel": ROLES.get(r["role"], "家人"),
                "createdAt": r["created_at"],
                **who,
                # v1.42：这位家人自己的账号到期了。她这边不该看到「查无此人」，
                # 而要看得出是「账号到期」而不是「他退出了」。
                "gone": bool(r.get("gone_at")),
                "goneAt": r.get("gone_at") or "",
                "sentCount": n_sent, "draftCount": n_draft,
            })
    return {"invites": out_inv, "bonds": out_bonds, "prefs": prefs,
            "boundCount": len(out_bonds)}


# ---------------------------------------------------------------- 档案页「可选话语」= 真实聊天记录
# 规则（产品定稿）：
#   1. 原句只取 history 里 role='me' 的句子，一个字都不改。
#   2. 汇总句按 NEEDS 的 keywords 命中真实原句，句子里嵌入她自己的原句片段，
#      不写任何她没说过的细节。命中不足两句不成条。
#   3. 都没有就返回空，前端显示「还没有可发的句子」——绝不拿示例句子兜底。
VOICE_MIN_LEN = 5          # 太短的多半是「嗯」「你好」「睡不好」，不当作可发的话
VOICE_MAX_ITEMS = 14       # 原句最多列这么多
VOICE_MAX_AGE_DAYS = 60    # 超过两个月的旧话不再往出发
_VOICE_GREET = {"你好", "在吗", "在不在", "嗯", "嗯嗯", "哦", "好", "好的", "谢谢", "谢谢了",
                "测试", "哈哈", "好的呢", "我", "啊", "呀", "喂", "hi", "hello", "在么"}
VOICE_SUM_MIN = 2          # 同一主题至少命中两句，才值得汇总成一行
# 口语主题表：只用来「归类她说过的话」，不生成任何新内容。
VOICE_TOPICS: Dict[str, Dict[str, Any]] = {
    "tired": {"label": "累", "keywords": ["累", "困", "睡", "熬夜", "半夜", "大半夜"]},
    "alone": {"label": "没人帮", "keywords": ["没人", "一个人", "帮我", "接受", "帮助", "孤单"]},
    "baby": {"label": "带孩子的难", "keywords": ["孩子", "哭", "哄", "喂", "抱"]},
    "body": {"label": "身体不舒服", "keywords": ["不舒服", "疼", "痛", "难受", "头晕"]},
    "partner": {"label": "他", "keywords": ["他", "老公", "丈夫", "婆婆"]},
    "sad": {"label": "情绪", "keywords": ["哭", "难过", "委屈", "烦", "崩溃", "不想"]},
}


def _voice_day(ts_ms: int) -> str:
    try:
        return datetime.fromtimestamp(int(ts_ms) / 1000).strftime("%m 月 %d 日").lstrip("0").replace(" 0", " ")
    except Exception:  # noqa: BLE001
        return ""


def _voice_clean(t: str) -> str:
    t = re.sub(r"\s+", " ", str(t or "")).strip()
    t = t.strip("「」\"' ")
    if t in _VOICE_GREET:
        return ""
    return t


def voices(mother_id: str) -> Dict[str, Any]:
    """把她的真实聊天记录整理成「可以发给家人的句子」。不生成、不编造。"""
    hist = [m for m in auth.read_history(mother_id, 500) if (m.get("role") == "me")]
    now_ms = int(time.time() * 1000)
    keep: List[Dict[str, Any]] = []
    seen = set()
    for m in reversed(hist):                      # 新的在前
        t = _voice_clean(m.get("text"))
        if len(t) < VOICE_MIN_LEN or t in _VOICE_GREET:
            continue
        if t in seen:
            continue
        ts = int(m.get("ts") or 0)
        if ts and (now_ms - ts) > VOICE_MAX_AGE_DAYS * 86400 * 1000:
            continue
        seen.add(t)
        keep.append({"text": t, "at": ts, "day": _voice_day(ts), "kind": "quote"})
        if len(keep) >= VOICE_MAX_ITEMS:
            break

    # 汇总：先用 NEEDS 的关键词在真实原句里数命中（这是「诉求」归类的原义），
    # 还不够时再用下面这张口语主题表——妈妈说话很少正好命中诉求词，
    # 但「睡不着」「帮不了我」这类说法一样是真情绪。两条都只用真实原句。
    summary: List[Dict[str, Any]] = []
    for key, need in NEEDS.items():
        hit = [x for x in keep if any(kw in x["text"] for kw in need["keywords"])]
        if len(hit) < VOICE_SUM_MIN:
            continue
        sample = hit[0]["text"]
        if len(sample) > 22:
            sample = sample[:22] + "…"
        summary.append({
            "text": "你这段时间提过 %d 次「%s」——%s" % (len(hit), need["label"].split("，")[0], sample),
            "at": hit[0]["at"], "day": hit[0]["day"], "kind": "summary",
            "needKey": key, "basis": len(hit), "sources": [x["text"] for x in hit[:3]],
        })
    for key, topic in VOICE_TOPICS.items():
        hit = [x for x in keep if any(kw in x["text"] for kw in topic["keywords"])]
        if len(hit) < VOICE_SUM_MIN:
            continue
        sample = hit[0]["text"]
        if len(sample) > 22:
            sample = sample[:22] + "…"
        summary.append({
            "text": "这段时间你有 %d 句话是关于「%s」的——%s" % (len(hit), topic["label"], sample),
            "at": hit[0]["at"], "day": hit[0]["day"], "kind": "summary",
            "needKey": "topic:" + key, "basis": len(hit), "sources": [x["text"] for x in hit[:3]],
        })
    summary.sort(key=lambda x: -x["basis"])

    return {
        "items": keep,
        "summary": summary,
        "talkCount": len(hist),
        "empty": not keep,
        "note": "这些都是你自己说过的话，原样取出来的；汇总句是按你提过的主题归的类。没有编造任何一句。",
    }


def bond_history(mother_id: str, bond_id: int, limit: int = 50) -> Dict[str, Any]:
    """某一位家属收到过什么。产妇端点开家属条目时看的就是这个。"""
    with _lock, _conn() as c:
        b = c.execute("SELECT id,role,created_at,family_id FROM bonds WHERE id=? AND mother_id=?",
                      (bond_id, mother_id)).fetchone()
        if not b:
            return {"error": "找不到这位家属"}
        rows = [dict(r) for r in c.execute(
            "SELECT s.id, s.kind, s.title, s.status, s.created_at, s.sent_at, si.text "
            "FROM shares s JOIN share_items si ON si.share_id=s.id "
            "WHERE s.mother_id=? AND si.bond_id=? ORDER BY s.id DESC LIMIT ?",
            (mother_id, bond_id, max(1, min(limit, 200))))]
    u = auth.get_user(b["family_id"]) or {}
    return {
        "bond": {"id": b["id"], "role": b["role"], "roleLabel": ROLES.get(b["role"], "家人"),
                 "createdAt": b["created_at"],
                 **who_of(u)},
        "items": [{"id": r["id"], "kind": r["kind"], "title": r["title"],
                   "status": r["status"], "at": r["sent_at"] or r["created_at"],
                   "text": r["text"]} for r in rows],
        "count": len(rows),
    }


def unbind(mother_id: str, bond_id: int) -> Dict[str, Any]:
    with _lock, _conn() as c:
        row = c.execute("SELECT id FROM bonds WHERE id=? AND mother_id=?",
                        (bond_id, mother_id)).fetchone()
        if not row:
            return {"error": "找不到这位家属"}
        c.execute("DELETE FROM bonds WHERE id=?", (bond_id,))
        c.execute("DELETE FROM share_items WHERE bond_id=?", (bond_id,))
    return {"unbound": True}


def mark_gone(uid: str, reason: str = "expired") -> Dict[str, Any]:
    """账号到期时调用（不是删号）。和 purge_user 的区别：

        purge_user  用户主动删号 —— bond 行直接消失，对面看到「可重新绑定」
        mark_gone   账号到期     —— bond 行留着打墓碑，对面看到「她已离开暖屿」

    为什么要留行：直接删掉的话家属端读到的是「查无此人」，那看起来像是
    自己被对方踢了。到期是系统行为，必须让人看得懂。

    内容一律清干净：share_items / shares / invites 全删，墓碑上只留
    「什么时候走的」，不留任何她说过的话。
    """
    uid = str(uid or "").strip()
    if not uid:
        return {"marked": False}
    at = _iso()
    with _lock, _conn() as c:
        # 她是产妇：删掉所有发出去的内容，给每位家属留一句「已离开」
        bond_ids = [r["id"] for r in c.execute(
            "SELECT id FROM bonds WHERE mother_id=?", (uid,)).fetchall()]
        for bid in bond_ids:
            c.execute("DELETE FROM share_items WHERE bond_id=?", (bid,))
        c.execute("DELETE FROM shares WHERE mother_id=?", (uid,))
        c.execute("DELETE FROM invites WHERE mother_id=?", (uid,))
        n_mother = c.execute(
            "UPDATE bonds SET gone_at=?, gone_reason=? WHERE mother_id=? AND gone_at IS NULL",
            (at, reason, uid)).rowcount
        # 她自己是家属：产妇端「家人」那一栏也要显示对方已离开
        n_family = c.execute(
            "UPDATE bonds SET gone_at=?, gone_reason=? WHERE family_id=? AND gone_at IS NULL",
            (at, reason, uid)).rowcount
        # 家属侧的偏好、日报一并清掉（都是她的账号数据）
        for tbl in ("prefs", "daily", "family_hidden"):
            try:
                c.execute(f"DELETE FROM {tbl} WHERE mother_id=?", (uid,))
            except sqlite3.Error:
                pass
    return {"marked": True, "bonds": n_mother + n_family, "at": at}


def expiring_hours(mother_id: str) -> int:
    """离账号到期还有几小时。给家属端顶部提示用，0 表示长期有效或已过期。"""
    u = auth.get_user(mother_id) or {}
    exp = int(u.get("expires_at") or 0)
    if not exp:
        return 0
    left = exp - int(time.time())
    if left <= 0:
        return 0
    return int(-(-left // 3600))


def purge_user(uid: str) -> Dict[str, Any]:
    """删号时调用：把这个 uid 相关的绑定关系一次清干净。

    两种身份都要断：
      · 她作为产妇 —— bonds.mother_id = uid、invites.mother_id = uid、shares；
      · 她作为家属 —— bonds.family_id = uid（对方那边要立刻从「谁绑了我」里消失）。
    删号是单向不可逆动作，所以这里不做软删，直接物理清。
    """
    uid = str(uid or "").strip()
    if not uid:
        return {"purged": False}
    with _lock, _conn() as c:
        bond_ids = [r["id"] for r in c.execute(
            "SELECT id FROM bonds WHERE mother_id=? OR family_id=?", (uid, uid)).fetchall()]
        for bid in bond_ids:
            c.execute("DELETE FROM share_items WHERE bond_id=?", (bid,))
        c.execute("DELETE FROM bonds WHERE mother_id=? OR family_id=?", (uid, uid))

        share_ids = [r["id"] for r in c.execute(
            "SELECT id FROM shares WHERE mother_id=?", (uid,)).fetchall()]
        for sid in share_ids:
            c.execute("DELETE FROM share_items WHERE share_id=?", (sid,))
        c.execute("DELETE FROM shares WHERE mother_id=?", (uid,))
        c.execute("DELETE FROM invites WHERE mother_id=?", (uid,))
        # 家属侧的偏好、日报、隐藏记录
        for tbl in ("prefs", "daily", "family_hidden"):
            try:
                c.execute(f"DELETE FROM {tbl} WHERE mother_id=?", (uid,))
            except sqlite3.Error:
                pass
    return {"purged": True, "bonds": len(bond_ids), "shares": len(share_ids)}


# ---------------------------------------------------------------- 日报
def save_daily(mother_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    day = str(body.get("day") or _today())
    if not DAY_RE.match(day):
        return {"error": "日期格式要是 YYYY-MM-DD"}
    hours = body.get("sleepHours")
    parts = body.get("sleepParts")
    mood = str(body.get("mood") or "")
    feed = str(body.get("feed") or "")
    body_parts = body.get("body") or []
    note = str(body.get("note") or "")
    if mood and mood not in MOODS:
        return {"error": "情绪选项不认识"}
    if feed and feed not in FEEDS:
        return {"error": "喂养选项不认识"}
    if not isinstance(body_parts, list):
        body_parts = []
    body_parts = [b for b in body_parts if b in BODY_PARTS]
    try:
        hours = None if hours in (None, "") else max(0.0, min(24.0, float(hours)))
        parts = None if parts in (None, "") else max(0, min(30, int(parts)))
        feed_times = body.get("feedTimes")
        feed_times = None if feed_times in (None, "") else max(0, min(40, int(feed_times)))
    except (TypeError, ValueError):
        return {"error": "数字格式不对"}
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO daily(mother_id,day,sleep_hours,sleep_parts,mood,body_json,feed,feed_times,note,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(mother_id,day) DO UPDATE SET "
            "sleep_hours=excluded.sleep_hours, sleep_parts=excluded.sleep_parts, mood=excluded.mood, "
            "body_json=excluded.body_json, feed=excluded.feed, feed_times=excluded.feed_times, "
            "note=excluded.note, updated_at=excluded.updated_at",
            (mother_id, day, hours, parts, mood, json.dumps(body_parts, ensure_ascii=False),
             feed, feed_times, note[:800], _iso()),
        )
    return {"day": day, "saved": True}


def get_daily(mother_id: str, day: str = "") -> Dict[str, Any]:
    day = day or _today()
    with _lock, _conn() as c:
        r = c.execute("SELECT * FROM daily WHERE mother_id=? AND day=?", (mother_id, day)).fetchone()
        sent = [dict(x) for x in c.execute(
            "SELECT id,title,status,created_at,sent_at FROM shares "
            "WHERE mother_id=? AND kind='daily' AND title LIKE ? ORDER BY created_at DESC LIMIT 5",
            (mother_id, day + "%"))]
    if not r:
        return {"day": day, "exists": False, "fields": {}, "sentToday": sent,
                "options": _daily_options()}
    return {
        "day": day, "exists": True,
        "fields": {
            "sleepHours": r["sleep_hours"], "sleepParts": r["sleep_parts"],
            "mood": r["mood"], "body": json.loads(r["body_json"] or "[]"),
            "feed": r["feed"], "feedTimes": r["feed_times"], "note": r["note"] or "",
        },
        "updatedAt": r["updated_at"],
        "sentToday": sent,
        "options": _daily_options(),
    }


def _daily_options() -> Dict[str, Any]:
    return {"moods": MOODS, "bodyParts": BODY_PARTS, "feeds": FEEDS,
            "fields": DAILY_FIELDS}


def _daily_line(field: str, f: Dict[str, Any]) -> Optional[str]:
    """把日报的一项写成家属看得懂的一句话。空项返回 None，不凑。"""
    if field == "sleep":
        h = f.get("sleepHours")
        if h is None:
            return None
        p = f.get("sleepParts")
        seg = f"，中间醒了 {int(p)} 次" if p else ""
        return f"昨晚断断续续睡了 {_num(h)} 小时{seg}。"
    if field == "mood":
        m = f.get("mood")
        if m not in MOODS:
            return None
        return {
            "good": "她今天状态还行。",
            "flat": "她今天情绪有点低。",
            "low": "她今天很想哭。",
            "hard": "她今天说撑不住。",
        }[m]
    if field == "body":
        parts = [b for b in (f.get("body") or []) if b in BODY_PARTS]
        if not parts:
            return None
        if parts == ["none"]:
            return "她今天身体没什么特别的。"
        parts = [b for b in parts if b != "none"]
        if not parts:
            return None
        return "她今天" + "、".join(BODY_PARTS[b] for b in parts) + "。"
    if field == "feed":
        fd = f.get("feed")
        if fd not in FEEDS:
            return None
        t = f.get("feedTimes")
        return f"今天{FEEDS[fd]}" + (f"，喂了 {int(t)} 次。" if t else "。")
    if field == "note":
        t = str(f.get("note") or "").strip()
        return t or None
    return None


def _num(v: Any) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(x)) if x == int(x) else f"{x:.1f}"


def _bonds_of(c: sqlite3.Connection, mother_id: str) -> List[sqlite3.Row]:
    return list(c.execute(
        "SELECT id,family_id,role FROM bonds WHERE mother_id=? ORDER BY created_at", (mother_id,)))


def _pick_bonds(bonds: List[sqlite3.Row], bond_ids: Any) -> List[sqlite3.Row]:
    """前端传 bondId 列表；不传就是「全部家属」。传了但一个都不匹配就返回空。"""
    if bond_ids in (None, "", []):
        return bonds
    try:
        want = {int(x) for x in bond_ids}
    except (TypeError, ValueError):
        return []
    return [b for b in bonds if int(b["id"]) in want]


def send_daily(mother_id: str, day: str, fields: List[str], bond_ids: Any) -> Dict[str, Any]:
    day = day or _today()
    fields = [f for f in (fields or []) if f in DAILY_FIELDS]
    if not fields:
        return {"error": "至少选一项要发给家人的内容"}
    got = get_daily(mother_id, day)
    if not got.get("exists"):
        return {"error": "这一天还没填日报"}
    f = got["fields"]
    lines = [(k, _daily_line(k, f)) for k in fields]
    lines = [(k, v) for k, v in lines if v]
    if not lines:
        return {"error": "选中的项还没有内容，先填一下"}

    with _lock, _conn() as c:
        bonds = _bonds_of(c, mother_id)
        if not bonds:
            return {"error": "还没有家属绑定，先发个邀请码"}
        targets = _pick_bonds(bonds, bond_ids)
        if not targets:
            return {"error": "选中的家属不存在，刷新一下再试"}
        cur = c.execute(
            "INSERT INTO shares(mother_id,kind,title,status,created_at,sent_at) VALUES(?,?,?,?,?,?)",
            (mother_id, "daily", f"{day} 的日报", "sent", _iso(), _iso()))
        sid = cur.lastrowid
        for b in targets:
            # 日报是陈述句，不按角色改写；只有「想说的话」原样呈现。
            text = "\n".join(v for _, v in lines)
            c.execute("INSERT OR REPLACE INTO share_items(share_id,bond_id,text) VALUES(?,?,?)",
                      (sid, b["id"], text))
    return {"id": sid, "sent": len(targets), "lines": [v for _, v in lines],
            "targets": [{"bondId": b["id"], "roleLabel": ROLES.get(b["role"], "家人")} for b in targets],
            "crisis": any(cue in (f.get("note") or "") for cue in CRISIS_CUES)}


# ---------------------------------------------------------------- 七日概况（v1.48 已下线）
# 原来这里有一组 build_insight / send_insight：从她的聊天记录里数「说了几次话、
# 几个夜里醒着、哪个词反复出现」，再发给家属。功能从未接上前端（没有按钮也没有
# 调用方），后端却挂在公网接口上；而「从聊天里提炼给家属看」与产品承诺的
# 「只发她主动勾选的那几条」是矛盾的 —— 与其留着解释，不如删掉。
# 需要时看 .backup/v148_hardening_*/family.py 与 v1.47 之前的历史。




# ---------------------------------------------------------------- 诉求 / 原话分享（先草稿再确认）
def _match_need(text: str) -> str:
    best, best_hit = "", 0
    for key, need in NEEDS.items():
        hit = sum(1 for kw in need["keywords"] if kw in (text or ""))
        if hit > best_hit:
            best, best_hit = key, hit
    return best or "company"


def create_share(mother_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """草稿 + 每个家属会看到的那句话。此时家属看不到。"""
    kind = str(body.get("kind") or "need")
    if kind not in ("need", "note"):
        return {"error": "kind 只能是 need 或 note"}
    raw = str(body.get("text") or "").strip()[:800]
    need_key = str(body.get("needKey") or "").strip()
    if kind == "need" and not need_key:
        need_key = _match_need(raw)
    if kind == "need" and need_key not in NEEDS:
        need_key = _match_need(raw)
    if kind == "note" and not raw:
        return {"error": "写一句想对家人说的话"}

    with _lock, _conn() as c:
        bonds = _bonds_of(c, mother_id)
        if not bonds:
            return {"error": "还没有家属绑定，先发个邀请码"}
        targets = _pick_bonds(bonds, body.get("bondIds"))
        if not targets:
            return {"error": "选中的家属不存在"}
        title = NEEDS[need_key]["label"] if kind == "need" else "想对你说"
        cur = c.execute(
            "INSERT INTO shares(mother_id,kind,title,status,created_at) VALUES(?,?,?,?,?)",
            (mother_id, kind, title, "draft", _iso()))
        sid = cur.lastrowid
        preview = []
        for b in targets:
            if kind == "need":
                text = NEEDS[need_key]["translations"].get(b["role"]) or GENERIC_FAMILY
            else:
                text = raw
            c.execute("INSERT OR REPLACE INTO share_items(share_id,bond_id,text) VALUES(?,?,?)",
                      (sid, b["id"], text))
            preview.append({"bondId": b["id"], "role": b["role"],
                            "roleLabel": ROLES.get(b["role"], "家人"), "text": text})
        n_bonds = len(bonds)
    return {
        "id": sid, "kind": kind, "title": title, "status": "draft",
        "needKey": need_key if kind == "need" else "",
        "preview": preview, "boundCount": n_bonds,
        "hint": "这是草稿，家属还看不到；确认之后才会出现。",
        "crisis": (kind == "note" and any(cue in raw for cue in CRISIS_CUES)),
    }


def send_share(mother_id: str, share_id: int) -> Dict[str, Any]:
    with _lock, _conn() as c:
        r = c.execute("SELECT status FROM shares WHERE id=? AND mother_id=?",
                      (share_id, mother_id)).fetchone()
        if not r:
            return {"error": "找不到这条"}
        if r["status"] == "sent":
            return {"ok": True, "already": True}
        if r["status"] == "revoked":
            return {"error": "这条已经撤回了，重新写一条吧"}
        c.execute("UPDATE shares SET status='sent', sent_at=? WHERE id=?", (_iso(), share_id))
    return {"ok": True, "status": "sent"}


def revoke_share(mother_id: str, share_id: int) -> Dict[str, Any]:
    with _lock, _conn() as c:
        cur = c.execute("UPDATE shares SET status='revoked' WHERE id=? AND mother_id=?",
                        (share_id, mother_id))
    return {"revoked": cur.rowcount > 0,
            "hint": "家属端已经看不到这条了" if cur.rowcount else "这条不存在"}


# ---- v1.46：她自己写给家人的话 ----
# 用途：给家人的话里，系统句是「从聊天记录里挑出来的」，但真实场景常常
# 是「系统那几句不够贴，我想用自己的说法」。这些句子存到账号下，
# 换设备、换浏览器都还在；它们只是待选语料，不进发件箱，家属看不到。

PHRASE_MAX_LEN = 200     # 单句上限
PHRASE_MAX_COUNT = 50    # 每个账号最多存几条


def list_phrases(mother_id: str) -> Dict[str, Any]:
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT id, text, created_at, updated_at FROM family_phrases "
            "WHERE mother_id=? ORDER BY id DESC", (mother_id,)).fetchall()
    return {"items": [{"id": r["id"], "text": r["text"],
                       "createdAt": r["created_at"], "updatedAt": r["updated_at"]}
                      for r in rows],
            "max": PHRASE_MAX_COUNT, "maxLen": PHRASE_MAX_LEN}


def save_phrase(mother_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """新增 / 修改 / 删除一条自写句。

    mother_id 只从登录态取（调用方传入），不接受前端指定 —— 否则谁都能
    读写别人的句子。
    """
    op = str(body.get("op") or "add").strip()

    if op == "add":
        text = str(body.get("text") or "").strip()
        if not text:
            return {"error": "写一句想说的话吧"}
        if len(text) > PHRASE_MAX_LEN:
            return {"error": f"一句话最多 {PHRASE_MAX_LEN} 字，现在 {len(text)} 字"}
        with _lock, _conn() as c:
            n = c.execute("SELECT COUNT(*) AS n FROM family_phrases WHERE mother_id=?",
                          (mother_id,)).fetchone()["n"]
            if n >= PHRASE_MAX_COUNT:
                return {"error": f"最多存 {PHRASE_MAX_COUNT} 句，先删掉几句再加"}
            now = _iso()
            cur = c.execute(
                "INSERT INTO family_phrases(mother_id,text,created_at,updated_at) "
                "VALUES(?,?,?,?)", (mother_id, text, now, now))
            pid = cur.lastrowid
        return {"id": pid, "text": text, "count": n + 1}

    try:
        pid = int(body.get("id"))
    except (TypeError, ValueError):
        return {"error": "缺少 id"}

    if op == "edit":
        text = str(body.get("text") or "").strip()
        if not text:
            return {"error": "不能改成空的，不想留就删掉它"}
        if len(text) > PHRASE_MAX_LEN:
            return {"error": f"一句话最多 {PHRASE_MAX_LEN} 字，现在 {len(text)} 字"}
        with _lock, _conn() as c:
            cur = c.execute(
                "UPDATE family_phrases SET text=?, updated_at=? WHERE id=? AND mother_id=?",
                (text, _iso(), pid, mother_id))
        if not cur.rowcount:
            return {"error": "找不到这句"}
        return {"id": pid, "text": text}

    if op == "del":
        with _lock, _conn() as c:
            cur = c.execute("DELETE FROM family_phrases WHERE id=? AND mother_id=?",
                            (pid, mother_id))
        if not cur.rowcount:
            return {"error": "找不到这句"}
        return {"id": pid, "deleted": True}

    return {"error": "op 只能是 add / edit / del"}


def outbox(mother_id: str) -> Dict[str, Any]:
    with _lock, _conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id,kind,title,status,created_at,sent_at FROM shares "
            "WHERE mother_id=? ORDER BY created_at DESC, id DESC LIMIT ?",
            (mother_id, MAX_OUTBOX))]
        items: Dict[int, List[Dict[str, Any]]] = {}
        for r in c.execute(
                "SELECT si.share_id, si.bond_id, si.text, b.role FROM share_items si "
                "JOIN shares s ON s.id=si.share_id JOIN bonds b ON b.id=si.bond_id "
                "WHERE s.mother_id=?", (mother_id,)):
            items.setdefault(r["share_id"], []).append({
                "bondId": r["bond_id"], "roleLabel": ROLES.get(r["role"], "家人"),
                "text": r["text"]})
    for r in rows:
        r["targets"] = items.get(r["id"], [])
    return {"items": rows}


def overview(mother_id: str) -> Dict[str, Any]:
    inv = list_invites(mother_id)
    day = get_daily(mother_id, _today())
    with _lock, _conn() as c:
        sent_today = c.execute(
            "SELECT COUNT(*) AS n FROM shares WHERE mother_id=? AND status='sent' "
            "AND substr(sent_at,1,10)=?", (mother_id, _today())).fetchone()["n"]
    return {
        "bonds": inv["bonds"], "invites": inv["invites"], "prefs": inv["prefs"],
        "today": day, "sentToday": sent_today, "roles": ROLES,
        "needs": [{"key": k, "label": v["label"]} for k, v in NEEDS.items()],
        "hotlines": HOTLINES,
    }


# ================================================================ 家属端
def _try_guard(uid: str, ip: str) -> Optional[str]:
    now = time.time()
    with _lock:
        for key, cap in ((f"u:{uid}", TRY_MAX_UID), (f"i:{ip}", TRY_MAX_IP)):
            hist = [t for t in _TRY.get(key, []) if now - t < TRY_WINDOW]
            if len(hist) >= cap:
                _TRY[key] = hist
                return "试得太频繁了，过一会儿再试"
            hist.append(now)
            _TRY[key] = hist
        if len(_TRY) > 4000:
            for k in list(_TRY)[:1000]:
                _TRY.pop(k, None)
    return None


def bind_family(family_id: str, code: str) -> Dict[str, Any]:
    code = re.sub(r"\D", "", (code or ""))[:CODE_LEN]
    if len(code) != CODE_LEN:
        return {"error": f"邀请码是 {CODE_LEN} 位数字"}
    with _lock, _conn() as c:
        # 已经绑着的时候不允许再绑，避免「一个号挂两家」
        cur_bond = c.execute("SELECT b.id,b.role,b.mother_id FROM bonds b WHERE b.family_id=?",
                             (family_id,)).fetchone()
        if cur_bond:
            if cur_bond["mother_id"]:
                u = auth.get_user(cur_bond["mother_id"]) or {}
                return {"already": True, "role": cur_bond["role"],
                        "roleLabel": label_for(cur_bond["role"], "family"),
                        "motherName": str(u.get("name") or ""),
                        "motherMasked": who_of(u)["phoneMasked"],
                        "error": "这个号已经绑定了一位家人。要先退出，才能接受新的邀请。"}
        row = c.execute("SELECT mother_id,role,expires_at,used FROM invites WHERE code=?",
                        (code,)).fetchone()
        if not row:
            return {"error": "邀请码不对，请让家人再念一遍"}
        if row["used"]:
            return {"error": "这个邀请码已经用过了，请让妈妈重新生成"}
        try:
            if datetime.fromisoformat(row["expires_at"]) < _now():
                return {"error": f"邀请码过期了（{CODE_TTL_MIN} 分钟有效），请让妈妈重新生成"}
        except Exception:  # noqa: BLE001
            return {"error": "邀请码状态异常，请让妈妈重新生成"}
        if row["mother_id"] == family_id:
            return {"error": "不能绑定自己"}
        c.execute("INSERT INTO bonds(mother_id,family_id,role,created_at) VALUES(?,?,?,?)",
                  (row["mother_id"], family_id, row["role"], _iso()))
        c.execute("UPDATE invites SET used=1 WHERE code=?", (code,))
    u = auth.get_user(row["mother_id"]) or {}
    return {"bound": True, "role": row["role"],
            "roleLabel": label_for(row["role"], "family"),
            "motherName": str(u.get("name") or ""),
            "motherMasked": who_of(u)["phoneMasked"]}


def family_status(family_id: str) -> Dict[str, Any]:
    with _lock, _conn() as c:
        b = c.execute("SELECT id,mother_id,role,created_at,gone_at,gone_reason "
                      "FROM bonds WHERE family_id=?", (family_id,)).fetchone()
    if not b:
        return {"bound": False}
    u = auth.get_user(b["mother_id"]) or {}
    out = {"bound": True, "bondId": b["id"], "role": b["role"],
           "roleLabel": label_for(b["role"], "family"),
           "motherLabel": MOTHER_LABEL.get(b["role"], "她"),
           "motherName": str(u.get("name") or ""),
           "motherMasked": who_of(u)["phoneMasked"],
           "boundAt": b["created_at"]}
    if b["gone_at"]:
        # 账号到期被清：还剩一句「她已离开」，不再给任何内容
        out.update({"gone": True, "goneAt": b["gone_at"], "goneReason": b["gone_reason"] or "expired",
                    "motherName": "", "motherMasked": ""})
    else:
        out["expiringHours"] = expiring_hours(b["mother_id"])
    return out


def family_leave(family_id: str) -> Dict[str, Any]:
    with _lock, _conn() as c:
        b = c.execute("SELECT id FROM bonds WHERE family_id=?", (family_id,)).fetchone()
        if not b:
            return {"left": False}
        c.execute("DELETE FROM bonds WHERE family_id=?", (family_id,))
        c.execute("DELETE FROM share_items WHERE bond_id=?", (b["id"],))
    return {"left": True}


def family_home(family_id: str) -> Dict[str, Any]:
    """家属端的唯一读入口。没绑定就只有空白，拿不到任何一位产妇的痕迹。"""
    # v1.42：她的账号可能已经到期但清理线程还没轮到。先让 quota 判一次，
    # 否则家属会看到一个「本该已经消失」的人的分享。
    try:
        import quota as _q

        with _lock, _conn() as _c0:
            _row = _c0.execute("SELECT mother_id FROM bonds WHERE family_id=?",
                               (family_id,)).fetchone()
        if _row:
            _q.ensure_alive(_row["mother_id"])
    except Exception:  # noqa: BLE001
        pass
    with _lock, _conn() as c:
        b = c.execute("SELECT id,mother_id,role,created_at,cleared_at,gone_at,gone_reason "
                      "FROM bonds WHERE family_id=?", (family_id,)).fetchone()
        if not b:
            return {"state": "empty", "canBind": True,
                    "title": "这里还没有内容",
                    "desc": "家人把邀请码发给你之后，绑定成功才会看到东西。",
                    "items": [], "count": 0, "hotlines": HOTLINES}
        mother_id, bond_id, role = b["mother_id"], b["id"], b["role"]
        # v1.42：她的账号到期被清了。不许回退成「empty」——那看起来像
        # 自己被人解绑，家属会反复重试邀请码。单独一个 gone 态说清楚。
        if b["gone_at"]:
            return {"state": "gone", "role": role, "roleLabel": label_for(role, "family"),
                    "herLabel": MOTHER_LABEL.get(role, "她"),
                    "title": MOTHER_LABEL.get(role, "她") + "已经离开暖屿",
                    "desc": "这个账号是体验账号，到期后连同记录一起清理了。"
                            "不是她把你移出去的。",
                    "goneAt": b["gone_at"], "goneReason": b["gone_reason"] or "expired",
                    "canBind": True, "items": [], "count": 0, "hotlines": HOTLINES}
        prefs = _prefs(c, mother_id)
        if prefs["paused"]:
            return {"state": "paused", "role": role, "roleLabel": label_for(role, "family"),
                    "title": "这段时间她没有分享",
                    "desc": "等她愿意说的时候，会出现在这里。",
                    "items": [], "count": 0, "hotlines": HOTLINES}
        rows = [dict(r) for r in c.execute(
            "SELECT s.id, s.kind, s.title, si.text, s.sent_at FROM shares s "
            "JOIN share_items si ON si.share_id=s.id "
            "LEFT JOIN family_hidden fh ON fh.bond_id=si.bond_id AND fh.share_id=s.id "
            "WHERE si.bond_id=? AND s.status='sent' AND fh.share_id IS NULL "
            "ORDER BY s.sent_at DESC, s.id DESC LIMIT 50", (bond_id,))]
    u = auth.get_user(mother_id) or {}
    return {
        "state": "bound", "role": role, "roleLabel": label_for(role, "family"),
        # 家属该管对方叫什么：丈夫/朋友 → 她，婆婆/父母/长辈 → 儿媳/女儿/晚辈。
        # 前端所有「她……」的文案都用这个字段拼，避免把儿媳说成「她」。
        "motherLabel": MOTHER_LABEL.get(role, "她"),
        "motherName": str(u.get("name") or ""),
        "motherMasked": who_of(u)["phoneMasked"],
        "boundAt": b["created_at"],
        # heavy：这句话里出现了危机词。只给家属端加一句「怎么接」的提示，
        # 不做拦截、不给评分、不暴露她的状态——要不要发，由她自己决定。
        "items": [{"id": r["id"], "kind": r["kind"], "title": r["title"],
                   "text": r["text"], "at": r["sent_at"],
                   "heavy": any(cue in (r["text"] or "") for cue in CRISIS_CUES)} for r in rows],
        "count": len(rows),
        "cleared": bool(b["cleared_at"]),
        "hotlines": HOTLINES,
        # v1.42：离到期不足 24 小时，家属端顶部要提示一句。
        # 这是系统行为，提前说清楚比当天突然消失好。
        "expiringHours": expiring_hours(mother_id),
        "disclaimer": "这些是她主动分享给你的。她的原话、评分和风险信息不会出现在这里。",
    }


def clear_feed(family_id: str) -> Dict[str, Any]:
    """家属清空自己收到的档案。

    软删：写进 family_hidden，不动 shares / share_items。
    她那边发件箱照旧显示「已发送」，也不会收到任何通知——
    这个动作只发生在两个人之间，不该变成一次表态。
    """
    with _lock, _conn() as c:
        b = c.execute("SELECT id FROM bonds WHERE family_id=?", (family_id,)).fetchone()
        if not b:
            return {"error": "还没有绑定家人，没有可清空的内容"}
        bond_id = b["id"]
        now = _iso()
        cur = c.execute(
            "INSERT OR IGNORE INTO family_hidden(bond_id,share_id,hidden_at) "
            "SELECT ?, s.id, ? FROM shares s JOIN share_items si ON si.share_id=s.id "
            "WHERE si.bond_id=? AND s.status='sent'", (bond_id, now, bond_id))
        n = cur.rowcount
        c.execute("UPDATE bonds SET cleared_at=? WHERE id=?", (now, bond_id))
    return {"ok": True, "cleared": n}


def whoami(uid: str) -> Dict[str, Any]:
    """首页要摆两个门：这个号是产妇、是家属，还是都不是。"""
    with _lock, _conn() as c:
        n_bonds = c.execute("SELECT COUNT(*) AS n FROM bonds WHERE mother_id=?",
                            (uid,)).fetchone()["n"]
        n_inv = c.execute("SELECT COUNT(*) AS n FROM invites WHERE mother_id=? AND used=0",
                          (uid,)).fetchone()["n"]
        prefs = _prefs(c, uid)
    fam = family_status(uid)
    return {
        "asMother": {"active": bool(n_bonds or n_inv), "bondCount": n_bonds,
                     "openInvites": n_inv, "paused": prefs["paused"]},
        "asFamily": fam,
        "suggest": "family" if fam.get("bound") else ("mother" if (n_bonds or n_inv) else ""),
    }


# ================================================================ HTTP
class FamilyMixin:
    """家属端路由。命中即处理，未命中 super() 交给 gate / web。"""

    # ---- 工具
    def _fam_uid(self) -> Optional[str]:
        try:
            tok = (self._cookies() or {}).get(auth.COOKIE) or ""
        except Exception:  # noqa: BLE001
            tok = ""
        uid = auth.verify_token(tok)
        if uid:
            return uid
        if DEV_BODY_ID:
            # 只在本地调试、且显式开了 FAMILY_DEV_BODY_ID 时才认 body。
            try:
                return str((self._body() or {}).get("uid") or "") or None
            except Exception:  # noqa: BLE001
                return None
        return None

    def _fam_json(self, code: int, obj: Dict[str, Any]) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(body)
        except Exception:  # noqa: BLE001
            pass

    def _fam_q(self) -> Dict[str, str]:
        u = urlparse(self.path)
        return {k: v[0] for k, v in parse_qs(u.query).items()}

    def _fam_ip(self) -> str:
        """与 auth._client_ip 同一个口径（v1.48）。

        原来这里也取 X-Forwarded-For 第一段，客户端写什么就是什么，
        `_try_guard` 的「同一邀请码每小时几次」可以靠伪造头直接绕过。
        现在统一走 AuthMixin 的实现：对端是内网（前面有代理）才读最后一段，
        否则用 TCP 对端地址。FamilyMixin 单独使用时退回对端地址。
        """
        fn = getattr(self, "_client_ip", None)
        if callable(fn):
            try:
                return str(fn())
            except Exception:  # noqa: BLE001
                pass
        return (self.client_address[0] if self.client_address else "") or "?"

    # ---- 路由
    def do_GET(self):  # noqa: N802
        path = (self.path or "").split("?")[0]
        if path.startswith("/api/family/"):
            return self._fam_get(path)
        return super().do_GET()

    def do_POST(self):  # noqa: N802
        path = (self.path or "").split("?")[0]
        if path.startswith("/api/family/"):
            return self._fam_post(path)
        return super().do_POST()

    def do_OPTIONS(self):  # noqa: N802
        path = (self.path or "").split("?")[0]
        if path.startswith("/api/family/"):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            return
        return super().do_OPTIONS()

    # ---- GET
    def _fam_get(self, path: str):
        if path == "/api/family/health":
            return self._fam_json(200, {"ok": True, "service": "family", "version": 4,
                                        "ttlMinutes": CODE_TTL_MIN})
        uid = self._fam_uid()
        if not uid:
            return self._fam_json(401, {"ok": False, "error": "先登录", "login": True})

        if path == "/api/family/whoami":
            return self._fam_json(200, dict({"ok": True}, **whoami(uid)))
        if path == "/api/family/overview":
            return self._fam_json(200, dict({"ok": True}, **overview(uid)))
        if path == "/api/family/invites":
            return self._fam_json(200, dict({"ok": True}, **list_invites(uid)))
        if path == "/api/family/daily":
            q = self._fam_q()
            return self._fam_json(200, dict({"ok": True}, **get_daily(uid, q.get("day", ""))))
        if path == "/api/family/outbox":
            return self._fam_json(200, dict({"ok": True}, **outbox(uid)))
        if path == "/api/family/voices":
            return self._fam_json(200, dict({"ok": True}, **voices(uid)))
        if path == "/api/family/phrases":
            return self._fam_json(200, dict({"ok": True}, **list_phrases(uid)))
        if path == "/api/family/bond/history":
            q = self._fam_q()
            try:
                bid = int(q.get("bondId") or q.get("id") or 0)
            except (TypeError, ValueError):
                bid = 0
            try:
                lim = int(q.get("limit") or 50)
            except (TypeError, ValueError):
                lim = 50
            r = bond_history(uid, bid, lim)
            return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))
        if path == "/api/family/needs":
            return self._fam_json(200, {"ok": True, "needs": [
                {"key": k, "label": v["label"]} for k, v in NEEDS.items()], "roles": ROLES})
        if path == "/api/family/home":
            return self._fam_json(200, dict({"ok": True}, **family_home(uid)))
        if path == "/api/family/status":
            return self._fam_json(200, dict({"ok": True}, **family_status(uid)))
        return self._fam_json(404, {"ok": False, "error": "not found"})

    # ---- POST
    def _fam_post(self, path: str):
        uid = self._fam_uid()
        if not uid:
            return self._fam_json(401, {"ok": False, "error": "先登录", "login": True})
        b = self._body() or {}
        try:
            # 家属端：绑定 / 退出
            if path == "/api/family/bind":
                guard = _try_guard(uid, self._fam_ip())
                if guard:
                    return self._fam_json(429, {"ok": False, "error": guard})
                r = bind_family(uid, str(b.get("code") or ""))
                return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))
            if path == "/api/family/leave":
                return self._fam_json(200, dict({"ok": True}, **family_leave(uid)))
            if path == "/api/family/clear":
                r = clear_feed(uid)
                return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))

            # 产妇端：邀请码 / 绑定关系
            if path == "/api/family/invite":
                role = str(b.get("role") or "friend")
                r = create_invite(uid, role)
                return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))
            if path == "/api/family/invite/cancel":
                r = cancel_invite(uid, str(b.get("code") or ""))
                return self._fam_json(200, dict({"ok": True}, **r))
            if path == "/api/family/unbind":
                try:
                    bid = int(b.get("bondId"))
                except (TypeError, ValueError):
                    return self._fam_json(400, {"ok": False, "error": "缺少 bondId"})
                r = unbind(uid, bid)
                return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))
            if path == "/api/family/pause":
                return self._fam_json(200, dict({"ok": True}, **set_paused(uid, bool(b.get("paused")))))

            # 产妇端：自写句（v1.46）
            if path == "/api/family/phrases":
                r = save_phrase(uid, b)
                return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))

            # 产妇端：日报
            if path == "/api/family/daily":
                r = save_daily(uid, b)
                return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))
            if path == "/api/family/daily/send":
                fields = b.get("fields") or []
                if not isinstance(fields, list):
                    return self._fam_json(400, {"ok": False, "error": "fields 要是数组"})
                r = send_daily(uid, str(b.get("day") or ""), fields, b.get("bondIds"))
                return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))

            # 产妇端：诉求 / 原话
            if path == "/api/family/share":
                r = create_share(uid, b)
                return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))
            if path == "/api/family/share/send":
                try:
                    sid = int(b.get("id"))
                except (TypeError, ValueError):
                    return self._fam_json(400, {"ok": False, "error": "缺少 id"})
                r = send_share(uid, sid)
                return self._fam_json(400 if "error" in r else 200, dict({"ok": "error" not in r}, **r))
            if path == "/api/family/revoke":
                try:
                    sid = int(b.get("id"))
                except (TypeError, ValueError):
                    return self._fam_json(400, {"ok": False, "error": "缺少 id"})
                r = revoke_share(uid, sid)
                return self._fam_json(200, dict({"ok": True}, **r))
        except Exception as exc:  # noqa: BLE001
            # v1.48：同 web.py —— 异常原文只进日志，不回浏览器。
            # 家属端很多处会把 error 直接 toast 出来，内部路径和 SQL 会跟着露脸。
            ref = secrets.token_hex(4)
            print(f"[family] {ref} {type(exc).__name__}: {exc}", file=sys.stderr)
            return self._fam_json(500, {"ok": False, "error": "服务刚才出了点岔子，稍后再试",
                                        "ref": ref})
        return self._fam_json(404, {"ok": False, "error": "not found"})


def main() -> int:
    """只给本地单独调试用。正式部署并进 server.py，不要单开这个进程。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    init_db()

    class Solo(FamilyMixin, BaseHTTPRequestHandler):
        def _cookies(self):  # noqa: D401
            raw = self.headers.get("Cookie") or ""
            out = {}
            for part in raw.split(";"):
                if "=" in part:
                    k, _, v = part.partition("=")
                    out[k.strip()] = v.strip()
            return out

        def _body(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0:
                    return {}
                return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except Exception:  # noqa: BLE001
                return {}

        def _session(self):
            return "", {}

        def log_message(self, fmt, *args):
            sys.stderr.write("[family] %s\n" % (fmt % args))

    print(f"[family] standalone v4 on 0.0.0.0:{PORT} db={DB_PATH} devBodyId={DEV_BODY_ID}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Solo).serve_forever()
    return 0


init_db()

if __name__ == "__main__":
    raise SystemExit(main())
