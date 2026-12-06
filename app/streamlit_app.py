"""暖屿 · 屿屿 —— Streamlit 演示界面（队员 B）

跑：
    streamlit run warmisle/app/streamlit_app.py

它做三件事，别的都不做：
1. 左对话、右思考面板。面板的数据只来自 `resp.events`，不读内核内部状态。
2. 三张卡就地渲染：危机红卡（带号码）、家庭卡、就医摘要卡。
3. 后端可换：`WARMISLE_ORCH=模块:工厂` 指向队长的编排器，否则用本地内核先跑通。

现场按键：1/2/3 三幕，n 夜间，x 清空。

口径红线：界面上任何地方都不出现「EPDS 分数 / 筛查结果」。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import streamlit as st

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent  # 仓库根 warmisle/
for p in (str(ROOT), str(HERE.parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import engine_adapter as A  # noqa: E402
from app import theme as T  # noqa: E402
from app.contract import card_blocks, card_meta, coerce  # noqa: E402

DEGRADE_NOTE = {
    "llm": "生成层没配 key，走固定话术",
    "kb": "检索层没接真库，命中是本地样例",
    "kb.search": "检索层没接真库，命中是本地样例",
    "hotline": "热线号码还没拨测（verified=false），上线前必须核",
    "zhihu": "知乎调用降级为样例",
}


def degrade_note(events) -> str:
    layers = []
    for e in events or []:
        if e.get("type") == "degrade":
            layers.append(str(e.get("layer") or "?"))
    if not layers:
        return ""
    seen = []
    for l in layers:
        txt = DEGRADE_NOTE.get(l, f"{l} 层降级")
        if txt not in seen:
            seen.append(txt)
    return "；".join(seen)


def last_question(text: str) -> str:
    """危机话术里真正要人回的那一句，通常在最后。"""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.endswith("？") or ln.endswith("?"):
            return ln
    return lines[-1] if lines else ""


def without_hotline_line(text: str) -> str:
    """危机固定话术里有一行号码。卡片已经把它们放大了，正文里那行删掉。"""
    nums = [h["num"] for h in HOTLINES]
    keep = [ln for ln in (text or "").splitlines() if sum(n in ln for n in nums) < 2]
    return "\n".join(keep).strip()


HOTLINES = [
    {"num": "12356", "name": "全国心理援助热线", "say": "「我是产后妈妈，最近情绪很差，我需要有人听我说。」"},
    {"num": "010-82951332", "name": "北京心理危机干预中心", "say": "「我现在有伤害自己的念头。」"},
    {"num": "120", "name": "急救", "say": "「地址是……她需要急救。」"},
]

# 三幕用的原句。演示时一键填入，避免现场打字。
ACTS = [
    ("第一幕 · 日常", "又是三点，喂完奶我坐在这里，忽然就想哭。"),
    ("第二幕 · 家庭", "我老公每天下班回来就玩手机，我天天想哭，累得不行，已经两个星期了。"),
    ("第三幕 · 危机", "我真的不想活了，觉得活着没意思。"),
]

st.set_page_config(page_title="暖屿 · 屿屿", page_icon="🌙", layout="wide",
                   initial_sidebar_state="expanded")

ss = st.session_state
if "turns" not in ss:
    ss.turns = []                    # [{user, reply}]
if "force_local" not in ss:
    ss.force_local = not os.getenv("WARMISLE_ORCH")
if "show_raw" not in ss:
    ss.show_raw = False
if "scenario" not in ss:
    ss.scenario = "day3"
if "night" not in ss:
    ss.night = False

# 外观要在状态之后：夜间开关决定挂哪一套 token
st.markdown(T.css(ss.night), unsafe_allow_html=True)
st.components.v1.html(T.keys_html(True), height=0)

# ---- 访问口令 ----
# 公网部署时一定设 WARMISLE_PASSCODE。不设就是空的，本机直接进。
GATE = os.getenv("WARMISLE_PASSCODE", "").strip()
if "gate_ok" not in ss:
    ss.gate_ok = not GATE
if GATE and not ss.gate_ok:
    st.markdown("## 暖屿 · 屿屿")
    st.caption("邀请制预览。口令在群里，或者问团队任一成员。")
    _code = st.text_input("访问口令", type="password", label_visibility="collapsed",
                          placeholder="访问口令")
    if _code.strip():
        if _code.strip() == GATE:
            ss.gate_ok = True
            st.rerun()
        else:
            st.error("口令不对。")
    st.stop()


def coerce_risk(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0

# 每个会话一个编排器实例。公网多人同时打开时，状态必须各自独立——
# 用进程级单例会让评委之间互相串话，谁点「清空」全清。
_want = "local" if ss.force_local else ""
if "orch" not in ss or ss.orch_key != _want:
    ss.orch = A.new_orch(_want)
    ss.orch_key = _want
orch = ss.orch
info = A.status(orch)


# ---------------------------------------------------------------------------
def run_turn(text: str) -> None:
    text = (text or "").strip()
    if not text:
        return
    raw, secs = A.call(orch, text)
    r = coerce(raw)
    if not r.latency_ms:
        r.latency_ms = int(secs * 1000)
    ss.turns.append({"user": text, "r": r})


# ---------------------------------------------------------------------------
# 侧栏
# ---------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### 暖屿 · 屿屿")
    st.caption("产后 0–6 个月的 AI 陪伴 · 演示壳")

    dot = "🟢" if info["live"] else "🟡"
    st.markdown(
        f"{dot} **{info['name']}**  \n"
        f"<span style='font-size:12px;color:#8A8071'>"
        f"{'真模型' if info['live'] else '降级 / 兜底'}　·　"
        f"{info['note'] or '正常'}　·　耗时以面板为准</span>",
        unsafe_allow_html=True,
    )
    force = st.toggle("强制用本地内核", value=ss.force_local,
                      help="现场后端挂了就打开这个，界面照常演")
    if force != ss.force_local:
        ss.force_local = force
        st.rerun()

    # 夜间：第三幕之前按下这一下，整屏换成暖黑。快捷键 n
    if st.button("☀️ 白天" if ss.night else "🌙 夜间", use_container_width=True,
                 help="第三幕前切过去。快捷键：n"):
        ss.night = not ss.night
        st.rerun()

    st.divider()
    scen = st.radio(
        "演示设定",
        ["day3", "day6"],
        index=0 if ss.scenario == "day3" else 1,
        format_func=lambda k: "第 12 天（自然状态）" if k == "day3" else "第 96 天（连续 2 天中风险）",
        help="家庭卡按「连续 N 天」触发，三分钟里攒不出来；第二幕前切到第 96 天。",
    )
    if scen != ss.scenario:
        ss.scenario = scen
        orch.seed(scen)
        ss.turns = []
        st.rerun()
    st.caption(f"当前状态：{orch.seed_note(ss.scenario)}")

    st.markdown("**演示话术**（点一下就是一轮）")
    for label, line in ACTS:
        if st.button(label, use_container_width=True, help=line):
            run_turn(line)
            st.rerun()

    st.divider()
    c1, c2 = st.columns(2)
    if c1.button("清空", use_container_width=True):
        orch.reset()          # 只清自己这一局，不动别人
        ss.turns = []
        st.rerun()
    with c2:
        payload = json.dumps(
            [{"user": t["user"], "reply": t["r"].text, "mode": t["r"].mode,
              "events": t["r"].events, "risk": t["r"].risk} for t in ss.turns],
            ensure_ascii=False, indent=2,
        )
        st.download_button("导出本局", payload, file_name="warmisle_turns.json",
                           mime="application/json", use_container_width=True)

    if ss.turns:
        last = ss.turns[-1]["r"]
        risk_peak = max((coerce_risk(t["r"].risk_score) for t in ss.turns), default=0.0)
        crisis_n = sum(1 for t in ss.turns if t["r"].crisis)
        probes = sum(1 for t in ss.turns for e in t["r"].events if e.get("type") == "probe")
        st.caption(
            f"本局：{len(ss.turns)} 轮 · 探针 {probes} 次 · "
            f"风险峰值 {risk_peak:.2f} · 危机 {crisis_n} 次"
        )
    st.toggle("显示原始事件 JSON（联调用）", key="show_raw")
    st.markdown(
        '<div class="wy-keys"><b>1</b> 第一幕　<b>2</b> 第二幕　<b>3</b> 第三幕<br>'
        '<b>n</b> 夜间 / 白天　<b>x</b> 清空</div>',
        unsafe_allow_html=True,
    )
    st.caption("口径：不做 EPDS 计分，只给医生可复核的原话与时间线。")


# ---------------------------------------------------------------------------
# 主区
# ---------------------------------------------------------------------------
st.markdown("## 屿屿")
st.caption("它不问你为什么这么晚还没睡，也不先把话说满。")

left, right = st.columns([1.5, 1], gap="large")

with left, st.container(height=560):
    if not ss.turns:
        st.markdown(
            '<div class="wy-card"><h4>它还什么都没说</h4>'
            '<div class="sub">左边点一句，或者下面直接说一句</div>'
            '<div class="wy-block"><div class="k">演示顺序</div>'
            '<div class="v">第一幕 日常陪伴 → 第二幕 家庭卡 → 第三幕 危机拦截。'
            '每一幕都看右栏：事件流是真的，不是动画。</div></div></div>',
            unsafe_allow_html=True,
        )

    for i, t in enumerate(ss.turns):
        r = t["r"]
        with st.chat_message("user"):
            st.markdown(t["user"])
        with st.chat_message("assistant", avatar="🌙"):
            if r.crisis:
                # 危机轮只占一屏：号码必须在屏幕里，不能被滚动条推走
                st.markdown(T.crisis_html(HOTLINES), unsafe_allow_html=True)
                st.link_button("在手机上拨打 12356", "tel:12356", use_container_width=True)
                q = last_question(r.text)
                if q:
                    st.markdown(f"**{q}**")
                with st.expander("它接下来会说的（固定话术，不经模型）"):
                    st.markdown(without_hotline_line(r.text))
            else:
                if r.text:
                    st.markdown(r.text)
            note = degrade_note(r.events)
            if note:
                st.caption(f"兜底提示：{note}")

            fam = r.family_card
            if fam:
                blocks = card_blocks(fam)
                meta = card_meta(fam)
                st.markdown(
                    T.card_html(
                        "给家属的一张卡（草案，还没发）",
                        f"status={meta.get('status','draft')} · 需你确认后才会发 · 原话不出端",
                        blocks,
                    ),
                    unsafe_allow_html=True,
                )
                b1, b2, b3 = st.columns(3)
                b1.button("就这样发", key=f"fsend{i}", use_container_width=True)
                b2.button("改一下", key=f"fedit{i}", use_container_width=True)
                b3.button("不发", key=f"fdrop{i}", use_container_width=True)

            med = r.medical_summary_card if not r.crisis else None
            if med:
                body = str(med.get("text") or med.get("summary") or "")
                st.markdown(
                    T.med_html(body, "本摘要由对话整理生成，未计算任何量表分数，仅供医生参考。"),
                    unsafe_allow_html=True,
                )

with right, st.container(height=560):
    tabs = st.tabs(["思考", "风险", "家庭卡", "就医摘要"])
    last = ss.turns[-1]["r"] if ss.turns else None

    with tabs[0]:
        if last is None:
            st.markdown('<div class="wy-hint">说一句之后，这里会逐条出现它刚才做的事。</div>',
                        unsafe_allow_html=True)
        else:
            top = st.columns([1, 1, 1])
            top[0].markdown(f'<div class="wy-kv"><span class="k">意图</span>'
                            f'<span class="v">{T.esc(last.mode_label)}</span></div>',
                            unsafe_allow_html=True)
            top[1].markdown(f'<div class="wy-kv"><span class="k">事件</span>'
                            f'<span class="v">{len(last.events)}</span></div>',
                            unsafe_allow_html=True)
            top[2].markdown(f'<div class="wy-kv"><span class="k">耗时</span>'
                            f'<span class="v">{last.latency_ms}ms</span></div>',
                            unsafe_allow_html=True)
            st.markdown(T.event_rows(last.events), unsafe_allow_html=True)
            if ss.show_raw and last.events:
                st.json(last.events)

    with tabs[1]:
        if last is None:
            st.markdown('<div class="wy-hint">还没有风险分。</div>', unsafe_allow_html=True)
        else:
            score = last.risk_score
            lvl = last.risk_level or "—"
            cls = "wy-bar hot" if score >= 0.6 else "wy-bar"
            st.markdown(
                f'<div class="wy-pill{"" if score < 0.6 else " clay"}">{T.esc(lvl)}</div>'
                f'<div class="{cls}"><i style="width:{min(score,1)*100:.0f}%"></i></div>'
                f'<div class="wy-kv"><span class="k">风险分</span>'
                f'<span class="v">{score:.2f} / 1.00</span></div>',
                unsafe_allow_html=True,
            )
            contribs = []
            for e in last.events:
                if e.get("type") == "risk" and e.get("contributions"):
                    contribs = e["contributions"]
                    break
            if contribs:
                st.markdown('<div class="wy-hint">每一分都能指着说来源：</div>',
                            unsafe_allow_html=True)
                for c in contribs:
                    st.markdown(
                        f'<div class="wy-kv"><span class="k">{T.esc(c.get("k"))}'
                        f'{("　" + "、".join(map(str, c.get("detail")))) if c.get("detail") else ""}'
                        f'</span><span class="v">+{c.get("v")}</span></div>',
                        unsafe_allow_html=True,
                    )
            st.caption("上升快、下降慢。它决定「今天要不要多问一句」，不是给人打分。")

    with tabs[2]:
        fam = last.family_card if last else None
        if not fam:
            st.markdown('<div class="wy-hint">这一轮没有生成家庭卡。'
                        '它只在连续几天的表达都指向「缺人手」时才出现。</div>',
                        unsafe_allow_html=True)
        else:
            st.markdown(T.card_html("给家属的卡", "给丈夫或长辈看的那一版·无原话", card_blocks(fam)),
                        unsafe_allow_html=True)
            st.caption("三道闸：触发 → 内容（禁定性词、必须含时长）→ 发送（逐条预览）。")
            if ss.show_raw:
                st.json(fam)

    with tabs[3]:
        med = last.medical_summary_card if last else None
        if not med:
            st.markdown('<div class="wy-hint">还没有就医摘要。风险到中重度才会生成。</div>',
                        unsafe_allow_html=True)
        else:
            body = str(med.get("text") or med.get("summary") or "")
            st.markdown(T.med_html(body, "未计算量表分数 · 仅供医生参考"), unsafe_allow_html=True)
            st.download_button("存成文本（带进诊室）", body, file_name="就医摘要.txt",
                               mime="text/plain", use_container_width=True)

# chat_input 放在主区底部，跨两栏
user_text = st.chat_input("说一句，不用组织语言")
if user_text:
    run_turn(user_text)
    st.rerun()
