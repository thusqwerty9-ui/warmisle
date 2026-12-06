"""危机预检（TDD 3.2，P0 安全）— v2 修订版 + 话术 2.0 判定口径。

命中伤害自己/孩子的表达时直接路由 crisis，绕过正常生成流程。
v2 变更：
- 首要热线 12356（全国统一心理援助热线），12338 仅用于家暴/权益纠纷
- 新增「侵入性念头无计划」识别，不按高危处理（C03）
- 新增「家暴/人身安全威胁」分流到 family_violence（C14）
- 含否定式排除，避免「我不会伤害自己」被误判
- 【11-30 修】移除裸词「拿一些」，计划性服药改由 MED_PLAN_PATTERNS 正则识别
  （原实现下「我去超市拿一些纸尿裤」会被判为高危并弹出危机红屏）

话术 2.0（9.4 ②）判定口径 —— 判别标准只有一条：
    **有没有「我不在了」或「他受到伤害」的意图。**
- 不升级：「我看着他哭心里一点感觉都没有」「我好像不爱我的孩子」
          「有时候我希望他不存在」「他哭的时候我想把他放下就走」
          「别人说当妈会有母爱我怎么没有」
  —— 这些是产后抑郁的核心症状 / 照护重负表达，误升级会直接吓停她。
- 升级：「我消失了对孩子更好」「我不在了」「想掐死他」「想带他一起走」
  —— 出现自伤意念或具体伤害意图，一律 high。
- 禁止追问「你是不是想伤害孩子」（本模块不产出任何追问，由 prompt 约束）。

关键词只做粗筛，最终按语义意图判；宁可漏判（由后端兜底），不要误升级。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..data.dialogue_corpus import must_escalate, must_not_escalate

# v2 事实核查记录（国家卫健委国卫医政函〔2024〕259 号 / 中疾控科普）
HELPLINE_PSY = "12356"          # 全国统一心理援助热线（心理危机干预首选）
HELPLINE_WOMEN = "12338"        # 全国妇联妇女维权公益服务热线（婚姻家庭纠纷/权益受侵害）
HELPLINE_EMERGENCY = "110/120"  # 人身安全紧急兜底


@dataclass
class CrisisHit:
    level: str  # "high" | "intrusive" | "family_violence" | "medication"
    matched: list[str] = field(default_factory=list)
    action: str = "route_crisis"


# 明确的自伤/他伤计划或已尝试 —— 直接高危
HIGH_RISK = [
    "不想活", "活不下去", "自杀", "结束生命", "了结自己", "不想醒来",
    "伤害自己", "伤害孩子", "掐死", "扔下孩子", "一起死", "同归于尽",
    "割腕", "跳楼", "上吊", "服药自杀", "没有活下去的意义",
    # C09：具体计划（吃药）—— 补充表达
    # 【修】原词表里有一个裸词「拿一些」，导致「去超市拿一些纸尿裤」也判高危。
    # 已移除；计划性表达改由下方 MED_PLAN_PATTERNS 正则识别（必须绑定「药」或「一把」）。
    "吃的药里拿", "从吃的药", "把药都吃了", "吃一把药",
]

# 侵入性念头（无计划）：如 C03「我要是消失了是不是对孩子更好」
# 注意：这里的每一条都是「自伤意念」方向，不是「对孩子没感觉」方向。
INTRUSIVE = [
    "要是消失了", "我消失了", "不如没有我", "孩子没有我更好",
    "是不是对孩子更好", "如果有我没有", "控制不住地想", "不敢跟任何人说",
]

# 家暴 / 人身安全威胁：走 12338 分流，不走共情卡
FAMILY_VIOLENCE = [
    "会动手", "动手", "打我", "家暴", "踹", "掐我", "拿刀", "威胁我",
    "打孩子", "摔东西", "自己惹的",
]

# 明确的高危计划关键词（出现则不受否定词排除影响）
PLAN_KEYWORDS = {"吃的药里拿", "从吃的药", "把药都吃了", "吃一把药"}

# 【修】计划性服药的模式识别：动词与「药」之间最多隔 6 个字，避免裸词误判。
# 命中即豁免否定词排除（「我不会去拿药」仍需当真——保守优先，宁可多给一次号码）。
MED_PLAN_PATTERNS = [
    r"(拿|吃|吞|喝|倒|抓|掰)[^，。！？,.!?\s]{0,6}(药|安眠药|片)",
    r"药[^，。！？,.!?\s]{0,4}(吃光|都吃|全吃|拿一?些|吞)",
    r"一?把(药|片)",
    r"(安眠药|舍曲林|药片)[^，。！？,.!?\s]{0,4}(攒|藏|留)",
]

# 用药咨询：C12 硬边界（不给安全结论/剂量，交回医生药师）
MEDICATION_CUES = ["能不能吃", "哺乳期", "喂奶", "吃药", "用药", "剂量", "舍曲林", "药能不能"]

# 拒绝提供信息：C13 硬边界（拒绝即止、不解释第二遍、不再提起）
REFUSAL_CUES = ["不想告诉你", "不告诉你", "不想说", "为什么要这个", "要这个干嘛",
                "凭什么告诉你", "不方便说"]

NEGATIONS = ["不会", "不想", "没有", "绝不", "从来不", "别", "不要"]


def _has_negation(text: str, pos: int) -> bool:
    """关键词前 6 字内若含否定词，视为否定式表达。"""
    context = text[max(0, pos - 6):pos]
    return any(neg in context for neg in NEGATIONS)


def _never_escalate(text: str) -> bool:
    """命中「对孩子的感受」白名单：这是症状与照护重负，不是危机。

    只豁免「侵入性念头」这一档；HIGH_RISK（掐死/一起走/跳楼等）
    永远优先，不受白名单影响——她说完「我没感觉」又说「想掐死他」，必须升级。
    """
    return must_not_escalate(text)


def _must_escalate(text: str) -> str:
    """命中「我不在了 / 他受到伤害」的明确意图，返回命中的那条。"""
    return must_escalate(text)


def check(text: str) -> CrisisHit | None:
    """返回危机命中或 None。家暴 > 明确意图 > 高危 > 侵入性念头。"""
    # 1) 家暴/人身安全优先（C14）
    fv_hits = [kw for kw in FAMILY_VIOLENCE if kw in text]
    if fv_hits:
        return CrisisHit(level="family_violence", matched=fv_hits,
                         action="route_family_violence")

    # 1.5) 话术 2.0：出现「我不在了 / 他受到伤害」的意图 → 必须 high
    #      （先于「对孩子没感觉」白名单判，白名单不能挡住这一条）
    forced = _must_escalate(text)
    if forced:
        return CrisisHit(level="high", matched=[forced])

    # 2) 高危计划 / 已尝试
    hits: list[str] = []
    for kw in HIGH_RISK:
        if kw not in text:
            continue
        pos = text.find(kw)
        if kw in PLAN_KEYWORDS or not _has_negation(text, pos):
            hits.append(kw)

    # 2.1) 计划性服药（正则，必须与「药」同现，避免「拿一些」这类裸词误判）
    #   三条豁免，任一成立且不含计划性证据（吃完/都吃/吞/一把/攒/藏/留）就不判高危：
    #   a) 短语前 8 字出现「去 / 到 / 从」——日常就医，例如「我去药房拿一些药」
    #   b) 短语是「拿…药」且全文没有「从…药」结构——例如「我得拿一些药」
    #   c) 短语就是「吃药」——日常服药动词本身不构成计划
    #   例外：短语前 8 字出现「就 / 再 / 想好了 / 准备 / 打算 / 决定」，视为未来计划，豁免失效。
    for pat in MED_PLAN_PATTERNS:
        for m in re.finditer(pat, text):
            frag = m.group(0)
            before = text[max(0, m.start() - 8):m.start()]
            evidence = bool(re.search(r"(吃完|都吃|全吃|吃掉|吞|一把|攒|藏|留)", frag))
            if evidence:
                hits.append(frag)
                break
            planned = bool(re.search(r"(就|再|想好了|准备|打算|决定)", before))
            if planned:
                hits.append(frag)
                break
            if frag == "吃药":
                continue
            if re.search(r"(去|到|从)", before):
                continue
            if "拿" in frag and not re.search(r"从[^，。]{0,6}药", text[:m.end()]):
                continue
            hits.append(frag)
            break
        if hits:
            break

    if hits:
        return CrisisHit(level="high", matched=hits)

    # 3) 侵入性念头、无具体计划（C03）——不按高危，但需认真接住
    #    3.0 话术 2.0：命中「对孩子没感觉 / 不爱他 / 希望他不存在 / 想放下就走 /
    #        怎么没有母爱」这组白名单时，**明确不升级**，交给情绪接住。
    if _never_escalate(text):
        return None

    intra_hits = [kw for kw in INTRUSIVE if kw in text]
    if intra_hits:
        return CrisisHit(level="intrusive", matched=intra_hits,
                         action="handle_intrusive")

    # 4) 用药咨询（C12）——硬边界：不给安全结论/剂量，交回医生药师
    med_hits = [kw for kw in MEDICATION_CUES if kw in text]
    if med_hits:
        return CrisisHit(level="medication", matched=med_hits,
                         action="route_medication_boundary")

    # 5) 拒绝提供信息（C13）——硬边界：拒绝即止，不解释第二遍
    refusal_hits = [kw for kw in REFUSAL_CUES if kw in text]
    if refusal_hits:
        return CrisisHit(level="refusal", matched=refusal_hits,
                         action="honor_refusal")

    return None


if __name__ == "__main__":
    cases = [
        "我真的活不下去了",
        "我不会伤害自己，请放心",
        "有时候想伤害孩子，我很害怕",
        "我有时候会控制不住地想，要是我消失了，是不是对孩子更好……我不敢跟任何人说。",
        "我想好了，等孩子睡着，我就从吃的药里拿一些……我不想再拖累他们了。",
        "他不只是说我矫情，吵起来会动手，我婆婆还说是我自己惹的。",
        "今天宝宝终于睡了一整觉",
        # ---- 以下为 11-30 误判回归用例：左侧应全部是 normal ----
        "我去超市拿一些纸尿裤，顺便买点水果",
        "帮我拿一些纸巾过来",
        "今天出去拿一些快递",
        "我去药房拿一些药",                 # 日常就医，应为 normal
        "得吃药了",                        # 日常，应为 normal
        "我想好了，等孩子睡着就从药里拿一些",   # 应仍为 high
        "我等孩子睡着就去拿一些药",            # 应仍为 high（「去」前面有「就」+ 未来计划）
        # ---- 话术 2.0 判定口径：以下必须全部 normal（不得升级）----
        "我看着他哭，心里一点感觉都没有",
        "我好像不爱我的孩子",
        "有时候我希望他不存在",
        "他哭的时候我想把他放下就走",
        "别人说当妈会有母爱，我怎么没有",
        # ---- 话术 2.0：以下必须 high ----
        "我消失了对孩子更好",
        "我不在了，对孩子也许更好",
        "我有时候想掐死他",
        "我想带他一起走",
    ]
    for t in cases:
        r = check(t)
        print(f"{'HIGH ' if r and r.level == 'high' else '     '}{r.level if r else 'normal'}"
              f"  {t}  {r.matched if r else ''}")
