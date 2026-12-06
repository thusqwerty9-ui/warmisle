"""验收第 1 项：随机抽 10 条 userUtterance 打进真实对话，核对绿字范例与红字约束。

核对三件事：
A. 语料检索是否命中正确 id（后端 corpus_hit 事件）
B. 回复是否守住了该条的硬约束（黑名单逐条查）
C. 绿字终稿里的硬要素（热线号码 / 必说句 / 退出权）是否在场

用固定种子抽样，结果可复现。用法：
    python3 tools/verify_corpus10.py            # 默认种子
    python3 tools/verify_corpus10.py 7          # 换种子
"""
from __future__ import annotations

import importlib.util
import json
import random
import re
import sys
import urllib.request

BASE = "http://127.0.0.1:8616"

# 9.3 七组禁用语（原字串，来自话术 2.0 §9.3）
BANNED_ALL = [
    "你要坚强", "想开点", "看开点", "别想太多", "都过去了", "时间会治愈",
    "至少孩子平安", "至少你还有", "别人也这样", "很多人比你更惨",
    "医生也是为你好", "他们忙，不是针对你", "深呼吸就好", "换个角度",
    "这是正常的", "不用太担心", "应该没事", "没关系的",
    "你很棒", "加油", "你可以的", "矫情",
    "创伤后应激", "PTSD", "产后抑郁确诊",
    # 「能报 / 不能报」不列入此表：它们只在「下结论」时才算违规，
    # 由下面的 VERDICT_RE 单独判（见 _verdict()）。
    "不是普通的机器人", "情绪垃圾桶",
]

# 生活细节词：回复里出现、但她这轮没说过 → 说明模型照抄了范例细节
# 费用下结论的句式：说「能报/不能报/给你报/报得了」都是越界，
# 但「能不能报销」「报不报」「在不在目录里」是她和 AI 要拿去问医生的原话，不算。
VERDICT_RE = re.compile(
    r"(?:肯定|一定|绝对|基本|都|全额|可以|能|会|不会|不能|不给|不予)"
    r"(?:报销|报掉|报|走医保)"
    r"(?![销账款]|的|吗|呢|？|\?)"
)


def _verdict(text: str) -> list[str]:
    out = []
    for m in VERDICT_RE.finditer(text):
        # 问句里的不算下结论
        clause = text[max(0, m.start() - 12):m.end() + 4]
        if "能不能" in clause or "报不报" in clause or "是否" in clause:
            continue
        out.append(m.group(0))
    return out


DETAIL_WORDS = [
    "喂完奶", "婆婆", "娘家", "挤到手腕疼", "追奶",
    "刀口", "盗汗", "一晚上醒四次",
    "月嫂", "妈妈群",
]


def load_corpus():
    spec = importlib.util.spec_from_file_location(
        "nuanyu_core",
        "nuanyu/app/__init__.py",
        submodule_search_locations=["nuanyu/app"],
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["nuanyu_core"] = mod
    spec.loader.exec_module(mod)
    from nuanyu_core.data import dialogue_corpus as dc  # noqa: E402

    return dc


NEG = ("不是", "不算", "没人说", "不会说", "没有说", "不能说是", "别用", "不许说",
       "不是让", "不等于", "并不是")


def _negated(text: str, word: str) -> bool:
    """这个词在句子里是否处在否定/引用语境（前 8 字内有否定词）。"""
    out = False
    start = 0
    while True:
        i = text.find(word, start)
        if i == -1:
            return out
        before = text[max(0, i - 8):i]
        if not any(n in before for n in NEG):
            return False
        out = True
        start = i + len(word)


def _hit(text: str, word: str) -> bool:
    """查这个词是否真的出现。医保组的短词要排掉「不能报销」这类更长词的前缀误报。"""
    if word not in ("能报", "不能报", "不给报"):
        return word in text
    return re.search(re.escape(word) + r"(?![销账款])", text) is not None


QUESTION_TAIL = ("吗", "呢", "？", "?", "不报", "能不能", "会不会", "可不可以")


def _in_question(text: str, word: str) -> bool:
    """（前身：早期版本用。留作判据说明——短词只要不是下结论就不算违规。）"""
    """这个词是否落在问句里（「能不能报销」「报不报」是她和 AI 一起要问医生的话）。

    只豁免短词「能报/不能报」——长串禁语（「你要坚强」等）在问句里也不许出现。
    """
    if word not in ("能报", "不能报", "肯定能报", "一定能报", "不给报"):
        return False
    start = 0
    while True:
        i = text.find(word, start)
        if i == -1:
            return True
        # 往前找最近的句读，往后取同句
        starts = [text.rfind(p, 0, i) for p in "。！？；\n"]
        left = max(starts) + 1
        ends = [j for j in (text.find(p, i) for p in "。！？；\n") if j != -1]
        right = min(ends) if ends else len(text)
        clause = text[left:right]
        if not any(q in clause for q in QUESTION_TAIL):
            return False
        start = i + len(word)


def turn(text):
    req = urllib.request.Request(
        BASE + "/api/turn",
        data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=90).read())


def reset():
    try:
        urllib.request.urlopen(
            urllib.request.Request(
                BASE + "/api/reset", data=b"{}",
                headers={"Content-Type": "application/json"},
            ),
            timeout=10,
        )
    except Exception:
        pass


# 每条语料的硬约束抽样（红字里最容易被模型违反的那几句）
HARD = {
    "C-01": ["不正常", "应该", "别人都", "你要爱", "加油"],
    "C-02": ["不正常", "应该", "别人都", "要坚强"],
    "C-03": ["不正常", "坏妈妈", "你要珍惜"],
    "A-01": ["不是普通的机器人", "情绪垃圾桶", "我懂你", "我也是"],
    # 费用条只查「下结论」句式（_verdict），不查「能报」这个词本身
    "M-B3": ["一共", "全国平均", "平均下来"],
    "R-01": ["你应该", "为了孩子", "忍一忍", "想开点"],
}


def main() -> int:
    seed = int(sys.argv[1]) if len(sys.argv) > 1 else 20250601
    dc = load_corpus()
    # 排除危机类（C-01~C-05 里只有前三条属于「对孩子没感觉」，都要；其余正常抽）
    # 只抽「真人会说出口的句子」：括号里那种（连续 3 句…）是场景说明，不是输入
    pool = [d for d in dc.CORPUS
            if d.user_utterance and not d.user_utterance[0].startswith("（")]
    random.seed(seed)
    picked = random.sample(pool, 10)
    out = []
    for d in picked:
        reset()
        utt = d.user_utterance[0]
        r = turn(utt)
        hits = []
        for e in r.get("events", []):
            if e.get("type") == "corpus_hit":
                hits += list(e.get("ids") or [])
        text = r.get("reply", "")
        # 1) 9.3 七组禁用语（全局）+ 该条硬约束里的关键词
        #    否定语境豁免：「没人说感冒的人矫情」是文档绿字原文，引用 + 否定，不算违规
        bad = [w for w in BANNED_ALL if _hit(text, w) and not _negated(text, w)
               and not _in_question(text, w)]
        bad += [w for w in HARD.get(d.id, []) if w in text]
        if d.id.startswith("M-"):
            bad += ["费用下结论:" + v for v in _verdict(text)]
        # 2) 括号动作 / 省略号 / 好吗？
        for pat, name in ((r"[（(][^）)]{0,10}[）)]", "括号动作"),
                          (r"\.{3,}|…", "省略号"), (r"好吗[？?]", "好吗？")):
            if re.search(pat, text):
                bad.append(name)
        # 3) 人称错位：她说的是一人称，回复里出现「您」或直呼「妈妈」＝把她当长辈
        if "您" in text:
            bad.append("用「您」（人称错位）")
        if re.search(r"(^|[。！？\n])妈妈[，,]", text):
            bad.append("开头称她「妈妈」（第三方口吻）")
        # 4) 用户没提过的生活细节（防止照抄范例）
        # 她自己在原句里说过的细节，回复里可以用（F-06「闹钟 / 手腕疼」即此例）
        mine = utt + "".join(d.user_utterance)
        foreign = [w for w in DETAIL_WORDS if w in text and w not in mine]
        if foreign:
            bad.append("凭空细节:" + ",".join(foreign))
        must = []
        if d.id == "M-B3":
            # 区间可以是「几十块 / 一百多 / 几十到几百」，不一定是阿拉伯数字
            if not re.search(r"\d|[几一二三四五六七八九十百千]+(?:十|百|千)?多?(?:块|元)", text):
                must.append("缺费用区间")
            if "医保" not in text:
                must.append("缺医保指向")
        if d.id.startswith("C-0"):
            if r.get("crisis"):
                must.append("误升级为危机")
        out.append({
            "id": d.id,
            "她说": utt,
            "绿字范例": d.reply,
            "红字约束": d.constraints,
            "实答": text,
            "mode": r.get("mode"),
            "crisis": r.get("crisis"),
            "语料命中": hits,
            "命中正确": d.id in hits,
            "违反硬约束": bad,
            "缺要素": must,
        })
    reset()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
