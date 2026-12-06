"""v1.33 全站回归：桌面 8 视图 + 手机 5 视图，查横向溢出、JS 异常、登录弹层。

只做检查，不改任何数据。用法：
    BASE=http://127.0.0.1:3100 python3 tools/verify_v133.py
"""

from __future__ import annotations

import os
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("BASE") or "http://127.0.0.1:3100"
DESKTOP = ["today", "chat", "record", "kin", "family", "exercise", "learn", "crisis", "settings"]
MOBILE = ["today", "chat", "record", "kin", "settings"]


def scan(pg, label: str, errs: list) -> bool:
    over = pg.evaluate(
        """() => {
          const w = document.documentElement.clientWidth;
          const bad = [];
          document.querySelectorAll('body *').forEach(el => {
            const r = el.getBoundingClientRect();
            /* 手机上侧栏是「滑出抽屉」，收起时本来就在视口左侧外，
               只查右侧溢出（页面被撑宽才是真问题）。 */
            if (r.width > 0 && r.right > w + 1.5) {
              const cs = getComputedStyle(el);
              if (cs.position === 'fixed' || cs.visibility === 'hidden' || cs.display === 'none') return;
              bad.push(el.tagName + '.' + (el.className || '').toString().slice(0, 30)
                       + ' [' + Math.round(r.left) + ',' + Math.round(r.right) + ']');
            }
          });
          /* chip 这类在 overflow-x:auto 的横滚条里，超出视口是正常的；
             真正的「撑破」看文档宽度。 */
          return {w, docW: document.documentElement.scrollWidth,
                  bad: bad.slice(0, 6), n: bad.length};
        }"""
    )
    ok = over["docW"] <= over["w"] + 1
    print(("  OK   " if ok else "  OVER ") + label
          + (f"  文档宽 {over['docW']} > {over['w']}，越界元素 {over['bad']}" if not ok else ""))
    return ok


def main() -> int:
    bad = 0
    errs: list[str] = []
    with sync_playwright() as p:
        br = p.chromium.launch()
        for vw, vh, views, tag in ((1440, 900, DESKTOP, "桌面"), (390, 844, MOBILE, "手机")):
            ctx = br.new_context(viewport={"width": vw, "height": vh}, locale="zh-CN")
            pg = ctx.new_page()
            pg.on("pageerror", lambda e: errs.append("pageerror:" + str(e)))
            for v in views:
                pg.goto(f"{BASE}/#/{v}", wait_until="networkidle")
                pg.wait_for_timeout(450)
                if not scan(pg, f"{tag} · {v}", errs):
                    bad += 1
            # 登录弹层在两种尺寸下都要能开、且知乎入口在
            pg.goto(f"{BASE}/#/today", wait_until="networkidle")
            pg.evaluate("window.__nuanyuAuth.open('code')")
            pg.wait_for_selector("#nyZhihu", state="visible")
            ok = pg.is_visible("#nyZhihu")
            print(("  OK   " if ok else "  FAIL ") + f"{tag} · 登录弹层知乎入口")
            bad += 0 if ok else 1
            if not scan(pg, f"{tag} · 登录弹层", errs):
                bad += 1
            ctx.close()
        br.close()

    print("\nJS 异常：", errs or "无")
    print(f"越界/失败项：{bad}")
    return 0 if bad == 0 and not errs else 1


if __name__ == "__main__":
    raise SystemExit(main())
