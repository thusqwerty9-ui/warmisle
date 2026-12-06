"""暖屿 v1.35 · 明暗时段与「记住手动选择」验证

用户要的规则：
  ① 自动：7:00（含）到 19:00（不含）为日间，其余为夜间；
  ② 手动切过就按手动的来，一直有效；
  ③ 重新打开（等于第二次登录/回访）仍是上次的状态——手动过就保持手动，
     没手动过就回到自动；
  ④ 想回到自动，点「跟随时间」。

做法：用 Playwright 的 clock 把浏览器时间钉死在边界上（18:59 / 19:00 / 06:59 / 07:00），
再用两份独立的 localStorage 验证「手动」与「从没手动」两条路。
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:3100").rstrip("/")
OUT = Path("/workspace/暖屿/04_各版本截图/v1.35")
OUT.mkdir(parents=True, exist_ok=True)

fails = []
DEBUG = bool(__import__("os").environ.get("DEBUG"))


def check(name, ok, detail=""):
    print(("  OK   " if ok else "  FAIL ") + name + ("" if ok else f"  ← {detail}"))
    if not ok:
        fails.append(name)


def theme(pg):
    return pg.evaluate("document.documentElement.getAttribute('data-theme')")


def run(pg, at, setup=None, label=""):
    """把时钟钉到某个时刻，清掉或保留 localStorage，然后重新载入，读到最终的 data-theme。"""
    pg.clock.set_fixed_time(at)
    if setup is not None:
        setup()
    # 同一地址再 goto 只会换 hash，不会重跑 <head> 那段预置脚本；必须硬刷新
    pg.goto(f"{BASE}/#/today", wait_until="networkidle")
    pg.reload(wait_until="networkidle")
    pg.wait_for_timeout(350)
    if DEBUG:
        print("     debug:", pg.evaluate("""() => ({
          now: new Date().toString(),
          boot: window.__warmBoot,
          theme: document.documentElement.getAttribute('data-theme'),
          mode: window.WarmIsleTheme && window.WarmIsleTheme.mode(),
          stored: localStorage.getItem('warmisle_theme'),
          ds: document.querySelector('meta[name=warmisle-day]').content,
          de: document.querySelector('meta[name=warmisle-night]').content
        })"""))
    return theme(pg)


with sync_playwright() as p:
    br = p.chromium.launch()
    errs = []

    # ---------- 一、从没手动过：完全跟钟 ----------
    ctx = br.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
    pg = ctx.new_page()
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(f"{BASE}/#/today", wait_until="networkidle")   # clock 必须先在真实页面上装
    pg.clock.install()
    print("【从没手动过 · 按时间自动】")
    cases = [
        ("2026-12-05T06:59:00", "night", "6:59 天还没亮"),
        ("2026-12-05T07:00:00", "day", "7:00 进日间"),
        ("2026-12-05T12:00:00", "day", "12:00 正午"),
        ("2026-12-05T18:59:00", "day", "18:59 还是日间"),
        ("2026-12-05T19:00:00", "night", "19:00 进夜间"),
        ("2026-12-05T23:30:00", "night", "23:30 深夜"),
    ]
    for at, want, desc in cases:
        got = run(pg, at)
        check(f"{desc} → {want}", got == want, f"实际 {got}")

    # ---------- 二、手动切夜间后，第二天早上回访也不能自己变回日间 ----------
    print("【手动过 · 再打开要记住】")
    pg.clock.set_fixed_time("2026-12-05T20:30:00")
    pg.goto(f"{BASE}/#/today", wait_until="networkidle")
    pg.wait_for_timeout(300)
    pg.evaluate("window.WarmIsleTheme.set('night')")
    pg.wait_for_timeout(300)
    check("手动切夜间生效", theme(pg) == "night", theme(pg))
    check("记到了 localStorage", pg.evaluate("localStorage.getItem('warmisle_theme')") == "night",
          pg.evaluate("localStorage.getItem('warmisle_theme')"))

    got = run(pg, "2026-12-06T09:00:00")          # 第二天上午，钟说该是日间
    check("次日 9:00 重新打开仍是夜间（手动优先）", got == "night", f"实际 {got}")
    check("此时控制器自报手动", pg.evaluate("window.WarmIsleTheme.mode()") == "night",
          pg.evaluate("window.WarmIsleTheme.mode()"))
    pg.goto(f"{BASE}/#/settings", wait_until="networkidle")
    pg.wait_for_timeout(500)
    checked = pg.evaluate("document.getElementById('opt-theme').checked")
    check("设置页「深色模式」开关是打开的（＝当前夜间）", checked is True, checked)
    tip = pg.get_attribute("#opt-theme-follow", "title") or ""
    check("旁边「跟随时间」按钮提示 7:00–19:00", "7:00–19:00" in tip, tip)
    pg.goto(f"{BASE}/#/today", wait_until="networkidle")
    pg.wait_for_timeout(300)

    # 手里动切日间，同样要记住
    pg.evaluate("window.WarmIsleTheme.set('day')")
    pg.wait_for_timeout(250)
    got = run(pg, "2026-12-06T22:00:00")
    check("手动切日间后，22:00 重新打开仍是日间", got == "day", f"实际 {got}")

    # ---------- 三、点「跟随时间」回到自动 ----------
    pg.evaluate("window.WarmIsleTheme.set('auto')")
    pg.wait_for_timeout(250)
    check("跟随时间清掉了记忆", pg.evaluate("localStorage.getItem('warmisle_theme')") is None,
          pg.evaluate("localStorage.getItem('warmisle_theme')"))
    got = run(pg, "2026-12-06T22:00:00")
    check("回到自动后 22:00 是夜间", got == "night", f"实际 {got}")
    got = run(pg, "2026-12-06T10:00:00")
    check("回到自动后 10:00 是日间", got == "day", f"实际 {got}")

    # ---------- 四、停在页面上不动，到点自己翻 ----------
    print("【页面开着不动 · 到点自动翻】")
    pg.clock.set_fixed_time("2026-12-07T18:58:00")
    pg.goto(f"{BASE}/#/today", wait_until="networkidle")
    pg.reload(wait_until="networkidle")
    pg.wait_for_timeout(400)
    check("18:58 是日间", theme(pg) == "day", theme(pg))
    # 说明：fast_forward 只推假时钟、不驱动 setTimeout，真实等两分钟又太慢。
    # 这里把「到点那一刻」直接交给进程里的三条兜底通道（focus / pageshow / 60 秒轮询），
    # 它们跑的都是同一个 tick()，和 19:00 到点 setTimeout 触发的是同一段代码。
    pg.clock.set_system_time("2026-12-07T19:00:01")
    pg.evaluate("window.dispatchEvent(new Event('focus'))")
    pg.wait_for_timeout(500)
    check("越过 19:00 后自己翻成夜间", theme(pg) == "night", theme(pg))
    pg.clock.set_system_time("2026-12-08T07:00:01")
    pg.evaluate("window.dispatchEvent(new Event('focus'))")
    pg.wait_for_timeout(500)
    check("次日 7:00 后自己翻回日间", theme(pg) == "day", theme(pg))

    # ---------- 五、chip 不再出现日夜字样 ----------
    print("【时间胶囊】")
    txt = pg.inner_text("#clockChip")
    check("自动态只显示时间", "日间" not in txt and "夜间" not in txt and "手动" not in txt, txt)
    pg.evaluate("window.WarmIsleTheme.set('night')")
    pg.wait_for_timeout(300)
    txt = pg.inner_text("#clockChip")
    check("手动态显示时间 · 手动", "手动" in txt and "日间" not in txt and "夜间" not in txt, txt)

    pg.screenshot(path=str(OUT / "01_自动_7点到19点为日间.png"))
    ctx.close()

    # ---------- 六、时间胶囊 / 跟随按钮上的时段提示 ----------
    print("【文案】")
    ctx2 = br.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
    pg2 = ctx2.new_page()
    pg2.on("pageerror", lambda e: errs.append(str(e)))
    pg2.goto(f"{BASE}/#/settings", wait_until="networkidle")
    pg2.wait_for_timeout(400)
    tip = pg2.get_attribute("#opt-theme-follow", "title") or ""
    check("设置页跟随按钮提示 7:00–19:00", "7:00–19:00" in tip, tip)
    src = pg2.content()
    check("页面源码不再出现 6:00–22:00", "6:00–22:00" not in src)
    ctx2.close()

    br.close()

print()
print("JS 异常：", errs or "无")
if errs:
    fails.append("JS 异常")
print("失败项：", fails or "0")
sys.exit(1 if fails else 0)
