"""RAG 检索（TDD 3.7）：双通道——知乎公开搜索 + 个人知识库。

关键坑（TDD 第 10 节）：CLI 输出的 JSON 里 ContentText 含未转义真实换行，
直接 json.loads 会失败 —— 必须容错转义后再解析。

知识库通道（2026-11-28 接入，11-29 修正）：
- 队员 A 上传权威指南后自动召回，无需改代码。
- 【已修】CLI 的 knowledge search 返回字段是 DocName/Content（不是 Title/ContentText）；
  旧版 extract_items 只认后者，导致条条空库熔断 —— 知识库从来没真正生效。
- 【已修】README_知识库搭建说明.md 混在检索池里，用户问「上传/检索」会召回运维信息；
  现在按标题前缀过滤，同时把 README 从静态索引里排除。
- 【已修】口语化提问（「是不是只有我有这种感觉」「朋友难过时怎么安慰」）召回不稳：
  增加 query_rewrite() 把日常说法映射到资料里的书面检索词，再做检索。
- 【已修】线上沙箱没有 zhihu-cli.exe：优先读随包部署的 knowledge/index.json 本地索引，
  无索引时才退回 CLI；两种方式都不消耗线上额度。
- 空库熔断/同句缓存保留，避免重复扣额度。
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCAL_INDEX = ROOT / "knowledge" / "index.json"

# README / 运维类文件不进检索池（队员 A 明确要求）
EXCLUDE_PREFIX = ("README", "readme", "ReadMe")

# 口语 → 检索词。只做加法（保留原句），避免改写丢信息。
# 每条都是队员 A 资料里的真实标题/摘要用词。
QUERY_REWRITES = (
    (("是不是只有我", "只有我", "就我一个人", "别人是不是也"),
     "产后妈妈真实经历 同伴经验 情绪正常化"),
    (("难过", "安慰", "怎么劝", "怎么陪", "心情不好"),
     "共情 倾听 表达方法"),
    (("睡不着", "睡不好", "熬夜", "夜醒"),
     "睡眠剥夺 产后抑郁 风险"),
    (("吃药", "喂奶能吃药", "哺乳", "用药"),
     "哺乳期用药 背景资料 咨询医生"),
    (("不想活", "伤害自己", "自杀", "结束生命"),
     "心理援助热线 危机干预 12356"),
    (("老公", "丈夫", "家人不理解", "婆婆"),
     "家人反应模式 共情 表达方法"),
    (("抑郁", "筛查", "测一测", "量表"),
     "产后抑郁 EPDS 筛查说明"),
)


def query_rewrite(query: str) -> str:
    """口语化查询 → 追加资料用词，提升书面标题/摘要的召回。"""
    q = str(query or "").strip()
    extra = []
    for keys, rewritten in QUERY_REWRITES:
        if any(k in q for k in keys):
            extra.append(rewritten)
    if not extra:
        return q
    # 原句 + 检索词：既保留用户说法，也给检索器书面锚点
    return q + " " + " ".join(dict.fromkeys(extra))


def tolerant_parse(raw: str) -> dict:
    """容错解析 CLI 输出：把 JSON 字符串值内的真实换行转义。"""
    raw = raw.lstrip("\ufeff")
    try:
        return json.loads(raw)
    except Exception:
        pass
    fixed = re.sub(r'(?<=[\u4e00-\u9fff\w\W])(?<!\\)\n', r'\\n', raw)
    try:
        return json.loads(fixed)
    except Exception:
        return {}


def _is_excluded(title: str) -> bool:
    return str(title or "").startswith(EXCLUDE_PREFIX)


def extract_items(data: dict) -> list[str]:
    """兼容两套字段：公开搜索 Title/ContentText；知识库 DocName/Content/Abstract。"""
    items = (data.get("Data") or {}).get("Items") or []
    out = []
    for it in items:
        title = it.get("Title") or it.get("DocName") or ""
        if _is_excluded(title):
            continue
        text = (it.get("ContentText") or it.get("Headline") or it.get("Snippet")
                or it.get("Content") or it.get("Abstract") or "")
        if isinstance(text, list):
            text = " ".join(str(x) for x in text)
        text = str(text).replace("\n", " ")[:400]
        if title or text:
            out.append(f"{title}：{text}")
    return out


def extract_urls(data: dict) -> list[str]:
    items = (data.get("Data") or {}).get("Items") or []
    urls = []
    for it in items:
        if _is_excluded(it.get("Title") or it.get("DocName") or ""):
            continue
        u = it.get("Url") or it.get("OriginUrl") or ""
        if u:
            urls.append(u)
    return urls


def _score(text: str, terms: list[str]) -> int:
    """本地索引的极简相关性打分：命中一个词算一分，标题命中加权。"""
    low = text.lower()
    return sum(1 for t in terms if t and t.lower() in low)


class RAG:
    def __init__(self, cfg: dict):
        rag_cfg = cfg.get("knowledge", {})
        self.cli = Path(rag_cfg.get("cli_path", ""))
        self.scope = rag_cfg.get("scope", "personal")
        self.base_id = rag_cfg.get("base_id")
        self.top_k = int(rag_cfg.get("default_top_k", 3))
        self.kb_enabled = bool(rag_cfg.get("enabled", True))
        self.local_index: list[dict] = []
        self._load_local_index()
        self._kb_empty = False  # 会话级熔断
        self._cache: dict[str, tuple[str, list[str]]] = {}

    def _load_local_index(self) -> None:
        """线上/离线优先用随包静态索引，不依赖 CLI，也不消耗额度。"""
        if not LOCAL_INDEX.is_file():
            return
        try:
            data = json.loads(LOCAL_INDEX.read_text(encoding="utf-8"))
            self.local_index = [
                d for d in (data.get("docs") or [])
                if not _is_excluded(d.get("title", ""))
            ]
        except Exception:  # noqa: BLE001
            self.local_index = []

    def _run(self, cmd: list[str]) -> dict:
        if not self.cli.exists():
            return {}
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=45)
            return tolerant_parse(p.stdout.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001 - RAG 失败不应阻断陪伴流程
            return {}

    def _local_retrieve(self, query: str) -> tuple[str, list[str]]:
        # 切分后短句（如"共情"，"用药"）作为关键词；组合词再拆 2 字子串做 OR，
        # 让"共情表达方法"也能命中资料里的"共情"。
        raw = [t for t in re.split(r"[\s，。、；：？！：:]+", query) if len(t) >= 2]
        terms: list[str] = []
        for t in raw:
            terms.append(t)
            if len(t) > 2:
                terms.extend(t[i:i + 2] for i in range(len(t) - 1))
        terms = list(dict.fromkeys(terms))
        scored = []
        for d in self.local_index:
            title = str(d.get("title", ""))
            text = str(d.get("text") or d.get("abstract") or "")
            s = _score(title, terms) * 3 + _score(text, terms)
            if s:
                scored.append((s, d))
        scored.sort(key=lambda x: -x[0])
        refs, urls = [], []
        for _, d in scored[: self.top_k]:
            body = str(d.get("text") or d.get("abstract") or "").replace("\n", " ")[:400]
            title = str(d.get("title", ""))
            refs.append(f"[知识库] {title}：{body}")
            # 本地索引没有外链时，用标题当来源（前端「它在想什么」要显示引用了哪份）
            urls.append(d.get("url") or {"title": title})
        return "\n".join(refs), urls

    def retrieve_knowledge(self, query: str) -> tuple[str, list[str]]:
        """知识库检索：先查改写后的词，空了才退回 CLI；README 全程过滤。"""
        if not self.kb_enabled or self._kb_empty:
            return "", []
        rewritten = query_rewrite(query)

        if self.local_index:
            refs, urls = self._local_retrieve(rewritten)
            if refs:
                return refs, urls

        if not self.cli.exists():
            return "", []

        cmd = [str(self.cli), "knowledge", "search", "--query", rewritten,
               "--limit", str(self.top_k)]
        if self.base_id:
            cmd += ["--base-id", str(self.base_id)]
        else:
            cmd += ["--scope", self.scope]
        data = self._run(cmd)
        texts = extract_items(data)
        if not texts:
            self._kb_empty = True  # 空库熔断，避免后续每轮都白耗一次额度
            return "", []
        refs = "\n".join(f"[知识库{i+1}] {t}" for i, t in enumerate(texts))
        return refs, extract_urls(data)

    def retrieve(self, query: str, kind: str = "zhihu") -> tuple[str, list[str]]:
        """知乎公开搜索（线上无 CLI 时静默跳过）。"""
        if not self.cli.exists():
            return "", []
        cmd = [str(self.cli), "search", kind, "--query", query, "--count", str(self.top_k)]
        data = self._run(cmd)
        texts = extract_items(data)
        refs = "\n".join(f"[公开{i+1}] {t}" for i, t in enumerate(texts))
        return refs, extract_urls(data)

    def retrieve_all(self, query: str) -> tuple[str, list[str]]:
        """双通道合并：知识库优先 + 公开搜索补充；同句命中缓存。"""
        if query in self._cache:
            return self._cache[query]
        kb_refs, kb_urls = self.retrieve_knowledge(query)
        web_refs, web_urls = self.retrieve(query)
        refs = "\n".join(x for x in (kb_refs, web_refs) if x)
        # 去重保序：来源可能是 str（外链）或 dict（本地索引的标题），先归一化再判定
        seen, urls = set(), []
        for u in kb_urls + web_urls:
            key = u.get("title") if isinstance(u, dict) else str(u)
            if key and key not in seen:
                seen.add(key)
                urls.append(u)
        self._cache[query] = (refs, urls)
        return refs, urls
