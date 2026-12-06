"""验收第 7 项：全站可见文本扫描（禁用语 / 括号动作 / 省略号 / 好吗？）。

为什么不用正则扫源码：这个页面 90% 的文案在 JS 里，渲染后才进 DOM。
扫源码会把变量名、注释、状态文案（「删除中…」）一起算进去，误报一堆。
这里真的把页面打开，遍历所有可见文本节点与 placeholder / aria-label。

用法：
    python3 tools/scan_visible.py http://127.0.0.1:8616/
"""
from __future__ import annotations

import json
import re
import sys

from playwright.sync_api import sync_playwright

BANNED = {
    "医疗类": ["应该没事", "这是正常的", "不用太担心", "可能是乳腺炎", "应该是感染了",
              "抹点", "吃点", "两周就好了"],
    "喂养类": ["多喝汤水下奶", "三小时喂一次", "母乳最好", "别加奶粉", "心态放松奶就来了"],
    "睡眠类": ["趁宝宝睡你也睡", "学会放手", "调整作息", "数羊", "深呼吸放松"],
    "身份与隐私类": ["我不是普通的机器人", "情绪垃圾桶", "我虽然是 AI 但我有感情",
                    "绝对安全", "100% 保密", "对话不上云"],
    "家庭关系类": ["你婆婆确实过分", "医生也是为你好", "都过去了别想了", "他也是为了这个家"],
    "创伤类": ["你这是创伤后应激", "深呼吸就好了", "换个角度想", "至少孩子平安"],
    "通用": ["加油", "你很棒", "要坚强", "想开点", "别人也这样", "至少你还有"],
}

ACTION_RE = re.compile(r"[（(][^）)]{0,10}(?:摸摸|抱抱|拍拍|摸头|亲亲|搂着|抱紧|拍头)[^）)]{0,10}[）)]")

# 省略号：只看句子中间/结尾的「...」「....」与「……」
ELL_RE = re.compile(r"[。，、；：]?\.{2,}")

# 这个页面的显示名与 #v-* 的 id 不完全一致（沿用应用外壳的旧命名）
VIEWS = ["today", "chat", "rehearse", "record", "exercise", "learn", "crisis", "settings"]


def collect_visible(page) -> list[dict]:
    return page.evaluate(
        """() => {
            const out = [];
            const walk = (root) => {
                const it = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
                let n;
                while ((n = it.nextNode())) {
                    const el = n.parentElement;
                    if (!el) continue;
                    const tag = el.tagName.toLowerCase();
                    if (tag === 'script' || tag === 'style' || tag === 'noscript') continue;
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') continue;
                    const r = el.getBoundingClientRect();
                    // 只收真正占据版面的元素（含滚动区外，但要有尺寸）
                    if (r.width === 0 && r.height === 0) continue;
                    const t = n.nodeValue.replace(/\\s+/g, ' ').trim();
                    // 否定词常在上一级标题里（「它不会说<em>想开点</em>」），带上父级文本
                    const pv = (el.parentElement ? el.parentElement.textContent : '').replace(/\s+/g, ' ').trim();
                    if (t) out.push({k: 'text', v: t, pv: pv.slice(0, 160), tag: tag, cls: el.className || ''});
                }
            };
            walk(document.body);
            document.querySelectorAll('[placeholder],[aria-label],[title]').forEach(el => {
                ['placeholder','aria-label','title'].forEach(a => {
                    const v = (el.getAttribute(a) || '').trim();
                    if (v) out.push({k: a, v: v, tag: el.tagName.toLowerCase(), cls: el.className || ''});
                });
            });
            return out;
        }"""
    )


def scan(page, url: str) -> dict:
    page.goto(url, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(1200)
    # 先把登录弹窗按掉（如果挡着）
    for sel in [".ny-close", "#nyClose", "[data-close]", ".modal .x"]:
        try:
            if page.locator(sel).count():
                page.locator(sel).first.click(timeout=1500)
                page.wait_for_timeout(300)
                break
        except Exception:  # noqa: BLE001
            pass

    items: list[dict] = []
    seen_views = []
    for v in VIEWS:
        try:
            # navTo 在 IIFE 里，外部拿不到；hash 是单文件里唯一真源，直接改 hash 再点导航
            page.evaluate("(v)=>{ location.hash = '#/' + v; }", v)
            page.wait_for_timeout(150)
            page.evaluate("""(v)=>{
                const a = document.querySelector('.nav-item[data-view="'+v+'"]');
                if (a) a.click();
            }""", v)
            page.wait_for_timeout(600)
            cur = page.evaluate("()=>{const s=document.querySelector('.view.on,.view.active'); return s?s.id:''}")
            seen_views.append(f"{v}->{cur}")
            items.extend(collect_visible(page))
        except Exception as exc:  # noqa: BLE001
            seen_views.append(f"{v}->ERR {type(exc).__name__}")

    hits: list[dict] = []
    for it in items:
        v = it["v"]
        for grp, words in BANNED.items():
            for w in words:
                if not w or w not in v:
                    continue
                # 否定语境豁免：「而不是被劝想开点」「它不会说想开点」属于正确用法，
                # 只有把这些词当成她自己会说的话才算违规。
                i = v.find(w)
                before = v[max(0, i - 14):i]
                ctx = before + "|" + (it.get("pv") or "")
                if any(n in ctx for n in ("而不是", "不会", "别说", "没说", "不是让", "禁止")):
                    continue
                hits.append({"grp": grp, "word": w, "where": it["tag"] + "." + str(it["cls"])[:30], "text": v[:120]})
        m = ACTION_RE.search(v)
        if m:
            hits.append({"grp": "括号动作", "word": m.group(0), "where": it["tag"], "text": v[:120]})
        m2 = ELL_RE.search(v)
        if m2:
            hits.append({"grp": "省略号", "word": m2.group(0), "where": it["tag"], "text": v[:120]})
        if "好吗？" in v or "好吗?" in v:
            hits.append({"grp": "好吗？", "word": "好吗？", "where": it["tag"], "text": v[:120]})

    # 官网首页（body.site-mode）是同一文件里的另一段，也要扫
    try:
        page.evaluate("()=>{ location.hash=''; }")
        page.wait_for_timeout(200)
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(800)
        site = collect_visible(page)
        items.extend(site)
        seen_views.append(f"site->{len(site)}")
        # 官网的可见文本也要过一遍禁语
        for it in site:
            v = it["v"]
            for grp, words in BANNED.items():
                for w in words:
                    if not w or w not in v:
                        continue
                    i = v.find(w)
                    before = v[max(0, i - 14):i]
                    ctx = before + "|" + (it.get("pv") or "")
                    if any(n in ctx for n in ("而不是", "不会", "别说", "没说", "不是让", "禁止")):
                        continue
                    hits.append({"grp": grp, "word": w, "where": "site:" + it["tag"], "text": v[:120]})
            m = ACTION_RE.search(v)
            if m:
                hits.append({"grp": "括号动作", "word": m.group(0), "where": "site", "text": v[:120]})
            m2 = ELL_RE.search(v)
            if m2:
                hits.append({"grp": "省略号", "word": m2.group(0), "where": "site", "text": v[:120]})
    except Exception as exc:  # noqa: BLE001
        seen_views.append(f"site->ERR {type(exc).__name__}")

    return {"views": seen_views, "nodes": len(items), "hits": hits}


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8616/"
    with sync_playwright() as p:
        b = p.chromium.launch()
        for w, h, label in [(1440, 900, "desktop"), (375, 812, "mobile")]:
            pg = b.new_page(viewport={"width": w, "height": h})
            pg.on("dialog", lambda d: d.dismiss())
            res = scan(pg, url)
            print(f"\n===== {label} {w}x{h} =====")
            print("views:", res["views"])
            print("nodes:", res["nodes"], "hits:", len(res["hits"]))
            for x in res["hits"]:
                print(json.dumps(x, ensure_ascii=False))
            pg.close()
        b.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
