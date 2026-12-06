"""线上冒烟：多视图扫横向溢出与 JS 异常（只读，不改任何数据）。

用法：python3 tools/verify_online.py "<shareLink>"
"""
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8616/"
VIEWS = [("today", "今天"), ("chat", "说一句"), ("record", "档案"),
         ("kin", "家人"), ("exercise", "练习"), ("learn", "循证"),
         ("crisis", "危机"), ("settings", "设置")]

fails = []


def scan(pg, label, w):
    info = pg.evaluate("""() => {
      const d = document.documentElement;
      const bad = [];
      document.querySelectorAll('body *').forEach(el => {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.right > d.clientWidth + 1.5) {
          const cs = getComputedStyle(el);
          if (cs.position === 'fixed' || cs.position === 'absolute') return;
          bad.push(el.tagName + '.' + String(el.className).slice(0, 24));
        }
      });
      return {docW: d.scrollWidth, w: d.clientWidth, bad: bad.slice(0, 5), n: bad.length};
    }""")
    ok = info["docW"] <= w + 1
    print(("  OK   " if ok else "  OVER ") + label
          + ("" if ok else f"  文档宽 {info['docW']} > {w}  {info['bad']}"))
    if not ok:
        fails.append(label)


with sync_playwright() as p:
    br = p.chromium.launch()
    errs = []
    ctx = br.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
    pg = ctx.new_page()
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(BASE, wait_until="networkidle")
    pg.wait_for_timeout(1200)
    for slug, name in VIEWS:
        pg.goto(f"{BASE}#/{slug}", wait_until="networkidle")
        pg.wait_for_timeout(800)
        scan(pg, f"桌面 · {name}", 1440)
    ctx.close()

    ctx = br.new_context(viewport={"width": 390, "height": 844}, locale="zh-CN")
    pg = ctx.new_page()
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(BASE, wait_until="networkidle")
    pg.wait_for_timeout(1200)
    for slug, name in [("today", "今天"), ("chat", "说一句"), ("record", "档案"), ("kin", "家人"), ("settings", "设置")]:
        pg.goto(f"{BASE}#/{slug}", wait_until="networkidle")
        pg.wait_for_timeout(800)
        scan(pg, f"手机 · {name}", 390)
    ctx.close()
    br.close()

print()
print("JS 异常：", errs or "无")
if errs:
    fails.append("JS 异常")
print("越界/失败项：", fails or "0")
sys.exit(1 if fails else 0)
