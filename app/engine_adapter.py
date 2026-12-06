"""后端适配层：界面只认 `orch.handle(text, state) -> resp`。

两条路，按顺序试：
1. 队长的编排器 —— 用环境变量指过来，一行切换，不改 UI：
       set WARMISLE_ORCH=orchestrator:get_orchestrator
       （模块名:工厂函数；工厂返回的对象只要有 handle(text, state) 就够）
2. 本地内核 —— 仓库里的 `warmisle.agent.handle`，零依赖、断网也能跑，
   事件流是真的（gate / intent / risk / probe / llm / degrade / turn_end），
   不是前端动画。队长后端没到位时，界面靠它先跑通联调和录屏。

`status()` 会如实说明现在挂的是哪一个——界面上永远看得见，不装作接了真后端。
"""

from __future__ import annotations

import importlib
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[1]  # 仓库根（warmisle/）
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class LocalOrch:
    """把仓库里的内核包成 handle(text, state) 的形状。"""

    name = "本地内核 warmisle.agent"
    kind = "local"

    def __init__(self) -> None:
        from warmisle import agent as _agent
        from warmisle import config as _config
        from warmisle.llm import LLM
        from warmisle.state import State

        self._agent = _agent
        self.cfg = _config.load()
        self.state = State()
        self.llm = LLM(self.cfg, _config.api_key(self.cfg))
        self.live = bool(self.llm.live)
        self.degraded_reason = "" if self.live else "未配置 API key，走 DemoFallback"

    def handle(self, text: str, state: Any = None) -> Dict[str, Any]:
        st = state if state is not None else self.state
        return self._agent.handle(text, st, self.cfg, self.llm)

    def reset(self) -> None:
        from warmisle.state import State

        self.state = State()

    def seed(self, kind: str = "day3") -> None:
        """演示设定。

        family_card 的触发是「风险到线 且 连续 N 天中风险」——那是按天算的，
        三分钟里不可能自然攒出来。所以演示前把状态预置到某一天。
        这不是编数据：第 6 天本来就该是这样，只是把七天压进三分钟。
        预置了哪几项，界面上会原样写出来。
        """
        self.reset()
        if kind == "day6":
            self.state.postpartum_day = 96
            self.state.flags["consecutive_low_days"] = 2
            self.state.facts["night_wakes"] = 3

    def seed_note(self, kind: str = "day3") -> str:
        if kind == "day6":
            return "第 96 天 · 连续 2 天中风险 · 夜醒 3 次"
        return "第 12 天 · 无预置（自然状态）"


class RemoteOrch:
    """队长那边任何实现了 handle(text, state) 的对象，包一层即可。"""

    kind = "remote"

    def __init__(self, obj: Any, spec: str) -> None:
        self._obj = obj
        self.name = f"外部编排器 {spec}"
        # 透传外层内核的真实状态：不能在这里硬写 True，否则没配 Key 时
        # /api/status 会显示 live=true，但回复其实是 DemoFallback。
        self.live = bool(getattr(obj, "live", True))
        self.degraded_reason = str(getattr(obj, "degraded_reason", "") or "")

    def handle(self, text: str, state: Any = None) -> Any:
        return self._obj.handle(text, state)

    def reset(self) -> None:
        fn = getattr(self._obj, "reset", None)
        if callable(fn):
            fn()

    def replay(self, messages: Any = None) -> int:
        """v1.43：把账号历史灌回对话记忆，不调模型、不算额度。

        RemoteOrch 是白名单式转发，不在这里显式代理的话，哪怕内层实现了
        replay 也调不到——现象就是 /api/context/replay 回了「当前内核不支持回放」，
        看起来像后端没接，实际是代理层少写了一行。

        内层没实现时返回 -1 而不是 0：0 与"回放成功但历史是空的"撞在同一个
        值上，调用方就没法区分"没这个能力"和"确实没东西可回放"。
        """
        fn = getattr(self._obj, "replay", None)
        if not callable(fn):
            return -1
        try:
            return int(fn(messages or []) or 0)
        except Exception as exc:  # noqa: BLE001
            print(f"[web] 回放上下文失败：{exc}", file=sys.stderr)
            return -1

    def seed(self, kind: str = "day3") -> None:
        # 队长那边只要提供 seed(day) 或 set_day(n)，这里就能对上；没有就跳过。
        for name in ("seed", "set_scenario"):
            fn = getattr(self._obj, name, None)
            if callable(fn):
                try:
                    fn(kind)
                    return
                except Exception:  # noqa: BLE001
                    return
        fn = getattr(self._obj, "set_day", None)
        if callable(fn):
            try:
                fn(96 if kind == "day6" else 12)
            except Exception:  # noqa: BLE001
                pass

    def seed_note(self, kind: str = "day3") -> str:
        return "外部编排器：预置由它自己决定" if kind == "day6" else "外部编排器默认状态"

    def daily_question(self, state: Any = None) -> str:
        """每日一问。队长后端有这个接口，没有就返回空串，界面自己决定要不要显示。"""
        fn = getattr(self._obj, "daily_question", None)
        if not callable(fn):
            return ""
        try:
            return str(fn(state) or "").strip()
        except Exception:  # noqa: BLE001
            return ""


def _load_remote(spec: str) -> Optional[Any]:
    mod_name, _, attr = spec.partition(":")
    attr = attr or "get_orchestrator"
    try:
        mod = importlib.import_module(mod_name)
    except Exception as exc:  # noqa: BLE001
        print(f"[orch] 导入 {mod_name} 失败：{exc}", file=sys.stderr)
        return None
    factory = getattr(mod, attr, None)
    if factory is None:
        print(f"[orch] {mod_name} 里没有 {attr}", file=sys.stderr)
        return None
    try:
        obj = factory() if callable(factory) else factory
    except Exception as exc:  # noqa: BLE001
        print(f"[orch] 调用 {attr}() 失败：{exc}", file=sys.stderr)
        return None
    if not hasattr(obj, "handle"):
        print(f"[orch] {attr}() 的返回值没有 handle()", file=sys.stderr)
        return None
    return obj


_CACHE: Dict[str, Any] = {}


def new_orch(force: str = "") -> Any:
    """**每个会话一个新的编排器实例。**

    这是公网部署的硬要求：`LocalOrch` 里装着一份 `state`，如果全站共用一份，
    评委 A、B、C 同时打开就会互相串话，谁点「清空」全清。所以界面层不从缓存取，
    而是把它存在 `st.session_state` 里（Streamlit 的 session 天然按浏览器标签隔离）。
    """
    spec = (force or os.getenv("WARMISLE_ORCH", "")).strip()
    if spec and spec != "local":
        obj = _load_remote(spec)
        if obj is not None:
            return RemoteOrch(obj, spec)
    return LocalOrch()


def get_orch(force: str = "") -> Any:
    """进程级单例。只给脚本/测试用，**界面不要用这个**（会在多用户间共享状态）。"""
    spec = (force or os.getenv("WARMISLE_ORCH", "")).strip()
    key = spec or "__local__"
    if key in _CACHE:
        return _CACHE[key]

    if spec and spec != "local":
        obj = _load_remote(spec)
        if obj is not None:
            _CACHE[key] = RemoteOrch(obj, spec)
            return _CACHE[key]

    _CACHE[key] = LocalOrch()
    return _CACHE[key]


def reset_all() -> None:
    for o in _CACHE.values():
        try:
            o.reset()
        except Exception:  # noqa: BLE001
            pass


def status(orch: Any) -> Dict[str, Any]:
    return {
        "name": getattr(orch, "name", type(orch).__name__),
        "kind": getattr(orch, "kind", "unknown"),
        "live": bool(getattr(orch, "live", False)),
        "note": getattr(orch, "degraded_reason", ""),
        "env": os.getenv("WARMISLE_ORCH", "") or "(未设置，用本地内核)",
    }


def call(orch: Any, text: str, state: Any = None) -> tuple:
    """统一入口：计时 + 兜住异常。界面永远不会因为后端抛错而白屏。"""
    t0 = time.time()
    try:
        raw = orch.handle(text, state)
    except Exception as exc:  # noqa: BLE001
        from app.contract import Reply

        return Reply(
            text=f"这一轮没跑通：`{type(exc).__name__}: {exc}`\n\n"
                 "——界面没有崩，说明适配层兜住了。先把这段报错发给队长。",
            mode="fallback",
            degraded=True,
            latency_ms=int((time.time() - t0) * 1000),
        ), 0.0
    return raw, time.time() - t0
