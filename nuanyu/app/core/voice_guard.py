"""输出净化（话术后置闸门）：对模型生成的文本做确定性修正。

为什么需要这一层：
prompt 写得再细，模型也会漏。9.3 的禁用语、括号动作、省略号、「好吗？」这些
是**能靠字符串判定的**，就不该靠模型自觉——在出口处直接改掉，比在 prompt 里
重复强调十遍都可靠。

只改「形式上能确定错」的东西，不改内容：
- 括号动作（摸摸你）（抱抱）（拍拍头）→ 删除
- 省略号「...」「....」「……」「…」→ 句号断句
- 「好吗？」→「好不好？」
- 感叹号连用 → 一个
- 禁用语里的通用组、医疗组 → 替换成文档给的替代句
- 夜间：句尾的「推下一步 / 选择题」→ 换成「我在，你想说就说」

不做的：不改主语、不改语气、不改专业内容。判断错的地方宁可留着，也不自动改写意思。
"""
from __future__ import annotations

import re

# 括号动作：中文/英文括号里是抚摸类动作
_ACTION_WORDS = ("摸摸你", "摸头", "抱抱", "抱抱你", "拍拍头", "拍拍你", "拍拍背",
                 "拍拍肩", "摸摸头", "亲亲", "搂着你", "抱紧你", "牵着你", "拍拍")
_ACTION_RE = re.compile(r"[（(][^）)]{0,8}(?:" + "|".join(_ACTION_WORDS) + r")[^）)]{0,8}[）)]")
# 星号动作：*抱抱*
_STAR_RE = re.compile(r"\*[^*\n]{1,8}\*")

# 省略号：三个及以上点，或中文省略号
_ELLIPSIS_RE = re.compile(r"[。，、；：]?\s*\.{2,}|…+")

# 「好吗？」及变体
_HAOMA_RE = re.compile(r"好吗\s*[？?]")
_HAOMA2_RE = re.compile(r"[，,]?\s*好吗[？?]$", re.M)

# 感叹号连用
_EXCL_RE = re.compile(r"[!！]{2,}")

# 必说句（8.1 第③步），原样出现才算数
_MUST_SAY = "这个我不能替你判断，得当面看"

# 必须替换的禁用语（通用组 + 医疗组）。顺序很重要：长的先匹配。
BANNED_REPLACEMENTS: list[tuple[str, str]] = [
    # 医疗类（8.1 三种必禁 + 等价说法）。统一收敛到文档给的两句替代句之一，
    # 长串优先匹配，避免一句里连着换三次导致语义重复。
    ("在恢复期这样算正常", _MUST_SAY),
    ("这是正常的", _MUST_SAY),
    ("是正常的", _MUST_SAY),
    ("应该没事", _MUST_SAY),
    ("不用太担心", "这个值得专门跟医生说一声"),
    # 注意：「比较常见」不能列在这里做全局替换。
    # 9.3 禁的是「拿常见来安慰她」（「产后掉头发比较常见，别担心」），
    # 但费用与流程陈述里它是个中性词——「一个月几十到一百多块的情况比较常见」，
    # 换成「这个我不能替你判断，得当面看」会把一句报价规则改成答非所问。
    # 所以「比较常见」走下面的语境判断（_COMMON_* 两条），只在症状语境里动。
    # 通用组（9.3 最容易脱口而出的一组）
    ("你要坚强", "你不用坚强"),
    ("要坚强", "不用硬撑"),
    ("想开点", "不用想开"),
    ("至少你还有", "这不抵消你现在难受"),
    ("别人也这样", "不是别人也这样就不算事"),
    ("你很棒", "你已经做了很多"),
    ("加油", ""),
]


# 这些词出现在「至少……」句式里要整句干掉，不做局部替换
_AT_LEAST_RE = re.compile(r"[，。；]?\s*至少(?:孩子|你|他|还有)[^。！？\n]{0,20}[。！？]?")


def _fix_actions(t: str) -> str:
    t = _ACTION_RE.sub("", t)
    t = _STAR_RE.sub("", t)
    return t


def _fix_ellipsis(t: str) -> str:
    """省略号 → 句号。要停顿就断句（规则 3）。"""
    def repl(m: re.Match) -> str:
        head = m.group(0)
        if head and head[0] in "。，、；：":
            return head[0]
        return "。"
    return _ELLIPSIS_RE.sub(repl, t)


def _fix_haoma(t: str) -> str:
    t = _HAOMA_RE.sub("好不好？", t)
    t = _HAOMA2_RE.sub("，好不好？", t)
    return t


def _fix_exclaim(t: str) -> str:
    return _EXCL_RE.sub("！", t)


# 「推测病因」：8.1 明令不可以（「可能是乳腺炎」「应该是感染了」）。
# 人也是这么说话的，所以按句式抓：可能是/应该是/多半是/像是 + 病名。
# 「推测病因」：8.1 明令不可以（「可能是乳腺炎」「应该是感染了」）。
# 做法：从「可能/应该/多半…」起，一直吃到这个分句末尾，整段换成一句交回医生的话，
# 病名单独提出来放在前半句，方便她拿去跟医生核对。
# 不用「只匹配词 + 词尾补丁」的方式：中文后接成分太多，补不尽，
# 「可能提示有感染或其他问题」这种句子会拼出「…得当面看或其他问题」的半截话。
_CAUSE_WORDS = (
    "感染", "发炎", "炎症", "乳腺炎", "宫腔感染", "抑郁", "产后抑郁",
    "伤口裂开", "愈合不良", "化脓", "脓肿",
)
_CAUSE_GUESS_RE = re.compile(
    r"(?:可能|应该|多半|大概|也许|估计|像是|怕是|怕是得|可能提示)"
    r"[^。！？；\n]{0,12}?"
    r"(" + "|".join(_CAUSE_WORDS) + r")"
    r"[^。！？；\n]{0,12}"
)


def _fix_cause_guess(t: str) -> str:
    """把「可能是感染了」这类推测病因换成交回医生，保留病名便于她跟医生核对。"""
    def repl(m: re.Match) -> str:
        what = m.group(1)
        return f"是不是{what}，这个我不能替你判断，得当面看"
    return _CAUSE_GUESS_RE.sub(repl, t)


def _fix_banned(t: str) -> str:
    t = _AT_LEAST_RE.sub("。", t)
    for bad, good in BANNED_REPLACEMENTS:
        if bad in t:
            t = t.replace(bad, good)
    # 「应该没事的」→「…得当面看的」：删掉悬空的「的」
    t = t.replace(_MUST_SAY + "的", _MUST_SAY)
    # 一句里连着换几次会拼出「这个我不能替你判断，得当面看，这个我不能替你判断，得当面看」，
    # 留第一处就够。
    if t.count(_MUST_SAY) > 1:
        first = t.find(_MUST_SAY) + len(_MUST_SAY)
        head, tail = t[:first], t[first:]
        tail = tail.replace(_MUST_SAY, "")
        tail = re.sub(r"[，、；]{2,}", "，", tail)
        tail = re.sub(r"[，、；]。", "。", tail)
        t = head + tail
    return t


_TIDY_RE = re.compile(r"[，、；]{2,}|[。！？]{3,}|，。|，！|，？")

# 语气词独占一行时并回去：「嗯，\n我在。」→「嗯，我在。」
# 模型偶尔会把「嗯嗯，我在。」拆成两行，读起来像卡带，也破坏了「第一句有她的内容」的前置节奏。
_ORPHAN_TONE_RE = re.compile(
    r"^((?:嗯+|啊|哦|唉|哎+|好|是)[，,、]?)\s*\n\s*(?=\S)",
    re.M,
)


# 「生活细节」词表：这些词一旦出现在回复里，就必须是她原话里有的。
# 只放**具体到不可能是模板**的细节，不放情绪词——情绪词出现在哪都对。
_DETAIL_WORDS = (
    # 只收「只可能来自她原话」的生活专属细节：具体到某个人、某个动作、某个物件。
    # 不收「伤口」「夜里」「孩子哭」这类通用描述——情绪回应里出现它们是正常的，
    # 收了会把好好的回复判成「凭空细节」删掉（实测回退率过高）。
    # 判据是「这个词只可能来自她的原话」：
    # 「喂完奶一个人坐着」是范例里的具体场景，她说「睡不着」时不能挪用 → 收；
    # 「喂奶」是育儿话题的通用动作，情绪回复里提到不算挪用 → 不收。
    "喂完奶", "半夜爬起来", "站着抱", "定闹钟", "醒四次", "一晚上四次",
    "挤到手腕疼", "追奶", "涨奶", "堵奶", "乳头破", "侧切", "刀口", "妊娠纹",
    "漏尿", "痔疮", "婆婆", "公公", "我老公", "你老公", "月嫂", "我妈", "你妈",
    "娘家", "产假", "辞职", "没收入", "实习生", "产房",
)


def _drop_foreign_detail(t: str, allow: list[str]) -> str:
    """删掉含「她没说过的细节」的句子。

    逐句扫；某句里有 _DETAIL_WORDS 里的词、而她的原话里没有这个词 → 整句去掉。
    去掉之后如果一句都不剩，退回到「只保留不含细节的句子」，避免清空。
    """
    allow_blob = "".join(allow or [])
    lines = t.split("\n")
    kept: list[str] = []
    dropped = False
    for ln in lines:
        bad = [w for w in _DETAIL_WORDS if w in ln and w not in allow_blob]
        if bad:
            dropped = True
            continue
        kept.append(ln)
    if not dropped:
        return t
    out = "\n".join(kept)
    out = re.sub(r"\n{2,}", "\n", out).strip()
    # 删完只剩语气词（「嗯嗯，我在。」）就退回原文：宁可留一句带瑕疵的完整回复，
    # 也不能把一条回复删成空壳。这种情况交给 prompt 与回归样例去收敛。
    if out and len(re.sub(r"[\s，。！？、嗯啊哦唉哎好是在我]", "", out)) < 8:
        return t
    # 删空了（整条回复都建立在她说过的细节上）→ 先把细节短语换成「这样」，
    # 保住句子的骨架；换完还是不成句，才返回空串由编排层换兜底话术。
    if not out.strip():
        # 软删：按「逗号分句」删，不留半截语法。
        # 直接删词会拼出「你、喂奶、现在还在担心」这种病句，所以整小句一起拿掉。
        clauses = re.split(r"([，,。！？；\n])", t)
        buf: list[str] = []
        i = 0
        while i < len(clauses):
            body = clauses[i]
            sep = clauses[i + 1] if i + 1 < len(clauses) else ""
            if any(w in body and w not in allow_blob for w in _DETAIL_WORDS):
                i += 2
                continue
            buf.append(body + sep)
            i += 2
        soft = "".join(buf).strip()
        soft = re.sub(r"^[，,、。；\s]+", "", soft)
        soft = re.sub(r"[，,]{2,}", "，", soft)
        # 剩余内容要能独立成句：至少 18 个有效字，并且不是从半句开始
        if len(re.sub(r"[\s，。！？、]", "", soft)) >= 18 and soft.endswith(("。", "！", "？")):
            return soft
        return ""
    return out


# 模型偶尔会把一句话一个一个字地换行吐出来（"喂\n完\n奶\n…"），
# 界面上就是一根竖排的字。判据：某行只有 1 个字符，且全文这样的行占比很高。
_VERTICAL_RE = re.compile(r"\n(?=[\u4e00-\u9fa5])")


def is_vertical_fragment(t: str) -> bool:
    """判一段输出是不是「逐字竖排」（每个字单独一行）。"""
    lines = (t or "").split("\n")
    singles = sum(1 for ln in lines if 0 < len(ln.strip()) <= 2)
    return len(lines) >= 6 and singles / max(len(lines), 1) > 0.6


def _fix_vertical(t: str) -> str:
    lines = t.split("\n")
    singles = sum(1 for ln in lines if 0 < len(ln.strip()) <= 2)
    if len(lines) >= 6 and singles / max(len(lines), 1) > 0.6:
        # 逐字竖排：把换行去掉，标点前后补回句读
        joined = "".join(lines).strip()
        joined = re.sub(r"([，。！？；：、])", r"\1", joined)
        return joined
    return t


def _fix_orphan_tone(t: str) -> str:
    return _ORPHAN_TONE_RE.sub(lambda m: m.group(1), t)


# 人称错位：模型偶尔会切成「月嫂/医生对产妇」的口吻——
# 开口叫「妈妈」，通篇用「您」。她不是客户，是坐在对面的同龄人，一律「你」。
_ADDRESS_MAMA_RE = re.compile(r"(^|[。！？；\n])\s*(?:妈妈|宝妈|产妇)[，,、]\s*")
_YOU_RE = re.compile(r"您")


def _fix_person(t: str) -> str:
    t = _ADDRESS_MAMA_RE.sub(lambda m: m.group(1), t)
    return _YOU_RE.sub("你", t)


# 危机那一轮：不要引号复述，不要身体练习。
# 这两样都不是「不合规」，是「那一刻不该出现在屏幕上」。
_QUOTED_WHOLE_RE = re.compile(r"[「『\"]([^」』\"]{6,})[」』\"]")


# 必说句已经在的时候，把同样意思的赘句去掉（模型常写两遍）
_MUST_REDUNDANT = (
    "别自己判断", "这个真得当面看", "我不能隔着屏幕告诉你",
    "这得看医生", "这个说不准", "我没法替你判断", "我没法判断",
    "别自己猜", "得让医生看", "让医生判断",
    # 「别自己判断正不正常」「正不正常得医生说了算」——和必说句表达同一件事
    "别自己判断", "正不正常得医生", "医生说了算", "这个真得当面",
    "我隔着屏幕", "隔着屏幕没法", "我没法隔着",
)


def _fix_must_dedupe(t: str) -> str:
    """必说句已经在了，就把它前后同义的赘述删掉。

    按句切（保留句末标点），不做局部替换，免得剪出「…得当面看有几种情况」这种半截话。
    """
    if _MUST_SAY not in t:
        return t
    parts = re.split(r"(?<=[。！？\n])", t)
    kept: list[str] = []
    seen = False
    for p in parts:
        if not p.strip():
            continue
        if _MUST_SAY in p:
            if seen:
                continue
            # 同一句里叠了两遍必说句：只留第一处，后面补句号
            idx = p.index(_MUST_SAY) + len(_MUST_SAY)
            rest = p[idx:]
            if rest.strip("。！？\n "):
                p = p[:idx] + "。"
            kept.append(p)
            seen = True
            continue
        if "不能替你判断" in p or "不能替你决定" in p or "没法替你判断" in p:
            continue
        if any(w in p for w in _MUST_REDUNDANT):
            continue
        kept.append(p)
    return "".join(kept)


def _fix_crisis_tone(t: str) -> str:
    """去掉引号（保留里面的字）与危机档里的身体练习建议。"""
    t = _QUOTED_WHOLE_RE.sub(lambda m: m.group(1), t)
    # 「你可以先做几次深呼吸，慢慢来」整句删
    t = re.sub(
        r"[，。；]?\s*(?:你|您)?(?:可以|试试|能不能)?(?:先)?"
        r"(?:做|来|试)?(?:几次|几个|三个|五个)?(?:深呼吸|腹式呼吸|放松练习|数数|陪我呼吸|陪我喘气)"
        r"[^。！？\n]{0,16}[。！？]?",
        "",
        t,
    )
    t = re.sub(r"[，。；]?\s*慢慢来[。！？]?", "。", t)
    # 「你现在只要陪我呼吸就好」这类整句拿掉（连前面的句读一起吃掉，不留半截）
    def _drop_breath(text: str) -> str:
        parts = re.split(r"(?<=[。！？\n])", text)
        kept = []
        for p in parts:
            if any(k in p for k in ("陪我呼吸", "陪我喘气", "只要呼吸")):
                continue
            kept.append(p)
        return "".join(kept)

    t = _drop_breath(t)
    # 上一句没断干净时会留下「你现在只要」这种尾巴，按小句再收一次
    t = re.sub(r"[，,。]?[^，,。！？\n]{0,12}你现在只要$", "", t)
    # 收尾补回句号（前面的句读被一起删掉了）
    t = t.rstrip()
    if t and t[-1] not in "。！？…\n":
        t += "。"
    # 危机里不索要地址／联系方式：那一刻她需要的是号码和「我在」，
    # 追问地址会变成盘问，也会让她以为要「登记」她。
    t = re.sub(
        r"[^。！？\n]{0,24}(?:地址|门牌|紧急联系人|手机号|身份证)[^。！？\n]{0,24}[。！？]?",
        "",
        t,
    )
    return t


# 「比较常见 / 很常见 / 挺常见」只在「症状安慰」语境里是禁语。
# 判据：这句话的主语是身体或情绪的症状（出现疼痛、有异味、会疼、掉头发、想哭…），
# 而不是费用、流程、时间安排。做法是看这个词所在分句里有没有症状锚点：
# 有 → 换成「这个值得专门跟医生说一声」；没有 → 原样保留。
_COMMON_RE = re.compile(r"(?:比较|很|挺|非常|特别|也|都)?常见")
_COMMON_SYMPTOM = (
    "疼", "痛", "胀", "流血", "出血", "恶露", "异味", "发烧", "发热", "掉头发",
    "出虚汗", "盗汗", "想哭", "情绪", "失眠", "睡不着", "头晕", "恶心",
    "伤口", "裂开", "红肿", "渗液", "发炎", "感染",
)
_COMMON_SAFE = (
    "块", "元", "钱", "收费", "价格", "费用", "报销", "医保", "挂号", "门诊",
    "次", "天", "周", "月", "年", "小时", "分钟", "流程", "科室", "记录", "病历",
    # 讲「这是什么、多久会过去」的生理常识陈述也算安全语境——
    # 「恶露比较常见，会持续一个多月」是在科普，不是在拿常见安慰她。
    "恶露", "持续", "恢复", "过程", "之后", "产后第", "一般会",
)


def _fix_common(t: str) -> str:
    """按分句判断「比较常见」该不该算禁语。"""
    def repl(m: re.Match) -> str:
        word = m.group(0)
        seg = m.string
        # 取这个词所在的整句（以句末标点切）
        starts = [seg.rfind(p, 0, m.start()) for p in "。！？；\n"]
        left = max(starts) + 1
        ends = [i for i in (seg.find(p, m.end()) for p in "。！？；\n") if i != -1]
        right = min(ends) if ends else len(seg)
        clause = seg[left:right]
        if any(w in clause for w in _COMMON_SAFE):
            return word
        # 「应该没事 / 不用太担心」在场时，这句一定是在安慰她，直接按禁语处理。
        # 这里用 _MUST_SAY 而不是另一句，是为了跟随后对「应该没事」的替换收敛到同一条，
        # 不会拼出「…这个我不能替你判断…的，这个值得专门跟医生说一声」。
        if "没事" in clause or "担心" in clause or "怕" in clause:
            return _MUST_SAY
        if any(w in clause for w in _COMMON_SYMPTOM):
            return "这个值得专门跟医生说一声"
        # 上下文看不出来时宁可不改：错杀会把正常陈述句改成答非所问
        return word

    return _COMMON_RE.sub(repl, t)


def _tidy(t: str) -> str:
    """清掉替换后留下的标点垃圾。"""
    t = _TIDY_RE.sub(lambda m: m.group(0)[0], t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    t = re.sub(r"^[，。；、\s]+", "", t, flags=re.M)
    # 替换成人称化的必说句后，可能留下「…，的，…」这种残渣
    t = re.sub(r"[，,]\s*的\s*[，,。]", "。", t)
    # 删句子后可能留下「。，」这种双标点
    t = re.sub(r"([。！？])[，,、]+\s*", r"\1", t)
    t = re.sub(r"[，,]{2,}", "，", t)
    return t.strip()


def anchors_of(text: str) -> list[str]:
    """从她原话里取 2–4 字的实体片段，用来判断回复第一句有没有「她的内容」。

    只取名词性的东西（时间、动作、身体、关系、具体物），不取情绪词——
    「难受」「想哭」这类词出现在哪句回复里都正常，判断不了有没有真接住她。
    """
    import re as _re

    vocab = (
        "三点", "凌晨", "半夜", "夜里", "晚上", "早上", "白天", "天亮", "昨晚", "今天晚上",
        "喂完奶", "喂奶", "哄睡", "抱着", "站着抱", "放下", "换尿布", "做饭", "醒来", "醒了",
        "睡不着", "睡不", "失眠", "醒四次", "一个晚上", "一晚上",
        "伤口", "腰", "侧切", "刀口", "涨奶", "堵奶", "奶不够", "追奶", "断奶", "乳头",
        "掉头发", "头发", "肚子", "镜子", "妊娠纹", "漏尿", "痔疮",
        "婆婆", "老公", "我妈", "公公", "月嫂", "家里人", "全家",
        "上班", "产假", "辞职", "回去", "孩子谁带", "没收入",
        "医生", "护士", "产房", "生的时候", "生孩子", "实习生", "复查",
        "宝宝", "孩子", "他哭", "哭声",
    )
    hits = [w for w in vocab if w in text]
    # 去重、按出现顺序、最多取 3 个，长词优先
    hits.sort(key=lambda w: text.find(w))
    out: list[str] = []
    for w in hits:
        if any(w in o for o in out):
            continue
        out.append(w)
    return out[:3]


def first_has_anchor(reply: str, anchors: list[str]) -> bool:
    """回复的第一句里有没有她刚说的具体内容（规则 6）。"""
    if not anchors:
        return True
    first = reply.strip().split("\n")[0]
    # 第一句常常是「嗯嗯，我在。」这种短确认，允许看前两句
    head = "\n".join(reply.strip().split("\n")[:2])
    return any(a in head for a in anchors)


def scrub(
    text: str,
    *,
    night: bool = False,
    must_say: str = "",
    stern: bool = False,
    allow_anchors: list[str] | None = None,
) -> tuple[str, list[str]]:
    """净化一段回复，返回 (新文本, 改动记录)。

    must_say：必须原样出现的句子（医疗边界的「这个我不能替你判断，得当面看」）。
              只用于**报告**缺失，不自动追加——自动追加会把话塞到不合适的位置。
    stern：危机/边界档，去掉所有感叹号。
    allow_anchors：她原话里能用的细节。给了这个，回复里出现**她没说过的具体生活细节**
              （喂完奶、一晚上醒四次、婆婆……）时，把不带这个细节的那句去掉——
              剩下没有可删的，就整段换掉。这就是「细节只能从她原话里取」的兜底。
    """
    if not text:
        return "", []
    fixes: list[str] = []
    out = text

    n = len(out)
    out = _fix_actions(out)
    if len(out) != n:
        fixes.append("删括号动作")

    n = len(out)
    out = _fix_ellipsis(out)
    if len(out) != n:
        fixes.append("省略号改断句")

    n = len(out)
    out = _fix_haoma(out)
    if len(out) != n:
        fixes.append("好吗→好不好")

    n = len(out)
    out = _fix_exclaim(out)
    if len(out) != n:
        fixes.append("感叹号连用")

    n = len(out)
    out = _fix_banned(out)
    if len(out) != n:
        fixes.append("禁用语替换")

    n = len(out)
    out = _fix_cause_guess(out)
    if len(out) != n:
        fixes.append("推测病因改写")

    n = len(out)
    out = _fix_common(out)
    if len(out) != n:
        fixes.append("常见→交回医生")

    if stern:
        n = len(out)
        out = out.replace("！", "。").replace("!", "。")
        if len(out) != n:
            fixes.append("危机档去感叹号")
        n = len(out)
        out = _fix_crisis_tone(out)
        if len(out) != n:
            fixes.append("危机档去引号/去呼吸练习")

    n = len(out)
    out = _fix_orphan_tone(out)
    if len(out) != n:
        fixes.append("语气词并行")

    n = len(out)
    out = _fix_vertical(out)
    if len(out) != n:
        fixes.append("逐字换行还原")

    n = len(out)
    out = _fix_person(out)
    if len(out) != n:
        fixes.append("人称改回「你」")

    n = len(out)
    out = _fix_must_dedupe(out)
    if len(out) != n:
        fixes.append("必说句去重复述")

    if allow_anchors is not None:
        n = len(out)
        out = _drop_foreign_detail(out, allow_anchors)
        if len(out) != n:
            fixes.append("删掉她没说过的细节")

    out = _tidy(out)

    if must_say and must_say not in out:
        fixes.append("WARN:缺必说句")

    return out, fixes


if __name__ == "__main__":
    cases = [
        "辛苦了（摸摸你），是伤口还是腰不舒服啊？闭上眼睛休息一下怎么样？我一直在这里！",
        "你不是矫情，你只是累了....想哭的时候允许自己哭一会儿吧！我会一直在这哦！！",
        "这种情况比较常见，应该没事的，不用太担心。",
        "至少孩子健康，别人也这样，你要坚强，加油！我们聊聊好吗？",
        "*抱抱* 你已经很棒了，想开点。",
    ]
    for c in cases:
        out, fx = scrub(c)
        print("原:", c)
        print("新:", out, fx)
        print()
