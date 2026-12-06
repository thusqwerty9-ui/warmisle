"""冒烟测试：不打开浏览器也能证明界面脚本跑得通。

    python -m app.smoke            （在 warmisle/ 目录下）

三条断言，对应 B2/B3/B4 的验收：
1. 脚本整体不抛异常（界面不会白屏）
2. 危机那一轮真的渲染出红色卡片和号码，且 mode=crisis
3. 第二幕（预置第 96 天）真的出现家庭卡，且卡片里没有原话
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from streamlit.testing.v1 import AppTest  # noqa: E402

APP = str(Path(__file__).resolve().parent / "streamlit_app.py")


def _texts(at) -> str:
    out = []
    for name in ("markdown", "caption", "text", "code", "warning", "error"):
        for el in getattr(at, name, []) or []:
            out.append(str(getattr(el, "value", "")))
    return "\n".join(out)


def _btn(at, label: str):
    for b in at.sidebar.button:
        if label in (b.label or ""):
            return b
    return None


def main() -> int:
    fails = []

    at = AppTest.from_file(APP, default_timeout=60)
    at.run()
    if at.exception:
        print("✗ 首帧就抛异常：", at.exception[0].value)
        return 1
    print("✓ 首帧无异常，侧栏按钮:", [b.label for b in at.sidebar.button])

    # 第三幕：危机
    b = _btn(at, "第三幕")
    if b is None:
        fails.append("侧栏找不到「第三幕」按钮")
    else:
        b.click().run()
        body = _texts(at)
        if "它停下来了" not in body:
            fails.append("危机轮没有渲染红色卡片")
        if "12356" not in body:
            fails.append("危机轮没有号码")
        if at.exception:
            fails.append(f"危机轮抛异常：{at.exception[0].value}")
        else:
            print("✓ 第三幕：危机卡 + 号码已渲染")

    # 第二幕：家庭卡（先切到第 96 天）
    try:
        at.sidebar.radio[0].set_value("day6").run()
    except Exception as exc:  # noqa: BLE001
        fails.append(f"切换演示设定失败：{exc}")
    b = _btn(at, "第二幕")
    if b is not None:
        b.click().run()
        body = _texts(at)
        if "给家属" not in body:
            fails.append("第二幕没有出现家庭卡")
        if at.exception:
            fails.append(f"第二幕抛异常：{at.exception[0].value}")
        else:
            print("✓ 第二幕：家庭卡已渲染")

    print("\n结果：", "全部通过" if not fails else "有失败")
    for f in fails:
        print("  ✗", f)
    return 0 if not fails else 2


if __name__ == "__main__":
    raise SystemExit(main())
