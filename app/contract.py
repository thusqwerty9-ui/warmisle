"""后端返回值 → UI 认得的形状。

存在的理由只有一个：**UI 不应该猜后端。**
队长给的是 `resp = orch.handle(user_text, state)`，字段名可能和本地内核不完全一样
（他叫 `reply`，别人可能叫 `text`）。所有差异都收在这一张表里，改表不改界面。

联调时只做一件事：把 MAP 里对不上的名字改掉，跑 `python -m app.smoke`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# 唯一的字段映射表。左边是界面要的，右边是可能出现的写法（按优先级）
# ---------------------------------------------------------------------------
MAP: Dict[str, tuple] = {
    "text": ("reply", "text", "content", "message", "answer"),
    "mode": ("mode", "intent", "route", "branch"),
    "events": ("events", "trace", "steps"),
    "family_card": ("family_card", "family", "familyCard"),
    "medical_summary_card": ("medical_summary_card", "doctor_summary",
                             "medical_summary", "summary_card"),
    # 队长后端专有：代述文本与热线号码。联调必用，见 TASK-联调操作手册 第 2 步。
    "proxy_text": ("proxy_text", "proxy", "proxyText", "narrate_text"),
    "helpline": ("helpline", "hotline", "hotlines"),
    "risk": ("risk", "risk_state"),
    "crisis": ("crisis", "is_crisis", "blocked"),
    # 话术 2.0：「了解」条目跳转目标（k-doctor-visit / k-never-told）
    "learn_hint": ("learn_hint", "learn_target", "learn_id"),
    "degraded": ("degraded", "fallback", "is_demo"),
    "latency_ms": ("latency_ms", "elapsed_ms", "cost_ms"),
}

# mode → 侧栏显示的名字。队长说 routed 事件要在侧栏高亮 resp.mode，
# 而 resp.mode 是英文枚举，直接显示会露怯，所以在这里翻一次。
MODE_LABEL = {
    "companion": "陪伴",
    "emotional": "陪伴",
    "emotional_first_aid": "情绪急救",
    "daily_qa": "日常问答",
    "family_translate": "家庭翻译",
    "family": "家庭",
    "knowledge": "知识",
    "crisis": "危机",
    "medication": "用药边界",
    # 话术 2.0：T 分支（创伤性分娩）单独一个名字，不能显示成「情绪急救」
    "t_branch": "产伤陪伴",
    # screening 直译成「筛查」会撞口径红线，这里说人话
    "screening": "了解近况",
    "refusal": "尊重拒绝",
    "fallback": "兜底",
    "": "—",
}

CRISIS_LEVELS = {"high", "critical", "severe"}


@dataclass
class Reply:
    """界面唯一消费的结构。缺字段一律给默认值，绝不抛异常。"""

    text: str = ""
    mode: str = ""
    events: List[Dict[str, Any]] = field(default_factory=list)
    family_card: Optional[Dict[str, Any]] = None
    medical_summary_card: Optional[Dict[str, Any]] = None
    # 队长后端专有：她想让家人/医生看到的那段话，和热线号码
    proxy_text: str = ""
    helpline: Dict[str, Any] = field(default_factory=dict)
    risk: Dict[str, Any] = field(default_factory=dict)
    crisis: bool = False
    degraded: bool = False
    latency_ms: int = 0
    # 话术 2.0：对话末尾「在『了解』里看完整版」的目标条目 id
    learn_hint: str = ""
    raw: Any = None

    # ---- 给界面用的派生属性 ----
    @property
    def mode_label(self) -> str:
        return MODE_LABEL.get((self.mode or "").lower(), self.mode or "—")

    @property
    def risk_level(self) -> str:
        return str(self.risk.get("level", "") or "")

    @property
    def risk_score(self) -> float:
        try:
            return float(self.risk.get("score", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0


def _pick(obj: Any, *names: str) -> Any:
    """dict / 对象 / dataclass 都能取，取不到返回 None。"""
    for n in names:
        if isinstance(obj, dict):
            if obj.get(n) is not None:
                return obj[n]
        else:
            v = getattr(obj, n, None)
            if v is not None:
                return v
    return None


def _nested(obj: Any, key: str) -> Any:
    """兼容 resp.cards["family_card"] 这种嵌套写法。"""
    cards = _pick(obj, "cards", "card_payload")
    if isinstance(cards, dict) and cards.get(key) is not None:
        return cards[key]
    return None


def _as_dict(v: Any) -> Optional[Dict[str, Any]]:
    if v is None:
        return None
    if isinstance(v, dict):
        return v
    # 卡片可能是个小对象
    if hasattr(v, "__dict__"):
        return {k: x for k, x in vars(v).items() if not k.startswith("_")}
    if isinstance(v, str):
        return {"text": v}
    return None


# 话术 2.0：T 分支（创伤性分娩）本质是陪伴，不是危机。
# 文档 8.2-B 明确「本分支本身不触发危机」，所以它绝不能把这个词点亮。
NON_CRISIS_MODES = {"t_branch"}


def _looks_crisis(mode: str, events: List[Dict[str, Any]], risk: Dict[str, Any]) -> bool:
    m = (mode or "").lower()
    if m in NON_CRISIS_MODES:
        return False
    ts = {str(e.get("type")) for e in events if isinstance(e, dict)}
    # 队长的口径（crisis_detected / helpline / proxy_text_ready）和本地内核（crisis / gate）都要认
    if ts & {"crisis", "crisis_detected", "proxy_text_ready"}:
        return True
    if any(isinstance(e, dict) and e.get("type") == "gate" and e.get("hit") for e in events):
        return True
    if m == "crisis":
        return True
    return str(risk.get("level", "")).lower() in CRISIS_LEVELS


def coerce(obj: Any) -> Reply:
    """把 orch.handle() 的返回值压平。任何结构都能进来，不崩。"""
    if obj is None:
        return Reply(text="（后端返回了空值——先看它是不是抛了异常）", mode="fallback", degraded=True)

    if isinstance(obj, str):
        return Reply(text=obj)

    text = _pick(obj, *MAP["text"]) or ""
    mode = str(_pick(obj, *MAP["mode"]) or "")
    events = _pick(obj, *MAP["events"]) or []
    if not isinstance(events, list):
        events = list(events) if hasattr(events, "__iter__") else []

    fam = _as_dict(_pick(obj, *MAP["family_card"])) or _as_dict(_nested(obj, "family_card"))
    med = _as_dict(_pick(obj, *MAP["medical_summary_card"])) or _as_dict(
        _nested(obj, "medical_summary_card")
    )
    if med is None:
        med = _as_dict(_nested(obj, "doctor_summary"))

    risk = _as_dict(_pick(obj, *MAP["risk"])) or {}
    # 有些后端把 risk 直接摊在顶层
    if not risk and _pick(obj, "risk_score") is not None:
        risk = {"score": _pick(obj, "risk_score"), "level": _pick(obj, "risk_level") or ""}

    evs = [e for e in events if isinstance(e, dict)]
    proxy = _pick(obj, *MAP["proxy_text"])
    helpline = _as_dict(_pick(obj, *MAP["helpline"])) or {}
    # 事件里没给号码时，从 proxy_text_ready / helpline 事件里捞
    if not helpline:
        for e in evs:
            if str(e.get("type")) in ("helpline", "crisis_detected"):
                got = {k: e[k] for k in ("number", "emergency", "hotline") if e.get(k)}
                if got:
                    helpline = got
                    break

    learn_hint = str(_pick(obj, *MAP["learn_hint"]) or "").strip()

    crisis = bool(_pick(obj, *MAP["crisis"])) or _looks_crisis(mode, evs, risk)
    # 双保险：T 分支即便后端误标 crisis，这里也压回去
    if (mode or "").lower() in NON_CRISIS_MODES:
        crisis = False
    degraded = bool(_pick(obj, *MAP["degraded"])) or any(
        isinstance(e, dict) and e.get("type") == "degrade" for e in events
    )

    try:
        latency = int(_pick(obj, *MAP["latency_ms"]) or 0)
    except (TypeError, ValueError):
        latency = 0

    return Reply(
        text=str(text).strip(),
        mode=mode,
        events=evs,
        family_card=fam,
        medical_summary_card=med,
        proxy_text=str(proxy).strip() if isinstance(proxy, str) else "",
        helpline=helpline,
        risk=risk,
        crisis=crisis,
        degraded=degraded,
        latency_ms=latency,
        learn_hint=learn_hint,
        raw=obj,
    )


# ---------------------------------------------------------------------------
# 卡片：不猜块数，按「已知键 → 中文标签」渲染，未知键兜底显示
# ---------------------------------------------------------------------------
FAMILY_LABELS = {
    "need": "她需要",
    "action": "你可以做",
    "why": "为什么是这一条",
    "tone": "语气提示",
    "today": "今天能做的一件",
    "dont_say": "这周先别说的",
    "time": "她可能需要的时间",
    "watch": "可以留意的",
    "focus": "这次的重点",
    "request": "她的请求",
    "feeling": "她此刻的感受",
    "do": "你可以做的",
    "avoid": "先别做的",
    "note": "备注",
}

MED_LABELS = {
    "chief": "主诉",
    "complaint": "主诉",
    "duration": "持续时间",
    "days": "持续时间",
    "function": "功能影响",
    "function_impact": "功能影响",
    "signals": "风险信号",
    "warning": "风险信号",
    "sleep": "睡眠",
    "appetite": "食欲",
    "timeline": "时间线",
    "summary": "摘要",
    "text": "摘要",
    "suggestion": "建议",
    "note": "备注",
}

# 这些键是元信息，不进卡片正文
META_KEYS = {
    "card_id", "created_day", "requires_confirm", "auto_push", "status", "blocks",
    "source", "raw_words_hidden", "guard_blocked", "tone_safe", "ts", "kind", "type",
}

_BLOCK_KEY = ("label", "k", "key", "title", "name", "heading")
_BLOCK_VAL = ("text", "v", "value", "body", "content", "desc", "description")


def _labels_for(kind: str) -> Dict[str, str]:
    return MED_LABELS if kind == "med" else FAMILY_LABELS


def card_blocks(card: Optional[Dict[str, Any]], kind: str = "family") -> List[tuple]:
    """卡片 → [(标签, 正文)]。

    队长给的卡是 `blocks 四块`，本地内核给的是平铺键值——两种都认。
    有几块渲染几块，不假设一定是三块或四块。
    """
    if not card:
        return []
    labels = _labels_for(kind)

    blocks = card.get("blocks")
    if isinstance(blocks, dict):
        blocks = [{"label": k, "text": v} for k, v in blocks.items()]
    if isinstance(blocks, list) and blocks:
        out: List[tuple] = []
        for b in blocks:
            if isinstance(b, dict):
                k = next((b[n] for n in _BLOCK_KEY if b.get(n)), "")
                v = next((b[n] for n in _BLOCK_VAL if b.get(n) is not None), "")
                out.append((labels.get(str(k), str(k) or "—"), str(v).strip()))
            elif isinstance(b, (str, int, float)):
                out.append(("—", str(b).strip()))
        return [(k, v) for k, v in out if v]

    out = []
    for k, v in card.items():
        if k in META_KEYS or not isinstance(v, (str, int, float)):
            continue
        txt = str(v).strip()
        if not txt:
            continue
        out.append((labels.get(k, k), txt))
    return out


def card_meta(card: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not card:
        return {}
    return {k: v for k, v in card.items() if k in META_KEYS}
