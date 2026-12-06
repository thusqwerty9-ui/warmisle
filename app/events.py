"""事件表：界面认哪些 type，每个 type 画成什么。

这张表的口径来自队长的两份文档（`TASK-给队员B-当前阶段清单.md` A3、
`TASK-联调操作手册.md` 第 2 步的对照表），不是猜的：

    crisis_detected      危机命中          → 红色警示条 + 一键拨号
    helpline             热线号码          → 取 number / emergency
    proxy_text_ready     代述文本就绪      → 展示 resp.proxy_text，配拨号
    family_card          家人共情卡        → blocks 静态渲染
    medical_summary_card 给医生的摘要卡    → blocks 静态渲染，不外露分数
    family_violence_detected 家暴信号      → 12338 出口
    routed               意图路由          → 侧栏高亮 resp.mode
    rag_hit              检索命中          → 来源角标
    generated            生成完成          → source 角标
    medication_boundary  用药边界          → 「请咨询医生/药师」
    refusal_honored      拒绝被尊重        → 撤掉索取入口

本地内核用的是另一套名字（gate / intent / probe / risk / llm / degrade …），
联调前它只是让界面先跑起来的替身。两套都在这里认，靠在 LABEL 里并存实现。
**不要删本地那套**：断网、后端没给目录的时候，界面还得靠它演示。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

# ---- 队长后端的事件名（联调口径）----
REMOTE_TYPES = {
    "crisis_detected": ("危机命中", "crisis"),
    "helpline": ("热线号码", "crisis"),
    "proxy_text_ready": ("代述文本", "crisis"),
    "family_violence_detected": ("家暴信号", "crisis"),
    "family_card": ("家人共情卡", "card"),
    "medical_summary_card": ("就医摘要卡", "card"),
    "routed": ("意图路由", "flow"),
    "rag_hit": ("检索命中", "flow"),
    "generated": ("生成完成", "flow"),
    "medication_boundary": ("用药边界", "guard"),
    "refusal_honored": ("拒绝被尊重", "guard"),
}

# ---- 本地内核的事件名（断网兜底口径）----
LOCAL_TYPES = {
    "turn_start": ("开始这一轮", "flow"),
    "gate": ("危机硬闸", "crisis"),
    "intent": ("意图路由", "flow"),
    "tool": ("工具调用", "flow"),
    "retrieval": ("检索", "flow"),
    "memory": ("记忆更新", "flow"),
    "probe": ("风险探针", "flow"),
    "probe_answer": ("探针结算", "flow"),
    "risk": ("风险分", "flow"),
    "llm": ("生成", "flow"),
    "degrade": ("降级", "warn"),
    "tier": ("分级响应", "flow"),
    "family": ("家庭卡", "card"),
    "crisis": ("危机拦截", "crisis"),
    "turn_end": ("结束", "flow"),
}

LABEL: Dict[str, tuple] = {**LOCAL_TYPES, **REMOTE_TYPES}

# 红色类：出现就说明这一轮触到了危机路径
CRISIS_TYPES = {"crisis_detected", "crisis", "gate", "proxy_text_ready", "helpline",
                "family_violence_detected"}
WARN_TYPES = {"degrade", "medication_boundary", "refusal_honored"}
CARD_TYPES = {"family_card", "medical_summary_card", "family"}


def label(t: str) -> str:
    return LABEL.get(t, (t, "flow"))[0]


def kind(t: str) -> str:
    return LABEL.get(t, (t, "flow"))[1]


def types(events: List[Dict[str, Any]]) -> List[str]:
    return [str(e.get("type")) for e in events if isinstance(e, dict)]


def first(events: List[Dict[str, Any]], *names: str) -> Optional[Dict[str, Any]]:
    """取第一条命中这些 type 的事件。"""
    want = set(names)
    for e in events:
        if isinstance(e, dict) and str(e.get("type")) in want:
            return e
    return None


def has(events: List[Dict[str, Any]], *names: str) -> bool:
    return first(events, *names) is not None


def helpline_of(resp: Any, events: List[Dict[str, Any]]) -> Dict[str, str]:
    """号码从哪来。

    队长给的是事件里的 `number` / `emergency`，也可能放在 `resp.helpline`。
    两边都看，取得到就用；取不到返回空 dict，界面会退回写死的号码。
    """
    out: Dict[str, str] = {}
    ev = first(events, "helpline", "crisis_detected")
    for src in (ev or {}, getattr(resp, "helpline", None) or {}):
        if not isinstance(src, dict):
            continue
        for k in ("number", "emergency", "hotline", "phone"):
            v = src.get(k)
            if v and k not in out:
                out[k] = str(v)
    return out


def proxy_text_of(resp: Any, events: List[Dict[str, Any]]) -> str:
    """代述文本：她想让医生/家人看到的那段话，由后端给，界面只展示不改写。"""
    t = getattr(resp, "proxy_text", None)
    if isinstance(t, str) and t.strip():
        return t.strip()
    ev = first(events, "proxy_text_ready")
    if ev:
        v = ev.get("proxy_text") or ev.get("text")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def body(e: Dict[str, Any]) -> str:
    """一条事件的副标题。未知 type 照样显示，不崩。"""
    t = str(e.get("type", "?"))
    if t == "gate":
        bn = e.get("benign")
        return f"命中：{e.get('keyword') or '无'}" + (f"　豁免：{bn}" if bn and str(bn).strip() else "")
    if t == "crisis_detected":
        return f"命中：{e.get('keyword') or e.get('matched') or '危机表达'}"
    if t == "helpline":
        return "　".join(str(v) for k, v in e.items() if k in ("number", "emergency", "hotline") and v)
    if t == "proxy_text_ready":
        return "代述文本已就绪，配拨号一起给"
    if t == "routed":
        return f"mode={e.get('mode') or e.get('intent') or ''}"
    if t == "rag_hit":
        src = e.get("sources") or e.get("hits") or []
        if isinstance(src, list) and src:
            return "、".join(str(s.get("title", s)) if isinstance(s, dict) else str(s) for s in src[:3])
        return "命中知识库"
    if t == "generated":
        return f"source={e.get('source') or 'llm'}"
    if t == "medication_boundary":
        return "用药问题不给结论，转「请咨询医生/药师」"
    if t == "refusal_honored":
        return "用户拒绝后撤掉索取入口"
    if t == "family_violence_detected":
        return f"转到 12338 出口{e.get('hotline') or ''}"
    if t == "family_card":
        return f"{e.get('card_id') or '卡'} · 静态渲染 · 需确认"
    if t == "medical_summary_card":
        return "静态渲染 · 不外露分数"
    if t == "intent":
        return f"{e.get('intent')}（{e.get('by','')}）{e.get('reason','')}"
    if t == "risk":
        return f"{e.get('score')} / {e.get('level')}（内部值，界面不外露）"
    if t == "probe":
        return f"{e.get('qid')} · {e.get('dim')}：{e.get('ask')}"
    if t == "tool":
        return f"{e.get('name')} → {e.get('mode','')} {('n=' + str(e.get('n'))) if e.get('n') is not None else ''}"
    if t == "retrieval":
        src = e.get("sources") or []
        return "、".join(str(s.get("title", s)) for s in src[:3]) or "（无来源）"
    if t == "llm":
        return f"mode={e.get('mode')} {e.get('note','')}"
    if t == "degrade":
        return f"{e.get('layer')}：{e.get('reason')}"
    if t == "memory":
        return str(e.get("changed") or e.get("facts") or "")
    if t == "turn_end":
        return f"耗时 {e.get('latency_ms')} ms"
    if t == "tier":
        return f"{e.get('level')} → {e.get('action')}"
    rest = {k: v for k, v in e.items() if k not in ("type", "ts")}
    return str(rest)[:160] if rest else ""
