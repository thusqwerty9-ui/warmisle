"""v1.41 四身份界面验收截图：登录弹窗三 tab + 额度卡四态 + 聊天闸口两态。"""
from __future__ import annotations
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8616/"
OUT = Path("/workspace/warmisle-fixed/evidence/v141")
OUT.mkdir(parents=True, exist_ok=True)

SHOTS = []

def main() -> int:
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1100, "height": 900}, device_scale_factor=2)
        pg.goto(BASE + "?demo=1", wait_until="networkidle", timeout=60000)
        pg.wait_for_timeout(600)

        # 日间主题，截图清楚
        pg.evaluate("()=>{ document.documentElement.setAttribute('data-theme','day');"
                    "document.documentElement.setAttribute('data-site-theme','light'); }")
        pg.wait_for_timeout(200)

        # ---------- 登录弹窗：三个 tab ----------
        pg.evaluate("()=>window.__nuanyuAuth.open('phone')")
        pg.wait_for_timeout(400)
        pg.screenshot(path=str(OUT / "01-login-phone.png"))
        SHOTS.append("01-login-phone")

        pg.evaluate("()=>document.querySelector('#nyTabs [data-mode=zhihu]').click()")
        pg.wait_for_timeout(350)
        pg.screenshot(path=str(OUT / "02-login-zhihu.png"))
        SHOTS.append("02-login-zhihu")

        pg.evaluate("()=>document.querySelector('#nyTabs [data-mode=judge]').click()")
        pg.wait_for_timeout(350)
        pg.screenshot(path=str(OUT / "03-login-judge.png"))
        SHOTS.append("03-login-judge")

        pg.evaluate("()=>document.getElementById('nyClose').click()")
        pg.wait_for_timeout(250)

        # ---------- 设置页额度卡：四种身份 ----------
        for kind, name in [("guest", "04-quota-guest"), ("phone", "05-quota-phone"),
                           ("zhihu", "06-quota-zhihu"), ("judge", "07-quota-judge")]:
            pg.evaluate(f"()=>document.querySelector('#nyChatGate')?.remove()")
            pg.evaluate(f"()=>document.querySelector('[data-dk=\"{kind}\"]').click()")
            pg.wait_for_timeout(300)
            pg.evaluate("()=>{ location.hash = '#/settings'; }")
            pg.wait_for_timeout(600)
            el = pg.query_selector("#scope")
            if el:
                el.scroll_into_view_if_needed()
                pg.wait_for_timeout(200)
                el.screenshot(path=str(OUT / f"{name}.png"))
            else:
                pg.screenshot(path=str(OUT / f"{name}.png"))
            SHOTS.append(name)

        # ---------- 聊天页：游客拦截 + 额度耗尽 ----------
        pg.evaluate("()=>document.querySelector('[data-dk=\"guest\"]').click()")
        pg.wait_for_timeout(250)
        pg.evaluate("()=>{ location.hash = '#/chat'; }")
        pg.wait_for_timeout(700)
        pg.screenshot(path=str(OUT / "08-chat-guest.png"))
        SHOTS.append("08-chat-guest")

        pg.evaluate("()=>document.querySelector('[data-dk=\"phone\"]').click()")
        pg.wait_for_timeout(250)
        # 把额度打到 0，看耗尽态
        pg.evaluate("()=>{ if(window.__nuanyuAuth.user) window.__nuanyuAuth.user.quota={kind:'daily',limit:10,used:10,left:0,reset_at:0,retention:{kind:'days',days:3}};"
                    " if(window.__nuanyuAuth.repaint) window.__nuanyuAuth.repaint(); }")
        pg.wait_for_timeout(500)
        pg.screenshot(path=str(OUT / "09-chat-quota-out.png"))
        SHOTS.append("09-chat-quota-out")

        # 移动端看一眼
        pg.set_viewport_size({"width": 390, "height": 844})
        pg.wait_for_timeout(400)
        pg.evaluate("()=>{ location.hash = '#/settings'; }")
        pg.wait_for_timeout(600)
        pg.screenshot(path=str(OUT / "10-mobile-settings.png"))
        SHOTS.append("10-mobile-settings")

        # 控制台报错
        b.close()
    print("ok:", len(SHOTS), SHOTS)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
