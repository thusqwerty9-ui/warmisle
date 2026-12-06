"""验收第 8 项：「了解」栏两个新条目。

检查四件事：
1. #k-doctor-visit / #k-never-told 两个条目点得开、收得起（aria-expanded 同步）
2. 375px 宽度下不横向溢出（页面 scrollWidth <= clientWidth，条目内部也不溢出）
3. 对话里说「看一次多少钱」→ 回复末尾出现入口 → 点它落到 k-doctor-visit 并自动展开
4. 对话里说「生完一直流血没人跟我说」→ 落到 k-never-told 并自动展开

用法：
    python3 tools/verify_learn.py http://127.0.0.1:8616/
"""
from __future__ import annotations

import json
import sys

from playwright.sync_api import sync_playwright

TARGETS = ["k-doctor-visit", "k-never-told"]


def goto_learn(page):
    page.evaluate("()=>{ location.hash = '#/learn'; }")
    page.wait_for_timeout(150)
    page.evaluate("""()=>{
        const a = document.querySelector('.nav-item[data-view="learn"]');
        if (a) a.click();
    }""")
    page.wait_for_timeout(500)


def overflow(page) -> dict:
    return page.evaluate(
        """() => {
            const de = document.documentElement;
            const bad = [];
            document.querySelectorAll('#v-learn *').forEach(el => {
                const r = el.getBoundingClientRect();
                if (r.width === 0) return;
                if (r.right > de.clientWidth + 1 || r.left < -1) {
                    bad.push({
                        tag: el.tagName.toLowerCase(),
                        cls: String(el.className || '').slice(0, 24),
                        l: Math.round(r.left), r: Math.round(r.right),
                        w: Math.round(r.width),
                        txt: (el.textContent || '').trim().slice(0, 30),
                    });
                }
            });
            return {
                scrollW: de.scrollWidth, clientW: de.clientWidth,
                bodyScrollW: document.body.scrollWidth,
                bad: bad.slice(0, 12),
                badCount: bad.length,
            };
        }"""
    )


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8616/"
    report = {}
    with sync_playwright() as p:
        b = p.chromium.launch()
        for w, h, label in [(1440, 960, "desktop"), (375, 812, "mobile")]:
            pg = b.new_page(viewport={"width": w, "height": h})
            pg.on("dialog", lambda d: d.dismiss())
            pg.goto(url, wait_until="networkidle", timeout=60000)
            pg.wait_for_timeout(1000)
            goto_learn(pg)

            item = {"viewport": f"{w}x{h}", "toggles": {}, "overflow": {}, "jump": {}}

            # --- 1. 展开 / 收起 ---
            for tid in TARGETS:
                card = pg.locator(f"#{tid}")
                if card.count() == 0:
                    item["toggles"][tid] = "MISSING"
                    continue
                r = {}
                r["exists"] = True
                r["title"] = card.locator(".tt").inner_text().strip()
                card.scroll_into_view_if_needed()
                pg.wait_for_timeout(200)
                # 点开
                card.locator(".tt").click()
                pg.wait_for_timeout(350)
                r["after_open_expanded"] = card.get_attribute("aria-expanded")
                r["body_visible"] = pg.locator(f"#{tid}-body").is_visible()
                r["kmore_open"] = card.locator(".kmore").inner_text().strip()
                # 再点收起
                card.locator(".tt").click()
                pg.wait_for_timeout(300)
                r["after_close_expanded"] = card.get_attribute("aria-expanded")
                r["body_hidden"] = not pg.locator(f"#{tid}-body").is_visible()
                r["kmore_closed"] = card.locator(".kmore").inner_text().strip()
                # 键盘点开（无障碍）
                card.focus()
                pg.keyboard.press("Enter")
                pg.wait_for_timeout(250)
                r["enter_opens"] = card.get_attribute("aria-expanded")
                card.focus()
                pg.keyboard.press("Enter")
                pg.wait_for_timeout(200)
                item["toggles"][tid] = r

            # --- 2. 横向溢出（两个条目都展开时最坏） ---
            for tid in TARGETS:
                if pg.locator(f"#{tid}").count():
                    pg.evaluate("(id)=>{ if(window.__nuanyuOpenLearn) __nuanyuOpenLearn(id); }", tid)
                    pg.wait_for_timeout(350)
            item["overflow"] = overflow(pg)

            # --- 3/4. 对话跳转 ---
            cases = [
                ("看一次多少钱，医保报吗", "k-doctor-visit"),
                ("生完一直流血，没人跟我说过", "k-never-told"),
            ]
            for text, expect in cases:
                # 上一轮点完入口已经跳到「了解」，这里先回聊天页，否则输入框不可见。
                # 只改 hash、不再点导航：多派发一次 navTo 会盖掉上一次的展开态，
                # 让「落位」这一项永远读回上一条（假的失败）。
                pg.evaluate("()=>{ location.hash = '#/chat'; }")
                pg.wait_for_timeout(600)
                pg.evaluate(
                    """() => {
                        const on = [...document.querySelectorAll('.view')]
                            .filter(v => getComputedStyle(v).display !== 'none')
                            .map(v => v.id);
                        return {on};
                    }"""
                )
                # 清掉上一轮残留的入口，避免点错按钮
                pg.evaluate(
                    "()=>{ document.querySelectorAll('.learn-link').forEach(x=>x.remove()); }"
                )
                already = pg.locator("#flow .msg.ai").count()
                inp = pg.locator("#msgInput")
                if not inp.count():
                    item["jump"][text] = "NO_INPUT"
                    continue
                inp.fill(text)
                pg.locator("#msgSend").click()
                # 等后端返回 + 入口挂上
                got = None
                # 第二轮会先撤掉上一轮的入口再挂新的，所以取「最后一个」——
                # 取第一个会抓到还没被撤掉的旧按钮，测出来永远是上一题的答案。
                # 注意：不能只等「有按钮」。上一轮的入口在 render 里才会被撤掉，
                # 早一步取到的是上一题那篇。所以先等 AI 回复多出来一条，再等按钮。
                for _ in range(60):
                    pg.wait_for_timeout(500)
                    n_msg = pg.locator("#flow .msg.ai").count()
                    n = pg.locator("#flow .learn-link button").count()
                    if n and n_msg > already:
                        got = pg.locator("#flow .learn-link button").nth(n - 1)
                        break
                res = {"expect": expect}
                if got is None:
                    res["link"] = "NOT_RENDERED"
                else:
                    res["link_text"] = got.inner_text().strip()
                    got.click()
                    pg.wait_for_timeout(1400)
                    res["hash_after"] = pg.evaluate("()=>location.hash")
                    opened = pg.evaluate(
                        """() => {
                            const on = [...document.querySelectorAll('.view')]
                                .filter(v => getComputedStyle(v).display !== 'none')
                                .map(v => v.id);
                            const expanded = [...document.querySelectorAll('.kentry[aria-expanded="true"]')]
                                .map(e => e.id);
                            return {on, expanded};
                        }"""
                    )
                    res.update(opened)
                    res["ok"] = (
                        expect in opened["expanded"]
                        and "v-learn" in opened["on"]
                    )
                item["jump"][text] = res

            report[label] = item
            pg.close()
        b.close()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
