"""家属端后端 v4 全链路自测。

覆盖：身份、空白态、邀请码生命周期、多家属、日报逐项发送、概况、
诉求草稿→确认→撤回、暂停、解绑、越权、限流。

用法：
    python3 tools/test_family.py            # 默认 127.0.0.1:8807
    BASE=http://127.0.0.1:8807 python3 tools/test_family.py
"""
from __future__ import annotations

import json
import os
import sys
import time

import requests

BASE = os.environ.get("BASE") or "http://127.0.0.1:8807"
PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond else "  << " + str(detail)[:300]))


def login(phone: str) -> requests.Session:
    s = requests.Session()
    r = s.post(BASE + "/api/auth/send-code", json={"phone": phone}, timeout=10).json()
    code = r.get("demo_code")
    if not code:
        raise SystemExit(f"拿不到演示码：{r}")
    r = s.post(BASE + "/api/auth/login-code", json={"phone": phone, "code": code}, timeout=10).json()
    if not r.get("ok"):
        raise SystemExit(f"登录失败：{r}")
    return s


def j(r) -> dict:
    try:
        return r.json()
    except Exception:  # noqa: BLE001
        return {"_status": r.status_code, "_text": r.text[:200]}


def main() -> int:
    print("=== 0. 未登录")
    anon = requests.get(BASE + "/api/family/home", timeout=10)
    check("未登录读 home 返回 401", anon.status_code == 401, anon.text)
    check("未登录带 login 标记", j(anon).get("login") is True, anon.text)
    check("health 无需登录", j(requests.get(BASE + "/api/family/health", timeout=10)).get("ok") is True)

    print("=== 1. 三个账号登录")
    mom = login(os.environ.get("MOM_PHONE", "13900000001"))
    hus = login(os.environ.get("HUS_PHONE", "13900000002"))
    mil = login(os.environ.get("MIL_PHONE", "13900000003"))
    me = j(mom.get(BASE + "/api/family/whoami", timeout=10))
    check("产妇 whoami 拿到结构", "asMother" in me and "asFamily" in me, me)
    check("新号 asMother.active 为假", me["asMother"]["active"] is False, me)

    print("=== 2. 丈夫未绑定：家属端必须空白")
    h0 = j(hus.get(BASE + "/api/family/home", timeout=10))
    check("未绑定 state=empty", h0.get("state") == "empty", h0)
    check("空白态不给任何条目", h0.get("items") in (None, []), h0)
    check("空白态不含角色信息", "roleLabel" not in h0, h0)
    check("空白态不给手机号", "motherMasked" not in h0, h0)

    print("=== 3. 产妇生成邀请码")
    inv = j(mom.post(BASE + "/api/family/invite", json={"role": "husband"}, timeout=10))
    check("生成 6 位码", inv.get("ok") and len(str(inv.get("code"))) == 6, inv)
    code_hus = str(inv.get("code"))
    check("角色回传中文", inv.get("roleLabel") == "丈夫", inv)
    ov = j(mom.get(BASE + "/api/family/overview", timeout=10))
    check("概览里有 1 个可用码", len([x for x in ov.get("invites", []) if x.get("usable")]) == 1, ov.get("invites"))

    print("=== 4. 错码 / 绑定")
    bad = j(hus.post(BASE + "/api/family/bind", json={"code": "000000"}, timeout=10))
    check("错码被拒", bad.get("ok") is False and "邀请码" in str(bad.get("error")), bad)
    ok = j(hus.post(BASE + "/api/family/bind", json={"code": code_hus}, timeout=10))
    check("正确码绑定成功", ok.get("ok") is True and ok.get("bound") is True, ok)
    check("回传角色=丈夫", ok.get("roleLabel") == "丈夫", ok)
    reuse = j(mil.post(BASE + "/api/family/bind", json={"code": code_hus}, timeout=10))
    check("同一个码不能二次使用", reuse.get("ok") is False, reuse)
    h1 = j(hus.get(BASE + "/api/family/home", timeout=10))
    check("绑定后 state=bound", h1.get("state") == "bound", h1)
    check("绑定后仍无内容", h1.get("count") == 0, h1)
    check("绑定后有热线上限信息", len(h1.get("hotlines") or []) >= 2, h1.get("hotlines"))

    print("=== 5. 日报：先存草稿，丈夫看不到")
    day = time.strftime("%Y-%m-%d")
    d = j(mom.post(BASE + "/api/family/daily", json={
        "day": day, "sleepHours": 4.5, "sleepParts": 3, "mood": "flat",
        "body": ["wound", "back"], "feed": "mixed", "feedTimes": 8,
        "note": "今天有点撑不住，但还是想让你知道。",
    }, timeout=10))
    check("存日报成功", d.get("ok") is True and d.get("saved") is True, d)
    check("未发送时丈夫仍是 0 条", j(hus.get(BASE + "/api/family/home", timeout=10)).get("count") == 0)

    print("=== 6. 只发其中两项")
    sd = j(mom.post(BASE + "/api/family/daily/send", json={
        "day": day, "fields": ["sleep", "mood"]}, timeout=10))
    check("发送成功", sd.get("ok") is True and sd.get("sent") == 1, sd)
    check("只生成 2 行", len(sd.get("lines") or []) == 2, sd.get("lines"))
    hd = j(hus.get(BASE + "/api/family/home", timeout=10))
    check("丈夫看到 1 条", hd.get("count") == 1, hd)
    txt = hd["items"][0]["text"] if hd.get("items") else ""
    check("含睡眠那句", "睡了 4.5 小时" in txt and "醒了 3 次" in txt, txt)
    check("含情绪那句", "情绪有点低" in txt, txt)
    check("未选的身体项没有泄露", "伤口" not in txt, txt)
    check("未选的喂养项没有泄露", "喂了 8 次" not in txt, txt)
    check("未选的原话没有泄露", "撑不住" not in txt, txt)

    print("=== 7. 全项发送 + 危机提示")
    sd2 = j(mom.post(BASE + "/api/family/daily/send", json={
        "day": day, "fields": ["sleep", "mood", "body", "feed", "note"]}, timeout=10))
    check("全项发送成功", sd2.get("ok") is True, sd2)
    check("原话里有危机词时置 crisis 标记", sd2.get("crisis") is True, sd2.get("crisis"))
    hd2 = j(hus.get(BASE + "/api/family/home", timeout=10))
    check("丈夫看到 2 条", hd2.get("count") == 2, hd2.get("count"))
    all_txt = "\n".join(x["text"] for x in hd2["items"])
    check("身体项出现", "伤口还疼" in all_txt and "腰酸" in all_txt, all_txt)
    check("喂养项出现", "混合喂养，喂了 8 次" in all_txt, all_txt)

    print("=== 8. 概况（从聊天提炼）")
    mom.post(BASE + "/api/history", json={"messages": [
        {"role": "me", "text": "今天特别累，不想说话"},
        {"role": "ai", "text": "我在。"},
        {"role": "me", "text": "累得撑不住，孩子一直哭"},
    ]}, timeout=10)
    mom.post(BASE + "/api/history", json={"messages": [
        {"role": "me", "text": "晚上又醒了三次，累"},
    ]}, timeout=10)
    ins = j(mom.get(BASE + "/api/family/insight?days=7", timeout=10))
    check("概况非空", ins.get("empty") is False and len(ins.get("items") or []) >= 2, ins)
    check("概况里没有风险等级字样", "抑郁" not in json.dumps(ins, ensure_ascii=False), ins)
    check("概况统计到 3 次发言", ins.get("talkCount") == 3, ins.get("talkCount"))
    si = j(mom.post(BASE + "/api/family/insight/send", json={"items": ins["items"]}, timeout=10))
    check("概况发送成功", si.get("ok") is True and si.get("sent") == 1, si)
    check("丈夫看到 3 条", j(hus.get(BASE + "/api/family/home", timeout=10)).get("count") == 3)

    print("=== 9. 诉求：草稿 → 预览 → 确认")
    sh = j(mom.post(BASE + "/api/family/share", json={
        "kind": "need", "needKey": "night_feed"}, timeout=10))
    check("生成草稿", sh.get("ok") is True and sh.get("status") == "draft", sh)
    check("预览按人给出", len(sh.get("preview") or []) == 1, sh.get("preview"))
    check("丈夫版措辞正确", "今晚你来一次夜奶" in (sh["preview"][0]["text"] if sh.get("preview") else ""), sh)
    check("草稿期间丈夫仍是 3 条", j(hus.get(BASE + "/api/family/home", timeout=10)).get("count") == 3)
    ss = j(mom.post(BASE + "/api/family/share/send", json={"id": sh["id"]}, timeout=10))
    check("确认发送", ss.get("ok") is True, ss)
    check("丈夫看到 4 条", j(hus.get(BASE + "/api/family/home", timeout=10)).get("count") == 4)

    print("=== 10. 第二个家属（婆婆）：只看自己那份")
    inv2 = j(mom.post(BASE + "/api/family/invite", json={"role": "mother_in_law"}, timeout=10))
    code_mil = str(inv2.get("code"))
    check("婆婆码与丈夫码不同", code_mil != code_hus, (code_mil, code_hus))
    mil_bind = j(mil.post(BASE + "/api/family/bind", json={"code": code_mil}, timeout=10))
    check("婆婆绑定成功", mil_bind.get("ok") is True, mil_bind)
    hm = j(mil.get(BASE + "/api/family/home", timeout=10))
    check("婆婆此时 0 条（之前都只发丈夫）", hm.get("count") == 0, hm.get("count"))

    sh2 = j(mom.post(BASE + "/api/family/share", json={
        "kind": "need", "needKey": "no_judge"}, timeout=10))
    check("同时发给两人的草稿", len(sh2.get("preview") or []) == 2, sh2.get("preview"))
    texts = {p["role"]: p["text"] for p in sh2.get("preview", [])}
    check("丈夫版与婆婆版措辞不同", texts.get("husband") != texts.get("mother_in_law"),
          texts)
    check("婆婆版不提「你别纠正」", "纠正" not in str(texts.get("mother_in_law")), texts)
    mom.post(BASE + "/api/family/share/send", json={"id": sh2["id"]}, timeout=10)
    hm2 = j(mil.get(BASE + "/api/family/home", timeout=10))
    hh2 = j(hus.get(BASE + "/api/family/home", timeout=10))
    check("婆婆看到 1 条", hm2.get("count") == 1, hm2.get("count"))
    check("丈夫看到 5 条", hh2.get("count") == 5, hh2.get("count"))
    check("两人文案不同", hm2["items"][0]["text"] != hh2["items"][0]["text"] if hm2.get("items") and hh2.get("items") else False)

    print("=== 11. 撤回")
    rv = j(mom.post(BASE + "/api/family/revoke", json={"id": sh2["id"]}, timeout=10))
    check("撤回成功", rv.get("revoked") is True, rv)
    check("婆婆立刻少一条", j(mil.get(BASE + "/api/family/home", timeout=10)).get("count") == 0)
    check("丈夫立刻少一条", j(hus.get(BASE + "/api/family/home", timeout=10)).get("count") == 4)

    print("=== 12. 暂停 / 恢复")
    mom.post(BASE + "/api/family/pause", json={"paused": True}, timeout=10)
    hp = j(hus.get(BASE + "/api/family/home", timeout=10))
    check("暂停后 state=paused", hp.get("state") == "paused", hp)
    check("暂停后一条都不给", hp.get("items") == [], hp)
    mom.post(BASE + "/api/family/pause", json={"paused": False}, timeout=10)
    check("恢复后 4 条回来", j(hus.get(BASE + "/api/family/home", timeout=10)).get("count") == 4)

    print("=== 13. 越权")
    ob_h = j(hus.get(BASE + "/api/family/outbox", timeout=10))
    check("丈夫看不到产妇的发件箱", ob_h.get("items") == [], ob_h)
    ov_h = j(hus.get(BASE + "/api/family/overview", timeout=10))
    check("丈夫的概览里没有别人的家属", ov_h.get("bonds") == [], ov_h.get("bonds"))
    wk = j(hus.get(BASE + "/api/family/whoami", timeout=10))
    check("丈夫的 whoami 里 asMother 为假", wk["asMother"]["active"] is False, wk)

    print("=== 14. 解绑后家属立刻空白")
    bonds = j(mom.get(BASE + "/api/family/overview", timeout=10)).get("bonds") or []
    hus_bond = [b for b in bonds if b["role"] == "husband"]
    check("找到丈夫那条绑定", len(hus_bond) == 1, bonds)
    j(mom.post(BASE + "/api/family/unbind", json={"bondId": hus_bond[0]["id"]}, timeout=10))
    hu = j(hus.get(BASE + "/api/family/home", timeout=10))
    check("解绑后回到 empty", hu.get("state") == "empty", hu)
    check("解绑后一条也看不到", hu.get("items") == [], hu)

    print("=== 15. 家属自己退出")
    hm3 = j(mil.get(BASE + "/api/family/home", timeout=10))
    check("婆婆还绑着", hm3.get("state") == "bound", hm3.get("state"))
    j(mil.post(BASE + "/api/family/leave", json={}, timeout=10))
    check("退出后空白", j(mil.get(BASE + "/api/family/home", timeout=10)).get("state") == "empty")

    print("=== 16. 一个号不能同时挂两家")
    # 先让丈夫重新绑回来
    inv3 = j(mom.post(BASE + "/api/family/invite", json={"role": "husband"}, timeout=10))
    j(hus.post(BASE + "/api/family/bind", json={"code": inv3["code"]}, timeout=10))
    other = login(os.environ.get("OTHER_PHONE", "13900000004"))
    inv_o = j(other.post(BASE + "/api/family/invite", json={"role": "mother_in_law"}, timeout=10))
    again = j(hus.post(BASE + "/api/family/bind", json={"code": inv_o["code"]}, timeout=10))
    check("已绑定时拒绝再绑", again.get("ok") is False and again.get("already") is True, again)

    print("=== 17. 邀请码过期")
    inv4 = j(mom.post(BASE + "/api/family/invite", json={"role": "friend"}, timeout=10))
    import sqlite3

    db = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "data", "family", "family.db")
    c = sqlite3.connect(db)
    c.execute("UPDATE invites SET expires_at='2020-01-01T00:00:00+08:00' WHERE code=?", (inv4["code"],))
    c.commit()
    c.close()
    exp = j(other.post(BASE + "/api/family/bind", json={"code": inv4["code"]}, timeout=10))
    check("过期码被拒", exp.get("ok") is False and "过期" in str(exp.get("error")), exp)

    print("=== 18. 爆破限流")
    last = None
    hit = False
    for i in range(14):
        r = other.post(BASE + "/api/family/bind", json={"code": "111111"}, timeout=10)
        last = j(r)
        if r.status_code == 429:
            hit = True
            break
    check("连续错码会被限流", hit, f"最后一次 {last}")

    print("=== 19. 参数校验")
    bad1 = j(mom.post(BASE + "/api/family/daily", json={"day": "2026/12/04"}, timeout=10))
    check("日期格式错误被拒", bad1.get("ok") is False, bad1)
    bad2 = j(mom.post(BASE + "/api/family/daily/send", json={"day": day, "fields": []}, timeout=10))
    check("一项都不选被拒", bad2.get("ok") is False, bad2)
    bad3 = j(mom.post(BASE + "/api/family/share", json={"kind": "note", "text": ""}, timeout=10))
    check("空原话被拒", bad3.get("ok") is False, bad3)
    bad4 = j(mom.post(BASE + "/api/family/share", json={
        "kind": "need", "needKey": "night_feed", "bondIds": [999999]}, timeout=10))
    check("不存在的 bondId 被拒", bad4.get("ok") is False, bad4)

    print()
    print(f"通过 {len(PASS)} · 失败 {len(FAIL)}")
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  -", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
