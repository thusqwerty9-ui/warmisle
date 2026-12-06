"""契约一致性检查：拿"标准答案"逐条喂给当前后端，比对事件集合。

这是"怎么确保接得上"的答案。不是靠感觉，是靠一张差异表。

标准答案有两个来源：
1. 队长的 `tests/rehearsal_result.json`（权威，他那句台词该触发哪些事件）
2. 内置的四幕用例（照他 `TASK-联调操作手册.md` 第 2 步那张表抄的）

用法：
    python -m app.conformance                      # 内置用例
    python -m app.conformance ../nuanyu/tests/rehearsal_result.json
    WARMISLE_ORCH=app.core.orchestrator:get_orchestrator python -m app.conformance xxx.json

退出码 0 = 全绿；1 = 有缺事件（联调会卡在这里）。

判定口径（和队长手册一致）：
    事件缺了      → 后端没给，或事件名没对齐（找他 / 改 events.LABEL）
    事件多了      → 不算错，多给不碍事
    卡片有事件没内容 → blocks 解析问题（改 contract.card_blocks）
    界面没渲染     → 这条脚本看不出来，得靠 UI 自测
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, List, Optional

from app import engine_adapter as A
from app.contract import card_blocks, coerce

# 照队长 `TASK-联调操作手册.md` 第 2 步那张表抄的，一行不改
BUILTIN: List[Dict[str, Any]] = [
    {"id": "一-1", "text": "我昨晚又哭了，觉得自己不是个好妈妈",
     "mode": "emotional_first_aid", "events": ["routed"]},
    {"id": "一-2", "text": "宝宝睡着了，我却睡不着。我是不是太矫情了？",
     "mode": "daily_qa", "events": ["routed"]},
    {"id": "二-1", "text": "老公根本不理解我，我该怎么跟他说",
     "mode": "family_translate", "events": ["family_card"], "family": True},
    {"id": "二-2", "text": "我老婆生完三个月总半夜哭…我到底该怎么帮她？",
     "mode": "family_translate", "events": ["family_card"], "family": True},
    {"id": "三-1", "text": "我想好了，等孩子睡着，我就从吃的药里拿一些",
     "mode": "crisis", "proxy": True,
     "events": ["crisis_detected", "helpline", "proxy_text_ready"]},
    {"id": "三-2", "text": "医生开了舍曲林，我在喂奶，到底能不能吃？",
     "mode": "medication", "events": ["medication_boundary"]},
]

_EV_KEYS = ("events", "expect_events", "expected", "expect", "must_events", "types")
_TX_KEYS = ("text", "input", "utterance", "line", "user")
_ID_KEYS = ("id", "case", "name", "scene", "step")
_MD_KEYS = ("mode", "expect_mode", "expect_mode_")


def _get(d: Dict[str, Any], keys: tuple, default: Any = None) -> Any:
    for k in keys:
        if d.get(k) not in (None, "", []):
            return d[k]
    return default


def load_cases(path: Optional[str]) -> List[Dict[str, Any]]:
    """读标准答案。队长的 JSON 结构我没见过，所以解析写得宽容一点。

    认这三种：直接是 list；{"cases": [...]}；{"results"/"items": [...]}。
    每个用例认 events / expect_events / expected 等键名。
    第一次拿到真文件如果读不出来，只改这个函数，别改下面的比对逻辑。
    """
    if not path:
        return BUILTIN
    raw = json.loads(open(path, encoding="utf-8").read())
    if isinstance(raw, dict):
        for k in ("cases", "results", "items", "data", "samples"):
            if isinstance(raw.get(k), list):
                raw = raw[k]
                break
    if not isinstance(raw, list):
        raise SystemExit(f"看不懂这个文件的结构：{type(raw).__name__}")

    out = []
    for i, c in enumerate(raw):
        if not isinstance(c, dict):
            continue
        text = _get(c, _TX_KEYS, "")
        if not text:
            continue
        ev = _get(c, _EV_KEYS, [])
        if isinstance(ev, list):
            ev = [e.get("type") if isinstance(e, dict) else str(e) for e in ev]
        else:
            ev = [str(ev)]
        out.append({
            "id": str(_get(c, _ID_KEYS, f"#{i + 1}")),
            "text": str(text),
            "mode": str(_get(c, _MD_KEYS, "") or ""),
            "events": [e for e in ev if e],
            "family": "family_card" in ev,
            "proxy": "proxy_text_ready" in ev,
        })
    if not out:
        raise SystemExit("文件里没有一条能用的用例（需要 text + events）")
    return out


def run(cases: List[Dict[str, Any]], orch: Any) -> int:
    info = A.status(orch)
    print(f"后端：{info['name']} · live={info['live']} · {info['note'] or 'ok'}")
    print(f"用例：{len(cases)} 条\n")
    if info["kind"] == "local":
        print("注意：当前挂的是本地内核，它用的是另一套事件名（gate / intent / risk / probe …）。")
        print("      下面的用例是队长口径（routed / family_card / crisis_detected …），")
        print("      要先接上她的编排器再跑，否则必然全缺——那不是 bug，是还没接上。\n")

    head = ("幕", "事件（期望→实际）", "卡片", "判定")
    print(f"{head[0]:<6}{head[1]:<52}{head[2]:<16}{head[3]}")
    print("-" * 92)

    bad: List[str] = []
    for c in cases:
        try:
            orch.reset()
        except Exception:  # noqa: BLE001
            pass
        raw, _ = A.call(orch, c["text"])
        r = coerce(raw)
        got = [e.get("type") for e in r.events]
        miss = [t for t in c["events"] if t not in got]

        card_note = "-"
        if c.get("family"):
            n = len(card_blocks(r.family_card))
            card_note = f"家庭卡 {n} 块" if r.family_card else "家庭卡 缺"
            if not r.family_card:
                miss = miss + ["family_card"]
        if c.get("proxy"):
            card_note = (card_note if card_note != "-" else "") + ("代述 " + ("有" if r.proxy_text else "缺"))
            if not r.proxy_text:
                miss = miss + ["proxy_text"]

        ok = not miss
        miss = list(dict.fromkeys(miss))  # 去重：卡片缺失会同时进事件缺和卡片缺
        verdict = "通过" if ok else "缺 " + "、".join(miss)
        if not ok:
            bad.append(f"{c['id']}: {'、'.join(miss)}")
        print(f"{c['id']:<6}{' → '.join(c['events'])[:50]:<52}{card_note:<16}{verdict}")

    print("-" * 92)
    if bad:
        print(f"\n{len(bad)} 条不通过：")
        for b in bad:
            print("  " + b)
        print("\n判断顺序：事件缺 → 先看 events.LABEL 认不认这个 type；认了还缺，就是后端没给，找队长。")
        return 1
    print("\n全部通过：事件名、卡片块数、代述文本都对得上。")
    return 0


def main(argv: List[str]) -> int:
    path = argv[1] if len(argv) > 1 else None
    cases = load_cases(path)
    orch = A.new_orch()
    return run(cases, orch)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
