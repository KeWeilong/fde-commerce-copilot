"""企业级混合 RAG 检索引擎（支持 MD/TXT/PDF/Excel 多格式 + 真实 Embedding API 语义检索 + 本地 TF-IDF 回退）。

设计亮点（直击福州/厦门/泉州 56.5% RAG + 50.7% Eval 面试高频点）：
- V1 基线模式（naive）：固定 200 字硬切分、丢失章节标题上下文、单路朴素关键词匹配、无重排、无低分拒答阈值；
- V2 生产模式（hybrid）：
  1. 多格式结构化切片：Markdown 按章节标题、PDF 按页码、Excel 按 Sheet+表头键值对切片（保留精确溯源定位）；
  2. 双路混合检索：中文词/2-gram BM25 稀疏检索 + 稠密向量检索（优先调用 OpenAI 兼容 `/embeddings` 接口并落盘缓存向量，未配置或超时自动优雅回退本地 TF-IDF 余弦）；
  3. Reciprocal Rank Fusion (RRF) 融合 + 查询实体覆盖率绝对门控 + 高分平局按原始分打破；
  4. 显式相关性阈值（min_score）拒答兜底机制 + 精准 `[文档名#章节/页码/Sheet]` 原文溯源引用。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import INDUSTRY_PACKS, PROJECT_ROOT, settings
from app.doc_parser import SUPPORTED_EXTENSIONS, decode_text_bytes, extract_sections_from_file

VEC_CACHE_PATH = PROJECT_ROOT / "data" / "kb_vec_cache.json"

STOPWORDS = {
    "的", "了", "吗", "呢", "吧", "啊", "呀", "和", "与", "或", "及", "在", "是", "有",
    "我", "你", "他", "她", "们", "这", "那", "个", "种", "很", "也", "都", "就", "还", "要",
    "把", "被", "让", "给", "对", "于", "从", "向", "到", "为", "以", "之", "而", "但", "并",
    "可", "能", "会", "想", "问", "请问", "一下", "怎么", "什么", "如何", "可以", "是否", "帮我",
    "你们", "我们", "公司", "现在", "目前", "需要", "应该",
}

SYNONYM_MAP: Dict[str, List[str]] = {
    "开胶": ["脱胶", "开裂", "质量问题", "2026-10-b"],
    "脱胶": ["开胶", "质量问题"],
    "断底": ["质量问题", "换新"],
    "不退": ["不支持", "无理由", "不可退"],
    "无理由": ["7天", "退换货", "退货"],
    "退运费": ["运费险", "报销", "往返运费"],
    "快递费": ["运费", "运费险"],
    "赔钱": ["赔偿", "赔付", "补贴", "红线"],
    "补偿": ["赔偿", "赔付", "补贴", "30元"],
    "索赔": ["赔偿", "赔付", "红线", "主管审批"],
    "差评": ["投诉", "12315", "黑猫", "人工接管"],
    "投诉": ["12315", "黑猫", "差评", "人工接管"],
    "机洗": ["洗衣机", "清洗", "洗护", "人为"],
    "洗衣机": ["机洗", "清洗", "洗护"],
    "暴晒": ["烘干", "清洗", "洗护"],
    "卡海关": ["清关", "查验", "停滞", "10天"],
    "清关": ["海关", "查验", "停滞", "关税"],
    "海关": ["清关", "查验", "关税"],
    "丢件": ["未收到", "dna", "补发", "停滞"],
    "没收到": ["未收到", "签收", "dna", "pod"],
    "偏码": ["尺码", "偏窄", "大半码", "大一码"],
    "选码": ["尺码", "脚宽", "大半码", "大一码"],
    "起订量": ["moq", "打样", "200双", "500双"],
    "账期": ["oa", "信用证", "定金", "审批"],
    "欧盟": ["reach", "环保", "认证", "svhc"],
    "美国": ["prop", "cpsia", "认证", "海外仓"],
    "气味": ["新鞋气味", "异味", "通风", "洗护"],
    "异味": ["气味", "新鞋气味", "通风"],
    "定制": ["刺绣", "logo", "排产", "不支持"],
    "袜子": ["运动袜", "贴身", "拆封", "不支持"],
}


def tokenize_zh_en(text: str, expand_synonyms: bool = False) -> List[str]:
    """轻量级中英混合分词器（英数整词 + 中文 2-gram/3-gram + 可选同义词扩展）。"""
    lowered = text.lower()
    tokens: List[str] = []

    for m in re.findall(r"[a-z0-9][a-z0-9_\-\.]*", lowered):
        if len(m) >= 2 or m.isdigit():
            tokens.append(m)

    for seg in re.findall(r"[\u4e00-\u9fff]+", lowered):
        clean_chars = [c for c in seg if c not in STOPWORDS]
        if len(seg) <= 4 and seg not in STOPWORDS:
            tokens.append(seg)
        for i in range(len(seg) - 1):
            bg = seg[i : i + 2]
            if bg not in STOPWORDS and not (bg[0] in STOPWORDS and bg[1] in STOPWORDS):
                tokens.append(bg)
        for i in range(len(seg) - 2):
            tg = seg[i : i + 3]
            tokens.append(tg)
        if len(clean_chars) == 1:
            tokens.append(clean_chars[0])

    if expand_synonyms:
        extra: List[str] = []
        for k, syns in SYNONYM_MAP.items():
            if k in lowered:
                for s in syns:
                    extra.extend(tokenize_zh_en(s, expand_synonyms=False))
        tokens.extend(extra)

    return tokens


def cosine_dense(v1: List[float], v2: List[float]) -> float:
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    dot = sum(a * b for a, b in zip(v1, v2))
    n1 = math.sqrt(sum(a * a for a in v1))
    n2 = math.sqrt(sum(b * b for b in v2))
    if n1 == 0.0 or n2 == 0.0:
        return 0.0
    return max(0.0, dot / (n1 * n2))


class EmbeddingClient:
    """OpenAI 兼容 `/embeddings` 语义向量客户端（支持磁盘向量缓存与故障自动降级）。

    适配：通义千问 DashScope (`text-embedding-v3`)、硅基流动 (`BAAI/bge-m3`)、OpenAI (`text-embedding-3-small`)、本地 Ollama。
    """

    def __init__(self, cache_path: Path = VEC_CACHE_PATH) -> None:
        self.cache_path = cache_path
        self._cache: Dict[str, List[float]] = self._load_cache()

    @property
    def enabled(self) -> bool:
        return bool(settings.embedding_base_url.strip() and settings.embedding_model.strip())

    def _load_cache(self) -> Dict[str, List[float]]:
        if self.cache_path.exists():
            try:
                return json.loads(self.cache_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_cache(self) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self._cache), encoding="utf-8")
        except Exception:
            pass

    def _key(self, text: str) -> str:
        raw = f"{settings.embedding_model.strip()}|{text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def embed_texts(self, texts: List[str]) -> Optional[List[List[float]]]:
        """批量计算文本向量；若未配置或接口异常返回 None，由调用方平滑回退 TF-IDF。"""
        if not self.enabled or not texts:
            return None

        results: List[Optional[List[float]]] = [None] * len(texts)
        missing_idx: List[int] = []
        missing_texts: List[str] = []

        for i, t in enumerate(texts):
            k = self._key(t)
            if k in self._cache:
                results[i] = self._cache[k]
            else:
                missing_idx.append(i)
                missing_texts.append(t[:1800])

        if missing_texts:
            url = settings.embedding_base_url.rstrip("/") + "/embeddings"
            api_key = (settings.embedding_api_key or settings.llm_api_key or "").strip()
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            try:
                with httpx.Client(timeout=15.0) as client:
                    # 每批最多 16 条，避免触发接口单次批量上限
                    for start in range(0, len(missing_texts), 16):
                        batch = missing_texts[start : start + 16]
                        resp = client.post(
                            url,
                            headers=headers,
                            json={"model": settings.embedding_model.strip(), "input": batch},
                        )
                        resp.raise_for_status()
                        data = resp.json().get("data", [])
                        data.sort(key=lambda x: x.get("index", 0))
                        for offset, item in enumerate(data):
                            orig_i = missing_idx[start + offset]
                            vec = [float(x) for x in item["embedding"]]
                            results[orig_i] = vec
                            self._cache[self._key(texts[orig_i])] = vec
                self._save_cache()
            except Exception:
                return None

        if any(v is None for v in results):
            return None
        return [v for v in results if v is not None]


@dataclass
class KBChunk:
    chunk_id: str
    doc_name: str
    section: str
    content: str
    tokens: List[str] = field(default_factory=list)
    title_tokens: List[str] = field(default_factory=list)

    @property
    def citation(self) -> str:
        return f"[{self.doc_name}#{self.section}]"


@dataclass
class RetrievedChunk:
    chunk: KBChunk
    score: float
    bm25_score: float
    vector_score: float
    title_boost: float
    vector_engine: str = "local_tfidf_fallback"

    def to_dict(self) -> Dict[str, object]:
        return {
            "chunk_id": self.chunk.chunk_id,
            "doc_name": self.chunk.doc_name,
            "section": self.chunk.section,
            "citation": self.chunk.citation,
            "score": round(self.score, 4),
            "bm25_score": round(self.bm25_score, 4),
            "vector_score": round(self.vector_score, 4),
            "vector_engine": self.vector_engine,
            "snippet": self.chunk.content[:220],
            "content": self.chunk.content,
        }


class HybridRAGEngine:
    """支持 V1 基线与 V2 多格式混合检索的知识库引擎。"""

    def __init__(self, industry_pack: str = "ecommerce_apparel", mode: str = "v2") -> None:
        self.industry_pack = industry_pack
        self.mode = mode  # "v1" (naive baseline) | "v2" (production hybrid)
        self.chunks: List[KBChunk] = []
        self.doc_freq: Counter[str] = Counter()
        self.avg_doc_len: float = 1.0
        self.tfidf_vecs: List[Dict[str, float]] = []
        self.tfidf_norms: List[float] = []
        self.embedding_client = EmbeddingClient()
        self.dense_vecs: Optional[List[List[float]]] = None
        self.vector_engine: str = "local_tfidf_fallback"
        # 索引版本号：每次重建 +1，供上层 FAQ 缓存判断知识库是否已变更
        self.version: int = 0
        # 重建时解析失败被跳过的文件（单个损坏文件不应拖垮整个知识库）
        self.load_errors: List[str] = []
        # 重建与检索并发保护：重建在锁外计算、锁内一次性替换，检索全程持锁读取一致快照
        self._lock = threading.RLock()
        self.reload(industry_pack, mode)

    def reload(self, industry_pack: Optional[str] = None, mode: Optional[str] = None) -> int:
        with self._lock:
            if industry_pack:
                self.industry_pack = industry_pack
            if mode:
                self.mode = mode
            cur_pack, cur_mode = self.industry_pack, self.mode
        pack_cfg = INDUSTRY_PACKS.get(cur_pack, INDUSTRY_PACKS["ecommerce_apparel"])
        kb_dir = Path(settings.kb_root) / pack_cfg["kb_subdir"]

        chunks: List[KBChunk] = []
        errors: List[str] = []
        if kb_dir.exists():
            files = sorted(
                fp for fp in kb_dir.iterdir() if fp.is_file() and fp.suffix.lower() in SUPPORTED_EXTENSIONS
            )
            for fp in files:
                try:
                    if cur_mode == "v1":
                        # V1 基线保持“整篇原文硬切分”的朴素行为（含标题行），仅修正编码识别
                        if fp.suffix.lower() in (".md", ".txt"):
                            raw = decode_text_bytes(fp.read_bytes())
                        else:
                            raw = "\n".join(c for _, c in extract_sections_from_file(fp))
                        chunks.extend(self._chunk_v1_naive(fp.name, raw))
                    else:
                        chunks.extend(self._chunk_v2_multiformat(fp))
                except Exception as exc:  # 单个损坏/加密文件仅跳过并记录，不影响其余文档
                    errors.append(f"{fp.name}: {type(exc).__name__}")
        state = self._compute_index(chunks, cur_mode)
        self._apply_index(chunks, state, errors)
        return len(chunks)

    def _chunk_v1_naive(self, doc_name: str, text: str, chunk_size: int = 200) -> List[KBChunk]:
        flat = re.sub(r"\s+", " ", text).strip()
        out: List[KBChunk] = []
        for idx, start in enumerate(range(0, len(flat), chunk_size)):
            part = flat[start : start + chunk_size]
            out.append(
                KBChunk(
                    chunk_id=f"{doc_name}::v1_{idx}",
                    doc_name=doc_name,
                    section=f"片段{idx + 1}",
                    content=part,
                    tokens=tokenize_zh_en(part, expand_synonyms=False),
                    title_tokens=[],
                )
            )
        return out

    def _chunk_v2_multiformat(self, fp: Path) -> List[KBChunk]:
        """V2 多格式结构化切片（支持 Markdown 标题 / PDF 页码 / Excel Sheet+表头）。"""
        doc_name = fp.name
        doc_stem = fp.stem
        sections = extract_sections_from_file(fp)
        out: List[KBChunk] = []
        for sec_name, body in sections:
            enriched = f"【{doc_stem} - {sec_name}】\n{body}"
            out.append(
                KBChunk(
                    chunk_id=f"{doc_name}::v2_{len(out)}",
                    doc_name=doc_name,
                    section=sec_name,
                    content=body,
                    tokens=tokenize_zh_en(enriched, expand_synonyms=False),
                    title_tokens=tokenize_zh_en(f"{doc_stem} {sec_name}", expand_synonyms=False),
                )
            )
        return out

    def _compute_index(self, chunks: List[KBChunk], mode: str) -> Dict[str, Any]:
        """纯函数式构建索引（不修改 self），便于在锁外计算、锁内原子替换。"""
        doc_freq: Counter[str] = Counter()
        total_len = 0
        for ch in chunks:
            total_len += len(ch.tokens)
            for tok in set(ch.tokens):
                doc_freq[tok] += 1
        avg_doc_len = (total_len / len(chunks)) if chunks else 1.0

        n_docs = max(1, len(chunks))
        tfidf_vecs: List[Dict[str, float]] = []
        tfidf_norms: List[float] = []
        for ch in chunks:
            tf = Counter(ch.tokens)
            vec: Dict[str, float] = {}
            sq_sum = 0.0
            for tok, cnt in tf.items():
                idf = math.log((n_docs + 1) / (doc_freq[tok] + 1)) + 1.0
                w = (1.0 + math.log(cnt)) * idf
                vec[tok] = w
                sq_sum += w * w
            tfidf_vecs.append(vec)
            tfidf_norms.append(math.sqrt(sq_sum) or 1.0)

        # V2 模式下，若配置了 Embedding API，则批量构建并缓存稠密语义向量
        dense_vecs: Optional[List[List[float]]] = None
        vector_engine = "local_tfidf_fallback"
        if mode == "v2" and chunks and self.embedding_client.enabled:
            texts = [f"{ch.doc_name} {ch.section}\n{ch.content}" for ch in chunks]
            vecs = self.embedding_client.embed_texts(texts)
            if vecs and len(vecs) == len(chunks):
                dense_vecs = vecs
                vector_engine = f"openai_embedding_api ({settings.embedding_model})"
        return {
            "doc_freq": doc_freq,
            "avg_doc_len": avg_doc_len,
            "tfidf_vecs": tfidf_vecs,
            "tfidf_norms": tfidf_norms,
            "dense_vecs": dense_vecs,
            "vector_engine": vector_engine,
        }

    def _apply_index(
        self, chunks: List[KBChunk], state: Dict[str, Any], errors: Optional[List[str]] = None
    ) -> None:
        with self._lock:
            self.chunks = chunks
            self.doc_freq = state["doc_freq"]
            self.avg_doc_len = state["avg_doc_len"]
            self.tfidf_vecs = state["tfidf_vecs"]
            self.tfidf_norms = state["tfidf_norms"]
            self.dense_vecs = state["dense_vecs"]
            self.vector_engine = state["vector_engine"]
            if errors is not None:
                self.load_errors = errors
            self.version += 1

    def _build_index(self) -> None:
        """基于当前 chunks 重新计算索引（保留旧接口，内部走原子替换）。"""
        with self._lock:
            chunks, mode = list(self.chunks), self.mode
        self._apply_index(chunks, self._compute_index(chunks, mode))

    def _bm25_scores(self, q_tokens: List[str], k1: float = 1.5, b: float = 0.75) -> List[float]:
        n_docs = max(1, len(self.chunks))
        q_set = Counter(q_tokens)
        scores: List[float] = []
        for ch in self.chunks:
            doc_len = len(ch.tokens) or 1
            tf = Counter(ch.tokens)
            s = 0.0
            for tok in q_set:
                f = tf.get(tok, 0)
                if f == 0:
                    continue
                df = self.doc_freq.get(tok, 0)
                idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
                s += idf * (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * doc_len / self.avg_doc_len))
            scores.append(s)
        return scores

    def _tfidf_cosine_scores(self, q_tokens: List[str]) -> List[float]:
        n_docs = max(1, len(self.chunks))
        q_tf = Counter(q_tokens)
        q_vec: Dict[str, float] = {}
        q_sq = 0.0
        for tok, cnt in q_tf.items():
            idf = math.log((n_docs + 1) / (self.doc_freq.get(tok, 0) + 1)) + 1.0
            w = (1.0 + math.log(cnt)) * idf
            q_vec[tok] = w
            q_sq += w * w
        q_norm = math.sqrt(q_sq) or 1.0

        scores: List[float] = []
        for vec, norm in zip(self.tfidf_vecs, self.tfidf_norms):
            dot = sum(qw * vec.get(tok, 0.0) for tok, qw in q_vec.items())
            scores.append(dot / (q_norm * norm))
        return scores

    def _semantic_dense_scores(self, query: str) -> Optional[List[float]]:
        if not self.dense_vecs or not self.embedding_client.enabled:
            return None
        q_vecs = self.embedding_client.embed_texts([query])
        if not q_vecs:
            return None
        qv = q_vecs[0]
        return [cosine_dense(qv, dv) for dv in self.dense_vecs]

    def search(
        self,
        query: str,
        top_k: int = 3,
        min_score: Optional[float] = None,
    ) -> Tuple[List[RetrievedChunk], float]:
        # 快照检索：仅在锁内做一次浅拷贝拿到同一次重建的 chunks / tfidf_vecs / dense_vecs 引用，
        # 计算在锁外进行（重建总是整体替换而非原地修改），既修复并发 IndexError，又避免检索长期占锁饿死重建
        with self._lock:
            view = copy.copy(self)
        return view._search_locked(query, top_k, min_score)

    def _search_locked(
        self,
        query: str,
        top_k: int = 3,
        min_score: Optional[float] = None,
    ) -> Tuple[List[RetrievedChunk], float]:
        if not self.chunks or not query.strip():
            return [], 0.0

        if self.mode == "v1":
            q_tokens = tokenize_zh_en(query, expand_synonyms=False)
            vec_scores = self._tfidf_cosine_scores(q_tokens)
            ranked = sorted(enumerate(vec_scores), key=lambda x: x[1], reverse=True)[:top_k]
            hits = [
                RetrievedChunk(
                    chunk=self.chunks[idx],
                    score=sc,
                    bm25_score=0.0,
                    vector_score=sc,
                    title_boost=0.0,
                    vector_engine="v1_naive_tfidf",
                )
                for idx, sc in ranked
                if sc > 0.01
            ]
            top_sc = hits[0].score if hits else 0.0
            return hits, top_sc

        q_tokens = tokenize_zh_en(query, expand_synonyms=True)
        raw_q_tokens = set(tokenize_zh_en(query, expand_synonyms=False))
        bm25_raw = self._bm25_scores(q_tokens)
        dense_raw = self._semantic_dense_scores(query)
        use_dense = dense_raw is not None
        vec_raw = dense_raw if use_dense else self._tfidf_cosine_scores(q_tokens)
        active_engine = self.vector_engine if use_dense else "local_tfidf_fallback"

        bm25_order = {idx: rank for rank, (idx, _) in enumerate(sorted(enumerate(bm25_raw), key=lambda x: x[1], reverse=True))}
        vec_order = {idx: rank for rank, (idx, _) in enumerate(sorted(enumerate(vec_raw), key=lambda x: x[1], reverse=True))}

        threshold = settings.rag_min_score_threshold if min_score is None else min_score
        scored: List[RetrievedChunk] = []
        for idx, ch in enumerate(self.chunks):
            b_sc = bm25_raw[idx]
            v_sc = vec_raw[idx]
            if b_sc <= 0 and v_sc <= 0:
                continue

            ch_tok_set = set(ch.tokens)
            raw_hits = len(raw_q_tokens & ch_tok_set)
            coverage = raw_hits / max(1, len(raw_q_tokens))

            if use_dense:
                # 真实语义 Embedding 余弦范围通常在 0.35–0.85；减去低基线噪声 0.32 后映射至 [0, 1]
                sem_norm = max(0.0, min(1.0, (v_sc - 0.32) / 0.42))
                abs_signal = min(1.0, b_sc / 22.0) * 0.35 + sem_norm * 0.55 + min(1.0, coverage / 0.35) * 0.10
            else:
                abs_signal = (
                    min(1.0, b_sc / 22.0) * 0.45
                    + min(1.0, v_sc / 0.14) * 0.40
                    + min(1.0, coverage / 0.35) * 0.15
                )

            rrf = (1.0 / (15 + bm25_order[idx])) + (1.0 / (15 + vec_order[idx]))
            title_overlap = len(raw_q_tokens & set(ch.title_tokens))
            title_boost = min(0.15, title_overlap * 0.05) if abs_signal >= 0.25 else 0.0

            final_score = abs_signal * (0.82 + min(0.18, rrf * 2.5)) + title_boost
            scored.append(
                RetrievedChunk(
                    chunk=ch,
                    score=min(1.0, final_score),
                    bm25_score=b_sc,
                    vector_score=v_sc,
                    title_boost=title_boost,
                    vector_engine=active_engine,
                )
            )

        scored.sort(key=lambda r: (r.score, r.bm25_score * 0.4 + r.vector_score * 100.0), reverse=True)
        top_score = scored[0].score if scored else 0.0
        filtered = [r for r in scored[:top_k] if r.score >= threshold]
        return filtered, top_score

    def list_documents(self) -> List[Dict[str, object]]:
        with self._lock:
            chunks = list(self.chunks)
            engine = self.vector_engine
        grouped: Dict[str, int] = Counter(ch.doc_name for ch in chunks)
        return [
            {
                "doc_name": name,
                "chunk_count": cnt,
                "industry_pack": self.industry_pack,
                "mode": self.mode,
                "vector_engine": engine,
            }
            for name, cnt in sorted(grouped.items())
        ]
