"""对话记忆（TDD 3.6）：情绪日志、风险标记、用户画像摘要。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .epds import EPDSState


@dataclass
class SessionState:
    history: list[dict[str, str]] = field(default_factory=list)
    emotion_log: list[dict[str, str]] = field(default_factory=list)
    risk_flags: list[str] = field(default_factory=list)
    profile: dict[str, str] = field(default_factory=dict)
    epds: EPDSState = field(default_factory=EPDSState)

    def summary(self) -> str:
        parts = []
        if self.profile:
            parts.append("；".join(f"{k}:{v}" for k, v in self.profile.items()))
        if self.emotion_log:
            recent = self.emotion_log[-3:]
            parts.append("近期情绪：" + "、".join(e["mood"] for e in recent))
        return "；".join(parts)


def update(state: SessionState, user_text: str, mode: str, reply: str, risk: str = "") -> SessionState:
    state.history.append({"role": "user", "content": user_text})
    state.history.append({"role": "assistant", "content": reply})
    state.history = state.history[-20:]

    mood_map = {
        "emotional_first_aid": "低落/焦虑",
        "family_translate": "关系困扰",
        "screening": "关注心理状态",
        "continuous_low": "连续低落",
        "memory_probe": "续话求助",
        "crisis": "高危",
        "family_violence": "家庭安全",
        "daily_qa": "求信息",
        "chitchat": "放松",
        "self_blame": "自责",
    }
    state.emotion_log.append({
        "time": datetime.now().isoformat(timespec="minutes"),
        "mode": mode,
        "mood": mood_map.get(mode, "一般"),
    })
    if risk == "high" and "高危" not in state.risk_flags:
        state.risk_flags.append("高危")
    elif risk == "family_violence" and "家暴风险" not in state.risk_flags:
        state.risk_flags.append("家暴风险")
    elif risk == "intrusive" and "侵入性念头" not in state.risk_flags:
        state.risk_flags.append("侵入性念头")
    return state
