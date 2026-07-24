"""
mb_shared.embedding — Embedding 客户端 (SiliconFlow API 主路径)
============================================================

架构文档 §4.8 line 471-476: BGE-M3 本地是原设计主路径, W1 决策改走 SiliconFlow API
(见 Task 0 用户决策 + ADR-000)。BGE-M3 本地实现推迟到阶段二。

## 契约

- **provider**: SiliconFlow `/v1/embeddings` (OpenAI-compatible REST API)
- **model**: `BAAI/bge-m3` (默认, 1024 维输出)
- **返回**: `np.ndarray` shape=(1024,), dtype=float32

## Task 8a 落地范围

只做单条 `embed(text: str) -> np.ndarray` 单同步调用 (async 化 W2+ 再做):
- 无 batching (Task 8b 加)
- 无 token 上限校验 (Task 8b 加 8000 token 硬校验 + split_and_mean_pool)
- 无 cache (Task 8c 加 in-memory dict + W2 SQLite)

## 引用关系

依赖:
- `httpx` (Task 5 pyproject 已声明 mb-shared 依赖)
- `numpy` (Task 5 pyproject 已声明 mb-shared 依赖)
- `mb_shared.config.Settings` 拿 siliconflow_api_key / base_url / model_id
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import numpy as np

if TYPE_CHECKING:
    from mb_shared.config import Settings


# BGE-M3 输出维度 (SiliconFlow 返回的 embedding vector 长度)。
BGE_M3_DIM = 1024

# BGE-M3 token 上限 (架构 §4.2 line 243-250 硬约束)。
# 触发拆分的**token** 阈值; 8192 官方上限, 阈值 7500 给英文密集文本 (估算低估
# 20-25%) 留冗余, 避免 32000 char 边界漏拆触发 provider 400。
BGE_M3_MAX_TOKENS = 7500

# 启发式 token 估算的字符阈值 (触发拆分点):
# - 中文 ~1 token/char, 英文 ~0.75 token/word (~4-5 char/token)
# - 保守取"高值": 1 char ≈ 1 token 上限估算
# - 6000 char < 7500 token 阈值, 给汉字混英文场景留 25% 冗余
_CHAR_SPLIT_THRESHOLD = 6000

# 单次 embed() 允许的最大拆分段数 (成本/延迟护栏)。
# 20 段 × 6000 char = 120_000 char, 覆盖架构 §4.2 独白兜底 800 token 后可能的
# 最坏 chunk 大小 100x 冗余; 超此上限视为 chunker bug 或异常输入, fail-fast。
_MAX_SPLIT_SEGMENTS = 20


def _estimate_tokens(text: str) -> int:
    """启发式估算 text 的 BGE-M3 token 数 (不装本地 tokenizer)。

    近似规则:
    - 中文/CJK/韩文字符: 1 char ≈ 1 token (BGE-M3 XLM-RoBERTa 对 CJK 单字切)
    - 英文/数字/标点: 4 char ≈ 1 token

    公式: `n_tokens ≈ cjk_chars + (non_cjk_chars // 4)`。
    W1 用启发式避免装 `tokenizers` + 200MB tokenizer 权重
    (与"走云端 API 免装本地权重"决策一致);
    阶段二若发现 miss 率高, 可加真实 tokenizer 或用 tiktoken 近似。

    **公开 API**: 通过 `estimate_tokens` 别名 (与 __all__ 兼容) 供 mb_core.chunker
    等下游模块使用; 保持 `_estimate_tokens` 原名以避免 embedding.py 内部大规模改动。

    **CJK 覆盖范围**:
    - CJK 主 + Ext A (0x3400-0x9FFF, 含常用汉字与罕见字扩展 A)
    - CJK 标点 / 假名 (0x3000-0x30FF)
    - Hangul 韩文音节 (0xAC00-0xD7AF)
    - 全角字母/标点 (0xFF00-0xFFEF)
    - **未覆盖**: CJK Ext B+ (0x20000+ surrogate pair), CJK Compat Ideographs
      (0xF900-0xFAFF), W1 会议场景占比 <1% 可接受。
    """
    cjk_count = 0
    non_cjk_count = 0
    for ch in text:
        code = ord(ch)
        if (
            0x3000 <= code <= 0x9FFF          # CJK 主 + Ext A + 标点/假名
            or 0xAC00 <= code <= 0xD7AF       # Hangul 韩文
            or 0xFF00 <= code <= 0xFFEF       # 全角
        ):
            cjk_count += 1
        else:
            non_cjk_count += 1
    return cjk_count + (non_cjk_count // 4)


# 公开 API 别名 (与 mb_core.chunker 等下游 import 用)
estimate_tokens = _estimate_tokens


def _split_text_by_chars(text: str, max_chars: int) -> list[str]:
    """把长文本按字符数硬切分成若干段, 每段 <= max_chars。

    W1 不做语义切分 (不识别句号/换行边界), 只求"能通过 embedding 上限"。
    阶段二若质量下降, 可换成按句号 (`. ` / `。`) 或换行拆分, 或复用
    mb_core.chunker 的 L2 语义切分逻辑。

    **契约**:
    - `text` 必须非空 (调用方保证, 通常来自 embed() 已 filter);
      空 text 抛 ValueError (与 embed() 顶部 fail-fast 契约一致)。
    - `max_chars` 必须 > 0; W1 私有函数, 由 _CHAR_SPLIT_THRESHOLD 常量保证。
    """
    if not text:
        raise ValueError("_split_text_by_chars 收到空 text")
    if max_chars <= 0:
        raise ValueError(f"max_chars 必须 > 0, 收到 {max_chars}")
    return [text[i : i + max_chars] for i in range(0, len(text), max_chars)]


class EmbeddingError(RuntimeError):
    """SiliconFlow embedding 调用失败的顶层异常 (HTTP 非 2xx / 响应格式错 / 网络异常等)。"""


class SiliconFlowEmbedding:
    """SiliconFlow embedding API 客户端 (BGE-M3 default)。

    **W1 契约**:
    - 单条 `embed(text)` -> np.ndarray shape=(1024,)
    - 同步 blocking (未来 W2 加 async 变体)
    - 无缓存 (Task 8c 加)
    - 无 token 上限检查 (Task 8b 加)

    **单例约定**: 进程内应单例构造 (通常由 mb_shared 层或 Streamlit session_state 持有),
    避免每次调用重建 httpx.Client (TLS 握手 + DNS 每次 = 显著性能退化)。W2+ 可能引入
    module-level `get_embedding_client()` factory 显式化此约定。

    **使用**:
    ```python
    from mb_shared.config import get_settings
    from mb_shared.embedding import SiliconFlowEmbedding

    emb = SiliconFlowEmbedding(get_settings())
    try:
        vec = emb.embed("这是一段测试文本")
        assert vec.shape == (1024,)
    finally:
        emb.close()

    # 或者:
    with SiliconFlowEmbedding(get_settings()) as emb:
        vec = emb.embed("这是一段测试文本")
    ```

    **错误处理**:
    - HTTP 非 2xx: raise EmbeddingError (含 status_code + 响应正文摘要)
    - 响应缺 data/embedding 字段: raise EmbeddingError
    - 网络异常 (httpx.TransportError): raise EmbeddingError from exc
    - close() 后再调 embed(): raise RuntimeError (fail-fast, 避免隐藏调用顺序错误)
    """

    def __init__(
        self,
        settings: Settings,
        *,
        timeout_s: float = 30.0,
    ) -> None:
        """构造 SiliconFlow embedding 客户端。

        - `settings`: 读取 siliconflow_api_key / siliconflow_base_url /
          siliconflow_embed_model。
        - `timeout_s`: 单次请求超时秒数, 默认 30s。
        """
        self._settings = settings
        self._timeout_s = timeout_s
        self._client_lazy: httpx.Client | None = None
        self._closed = False
        # W1 in-memory embedding cache (Task 8c); W2 迁 SQLite embedding_cache 表
        self._cache: dict[str, np.ndarray] = {}

    def _client(self) -> httpx.Client:
        """惰性构造 httpx.Client (进程内单例, 复用 connection pool)。

        Bearer token 从 Settings 读; 空 key 会在 provider 侧 401 fail-fast。
        """
        if self._closed:
            raise RuntimeError(
                "SiliconFlowEmbedding 已 close(), 不能再调 embed(); "
                "调用方需重新构造实例"
            )
        if self._client_lazy is not None:
            return self._client_lazy
        self._client_lazy = httpx.Client(
            base_url=self._settings.siliconflow_base_url,
            headers={
                "Authorization": f"Bearer {self._settings.siliconflow_api_key}",
                "Content-Type": "application/json",
            },
            timeout=self._timeout_s,
        )
        return self._client_lazy

    def embed(self, text: str) -> np.ndarray:
        """SiliconFlow `/v1/embeddings` embedding 调用 (含 token 上限硬校验)。

        - `text`: 输入文本。
        - 返回: np.ndarray shape=(1024,), dtype=float32。

        **无缓存** —— 每次都发 HTTP 请求。`embed_cached()` 是外层缓存版本 (Task 8c),
        调用方通常应走 `embed_cached()` 以复用同 text 结果。

        **Token 上限处理** (架构 §4.2 line 243-250):
        - 启发式估算 tokens (见 `_estimate_tokens`, 无需装本地 tokenizer)
        - 若估算 <= BGE_M3_MAX_TOKENS (7500), 走单次调用
        - 若估算 > 阈值, 走 `_split_and_mean_pool`: 按 `_CHAR_SPLIT_THRESHOLD` 字符拆分,
          每段独立 embed, mean-pool 后 L2-normalize 返回

        **错误**:
        - HTTP 非 2xx → EmbeddingError
        - 响应格式异常 → EmbeddingError
        - httpx.TransportError → EmbeddingError from exc
        - 拆分段数 > 20 → EmbeddingError (chunker bug 或异常输入 fail-fast)
        - mean pool 结果零向量 → EmbeddingError (段间语义完全相消, 罕见)
        """
        if not text:
            raise ValueError("embed() 收到空字符串 (adapter/chunker 层应过滤空 text)")

        # 架构 §4.2 硬校验: 超上限走拆分平均池化
        if _estimate_tokens(text) > BGE_M3_MAX_TOKENS:
            return self._split_and_mean_pool(text)

        return self._embed_single(text)

    def embed_cached(self, text: str) -> np.ndarray:
        """带 in-memory cache 的 embed() 包装 (架构 §4.4 embedding_cache 表的 W1 stub)。

        **Cache 层级**: 包在 `embed()` **外层** (整 text hash → vector), 不包内层
        `_embed_single` (拆分点 char-based, 输入微改会漂移导致段级 cache miss)。
        见架构 §4.2 CACHE-HOOK 注释。

        **W1 实现**: in-memory `dict[str, np.ndarray]`, 进程退出即失效;
        key = `blake3(text + model_id)[:16]` (含 model_id 避免不同 model 冲突)。

        **W2 演化路径**: 迁到 SQLite `embedding_cache` 表 (架构 §4.4 line 308):
        ```sql
        CREATE TABLE embedding_cache (text_hash TEXT PK, vector BLOB, model_id, dim);
        ```
        本方法签名不变, 内部换 SQLite 读写即可 (`embedding_cache.db` 独立文件, 见
        架构 §4.4 line 339)。

        **无失效策略**: W1 dict 不 LRU / 不过期; 进程长运行会持续增长。
        45min 会议 900 utterance ≈ 900 条 L1 + 100 条 L2 = 1000 vec × 1024 * 4 byte
        = 4MB, Demo 期 <10 场会议 = 40MB in-memory, 可接受。
        阶段二迁 SQLite 后不再 in-memory 累积。
        **生产 Streamlit 若长驻数天**, session 层应每 N 场会议 (或估算内存 > 阈值)
        显式调 `clear_cache()`; 阶段二 SQLite 化后由 DB 层管理容量。

        **并发**: W1 单线程内 get + assign 顺序执行, 无 race; 多线程共享同一
        SiliconFlowEmbedding 实例需外部锁 (dict get-then-set 之间有竞态窗口,
        双 miss 会重复调 SiliconFlow API 增加成本)。

        **返回值别名**: 命中 cache 时返回 dict 中同一 ndarray 对象引用;
        **调用方不得对返回向量做 in-place 修改** (例如 `vec /= norm`),
        否则 cache 里的向量被污染, 下次命中拿到脏值。若需修改请先 `.copy()`。
        """
        cache_key = self._cache_key(text)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached
        vector = self.embed(text)
        self._cache[cache_key] = vector
        return vector

    def _cache_key(self, text: str) -> str:
        """生成 embedding cache key: blake3(text + '|' + model_id)[:16].

        - 含 model_id 避免不同 model_id 复用同一 key
        - blake3 短哈希 16 hex, 与 mb_shared.ids.blake3_short 一致 (但延迟 import
          避免循环依赖)。
        """
        # 延迟 import 避免 mb_shared.embedding <-> mb_shared.ids 循环 (ids 目前不 import
        # embedding, 但保守起见延迟)
        from mb_shared.ids import blake3_short

        return blake3_short(
            f"{text}|{self._settings.siliconflow_embed_model}",
            n=16,
        )

    def cache_size(self) -> int:
        """当前 in-memory cache 条数 (测试/调试用)。"""
        return len(self._cache)

    def clear_cache(self) -> None:
        """清空 in-memory cache (测试用; 生产不需要, 进程重启即清)。"""
        self._cache.clear()

    def _embed_single(self, text: str) -> np.ndarray:
        """单次调 SiliconFlow embedding, 不做长度校验 (调用方保证 <= 上限)。"""
        client = self._client()
        model_id = self._settings.siliconflow_embed_model

        try:
            resp = client.post(
                "/embeddings",
                json={
                    "model": model_id,
                    "input": text,
                    "encoding_format": "float",
                },
            )
        except httpx.TransportError as exc:
            raise EmbeddingError(
                f"SiliconFlow embedding 网络异常: {type(exc).__name__}: {exc!s}"[:300]
            ) from exc

        if resp.status_code >= 400:
            raise EmbeddingError(
                f"SiliconFlow embedding HTTP {resp.status_code}: "
                f"{resp.text[:200]}"
            )

        try:
            payload = resp.json()
            data = payload["data"]
            if not data:
                raise ValueError("SiliconFlow 响应 data 为空数组")
            vector_list = data[0]["embedding"]
        except (KeyError, ValueError, IndexError, TypeError) as exc:
            raise EmbeddingError(
                f"SiliconFlow embedding 响应格式异常: {type(exc).__name__}: {exc!s}; "
                f"响应正文摘要: {resp.text[:200]}"
            ) from exc

        vector = np.asarray(vector_list, dtype=np.float32)
        if vector.shape != (BGE_M3_DIM,):
            raise EmbeddingError(
                f"SiliconFlow embedding 维度异常: 期望 ({BGE_M3_DIM},), "
                f"收到 {vector.shape}; model={model_id}"
            )
        return vector

    def _split_and_mean_pool(self, text: str) -> np.ndarray:
        """架构 §4.2 line 243-250: 超上限 text 拆分 + mean pool + L2-normalize。

        - 按 `_CHAR_SPLIT_THRESHOLD` (6000 char) 字符切分, 每段独立 embed
        - 平均池化 (mean pool) 所有段的 vector
        - L2 归一化返回 (保持与单次 embedding 的模长语义一致, 便于 cosine 检索)

        **Retrieval quality caveat**: mean pool 丢失跨段 attention 交互,
        多话题 text 会稀释为混合语义, 检索 recall 显著低于单次 encode。
        此路径为架构 §4.2 line 249 兜底; chunker (Task 13-15) 应通过控制 chunk
        粒度 (L2 目标 300-600 汉字) 避免频繁触发。

        **段数上限**: > `_MAX_SPLIT_SEGMENTS` (20) 时 fail-fast 抛 EmbeddingError,
        防成本/延迟悄悄失控 (chunker bug 或异常输入的护栏)。
        """
        segments = _split_text_by_chars(text, _CHAR_SPLIT_THRESHOLD)
        if len(segments) > _MAX_SPLIT_SEGMENTS:
            raise EmbeddingError(
                f"_split_and_mean_pool 段数 {len(segments)} 超上限 "
                f"{_MAX_SPLIT_SEGMENTS} (text 长度 {len(text)} char); "
                f"chunker 应控制 chunk 大小避免触发, 或检查异常输入"
            )

        vectors = [self._embed_single(seg) for seg in segments if seg]
        if not vectors:
            raise EmbeddingError(
                "_split_and_mean_pool 所有段都空 (原 text 全 whitespace?)"
            )

        # Mean pool (float32 保持类型一致)
        mean_vec = np.mean(np.stack(vectors, axis=0), axis=0).astype(np.float32)

        # L2 归一化 (BGE-M3 原生 embedding 就是 L2-normalized, mean pool 后模长变化,
        # 需重归一化保持与单次调用的向量空间一致, 让 cosine similarity 可比)
        norm = np.linalg.norm(mean_vec)
        if norm == 0:
            # 段间语义完全相消 → 零向量, Chroma 存后永远不被召回, fail-fast 而非静默
            raise EmbeddingError(
                "_split_and_mean_pool 结果为零向量 (段间语义完全相消); "
                "检查 chunker 输出或原 text 是否异常"
            )
        return mean_vec / norm

    def close(self) -> None:
        """显式关闭 httpx client (释放 connection pool)。

        close() 后再调 embed() 会 raise RuntimeError (fail-fast, 避免隐藏调用顺序错误)。
        W1 通常进程退出自动回收, 显式 close 用于评测/CLI 短生命周期场景。
        """
        if self._client_lazy is not None:
            self._client_lazy.close()
            self._client_lazy = None
        self._closed = True

    # ── Batch embedding ────────────────────────────────────────────
    _BATCH_MAX_INPUTS = 16

    def embed_batch(self, texts: list[str]) -> list[np.ndarray]:
        """Batch-embed multiple texts in one API call (max 16 inputs).

        SiliconFlow /v1/embeddings accepts ``input`` as a list of strings and returns
        one vector per input element. Falls back to sequential single calls when the
        batch size is 1.
        """
        if not texts:
            return []
        caller_must = (
            f"embed_batch 最多接受 {self._BATCH_MAX_INPUTS} 段文本，收到 {len(texts)}"
        )
        if len(texts) > self._BATCH_MAX_INPUTS:
            raise ValueError(caller_must)
        client = self._client()
        model_id = self._settings.siliconflow_embed_model
        try:
            resp = client.post(
                "/embeddings",
                json={"model": model_id, "input": texts, "encoding_format": "float"},
            )
        except httpx.TransportError as exc:
            raise EmbeddingError(
                f"SiliconFlow embedding batch 网络异常: {type(exc).__name__}: {exc!s}"[:300]
            ) from exc
        if resp.status_code >= 400:
            raise EmbeddingError(
                f"SiliconFlow embedding batch HTTP {resp.status_code}: {resp.text[:200]}"
            )
        try:
            payload = resp.json()
            data = payload["data"]
        except (KeyError, ValueError, TypeError) as exc:
            raise EmbeddingError(
                f"SiliconFlow embedding batch 响应格式异常: {type(exc).__name__}: {exc!s}"
            ) from exc
        if len(data) != len(texts):
            raise EmbeddingError(
                f"SiliconFlow embedding batch 返回数量不匹配: "
                f"期望 {len(texts)}, 收到 {len(data)}"
            )
        vectors: list[np.ndarray] = []
        for idx, item in enumerate(data):
            vector_list = item.get("embedding")
            if not vector_list:
                raise EmbeddingError(
                    f"SiliconFlow embedding batch data[{idx}] 缺 embedding"
                )
            vec = np.asarray(vector_list, dtype=np.float32)
            if vec.shape != (BGE_M3_DIM,):
                raise EmbeddingError(
                    f"SiliconFlow embedding batch data[{idx}] 维度异常: "
                    f"期望 ({BGE_M3_DIM},), 收到 {vec.shape}"
                )
            vectors.append(vec)
        return vectors

    def embed_batch_cached(self, texts: list[str]) -> list[np.ndarray]:
        """Batch embed with per-text cache: each text independently sourced from cache or API."""
        result: list[np.ndarray] = []
        uncached_texts: list[str] = []
        uncached_indices: list[int] = []
        for idx, text in enumerate(texts):
            cache_key = self._cache_key(text)
            cached = self._cache.get(cache_key)
            if cached is not None:
                result.append(cached)
                # pad the aligned lists with a placeholder so indices stay in sync
                uncached_texts.append("")
                uncached_indices.append(-1)
            else:
                result.append(np.empty(0))
                uncached_texts.append(text)
                uncached_indices.append(idx)
        if not any(uncached_indices):
            return result
        # Collapse into real batches of ≤16
        real_indices = [i for i in uncached_indices if i >= 0]
        real_texts = [t for t in uncached_texts if t]
        for batch_start in range(0, len(real_indices), self._BATCH_MAX_INPUTS):
            batch_end = min(batch_start + self._BATCH_MAX_INPUTS, len(real_indices))
            batch_texts = real_texts[batch_start:batch_end]
            vectors = self.embed_batch(batch_texts)
            for j, vec in enumerate(vectors):
                idx = real_indices[batch_start + j]
                cache_key = self._cache_key(real_texts[batch_start + j])
                self._cache[cache_key] = vec
                result[idx] = vec
        return result

    def __enter__(self) -> SiliconFlowEmbedding:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


__all__ = [
    "BGE_M3_DIM",
    "BGE_M3_MAX_TOKENS",
    "EmbeddingError",
    "SiliconFlowEmbedding",
    "embed_batch",
    "embed_batch_cached",
    "estimate_tokens",
]
