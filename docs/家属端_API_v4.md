# 家属端后端 v4 · 接口说明

> 面向下一轮的前端对接。所有接口同源（跟主站一个端口），身份走登录 cookie，**前端不传任何 id**。

## 0. 这一版跟独立后端 v3 的差别

| | v3（独立 8620） | v4（并入主站） |
|---|---|---|
| 进程 | 另起一个，两个端口 | 同一个进程，同一端口 |
| 身份 | 前端在 body 里传 `mother_id` / `family_id` | 只认 `wy_auth` cookie |
| 家属账号 | 无，谁拿到 id 谁是家属 | 主站手机号账号，一个号绑一位产妇 |
| 内容 | 只有「诉求」 | 诉求 + 每日日报 + 七日概况，三套 |
| 家属端空白 | 返回 `bound:false` | 返回 `state:"empty"`，连角色都不给 |

数据库：`data/family/family.db`（SQLite，自动创建，别删）。

---

## 1. 首页两扇门怎么判

前端在官网首屏放两个入口：**我是产妇** / **我是家属**。

```http
GET /api/family/whoami
```

未登录 → `401 {"ok":false,"login":true}`，前端引导登录，登录完再调一次。

```json
{
  "ok": true,
  "asMother": { "active": true, "bondCount": 2, "openInvites": 1, "paused": false },
  "asFamily": { "bound": true, "bondId": 3, "role": "husband", "roleLabel": "丈夫",
                "motherMasked": "139****0001", "boundAt": "2026-12-04T17:20:11+08:00" },
  "suggest": "family"
}
```

判定建议（顺序固定，别改）：

1. `asFamily.bound` 为真 → 这号是家属，进门默认走家属端；产妇端入口降级成「我也有自己的空间」。
2. 否则 `asMother.active` 为真 → 走产妇端。
3. 都为假 → 新号。两扇门都亮着，点「我是家属」直接进绑定页，点「我是产妇」进产妇端。

`suggest` 只是建议，**最终由用户点哪扇门决定**——一个号可以同时是产妇也是家属。

---

## 2. 产妇端

### 2.1 邀请码

```http
POST /api/family/invite        {"role": "husband"}
```

`role` 五选一：`husband` 丈夫 / `mother_in_law` 婆婆 / `parent` 自己的父母 / `elder` 其他长辈 / `friend` 朋友。

```json
{ "ok": true, "code": "473826", "role": "husband", "roleLabel": "丈夫",
  "expiresAt": "2026-12-04T17:50:11+08:00", "expiresInMinutes": 30 }
```

- 6 位数字，**30 分钟**，**一次性**。
- 同一角色再生成会把上一个未用的码作废；不同角色各留各的。
- 一位产妇最多绑 12 位家属。

```http
POST /api/family/invite/cancel  {"code": "473826"}     -> {"ok":true,"canceled":true}
POST /api/family/unbind         {"bondId": 3}          -> {"ok":true,"unbound":true}
```

`unbind` 之后那位家属立刻回到空白页，之前的条目也一并清掉。

### 2.2 概览（产妇端首页一次拿全）

```http
GET /api/family/overview
```

```json
{
  "ok": true,
  "bonds": [ { "id": 3, "role": "husband", "roleLabel": "丈夫",
               "phoneMasked": "139****0002", "createdAt": "..." } ],
  "invites": [ { "code": "473826", "role": "husband", "roleLabel": "丈夫",
                 "used": false, "expired": false, "usable": true, "expiresAt": "..." } ],
  "prefs": { "paused": false },
  "today": { "day": "2026-12-04", "exists": true, "fields": {...}, "sentToday": [...] },
  "sentToday": 2,
  "roles": { "husband": "丈夫", ... },
  "needs": [ { "key": "night_feed", "label": "希望有人替我值一次夜奶，让我睡整觉" } ],
  "hotlines": [ ... ]
}
```

### 2.3 每日日报

**第一步：存**

```http
POST /api/family/daily
{
  "day": "2026-12-04",
  "sleepHours": 4.5,
  "sleepParts": 3,
  "mood": "flat",
  "body": ["wound", "back"],
  "feed": "mixed",
  "feedTimes": 8,
  "note": "今天有点撑不住，但还是想让你知道。"
}
```

| 字段 | 类型 | 取值 |
|---|---|---|
| `day` | str | `YYYY-MM-DD`，不传就是今天（服务器本地时区） |
| `sleepHours` | number\|null | 0–24 |
| `sleepParts` | int\|null | 醒了几次，0–30 |
| `mood` | str\|null | `good` 还行 / `flat` 有点低 / `low` 很想哭 / `hard` 撑不住 |
| `body` | str[] | `wound` 伤口疼 / `back` 腰酸 / `head` 头疼 / `breast` 涨奶 / `lochia` 恶露 / `none` 没什么 |
| `feed` | str\|null | `breast` 母乳 / `mixed` 混合 / `formula` 奶粉 |
| `feedTimes` | int\|null | 0–40 |
| `note` | str | 想对家人说的一句话，800 字以内 |

**存了不等于发**。存完家属端一条都看不到。

**第二步：选哪几项发出去**

```http
POST /api/family/daily/send
{ "day": "2026-12-04", "fields": ["sleep", "mood"], "bondIds": [3, 5] }
```

- `fields` 从 `sleep / mood / body / feed / note` 里选，**至少一项**。
- `bondIds` 不传 = 发给全部已绑定家属；传了就只发这几位。
- 返回 `lines`（实际发出去的几句话）和 `crisis`（`note` 里出现危机词时为真，仅提示，不阻断）。

```json
{ "ok": true, "id": 12, "sent": 2,
  "lines": ["昨晚断断续续睡了 4.5 小时，中间醒了 3 次。", "她今天情绪有点低。"],
  "targets": [ {"bondId":3,"roleLabel":"丈夫"}, {"bondId":5,"roleLabel":"婆婆"} ],
  "crisis": false }
```

家属那边看到的**不是她填的原字段**，是这几句转写：

| 字段 | 家属看到 |
|---|---|
| sleep | 昨晚断断续续睡了 4.5 小时，中间醒了 3 次。 |
| mood | 她今天情绪有点低。 |
| body | 她今天伤口还疼、腰酸。 |
| feed | 今天混合喂养，喂了 8 次。 |
| note | **原话直出**（她自己的选择，不改写） |

### 2.4 七日概况（从她的聊天里数出来）

```http
GET /api/family/insight?days=7
```

```json
{ "ok": true, "empty": false, "days": 7,
  "items": [
    "最近 7 天，她在这里说了 12 次话。",
    "有 3 个夜里，她醒着。",
    "「累」这个词，她这 7 天里说了 4 次。",
    "她大概不会主动开口要什么。今晚替她做一顿饭、洗一次碗，或者让她连着睡四小时，比问「你还好吗」管用。"
  ],
  "talkCount": 12, "nightCount": 3,
  "note": "这些是从她的聊天记录里数的，不含评分、不含风险判断；发不发由她决定。" }
```

`items` 是**建议文案**，前端要允许她删掉或改写某一句，再发：

```http
POST /api/family/insight/send
{ "items": ["…", "…"], "bondIds": [3], "days": 7 }
```

> 硬边界：这一块**只数次数**，不出 EPDS 分数、不出「抑郁风险」、不出自伤家暴判断。这些留在产妇端和热线。

### 2.5 诉求 / 原话：草稿 → 预览 → 确认

**建草稿**

```http
POST /api/family/share
{ "kind": "need", "needKey": "night_feed", "bondIds": [3, 5] }
```

- `kind: "need"` 用诉求库，`needKey` 见 `GET /api/family/needs`；不传统按她写的话匹配。
- `kind: "note"` 原话直发，要带 `text`。

```json
{ "ok": true, "id": 21, "kind": "need", "title": "希望有人替我值一次夜奶，让我睡整觉",
  "status": "draft",
  "preview": [
    { "bondId": 3, "role": "husband", "roleLabel": "丈夫",
      "text": "今晚你来一次夜奶，让她连着睡四小时，别问她要不要。" },
    { "bondId": 5, "role": "mother_in_law", "roleLabel": "婆婆",
      "text": "她这几天睡得少，你白天能搭把手就搭把手，别问她怎么带。" }
  ],
  "hint": "这是草稿，家属还看不到；确认之后才会出现。" }
```

**这条 `preview` 就是前端要给她看的东西**：同一条诉求，给丈夫和给婆婆的话不一样，让她确认没问题再发。

**确认**

```http
POST /api/family/share/send  {"id": 21}    -> {"ok":true,"status":"sent"}
```

### 2.6 发件箱与撤回

```http
GET  /api/family/outbox                   -> 最近 100 条，含每条发给了谁、原文是什么
POST /api/family/revoke  {"id": 21}       -> {"ok":true,"revoked":true}
```

`revoke` 是软撤回：状态改 `revoked`，她还能看到自己撤回过什么，家属端立刻消失。

### 2.7 总开关

```http
POST /api/family/pause  {"paused": true}
```

暂停后家属端返回 `state:"paused"`，一句话都看不到，也不会显示「她暂停了」。

---

## 3. 家属端

### 3.1 绑定

前提：家属先用主站账号登录（手机号 + 验证码/密码，跟产妇同一套）。

```http
POST /api/family/bind  {"code": "473826"}
```

```json
{ "ok": true, "bound": true, "role": "husband", "roleLabel": "丈夫",
  "motherMasked": "139****0001" }
```

失败：`{"ok":false,"error":"邀请码过期了（30 分钟有效），请让妈妈重新生成"}`。

一个号同时只能绑一位产妇。已经绑着时返回：

```json
{ "ok": false, "already": true, "role": "husband", "roleLabel": "丈夫",
  "motherMasked": "139****0001",
  "error": "这个号已经绑定了一位家人。要先退出，才能接受新的邀请。" }
```

### 3.2 首页（唯一读入口）

```http
GET /api/family/home
```

**三种状态**，前端按 `state` 分支渲染：

| state | 长什么样 |
|---|---|
| `empty` | 空白页 + 一个「输入邀请码」的入口。**不含任何一位产妇的痕迹**，连角色都没有 |
| `paused` | 「这段时间她没有分享」+ 热线。也不含条目 |
| `bound` | 正常列表 |

```json
{ "ok": true, "state": "empty", "canBind": true,
  "title": "这里还没有内容",
  "desc": "家人把邀请码发给你之后，绑定成功才会看到东西。",
  "items": [], "count": 0, "hotlines": [...] }
```

```json
{ "ok": true, "state": "bound", "role": "husband", "roleLabel": "丈夫",
  "motherMasked": "139****0001", "boundAt": "…",
  "items": [
    { "id": 12, "kind": "daily",   "title": "2026-12-04 的日报", "at": "…",
      "text": "昨晚断断续续睡了 4.5 小时，中间醒了 3 次。\n她今天情绪有点低。" },
    { "id": 21, "kind": "need",    "title": "希望有人替我值一次夜奶，让我睡整觉", "at": "…",
      "text": "今晚你来一次夜奶，让她连着睡四小时，别问她要不要。" },
    { "id": 30, "kind": "insight", "title": "最近 7 天概况", "at": "…", "text": "…" }
  ],
  "count": 3,
  "hotlines": [...],
  "disclaimer": "这些是她主动分享给你的。她的原话、评分和风险信息不会出现在这里。" }
```

`kind` 用来给卡片上不同的标记：`daily` 日报 / `need` 想说的 / `note` 原话 / `insight` 概况。

### 3.3 退出

```http
POST /api/family/leave   -> {"ok":true,"left":true}
```

家属自己也能退。不给这个口子的话，被骚扰的人没法脱身。

### 3.4 清空收到的档案（v1.22 新增）

```http
POST /api/family/clear   -> {"ok":true,"cleared":3}
```

家属清掉自己收到的条目。**软删**：写进 `family_hidden`，`shares` / `share_items` 一条不动。

- 产妇端发件箱照旧显示「已发送」，不会收到任何通知。
- 清空后 `home` 返回 `count:0` + `"cleared":true`，前端据此区分「她没发过」和「你自己清掉的」。
- 她之后发的新条目不 hidden，照常出现；`cleared` 标记保留，但只在 `count==0` 时有意义。

> 设计上刻意不做成「她那边也删」。这个动作只发生在两个人之间，不该变成一次表态。

---

## 4. 状态流转

```
邀请码   生成 ──> 绑定 ──> 已绑定 ──> 解绑/退出
           │                  │
           └─ 30 分钟过期      └─ 大夫妇端立刻空白

分享     draft ──确认──> sent ──撤回──> revoked
          （家属看不到）    （家属可见）    （家属立刻消失）

总开关   paused=1 ──> 家属端整体空白，不看单条
```

---

## 5. 安全边界（服务端写死，前端改不动）

1. 身份只认 `wy_auth` cookie。body 里塞 `mother_id` / `family_id` 一律无效。
2. 家属只读「发给**他本人**」且「产妇已确认」且「未撤回」且「未暂停」的条目。
3. 婆婆看不到发给丈夫的话，丈夫看不到发给婆婆的话——按 `bond_id` 隔离，不是按角色。
4. 家属读到的是转写后的委婉话；她的原话只存产妇端，除非她自己选择把某句原话发出去。
5. 不含 EPDS 分数、风险等级、自伤家暴预警。
6. 邀请码 6 位、30 分钟、一次性；同一个号 1 小时最多试 10 次，同一 IP 最多 30 次。
7. 解绑、撤回、暂停只能产妇端发起；家属端唯一的写操作是 `leave`。

---

## 6. 前端对接建议（下一轮）

按这个顺序做，每步都能单独验收：

1. **首页两扇门**：调 `/api/family/whoami`，按 `suggest` 高亮，但两个都能点。
2. **家属端空白页**：`state:"empty"` → 一个输入框 + 一个按钮，绑成功直接切 `bound`。
3. **家属端列表**：`items` 按 `at` 倒序，`kind` 给不同小标；底部固定放热线。
4. **产妇端「邀请家人」**：选角色 → 出码 → 复制/倒计时 30 分钟 → 已绑定列表（可解绑）。
5. **产妇端「今天想说的」**：日报表单 + 每项一个勾（发/不发）+ 预览她将看到的那几句 → 发送。
6. **概况卡**：`GET /api/family/insight`，`items` 做成可编辑的候选句，勾选后发。
7. **发件箱**：`/api/family/outbox`，每条带撤回。

> 设置页那个「家属能看到的」下拉（现在存 localStorage 的假设置）建议直接换成 `/api/family/pause` 的总开关，三档改成两档：关 / 开。

---

## 7. 本地单独调试

正常开发别单开，并进 `server.py` 就行。确实要单独跑接口：

```bash
FAMILY_DEV_BODY_ID=1 python family.py --port 8620
```

只有显式打开 `FAMILY_DEV_BODY_ID`，才允许从 body 读 `uid`——线上绝不能开。
