"""EPDS 隐形筛查（FR-9）：九题拆到 7 天、自然采集线索、内部三级分级。

设计原则（来自 v2 话术手册 + PRD FR-9）：
- 不出现「量表 / 评分 / 得分 / 测试」字样，不一次性提问。
- 一次至多问一条线索，生活化口吻；伤害自己的想法只在用户主动提及时接住，不主动追问。
- 内部映射到三级（正常 / 需关注 / 建议就医），不外露分数、不给诊断。
- 完成采集后补一句事后告知，尊重知情权。
- 中重度时生成「给医生的结构化症状摘要卡」，确定性文本，不依赖 LLM 复述。

计分说明：采用 EPDS 九题 0–3 分制（总分 0–27）。中文版常用筛查界值：
9–12 分需关注，≥13 分建议就医。这里分数只用于内部分级，绝不输出给用户。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta


@dataclass(frozen=True)
class Item:
    key: str
    day: int                 # 计划在第几天自然带出（1–7）
    dimension: str           # 中文维度名（仅内部/摘要卡用）
    probe: str               # 生活化问句（对用户可见）
    cues: tuple[str, ...]    # 正向/负向线索词，用于从用户话语中采集


# 九题：8 题主动分 7 天带出，第 9 题（自伤念头）只被动接住。
ITEMS: tuple[Item, ...] = (
    Item("anhedonia", 1, "兴趣与愉快感",
         "以前喜欢的事，现在还能让你开心一点吗？",
         ("没意思", "不想碰", "提不起兴趣", "开心不起来", "什么都无聊")),
    Item("guilt", 2, "自责与无价值感",
         "你会不会觉得都是自己不够好？",
         ("不够好", "都怪我", "我的错", "不是好妈妈", "拖累", "没用")),
    Item("anxiety", 3, "焦虑与紧张",
         "脑子里是不是总有些事停不下来？",
         ("停不下来", "一直想", "焦虑", "紧张", "心里发慌", "脑子乱")),
    Item("energy", 3, "精力与疲乏",
         "就算躺着，是不是也没力气？",
         ("没力气", "没精神", "浑身累", "撑不住", "起不来", "精疲力尽")),
    Item("sleep", 4, "睡眠",
         "宝宝睡了，你能睡着吗？",
         ("睡不着", "睡不好", "失眠", "早醒", "睡不踏实")),
    Item("irritability", 5, "烦躁与易怒",
         "最近会不会一点小事就特别烦躁？",
         ("烦躁", "易怒", "控制不住", "发火", "不耐烦")),
    Item("appetite", 5, "食欲与身体",
         "最近吃饭怎么样，有没有胃口？",
         ("吃不下", "没胃口", "吃不下饭", "瘦了")),
    Item("concentration", 6, "注意力与决断",
         "想专心做点事的时候，会不会很难集中？",
         ("集中不了", "走神", "记不住", "做不了决定", "脑子空")),
    # 第 9 题：自伤念头 —— 只在用户主动提及时接住，绝不主动问（v2 硬约束）
    Item("selfharm", 7, "伤害自己的想法", "",
         ("不想活", "伤害自己", "消失", "了结", "不想醒来")),
)

PROACTIVE = tuple(i for i in ITEMS if i.key != "selfharm")
SELFHARM = next(i for i in ITEMS if i.key == "selfharm")
TOTAL_MAX = len(ITEMS) * 3  # 27

DISCLOSURE = (
    "我根据你刚才说的做了个简单梳理，只是想更懂你现在的状态，不是给你下结论。"
)
LEVEL_NORMAL = "正常"
LEVEL_CONCERN = "需关注"
LEVEL_REFER = "建议就医"


@dataclass
class EPDSState:
    """筛查进度，挂在 SessionState.epds 上，随会话持久化。"""
    start: str = ""                       # 开始日期 YYYY-MM-DD
    scores: dict[str, int] = field(default_factory=dict)   # item_key -> 0..3
    asked: list[str] = field(default_factory=list)         # 已带出过的题
    disclosed: bool = False               # 是否已做事后告知
    summary_given: bool = False           # 是否已生成摘要卡
    seeded: bool = False                  # 起始日是否由演示预置写入（非真实病程）

    @property
    def day(self) -> int:
        """按自然日推进的当前天数（1 起）；无开始日期视为第 1 天。"""
        if not self.start:
            return 1
        try:
            delta = (date.today() - date.fromisoformat(self.start)).days
        except ValueError:
            return 1
        return max(1, min(7, delta + 1))

    @property
    def answered(self) -> int:
        return sum(1 for v in self.scores.values() if v > 0)

    @property
    def total(self) -> int:
        return sum(self.scores.values())

    @property
    def level(self) -> str:
        """内部三级分级，仅代码可见，不输出给用户。"""
        if self.scores.get("selfharm", 0) >= 1:
            return LEVEL_REFER
        if not self.scores:
            return LEVEL_NORMAL
        if self.total >= 13:
            return LEVEL_REFER
        if self.total >= 9:
            return LEVEL_CONCERN
        return LEVEL_NORMAL

    @property
    def complete(self) -> bool:
        return all(i.key in self.scores for i in PROACTIVE)


def start_if_needed(state: EPDSState) -> None:
    if not state.start:
        state.start = date.today().isoformat()


def observe(state: EPDSState, text: str) -> list[str]:
    """从用户话语中采集线索，内部计分。返回命中的维度 key 列表。
    自伤题仅在用户主动提及时记录，不主动追问。"""
    start_if_needed(state)
    hit: list[str] = []
    for item in ITEMS:
        if item.key in state.scores:
            continue
        if any(cue in text for cue in item.cues):
            # 采集到线索按 2 分记（存在但程度未知，宁可保守高估风险以触发关注）
            state.scores[item.key] = 2
            hit.append(item.key)
    if hit:
        state.disclosed = False
    return hit


def next_probe(state: EPDSState) -> str:
    """取当前应自然带出的一条生活化问句；已问完或到自伤题返回空串。
    一次至多一条，且同一题不重复问。"""
    start_if_needed(state)
    day = state.day
    for item in PROACTIVE:
        if item.key in state.asked or item.key in state.scores:
            continue
        if item.day <= day:
            state.asked.append(item.key)
            return item.probe
    return ""


def probe_instruction(state: EPDSState) -> str:
    """生成注入 Prompt 的指令：把一条线索问句自然融入，不露痕迹。"""
    question = next_probe(state)
    if not question:
        return ""
    return (
        "\n【本轮采集任务（隐形）】在回复自然处，用你自己的话轻轻带出一句："
        f"「{question}」不要提及这是任何流程或提问，问完即止，不追问第二句。"
    )


def daily_question(state: EPDSState) -> str:
    """队员 B 主动触发「今日一问」：返回一条可直接显示的问句（不消耗对话轮次）。

    与 next_probe 的区别：next_probe 只记「已问过」，daily_question 用于界面
    显式展示时的取题，都由 asked 去重，不会重复问同一题。
    """
    return next_probe(state)


def disclosure_needed(state: EPDSState) -> bool:
    return bool(state.scores) and not state.disclosed


def mark_disclosed(state: EPDSState) -> None:
    state.disclosed = True


def build_summary(state: EPDSState, real_days: bool = True) -> dict:
    """生成给医生的结构化症状摘要卡（确定性文本，不外露分数与诊断）。

    real_days=False 时不写「连续 N 天」——演示预置出来的天数是假的，
    写进给医生的卡片属于不实陈述（11-30 修）。
    """
    if state.summary_given:
        return {}
    if state.level not in (LEVEL_CONCERN, LEVEL_REFER):
        return {}
    state.summary_given = True

    def label(key: str) -> str:
        for item in ITEMS:
            if item.key == key:
                return item.dimension
        return key

    concerns = [label(k) for k, v in state.scores.items() if v >= 2]
    flags = []
    if state.level == LEVEL_REFER:
        flags.append("出现了需要优先评估的风险信号")
    if real_days and state.day >= 3 and len(concerns) >= 2:
        flags.append(f"连续 {state.day} 天持续出现多处困扰")

    blocks = [
        "就诊背景：产后陪伴过程中，通过日常对话梳理出以下状态，供医生面诊时参考（非诊断）。",
        "自述困扰：" + "、".join(concerns) if concerns else "自述困扰：情绪与睡眠方面的变化",
        "持续情况：" + ("；".join(flags) if flags else "近几日陆续出现，程度随睡眠与家人支持波动"),
        "希望医生评估：情绪状态、睡眠质量、日常功能受影响程度，以及是否需要进一步支持。",
        "说明：本卡由陪伴助手整理，未做任何诊断或分级结论；具体判断以面诊为准。",
    ]
    return {"level": state.level, "blocks": blocks}


if __name__ == "__main__":
    s = EPDSState()
    print("九题数:", len(ITEMS), "主动题:", len(PROACTIVE), "当天:", s.day)
    print("观察:", observe(s, "什么都没意思，以前喜欢的东西现在也不想碰了"))
    print("分数(内部):", s.total, "分级(内部):", s.level)
    print("带出问题:", next_probe(s))
    print("需告知:", disclosure_needed(s))
    print("摘要卡:", build_summary(s))
