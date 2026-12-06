"""浏览器里跑一遍知乎登录：开弹层 → 点知乎 → 授权页 → 回到站里已登录。

用法：BASE=http://127.0.0.1:3100 python3 tools/shot_oauth.py
截图落在 /workspace/暖屿/04_各版本截图/v1.33/
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = os.environ.get("BASE") or "http://127.0.0.1:3100"
OUT = Path("/workspace/暖屿/04_各版本截图/v1.33")
OUT.mkdir(parents=True, exist_ok=True)


def main() -> int:
    errors = []
    with sync_playwright() as p:
        br = p.chromium.launch()
        ctx = br.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("console", lambda m: errors.append("console:" + m.text) if m.type == "error" else None)

        pg.goto(BASE + "/#/today", wait_until="networkidle")
        pg.wait_for_function("window.__nuanyuAuth && document.getElementById('nyLoginBtn')")
        pg.screenshot(path=str(OUT / "01_登录前.png"))

        # 打开登录弹层
        pg.evaluate("window.__nuanyuAuth.open('code')")
        pg.wait_for_selector("#nyZhihu", state="visible")
        pg.wait_for_function("document.getElementById('nyZhihuTxt').textContent.indexOf('知乎')>=0")
        pg.wait_for_timeout(600)
        txt = pg.inner_text("#nyZhihuTxt")
        print("按钮文案:", txt)
        pg.screenshot(path=str(OUT / "02_登录弹层_知乎入口.png"))

        # 点知乎登录，整页会跳出去再跳回来
        with pg.expect_navigation(wait_until="networkidle"):
            pg.click("#nyZhihu")
        pg.wait_for_timeout(1200)
        print("回来后 URL:", pg.url)

        me = pg.evaluate("fetch('/api/auth/me').then(r=>r.json())")
        print("登录态:", me)
        name = (me.get("user") or {}).get("display_name")
        print("显示名:", name)
        pg.wait_for_function(
            "document.getElementById('nyLoginBtn').textContent.indexOf('知乎')>=0"
        )
        pg.screenshot(path=str(OUT / "03_登录后_右上角昵称.png"))

        # 设置页里账号一栏
        pg.goto(BASE + "/#/settings", wait_until="networkidle")
        pg.wait_for_timeout(800)
        acc = pg.inner_text("#opt-account")
        print("设置页账号:", acc)
        pg.screenshot(path=str(OUT / "04_设置页_账号.png"), full_page=False)

        br.close()

    print("JS 异常:", errors or "无")
    ok = (name or "").startswith("测试知乎用户")
    return 0 if ok and not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
