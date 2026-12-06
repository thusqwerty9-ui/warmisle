"""外观：把设计稿的 token 搬进 Streamlit。

Streamlit 的默认皮很难看，但**不要试图把它改成官网那个样子**——它的 DOM 不受控，
硬堆 CSS 会在换版本那天全线崩。这里的做法是只改「容器 + 字 + 气泡 + 三张卡」，
剩下交给 Streamlit 自己。目标是：1600×900 投影上像个产品，不是像个 demo 脚本。

两种配置：
    css(False)  白天（暖米白）
    css(True)   夜里（暖黑）——演示第三幕前切过去，这一屏是整场最抓人的一帧

为什么夜间不用 Streamlit 自带主题：主题在 config.toml 里、服务启动时读一次，
运行中改不了。所以只能靠 CSS 变量整体换一套值，再补几条 Streamlit 自带控件的覆盖。
"""

from __future__ import annotations

import html
from typing import Any, Dict, List

# 与 design/demo-helpy 同一套 token，值要改就两边一起改
PAPER = "#FBF7EE"
SURFACE = "#FFFDF8"
INK = "#24231F"
INK_SOFT = "#5C5648"
INK_FAINT = "#8A8071"
ACCENT = "#35745F"
ACCENT_DEEP = "#2A5C4B"
WASH = "#E8F0EC"
CLAY = "#C2707A"
CLAY_WASH = "#F8EBEC"
LINE = "#E6DCC9"
WARN = "#B8873C"


PALETTE: Dict[str, Dict[str, str]] = {
    "day": {
        "paper": PAPER, "surface": SURFACE, "ink": INK, "ink_soft": INK_SOFT,
        "ink_faint": INK_FAINT, "accent": ACCENT, "accent_deep": ACCENT_DEEP,
        "wash": WASH, "clay": CLAY, "clay_wash": CLAY_WASH, "line": LINE, "warn": WARN,
        "dash": "#EFE7D6", "track": "#EDE5D6", "stripe1": "#F6EFE3", "stripe2": "#F1E7D6",
        "matte": "#F1E9DA", "hot_line": "#E2B6BB", "crisis_title": "#8E3F49",
    },
    # 夜里不是纯黑：留一点暖，像关灯后的房间，不是关机后的屏幕
    "night": {
        "paper": "#171613", "surface": "#201F1B", "ink": "#F0EAD9", "ink_soft": "#C6BCA8",
        "ink_faint": "#8C8272", "accent": "#7FC2A6", "accent_deep": "#A9DCC5",
        "wash": "#26332C", "clay": "#E39AA4", "clay_wash": "#35262A", "line": "#37332B",
        "warn": "#D6A75E",
        "dash": "#2E2B24", "track": "#322E26", "stripe1": "#24211C", "stripe2": "#2A2620",
        "matte": "#2B2721", "hot_line": "#4A3238", "crisis_title": "#F0A8B2",
    },
}


_CSS = """
<style>
:root {
  --paper:__paper__; --surface:__surface__; --ink:__ink__; --ink-soft:__ink_soft__;
  --ink-faint:__ink_faint__; --accent:__accent__; --wash:__wash__; --clay:__clay__;
  --clay-wash:__clay_wash__; --line:__line__; --warn:__warn__; --accent-deep:__accent_deep__;
  --dash:__dash__; --track:__track__; --stripe1:__stripe1__; --stripe2:__stripe2__;
  --matte:__matte__; --hot-line:__hot_line__; --crisis-title:__crisis_title__;
  --serif:"Noto Serif SC","Source Han Serif SC","Songti SC",Georgia,serif;
}

/* ---- 底板 ---- */
[data-testid="stAppViewContainer"] { background:var(--paper); }
[data-testid="stHeader"] { background:transparent; height:0; }
/* 把 Streamlit 自己的「它是框架」的痕迹去掉：「Deploy」按钮、右上角菜单、顶部彩条。
   这一条决定了别人打开链接时，看到的是一个网站还是一个人的开发机。
   三个 show/hide 状态里最容易忘的是 stToolbar——它上面就写着 Deploy。 */
[data-testid="stToolbar"], [data-testid="stDecoration"], #MainMenu,
[data-testid="stAppDeployButton"], [data-testid="stMainMenu"] { display:none !important; }
footer { display:none !important; }
/* 侧栏收起按钮靠 Material 图标字体，离线环境会显示成 "keyboard_double_arrow" 一串字。
   演示时侧栏本来就不该收起来，直接隐藏。 */
[data-testid="stSidebarCollapseButton"],
[data-testid="stSidebarCollapsedControl"],
[data-testid="stExpandSidebarButton"] { display:none !important; }
[data-testid="stSidebar"] {
  background:var(--surface); border-right:.5px solid var(--line);
}
[data-testid="stSidebar"] * { font-family:"PingFang SC","Microsoft YaHei",system-ui,sans-serif; }
.block-container { padding-top:1.4rem; padding-bottom:1rem; max-width:1500px; }
html, body, [class*="st-"] { color:var(--ink); }
body, p, li, div { font-family:"PingFang SC","Microsoft YaHei",system-ui,sans-serif; }
h1,h2,h3 { font-family:var(--serif); font-weight:600; letter-spacing:.01em; }
h1 { font-size:26px !important; margin-bottom:.1rem !important; }
h2 { font-size:19px !important; }
h3 { font-size:15px !important; }
hr { border-color:var(--line); }

/* ---- 对话气泡 ---- */
[data-testid="stChatMessage"] {
  background:var(--surface); border:.5px solid var(--line); border-radius:14px;
  padding:14px 16px; margin-bottom:10px;
}
[data-testid="stChatMessage"]:has([data-testid="chatAvatarIcon-user"]) {
  background:var(--wash); border-color:transparent;
}
[data-testid="stChatMessage"] p { font-size:15px; line-height:1.85; }
[data-testid="stChatInput"] textarea { font-size:15px; }
[data-testid="stBottomBlockContainer"] { background:var(--paper); }

/* ---- 三张卡：危机 / 热线 / 事件 ---- */
.wy-crisis {
  border:1.5px solid var(--clay); border-left:6px solid var(--clay);
  background:var(--clay-wash); border-radius:12px; padding:18px 20px; margin:4px 0 14px;
}
.wy-crisis .t { font-family:var(--serif); font-size:19px; color:var(--crisis-title); margin-bottom:6px; }
.wy-crisis .d { font-size:14px; line-height:1.8; color:var(--ink-soft); }

.wy-hot { display:flex; gap:10px; flex-wrap:wrap; margin:10px 0 0; }
.wy-hot .n {
  flex:1 1 150px; min-width:150px; background:var(--surface); border:.5px solid var(--hot-line);
  border-radius:10px; padding:12px 14px;
}
.wy-hot .n b { display:block; font-family:ui-monospace,Consolas,monospace; font-size:22px; color:var(--clay); }
.wy-hot .n span { display:block; font-size:12px; color:var(--ink-faint); margin-top:2px; }
.wy-hot .n em { display:block; font-style:normal; font-size:12px; color:var(--ink-soft); margin-top:6px; line-height:1.6; }

.wy-card {
  background:var(--surface); border:.5px solid var(--line); border-radius:12px;
  padding:16px 18px; margin-bottom:12px;
}
.wy-card h4 { font-family:var(--serif); font-size:16px; margin:0 0 4px; }
.wy-card .sub { font-size:12px; color:var(--ink-faint); margin-bottom:12px; }
.wy-block { border-top:.5px solid var(--line); padding:10px 0 0; margin-top:10px; }
.wy-block:first-of-type { border-top:0; padding-top:0; margin-top:0; }
.wy-block .k { font-size:11.5px; letter-spacing:.08em; color:var(--accent); font-weight:700; }
.wy-block .v { font-size:14px; line-height:1.8; color:var(--ink); margin-top:3px; }

.wy-med { background:var(--surface); border:.5px solid var(--line); border-radius:12px; padding:16px 18px; }
.wy-med pre {
  font-family:"PingFang SC","Microsoft YaHei",sans-serif; white-space:pre-wrap;
  font-size:13.5px; line-height:1.9; color:var(--ink); margin:0; background:transparent;
  border:0; padding:0;
}
.wy-med .foot {
  margin-top:12px; padding-top:10px; border-top:.5px double var(--line);
  font-size:11.5px; color:var(--clay); letter-spacing:.02em;
}

/* ---- 思考面板 ---- */
.wy-ev {
  display:grid; grid-template-columns:16px 1fr; gap:8px; align-items:start;
  padding:7px 0; border-bottom:.5px dashed var(--dash); font-size:13px;
}
.wy-ev:last-child { border-bottom:0; }
.wy-ev .dot { width:7px; height:7px; border-radius:50%; margin-top:7px; background:var(--accent); }
.wy-ev .ty { font-family:ui-monospace,Consolas,monospace; font-size:11.5px; color:var(--accent-deep); }
.wy-ev .bd { color:var(--ink-soft); line-height:1.7; word-break:break-word; }
.wy-ev.degrade { background:repeating-linear-gradient(45deg,var(--stripe1),var(--stripe1) 6px,var(--stripe2) 6px,var(--stripe2) 12px);
  border-radius:6px; padding:7px 8px; }
.wy-ev.degrade .dot { background:var(--warn); }
.wy-ev.crisis .dot, .wy-ev.gate .dot { background:var(--clay); }

.wy-kv { display:flex; justify-content:space-between; gap:10px; font-size:13px; padding:4px 0; }
.wy-kv .k { color:var(--ink-faint); }
.wy-kv .v { font-family:ui-monospace,Consolas,monospace; }
.wy-bar { height:7px; border-radius:4px; background:var(--track); overflow:hidden; margin:6px 0 4px; }
.wy-bar i { display:block; height:100%; border-radius:4px; background:var(--accent); }
.wy-bar.hot i { background:var(--clay); }
.wy-pill {
  display:inline-block; font-size:11.5px; font-weight:700; padding:2px 9px; border-radius:999px;
  background:var(--wash); color:var(--accent-deep);
}
.wy-pill.clay { background:var(--clay-wash); color:var(--clay); }
.wy-pill.mute { background:var(--matte); color:var(--ink-faint); }

.wy-hint { font-size:12px; color:var(--ink-faint); line-height:1.7; }
.wy-keys { font-size:11.5px; color:var(--ink-faint); line-height:1.9; }
.wy-keys b { font-family:ui-monospace,Consolas,monospace; background:var(--matte);
  border-radius:4px; padding:0 5px; color:var(--ink-soft); font-weight:600; }
</style>
"""


# 夜间额外要覆盖 Streamlit 自带控件。它自己的颜色来自 config.toml，运行中改不了，
# 所以只能逐个点掉。只点「看得见的」那几个：按钮、输入框、标签页、展开器。
_NIGHT_EXTRA = """
/* ---- 夜间：Streamlit 自带控件补丁 ---- */
[data-testid="stSidebar"] { background:var(--surface) !important; }
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,
[data-testid="stSidebar"] label, [data-testid="stSidebar"] span { color:var(--ink); }
.stButton > button, [data-testid="stDownloadButton"] > button,
[data-testid="stLinkButton"] a, [data-testid="stBaseButton-secondary"] {
  background:var(--surface) !important; color:var(--ink) !important;
  border:.5px solid var(--line) !important; box-shadow:none !important;
}
.stButton > button:hover, [data-testid="stDownloadButton"] > button:hover {
  border-color:var(--accent) !important; color:var(--accent) !important;
}
[data-testid="stChatInput"], [data-testid="stChatInput"] > div,
[data-baseweb="textarea"], [data-baseweb="base-input"] {
  background:var(--surface) !important; border-color:var(--line) !important;
}
[data-testid="stChatInput"] textarea,
[data-baseweb="textarea"] textarea, [data-baseweb="input"] input {
  background:var(--surface) !important; color:var(--ink) !important;
  caret-color:var(--accent) !important;
}
[data-testid="stChatInput"] textarea::placeholder { color:var(--ink-faint) !important; }
[data-testid="stBottomBlockContainer"] { background:var(--paper) !important; }
[data-baseweb="tab-list"] { background:transparent !important; border-bottom:.5px solid var(--line) !important; }
[data-baseweb="tab"] { color:var(--ink-faint) !important; }
[data-baseweb="tab"][aria-selected="true"] { color:var(--accent) !important; }
[data-baseweb="tab-highlight"] { background:var(--accent) !important; }
[data-baseweb="tab-border"] { background:var(--line) !important; }
[data-testid="stExpander"] details, [data-testid="stExpander"] summary {
  background:var(--surface) !important; border-color:var(--line) !important; color:var(--ink-soft) !important;
}
[data-testid="stRadio"] label span, [data-testid="stToggle"] label span { color:var(--ink) !important; }
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p { color:var(--ink-faint) !important; }
[data-testid="stCode"], pre, code { background:var(--matte) !important; color:var(--ink) !important; }
[data-testid="stJson"] { background:var(--surface) !important; }
[data-testid="stVerticalBlockBorderWrapper"] { border-color:var(--line) !important; }
::-webkit-scrollbar { width:8px; height:8px; }
::-webkit-scrollbar-thumb { background:var(--line); border-radius:4px; }
::-webkit-scrollbar-track { background:transparent; }
"""


def css(night: bool = False) -> str:
    """整页 CSS。night=True 换成暖黑那套值，并补 Streamlit 控件覆盖。"""
    P = PALETTE["night" if night else "day"]
    out = _CSS
    for k, v in P.items():
        out = out.replace("__" + k + "__", v)
    if night:
        out = out.replace("</style>", _NIGHT_EXTRA + "</style>")
    return out


CSS = css(False)  # 兼容旧引用


def esc(s: Any) -> str:
    return html.escape(str(s), quote=False)


EVENT_LABEL = {
    "turn_start": "开始这一轮",
    "gate": "危机硬闸",
    "intent": "意图路由",
    "tool": "工具调用",
    "retrieval": "检索",
    "memory": "记忆更新",
    "probe": "风险探针",
    "probe_answer": "探针结算",
    "risk": "风险分",
    "llm": "生成",
    "degrade": "降级",
    "tier": "分级响应",
    "family": "家庭卡",
    "crisis": "危机拦截",
    "turn_end": "结束",
}


def _ev_body(e: Dict[str, Any]) -> str:
    t = e.get("type", "?")
    if t == "gate":
        return f"命中：{e.get('keyword') or '无'}" + (f"　豁免：{e.get('benign')}" if e.get("benign") else "")
    if t == "intent":
        return f"{e.get('intent')}（{e.get('by','')}）{e.get('reason','')}"
    if t == "risk":
        return f"{e.get('score')} / {e.get('level')}"
    if t == "probe":
        return f"{e.get('qid')} · {e.get('dim')}：{e.get('ask')}"
    if t == "tool":
        return f"{e.get('name')} → {e.get('mode','')} {('n=' + str(e.get('n'))) if e.get('n') is not None else ''}"
    if t == "retrieval":
        src = e.get("sources") or []
        return "、".join(str(s.get("title", s)) for s in src[:3]) or "（无来源）"
    if t == "llm":
        return f"mode={e.get('mode')} {e.get('note','')}"
    if t == "degrade":
        return f"{e.get('layer')}：{e.get('reason')}"
    if t == "memory":
        return str(e.get("changed") or e.get("facts") or "")
    if t == "turn_end":
        return f"耗时 {e.get('latency_ms')} ms"
    if t == "family":
        return f"{e.get('card_id')} · {e.get('status')} · 需确认"
    if t == "tier":
        return f"{e.get('level')} → {e.get('action')}"
    # 未知 type：照样显示，不崩
    rest = {k: v for k, v in e.items() if k not in ("type", "ts")}
    return str(rest)[:160] if rest else ""


def event_rows(events: List[Dict[str, Any]]) -> str:
    if not events:
        return '<div class="wy-hint">还没有事件。说一句试试。</div>'
    out = []
    for e in events:
        t = str(e.get("type", "?"))
        cls = "wy-ev"
        if t in ("degrade", "fallback"):
            cls += " degrade"
        if t in ("crisis", "gate", "risk"):
            cls += " crisis"
        label = EVENT_LABEL.get(t, t)
        out.append(
            f'<div class="{cls}"><span class="dot"></span><div>'
            f'<span class="ty">{esc(t)}</span>　<span class="bd">{esc(label)}</span><br>'
            f'<span class="bd">{esc(_ev_body(e))}</span></div></div>'
        )
    return "".join(out)


def crisis_html(hotlines: List[Dict[str, str]]) -> str:
    cards = "".join(
        f'<div class="n"><b>{esc(h["num"])}</b><span>{esc(h["name"])}</span>'
        f'<em>{esc(h.get("say", ""))}</em></div>'
        for h in hotlines
    )
    return (
        '<div class="wy-crisis">'
        '<div class="t">它停下来了</div>'
        '<div class="d">你刚才那句话，它不做分析、不给建议。先把号码给你——'
        "这一屏不依赖模型，断网也在。</div>"
        f'<div class="wy-hot">{cards}</div>'
        "</div>"
    )


def card_html(title: str, sub: str, blocks: List[tuple]) -> str:
    inner = "".join(
        f'<div class="wy-block"><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div></div>'
        for k, v in blocks
    )
    return (
        f'<div class="wy-card"><h4>{esc(title)}</h4><div class="sub">{esc(sub)}</div>{inner}</div>'
    )


def med_html(text: str, foot: str) -> str:
    return f'<div class="wy-med"><pre>{esc(text)}</pre><div class="foot">{esc(foot)}</div></div>'


def keys_html(enable: bool = True) -> str:
    """键盘切屏。Streamlit 没有自定义快捷键，只能挂一个 0 高的 iframe 去听父文档的 keydown。

    它能做成的唯一一件事是「找到那个按钮并点它」——不碰任何内部状态，
    所以点错了也不会把状态搞坏，最多是不动。取不到父文档就静默退出。
    """
    if not enable:
        return ""
    return """
<script>
(function () {
  try {
    var doc = window.parent.document;
    if (!doc || doc.__wyKeys) return;
    doc.__wyKeys = true;

    // 只认按钮上的字，不碰任何内部状态。找不到就是不做事，不会把状态弄坏。
    function hit(label) {
      var btns = Array.prototype.slice.call(doc.querySelectorAll('button'));
      for (var i = 0; i < btns.length; i++) {
        var t = (btns[i].innerText || '').replace(/\\s+/g, '');
        if (t && t.indexOf(label) >= 0) { btns[i].click(); return true; }
      }
      return false;
    }

    window.parent.addEventListener('keydown', function (ev) {
      var el = doc.activeElement;
      var tag = el && el.tagName ? el.tagName.toUpperCase() : '';
      if (tag === 'INPUT' || tag === 'TEXTAREA' || (el && el.isContentEditable)) return;
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      var k = ev.key;
      var act = null;
      // 注意：r / c 是 Streamlit 自带的快捷键（rerun / 清空缓存），不能占用。
      // 清空用 x。命中后连冒泡一起掐掉，免得官方快捷键跟着触发。
      if (k === '1') act = '第一幕';
      else if (k === '2') act = '第二幕';
      else if (k === '3') act = '第三幕';
      else if (k === 'n' || k === 'N') act = '夜间';
      else if (k === 'x' || k === 'X') act = '清空';
      if (!act) return;
      ev.preventDefault();
      ev.stopPropagation();
      if (!hit(act) && act === '夜间') hit('白天');
    }, true);
  } catch (e) { /* 跨域或结构变了：什么都不做，按钮照旧能点 */ }
})();
</script>
"""
