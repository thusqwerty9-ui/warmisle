"""nuanyu 真内核 ↔ 队员 B 网站的桥接层。

用法（在 warmisle/ 目录执行）：
    WARMISLE_ORCH=nuanyu_bridge:get_orchestrator python web.py

Key 不经过这里：nuanyu 的 load_config() 自己从 nuanyu/.env 读取。
本文件只负责把 Response 压成队员 B 契约层认得的形状。
"""

from __future__ import annotations

import importlib.util
import os
import sys
from datetime import date, timedelta
from pathlib import Path

_NUANYU = Path(
    os.getenv("NUANYU_ROOT", str(Path(__file__).resolve().parent / "nuanyu"))
).expanduser()
if not (_NUANYU / "app" / "core" / "orchestrator.py").is_file():
    raise RuntimeError(f"找不到 nuanyu 内核目录：{_NUANYU}（可用 NUANYU_ROOT 指定）")

# 队员 B 的项目也有一个 app/ 包（契约层），不能用 sys.path 抢名字。
# 把 nuanyu 的 app 包以别名 nuanyu_core 加载，内部相对导入照常工作。
_PKG = "nuanyu_core"
if _PKG not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        _PKG,
        _NUANYU / "app" / "__init__.py",
        submodule_search_locations=[str(_NUANYU / "app")],
    )
    _module = importlib.util.module_from_spec(_spec)
    sys.modules[_PKG] = _module
    _spec.loader.exec_module(_module)

from nuanyu_core.core.memory import SessionState  # noqa: E402
from nuanyu_core.core.orchestrator import Orchestrator  # noqa: E402

_FAMILY_LABELS = ("她需要", "她正在经历", "今天你可以做", "今天你已经做到")
_MED_LABELS = ("就诊背景", "自述困扰", "持续情况", "希望医生评估", "说明")


def _blocks(values, labels):
    return [
        {"k": labels[i] if i < len(labels) else f"第 {i + 1} 条", "v": str(v)}
        for i, v in enumerate(values)
    ]


class NuanyuOrch:
    """ Every web session gets one instance, so memory stays per-visitor. """

    name = "nuanyu 真内核 · 智谱 GLM + 规则硬闸 + EPDS 隐形筛查"
    kind = "remote"

    def __init__(self):
        self._orch = Orchestrator()
        self._state = SessionState()
        # live 必须反映真实 Key 状态：没配 Key 时内核会走 DemoFallback，
        # 如果这里硬写 True，/api/status 会骗人（看起来接了 AI，其实回的是预置话术）。
        self.live = bool(os.environ.get("ZHIPU_API_KEY", "").strip())
        self.degraded_reason = "" if self.live else "未配置 API key，走本地兜底话术"

    def handle(self, text: str, state=None) -> dict:
        resp = self._orch.handle(text, self._state)
        events = list(resp.events)

        # 契约层不认 sources 字段，塞进 events 让「它在想什么」面板能看到引用
        src = getattr(resp, "sources", None) or []
        if src:
            events.append({
                "type": "retrieval",
                "sources": [
                    {"title": str(x.get("title") or x.get("name") or x)[:60]}
                    if isinstance(x, dict) else {"title": str(x)[:60]}
                    for x in src[:5]
                ],
            })

        family = None
        medical = None
        for ev in events:
            t = ev.get("type")
            if t == "family_card" and isinstance(ev.get("blocks"), list):
                family = {
                    "card_id": "family",
                    "status": "草案 · 需你确认后才会发",
                    "blocks": _blocks(ev["blocks"], _FAMILY_LABELS),
                }
            elif t == "medical_summary_card" and isinstance(ev.get("blocks"), list):
                vals = ev["blocks"]
                medical = {
                    "text": "  ".join(str(v) for v in vals),
                    "blocks": _blocks(vals, _MED_LABELS),
                }

        return {
            "reply": resp.reply,
            "mode": resp.mode,
            "events": events,
            "sources": resp.sources,
            "llm_source": resp.llm_source,
            "family_card": family,
            "medical_summary_card": medical,
            "proxy_text": resp.proxy_text,
            "helpline": (
                {"number": resp.helpline, "emergency": "110/120"}
                if resp.helpline else {}
            ),
            # 话术 2.0：对话里问到就医四件套 / 产前信息空白时，回复末尾挂「了解」入口。
            # 值是条目 id（k-doctor-visit / k-never-told），前端据此展开对应条目。
            "learn_hint": getattr(resp, "learn_hint", "") or "",
            "night": bool(getattr(resp, "night", False)),
            # 分级是内部用的，绝不把分数/等级交给界面
            "risk": {},
            # T 分支不是危机：这里必须显式为 False，避免契约层按 mode 名猜。
            # （契约层也加了白名单，两处都挡住才放心。）
            "t_branch": resp.mode == "t_branch",
            "crisis": resp.mode in ("crisis", "family_violence"),
            "degraded": resp.llm_source == "fallback",
            "latency_ms": 0,
        }

    def reset(self) -> None:
        self._state = SessionState()

    def replay(self, messages) -> int:
        """把账号历史灌进对话记忆，**不触发模型、不产生回复**。

        为什么不能改成逐条走 handle()：
          1. 每条都会真的调一次模型，翻一段历史等于烧掉几十次额度；
          2. 每条都会往 history 里追加，再算一遍 EPDS，把风险标记也重放一遍；
          3. 那不是"恢复记忆"，是"重新经历一遍"。

        所以直接写 `history`，格式与 `memory.update()` 写入的一致
        （`{"role": "user"|"assistant", "content": ...}`），并沿用内核自己的
        `[-20:]` 裁剪口径——内核只读最近 20 条，灌更多也是白占内存。

        返回真正写进去的条数，便于前端与验收脚本断言。
        """
        rows = []
        for m in messages or []:
            if not isinstance(m, dict):
                continue
            text = str(m.get("text") or "").strip()
            if not text:
                continue
            role = "user" if str(m.get("role")) == "me" else "assistant"
            rows.append({"role": role, "content": text[:4000]})
        if not rows:
            return 0
        self._state.history = (list(self._state.history) + rows)[-20:]
        return len(rows)

    def seed(self, kind: str = "day3") -> None:
        if kind == "day6":
            self._state.epds.start = (date.today() - timedelta(days=5)).isoformat()
            # 标记为预置：摘要卡不写「连续 N 天」（那是假病程，不能给医生看）
            self._state.epds.seeded = True

    def seed_note(self, kind: str = "day3") -> str:
        return (
            "第 6 天 · 连续低落预置（仅演示）"
            if kind == "day6" else "第 1 天 · 自然状态"
        )

    def daily_question(self, state=None) -> str:
        return self._orch.daily_question(self._state)


def get_orchestrator():
    return NuanyuOrch()
