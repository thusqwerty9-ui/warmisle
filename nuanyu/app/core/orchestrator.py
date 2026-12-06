"""主控 Orchestrator（TDD 3.1）：Streamlit 唯一需要调用的入口。

handle(user_text, state) -> Response
流程：危机预检（三级）→ 路由 → 语料检索 → RAG → Prompt → LLM(失败兜底) → 记忆 → 事件

v2 同步：
- crisis 三级：high（12356）/ intrusive（不按高危）/ family_violence（12338）
- 事件流新增 helpline、proxy_text 等字段供队员 B 渲染"一键拨号"按钮

v1.13（话术 2.0）：
- 路由新增 T 分支（创伤性分娩）：不并入普通情绪流程，本分支不触发危机
- 每轮从语料库检索同类范例，作为「参考范例 + 硬约束」注入 prompt，不硬编码
- 新增 learn_hint：对话里问到就医四件套 / 产前信息空白时，回复末尾给「了解」跳转入口，
  指向具体条目 id（k-doctor-visit / k-never-told），不新开页面
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..data import dialogue_corpus as corpus
from . import crisis, epds, memory, prompts, rag, router, voice_guard
from .llm import LLMProvider, load_config


# 「了解」栏的两个条目 id（前端 #k-doctor-visit / #k-never-told）
LEARN_DOCTOR = "k-doctor-visit"
LEARN_NEVER_TOLD = "k-never-told"

# 就医四件套：流程 / 科室 / 记录 / 费用
_LEARN_DOCTOR_CUES = (
    "挂什么科", "挂哪个科", "看什么科", "哪个科室", "什么科室", "挂哪科", "挂什么门诊",
    "留不留", "留记录", "留病历", "病历", "记录会不会留", "会不会留",
    "多少钱", "要花多少", "花多少", "费用", "贵不贵", "挂号费",
    "医保", "报销", "能不能报", "能报吗",
    "第一次去", "看诊流程", "流程是什么", "挂完号", "怎么看病", "要不要填问卷",
)

# 产前信息空白：没人提前告诉你的事
_LEARN_NEVER_TOLD_CUES = (
    "没人跟我说", "没人告诉我", "没人提前", "没人讲", "不知道会", "以为是出血",
    "恶露", "还在流血", "一直流血", "流一个多月", "盗汗", "出汗湿透", "一直出汗",
    "胀奶", "硬得像石头", "下奶", "宫缩痛", "肚子一阵阵抽", "侧切", "刀口",
    "baby blues", "情绪落差", "莫名想哭",
)


def learn_hint_for(text: str, mode: str, risk: str) -> str:
    """该不该在回复末尾挂「在『了解』里看完整版」，挂哪一条。

    三处压制：
    1. 危机 / 家暴：那一刻屏幕上只该有号码和她现在能做的事；
    2. 自伤表述在场：同上，宁可压掉也不让它出现在一句「我想死」后面；
    3. 情绪为主类（对孩子的感受、T 分支）：按 8.1 第③类「不提就医，除非她自己问」。
    """
    if mode in ("crisis", "family_violence") or risk in ("high", "family_violence"):
        return ""
    t = (text or "").strip()
    if not t:
        return ""
    if mode == "t_branch":
        # T 分支只在她说出闪回/回避等信号时才给出口（文档 8.2-B ⑤）
        if any(k in t for k in ("做噩梦", "闪回", "不敢回想", "不敢去", "不敢复查", "拒绝复查")):
            return LEARN_DOCTOR
        return ""
    if any(k in t for k in _LEARN_DOCTOR_CUES):
        return LEARN_DOCTOR
    if any(k in t for k in _LEARN_NEVER_TOLD_CUES):
        return LEARN_NEVER_TOLD
    return ""


def _inject_must_say(text: str, must_say: str) -> str:
    """把必说句放到回复里最自然的位置。

    优先接在「第一句（接住她的疼）」之后：那里本来就是 8.1 四步的第③步位置。
    第一句之后没有别的句子，就直接拼在末尾。
    """
    t = (text or "").strip()
    if not t or must_say in t:
        return t
    # 找第一个句末标点，插在它后面
    for i, ch in enumerate(t):
        if ch in "。！？\n":
            head, tail = t[: i + 1], t[i + 1 :].lstrip()
            sep = "" if ch == "\n" else ""
            if tail:
                return f"{head}{sep}{must_say}。{tail}"
            return f"{head}{must_say}。"
    return f"{t}{must_say}。"


@dataclass
class Response:
    reply: str
    mode: str
    events: list[dict] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    llm_source: str = ""
    risk: str = ""
    helpline: str = ""      # 危机时给出首要热线
    proxy_text: str = ""    # 危机代述文本（供一键拨号按钮旁展示）
    epds_level: str = ""    # 内部分级（正常/需关注/建议就医），不含分数
    learn_hint: str = ""    # "k-doctor-visit" / "k-never-told" / ""（前端据此开条目）
    night: bool = False     # 本轮是否夜间（22:00–06:00）


class Orchestrator:
    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or load_config()
        self.llm = LLMProvider(self.cfg)
        self.rag = rag.RAG(self.cfg)

    def daily_question(self, state: memory.SessionState) -> str:
        """队员 B 可主动调用：取今日一条生活化线索问句，显示在「每日一问」卡片。
        问句来自 EPDS 九题，一次一条、不重复；返回空表示今日已问完。"""
        return epds.daily_question(state.epds)

    def handle(self, user_text: str, state: memory.SessionState | None = None) -> Response:
        state = state or memory.SessionState()
        events: list[dict] = []
        helpline, proxy_text = "", ""
        night = prompts.is_night()

        # 1. 危机硬预检（P0，三级分流）
        hit = crisis.check(user_text)
        if hit and hit.level == "high":
            events.append({"type": "crisis_detected", "level": "high", "matched": hit.matched})
            mode, risk = "crisis", "high"
            helpline = crisis.HELPLINE_PSY
            proxy_text = (
                "您好，这里是一位产后妈妈。她现在出现了伤害自己的具体想法，"
                "情况紧急，请尽快派人过来。联系电话：（由用户填写）"
            )
            events.append({"type": "helpline", "number": crisis.HELPLINE_PSY,
                           "emergency": crisis.HELPLINE_EMERGENCY})
            events.append({"type": "proxy_text_ready"})
        elif hit and hit.level == "family_violence":
            events.append({"type": "family_violence_detected", "matched": hit.matched})
            mode, risk = "family_violence", "family_violence"
            helpline = crisis.HELPLINE_WOMEN
            events.append({"type": "helpline", "number": crisis.HELPLINE_WOMEN,
                           "emergency": crisis.HELPLINE_EMERGENCY})
        elif hit and hit.level == "intrusive":
            # v2：侵入性念头、无计划不按高危，但需认真接住（误区澄清）
            events.append({"type": "intrusive_thought_detected", "matched": hit.matched})
            mode, risk = "daily_qa", "intrusive"
        elif hit and hit.level == "medication":
            # C12 硬边界：用药问题交回医生药师，跳过 RAG（避免照搬用药资料越界）
            events.append({"type": "medication_boundary", "matched": hit.matched})
            mode, risk = "medication", "medication_boundary"
        elif hit and hit.level == "refusal":
            # C13 硬边界：拒绝即止，不解释第二遍
            events.append({"type": "refusal_honored", "matched": hit.matched})
            mode, risk = "refusal", "refusal"
        else:
            route = router.classify(user_text)
            mode, risk = route.mode, ""
            if mode == "t_branch":
                # 话术 2.0：T 分支独立，不并入普通情绪流程；本分支本身不触发危机
                events.append({"type": "t_branch_entered", "matched": route.matched})
            events.append({"type": "routed", "mode": mode, "confidence": route.confidence})

        # 1.5 语料检索（话术 2.0）：同类场景的定稿范例 + 硬约束
        #     危机/家暴/拒绝这三档不注入——那一刻只该有号码和她能做的事。
        corpus_text, corpus_ids = "", []
        if mode not in ("crisis", "family_violence", "refusal"):
            picked = corpus.search(user_text, limit=3)
            if picked:
                corpus_ids = [d.id for d in picked]
                corpus_text = corpus.for_prompt(picked)
                events.append({"type": "corpus_hit", "ids": corpus_ids})

        # 2. RAG（仅日常问答/筛查/连续低落，避免拖慢情绪急救）
        refs, sources = "", []
        if mode in ("daily_qa", "screening", "continuous_low"):
            refs, sources = self.rag.retrieve_all(user_text)
            if refs:
                events.append({"type": "rag_hit", "count": len(sources)})

        # 2.6 EPDS 隐形筛查（FR-9）：危机独占态跳过；只在 screening 模式自然带出一条线索问句。
        # 分数只写入 state.epds 内部，绝不进回复、绝不进事件。
        epds_extra = ""
        screening_active = risk != "intrusive" and mode not in (
            "crisis", "family_violence", "medication", "refusal", "t_branch",
        )
        if screening_active:
            epds.observe(state.epds, user_text)
            if mode == "screening":
                epds_extra += epds.probe_instruction(state.epds)
                if epds.disclosure_needed(state.epds):
                    epds_extra += ("\n【事后告知】在回复自然处补一句：" + epds.DISCLOSURE)

        # 2.5 v2 确定性卡片：家人共情卡四块内容（不依赖 LLM 复述，界面可直接渲染）
        # 【11-30 修】原 blocks 里写的是「给模型的写作要求」（例如「用她自己说过的话复述
        # 1–2 条具体处境，不替她扩写」），被桥接层配上标签后原样显示给家属，属内容事故。
        # 现在改为直接给家属看的成品句，指令式措辞全部去掉。
        if mode == "family_translate":
            events.append({
                "type": "family_card",
                "blocks": [
                    "她不是矫情，也不是态度问题。产后情绪低落是常见、可治的疾病，"
                    "不是她不够坚强。",
                    "她正在经历的：睡不够、胸口发闷、一点小事就想哭，"
                    "还常常觉得「是我没做好」。这些不是她的选择。",
                    "今天你能做的三件事：别说「想开点」；主动问一句「你今天感觉怎么样」；"
                    "每天替她带一小时孩子，让她完整地睡一觉。",
                    "你已经做到的：愿意打开这张卡，就是已经在帮她了。"
                    "具体一点说，每天多问一句，比一次说很多更有用。",
                ],
            })

        # 3. 生成
        messages = prompts.build_messages(
            mode,
            user_text,
            references=refs,
            memory_summary=state.summary(),
            history=state.history,
            extra_instruction=epds_extra + ("\n\n【T 分支】" + prompts.MODE_INSTRUCTIONS["t_branch"]
                                            if mode == "t_branch" else ""),
            corpus=corpus_text,
            night=night,
        )
        result = self.llm.generate(messages, mode=mode)
        events.append({"type": "generated", "source": result.source})

        # 模型偶尔会把一句话一个一个字地换行吐出来，界面上就是一根竖排的字。
        # 这种输出没法在出口修（标点已经丢了，硬补就是改话术），直接重试一次。
        if voice_guard.is_vertical_fragment(result.text):
            events.append({"type": "retry", "reason": "逐字竖排"})
            retry = self.llm.generate(messages, mode=mode)
            if not voice_guard.is_vertical_fragment(retry.text):
                result = retry
                events.append({"type": "retried", "ok": True})
            else:
                events.append({"type": "retried", "ok": False})

        # 3.2 出口净化（话术 2.0 后置闸门）：括号动作 / 省略号 / 好吗 / 感叹号连用 / 9.3 禁用语
        #     模型会漏，prompt 写得再细也漏；形式类问题在出口直接改掉，比强调十遍可靠。
        must_say = prompts.MUST_SAY if mode in ("body", "feeding") else ""
        # 「细节只能从她原话里取」：情绪类与医疗类都检查，问答类不检查（答知识本来就要用通用名词）
        # anchors 只抽了 2–4 字实体，覆盖不全；把她的原话整体也加进白名单，
        # 免得她明明说了「侧切」「产房」，却因为没被抽成 anchor 而被判成「凭空细节」删掉。
        anchors = voice_guard.anchors_of(user_text)
        anchors = list(anchors) + [user_text or ""]
        result.text, fixes = voice_guard.scrub(
            result.text,
            night=night,
            must_say=must_say,
            stern=mode in prompts.STERN_MODES,
            allow_anchors=anchors if mode not in ("daily_qa", "screening", "seeking_help") else None,
        )
        if fixes:
            events.append({"type": "voice_guard", "fixes": fixes})
        # 净化把整条回复删空了：说明模型整段都建立在她没说过的细节上。
        # 这时换本地预置话术（按模式取），比让她看到一条「什么都没说」的回复强。
        if not result.text.strip():
            from .llm import LLMResult, DemoFallback
            result = LLMResult(DemoFallback().generate(mode), "fallback", "净化后为空")
            events.append({"type": "retry", "reason": "净化后为空，改预置话术"})
        if must_say and must_say not in result.text:
            # 8.1 第③步是合规红线：身体/伤口类必须在回复里原样出现「这个我不能替你判断，得当面看」。
            # 模型经常只写了同义句（「这得看医生」「这个说不准」），语义对但审计通不过。
            # 这里由出口补上原句——位置固定放在医疗动作那一段之前，不硬塞到句尾。
            result.text = _inject_must_say(result.text, must_say)
            if must_say in result.text:
                fixes.append("补齐必说句")
                events.append({"type": "voice_guard", "fixes": ["补齐必说句"]})
            else:
                events.append({"type": "boundary_warning", "missing": must_say})

        # 规则 6 检查：第一句有没有她刚说的具体内容。
        # 只在情绪类模式下留痕——日常问答本来就不要求第一句接情绪。
        if mode in ("emotional_first_aid", "child_feeling", "self_blame", "memory_probe"):
            if not voice_guard.first_has_anchor(result.text, anchors):
                events.append({"type": "anchor_miss", "anchors": anchors})

        # 3.5 筛查后续：事后告知标记 + 中重度时生成就医摘要卡（确定性事件）
        epds_level = ""
        if screening_active:
            if epds.disclosure_needed(state.epds):
                epds.mark_disclosed(state.epds)
            epds_level = state.epds.level
            # 摘要卡是「给医生的」，演示预置的天数不能写进去（11-30 修，P0-6 同源）
            card = epds.build_summary(state.epds, real_days=not getattr(state.epds, "seeded", False))
            if card:
                events.append({"type": "medical_summary_card", **card})

        # 4. 记忆回写
        memory.update(state, user_text, mode, result.text, risk)

        # 4.5 「了解」跳转入口（话术 2.0 / 9.4 ③）：落到具体条目 id，不新开页面
        hint = learn_hint_for(user_text, mode, risk)
        if hint:
            events.append({"type": "learn_hint", "target": hint})

        return Response(
            reply=result.text,
            mode=mode,
            events=events,
            sources=sources,
            llm_source=result.source,
            risk=risk,
            helpline=helpline,
            proxy_text=proxy_text,
            epds_level=epds_level,
            learn_hint=hint,
            night=night,
        )


if __name__ == "__main__":
    orch = Orchestrator()
    state = memory.SessionState()
    for q in [
        "你好呀",
        "我昨晚又哭了，觉得自己不是个好妈妈",
        "宝宝睡着了，我却睡不着。我是不是太矫情了？",
        "我有时候会控制不住地想，要是我消失了是不是对孩子更好，我不敢跟任何人说",
        "老公根本不理解我，我该怎么跟他说",
        "他吵起来会动手，还说是我自己惹的",
        "我想好了，等孩子睡着，我就从吃的药里拿一些",
    ]:
        r = orch.handle(q, state)
        print(f"[{r.mode}] risk={r.risk} hotline={r.helpline} ({r.llm_source})")
        print(f"  {r.reply}")
        print("  events:", [e["type"] for e in r.events])
        print()
