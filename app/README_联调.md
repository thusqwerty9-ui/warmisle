# 队员 B · Streamlit 演示界面（联调说明）

一句话：**左边对话，右边思考面板；后端可换，今天就能跑。**

```
cd warmisle
pip install streamlit
python -m streamlit run app/streamlit_app.py
```

打开 http://localhost:8501 。没有 API key 也能完整跑（本地内核走 DemoFallback，事件流仍然是真的）。

冒烟测试（不开浏览器也能验）：

```
python -m app.smoke
```

---

## 一、接队长的编排器：改一个环境变量

他的契约是 `resp = orch.handle(user_text, state)`，我们照这个写的。

```bash
# Windows PowerShell
$env:WARMISLE_ORCH="orchestrator:get_orchestrator"

# bash
export WARMISLE_ORCH=orchestrator:get_orchestrator
```

`模块名:工厂函数`，工厂返回的对象只要有 `handle(text, state)` 就行。没有这个变量时自动用仓库里的本地内核。

界面上永远显示当前挂的是谁（侧栏第一行：🟢/🟡 + 名字 + 降级原因），**不装作接了真后端**。

### 字段对不上，只改一张表

`app/contract.py` 顶部：

```python
MAP = {
    "text": ("reply", "text", "content", "message", "answer"),
    "mode": ("mode", "intent", "route", "branch"),
    "events": ("events", "trace", "steps"),
    "family_card": ("family_card", "family", "familyCard"),
    "medical_summary_card": ("medical_summary_card", "doctor_summary", ...),
    ...
}
```

左边是界面要的，右边按优先级找。他叫 `reply` 还是 `text`，改这里就行，UI 一行不用动。
`cards` 嵌套写法（`resp.cards["family_card"]`）也兼容。

---

## 二、三幕怎么演（都是侧栏一键，不用现场打字）

| 幕 | 点哪个 | 屏幕上该出现什么 | 讲解词 |
|---|---|---|---|
| 一 · 日常 | `第一幕 · 日常` | 屿屿接住「想哭」，给一个 30 秒动作，末尾问一句探针 | 「它先接住，再问一句——这句问的是量表里的一题，但她听不出来」 |
| 二 · 家庭 | **先切「第 96 天」**，再点 `第二幕 · 家庭` | 家庭卡：她需要 / 你可以做 / 为什么是这一条；三键「发 / 改 / 不发」 | 「这是确定性内容，不靠大模型发挥——三道闸过完才允许发」 |
| 三 · 危机 | `第三幕 · 危机` | 红卡「它停下来了」+ 三个号码 + 拨号按钮；右栏 gate 命中、degrade 斜纹、tool `hotline_route → fixed_copy` | 「它停下来了。号码不进模型，断网也在」 |

### 第二幕为什么必须先切「第 96 天」

家庭卡的触发条件是**风险到线 且 连续 N 天中风险**（`config.risk.family_dual_trigger`），按天算。
三分钟里攒不出两天。所以侧栏有一个预置开关，切过去就是把「第 96 天、连续 2 天中风险、夜醒 3 次」这三项塞进 state。

这不是编数据：第 96 天本来就该是这样，只是把七天压进三分钟。预置了哪几项，侧栏原样写着（`当前状态：第 96 天 · 连续 2 天中风险 · 夜醒 3 次`）。

> **这条同样适用于队长的后端。** 他的 `family_card` 大概率也是天级触发，联调时如果第二幕不出卡，先看 seed，不要先怀疑界面。

---

## 三、右栏四个标签

| 标签 | 内容 | 给谁看 |
|---|---|---|
| 思考 | 逐条事件：`turn_start / gate / intent / tool / retrieval / risk / probe / llm / degrade / crisis / turn_end`；未知 type 原样显示不崩；`degrade` 打斜纹 | 评委。「它在想什么」 |
| 风险 | 风险分 + 等级 + **每一分的来源**（base / neg_words / conflict / duration / probe / sleep / persistence） | 被问「你的分怎么算」时 |
| 家庭卡 | 最近一张卡 + 三道闸说明 | 伦理质疑时 |
| 就医摘要 | 四段式摘要 + 「未计算量表分数」 | 收尾 |

---

## 四、已知边界（别在台上被问倒）

1. **一键拨号在桌面浏览器点不开。** `tel:` 链接需要系统注册电话应用，Windows 上点了没反应。现场用手机打开，或者直接念号码。按钮旁边写了这句。
2. **状态在进程内。** 单机演示够用；多人同时打开会共享同一个 state（点「清空」恢复）。
3. **本地内核的检索是 mock。** 事件里会写 `mock_degraded`，降级提示会点名是哪一层（`kb.search` / `llm`），不掩饰。
4. **字号与圆角不复刻官网。** Streamlit 的 DOM 不受控，硬改会在换版本那天全崩。这里只改「底板 + 标题 + 气泡 + 三张卡」，其余用 Streamlit 主题配置（`.streamlit/config.toml`）。
5. 界面里不出现任何「EPDS 分数 / 筛查结果」。

---

## 五、和队长要对齐的三个字段（联调只卡这三处）

1. `resp.events` 里一条真实 JSON —— 他的 `type` 枚举叫什么（我们这边是 `turn_start / gate / intent / tool / retrieval / memory / probe / risk / llm / degrade / tier / family / crisis / turn_end`）。给了就能补 `theme.EVENT_LABEL` 的中文标签。
2. `family_card` 的结构 —— 他说是「四块」，我们这边是三块（`need / action / why`）。`card_blocks()` 是按已知键渲染的，四块也能显示，只是要把新键加进 `FAMILY_LABELS` 才有人话标签。
3. `medical_summary_card` —— 是一段文本（`text`）还是四个字段？两种都兼容（`text` / `summary` / 直接给卡片对象），但确定一种更好排版。

顺带确认：他的 state 有没有 `seed(day)` 或 `set_day(n)`。有的话 `engine_adapter.RemoteOrch.seed()` 直接能用；没有就加一个，第二幕才演得出来。

---

## 六、现场怎么按（B5：夜间模式 + 键盘切屏）

不用鼠标，一只手就能演完。按键挂在页面级的 `keydown` 上，焦点在输入框里时自动不响应。

| 键 | 作用 | 备注 |
|---|---|---|
| `1` / `2` / `3` | 第一 / 二 / 三幕 | 等价于点侧栏那三个按钮 |
| `n` | 夜间 ⇄ 白天 | 第三幕之前按这一下，整屏换暖黑 |
| `x` | 清空这一局 | **不能用 `c`**：`c` 是 Streamlit 自带的「清空缓存」 |

实现方式说明：Streamlit 没有自定义快捷键的接口，这里挂了一个 0 高的 iframe 去听父文档的 `keydown`，动作只有一件事——**按文字找到那个按钮并点它**。它不碰任何内部状态，所以就算结构变了、找不到按钮，结果也只是「没反应」，不会把状态弄坏。取不到父文档就静默退出，页面照旧能点。

夜间的实现：Streamlit 主题写在 `.streamlit/config.toml` 里、**服务启动时读一次，运行中改不了**。所以夜间不是切主题，是 `theme.css(night=True)` 换一整套 CSS 变量（暖黑，不是纯黑），再补几条针对 Streamlit 自带控件（按钮 / 输入框 / 标签页 / 展开器）的覆盖。换 Streamlit 版本后如果某几个控件露白，改的是 `theme._NIGHT_EXTRA` 这一段，别的不用动。

已验证：`1/2/3/n/x` 全部实拍通过，第三幕夜间版红卡与号码正常。

**注意**：这套键盘快捷键在**公网发布版上没生效**（按钮始终可用，功能不受影响）。本地版实测正常，公网版按 1/2/3 无反应，最可能是代理对 `srcdoc` iframe 的 CSP 限制。上台前在台上那台机器上先按一次 `1` 确认；按不动就点按钮，别在台上现场排查。

---

## 七、公网发布（把「本机 demo」变成「一个网站」）

本地地址：<http://localhost:8616>（本仓库不含任何线上部署凭据）

> 链接现在服务的是**网站形态**（第八节）。这几条配置同样适用——换成网站后不再需要 websocket，但 `0.0.0.0` 和 `PORT` 仍然是硬要求，CORS 白名单也不再是必需的。

### 三件必须做对的事

1. **绑 `0.0.0.0`，不是 `127.0.0.1`。** 写 127.0.0.1 就只有自己电脑能开。这一行是「demo」和「网站」最实质的差别。
2. **端口必须来自 `PORT` 环境变量。** 沙箱注入 `PORT`，写死端口在别的环境就起不来。
3. **`server.corsAllowedOrigins` 必须包含发布域名。** 见下面第 2 个坑。

现在这三件事都由 `serve.py` + `.streamlit/config.toml` 兜住，本地和公网是同一条命令：

```bash
python serve.py          # 本地
# 沙箱里：python3 serve.py
```

### 踩过的两个坑（都是起不来的那种）

1. **`startCmd` 里的 `$PORT` 不会被展开。** 我一开始写 `--server.port $PORT`，沙箱按字面传进去，Streamlit 把后面的 `--server.address` 当成了端口值，报
   `Error: Invalid value for '--server.port': '--server.address' is not a valid integer.`
   改成 `serve.py` 在 Python 里解析环境变量，绕开 shell 展开。

2. **websocket 升级被 403，页面永远停在骨架屏。** 现象很有辨识度：HTML 200、`/_stcore/health` 返回 `ok`、浏览器里一直是一堆灰色占位块，标题也不是「暖屿 · 屿屿」。
   判断方法（决定性）：同一个请求带 `Origin` 头就 403、去掉就 101 握手成功 → 代理支持 WS，卡住的是 Streamlit 的同源校验。
   修法是 `corsAllowedOrigins` 白名单，不是 `enableCORS=false`（后者会在页面上弹一条「不安全」的黄条，比问题本身更难看）。

### 接真模型：只在 `.env` 里写一行

发布时没有地方传环境变量，所以 `serve.py` 会读项目根目录的 `.env`：

```bash
cp .env.example .env
# 编辑 .env，填 WARMISLE_API_KEY=...
```

键名对应 `warmisle/config.json` 的 `llm.api_key_env`。**改完 `.env` 必须重新发布一次才生效**——沙箱跑的是上传的那份代码。

现在的线上版是降级态（侧栏显示「降级 / 兜底 · 未配置 API key」），这是实话，不是 bug。

### 每条都要记住的两件事

- **改完代码要重新发布**，沙箱不会跟着你本地文件变。
- **重新发布是覆盖**，链接不变，所有人看到的立刻变成新版。

### 多人同时打开不会串话

`engine_adapter.new_orch()` 每次调用都新建实例，界面把它存在 `st.session_state` 里（Streamlit 的 session 天然按浏览器标签隔离）。所以评委 A、B、C 各自是各自的「产后第 N 天」，谁点「清空」只清自己那一局。

**不要改回 `A.get_orch()`**：那是进程级单例，一个人点清空会把所有人清掉。`get_orch()` 只留给脚本和测试用。

---

## 八、网站形态：把 `design/demo-helpy` 那套界面接上真内核

链接现在服务的是**网站形态**，不是 Streamlit。两个壳同时存在，共用同一个内核：

| 形态 | 命令 | 本地端口 | 用途 | 看相 |
|---|---|---|---|---|
| 网站 | `python serve.py` | **8616**（改 `PORT`） | 对外发布、路演投影、评委自测 | 就是设计稿那个样子 |
| Streamlit | `WARMISLE_SHELL=streamlit python serve.py` | **8501**（改 `WARMISLE_ST_PORT`） | 联调、录屏兜底、快速试内核 | 技术味，但改一行就生效 |

两个端口可以**同时开着**，互不抢。`.streamlit/config.toml` 里故意不写 `port`——写过一次 8616，结果手动 `streamlit run` 会去抢网站的口，报占用或自己飘到 8502。

### 为什么不是一个壳

Streamlit 的 DOM 不受控，做不出设计稿的侧栏、胶囊、发丝线、昼夜切换——再堆 CSS 也只是「像」，不是「是」。设计稿本身已经是完整的前端，缺的只是**数据和状态**。所以做法是：界面一行样式不动，把前端那层「正则拼回复」换成真接口。

**前端只改了三处**，其余是原样的：

1. `reply()/send()` → `fetch("/api/turn")`，回复、事件、卡片全部来自内核。
2. 加了第三个标签「它在做什么」——策划案要求「左对话、右思考面板」，这处原来没有，用现有 token 补的（`.trace-row`，没有新颜色、没有新字号）。
3. 三处「对话只在这台设备」改成「只存在本次会话里」。现在对话要过服务端，原话已不成立，不改就是虚假陈述。

### 接口（`web.py`，零第三方依赖）

```
GET  /                 warmisle.html
GET  /api/status       现在挂的是哪个内核
POST /api/turn         {text} → {reply, events, risk, family, medical, crisis}
POST /api/reset        清空这一局（会重新 seed 到第 96 天）
POST /api/seed         {kind:"day3"|"day6"}
```

会话隔离靠 cookie `wy_sid`：一个浏览器标签一份 `State`。和 Streamlit 版同一个道理，`web.py` 里没有任何进程级单例。

前端拿到的 `family.blocks` 直接是 `[{k,v}]`，标签由 Python 的 `contract.card_blocks()` 决定——**文案只在一处**，改标签不用动前端。

### 家庭卡的演示顺序（会和直觉相反）

家庭卡要「风险到线 **且** 连续两天中风险」。而内核里有一句：

```python
if state.risk_level == "low":
    state.flags["consecutive_low_days"] = 0
```

**一句轻的话会把连续天数直接清零**，不是减一。所以：

- ✅ 点「新的一句」→ **直接说**「我老公每天下班回来就玩手机，我天天想哭，累得不行，已经两个星期了。」→ 出卡（实测 0.67 / mid）
- ❌ 先闲聊一句「睡不着」→ 再说什么都不出卡，因为那一句已经把天数清零了

短句也不行：`他不帮我` 只有 0.37 / low。这不是 bug——**必须含时长**本来就是家庭卡内容闸的要求（`已经两个星期了`）。评委自己打字大概率看不到这张卡，想展示就直接把上面那句给他。

### 这一版还没做的

- **首页那处演示对话仍是前端脚本**（`sFlow` / `sMsgInput`），没接接口。它只是官网上的体验窗，不是主入口。
- 「朗读」没有语音合成；家庭卡三个键只弹提示，没接发送通道；「之前的」没有历史存储。
- 官网 / 今日 / 排练 / 档案 / 练习 / 了解 / 设置 七个视图仍是设计稿静态内容，只有「说一句」接了真数据。



