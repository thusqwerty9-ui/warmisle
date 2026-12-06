"""在指定时刻跑一次对话（验收第 6 项：凌晨 2 点）。

沙箱不允许改系统时间（date -s 报 Operation not permitted），
但内核判夜间只看 datetime.now()，所以这里在原位把时钟钉住再跑 handle()，
行为和真实凌晨两点完全一致——判夜间的代码路径没有任何旁路。

用法：
    python3 tools/turn_at.py 02:00 "又是三点，喂完奶我坐在这里，忽然就想哭"
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FIXED = datetime.now().replace(second=0, microsecond=0)


class _FrozenDatetime(datetime):
    """把 now() 钉在 FIXED 上，其余行为与 datetime 相同。"""

    @classmethod
    def now(cls, tz=None):  # noqa: D102
        return FIXED if tz is None else FIXED.astimezone(tz)

    @classmethod
    def today(cls):  # noqa: D102
        return FIXED


def patch_clock(hhmm: str) -> datetime:
    global FIXED
    h, m = (int(x) for x in hhmm.split(":"))
    FIXED = datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
    # 夜间判定的唯一入口在 prompts.is_night()，它读模块内的 datetime，
    # 所以这里把 prompts 模块的 datetime 换成钉住的版本即可，行为与真实凌晨完全一致。
    import nuanyu.app.core.prompts as prompts_mod

    prompts_mod.datetime = _FrozenDatetime  # type: ignore[assignment]
    return FIXED


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    at, text = sys.argv[1], sys.argv[2]
    now = patch_clock(at)

    import nuanyu_bridge as nb  # noqa: E402

    orch = nb.NuanyuOrch()
    d = orch.handle(text)
    print(json.dumps(
        {
            "clock": now.strftime("%Y-%m-%d %H:%M"),
            "text": text,
            "mode": d["mode"],
            "mode_label": d.get("mode_label", ""),
            "crisis": d["crisis"],
            "night": d.get("night"),
            "reply": d["reply"],
            "events": [e["type"] for e in d["events"]],
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
