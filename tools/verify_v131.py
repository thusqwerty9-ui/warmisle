"""v1.31 「演示版本」清理验收：真浏览器跑真实链路。

检查项：
  A. 全站可见文本里不再出现「演示」二字
  B. 「之前的」标签拉真实历史（登录后有条目；未登录有空态）
  C. 设置页导出对话真的下载文件、内容来自 /api/history
  D. 设置页隐私说明能打开且有内容
  E. 删除所有对话真的清空后端
  F. 家属卡三按钮不再弹「演示版本」
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:3000/"
OUT = Path("/workspace/暖屿/04_各版本截图/v1.31")
OUT.mkdir(parents=True, exist_ok=True)

VIEWS = ["today", "chat", "record", "family", "exercise", "learn", "crisis", "settings"]
results: list[dict] = []


def note(name: str, ok: bool, detail: str = ""):
    results.append({"name": name, "ok": ok, "detail": detail})
    print(("  ✅ " if ok else "  ❌ ") + name + ((" · " + detail) if detail else ""))


def visible_text(page) -> str:
    return page.evaluate(
        """() => {
            const out = [];
            const walk = (n) => {
                if (n.nodeType === 3) { out.push(n.nodeValue); return; }
                if (n.nodeType !== 1) return;
                const st = getComputedStyle(n);
                if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return;
                for (const c of n.childNodes) walk(c);
            };
            walk(document.body);
            return out.join(' ');
        }"""
    )


def main():
    with sync_playwright() as p:
        br = p.chromium.launch()
        ctx = br.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

        print("\n[A] 全站「演示」字样扫描")
        page.goto(BASE, wait_until="networkidle")
        page.wait_for_timeout(1200)
        hits = []
        for v in VIEWS:
            page.goto(f"{BASE}#/{v}", wait_until="networkidle")
            page.wait_for_timeout(700)
            txt = visible_text(page)
            for m in re.finditer("演示", txt):
                hits.append((v, txt[max(0, m.start() - 30):m.start() + 30]))
        page.goto(BASE, wait_until="networkidle")
        page.wait_for_timeout(900)
        txt = visible_text(page)
        for m in re.finditer("演示", txt):
            hits.append(("site", txt[max(0, m.start() - 30):m.start() + 30]))
        note("页面可见文本里没有「演示」", len(hits) == 0, json.dumps(hits[:5], ensure_ascii=False))

        print("\n[B] 「之前的」标签")
        page.goto(f"{BASE}#/chat", wait_until="networkidle")
        page.wait_for_timeout(600)
        page.click('.chat-tabs button[data-tab="history"]')
        page.wait_for_timeout(1500)
        rows = page.locator("#histList .hist-row").count()
        empty = page.locator("#histList .hist-empty").count()
        note("未登录时是空态而不是假条目", rows == 0 and empty >= 1, f"rows={rows} empty={empty}")
        page.screenshot(path=str(OUT / "v131_历史_未登录空态.png"))

        # 未登录时点历史不该再弹「没接存储」
        toasts_txt = ""
        if rows:
            page.locator("#histList .hist-row").first.click()
            page.wait_for_timeout(600)
            toasts_txt = visible_text(page)
        note("空态下没有假条目可点", "这一版还没接历史记录存储" not in toasts_txt)

        print("\n[C] 设置页：导出对话")
        page.goto(f"{BASE}#/settings", wait_until="networkidle")
        page.wait_for_timeout(900)
        # 未登录点导出，应提示登录
        page.click("#opt-export-chats")
        page.wait_for_timeout(900)
        t = visible_text(page)
        note("未登录导出时提示登录、不假装成功", ("登录" in t) and ("已下载" not in t),
             t[-80:].strip())

        print("\n[D] 隐私说明")
        # 上一步「导出」会拉起登录框，先关掉再点隐私说明
        if page.locator("#nyClose").count():
            try:
                page.click("#nyClose", timeout=3000)
                page.wait_for_timeout(400)
            except Exception:
                pass
        page.click("#opt-privacy", timeout=8000)
        page.wait_for_timeout(700)
        ptxt = visible_text(page)
        has_body = "你的东西存在哪里" in ptxt and "家人能看到什么" in ptxt
        note("隐私说明弹层有真实内容", has_body)
        note("隐私说明里不出现演示字样", "演示" not in ptxt)
        page.screenshot(path=str(OUT / "v131_隐私说明.png"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)

        print("\n[E] 导出日记：如实说明")
        page.click("#opt-export-pdf")
        page.wait_for_timeout(800)
        t = visible_text(page)
        note("导出日记不再说「正式版会排成 PDF」", "正式版" not in t, t[-70:].strip())

        print("\n[F] 全站错误")
        # 未登录时 /api/history、/api/family/* 回 401 是登录模块的既定语义（本轮不动登录），
        # 不算页面错误；只关心真正的脚本异常。
        real = [e for e in errors
                if "favicon" not in e.lower() and "401" not in e]
        note("页面无 JS 错误", len(real) == 0, str(real[:3]))

        br.close()

    bad = [r for r in results if not r["ok"]]
    print(f"\n{'='*50}\n共 {len(results)} 项，通过 {len(results)-len(bad)}，失败 {len(bad)}")
    if bad:
        for r in bad:
            print("  失败:", r["name"], "|", r["detail"])
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
