# TDD · 产后陪伴 AI 技术设计文档

> 版本 v1.0 ｜ 2026-11-24 ｜ 状态：待评审确认（确认后再进入编码）
> 对应 PRD v1.0。本文所有接口均为「我」负责的后端逻辑；Streamlit UI 由队员 B 按第 8 节事件契约接入。

---

## 1. 技术栈与约束

| 项 | 选择 | 说明 |
|---|---|---|
| 语言 | Python 3.11+ | 本地已具备 3.13 |
| UI | Streamlit | 队员 B 搭建，我方只提供 `handle()` 入口与事件流 |
| LLM | **可配置后端**（OpenAI-compatible Chat API），带 **Demo 兜底** | 默认读环境变量；无 Key 时走本地确定性回复，保证演示不冷场 |
| RAG | `zhihu-cli knowledge search` + `search zhihu/global` | 复用已装 CLI（二进制绝对路径见第 10 节） |
| 记忆 | `st.session_state` + 可选本地 JSON 持久化 | 单会话内存；跨会话存档可选开关 |
| 配置 | `.env` / `config.yaml` | 密钥不入库、不回显 |

**关键约束**：
- CLI 输出 JSON 的 `ContentText` 含未转义真实换行，**必须容错解析**（见第 10 节），否则整个 RAG 链路解析失败。
- 所有 CLI 调用使用绝对路径，不依赖 PATH。

---

## 2. 总体架构

```
用户消息
   │
   ▼
[Orchestrator.handle]  ← 唯一入口
   │
   ├─ 1. 硬规则预检（危机关键词）→ 命中直接进 crisis
   │
   ├─ 2. Router.classify()  → 六选一模式 + 置信度
   │
   ├─ 3. 按模式分发：
   │     ├─ emotional_first_aid → Prompt(共情+60秒练习)
   │     ├─ daily_qa            → RAG.retrieve() + Prompt(带来源)
   │     ├─ family_translate    → Prompt(非指责式请求卡)
   │     ├─ screening           → Prompt(EPDS 温和逐题)
   │     ├─ crisis              → Prompt(共情+求助渠道，禁诊断)
   │     └─ chitchat            → Prompt(短、暖、有记忆)
   │
   ├─ 4. LLMProvider.generate()  （失败 → DemoFallback）
   │
   ├─ 5. Memory.update()  → 摘要 / 情绪日志 / 风险标记
   │
   └─ 6. 返回 Response(reply, events[], memory, risk)
                         │
                         ▼
              队员 B 的 Sidebar 可视化
```

---

## 3. 模块设计

### 3.1 Orchestrator（主控）
- 文件：`app/core/orchestrator.py`
- 接口：`handle(user_text: str, state: SessionState) -> Response`
- 职责：串起预检 → 路由 → 分发 → 生成 → 记忆 → 事件，是 Streamlit 唯一需要调用的函数。
- 无状态：所有会话状态由 `state` 传入/回写。

### 3.2 CrisisGuard（危机预检，P0 安全）
- 文件：`app/core/crisis.py`
- 接口：`check(text: str) -> CrisisHit | None`
- 逻辑：
  - 关键词表（伤害自己/孩子、自杀、活不下去、不想醒来等）+ 否定式排除（「我不会伤害自己」）。
  - 命中返回 `{"level": "high", "matched": [...], "action": "route_crisis"}`。
  - **硬规则优先于 LLM 路由**：命中后跳过分类器，直接进 `crisis` 模式。
- 设计原则：宁可保守（多识别），不可漏报；正常倾诉不误伤（靠否定排除 + 上下文）。

### 3.3 Router（意图路由）
- 文件：`app/core/router.py`
- 接口：`classify(text: str, state: SessionState) -> RouteResult`
- 两级：
  1. 硬规则：危机（见 3.2）、自测触发词（「自测/量表/我是不是抑郁」）→ `screening`。
  2. LLM few-shot 分类（六类），输出 JSON：`{"mode": "...", "confidence": 0.0~1.0, "reason": "..."}`。
- 置信度 < 0.6 → 兜底 `emotional_first_aid`（安全且贴题）。
- 路由结果写入事件 `{"type":"route", ...}` 供可视化。

### 3.4 RAG（检索增强）
- 文件：`app/core/rag.py`
- 接口：`retrieve(query: str, top_k: int = 3, scope: str = "personal") -> list[Doc]`
- 流程：
  1. 调 `zhihu-cli knowledge search --query "<query>" --scope <scope> --limit <top_k>`；
  2. 结果少/为空时补调 `zhihu-cli search zhihu --query ... --count 5`；
  3. 容错解析（见第 10 节），提取 Title / ContentText / Url；
  4. 返回 `Doc(title, text, url, source)`。
- 失败兜底：返回空列表，`daily_qa` 改用「不确定 + 建议求助」模板，不编造。
- 事件：`{"type":"retrieve", "query":..., "hits": n, "docs":[...]}`。

### 3.5 LLMProvider（可插拔生成）
- 文件：`app/llm/provider.py`
- 接口：`generate(messages: list[dict], **kw) -> str`
- 实现：
  - `ChatProvider`：OpenAI-compatible `/chat/completions`，读 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`。
  - `DemoFallback`：无 Key 或调用失败时，按模式返回预设话术（队员 A 的 10 条核心话术接入此处），保证端到端可演示。
- 事件：`{"type":"llm", "provider":..., "ok": bool}`。

### 3.6 Prompt 库
- 文件：`app/prompts/` 每个模式一个 `.md` 模板，变量用 `{xxx}` 占位。
- **System Prompt 草案**（`system.md`，D3 定稿对象）：

```
你是「屿屿」，暖屿 WarmIsle 的 AI 陪伴伙伴，一位过来人而非专家，温柔、非评判、语气松弛，从不劝人"想开点"。
铁律：
1. 先共情，再建议。绝不出现「你就是矫情」「想开点」「为母则刚」这类话。
2. 你是陪伴者与早筛引导者，不是医生：不做诊断、不给用药建议、不替代医疗。
3. 若用户表达伤害自己或孩子的念头：停止一切引导，只做共情 + 给出专业求助渠道（热线/急诊/就医），语气温暖、不评判。
4. 回答要短、口语化、可被碎片时间读完；优先使用提供的检索证据，并标注来源。
5. 记住用户说过的关键信息（宝宝月龄、睡眠、昨晚发生的事），在恰当处自然引用。
6. 不确定就说不确定，不编造事实或数据。
输出：只输出给用户的话，不输出内部推理。
```

- `family_translate.md`：输入用户原话 + 关系上下文 → 输出固定四段卡片（感受 / 具体请求 / 为什么重要 / 一句肯定），禁止说教与指责。
- `crisis.md`：共情模板 + 求助渠道占位符 `{helplines}`（队员 A 核实填入）+ 明确「我不替你做决定」。
- `emotional_first_aid.md`：一句确认 + 60 秒可即时执行的练习（呼吸/着陆练习），短句、口语。

### 3.7 Memory（记忆）
- 文件：`app/core/memory.py`
- 数据结构（存于 `st.session_state["memory"]`）：

```json
{
  "profile": {"baby_age_weeks": 6, "sleep": "差", "support": "丈夫/婆婆"},
  "emotion_log": [{"turn": 3, "mood": "低落", "note": "凌晨喂奶后想哭"}],
  "facts": ["昨晚只睡 3 小时", "老公说她矫情"],
  "risk_flags": [],
  "last_intent": "emotional_first_aid",
  "summary": "产后 6 周，睡眠严重不足，渴望被理解"
}
```

- 每轮由 LLM 抽取事实更新（或规则兜底），写入事件 `{"type":"memory","updated":[...]}`。
- 主动性问题：当 `emotion_log` 连续 2 轮低落且非危机时，下一轮开头温和追问（FR-4）。

### 3.8 FamilyTranslator（家庭翻译器）
- 文件：`app/core/translator.py`
- 接口：`translate(text: str, relation: str = "丈夫") -> dict`
- 输入原话 → `family_translate` Prompt → 解析为 `{feeling, request, why, affirmation}` 四段。
- 校验：不含「你总是/你从来」等指责开头；请求必须具体可执行（含时间/动作）。
- 事件：`{"type":"translate","card":{...}}`。

### 3.9 Screening（自测）
- 文件：`app/core/screening.py`
- 用 EPDS 精简条目，一次问 1 题，存进度于 `memory["screening"]`。
- 结果只输出「建议关注 / 建议找专业人士聊聊」，**不输出分数诊断标签**。

---

## 4. 数据流与状态机

```
IDLE ──消息──► PRECHECK ──危机命中──► CRISIS ──► DONE
                  │未命中
                  ▼
              CLASSIFY ──► {EA | QA | FT | SCR | CHAT}
                  │           │
                  │           └─ QA 时先 RETRIEVE
                  ▼
              GENERATE ──► MEMORY.UPDATE ──► RESPONSE
```

- 危机为**独占态**：进入后本轮不做 RAG、不做主动追问。
- 任何模式出错 → `GENERATE` 层捕获 → `DemoFallback` → 仍返回合法 `Response`。

---

## 5. 关键接口定义（队员 B 对接用）

```python
@dataclass
class Doc:
    title: str; text: str; url: str; source: str

@dataclass
class Response:
    reply: str
    events: list[dict]        # 有序事件流，供侧栏可视化
    memory: dict              # 更新后的完整记忆
    risk: str                 # "none" | "low" | "high"
    mode: str

# Streamlit 侧最小调用：
resp = orchestrator.handle(user_input, st.session_state["memory"])
st.markdown(resp.reply)
for ev in resp.events:
    sidebar.render(ev)
st.session_state["memory"] = resp.memory
```

---

## 6. 配置文件

```yaml
# config.yaml
llm:
  base_url: ${LLM_BASE_URL}      # 如 https://api.openai.com/v1
  api_key:  ${LLM_API_KEY}       # 不入库，不回显
  model:    ${LLM_MODEL}
  timeout_s: 8
cli:
  binary_path: "C:/Users/huawei/AppData/Local/ZhihuCLI/current/zhihu-cli.exe"
  default_scope: "personal"
  default_top_k: 3
safety:
  helplines: []                  # 队员 A 核实后填入
demo:
  enabled: true                  # 无 Key 时走兜底话术
```

---

## 7. 错误处理与兜底

| 场景 | 处理 |
|---|---|
| CLI JSON 解析失败 | 用容错解析（第 10 节）；再失败则视作检索为空 |
| RAG 无结果 | 不编造，回答「这个我不确定，建议…」 |
| LLM 无 Key / 超时 / 报错 | 切 `DemoFallback`，事件标记 `llm.ok=false` |
| 危机误触发 | 用户否认后（`check` 否定式）退出危机态，下一轮恢复路由 |
| 记忆过大 | 只保留最近 N 轮 + 摘要，防止 token 膨胀 |

---

## 8. 给队员 B 的事件契约（思考可视化）

事件统一 `{"type": ..., "ts": ..., "payload": {...}}`，按顺序推送：

| type | payload | 侧栏展示 |
|---|---|---|
| `route` | mode, confidence, reason | 「判断为：情绪急救（92%）」 |
| `crisis` | level, matched | 风险标记 ⚠ |
| `retrieve` | query, hits, docs[] | 检索证据卡片（可点来源） |
| `llm` | provider, ok | 生成状态 |
| `translate` | card{feeling,request,why,affirmation} | 请求卡预览 |
| `memory` | updated[], summary | 「我记得」面板 |
| `error` | code, msg | 兜底提示 |

---

## 9. 测试计划

- **D3**：六类模式各 ≥2 条分类用例；危机关键词正负例各 5 条。
- **D4–D5**：RAG 命中/空结果/解析失败三条路径；来源链接可点。
- **D6–D7**：两轮对话引用上一轮信息；记忆摘要正确更新。
- **D8–D9**：危机场景不输出引导建议；翻译卡无指责句式、请求具体。
- **D10**：全流程走一遍演示脚本，含断网兜底演练。
- **D11–D14**：3 分钟计时彩排；记录问题清单逐条关闭。

---

## 10. 已验证的环境事实（本次安装实测）

- CLI 绝对路径：`C:\Users\huawei\AppData\Local\ZhihuCLI\current\zhihu-cli.exe`（v0.6.3，凭证已配置且验证有效）。
- Skill 根目录：`C:\Users\huawei\.workbuddy\skills\zhihu`（v0.7.5）。
- 检索命令：`zhihu-cli knowledge search --query "..." --scope personal --limit 3`。
- **解析坑（务必实现）**：CLI 输出的 JSON 中 `ContentText` 含未转义真实换行，`json.loads` 会失败；需先把字符串值内的真实换行转义为 `\n` 再解析，或直接用容错解析函数。（本次调研已用该方法成功解析 5 组结果。）
- PowerShell 直接 `| Out-File` 写 JSON 会因编码/换行破坏结构；程序内用 `subprocess` 取 stdout 原始字节再解析。

---

## 11. 里程碑对应（「你」的任务线）

| 时间 | 任务 | 对应模块 |
|---|---|---|
| D3 | System Prompt 与路由规则定稿 | Prompt 库（system.md）+ Router + CrisisGuard 规则表 |
| D4–D5 | 打通对话与 RAG 调用 | Orchestrator + RAG + LLMProvider + 事件流 |
| D6–D7 | 最小闭环：输入到回应有记忆 | Memory + 多轮对话 + 侧栏「我记得」 |
| D8–D9 | 主动性与危机路由、家庭翻译器 | CrisisGuard 增强 + translator.py + 主动追问 |
| D10 | 全流程串联与排错 | config + 错误处理 + 演示模式 |
| D11–D14 | 彩排与修改 | 演示脚本 + 问题清单 |

---

## 12. 评审确认结果（确认后开始编码）

1. **LLM 方案**：**真实 API 为主 + DemoFallback 兜底**（非二选一）。优先级：先打通 ChatProvider，再补兜底话术；断网/报错自动切换。需你提供 Key/地址/模型名，若暂缺则先用兜底开发、拿到 Key 后填入配置即可。
2. **知识库范围**：**默认 `--scope personal`**（只有一个知识库，最简单）。配置保留 `base_id` 可选项，队员 A 上传后可用 `knowledge bases` 查 ID 再精确指定。
3. **危机热线**：**加入**，队员 A 核实号码后填入 `config.yaml` 的 `safety.helplines`；未填时用占位提示，不阻塞开发。
4. **危机场景演示**：**加入**，作为 3 分钟脚本可选压轴分支，验证"自主决策"能力。
5. **语音输入**：**启用**。新增 Whisper 转写层（`app/core/asr.py`，接口 `transcribe(audio_path) -> text`），队员 B 提供录音组件；风险分可叠加语音语调特征。
6. **产品代号**：**暖屿 WarmIsle**（AI 伴侣「屿屿」），此前"小满"作废。
7. **OAuth**：作为 P2 后置加分模块（`app/core/oauth.py`），主流程完成后再接，不阻塞；注意 redirect_uri 精确匹配与实名认证前提。
8. **追求完整度**：吸收往届与国内外成果优点，但遵守策划案红线——单功能超一天即降级为手动触发，D7 未达闭环则砍主动性与硬件。

## 13. 相对策划案的模块增补

| 模块 | 文件 | 来源 |
|---|---|---|
| 语音转写 | `app/core/asr.py` | 策划案核心链路（Whisper） |
| 隐形筛查 + 风险分 | `app/core/screening.py` | 策划案模块二（EPDS 拆 7 天、症状摘要） |
| OAuth 画像（后置） | `app/core/oauth.py` | 策划案四类能力之四 + 图片说明 |
| 三类知乎能力并行 | `app/core/rag.py` 扩展 | 知识库 RAG + 知乎直答 + 知乎搜索 |

路由四支与策划案对齐：`情绪倾诉 / 知识求助 / 家庭矛盾 / 危机信号`（在六模式基础上按此语义映射）。
