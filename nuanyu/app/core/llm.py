"""LLM 接入层：OpenAI-compatible Chat API（智谱 GLM）+ Demo 兜底。

设计要点（对应 TDD 3.5 / 第 10 节）：
- 密钥从 .env 读取，不硬编码、不回显、不入库。
- 配置从 config/config.yaml 读取。
- 关键坑：智谱新一代模型（glm-4.5-flash 等）默认开启深度思考，
  max_tokens 会被 reasoning 吃光导致 content 为空 —— 必须传 thinking:disabled。
- 失败（401/429/超时/空回复）自动切 DemoFallback，保证演示不冷场。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


def _load_env(path: Path) -> None:
    """极简 .env 读取：只认 KEY=VALUE，不覆盖已存在的环境变量。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config() -> dict[str, Any]:
    import yaml

    _load_env(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    return cfg


@dataclass
class LLMResult:
    text: str
    source: str  # "api" | "fallback"
    error: str = ""


class DemoFallback:
    """本地确定性兜底话术：断网 / Key 失效 / 429 时使用。

    覆盖 crisis.py 与 router.py 能产出的全部模式（11 个），
    缺键时才会落到 chitchat——那样事件与话术会自相矛盾。
    """

    REPLIES = {
        # 「对孩子没感觉」类（C-01~C-05）。这一条只在模型输出被净化删空时兜底，
        # 所以写的是「不依赖任何具体细节」也成立的那几句，不能带喂奶、婆婆之类。
        "child_feeling": (
            "嗯，我听见了。这句话不好说出口，你说了。"
            "产后感觉不到喜欢、感觉不到爱，是身体和情绪还在恢复时的一种状态，"
            "不等于你不是好妈妈。"
            "你不用现在就想明白，我在这儿，你想到哪儿说到哪儿。"
        ),
        "emotional_first_aid": (
            "嗯嗯，我在。撑不住的时候就是这样，什么都不想管，只想先停一下。"
            "这不是你变差了，是撑得太久了。"
            "现在先做一件三十秒的事：把肩膀放下来，慢慢呼一口气。"
        ),
        "daily_qa": (
            "这个问题可以先记下来，下次产检时一起问医生，会更有底气。身边如果没有人能立刻回答，"
            "建议先把疑问记下来，下次产检时一起问医生，会更有底气。"
        ),
        "family_translate": (
            "你其实不用一个人扛。试着这样告诉家人：『我现在需要的不是建议，"
            "是先被听见。今晚能不能只陪我十分钟，不用说话也可以。』"
        ),
        "screening": (
            "我们先慢慢聊，不着急。回想最近两周，你大部分时间是不是觉得情绪低落、"
            "提不起兴趣？你只要说『是』或『不是』就好。"
        ),
        "crisis": (
            "谢谢你愿意告诉我。你现在的安全最重要，请立刻联系身边信任的人，"
            "或拨打全国统一心理援助热线 12356（随时可以打），情况紧急直接打 110 或 120。"
            "拨号按钮我已经准备好了，你按一下就能打。我在这儿，不走。"
        ),
        "family_violence": (
            "谢谢你告诉我。先确认你现在是不是安全的。如果有人身安全威胁，请立刻拨打 110；"
            "涉及婚姻家庭纠纷或权益受侵害，可以拨打 12338（全国妇联妇女维权公益服务热线）。"
            "这不是你的错，你不需要一个人面对。"
        ),
        "chitchat": "我在呢。你慢慢说，不着急，我一直在听。",
        # ---- 11-30 补：原表只有 7 个键，用药 / 拒绝 / 续话 / 连续低落四个模式
        #      会掉进 chitchat，出现「事件说拒绝被尊重、回复却在说慢慢说」的自相矛盾。
        # 用药边界：绝不给安全结论、剂量、比较，只交回医生药师（v2 硬边界，C12）
        "medication": (
            "这个问题我不给结论——能不能吃、吃多少，得由给你开药的医生来判断。"
            "你下次复诊时，直接把「我在喂奶」和正在吃的药告诉他，请他帮你权衡。"
            "这件事问医生最稳妥，我答了反而可能耽误你。"
        ),
        # 拒绝：拒绝即止，只表示尊重，不解释第二遍、不换说法再问（C13）
        "refusal": "好，不说就不说，没关系。你想聊别的，或者什么都不说，我都在。",
        # 续话：主动带一个具体问题来定位，不给空泛安抚
        "memory_probe": (
            "我记得你之前提过让你难受的那件事。你现在说的「还是这样」，"
            "是它还在压着你，还是睡眠又变差了？哪一样更重，我们先说哪个。"
            "说不清楚也行，随便讲一句就好。"
        ),
        # 连续低落：一条观察 ＋ 温和转介，不给分数、不下结论
        "continuous_low": (
            "你连着几天都偏深，这不是你不够坚强。要不要找个专业的人聊聊？"
            "可以去妇幼保健院或精神卫生中心的产后心理门诊；"
            "第一次去就是挂号、问诊，可能需要做一份自评，再由医生判断。"
            "去的时候带一个人陪着会更安心。"
        ),
        # 自责：先否掉归因，再落一个小事实，不讲道理、不比较（11-30 补）
        "self_blame": (
            "不是你做得不够好。是这件事本来就太重了——"
            "一个人夜里带娃、睡不够、还要照顾所有人的情绪，谁扛都会塌。"
            "你今天已经做到了一件事：你说出来了。这一步很多人一年都迈不出去。"
            "先不用想怎么变好，就先把这一晚过完。"
        ),
        # T 分支｜创伤性分娩（话术 2.0 / 8.2-B）：模型不可用时也必须守住五条硬约束——
        # 不解释、不劝放下、不贴标签、给退出权、结尾不推下一步。
        "t_branch": (
            "你现在还会发抖，说明那件事对你来说不是小事。"
            "在最疼最没力气、最需要有人帮你的时候被那样对待，换谁都受不了。"
            "这不是你「太敏感」。产房里受过的委屈，很多人几年后提起来还是会哭。"
            "你愿意说说当时的情形吗？不愿意也行，我们就停在这儿。"
        ),
    }

    def generate(self, mode: str) -> str:
        return self.REPLIES.get(mode, self.REPLIES["chitchat"])


class LLMProvider:
    def __init__(self, cfg: dict[str, Any] | None = None):
        self.cfg = cfg or load_config()
        self.llm_cfg = self.cfg["llm"]
        self.fallback = DemoFallback()

    def generate(
        self,
        messages: list[dict[str, str]],
        mode: str = "chitchat",
        *,
        system: str | None = None,
    ) -> LLMResult:
        key = os.environ.get("ZHIPU_API_KEY", "")
        if not key:
            return LLMResult(self.fallback.generate(mode), "fallback", "missing key")

        models = [self.llm_cfg["model"], *self.llm_cfg.get("fallback_models", [])]
        last_error = ""
        # v1.44：给整轮生成设一个硬上限。原来只有单次 timeout（40s）× 重试次数
        # × 模型数，最坏 160 秒——前端一直在转圈，用户以为坏了，比给兜底话术更糟。
        # 现在到点直接返回兜底，绝不把"等待"变成"看起来死了"。
        import time as _time

        budget = float(self.llm_cfg.get("total_budget_sec", 18))
        deadline = _time.time() + budget
        retry = max(1, int(self.llm_cfg.get("retry", 1)))
        for model in models:
            for attempt in range(retry):
                if _time.time() >= deadline:
                    last_error = f"{last_error} | budget exhausted"
                    return LLMResult(self.fallback.generate(mode), "fallback", last_error)
                payload: dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "temperature": self.llm_cfg.get("temperature", 0.7),
                    "max_tokens": self.llm_cfg.get("max_tokens", 300),
                }
                if not self.llm_cfg.get("thinking", False):
                    payload["thinking"] = {"type": "disabled"}

                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(
                    self.llm_cfg["base_url"],
                    data=body,
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                # 单次超时不能超过剩余预算，否则一个卡住的请求会把总上限吃掉
                left = max(1.0, min(float(self.llm_cfg.get("timeout_sec", 12)), deadline - _time.time()))
                try:
                    with urllib.request.urlopen(req, timeout=left) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    text = (data["choices"][0]["message"]["content"] or "").strip()
                    if text:
                        return LLMResult(text, "api")
                    last_error = f"{model}: empty content"
                except urllib.error.HTTPError as exc:
                    last_error = f"{model}: HTTP {exc.code}"
                    if exc.code in (401, 403):  # 鉴权失败，换模型无意义
                        break
                    # 429 = 平台过载（1305）或账户限流（1302）。实测免费模型池
                    # 在 14:00-18:00 高峰的准入率只有约 1/3，但按 0.6/1.2/1.8 秒
                    # 退避后重试，几乎都能挤进去（4 次累计约 95%）。官方要求
                    # 「增加重试间隔」，所以同一模型退避后再试，不立即连发。
                    if exc.code == 429:
                        if attempt < retry - 1:
                            backoff = 0.6 * (attempt + 1)
                            if _time.time() + backoff < deadline:
                                _time.sleep(backoff)
                                continue
                        break
                except Exception as exc:  # noqa: BLE001 - 演示优先，任何异常都兜底
                    last_error = f"{model}: {type(exc).__name__}"
                # 非 429 的失败才短暂退避
                if _time.time() + 0.5 < deadline:
                    _time.sleep(0.5)
        return LLMResult(self.fallback.generate(mode), "fallback", last_error)


if __name__ == "__main__":
    p = LLMProvider()
    q = "你是暖屿，一位温柔的产后陪伴助手。请用一句温暖的话回应：我昨晚又哭了，觉得自己不是个好妈妈。"
    r = p.generate([{"role": "user", "content": q}], mode="emotional_first_aid")
    print(f"source={r.source} error={r.error!r}")
    print(f"reply={r.text}")
