#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从「了解栏科普内容库 v2.0」docx 抽取 31 张卡片，生成可注入 warmisle.html 的 JS 数据。
只用标准库 + python-docx。输出 JSON 到 stdout 或指定文件。"""
import json, re, sys
from docx import Document

SRC = "/root/uploads/wb-agentserver-c7c66a52-d13b-4207-8c02-57b294ba538c-uploads-1796285/暖屿_了解栏科普内容库v2.0_循证版(1).docx"

# 分类 -> (data-cat, 标签配色 class)
CAT_MAP = {
    "睡眠": ("sleep", "t3"),
    "情绪": ("mood", "t1"),
    "喂养": ("feed", "t2"),
    "身体恢复": ("body", "t4"),
    "对宝宝的感觉": ("baby", "t1"),
    "家人关系": ("family", "t2"),
    "看医生": ("doctor", "t4"),
    "身体形象": ("image", "t3"),
    "现实压力": ("pressure", "t5"),
    "没人告诉你的事": ("list", "t5"),
}
# 对话入口依赖的两个 id，挂到最贴合的卡片
ID_MAP = {
    "挂什么科": "k-doctor-visit",
    "没人提前告诉我的那些事": "k-never-told",
}

def main():
    doc = Document(SRC)
    paras = [p.text.strip() for p in doc.paragraphs]

    cards, cur = [], None
    for t in paras:
        if not t:
            continue
        m = re.match(r"^([^｜]{2,12})\s*｜\s*(.+)$", t)
        if m and m.group(1).strip() in CAT_MAP and not t.startswith("格式："):
            cat, title = m.group(1).strip(), m.group(2).strip()
            cur = {"catText": cat, "title": title, "summary": "",
                   "secs": [], "evi": ""}
            cards.append(cur)
            continue
        if cur is None:
            continue
        if t.startswith("摘要："):
            cur["summary"] = t[3:].strip()
        elif re.match(r"^[①②③④]", t):
            body = re.sub(r"^[①②③④]\s*", "", t)
            if "：" in body:
                head, rest = body.split("：", 1)
            else:
                head, rest = "", body
            cur["secs"].append([head.strip(), rest.strip()])
        elif t.startswith("【依据】"):
            cur["evi"] = t[4:].strip()

    out = []
    for c in cards:
        cat, tag_cls = CAT_MAP[c["catText"]]
        evi = c["evi"]
        lvl = ""
        m = re.match(r"^([A-Da-d]|法律依据|汇总卡)", evi)
        if m:
            lvl = m.group(1)
        out.append({
            "id": ID_MAP.get(c["title"], ""),
            "cat": cat, "catText": c["catText"], "tagCls": tag_cls,
            "title": c["title"], "summary": c["summary"],
            "secs": c["secs"],
            "evi": evi, "eviLevel": lvl,
        })

    # 质检
    bad = [x for x in out if not x["summary"] or len(x["secs"]) < 3 or not x["evi"]]
    stats = {
        "total": len(out),
        "by_cat": {k: sum(1 for x in out if x["catText"] == k) for k in CAT_MAP},
        "by_level": {},
        "with_id": [x["id"] for x in out if x["id"]],
        "bad": [x["title"] for x in bad],
        "missing_secs": {x["title"]: len(x["secs"]) for x in out if len(x["secs"]) != 4},
    }
    for x in out:
        stats["by_level"][x["eviLevel"]] = stats["by_level"].get(x["eviLevel"], 0) + 1

    payload = {"stats": stats, "posts": out}
    if len(sys.argv) > 1:
        with open(sys.argv[1], "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        print(json.dumps(stats, ensure_ascii=False, indent=1))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    main()
