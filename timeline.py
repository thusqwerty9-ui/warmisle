"""档案时间线的「假后端」：不调模型，纯规则把对话存档折成按天的总结。

为什么放在后端而不是前端现拼：
  1. 换设备、换浏览器看到的必须是同一份，不能各算各的；
  2. 前端不该把整份原文拿去跑规则，它只需要「一句总结 + 两三句原话」；
  3. 未登录 / 空数据 / 无记录 这三种边界只写一次，不用在每个端上重复。

边界说清楚：
  * 只统计 role='me' 的句子 —— 屿屿的回复不参与情绪判断，也不当「关键话语」；
  * 情绪是关键词规则，不是诊断，也不是模型推断。宁可标「未分类」也不硬猜；
  * 没有记录的日期不返回，由前端如实说「这天没有记录」，不补空卡片。
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Dict, List, Optional

from auth import read_history

# 关键词 → 情绪标签。顺序即优先级：越靠前越「重」，同分时取靠前的。
# 只收口语里真的会出现的说法，不做同义词大爆炸——规则越多越容易误判。
MOOD_RULES: List[tuple] = [
    ("撑不住", ("撑不住", "撑不下去", "熬不下去", "崩溃", "不想活", "消失", "没意思", "没意义")),
    ("内疚", ("不够好", "对不起", "怪自己", "自责", "愧疚", "不是好妈妈", "拖累", "哄不好")),
    ("焦虑", ("心慌", "害怕", "怕", "担心", "紧张", "睡不着", "恐慌", "慌")),
    ("疲惫", ("累", "困", "没力气", "麻木", "不想动", "不想说话", "没精神", "浑身")),
    ("孤单", ("没人", "一个人", "孤单", "没人懂", "没人知道", "只有我")),
    ("低落", ("难受", "想哭", "哭", "低落", "难过", "委屈", "烦", "闷")),
]

SEGMENTS = ((0, 6, "凌晨"), (6, 12, "上午"), (12, 18, "下午"),
            (18, 22, "晚上"), (22, 24, "深夜"))

WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _segment(hour: int) -> str:
    for lo, hi, name in SEGMENTS:
        if lo <= hour < hi:
            return name
    return "深夜"


def _moods_of(text: str) -> List[str]:
    """一句里命中的所有标签，按 MOOD_RULES 顺序返回。"""
    hit = []
    for name, words in MOOD_RULES:
        if any(w in text for w in words):
            hit.append(name)
    return hit


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _clip(text: str, n: int = 46) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _pick_quotes(rows: List[Dict[str, Any]], limit: int = 3) -> List[Dict[str, str]]:
    """挑几句最值得回看的原话。不改一个字，只做截断。

    打分只用来排序：带情绪词的优先，其次是有「我」的、长度适中的。
    最后仍按时间顺序输出，读起来才是那一天的顺序。
    """
    scored = []
    for r in rows:
        text = _clean(r.get("text"))
        if len(text) < 4:
            continue
        moods = _moods_of(text)
        score = 0
        if moods:
            score += 3
        if "我" in text:
            score += 1
        if 8 <= len(text) <= 40:
            score += 1
        scored.append((score, r.get("_ts") or 0, text, moods, r["_dt"]))
    scored.sort(key=lambda x: (-x[0], x[1]))

    # 同一天里常有「我想给我丈夫说点话」「我想发些给我丈夫」这种近义重复，
    # 三条里塞两条一样的没有意义，留下分高的那条。
    def similar(a: str, b: str) -> bool:
        if a == b:
            return True
        short, long_ = (a, b) if len(a) <= len(b) else (b, a)
        if len(short) >= 4 and short in long_:
            return True
        sa, sb = set(a), set(b)
        return len(sa & sb) / max(1, len(sa | sb)) > 0.62

    chosen = []
    for item in scored:
        if any(similar(item[2], c[2]) for c in chosen):
            continue
        chosen.append(item)
        if len(chosen) >= limit:
            break

    picked = sorted(chosen, key=lambda x: x[1])
    return [
        {"time": dt.strftime("%H:%M"), "mood": moods[0] if moods else "", "text": _clip(text)}
        for _, _, text, moods, dt in picked
    ]


def _summary(count: int, segs: List[str], moods: List[str]) -> str:
    """一句人话，不下判断、不劝。"""
    if count <= 0:
        return ""
    if count == 1:
        where = f"，在{segs[0]}" if segs else ""
        tail = f"，是{moods[0]}" if moods else ""
        return f"这天只留下一句{where}{tail}。"
    main_seg = segs[0] if segs else ""
    where = f"{main_seg}说得最多" if main_seg else "分散在一天里"
    # 说「留下的是」而不是「多是」：标签是从几句话里读出来的，
    # 不能替人总结「她今天整体是什么情绪」。
    if len(moods) >= 2:
        tail = f"，留下的是{moods[0]}和{moods[1]}"
    elif moods:
        tail = f"，留下的是{moods[0]}"
    else:
        tail = ""
    return f"这天说了 {count} 次，{where}{tail}。"


def build(uid: str, days: int = 14, now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    days = max(1, min(90, int(days or 14)))
    tz = datetime.datetime.now().astimezone().tzinfo
    now = now or datetime.datetime.now(tz)
    today = now.date()
    start = today - datetime.timedelta(days=days - 1)

    raw = read_history(uid, 3000)
    buckets: Dict[datetime.date, List[Dict[str, Any]]] = {}
    for m in raw:
        try:
            ts = int(m.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if ts <= 0:
            continue
        dt = datetime.datetime.fromtimestamp(ts / 1000.0, tz)
        if dt.date() < start or dt.date() > today:
            continue
        mm = dict(m)
        mm["_dt"] = dt
        mm["_ts"] = ts
        buckets.setdefault(dt.date(), []).append(mm)

    out: List[Dict[str, Any]] = []
    total = 0
    for day in sorted(buckets.keys(), reverse=True):
        rows = buckets[day]
        mine = [r for r in rows if r.get("role") == "me"]
        if not mine:
            continue
        mine.sort(key=lambda r: r["_ts"])

        mood_count: Dict[str, int] = {}
        seg_count: Dict[str, int] = {}
        for r in mine:
            for name in _moods_of(_clean(r.get("text"))):
                mood_count[name] = mood_count.get(name, 0) + 1
            seg = _segment(r["_dt"].hour)
            seg_count[seg] = seg_count.get(seg, 0) + 1

        moods = [k for k, _ in sorted(mood_count.items(), key=lambda kv: (-kv[1], kv[0]))][:2]
        segs = [k for k, _ in sorted(seg_count.items(), key=lambda kv: (-kv[1], kv[0]))]

        quotes = _pick_quotes(mine)

        total += len(mine)
        out.append({
            "date": day.strftime("%Y-%m-%d"),
            "dateLabel": f"{day.month} 月 {day.day} 日",
            # 按日期本身命名，不再挂「产后第 N 天」——那是她的日历，
            # 不是这一天的标题。
            "weekday": WEEKDAYS[day.weekday()],
            "firstTime": mine[0]["_dt"].strftime("%H:%M"),
            "lastTime": mine[-1]["_dt"].strftime("%H:%M"),
            "count": len(mine),
            "messages": len(rows),
            "moods": moods,
            "summary": _summary(len(mine), segs, moods),
            "quotes": quotes,
        })

    return {
        "days": days,
        "start": start.strftime("%Y-%m-%d"),
        "end": today.strftime("%Y-%m-%d"),
        "total": total,
        "activeDays": len(out),
        "items": out,
    }
