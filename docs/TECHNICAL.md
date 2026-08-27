# MeetingBridge 技术文档

> **维护约定**: 每完成一个 Task 后追加/修改本文档相关章节 (§3 模块清单、§6 开发进度、必要时 §4 契约)。
> 权威架构见 `../docs/ARCHITECTURE.md`; 本文档记录**当前实际落地状态**, 与源码同步演化。

- **最后更新**: 2026-08-26 (阶段 B 时序事实层 Step 0-6: ADR-013 + facts 表 + fact_extractor + 规则型 factual/stance; 174 tests, ruff+mypy 双绿)
- **代码根**: `E:\25-26summer\会议分析Agent\meetingbridge\`
- **架构文档**: `E:\25-26summer\会议分析Agent\docs\ARCHITECTURE.md`
- **开发计划**: `D:\.claude\plans\floofy-gathering-candle.md`

---

## 1. 项目一句话概况

**MeetingBridge**: 寄生在飞书/腾讯会议之上的**会议增强层** —— 不做 ASR/不做录制,
只消费"已有转写文本",在跨会议差异化能力 (承诺追踪、带引用 QA、矛盾检测、决策路径)
上做深。8 周 Web Demo,粘贴/上传模拟, 不对接真实 API。

**技术栈**: Python 3.11-3.13 + Streamlit 1.40 + Pydantic 2.7+ + DeepSeek LLM
(openai SDK + base_url) + SiliconFlow Embedding (BGE-M3, 1024 维) + ChromaDB 1.x +
SQLite (FTS5) + structlog 24.4。

---

## 2. 目录树 (当前落地部分)

```
meetingbridge/
├── pyproject.toml                  # uv workspace root, streamlit + dev tools
├── .env.example                    # 环境变量模板 (MB_ 前缀)
├── .gitignore
├── README.md
├── docs/
│   ├── TECHNICAL.md                # 本文件
│   └── adr/                        # 架构决策记录
│       ├── 000-w1-scope.md         # W1 交付范围 + 已知漂移
│       ├── 001-platform-summary-tentative.md  # PlatformSummary 试探性
│       ├── 002-ingestion-result-shape.md      # 删 IngestionResult, degradations 折入
│       ├── 003-schema-storage-decouple.md     # schema/SQL 解耦 + Draft 模式
│       ├── 004-chromadb-1x-upgrade.md         # chromadb 0.5→1.x
│       └── 005-structured-json-object-default.md  # LLM structured 默认 json_object
├── packages/
│   ├── shared/  (mb-shared)
│   │   ├── pyproject.toml
│   │   └── src/mb_shared/
│   │       ├── __init__.py
│   │       ├── config.py           # Settings + get_settings() + 云盘护栏
│   │       ├── ids.py              # blake3_short + make_*_id 5 个工厂
│   │       ├── logging.py          # setup_logging + _redact_sensitive_fields
│   │       └── embedding.py        # SiliconFlowEmbedding + token 上限 + cache
│   ├── core/    (mb-core)
│   │   ├── pyproject.toml
│   │   └── src/mb_core/
│   │       ├── __init__.py
│   │       ├── schemas.py          # 全部 Pydantic 数据契约 (永久基座)
│   │       ├── passes/__init__.py  # (空,Task 16-17 填)
│   │       └── ingest/__init__.py  # (空,Task 9-12 填)
│   ├── llm/     (mb-llm)
│   │   ├── pyproject.toml
│   │   └── src/mb_llm/
│   │       ├── __init__.py
│   │       ├── client.py           # LLMClient.complete/structured + LLMCallTrace
│   │       └── testing.py          # FakeLLM 测桩
│   ├── storage/ (mb-storage)       # (Task 12+ 填)
│   │   └── src/mb_storage/__init__.py
│   └── retrieval/ (mb-retrieval)   # (Task 21+ 填)
│       └── src/mb_retrieval/__init__.py
├── apps/web/                       # (Task 22+ Streamlit UI, 目前空目录树)
├── evals/, samples/, scripts/, tests/  # (逐步填, 详见 §6 开发进度)
```

---

## 3. 已交付模块 + 公共 API

### 3.1 `mb_core.schemas` (永久基座)

**导出 40+ 符号**, 分五类:

- **基础** (§5.1): `SpeakerInfo`, `SourceInfo`, `MeetingMeta`, `Provenance`,
  `PlatformSummary`, `Utterance`, `RawTranscript`, `Degradation`
- **Chunk 与 Pass 输出** (§5.2-§5.3): `Chunk`, `Participant`, `AgendaItem`,
  `Pass1ChunkDraft`, `Pass1Result`, `Decision`, `Commitment`, `CommitmentDraft`,
  `Pass2Result`, `Pass4Result`, `PipelineMeta`, `MeetingExtraction`
- **Retrieval 与 QA** (§5.4): `RetrievedChunk`, `SourceRef`, `Answer`, `AnswerDraft`
- **状态机** (§5.5): `StateTransition`

**通用**:
- `MBBaseModel`: 全类基类, `extra="forbid" + str_strip_whitespace + validate_assignment`
- `Lang: TypeAlias = Literal["zh","en","mixed"]`
- `DegradationCategory: TypeAlias = Literal[9 值]`
- `DecisionType: TypeAlias = Literal["technical","process","resource","product","other"]`
- `CommitmentState: TypeAlias = Literal["PENDING","DONE","MODIFIED","UNKNOWN"]`
- `StateTransitionTrigger: TypeAlias = Literal["RULE","LLM","MANUAL"]`

**ID typed-string aliases** (元素级 pattern 校验):
- `UtteranceId = Annotated[str, StringConstraints(pattern=UTTERANCE_ID_PATTERN)]`
- `ChunkId`, `DecisionId`, `CommitmentId` 同上

**关键 model_validator**:
- `RawTranscript._check_utterance_id_prefix`: 每条 utterance_id 前缀 = meeting_id + '#'
- `RawTranscript._check_empty_utterances_provenance`: 空 utterances → provenance 三字段全 0.0
- `Chunk._check_ids_and_level`: chunk_id[:16]==meeting_id + L1/L2 规则 + L2 text≤5000
- `Degradation._check_severity_matches_category`: category × severity 强制映射
- `MeetingExtraction._check_meeting_id_consistency`: meeting_id == pass1.meeting_id
- `StateTransition._check_llm_trigger_has_evidence`: LLM trigger 必留 evidence
- `Answer/AnswerDraft._check_sources_degraded_consistency`: sources 空 → degraded=True

### 3.2 `mb_shared.config`

```python
from mb_shared.config import Settings, get_settings

settings = get_settings()  # lru_cache 单例
# 字段: env / log_level / data_root / llm_provider / deepseek_* /
#      siliconflow_* / monthly_budget_usd / deepseek_use_json_schema_strict
```

- `env_file` 加载顺序 `(_PROJECT_ROOT/.env.demo, _PROJECT_ROOT/.env.local)`,
  local 覆盖 demo (pydantic-settings v2 语义)
- `data_root` 云盘同步护栏: OneDrive/坚果云/iCloud/Dropbox/Google Drive/百度/微云 拒绝

### 3.3 `mb_shared.ids`

```python
from mb_shared.ids import (
    blake3_short, make_meeting_id, make_utterance_id,
    make_chunk_id_l2, make_decision_id, make_commitment_id,
)

mid = make_meeting_id("canonical content")            # "a1b2c3d4e5f6g7h8"
uid = make_utterance_id(mid, seq=42)                  # "a1b2c3d4e5f6g7h8#00042"
cid = make_chunk_id_l2(mid, seq=3)                    # "a1b2c3d4e5f6g7h8#L2#00003"
did = make_decision_id(mid, seq=1)                    # "a1b2c3d4e5f6g7h8#dec#00001"
```

- seq 5-10 位 zero-pad, 上限 99_999_999
- blake3 (Python 库) `hexdigest(length=bytes)` API

### 3.4 `mb_shared.logging`

```python
from mb_shared.logging import setup_logging
setup_logging(settings)  # 或 setup_logging() 自动 get_settings()
```

- structlog 24.4 + stdlib logging 双路输出
- 文件: `{data_root}/logs/{env}/{date}.jsonl` (UTC date)
- 敏感字段 hash 脱敏 (INFO+ 级): text/content/quote/statement/action/answer_md/snippet/
  meeting_summary/reasoning/prompt/response (12 项白名单)
- DEBUG 级保留原文 (本地开发排障)
- **W1 已知限制** (docstring): 跨午夜不切换文件 / 仅顶层扫 / 仅正文类脱敏
  (人名 W1 不脱敏) / 测试用 monkeypatch data_root

### 3.5 `mb_shared.embedding`

```python
from mb_shared.embedding import SiliconFlowEmbedding, EmbeddingError

with SiliconFlowEmbedding(settings) as emb:
    vec = emb.embed_cached("测试文本")   # np.ndarray shape=(1024,) float32
    # 或 emb.embed(text) 不走 cache
```

- **Provider**: SiliconFlow API `/v1/embeddings` (OpenAI-compatible)
- **Model**: `BAAI/bge-m3` (default, 1024 维)
- **Token 上限护栏**: `_estimate_tokens > 7500` 走 `_split_and_mean_pool`
  (架构 §4.2 line 243-250), 拆分段数 > 20 fail-fast
- **Cache** (W1 stub): in-memory dict, key=blake3(text|model)[:16]; W2 迁 SQLite
  `embedding_cache` 表签名不变
- **CJK 覆盖**: CJK 主+ExtA + 假名 + 全角 + Hangul 韩文

### 3.6 `mb_llm.client`

```python
from mb_llm.client import LLMClient
from mb_core.schemas import Pass1Result

client = LLMClient(settings)

# 非结构化
resp = await client.complete(
    "hello", model=None, max_tokens=2000, pass_name="qa",
)
# resp.text, resp.usage, resp.finish_reason, resp.cost_usd, resp.latency_ms

# 结构化 (Pydantic 反哺重试)
pass1 = await client.structured(
    "请以 JSON 输出会议分段...", Pass1Result,
    pass_name="pass1", meeting_id=mid,
)
```

- **W1 唯一 provider**: DeepSeek (走 openai SDK + base_url), anthropic 阶段二
- **`complete()`**: tenacity 网络层重试 (429/5xx/连接错误 3 次, wait_exponential 1-10s)
- **`structured()`**: 默认走 `response_format={"type":"json_object"}` (ADR-005),
  json_schema strict 由 `settings.deepseek_use_json_schema_strict` 切换 (阶段二)
- **反哺重试**: Pydantic ValidationError 时错误消息注入 prompt 重跑, `max_retries=3`
- **记账**: 每次调用产 `LLMCallTrace` 到 structlog (无 PII 敏感字段)
- **Prompt 契约** (json_object 硬要求): prompt 必须含 `"JSON"` 字样, 否则 provider 400

### 3.7 `mb_llm.testing`

```python
from mb_llm.testing import FakeLLM
from mb_core.schemas import Pass1Result

fake = FakeLLM(
    complete_responses=["hello", "second"],
    structured_responses=[
        Pass1Result(...),      # 或 dict, 会走 schema.model_validate
    ],
)
resp = await fake.complete("hi")
assert fake.calls[0].mode == "complete"
```

- 接口与 LLMClient 逐参数对齐 (duck typing, 不继承)
- 零 provider SDK 依赖 (不 import openai/anthropic)
- 脚本响应顺序消费; 耗尽 raise IndexError

### 3.8 `mb_core.ingest.base` (Task 9, 永久基座 #2)

```python
from mb_core.ingest.base import IngestionAdapter, IngestionRejectedError
from mb_core.schemas import RawTranscript

# 实现协议 (显式继承或 duck typing 均可)
class MyAdapter:
    source_platform = "upload"

    def fetch(self) -> RawTranscript:
        # 无法解析 → raise IngestionRejectedError
        # 部分失败 → 记 degradations 后正常返回
        ...

isinstance(MyAdapter(), IngestionAdapter)  # True (runtime_checkable + duck typing)
```

- **Protocol**: `source_platform: str` (property) + `fetch() -> RawTranscript`
- **`runtime_checkable`**: 支持 `isinstance()` 检查
- **`IngestionRejectedError`**: adapter 无法解析时抛; Pipeline (Task 18) 层 catch 后
  记 degradation + UI 拒收
- **契约细节**: `fetch()` 返回的 `meeting_id = blake3(canonical)[:16]`; 每条 `utterance_id`
  前缀 = `meeting_id + '#'` (RawTranscript model_validator 兜底); `SourceInfo.platform ==
  self.source_platform`; `SourceInfo.fetched_at` 是 adapter 开始处理时刻 (UTC)

### 3.9 `mb_core.ingest.upload` (Task 10a-e + 12, W1 主 adapter)

```python
from mb_core.ingest.upload import UploadAdapter, detect_format, parse_srt, parse_txt, parse_json

# 端到端
adapter = UploadAdapter(raw_text=srt_content)
transcript = adapter.fetch()  # raise IngestionRejectedError 若 utterances 空/非文本 >30%

# 单独用 parser (纯函数, 用于测试)
detect_format(text)                         # -> "srt"|"vtt"|"txt"|"json"
parse_srt(srt_text, meeting_id="a1..h8")    # -> list[Utterance]
```

- **`detect_format`**: 启发式嗅探 (JSON parse / VTT WEBVTT / SRT "-->", + "," / TXT fallback)
- **`parse_srt`**: SRT 块解析 (含 BOM 剥离 + fail-fast meeting_id + 反序时间跳过 + 5 处 log.warning)
- **`parse_txt`**: 架构完整正则 (含可选时间戳前缀 + 允许 speaker 空格) + 延续行合并
- **`parse_json`**: 支持两种顶层结构 (`{utterances:[...]}` 或 `[...]`); 反序时间/bool 陷阱防御
- **`UploadAdapter.fetch()`**: 顶层组装:
  - BOM 幂等: `canonical = raw_text.lstrip(BOM)` → `meeting_id = make_meeting_id(canonical)`
  - **非文本字符 > 30% 拒收** (Task 12, 架构 §4.1 line 226)
  - **启发式语言检测** (Task 12, CJK ≥50%→zh / Latin ≥70%→en / else mixed; < 20 字 default "zh")
  - Provenance 反推 (timestamps 覆盖率 / speakers 非-unknown 比例 / text_confidence=1.0)
  - Degradations 反推 (`speaker_unknown_fallback` / `timestamp_missing`) + VTT fallback 追加 `parse_regex_failed`
  - metrics = `{"elapsed_ms": int}`

**W1 已知限制** (阶段二演化):
- VTT 识别但走 parse_txt fallback (阶段二加 parse_vtt)
- MeetingMeta.title / started_at 恒 None (JSON 顶层元字段 W1 不提取)
- 语言检测不区分日/韩/繁体 (都归 zh); 阶段二用 fasttext lid.176
- parse_* 跳过块只走 log.warning 不返 Degradation count (observability debt, W2 升签名)

### 3.10 `mb_core.ingest.mock` (Task 11, 测试/评测专用)

```python
from pathlib import Path
from mb_core.ingest.mock import MockAdapter

adapter = MockAdapter(fixture_path=Path("evals/datasets/golden_meetings/001/transcript.srt"))
transcript = adapter.fetch()  # SourceInfo.platform="mock", external_id=fixture 文件名
```

- 委托 `UploadAdapter(raw_text).fetch()` 保证 Mock 与生产解析行为一致
- `source_platform="mock"`, `external_id=fixture_path.name` (POSIX 正斜杠)
- 用 `model_copy(update=...)` 保持"model 视为冻结"约定

### 3.11 `mb_core.chunker` (Task 13-15, 两级 + 独白兜底)

```python
from mb_core.chunker import to_l1_chunks, to_l2_chunks, fallback_hard_split

# L1: 每 utterance 一个 chunk (精准溯源)
l1_chunks = to_l1_chunks(raw.utterances, raw.meeting_id)

# L2: 贪心切分, 300-600 字目标, 拖尾 1 条 overlap (检索主力)
l2_chunks = to_l2_chunks(raw.utterances, raw.meeting_id)

# 独白兜底: 按 800 token 硬切, 无 overlap
if len(set(u.speaker.display_name for u in raw.utterances)) == 1:
    l2_chunks = fallback_hard_split(raw.utterances, raw.meeting_id)
```

- **L1** (`to_l1_chunks`): 每 utterance → chunk_id=utterance_id, level="L1",
  chunk_source="l1_from_utterance", 一对一映射
- **L2** (`to_l2_chunks`): 贪心切分, 结束条件:
  - `max_utterances >= 8`
  - `time_gap > 120s`
  - `cur_chars >= target_min(300) 且 + next_chars > target_max(600)`
  - `cur_chars + next_chars + 1 > 5000` (hard_max, `+1` 预留 `\n` 分隔符)
  - 拖尾 overlap: 新 chunk 从上一 chunk 最后一条 utterance 开始
  - **不识别独白**: 独白输入正常产出多个 L2, Pipeline 层判独白后走 fallback
- **fallback_hard_split**: token-based 硬切 (max_tokens=800), 无 overlap;
  单 utterance 超 max_tokens 会被 log.warning 跳过 (L1 兜底)
- **`chunk_source` 语义**: to_l2_chunks 与 fallback_hard_split 都用 `"heuristic"`,
  W2 可扩 Literal 加 `heuristic_l2` / `heuristic_fallback` 区分
- **`_build_l2_chunk`**: 内部辅助函数被 to_l2_chunks + fallback_hard_split 共享,
  保证 chunk 字段一致 (chunk_id/level/utterance_ids/text/speakers/token_count)
- **fail-fast**: 所有函数都在顶部校验 `utterances[0].utterance_id.startswith(meeting_id + '#')`,
  防止 Pipeline 内部 mid 错配的隐蔽 bug
- **依赖**: `mb_shared.embedding.estimate_tokens` (公开 API, Task 13 时从 `_estimate_tokens`
  提升) + `mb_shared.ids.make_chunk_id_l2`

### 3.12 `mb_core.passes` (Task 16-17, LLM Pass 空壳)

```python
from mb_core.passes.pass1_segment import run_pass1
from mb_core.passes.pass2_extract import run_pass2
from mb_core.passes.pass4_summary import run_pass4

pass1 = await run_pass1(raw, llm, chunk_id_pool=pool, model=None)
for chunk in l2_chunks:
    p2 = await run_pass2(chunk, raw, llm, model=None)
pass4 = await run_pass4(raw, llm, model=None)
```

**共通设计**:
- 三 pass 都通过 `llm.structured(prompt, Schema, pass_name, meeting_id)` 主路径
- prompt 均含 "JSON" 字样 (ADR-005 json_object mode 硬要求)
- 40k char fail-fast (Pass1/Pass4 raw 输入; Pass2 单 chunk 5000 char)
- `llm: Any` duck typing 兼容 LLMClient / FakeLLM

**Pass1** (`run_pass1`, 单次): 输出 `Pass1Result` (含 `chunks: list[Pass1ChunkDraft]`
轻量边界, Pipeline 组装完整 Chunk); `chunk_id_pool` = Pipeline 预生成的 L2 chunk_id 池
(max(3, n_utterances//5) 个); prompt 要求 LLM 输出所有 required 字段。

**Pass2** (`run_pass2`, 每 L2 chunk 一次): 输出 `Pass2Result` (decisions +
commitments[list[CommitmentDraft]]); `chunk.level != "L2"` 或 `chunk.text > 5000`
→ ValueError; prompt 明说 `utterance_ids 必须来自本 chunk` (架构 §4.3 line 278)。

**Pass4** (`run_pass4`, 单次全局): 输出 `Pass4Result` (meeting_summary 300-2500 char
+ tldr 恰好 3 条); prompt 要求 500-800 字目标摘要。

### 3.13 `mb_core.pipeline` (Task 18, 顶层编排, W1 阶段 E 收官)

```python
from mb_core.pipeline import run_pipeline, PipelineOutput

output: PipelineOutput = await run_pipeline(raw_text, llm)
# output.extraction: MeetingExtraction (纯 LLM 输出)
# output.raw:        RawTranscript (adapter 归一化)
# output.l1_chunks:  list[Chunk] (L1, Storage 消费)
# output.l2_chunks:  list[Chunk] (L2, Storage 消费, chunk_source 视 pipeline 路径而定)
```

**数据流** (7 步):
1. `adapter.fetch()` (default UploadAdapter, 可传自定义 IngestionAdapter) → RawTranscript
2. `to_l1_chunks` → L1 chunks
3. **L2 分段决策**:
   - 独白 (unique speaker == 1) → `fallback_hard_split`
   - 多人 → Pass1 LLM → Pass1 组装 Chunk;
     confidence < 0.6 / Pass1 异常 / drafts 全 skip → `to_l2_chunks` 启发式兜底
4. `_assemble_l2_chunks_from_pass1`: 从 Pass1ChunkDraft 反查 raw.utterances 组装完整 Chunk
5. `_run_pass2_across_chunks`: 遍历 L2 chunks (串行), 合并 decisions + drafts;
   单 chunk 失败 skip + continue
6. `_run_pass4_safe`: 失败返 placeholder (meeting_summary 470 char 满足 schema)
7. 组装 MeetingExtraction + PipelineMeta → PipelineOutput

**关键决策** (双 agent review 收敛):
- **`PipelineOutput` dataclass**: run_pipeline 返值含 extraction + raw + l1/l2 chunks;
  MeetingExtraction 保留纯 LLM 输出语义, Storage 从 PipelineOutput 拿原始数据
- **兜底策略**: Pass4 placeholder ~470 char 满足 schema (双 agent 发现 critical bug:
  原 60 char 违反 min=300); Pipeline 尽量不 crash (除 Ingest 拒收 + raw 超上限)
- **CommitmentDraft → Commitment**: 由 Storage 层 (Task 21+) 自行
  `Commitment(**draft.model_dump())` 组装 (加 initial_state="PENDING")
- **Adapter DI**: `adapter: IngestionAdapter | None = None` 允许 caller 传 MockAdapter (评测)
  / 未来 WebhookAdapter
- **Task 31 时态上下文 (ADR-009)**: pipeline 新增 `_resolve_temporal_context(raw, pass1)`
  统一解出一个 `MeetingTemporalContext` (meeting_date / source / IANA 时区 / 原文表达式)。
  source `started_at` 优先于 Pass1 推断; Pass1 仅在确定性 Y-M-D parser 命中且表达式出现在
  转写中时才采纳; 无可信日期留 None, 不回退 `created_at`。默认会议时区 `Asia/Shanghai`
  (Settings 可配), 随会议持久化。**独白仍走 hard-split L2, 但会跑 Pass1 取时态元数据**。

**W1 已知限制** (阶段二演化):
- `cost_usd = 0.0` 硬编码 (W2 从 structlog trace 聚合)
- `total_char > 40000` fail-fast (W2 map-reduce 长会议分段并行)
- Pass2 串行 (架构 §4.3 line 267 prompt caching 复用, W2 可 `asyncio.gather` 提速)
- 无 progress_callback (W4 Streamlit UI 加)
- `model_used` 硬编码 "deepseek-chat" fallback (W2 从 llm/settings 拿)

### 3.14 `mb_storage.schema` (Task 21, W2 阶段第一步)

```python
from mb_storage.schema import open_database, close_database, DEFAULT_DB_FILENAME

conn = open_database(settings.data_root)   # 首次创建 或 打开已有
try:
    # 8 主表 + 4 FTS5 影子表已就绪, PRAGMA WAL/busy_timeout=5000/foreign_keys=ON
    conn.execute("INSERT INTO projects (id, name) VALUES (?, ?)", ("p1", "demo"))
    conn.commit()
finally:
    close_database(conn)  # PRAGMA wal_checkpoint(TRUNCATE) + close, Windows 长驻必须
```

- **8 主表** (架构 §4.4 line 297-307): projects / meetings / participants /
  utterances / decisions / commitments / state_transitions + 虚表 utterances_fts
- **7 列补齐架构漂移** (ADR-006): decisions.made_by/quote; commitments.
  supporting_utterance_ids/quote/confidence; state_transitions.confidence.
  Pydantic Decision/Commitment/StateTransition 的 required 字段现全有列可 map
- **5 处 CHECK 约束** (值集 100% 对齐 mb_core.schemas Literal): decision_type / current_state /
  from_state / to_state / trigger. 私有常量 `_COMMITMENT_STATES` 等承载, "改一处改两处"
- **5 处 FK ON DELETE SET NULL**: parent_decision_id / speaker_id / owner_participant_id /
  source_utterance_id / evidence_meeting_id (删单个 participant/证据 meeting 不阻塞)
- **CASCADE 到 meetings**: 删会议连带删 participants/utterances/decisions/commitments
- **decisions.parent_decision_id 自环 CHECK**: `parent_decision_id IS NULL OR != id`
- **PRAGMA** (架构 §4.4 line 341): journal_mode=WAL + busy_timeout=5000 + foreign_keys=ON
- **`open_database(data_root, *, filename, check_same_thread=False)`**:
  - 前置 SQLite 版本 >= 3.35 (FTS5 IF NOT EXISTS + 事务虚表), 否则 RuntimeError
  - `check_same_thread=False` 默认: Streamlit rerun 跨线程访问不 raise; 调用方负责
    threading.Lock 串行写入
  - `row_factory = sqlite3.Row` 默认 (Repository 层可覆盖)
  - 首次创建 vs 打开已有 分支 log.info
- **`initialize_schema(conn)`**: 显式 BEGIN/COMMIT/ROLLBACK 事务包裹 (stdlib sqlite3
  不为 DDL 隐式 BEGIN, `with conn:` 无事务语义), 任一 DDL 失败整体回滚
- **`close_database(conn)`**: `PRAGMA wal_checkpoint(TRUNCATE)` 后 close (checkpoint
  异常静默吞), 避免 Windows 上 -wal 文件残留 (删库/云同步失败)
- **Task 31 schema v1 -> v2 迁移 (ADR-009)**: `_SCHEMA_VERSION=2`, `migrate_schema(conn)`
  按 `PRAGMA user_version` 顺序补未跑迁移, 每步包在显式事务里 + `column_exists` 幂等保护;
  拒绝高于代码版本的 future schema。v1 新增 5 列: `meetings.meeting_date /
  meeting_date_source / meeting_timezone / meeting_date_expression` +
  `commitments.deadline_expression`; v2 新增 2 列: `meetings.meeting_summary /
  tldr_json` (Task 32 Pass4 持久化)。遗留行回填规则: 有 `started_at` -> 派生 calendar date
  + source='source_started_at'; 无则留 unknown, **绝不从 `created_at` 回填**。

**W2 已知限制** (演化):
- **不含** `embedding_cache` 表 (架构 line 339 明确要求独立 `cache.db`, 未来独立 Task)
- **不含** FTS5 sync triggers (需写入端配合, 下一 Task `sqlite_repo` 补 3 个
  AFTER INSERT/UPDATE/DELETE trigger 或手动 INSERT INTO utterances_fts)
- **不含** 索引 (retrieval query pattern 未落地, 早补易漂移, W3 起按 EXPLAIN QUERY PLAN 补)
- `tokenize='unicode61'` 对 CJK 按 codepoint 切, 单字查询命中过多 (W3 中期评估)
- `created_at` SQL 侧毫秒精度 vs Pydantic 微秒精度: 存-读后等值比较需 mapper 层截断到毫秒

### 3.15 `mb_storage.mappers` (Task 22, ADR-003 决策 2 落地)

```python
from mb_storage.mappers import (
    decision_to_row, row_to_decision,
    commitment_to_row, row_to_commitment,        # returns CommitmentWithState
    utterance_to_row, row_to_utterance,
    state_transition_to_row, row_to_state_transition,  # returns StateTransitionWithId
)

# Forward: Pydantic → dict (供 sqlite_repo 的 named-param INSERT)
row = decision_to_row(d, meeting_id=mid)
conn.execute("INSERT INTO decisions (id, meeting_id, content, ...) VALUES (:id, :meeting_id, :content, ...)", row)

# Reverse: sqlite3.Row 或 dict → Pydantic (无需 dict() 转换)
row = conn.execute("SELECT c.*, p.display_name AS owner_display_name FROM commitments c "
                   "LEFT JOIN participants p ON c.owner_participant_id=p.id WHERE c.id=?", (cid,)).fetchone()
result = row_to_commitment(row)  # CommitmentWithState(commitment=..., current_state=...)
# 向后兼容 tuple unpack: `c, state = row_to_commitment(row)` 也可
```

**8 个双向映射函数** (4 forward + 4 reverse) + 4 TypedDict + 2 NamedTuple:

- **`utterance_to_row / row_to_utterance`**: `start_ms↔start_ts`, `end_ms↔end_ts`;
  caller 提供 `meeting_id / speaker_id / seq`. Lossy: `speaker.confidence/normalized_id`
  / `text_original` / `lang` / `tags`
- **`decision_to_row / row_to_decision`**: `statement↔content` (ADR-003 决策 2);
  JSON: `made_by`, `supporting_utterance_ids`. 空串 `parent_decision_id` → None
- **`commitment_to_row / row_to_commitment`**: `action↔content`, `deadline↔due_date`;
  `utterance_ids[0]→source_utterance_id`, 全部 utterance_ids JSON→supporting_utterance_ids;
  返回 `CommitmentWithState(commitment, current_state)` NamedTuple
- **`state_transition_to_row / row_to_state_transition`**: id 由 caller 提供
  (架构漂移: Pydantic 无 id 字段), assert `#tr#` 简单格式; 返回
  `StateTransitionWithId(transition, id)` NamedTuple

**关键保护 (审查发现的 2 major)**:
- **owner 双向保护**: forward 时 `owner_participant_id=None` 且 `c.owner != "unknown"`
  raise ValueError (避免 owner 字符串静默丢失, round-trip 破坏); reverse 时
  `owner_participant_id!=None` 但 `owner_display_name=None` (JOIN 失败) raise
- **sqlite3.Row 直接支持**: `_get(row, key, default)` helper 兼容 `sqlite3.Row`
  (`.get()` 不存在) 和 `dict[str, Any]`; caller 无需 `dict(row)` 转换

**运行时校验**:
- `commitment_to_row.current_state` 用 `_COMMITMENT_STATES=frozenset(get_args(CommitmentState))`
  runtime raise (类型系统不 gate Literal, 避免 SQLite CHECK 才 crash)
- `state_transition_to_row.id` assert `#tr#` 格式
- `_dt_to_sql` naive datetime raise; `_sql_to_dt` naive → log.warning + 补 UTC

**datetime 精度契约**:
- SQL 侧毫秒 (`2026-07-20T10:30:00.123Z`), Pydantic 侧微秒
- `_dt_to_sql` 截断到毫秒对齐 SQLite `strftime('%f')` 语义 (非四舍五入)
- 涉及字段: `Commitment.deadline` / `StateTransition.transition_time`

**W2 已知限制** (演化):
- `mb_core.StateTransition` 无 id 字段是架构漂移, mapper 用 NamedTuple 弥补;
  未来加 `StateTransitionId` TypeAlias 时统一 (记 TECHNICAL.md §7.2)
- JSON TEXT 列查询困境 (`supporting_utterance_ids LIKE '%uid%'` 假阳性): W3+
  引入 `decisions_utterances` / `commitments_utterances` 独立 join 表 (ADR-006 预告)
- `Utterance.speaker_id=NULL` 三语义 (原文无 / SET NULL / adapter fallback) mapper 不区分,
  一律 `SpeakerInfo(display_name="unknown", confidence=0.0)`; 下游按 Repository 层
  上下文判定, 不依赖 confidence
- `seq_from_utterance_id` helper 推到 sqlite_repo 层 (需 max(seq)+1 fallback 上下文)

### 3.16 `mb_storage.sqlite_repo` (Task 23, W2 阶段第三步)

```python
from mb_storage.sqlite_repo import insert_meeting, MeetingAlreadyExistsError
from mb_storage.schema import open_database, close_database

conn = open_database(settings.data_root)
try:
    insert_meeting(conn, pipeline_output, project_id="proj_hotfix")  # None 亦可
except MeetingAlreadyExistsError as e:
    st.info(f"此转写已导入 (meeting_id={e.meeting_id}), 跳过重复处理")
finally:
    close_database(conn)
```

**顶层入口 `insert_meeting(conn, output, *, project_id=None)`** — 单事务写入完整
`PipelineOutput` 到 SQLite 6 张表 + FTS5 同步. 6 阶段:

1. `_ensure_project(conn, project_id)` — project_id=None 时跳过, 否则 INSERT OR IGNORE
2. `_insert_meeting_row` — meetings 一行 (title 从 Pass1, started_at 从 raw.meta,
   source 从 adapter.platform)
3. `_insert_participants` — 从所有 speaker.display_name 集合建 participants,
   返回 `{display_name → participant_id}` map ("unknown" 不建行)
4. `_insert_utterances_batch` — executemany INSERT utterances + `INSERT INTO
   utterances_fts SELECT rowid, text FROM utterances WHERE meeting_id=?` 同步 FTS5
5. `_insert_decisions` — mapper.decision_to_row + executemany
6. `_insert_commitments` — `Commitment(**draft.model_dump())` 组装 + `_resolve_or_create_owner`
   反查/新建 owner participant + mapper.commitment_to_row + executemany

**幂等契约** (架构 §5.1 line 25):
- SELECT-first check: meeting_id 已入库 → raise `MeetingAlreadyExistsError` (信号, 非错误)
- **多进程 race 保护**: `sqlite3.IntegrityError` catch 后再 SELECT, 若 meeting 确实存在
  改抛 MeetingAlreadyExistsError, 语义与单进程一致
- 不用 `INSERT OR IGNORE` on meetings: 幂等命中时应完全跳过下游子表插入, 避免
  meetings 跳过但 utterances 试图插入然后 FK 冲突

**事务契约**: 显式 `BEGIN → 6 阶段 → COMMIT / except → ROLLBACK`. Python stdlib
sqlite3 默认 `isolation_level=""` 只在 DML 前隐式 BEGIN, DDL 不触发, 显式事务
保证契约清晰. 任一子步骤失败整体 rollback, 无孤儿数据.

**FTS5 手动 sync**: `utterances_fts` 是 external-content 表 (schema.py DDL),
不复制文本. 本文件在 utterances INSERT 后立即
`INSERT INTO utterances_fts (rowid, text) SELECT rowid, text FROM utterances WHERE meeting_id=?`
一次性同步全 meeting utterances. **不用触发器**: 触发器一旦进 DDL, 修改 tokenizer /
增列时需 DROP+CREATE, 手动 sync 让 Repository 层完全控制 FTS5 生命周期; W3+ 若
写入路径变多再迁触发器.

**Participant 反查策略**:
- `_insert_participants` 从所有 utterance.speaker.display_name 集合预建 (map 用于
  utterance.speaker_id FK)
- `_resolve_or_create_owner` 单条 INSERT: LLM Commitment.owner 若与 speaker 名字
  不一致 (LLM 归并出的规范化名字), 补建一行 participant, 保证 commitments.owner_participant_id
  FK 有效
- W6 CommitmentTracker 起做别名/异名消解 (unified_person_id 补齐)

**入参验证**:
- `project_id=""` (含 whitespace-only) raise ValueError: 避免 Streamlit `st.text_input`
  默认值透传建立 phantom project 行
- `utterance_id` 后缀通过 `seq_from_utterance_id` parse: 若格式非法立即 ValueError

**Thread-safety**: 本函数不加锁. `schema.open_database(check_same_thread=False)` 允许
跨线程访问 conn, Streamlit 若 `st.cache_resource` 缓存 conn + 多 tab 并发,
**caller 必须** 外部 `threading.Lock` 串行化, 否则两个 BEGIN/COMMIT 交错会破坏事务
原子性 (SQLITE_BUSY 或部分数据丢失).

**契约 assert (模块加载时 fail-fast)**: `_assert_commitment_draft_contract` 校验
`CommitmentDraft.model_fields ⊂ Commitment.model_fields` 且 Commitment 独有字段皆有
default. 若未来 Commitment 加 required 无 default 字段, `import mb_storage.sqlite_repo`
立即 crash 而非 `insert_meeting` 调用时 crash, 便于 W6+ 定位.

**Observability**:
- start/done: `_log.info` 含 meeting_id + 计数 (utterances/speakers/decisions/commitments)
- rollback: `_log.error` 含 meeting_id + `type(exc).__name__` (不 exc_info,
  避免 traceback 里 SQL 参数 PII 泄露)
- race_hit: `_log.info` 记录 catch IntegrityError 后 改抛 MeetingAlreadyExistsError

**未来接口边界 (已由 ADR-007 修正)**:
- 架构 §4.4 line 331-337 原写 SQLite → Chroma staging → rename；Task 26 证实 rename
  不是 merge，不能 promote 到已存在的 singleton `mb_chunks`
- `sqlite_repo.insert_meeting()` 继续只做 SQLite；Task 27 用独立 `saga.py` 编排两个
  repository primitive，不给本函数塞 `chroma_repo` kwarg
- stable-main record-level upsert + durable status/compensation/reconcile 由 Task 27/28 决定

**W2 已知限制**:
- **不含** 查询函数 (SELECT / list_meetings / get_commitment_by_id) — 下一 Task
- **不含** UPDATE / DELETE (state_transitions 追加 + commitments.current_state 更新) — W6
- **不含** Chroma 联动 — ADR-004 spike 后独立 Task
- **不含** state_transitions 写入 (无 pipeline 直接产物, W6 CommitmentTracker 时才用)
- FTS5 `tokenize='unicode61'` 对 CJK 按 codepoint 切, 单字查询命中过多 (W3 中期评估
  jieba tokenizer)
- **附带升级 mappers.py**: `_dt_to_sql/_sql_to_dt` 提升为公共 `dt_to_sql/sql_to_dt`
  (保留 backward-compat alias), sqlite_repo 顶层 import.

**Task 31-35 增量** (sqlite_repo 持续扩展, 见 §3.17 查询路径 + §3.22 tracker):
- **Pass4 持久化 (Task 32)**: `insert_meeting` 现写入 `meetings.meeting_summary` +
  `tldr_json` (从 `ext.pass4`), `MeetingRecord` 投影 `meeting_summary: str | None` +
  `tldr: tuple[str, ...]`。
- **`delete_meeting(conn, meeting_id)` (Task 33)**: 级联删 meetings + 所有子表
  (participants/utterances/decisions/commitments/state_transitions) + FTS5;
  recovery service 用它 + `delete_chunks_by_meeting` 做 stuck 会议重置。
- **`compare_and_set_meeting_status(conn, meeting_id, expected, new)` (Task 27/31)**:
  durable status CAS, tracker / saga 共用。
- **`append_state_transition(conn, st, *, transition_id, new_state)` (Task 35)**:
  追加 state_transitions 行 + 同事务更新 `commitments.current_state` (RULE/LLM trigger 通用)。
- **`list_open_commitments(conn, *, project_id=None)` / `get_transitions_for_commitment`**
  (Task 35): tracker 输入端 + 历史查询。
- **`list_projects(conn) -> list[ProjectRecord]` (Task 38)**: 项目可见性查询。LEFT JOIN
  meetings 只统计 `status='ready'` (业务可见; ingested/failed 不计数); 空项目 (0 会议)
  也返回; 按 `created_at DESC` 排序 (最新在前)。`ProjectRecord(id/name/meeting_count/
  created_at)` frozen slots dataclass, name 目前默认 = id (Task 23 `_ensure_project`)。
- **`copy_meeting_to_project(conn, source_meeting_id, target_project_id) -> str` (Task 39)**:
  会议复制到其他项目 (不动 schema 主键, ADR-010 Superseded 方案)。读源会议全量 +
  SQL `REPLACE(old_mid, new_mid)` 换所有 ID 前缀 (utterance/decision/commitment/
  participant + 内部引用) + 插入新 project_id 下 + status 直接 ready + FTS5 sync。
  新 meeting_id = `make_meeting_id(utterances 文本拼接 + target_project)` (与真实重导
  canonical 可能不同, 但副本独立 + 同源同 target 幂等)。单事务, 失败 rollback +
  `MeetingCopyError`。源需 ready。Chroma 向量复制由 `chroma_repo.copy_chunks_by_meeting` 负责。

### 3.17 `mb_storage.sqlite_repo` 查询路径 (Task 24)

**只读返回类型**:
- `MeetingRecord(frozen=True, slots=True)`: meetings 持久化元数据投影；不冒充
  RawTranscript 或 MeetingExtraction
- `UtteranceSearchHit`: `Utterance + meeting_id/title + seq + bm25_score`；FTS5 BM25
  原始值越小越相关
- `DecisionAncestor`: `Decision + depth`；depth=1 是直接 parent

**公开查询 API**:
- `get_meeting(conn, meeting_id) -> MeetingRecord | None`
- `list_meetings(conn, *, project_id=None, limit=50, offset=0)`：project_id=None
  表示不过滤；`julianday(COALESCE(started_at, created_at)) DESC, id DESC`，正确统一
  Z 与带 offset ISO 时间并稳定分页
- `get_utterances_by_meeting`：JOIN participant，按 seq/id 稳定升序
- `get_decisions_by_meeting`：经 `row_to_decision` hydrate
- `get_commitments_by_meeting`：JOIN owner，返回 `CommitmentWithState`
- `search_utterances`：FTS5 MATCH + BM25，可按 meeting_id 过滤；排序
  `bm25, meeting_id, seq, id` 全序；query 最长 1000 字符
- `get_decision_ancestors`：recursive CTE，最近 parent→最远 ancestor；path 防长环；
  max_depth 1..1000

**连接兼容**:
- `_execute_row/_execute_rows` 使用 cursor-local `row_factory=sqlite3.Row`
- 兼容 `open_database()` 和普通 `sqlite3.connect()`；不修改 conn.row_factory
- 查询函数不 commit/rollback、不管理 connection 生命周期

**参数护栏**:
- `_validate_int` 显式拒绝 bool/float；limit 1..500、offset 0..2^63-1、
  max_depth 1..1000
- FTS query 空白/超过 1000 字符前置 ValueError；非法高级 MATCH 语法原样抛
  sqlite3.OperationalError，由 UI 转友好提示

**Concurrency 契约补强**:
- WAL 只隔离不同 connection，不隔离同一 connection 的未提交事务
- 同一 connection 的所有读写必须共用同一把 `threading.RLock`，否则读线程可能看到
  meetings 已插入但 utterances 尚未插入的半成品
- 推荐 Streamlit 缓存 `(conn, RLock)`，或每 session 独立 connection、仅共享 DB 路径

**验证**:
- 会议详情/项目过滤/分页、四类 hydrate、FTS5 全局+meeting 过滤、BM25、非法语法、
  决策祖先/深度限制/长环防护均通过
- 普通 tuple connection、跨时区排序、bool/float/超 int64 参数、FTS 长度上限专项通过
- 3 轮审查：首轮 1 major + 5 minor，全部修复；收敛 ALL_FIXED，无新 findings

### 3.18 `mb_storage.chroma_repo` (Task 26, ADR-007)

**公开 API**:

- `open_chroma_repo(data_root)` / `close_chroma_repo(repo)`: 固定打开
  `{data_root}/chroma` 的 cosine `mb_chunks`; `embedding_function=None`; close 幂等释放
  shared System ref 与 Windows SQLite 文件锁
- `upsert_chunks(repo, output, embeddings, embedder_version, project_id=None)`: 接收预计算
  embedding map, 全量校验后 record-level upsert；不在 storage 内调 SiliconFlow
- `query_chunks`: 单向量 dense query；强制 embedder_version 隔离；多条件显式 `$and`
- `get_chunks` / `get_chunk_ids`: typed hydrate + filter + 1..500 分页
- `count_chunks`; `delete_chunks_by_ids` (operation-scoped primitive);
  `delete_chunks_by_meeting` (显式破坏性 primitive)
- `copy_chunks_by_meeting(repo, source_meeting_id, new_meeting_id, new_project_id) -> int`
  (Task 39): 读源 meeting chunks (含 embeddings) -> chunk_id 换前缀 + metadata.meeting_id
  换新 + 向量值不变 upsert。不调 SiliconFlow。与 sqlite_repo.copy_meeting_to_project 配对。

**项目自有返回类型**: `ChunkMetadata` / `StoredChunk` / `DenseChunkHit` frozen slots
dataclass；不直接返回 `RetrievedChunk`（后者还需 SQLite meeting title/date 与 hybrid 分数）。
Chroma 可选列、列长错位、ID/metadata meeting/level/seq 交叉不一致统一抛
`ChromaResultError`，不允许 `zip` 静默截断。

**Metadata contract**:

- unknown project 以私有 sentinel 存储、hydrate 回 None；unknown meeting time 明确写 0
- L2 speaker 固化取 `Chunk.speakers[0]`; topic 暂保留 `topic_labels_csv`
- decision/commitment flags 用 chunk utterance IDs 与 Pass2 citations 交集计算
- 每次写/查显式 embedder_version；不持久化当前 schema 不存在的 `L2_summary`

**写入护栏**:

- PipelineOutput 的 extraction/raw meeting、L1↔raw、L2 派生 text/speaker/time/citations 一致性
- embedding key 等集、同维、非空、非 bool real scalar；按 Chroma 实际 float32 表示拒绝
  overflow、逐分量 underflow、NaN/Inf 和零向量
- 全量验证完成后才按 500 条批次 `upsert`; 多批中段失败的补偿留给 Task 27/28
- 不记录正文或向量，只记录 meeting_id 和计数

**顺带完成 W2 provenance validator**:

- Pass1 draft 只要含任一 raw 不存在的 utterance ID 就整 draft 跳过，不再静默保留幽灵引用
- Pass2 每个 Decision/CommitmentDraft 的 entity ID 必须属于当前 meeting，citations 必须是当前
  L2 chunk 的子集；违反时走 Pipeline 单 chunk 降级路径
- Pipeline latency 不再 round 到 3 位后写 0.0，保留真实正值

**边界**: staging、rename/promote、SQLite 双写顺序、补偿权威、reconcile 均未进入本模块；
ADR-007 说明 rename 不是 merge，Task 27 必须基于稳定 collection 重新设计 saga。

**验证**: 39/39 pytest 全绿；Task 26 目标文件 Ruff 全绿；`chroma_repo.py` focused mypy
(`--follow-untyped-imports`) 全绿；4 轮对抗/收敛审查最终无 critical/major。

### 3.19 `mb_storage.saga` (Task 27, ADR-008)

**公开 API**:
- `persist_meeting(conn, chroma, output, *, embeddings, embedder_version, project_id=None)`
- `PersistMeetingResult`: `created | already_ready` + 最终 `ready` + upsert 数
- typed errors: `MeetingRecoveryRequiredError` / `PersistenceConflictError` /
  `PersistenceFailedError`

**durable 状态机**:
- `ingested`: SQLite 已完整提交，Chroma 可能 zero/partial/complete，业务读不可见
- `ready`: Chroma 写入完成且 SQLite CAS 确认，业务读可见
- `failed`: 本次持久化失败，Chroma records 不具业务权威
- 只允许 `ingested → ready|failed`; `ready` duplicate 幂等返回，`ingested/failed`
  必须先由 Task 28 reconcile

**防 TOCTOU**:
- `chroma_repo.prepare_chunk_upsert()` 在 SQLite commit 前把 IDs/vectors/metadata/documents
  全部冻结为不可变 `PreparedChunkUpsert`
- `upsert_prepared_chunks()` 只消费该 snapshot，不二次读取 caller-owned iterable 或
  `PipelineOutput` 的可变 list

**补偿协议**:
- Chroma 普通异常后先 CAS `ingested → failed`；只有重读确认 durable `failed` 才删除
- 补偿只删 prepared request 的精确 IDs，不用 meeting-wide delete，不误伤其他会议
- finalize commit 后抛错会重读状态；读到 `ready` 视为成功，未知状态 fail-closed 不删除
- `BaseException` 不转换成普通失败；SQLite transaction cleanup 用 `BaseException` rollback
  后立即 re-raise，留下可恢复的 `ingested` 中间态

**读可见性**:
- `list_meetings` 默认只列 `ready`，可用 `statuses=` 显式看 ingest history
- FTS 和 by-meeting hydrate 默认只读 `ready`; reconcile 诊断可显式 `include_non_ready=True`
- `get_meeting` 仍可读取任意状态

**验证**: 新增 `tests/storage/test_saga.py` 15 项（真实 SQLite + PersistentClient + 4D vectors）;
覆盖 happy/preflight/duplicate/project conflict/recovery-required/partial write compensation/
compensation failure/BaseException/finalize ambiguous commit/status CAS/read visibility/PII-safe logs。
全仓 54/54 pytest、Task 27 目标 Ruff、focused mypy、VS Code diagnostics 全绿。
双 agent 对抗审查发现并修复：mutable input 二次读取 TOCTOU、hydrate 非 ready 泄露、
prepared payload 内部 list 可变、补偿日志级别；Task 28 接手启动期 reconcile。

### 3.20 `mb_storage.reconcile` (Task 28)

**公开 API**:
- `reconcile_meeting(conn, chroma, meeting_id, *, dry_run=False)`：单场恢复
- `reconcile_all(conn, chroma, *, dry_run=False)`：分页扫描全部 `ingested/failed`
- `ReconcileResult(scanned, chroma_cleaned, errors, dry_run)`：不可变摘要，可累加

**保守恢复策略**:
- `ingested + zero Chroma`：不操作，保留可诊断/可重试的 SQLite 事实
- `ingested + any Chroma`：meeting-wide 删除所有 records，状态保持 ingested
- `failed + zero Chroma`：不操作，保持 failed
- `failed + any Chroma`：meeting-wide 删除所有 records，状态保持 failed
- `ready`/missing：跳过，不扫描、不修改

**为什么不自动提升 ready**:
Task 27 没有把 expected chunk manifest 持久化到 SQLite，因此进程崩溃后无法证明 Chroma
records 是完整集合还是多批写入的前缀。Task 28 只做 fail-closed cleanup，不猜测完整度，
不执行 `ingested→ready`。用户可在上层显式决定删除/重试。

**并发契约**:
仅在 exclusive startup/reconciliation ownership 下运行，或持有与 `persist_meeting`
相同的进程级锁。模块不自建 lease，也不与活跃 ingest 并发。所有日志只含 meeting_id、
status、计数和异常类型，不含正文/vector/异常消息。

**验证**: `tests/storage/test_reconcile.py` 11 项真实双库测试覆盖 zero/partial/complete、
failed、dry-run、ready/missing skip、batch scan、error isolation、type guard；与 Task 27/26
合跑 50/50，通过全量 storage+pipeline 65/65。目标 Ruff + focused mypy + diff check 全绿。

### 3.21 `mb_retrieval.hybrid` (Task 29, W3 Retrieval)

```python
from mb_retrieval.hybrid import hybrid_retrieve

hits: list[RetrievedChunk] = hybrid_retrieve(
    query="谁负责对接飞书 API",
    chroma=chroma, conn=conn,
    query_embedding=vec.tolist(),      # 调用方预计算
    embedder_version=settings.siliconflow_embed_model,
    project_id=None, k=8,
)
```

- **双通道 L1 对齐**: Chroma dense top-50 L1 + jieba-tokenized FTS5 BM25 top-50 L1, 都在 L1
  粒度 (避免 L2 mapping 无 manifest 问题)
- **融合**: 等权 RRF (k=60) -> 30 天半衰期 time decay -> top-8 `RetrievedChunk`
- **降级**: 稀疏通道 FTS5 异常 (含 1000 字符溢出) 静默降级为仅密集通道
- **时态 (ADR-009)**: `RetrievedChunk.meeting_date` 改 nullable; 未知日期用中性 time weight 1.0,
  不伪造具体日期; SQLite 是展示/新鲜度的权威, Chroma `meeting_started_at_ts` 仅为 legacy
  exact-source 时间戳/sentinel, 不覆盖 SQLite

### 3.22 `mb_retrieval.commitment_tracker` (Task 35, W5 Tracker, ADR-009 / 架构 §5.5)

```python
from mb_retrieval.commitment_tracker import run_commitment_tracker, run_due_date_scan

# LLM trigger: 新会议导入后, 把 open commitments 配对新会议 chunk
transitions = await run_commitment_tracker(conn, chroma, chunks, meeting_id, llm, project_id=pid)
# RULE trigger: 扫超期 PENDING -> UNKNOWN
expired = run_due_date_scan(conn)
```

- **`run_commitment_tracker`**: 先 `list_open_commitments` 取未完成承诺, 构建 prompt 列出
  open commitments + 新会议 chunks, LLM `structured(_TrackerOutput)` 输出
  `objects: [{commitment_id, new_state, evidence_chunk_id, reasoning, confidence}]`。
  - **幻觉护栏**: `commitment_id` 不在 open 集合 / `evidence_chunk_id` 不在新会议 chunk 集合
    -> 跳过 + log.warning; `new_state` 非 4 态合法值 -> 跳过; `new_state == current_state` -> 无变化跳过
  - **trigger 判定**: DONE/MODIFIED -> `LLM`; (UNKNOWN via due-date 走 RULE)
  - LLM 异常 -> 返回 `[]` (不 crash)
- **`run_due_date_scan`**: RULE trigger, 扫 `deadline < now` 的 PENDING -> UNKNOWN
  (confidence=0.8, evidence=None, reasoning 含截止日期)
- **落库**: 两条路径都调 `append_state_transition(conn, st, *, transition_id, new_state)`,
  同事务追加 state_transitions 行 + 更新 `commitments.current_state`; transition_id 用
  `make_transition_id(commitment_id, seq)` (mb_shared.ids)
- **已挂 ingest (Task 37)**: `apps/web/services/ingest.py` 在 `persist_meeting` 成功且
  `disposition=="created"` 后, 于 `with lock` 内 `asyncio.run` 调 `run_commitment_tracker`,
  传 `output.l2_chunks` + `meeting_id` + `project_id` (只配对同项目 open commitments)。
  对称 `pipeline_runner`: 默认新建独立 `LLMClient` + `aclose`; 注入 `tracker_runner` (测试)
  时跳过 LLMClient, 零真实 API。`already_ready` 幂等命中不重复跑 (避免重复 StateTransition)。
  **tracker 失败不阻断 ingest** (persist 已成功=业务成功), 仅 `_log.warning`。
- **`run_due_date_scan` 未挂**: 时间驱动 (超期), 不是事件驱动 (新会议导入), 不该在每次 ingest
  跑。留作后续 schedule 任务 (cron / 启动时扫)。

### 3.23 `apps.web.services` + pages (Task 30 基座 + Task 33/34/36 扩展, W3-W5 前端)

**应用边界**: pages 只 import `apps.web.services` facade (`tests/web/test_page_imports.py`
AST 强制); services 聚合 pipeline/embedding/saga/query/tracker/recovery。

- **`lifecycle.init_resources()`**: `@st.cache_resource` 缓存 `ResourceContext`
  (conn + chroma + emb + settings + shared `threading.RLock`); `ExitStack` 保证 partial
  startup 释放; startup reconcile error 向侧边栏暴露
- **`ingest.run_ingest_pipeline()`**: 后台线程串行 pipeline -> embeddings (16 条/批) ->
  saga `persist_meeting`; 每 ingest 独立 `LLMClient` + event loop + `finally aclose()`;
  progress 经 `queue.Queue[IngressProgress]` 推送。**created 后自动跑 CommitmentTracker**
  (Task 37, 见 §3.22); 失败不阻断; `tracker_runner` 可注入 (测试零真实 API)
- **`meetings`**: `list_ready_meetings` (status=ready, **支持 project_id 过滤**) /
  `list_stuck_meetings` (ingested/failed, 供 recovery) / `get_meeting_detail` (聚合
  utterances + decisions + commitments + Pass4 meeting_summary + tldr, 仅 ready) /
  `list_all_commitments` (**支持 project_id 过滤**, 按状态分组供看板)
- **`qa.ask_question()`**: `hybrid_retrieve` -> LLM `AnswerDraft` 生成 -> **CitationEnforcer**
  (`_enforce_citations` 校验每条 source.chunk_id 必须在检索上下文, 不在即幻觉 -> 重试最多
  2 轮, 把错误注入 prompt 重跑; 仍失败 -> degraded Answer); 空语料库/空输入走降级分支
- **`recovery.reset_meeting()`**: 删 stuck (ingested/failed) 会议 (SQLite `delete_meeting`
  级联 + Chroma `delete_chunks_by_meeting`), **拒绝 ready 会议**; 供 list 页 reset 按钮
- **Pages** (5 个, 全部支持 project filter): `1_ingest` (粘贴/上传 + 隐私 consent +
  进度 + recovery 提示 + **project selectbox: 选已有/新建/不归属**) /
  `2_meeting_list` (**顶部项目概览区卡片 grid + 点击联动 sidebar selectbox** + ready 列表
  + stuck-meeting recovery 区, reset 按钮) /
  `3_meeting_detail` (transcript/decisions/commitments tabs + 底部 Pass4 全局摘要 + **「复制到其他项目」expander**) /
  `4_qa` (chat 风格跨会议 QA, sidebar project filter, 引用 popover, 调试 expander) /
  `5_kanban` (4 列看板 PENDING/DONE/MODIFIED/UNKNOWN + metric 行, sidebar project filter)

### 3.24 矛盾检测 + 决策路径 (Step 1-6, ADR-012)

```python
from mb_retrieval.contradiction_detector import run_contradiction_detector

# 新会议导入后, 把新会议决策/承诺与项目内已有实体配对, LLM 判定矛盾
contradictions = await run_contradiction_detector(conn, chunks, meeting_id, llm, project_id=pid)
```

跨会议一致性分析 (竞品调研里「矛盾检测 / 决策路径」差异化卖点)。**增量配对** (非 prompt
规格书里的一次性全量分析, ADR-012 §1): 只把「新会议实体」与「项目内已有实体」配对,
镜像 `run_commitment_tracker`。

- **schema (Step 1)**: `mb_core.schemas` 加 `Contradiction` / `ContradictionDraft` + 5 别名
  (`ContradictionType` 4 值 / `ContradictionSeverity` / `ContradictionStatus` /
  `ContradictionEntityKind` / `ContradictionId`)。MVP 只产出 `decision_reversal` +
  `commitment_conflict`; `factual_contradiction` / `stance_drift` 留阶段 B (时序事实层),
  枚举 4 值一次写全避免后续迁移。`mb_shared.ids` 加 `make_contradiction_id`
  (blake3(type+a+b+detected_meeting_id)[:16], 幂等去重键, 不含 severity)。
- **storage (Step 2)**: `contradictions` 第 9 张表 (4 组 CHECK 枚举 + FK: detected_meeting_id
  →meetings CASCADE / project_id→projects SET NULL / entity_id_a/b + evidence_chunk_id
  软引用无 FK)。mapper 薄透传 (reasoning NULL→"")。5 个 repo 函数: `insert_contradiction`
  (`ON CONFLICT(id) DO NOTHING` 只针对 id 幂等, **不吞 FK/CHECK 违反**)、
  `list_contradictions` / `set_contradiction_status` / `list_decisions_by_project` /
  `set_decision_parent` (DDL CHECK 防 self-loop)。
- **detector (Step 3)**: `run_contradiction_detector` —— 读已有实体 (**排除新会议自己的
  实体**, id 前缀 == meeting_id) × 新会议实体 → prompt (含 JSON, ADR-005) → LLM
  structured → 幻觉护栏 (entity_id 按 kind 校验存在性 / evidence_chunk_id 真实性 /
  MVP 范围 / type↔kind 一致) → 幂等落库。`decision_reversal` 副作用 `set_decision_parent`
  (UPDATE 幂等, **不管 inserted 与否都执行** 自愈瞬时失败父链; 同次检测内多反转覆盖
  log.warning)。`project_id=None` 早退 (矛盾检测是「项目内」语义)。
- **接线 (Step 4)**: ingest created 后调 detector (`contradiction_runner` 注入, 失败
  不阻断); lifecycle 启动调 `run_due_date_scan` (超期 PENDING→UNKNOWN, 失败吞掉)。
- **可视化 (Step 5)**: `apps.web.services.meetings` 加 `list_contradictions` /
  `list_decision_paths` / `set_contradiction_status` facade; 新建 `7_contradictions.py`
  页 (矛盾列表 + 决策路径两 tab, 只 import apps.web.services)。

**已知限制**: `copy_meeting_to_project` 不复制跨会议矛盾 (副本无矛盾/决策路径);
existing 实体列表无上限 (大项目超 context 静默 no-op, 待加 cap)。

### 3.25 时序事实层 (Step 1-6, ADR-013)

```python
from mb_retrieval.fact_extractor import run_fact_extractor

# 新会议导入后, 从决策/承诺里抽「可量化/可变更的事实」落 facts 表, 并做规则对账
facts = await run_fact_extractor(conn, meeting_id, llm, project_id=pid)
```

阶段 B: 回答「目标人群 7 月 Z 世代、8 月改 25-35 岁, 是哪次会议定的」这类**事实级**问题。
借 graphiti 的「有效区间 + 冲突作废」范式落在 SQLite 上, **不引 Neo4j**。补齐阶段 A 没做的
`factual_contradiction` / `stance_drift` 两类矛盾 (纯规则, 无 LLM)。

- **schema (Step 1)**: `Fact` / `FactDraft` / `FactId` (entity=领域 / attribute=维度 / value=取值,
  自由文本无枚举 CHECK); `make_fact_id` = blake3(entity+attribute+value+source_meeting_id)[:16]。
- **storage (Step 2)**: `facts` 第 10 张表 (**无 project_id 列**, ADR-013 D7; 仅 confidence 一条
  0..1 CHECK); mapper date↔ISO TEXT; 3 repo 函数 (`insert_fact` `ON CONFLICT(id)` 幂等 /
  `list_facts` JOIN meetings 过滤 project+ready / `close_fact` 作废旧事实保留审计)。
- **extractor (Step 3)**: `run_fact_extractor` 从 decisions/commitments 抽事实 (LLM, 无需 chunks)
  + 纯规则: `_reconcile_facts` (关旧事实 valid_to + 落 `stance_drift`) /
  `_detect_fact_contradictions` (半开区间 [valid_from, valid_to) 重叠 → `factual_contradiction`)。
  `valid_from` 用 meeting_date (非 created_at, ADR-013 D3); 未知 → NULL → 不参与区间检测。
- **接线 (Step 4)**: ingest created 后调 extractor (`fact_extractor_runner` 注入, 失败不阻断)。
- **可视化 (Step 5)**: `list_facts` facade + `8_facts.py` 页 (按 (entity, attribute) 分组渲染
  value 演化时间线); 第 7 页天然能渲染 fact 类矛盾 (阶段 A 已预留类型标签/entity_kind)。

**已知限制**: facts 不参与 `copy_meeting_to_project`; `Fact.quote` 未做 substring 护栏 (LLM
可能产出不可回溯的引用); value 仅 strip 不 casefold (措辞变化会产生假矛盾, ADR-013 D6)。

---

## 4. 关键契约

### 4.1 永久基座三件 (阶段二不重写)

1. **`RawTranscript / Utterance / Chunk / MeetingExtraction`** 四个 schema
   (架构 §3 line 30-35 声明)
2. **`IngestionAdapter` Protocol** (Task 9 落地, `fetch() -> RawTranscript` 签名不变)
3. **`LLMClient.complete/structured` 方法签名** (内部实现可换 provider,
   签名不变)

### 4.2 ID 命名空间 pattern

| 类型 | pattern | 示例 |
|---|---|---|
| `meeting_id` | `^[a-f0-9]{16}$` | `a1b2c3d4e5f6g7h8` |
| `utterance_id` | `^[a-f0-9]{16}#\d{5,10}$` | `a1b2c3d4e5f6g7h8#00042` |
| `chunk_id` (L1) | 同 utterance_id | `a1b2c3d4e5f6g7h8#00042` |
| `chunk_id` (L2) | `^[a-f0-9]{16}#L2#\d{5,10}$` | `a1b2c3d4e5f6g7h8#L2#00003` |
| `decision_id` | `^[a-f0-9]{16}#dec#\d{5,10}$` | `a1b2c3d4e5f6g7h8#dec#00001` |
| `commitment_id` | `^[a-f0-9]{16}#com#\d{5,10}$` | `a1b2c3d4e5f6g7h8#com#00001` |

seq 一律 5 位 zero-pad, 5-10 位十进制 (上限 99_999_999)。

### 4.3 环境变量契约 (MB_ 前缀, `.env.example` 冻结)

- `MB_ENV` = local | demo (default local)
- `MB_LOG_LEVEL` = DEBUG | INFO | WARN | ERROR (default INFO)
- `MB_DATA_ROOT` = `D:\meetingbridge-data` (default, 云盘护栏拒绝)
- `MB_LLM_PROVIDER` = deepseek | openai | anthropic (default deepseek, W1 仅 deepseek)
- `MB_DEEPSEEK_API_KEY` / `MB_DEEPSEEK_BASE_URL` / `MB_DEEPSEEK_MODEL`
- `MB_DEEPSEEK_USE_JSON_SCHEMA_STRICT` = false (default; W1 走 json_object)
- `MB_EMBEDDING_PROVIDER` = siliconflow | bge_local (default siliconflow)
- `MB_SILICONFLOW_API_KEY` / `MB_SILICONFLOW_BASE_URL` / `MB_SILICONFLOW_EMBED_MODEL`
- `MB_MONTHLY_BUDGET_USD` = 20.0 (default)

### 4.4 依赖版本 (Task 5 钉版, 全部有 `<upper` 上界)

| 包 | 版本 | 位于 |
|---|---|---|
| streamlit | `>=1.40,<2.0` | root |
| pydantic | `>=2.7,<3.0` | core / llm / shared |
| pydantic-settings | `>=2.5,<3.0` | shared |
| structlog | `>=24.4,<26.0` | shared |
| openai | `>=1.40,<2.0` | llm |
| tenacity | `>=9.0,<10.0` | llm |
| chromadb | `>=1.0,<2.0` | storage (ADR-004 升级) |
| blake3 | `>=1.0,<2.0` | shared |
| httpx | `>=0.27,<1.0` | shared |
| numpy | `>=2.0,<3.0` | shared |
| pytest / pytest-asyncio / ruff / mypy | dev group | root |

`requires-python = ">=3.11,<3.14"` (chromadb 1.x Windows wheel 覆盖到 3.13)

### 4.5 ADR 索引

| ADR | 标题 | 状态 |
|---|---|---|
| 000 | W1 Task 0 交付范围与已知漂移 | Accepted |
| 001 | PlatformSummary schema 试探性 | Accepted (tentative) |
| 002 | Degradation 内嵌 RawTranscript, 删 IngestionResult | Accepted (取代 v1) |
| 003 | schema/SQL 字段名解耦 + Pass1 用 Draft | Accepted |
| 004 | chromadb 从 0.5 升级到 1.x | Accepted |
| 005 | structured() 默认 json_object 不走 strict | Accepted |
| 006 | mb_storage.schema DDL 补齐架构 §4.4 与 Pydantic schema 漂移 (7 列 + 5 CHECK + 5 FK SET NULL) | Accepted |
| 007 | Chroma 稳定单 collection 与 Saga 边界 (rename 非 merge) | Accepted |
| 008 | Durable Storage Saga — 状态、补偿与崩溃语义 | Accepted |

| 009 | Temporal semantics + SQLite migration (时态 taxonomy + schema v1->v2 + Pass1Result.meeting_date frozen-schema 变更授权) | Accepted |
| 010 | 会议复制 + Composite PK 被取代 (copy scheme, Task 39) | Superseded |
| 011 | 项目级总结 (基于摘要二次聚合 + 滚动更新) | Accepted |
| 012 | 矛盾检测 (Pass3) 走增量配对 + 决策路径由检测器回填 + facts 表推迟到阶段 B | Accepted |
| 013 | 时序事实层 (facts 表 + 规则型 factual/stance 检测) | Accepted |

---

## 5. 使用示例 (端到端 stub, W1 阶段 B 可跑)

```python
# 前置: 已跑 `uv sync` 装依赖 (Task 5 之后)
import asyncio
from mb_shared.config import get_settings
from mb_shared.logging import setup_logging
from mb_shared.embedding import SiliconFlowEmbedding
from mb_llm.client import LLMClient
from mb_llm.testing import FakeLLM
from mb_core.schemas import Pass1Result

async def main():
    settings = get_settings()
    setup_logging(settings)

    # 1. Embedding (需真实 SiliconFlow key)
    with SiliconFlowEmbedding(settings) as emb:
        vec = emb.embed_cached("会议内容...")
        assert vec.shape == (1024,)

    # 2. LLM 真实调用 (需真实 DeepSeek key)
    llm = LLMClient(settings)
    resp = await llm.complete("你好, 请用 JSON 返回 {\"greeting\": \"...\"}", max_tokens=100)
    print(resp.text, resp.usage, resp.cost_usd)

    # 3. LLM 测试用 FakeLLM (无需 key)
    fake = FakeLLM(complete_responses=["Hi from fake"])
    resp = await fake.complete("test")
    assert resp.text == "Hi from fake"

asyncio.run(main())
```

---

## 6. 开发进度

### 6.1 阶段总览

| 阶段 | Task | 状态 |
|---|---|---|
| **A: 骨架 + shared** | 0-5 | ✅ 全部完成 |
| **B: LLM + Embedding Gateway** | 6-8 | ✅ 全部完成 |
| **C: Ingest 层** | 9-12 | ✅ 全部完成 |
| **D: Chunker** | 13-15 | ✅ 全部完成 |
| **E: Pipeline 空壳** | 16-18 | ✅ 全部完成 |
| **F: 冒烟测试** | 19-20 | ✅ 全部完成 (5/5 test 绿, 0.74s) |
| **W2 · Storage 层** | 21-28 | ✅ 全部完成 (schema/mappers/SQLite/Chroma/saga/reconcile) |
| **W3 · Retrieval + UI 基座** | 29-30 | ✅ 全部完成 (hybrid retrieval + Streamlit services + durable Ingest) |
| **W3.5 · Temporal** | 31 | ✅ 完成 (ADR-009 时态语义 + schema v1->v2 迁移 + Pass4 持久化) |
| **W4 · QA** | 32-34 | ✅ 全部完成 (Pass4 持久化 / recovery reset / 跨会议 QA + CitationEnforcer) |
| **W5 · Tracker** | 35-36 | ✅ 全部完成 (commitment 状态机 LLM+RULE + Kanban 看板) |
| **W5.5 · 综合分析闭环** | 37 | ✅ 完成 (tracker 挂 ingest + 列表/看板 project filter) |
| **W5.6 · 项目可见性** | 38 | ✅ 完成 (list_projects 查询 + 导入页 selectbox + 列表页项目概览区) |

### 6.2 已完成 Task 明细

| # | 主题 | 落地文件 | 审查轮次 |
|---|---|---|---|
| 0 | 骨架 (5 workspace + .env + .gitignore + README + ADR-000) | pyproject × 6 + docs/adr/000 | 2 |
| 1a | schemas.py 6 基础 schema + MBBaseModel + Lang | schemas.py | 3 |
| 1b | schemas.py RawTranscript + Degradation (删 IngestionResult) | schemas.py | 3 |
| 1c | schemas.py Chunk/Pass1-4/Draft × 3/typed-string ID × 4 | schemas.py | 4 |
| 1d | schemas.py RetrievedChunk/Answer/AnswerDraft/State | schemas.py | 2 |
| 2 | config.py Settings + 云盘护栏 + get_settings() | config.py | 2 |
| 3 | ids.py blake3 + 5 factory | ids.py | 1 |
| 4 | logging.py structlog + 脱敏 processor | logging.py | 1 |
| 5 | 6 pyproject 依赖钉版 + `<upper` 上界 | 6 × pyproject | 1 |
| 6 | mb_llm/client.py LLMResponse + LLMCallTrace schema | client.py | 1 |
| 7a | LLMClient.__init__ + _openai_client() | client.py | 1 |
| 7b | LLMClient.complete() tenacity + finally trace | client.py | 3 |
| 7c | LLMClient.structured() json_object + 反哺重试 (关键节点) | client.py | 3 |
| 7d | mb_llm/testing.py FakeLLM + FakeCall | testing.py | 1 |
| 8a | SiliconFlowEmbedding.embed() + httpx + context manager | embedding.py | 1 |
| 8b | Token 上限 + split_and_mean_pool + estimate_tokens (关键节点) | embedding.py | 3 |
| 8c | embed_cached() in-memory stub | embedding.py | 1 |
| 9 | mb_core/ingest/base.py IngestionAdapter Protocol + IngestionRejectedError | ingest/base.py | 1 |
| 10a | detect_format() 格式嗅探 | ingest/upload.py | 1 |
| 10b | parse_srt() + _SRT_TIME_LINE_RE (关键节点, 主格式) | ingest/upload.py | 3 (2 并行 + 收敛) |
| 10c | parse_txt() + _TXT_LINE_RE (架构完整正则) | ingest/upload.py | 1 |
| 10d | parse_json() (两种顶层结构 + 类型防御) | ingest/upload.py | 1 |
| 10e | UploadAdapter.fetch() + _dispatch_parser + _compute_provenance/degradations (permanent base #2 首个实现) | ingest/upload.py | 3 (2 并行 + 收敛; **1 critical NameError**) |
| 11 | MockAdapter (fixture → UploadAdapter 委托) | ingest/mock.py | 1 |
| 12 | 语言检测 + 非文本字符护栏 (_check_non_text_ratio + _detect_language) | ingest/upload.py | 1 |
| 13 | to_l1_chunks (L1 每 utterance 一 chunk) + estimate_tokens 公开 API | chunker.py | 1 |
| 14 | to_l2_chunks + _build_l2_chunk + _time_gap_ms (关键节点, 贪心切分 + 拖尾 overlap) | chunker.py | 3 (2 并行 + 收敛) |
| 15 | fallback_hard_split (独白 800 token 硬切) | chunker.py | 1 (PASS) |
| 16 | run_pass1 空壳 + _PASS1_PROMPT_TEMPLATE + _build_pass1_prompt (关键节点) | passes/pass1_segment.py | 2 并行 |
| 17 | run_pass2 (chunk-level) + run_pass4 (单次) 空壳 | passes/pass2_extract.py + pass4_summary.py | 1 (7 nit W1 acceptable) |
| 18 | run_pipeline + PipelineOutput dataclass + _assemble_l2_chunks_from_pass1 + _run_pass2_across_chunks + _run_pass4_safe (关键节点, **1 critical Pass4 placeholder + 1 critical contract gap fix**) | pipeline.py | 3 (2 并行 + 收敛) |
| 19 | tests/conftest.py 6 fixture (tiny_srt_multi/monologue + pass1/2/4 factory + make_fake_llm + test_settings + make_meeting_id_helper) + pyproject asyncio_mode=auto | tests/conftest.py + pyproject.toml | 1 (**1 critical Pass4 fixture 237→400+ char + 2 major 参数化/前置校验**) |
| 20 | tests/integration/test_pipeline_smoke.py 端到端冒烟 (multispeaker happy + monologue fallback + pass1 exception fallback + Pass4 fallback + meeting_id 幂等) | tests/integration/test_pipeline_smoke.py | 1 (**2 major queue 错序 + under-assert 修**, 5/5 test 绿 0.16s) |
| 21 | mb_storage/schema.py DDL (8 主表 + FTS5) + open_database + apply_pragmas + initialize_schema + close_database + MIN_SQLITE_VERSION guard + ADR-006 (关键节点, W2 阶段第一步) | packages/storage/src/mb_storage/schema.py + docs/adr/006 | 3 (2 并行 + 收敛; **3 critical 架构漂移列缺失 + 7 major FK/CHECK/事务/threading 全修**, W1 5/5 冒烟无回归) |
| 22 | mb_storage/mappers.py 8 个双向映射 (Utterance/Decision/Commitment/StateTransition) + `_get(sqlite3.Row|dict)` helper + `_dt_to_sql/_sql_to_dt` ms 精度 + `_list_to_json/_json_to_list` + `_COMMITMENT_STATES` runtime 校验 + `CommitmentWithState/StateTransitionWithId` NamedTuple + owner 双向保护 (关键节点, ADR-003 决策 2 落地) | packages/storage/src/mb_storage/mappers.py | 3 (2 并行 + 收敛; **2 major sqlite3.Row 无 .get + owner 静默污染 全修**, W1 5/5 冒烟 0.18s 无回归) |
| 23 | mb_storage/sqlite_repo.py `insert_meeting(conn, output, *, project_id=None)` 单事务 6 阶段写入 + FTS5 手动 sync + 幂等 SELECT-first + TOCTOU 多进程 race 保护 + `_assert_commitment_draft_contract` 模块加载时 fail-fast + `_resolve_or_create_owner` LLM owner lazy 补建 + `seq_from_utterance_id` helper + `MeetingAlreadyExistsError` 信号异常 + 顺带提升 mappers.py `dt_to_sql/sql_to_dt` 到公共 API (关键节点, W2 阶段第三步) | packages/storage/src/mb_storage/sqlite_repo.py + packages/storage/src/mb_storage/mappers.py | 3 (2 并行 + 收敛; **3 major TOCTOU/project_id 空串/PII log + 6 minor + 1 新 nit f-string 全修**, W1 5/5 冒烟 0.15s 无回归) |
| 24 | mb_storage/sqlite_repo.py 只读查询路径: `MeetingRecord` / `UtteranceSearchHit` / `DecisionAncestor`; get/list meetings; by-meeting utterances/decisions/commitments hydrate; FTS5 BM25 search; recursive CTE decision ancestors + path cycle guard; cursor-local sqlite3.Row; strict pagination/depth/query guards; concurrency RLock 契约 | packages/storage/src/mb_storage/sqlite_repo.py | 3 (2 并行 + 收敛; **1 major 同 connection 读写半成品 + 5 minor row_factory/类型/FTS长度/时区排序/稳定排序全修**, W1 5/5 冒烟 0.16s 无回归) |
| 25 | ChromaDB 1.x API spike: PersistentClient 创建/持久化/重启; add/query/get(where)/upsert/update/delete; 单字段/$and/$or/$gte/bool/list `$contains`; 发现 1.x 支持 metadata list, 多字段 where 必须显式 `$and`, add() 重复 ID 静默跳过 | tests/storage/test_chromadb_1x_spike.py + docs/adr/004 | 2 (首轮 3 critical 主查询/时间范围/bool where + 4 major `$or`/update-delete/get(where) 等已修; 收敛审查无新增 critical/major; 7/7 spike + W1 5/5 = 12/12 全绿, 目标文件 Ruff 绿) |
| 26 | mb_storage.chroma_repo: 稳定 cosine `mb_chunks`; explicit embeddings + float32 validation; PipelineOutput→metadata; record-level upsert; typed query/get; filter `$and`; version isolation; paginated IDs; exact-ID/meeting delete; idempotent close; ADR-007; 顺带 Pass1/Pass2 provenance validator | packages/storage/src/mb_storage/chroma_repo.py + tests/storage/test_chroma_repo.py + tests/integration/test_pipeline_provenance.py + docs/adr/007 | 4 (2 并行首轮 + 2 收敛; **12 major**: config/close/float32/result invariants/exact delete/Pipeline+citation integrity/np.float32/derived chunk/underflow 全修; 最终 []；39/39 test, focused Ruff+mypy 绿) |
| 27 | mb_storage.saga: durable status three-state machine (`ingested|ready|failed`); frozen `PreparedChunkUpsert` 防 TOCTOU; CAS status transitions; `persist_meeting` orchestration; typed errors without PII; exact-ID compensation authorized by durable `failed`; `BaseException` passthrough; read visibility gated by `ready`; ADR-008 | packages/storage/src/mb_storage/saga.py + packages/storage/src/mb_storage/sqlite_repo.py + packages/storage/src/mb_storage/chroma_repo.py + tests/storage/test_saga.py + docs/adr/008 | 2 (首轮 2 并行: 5 critical + 1 major + 3 minor + 4 nit; 收敛: TOCTOU 修复 + hydrate 非 ready 泄露 + mutable list 不可变 + 补偿日志级别; 全部修复; 最终 []；15/15 saga test + 39/39 storage regression + 54/54 全仓, Ruff+mypy+VS Code diagnostics 绿) |
| 28 | mb_storage.reconcile: startup crash recovery; conservative `ingested/failed` cleanup without manifest; meeting-wide Chroma delete for orphan/partial records; dry-run mode; page-scanned `reconcile_all`; ADR-008 | packages/storage/src/mb_storage/reconcile.py + packages/storage/src/mb_storage/__init__.py + tests/storage/test_reconcile.py | 2 (并行双 agent 审查算法/error/crash/contract; 11/11 reconcile + 65/65 全仓 pytest, Ruff+mypy 绿) |
| 29 | mb_retrieval.hybrid: Chroma dense top-50 + FTS5 BM25 top-50 L1; jieba tokenized query; equal-weight RRF fusion (k=60); 30-day half-life time decay; top-8 RetrievedChunk output; L1‑only channel for deterministic granularity; query‑length‑safe jieba→FTS5 pipeline; speaker‑name empty guard; `_meeting_timestamp` falsy‑safe `started_at` fallback; catch‑safe sparse channel degradation | packages/retrieval/src/mb_retrieval/hybrid.py + packages/retrieval/pyproject.toml + tests/retrieval/conftest.py + tests/retrieval/test_hybrid.py | 1 (首轮单 agent 审查: 1 high `ValueError` crash + 1 dense‑status‑filter + 3 low fixes; 全部修复; 18/18 retr + 82/82 全仓, Ruff+mypy 绿) |
| 30 | Streamlit 多页面基础 + durable Ingest: `apps.web.services` 应用边界；ResourceContext + shared RLock；rollback-safe lifecycle；每 ingest 独立 LLMClient/event loop + aclose；pipeline→embedding→saga；privacy consent version；file/text limits；meeting list/detail query facade；pages import allowlist | apps/web/streamlit_app.py + apps/web/services/* + apps/web/pages/* + packages/llm/src/mb_llm/client.py + tests/web/* | 2 (1 agent review: 1 critical global-resource race + 4 high lifecycle/job/recovery + 3 medium；critical/主要当前范围修复；8 web tests + full regression) |
| 31 | ADR-009 时态语义 + schema v1->v2 迁移: `_resolve_temporal_context` (meeting_date / source / IANA 时区 / 表达式; source `started_at` 优先于 Pass1 推断, 无可信日期留 None **不回退 created_at**); `Pass1Result.meeting_date` 类型 AwareDatetime->date (frozen-schema 变更, ADR-009 授权); `Commitment.deadline_expression` 字段; `RetrievedChunk.meeting_date` nullable; 默认时区 Asia/Shanghai (Settings 可配); `migrate_schema` 用 `PRAGMA user_version` 事务幂等 + column_exists 保护, 拒 future schema; 独白仍 hard-split 但跑 Pass1 取时态 | packages/core/src/mb_core/pipeline.py + schemas.py + packages/storage/src/mb_storage/{schema,sqlite_repo,mappers}.py + packages/shared/src/mb_shared/config.py + docs/adr/009 | 2 (双 agent: 时态 taxonomy / 迁移幂等 / frozen-schema 变更授权 / temporal 解析边界) |
| 32 | Pass4 摘要持久化: meetings 加 `meeting_summary` + `tldr_json` 列 (schema v2); `insert_meeting` 写 `ext.pass4.meeting_summary` + tldr; `MeetingRecord` 投影 `meeting_summary: str\|None` + `tldr: tuple[str,...]`; `get_meeting_detail` 聚合返回 | packages/storage/src/mb_storage/{schema,sqlite_repo}.py + apps/web/services/{meetings,models}.py | 1 |
| 33 | Recovery reset workflow: `recovery.reset_meeting` 删 stuck (ingested/failed) 会议 (SQLite `delete_meeting` 级联 + Chroma `delete_chunks_by_meeting`), **拒绝 ready**; `list_stuck_meetings`; 2_meeting_list 加 stuck recovery 区 + reset 按钮; 1_ingest 加 recovery 提示 | apps/web/services/recovery.py + meetings.py + pages/{1_ingest,2_meeting_list}.py + sqlite_repo.py (delete_meeting) | 1 |
| 34 | 跨会议 QA + CitationEnforcer: `qa.ask_question` (hybrid_retrieve -> LLM `AnswerDraft` -> `_enforce_citations` 校验 source.chunk_id 必须在检索上下文, 幻觉则重试最多 2 轮注入错误重跑, 仍失败 degraded); 4_qa chat 页 (project filter + in-session history + 引用 popover + 调试 expander); 空语料/空输入降级 | apps/web/services/qa.py + pages/4_qa.py | 1 |
| 35 | Commitment tracker 状态机: `run_commitment_tracker` (LLM 配对 open commitments vs 新会议 chunks -> StateTransition, 幻觉护栏: commitment_id/chunk_id 不在集合即跳过); `run_due_date_scan` (RULE: PENDING 超期 -> UNKNOWN); `append_state_transition` 同事务更新 `commitments.current_state`; `list_open_commitments` + `get_transitions_for_commitment`; `make_transition_id` (mb_shared.ids); **未自动挂 ingest** (仅测试调用, 见 §3.13/§3.22) | packages/retrieval/src/mb_retrieval/commitment_tracker.py + sqlite_repo.py + mb_shared/ids.py + tests/storage/test_commitment_tracker.py | 1 |
| 36 | Commitment Kanban 看板: 5_kanban 页 4 列 (PENDING/DONE/MODIFIED/UNKNOWN) + metric 行 + per-commitment 卡片; `list_all_commitments` 按状态分组; `CommitmentsByState` model | apps/web/pages/5_kanban.py + services/{meetings,models}.py | 1 |
| 39 | 会议复制+前置查重: `sqlite_repo.copy_meeting_to_project` (SQL REPLACE 换 ID 前缀, 单事务, 源需 ready, 直接 ready, 幂等) + `chroma_repo.copy_chunks_by_meeting` (向量值不变 upsert, 不调 SiliconFlow) + service `copy_meeting` facade + 3_meeting_detail 「复制到其他项目」按钮 + ingest 前置查重 (pipeline 前算 meeting_id 查库, 命中跳过省 3 分钟) | packages/storage/src/mb_storage/{sqlite_repo,chroma_repo}.py + apps/web/services/{meetings,__init__}.py + pages/3_meeting_detail.py + apps/web/services/ingest.py + tests/web/test_services_{meetings,ingest}.py + docs/adr/010 (Superseded) | 1 (暂免) |
| 40 | 事项人工审核: `delete_commitment` (单事务删 commitment + 连带删 state_transitions 历史) + `delete_decision` (单条删) + service facade + 3_meeting_detail 决议/承诺 tab 加删除按钮 (LLM 误抽如"打开摄像头"用户直接删) | packages/storage/src/mb_storage/sqlite_repo.py + apps/web/services/{meetings,__init__}.py + pages/3_meeting_detail.py + tests/web/test_services_meetings.py | 1 (暂免) |
| 41 | 项目页 + 从其他项目导入 + 列表点击进详情: 新增 `6_projects.py` 页 (项目列表视图: 卡片grid+新建项目; 项目详情视图: 本项目会议列表+「从其他项目导入」selectbox 选源会议 copy_meeting 过来); 2_meeting_list 会议标题改按钮点击 switch_page 跳详情页 (st.query_params 传 meeting_id, 详情页已支持读); streamlit_app 注册第 6 页导航; test_page_imports 白名单加 pathlib | apps/web/pages/{6_projects,2_meeting_list}.py + streamlit_app.py + tests/web/test_page_imports.py | 1 (暂免) |
| 42 | 项目级总结 + 进度视图: `run_project_summary` Pass (基于项目会议 Pass4 摘要+决策+承诺二次聚合 LLM, ProjectSummary schema); projects 表 v3 加 summary/tldr_json/updated_at 列; ingest created 后自动更新 (对称 tracker); 6_projects 项目详情视图加概况区 + 时间线 (会议/决策/状态变化 DESC) + 仪表盘 (会议数/待办/已完成/超期); copy 不自动触发 (保持纯同步) | packages/core/src/mb_core/{schemas,passes/project_summary}.py + packages/storage/src/mb_storage/{schema,sqlite_repo}.py + apps/web/services/{ingest,meetings,__init__}.py + pages/6_projects.py + packages/llm/src/mb_llm/{client,testing}.py + tests/web/test_services_meetings.py + docs/adr/011 | 1 (暂免) |
| 43 | 时间线会议级粒度 + 导入填日期: 1_ingest 加 date_input (可选); pipeline `_resolve_temporal_context` 加 meeting_date_override (source=user_input 优先); MeetingDateSource 加 user_input; list_project_timeline 改返回会议级 TimelineEvent (每会议+decisions/commitments 聚合); 6_projects SVG 改每会议一个标记按 meeting_date 比例分布 + hover 弹卡 | apps/web/pages/{1_ingest,6_projects}.py + apps/web/services/ingest.py + packages/core/src/mb_core/{pipeline,schemas}.py + packages/storage/src/mb_storage/sqlite_repo.py + tests/web/test_services_meetings.py | 1 (暂免) |
| bugfix | 新建项目未入库: 6_projects「新建项目」按钮只写 st.query_params 未落库, 项目页永远不更新。新增 `create_project` (sqlite_repo 公共 API, `INSERT OR IGNORE` 幂等, 空 id 抛 ValueError) + service facade + __init__ 导出, 新建按钮先 `create_project` 再跳详情 | packages/storage/src/mb_storage/sqlite_repo.py + apps/web/services/{meetings,__init__}.py + apps/web/pages/6_projects.py + tests/web/test_services_meetings.py | 0 (bugfix; 3 新用例) |
| 44 | 手动完成/编辑承诺 (Kanban 卡片按钮): `complete_commitment` (MANUAL trigger 追加 StateTransition → DONE, 幂等, 按条数递增 transition seq 避开已有 seq=1 撞 PK) + `update_commitment` (编辑 content/owner/deadline, 空 content 抛 ValueError, owner 反查/补建 participant) + `list_commitments` (全状态, 修正 `list_all_commitments` 原来只扫 PENDING 导致 DONE/MODIFIED/UNKNOWN 栏永远为空的 bug) + 5_kanban/6_projects 每张待办卡片加「完成」「编辑」按钮 (编辑用 `@st.dialog` 弹窗) | packages/storage/src/mb_storage/sqlite_repo.py + apps/web/services/{meetings,__init__}.py + apps/web/pages/{5_kanban,6_projects}.py + tests/web/test_services_meetings.py | 0 (用户指示; 3 新用例) |
| bugfix | 3 bug (日期解析 search 改非 fullmatch / Pass2 跨 chunk 去重 prompt / Pass4 摘要过长减长度) + Pass2 strict utterance whitelist + eval rate-limit guard (3s sleep) + smart quotes merge artifact 修 | packages/core/src/mb_core/passes/{pass2_extract,pass4_summary}.py + pipeline.py + ingest/upload.py + evals/run_loreal_eval.py | 0 (PR 合并, 未跑对抗审查; 引入 29 ruff + 2 mypy 回归, 见 §7.4) |
| 37 | 综合分析闭环: ingest service 挂 CommitmentTracker (`persist_meeting` created 后 `asyncio.run(run_commitment_tracker)` 配对同项目 open commitments vs 新会议 L2 chunks; 对称 `pipeline_runner` 加 `tracker_runner` 注入, 默认新建独立 LLMClient+aclose, 注入时零真实 API; `already_ready` 不重复跑; tracker 失败 `_log.warning` 不阻断 ingest) + 2_meeting_list/5_kanban 加 sidebar project filter (复用 4_qa inline 模式, service 已支持 project_id) | apps/web/services/ingest.py + pages/{2_meeting_list,5_kanban}.py + tests/web/test_services_ingest.py | 1 |
| 38 | 项目可见性: `list_projects` (sqlite_repo, LEFT JOIN meetings COUNT ready, 空项目也返回, created_at DESC) + `ProjectRecord` dataclass + service facade + 1_ingest selectbox (选已有/新建/不归属, 杜绝拼错 project_id 静默建新项目) + 2_meeting_list 顶部项目概览区卡片 grid (点击联动 sidebar selectbox) | packages/storage/src/mb_storage/sqlite_repo.py + apps/web/services/{meetings,__init__}.py + pages/{1_ingest,2_meeting_list}.py + tests/web/test_services_meetings.py | 1 |

| 阶段 A | 矛盾检测 + 决策路径 (Step 0-6, ADR-012): Contradiction/ContradictionDraft + 5 别名 (schemas) + make_contradiction_id (ids); contradictions 第 9 张表 + mapper + 5 repo 函数 (storage); run_contradiction_detector 增量配对 + 幻觉护栏 + 幂等 + decision_reversal 副作用 (retrieval); ingest 接线 + due-date 启动接线; 7_contradictions 页 + 3 facade (web) | schemas.py + ids.py + schema.py + mappers.py + sqlite_repo.py + contradiction_detector.py + ingest.py + lifecycle.py + meetings.py + 7_contradictions.py + tests/{storage,retrieval,web} 3 测试 + docs/adr/012 | 2 (双 agent 对抗审查; 修 3 major + 3 minor/nit) |

| 阶段 B | 时序事实层 (Step 0-6, ADR-013): Fact/FactDraft/FactId + make_fact_id (schemas/ids); facts 第 10 张表 + mapper + 3 repo 函数 (storage); run_fact_extractor LLM 抽取 + 纯规则对账/区间检测 (retrieval); ingest 接线 + fact_extractor_runner 注入; 8_facts 页 + list_facts facade (web) | schemas.py + ids.py + schema.py + mappers.py + sqlite_repo.py + fact_extractor.py + ingest.py + meetings.py + 8_facts.py + tests/{storage,retrieval,web} 3 测试 + docs/adr/013 | 2 (双 agent 对抗审查; 修 1 critical + 5 minor/nit) |

**累计**: **44 主 Task (W1 0-20, W2 21-28, W3 29-30, W3.5 31, W4 32-34, W5 35-36, W5.5 37, W5.6 38, W5.7 39, W5.8 40, W5.9 41, W5.10 42, W5.11 43, W5.12 44) 全部完成 + 5 bugfix + 阶段 A 矛盾检测 (Step 0-6) + 阶段 B 时序事实层 (Step 0-6); 174 tests pass**。时间线会议级粒度 + 导入填日期按比例分布; 新建项目真正落库; Kanban 可手动完成/编辑承诺; 矛盾检测/决策路径闭环; 时序事实层 (facts + 规则型 factual/stance)。**注: Task 31-44 + bugfix 未走完整对抗审查 (用户指示暂免); 矛盾检测 + 时序事实层 Step 0-6 走双 agent 对抗审查**。

### 6.3 W1 收官验证

**冒烟测试通过 (5/5, 0.16s)** — `python -m uv run pytest tests/integration/test_pipeline_smoke.py -v`:
- `test_pipeline_multispeaker_happy_path`: Pass1 → 组装 → Pass2 → Pass4 主路径 (身份断言强绑 fixture)
- `test_pipeline_monologue_branch`: unique speaker=1 → fallback_hard_split, 跳过 Pass1 (精确队列 [pass2, pass4])
- `test_pipeline_pass1_llm_exception_fallback`: Pass1 异常 → to_l2_chunks 启发式兜底, chunk_source="heuristic"
- `test_pipeline_pass4_fallback_on_llm_error`: FakeLLM 队列耗尽 → placeholder Pass4Result (含 "失败")
- `test_pipeline_meeting_id_stable_across_runs`: 两次运行 meeting_id + utterance_id 完全一致

**下一步 (W3 · 前端)**:
- ✅ Task 21: `mb_storage.schema` DDL + open_database (含 ADR-006 补齐架构漂移)
- ✅ Task 22: `mb_storage.mappers` 8 个双向映射 (ADR-003 决策 2 落地)
- ✅ Task 23: `mb_storage.sqlite_repo` insert_meeting 写入路径 + FTS5 手动 sync
- ✅ Task 24: `mb_storage.sqlite_repo` 只读查询 + FTS5 search + 决策祖先 CTE
- ✅ Task 25: ChromaDB 1.x API spike (7/7 测试全绿, ADR-004 验证结论更新)
- ✅ Task 26: `mb_storage.chroma_repo` 单 collection CRUD + metadata + typed dense query (ADR-007)
- ✅ Task 27: `mb_storage.saga` durable status + frozen prepared write + exact-ID compensation (ADR-008)
- ✅ Task 28: `mb_storage.reconcile` startup crash recovery + conservative cleanup
- ✅ Task 29: `mb_retrieval.hybrid` Chroma dense + FTS5 BM25 + RRF fusion + time decay
- ✅ Task 30: Streamlit services + durable Ingest 页面基座 (3 页 + lifecycle/ingest/meetings facade)
- ✅ Task 31: ADR-009 时态语义 + schema v1->v2 迁移 (`_resolve_temporal_context` + 5 列)
- ✅ Task 32: Pass4 摘要持久化 (meetings.meeting_summary + tldr_json)
- ✅ Task 33: Recovery reset workflow (reset_meeting + stuck 列表 + reset 按钮)
- ✅ Task 34: 跨会议 QA + CitationEnforcer (qa service + 4_qa chat 页)
- ✅ Task 35: Commitment tracker 状态机 (LLM 配对 + RULE 超期扫描; 未自动挂 ingest)
- ✅ Task 36: Commitment Kanban 看板 (5_kanban 4 列)
- ✅ Task 37: 综合分析闭环 (tracker 挂 ingest + 列表/看板 project filter)
- ✅ Task 38: 项目可见性 (list_projects + 导入页 selectbox + 列表页项目概览区)

**下一步 (待办, 未实现)**:
- 清技术债: 29 ruff errors + 2 mypy errors (§7.4, Task 31-36/bugfix PR 合并后回归) **[已清 2026-07-28]**
- CommitmentTracker 自动挂 ingest 流 (现仅 `tests/storage/test_commitment_tracker.py` 调用) **[已挂 Task 37]**
- `run_due_date_scan` 周期调度 (超期扫描, 时间驱动非事件驱动, 不挂 ingest; 待 cron/启动扫)
- 成本聚合 (`PipelineOutput.cost_usd` 硬编码 0.0)
- 长会议 map-reduce (raw text > 40k chars fail-fast, 未分段)
- Pass2 并行 (串行遍历 L2 chunks, `asyncio.gather` 待加)
- 多轮 QA 历史 (超 in-session state)
- 矛盾检测 / 决策路径可视化
- Anthropic backend (LLMClient 仅 DeepSeek)
- evals/run_loreal_eval.py 12 场真实数据端到端验证 (脚本已就位, 需真实 DeepSeek key 跑)

---

## 7. 已知边界与推迟事项

### 7.1 W1 简化 / 阶段二再补

- **PlatformSummary** 试探性 (ADR-001): 阶段二对接飞书/腾讯真实 payload 时可改 schema
- **structured()** 半降级 (ADR-005): 只走 json_object; 阶段二切 strict 需 schema post-process
- **Anthropic backend** (ADR-000): 阶段二加, W1 只 DeepSeek
- **Embedding cache** in-memory (Task 8c): 阶段二迁 SQLite `embedding_cache`, 签名不变
- **Log rotation**: 跨午夜不切换文件 (Task 4 docstring 声明), 阶段二加 TimedRotatingFileHandler
- **PII 脱敏**: 仅正文类字段, 人名字段 W1 不脱敏; 阶段二 hardening
- **重试语义**: `retry_count` 在 structured() 是跨反哺轮**累加**, complete() 是单轮内

### 7.2 架构文档漂移

- **架构 §4.4 line 313 写 chromadb 0.5** → 已升 1.x (ADR-004), 架构文档待改
- **架构 §4.4 line 323 写 Chroma metadata 不支持 list** → 1.5.9 已支持 list + `$contains`; Task 25 spike 实证, 正式 chroma_repo 可用原生 list 或为跨库兼容保留 CSV
- **架构 §4.4 line 328 多字段 where 用同级多 key** → 1.5.9 会 `ValueError: Expected where to have exactly one operator`; 必须改成 `{"$and": [{"project_id": pid}, {"level": "L2"}, ...]}` (ADR-004 Task 25 note)
- **架构 §4.4 line 331-336 staging collection → rename 到已有单例主 collection** → rename 只改 collection 名、不 merge records；第二场会议起与已存在 `mb_chunks` 冲突。Task 26 固定 stable `mb_chunks` + record-level upsert；Task 27 按 ADR-007 另定 durable status/compensation/reconcile 协议
- **架构 §5.1 line 507 `ingestion_warnings: list[str]`** → 已删, 由 Degradation 结构化替代 (ADR-002)
- **架构 §5.5 StateTransition 代码块缺 `commitment_id` 字段** → schema 已加 (Task 1d 落地),
  架构文档待补
- **架构 §4.5.2 line 385 "每次 transition 必须留 evidence_chunk_id"** → schema 只对 LLM
  trigger 强制, 架构文档措辞待澄清
- **架构 §4.4 line 297-307 DDL 与 Pydantic schema 系统性漂移** → 已在 Task 21 mb_storage.schema
  补齐 (ADR-006, 7 列 + 5 CHECK + 5 FK SET NULL). 架构 §4.4 DDL 代码块待同步补:
  decisions 加 `made_by, quote`; commitments 加 `supporting_utterance_ids, quote, confidence`;
  state_transitions 加 `confidence`; 5 处 FK 加 ON DELETE SET NULL; 5 处枚举列加 CHECK
- **`mb_core.schemas.StateTransition` 无 id 字段但 DDL 侧是 PRIMARY KEY** → Task 22 mapper
  用 `StateTransitionWithId` NamedTuple 弥补 (caller 单独传/收 id). 未来若需要 Pydantic
  侧承载 id, 加 `StateTransitionId` TypeAlias + 相应 pattern, mapper additive 更新

### 7.3 Task 25 ChromaDB 1.x spike 验证结论

- ADR-004 前置清单已于 2026-07-22 完成, 详见 `tests/storage/test_chromadb_1x_spike.py` 与 ADR-004 末尾验证表
- 正式 `chroma_repo` 必须: 多字段 where 显式 `$and`; 更新已有 ID 用 `upsert()`; list metadata 可用 `$contains`
- 架构文档 §4.4 line 323 / 328 的 0.5 时代假设需按 §7.2 漂移项修订

### 7.4 Task 31-36 + bugfix 后的回归债 (2026-07-28 核查, **同日清完**)

Task 31-36 与后续 bugfix PR 合并时未走完整对抗审查, 引入 lint/type 回归, 本次补登文档时核查并清完:

- **ruff: 29 errors -> 0** (24 `--fix` 自动修 + 5 手动): 多为合并后的重复 import (如 `utterance_to_row` 在
  `sqlite_repo.py` 重复定义) + unused imports。手动修的 5 个含 3 个真 bug:
  `embedding.py` `__all__` 误列方法名 `embed_batch`/`embed_batch_cached` (实为 `SiliconFlowEmbedding`
  方法, 非模块级); `sqlite_repo.py::delete_meeting` rollback `except Exception:` 漏 `as exc` 致
  `type(exc).__name__` NameError; `streamlit_app.py` `nav_pages` 只注册 3 页 (Task 34/36 的 `4_qa.py`/
  `5_kanban.py` 未接进 `st.navigation`, UI 侧边栏点不到) + 死变量 `pages = sorted(...)` 残留 -> 补成 5 页。
- **mypy: 2 -> 0** (原始) + 揭露的既存 10 个 (原始 2 错误修复后 mypy 继续检查, 暴露被掩盖的):
  - 原始: `jieba` 无 stubs (加 `[[tool.mypy.overrides]] ignore_missing_imports`); `apps.web.services` 双模块名
    (根因 `apps/` 无 `__init__.py`, namespace 推断歧义 -> 加 `apps/__init__.py` 让 apps 成显式包)。
  - 揭露的 10: `schema.py` 重复定义 `DEFAULT_DB_FILENAME`/`MIN_SQLITE_VERSION`/`_log` (Task 31 merge artifact,
    121-138 与 179-187 完全重复, 删后者); `client.py:394` `resp` 重复类型注解; `client.py:577` openai
    `create` overload 不匹配 (`response_format` 类型, type: ignore[call-overload]); `commitment_tracker.py:184`
    `to_state=str` vs Literal (运行时已校验, type: ignore); `ingest.py:171` embeddings `dict[str,object]` vs
    `Mapping[str,Iterable[float]]` (ndarray 运行时满足, type: ignore); `1_ingest.py:134` `persist_result`
    推断 object (page 不便 import 类型, type: ignore)。
- **CommitmentTracker 未自动挂 ingest** (Task 35, 见 §3.13/§3.22): `run_commitment_tracker` /
  `run_due_date_scan` 仅 `tests/storage/test_commitment_tracker.py` 调用, 真实导入流未触发,
  需上层编排 (ingest 成功后调 tracker, 周期跑 due-date scan)。**未清 (功能性, 非 lint 债)**。
  -> **Task 37 已挂 `run_commitment_tracker` 到 ingest** (created 后 asyncio.run, 失败不阻断)。
  `run_due_date_scan` 仍未挂 (时间驱动, 待 cron)。
- **evals/run_loreal_eval.py**: 12 场 L'Oréal 真实数据端到端脚本已就位, 但未在 CI 跑
  (需真实 DeepSeek key, 有 API 成本)。**未清 (需真实 key)**。
- **文档补登**: Task 31-36 + 4 bugfix 此前未进 TECHNICAL.md §6.2 / plan tracker
  (本次 2026-07-28 补; 对抗审查按用户指示暂免)。**已清**。

**当前状态 (2026-07-28)**: 102 tests pass, ruff 0 errors, mypy 0 errors。回归债清完。
剩余功能性待办见 §6.3 next step (tracker 挂 ingest / 真实 eval / cost / map-reduce / Pass2 并行 / 多轮 QA / 矛盾检测 / Anthropic)。

---

## 8. 审查工作流

每完成一个 Task 后跑 Adversarial Review (架构 §11):

- **单 agent** (S 级): 独立模块 / 明确契约 / < 100 行改动
- **双 agent 并行** (D 级): 关键节点 / 契约影响 / 大改动 (LLMClient / schema 冻结 /
  token 上限护栏)
- **收敛审查**: 若首轮改动 > 5 行或引入新概念, 跑第 3 轮 verify
- Findings 消化: critical/major 必修 → docstring/ADR/顺手改; minor/nit 归 backlog

累计 29 轮审查记录见 `D:\.claude\plans\floofy-gathering-candle.md` 追踪日志。

---

## 更新日志 (每完成一 Task 追加一行)

- 2026-07-18 · Task 0-8 全部收官, W1 阶段 A + B 完成, 首次落地本文档
- 2026-07-18 · Task 9 IngestionAdapter Protocol + IngestionRejectedError 完成 (permanent base #2)
- 2026-07-18 · Task 10a-e Upload adapter 完成 (detect_format + parse_srt/txt/json + UploadAdapter.fetch)
  含关键节点 critical bug 修复: `_SRT_TIME_LINE_RE` 未定义 NameError (对抗性审查最佳案例)
- 2026-07-18 · Task 11 MockAdapter + Task 12 语言检测/非文本字符护栏完成; **W1 阶段 C Ingest 层全部收官**
- 2026-07-19 · Task 13-15 Chunker 完成 (L1 + L2 贪心 + 独白 800 token 硬切); estimate_tokens 提升公开 API; **W1 阶段 D 收官**
- 2026-07-19 · Task 16-18 Pipeline 空壳完成 (Pass1/2/4 + run_pipeline + PipelineOutput dataclass);
  含 2 关键修: (1) Pass4 placeholder 60→470 char 满足 schema min=300 避免兜底自 crash; (2) PipelineOutput dataclass 解 Storage contract gap;
  **W1 阶段 E 收官**
- 2026-07-19 · Task 19-20 冒烟测试完成 (tests/conftest.py 6 fixture + tests/integration/test_pipeline_smoke.py 5 test);
  Task 19 含 1 关键修: Pass4 fixture summary 237→400+ char 满足 schema min=300;
  Task 20 含 2 major 修: (1) monologue 队列错序致 Pass4 静默走 placeholder → 改精确队列 + 身份断言强绑 fixture; (2) happy path 只断 len>=300 无法区分 fixture vs placeholder → 加身份/latency/version 精确断言;
  加 test_pipeline_pass1_llm_exception_fallback 覆盖异常兜底 gap;
  **5/5 test 绿 0.16s, W1 阶段 F 收官, W1 全部 Task 0-20 完成 (含 W1 阶段 A/B/C/D/E/F)**
- 2026-07-20 · **W2 启动** · Task 21 `mb_storage.schema` 落地 (packages/storage/src/mb_storage/schema.py):
  8 主表 (projects/meetings/participants/utterances/utterances_fts/decisions/commitments/state_transitions) + PRAGMA + 幂等 initialize_schema + open_database + close_database;
  3 轮审查 (2 并行契约+SQLite 机制 + 1 收敛), 消化 18 findings (3 critical + 7 major + 7 minor + 1 nit) 全部 FIXED;
  含 3 critical **架构 §4.4 DDL 与 Pydantic schema 系统性漂移修复** (ADR-006): decisions.made_by/quote; commitments.supporting_utterance_ids/quote/confidence; state_transitions.confidence;
  含 7 major: 显式 BEGIN/COMMIT/ROLLBACK 事务替代 `with conn:` (stdlib sqlite3 DDL 不隐式 BEGIN); `check_same_thread=False` 默认 (Streamlit rerun 跨线程); 5 处 FK ON DELETE SET NULL (单删 participant/证据 meeting 不阻塞); 5 处 CHECK 约束 (值集 100% 对齐 mb_core.schemas Literal, 私有常量承载);
  含 7 minor: parent_decision_id CHECK 防自环; filename 路径遍历 docstring 警告; created_at 精度契约节; MIN_SQLITE_VERSION=3.35 前置检查; close_database checkpoint helper; PermissionError docstring; 首次创建 vs 打开已有 log.info 分支;
  **W1 5/5 冒烟测试 0.74s 无回归**; ADR-006 记录架构漂移修复决策
- 2026-07-20 · Task 22 `mb_storage.mappers` 落地 (packages/storage/src/mb_storage/mappers.py):
  8 个双向映射函数 (Utterance/Decision/Commitment/StateTransition forward+reverse) + 4 TypedDict + 2 NamedTuple (CommitmentWithState / StateTransitionWithId);
  3 轮审查 (2 并行契约+边界 + 1 收敛), 消化 19 findings (2 major + 8 minor + 9 nit) 全部 FIXED/SKIPPED;
  含 2 major: (1) **`sqlite3.Row` 无 `.get()` 方法**, reverse mapper 全用 `row.get()` 会 AttributeError → 加 `_get(row, key, default)` helper 兼容 sqlite3.Row 和 dict, caller 无需 `dict(row)` 转换; (2) **`row_to_commitment` 用 "unknown" 静默填充 owner 破坏 round-trip** → forward+reverse 双向保护: forward 时 `pid=None` 且 `c.owner != "unknown"` raise; reverse 时 `pid != None` 但 `owner_display_name=None` (JOIN 失败) raise;
  含 minor: `current_state` runtime 校验 (`_COMMITMENT_STATES = frozenset(get_args(CommitmentState))`); `parent_decision_id` 空串 → None; `_sql_to_dt` naive datetime → log.warning; `row_to_commitment` / `row_to_state_transition` 用 NamedTuple 双值返 (向后兼容 tuple unpack); `state_transition_to_row.id` assert `#tr#` 格式;
  含 nit 已修: TypedDict + NamedTuple 加入 `__all__`; docstring 加 speaker_id=NULL 三语义 / JSON TEXT 列 W3 重构点 / datetime 精度契约涉及字段;
  ADR-003 决策 2 (statement→content, action→content, deadline→due_date) 全部落地; StateTransition.id 契约漂移由 `StateTransitionWithId` NamedTuple 弥补, 已记 TECHNICAL.md §7.2;
  **W1 5/5 冒烟测试 0.18s 无回归**; ruff + mypy 双绿
- 2026-07-20 · Task 23 `mb_storage.sqlite_repo` 落地 (packages/storage/src/mb_storage/sqlite_repo.py):
  写入路径顶层入口 `insert_meeting(conn, output, *, project_id=None)` 单事务 6 阶段 (ensure_project → insert_meeting_row → insert_participants → insert_utterances_batch + FTS5 sync → insert_decisions → insert_commitments) + `MeetingAlreadyExistsError` 幂等信号 + `_resolve_or_create_owner` LLM owner lazy 补建 + `seq_from_utterance_id` helper + 模块加载时 `_assert_commitment_draft_contract` fail-fast + 顺带提升 mappers.py `dt_to_sql/sql_to_dt` 到公共 API;
  3 轮审查 (2 并行数据完整性+未来集成 + 1 收敛), 消化 15 findings (3 major + 8 minor + 4 nit + 1 收敛新发现 f-string bug) 全部 FIXED;
  含 3 major: (1) **TOCTOU race**: 多进程 race 下第二 writer 抛 sqlite3.IntegrityError 而非 MeetingAlreadyExistsError → catch IntegrityError + 再 SELECT 一次, 若存在则改抛 MeetingAlreadyExistsError, 语义与单进程一致; (2) **project_id="" phantom project** (Streamlit UI 默认值透传): → `insert_meeting` 顶部 `strip()` gate raise ValueError; (3) **`_log.exception` traceback 泄露 SQL 参数 PII**: → 改 `_log.error` + `type(exc).__name__`, 不 exc_info;
  含 minor 全修: pass1.title 死代码 fallback 删; `_upsert_participants` → `_insert_participants` (无 UPSERT 语义); `_dt_to_sql` 提升 `dt_to_sql` public; `Commitment(**draft.model_dump())` 契约模块加载 assert (fail-fast 而非运行时 crash); sorted(speaker_names) UI 顺序 docstring 明示"仅内部序"; Chroma saga hook docstring 声明 kwarg 扩参 predefined; Thread-safety Notes 段; `_resolve_or_create_owner` 单条 INSERT 有意为之 docstring;
  含 nit 全修: `_INSERT_STAGE_ORDER` "W4 progress_callback anchor" 注释; `seq_from_utterance_id` 上界 docstring; **收敛新发现 f-string bug**: `_assert_commitment_draft_contract` 错误消息第三行漏 `f` 前缀导致 `{f}` 不插值, 已修;
  smoke 全绿 (真 pipeline → insert_meeting 端到端 + 幂等 + rollback + TOCTOU race 模拟 + FTS5 search 'API' 命中); **W1 5/5 冒烟测试 0.15s 无回归**; ruff + mypy 双绿
- 2026-07-22 · Task 24 `mb_storage.sqlite_repo` 只读查询路径完成:
  新增 `MeetingRecord` / `UtteranceSearchHit` / `DecisionAncestor` 冻结返回类型; `get_meeting` / `list_meetings`; 按会议 hydrate utterances/decisions/commitments; FTS5 BM25 `search_utterances`; recursive CTE `get_decision_ancestors` (path 防环 + max_depth).
  3 轮审查 (2 并行 SQL/FTS5/CTE + API/Streamlit + 1 收敛), 首轮 1 major + 5 minor, 全部 FIXED, 收敛 ALL_FIXED new_findings=[].
  **1 major 修**: 同一 sqlite connection 的读线程会看到写线程未提交的半成品, WAL 无法隔离同一 conn → 模块契约改为同 connection 全部读写共用同一把 `threading.RLock`, 或每 session 独立 connection.
  **5 minor 修**: (1) cursor-local `row_factory=sqlite3.Row`, 兼容普通 sqlite3.connect 且不污染 conn; (2) `_validate_int` 拒 bool/float, offset 限 int64; (3) FTS query 最长 1000 字符; (4) list_meetings 改 `julianday` 正确排序不同时区 offset; (5) FTS 排序末尾加 `u.id` 全序.
  smoke 全绿: meeting list/filter/page, 3 类 hydrate, FTS global/filter/BM25/invalid syntax, ancestor CTE/depth/cycle; 专项普通 tuple connection + 跨时区排序 + strict int + FTS length 全绿; **W1 5/5 冒烟 0.16s 无回归**, ruff + mypy 双绿.
- 2026-07-22 · Task 25 ChromaDB 1.x API spike 验证完成:
  7 项测试覆盖 PersistentClient 创建/持久化/重启, add/query/where/upsert/update/delete/边界; 使用固定随机种子生成确定性向量, 显式传入 embeddings, 零外部 API/模型下载依赖, 全部走 tmp_path.
  **7/7 spike + W1 5/5 = 12/12 回归全绿, 目标文件 Ruff 全绿.** 首轮对抗审查发现 3 critical + 4 major 核心缺口并全修; 收敛审查无新增 critical/major.
  **关键发现**: (1) ChromaDB 1.5.9 支持 metadata list 值 + $contains 操作符 (架构 §4.4 "不支持 list" 假设基于 0.5, 可更新); (2) `add()` 重复 ID 静默跳过 (不覆盖), 需 upsert 语义时用 `collection.upsert()`; (3) 多字段 where 不接受同级多 key, 必须显式 `$and`.
  全仓基线补充: `ruff check .` 仍有 3 个与本 Task 无关的既存 unused-import (tests/conftest.py 1, test_pipeline_smoke.py 2); `mypy packages/` 仍有 mb_llm/client.py 2 个既存错误. Task 25 未修改这些文件.
  类型检查补充: 单独对第三方集成测试跑 mypy 暴露 ChromaDB 1.5.9 stubs 与运行时 API 不一致的 49 项错误, 不作为项目门禁通过项声明.
  ADR-004 验证结论已更新; 为 Task 26 `chroma_repo` 提供决策依据.
- 2026-07-22 · Task 26 `mb_storage.chroma_repo` + ADR-007 完成:
  稳定 cosine `mb_chunks`、预计算 embedding map、全量前置校验、record-level upsert、typed dense query/get、显式 `$and` filters、embedder version 隔离、分页 ID scan、精确 ID/meeting delete、幂等 client close 全部落地.
  Metadata 固化 unknown project sentinel/unknown time=0/首 speaker/CSV topic/citation intersection；结果 hydration 防缺列、错位及 ID/meeting/level/seq 不一致.
  顺带完成既定 W2 provenance validator: Pass1 含任一 missing utterance ID 整 draft 跳过；Pass2 entity meeting + citation subset 强校验；Pipeline latency 保留未 round 正值.
  4 轮审查: 首轮双 agent 共 9 major（另有 2 个超出 Task 26 的 schema/saga 设计项）全部当前范围修复；收敛 2 major（np.float32、raw-derived chunk）和最终 1 major（逐分量 float32 underflow）全修，最终 verify `[]`.
  **39/39 pytest 全绿；目标文件 Ruff 全绿；chroma_repo focused mypy 全绿；git diff --check 无 whitespace error.**
  ADR-007 明确 collection rename 不是 merge，Task 27 改走 stable-main record-level saga 设计。
- 2026-07-23 · Task 27 `mb_storage.saga` + ADR-008 完成:
  SQLite durable 三状态 (`ingested|ready|failed`) + CAS；Chroma request 在 SQLite commit 前冻结为不可变 `PreparedChunkUpsert`，避免 one-shot iterable/可变 PipelineOutput 被二次读取；成功 CAS ready，普通失败先 CAS failed 再精确 ID 补偿，未知 durable state fail-closed 不删除；BaseException 透传给 Task 28。
  正常 meeting list/FTS/by-meeting hydrate 默认只暴露 ready，reconcile 诊断可显式读取 non-ready；ready duplicate 幂等返回，ingested/failed 拒绝自动重写。
  双 agent 首轮审查发现 mutable input TOCTOU、非 ready hydrate 泄露、prepared 内部 list 可变、补偿 observability 等问题并修复；`sqlite_repo.insert_meeting` transaction cleanup 扩展到 BaseException rollback/re-raise。
  **15/15 saga tests；39/39 Task 26 storage/pipeline regressions；54/54 全仓 pytest；目标 Ruff、focused mypy、VS Code diagnostics、git diff --check 全绿。**
  Task 28 接手 exclusive reconcile：扫描 ingested/failed、清理 orphan/partial Chroma、处理崩溃中间态。
- 2026-07-23 · Task 28 `mb_storage.reconcile` 完成，W2 Storage 收官:
  新增 `reconcile_meeting`/`reconcile_all` + `ReconcileResult`; exclusive startup 下扫描 ingested/failed。无 durable manifest 时不猜测 Chroma 完整度：zero records 保持现状，any records 做 meeting-wide cleanup，ready/missing 跳过。
  dry-run 只报告不修改；单场错误隔离为 `errors=1` 并继续 batch scan；日志仅含 meeting_id/status/count/error type。`mb_storage.__init__` 导出公共 reconcile API。
  **11/11 reconcile tests；reconcile+saga+Chroma+spike+pipeline 65/65；目标 Ruff + focused mypy + git diff --check 全绿。**
  双 agent 审查覆盖算法/分页/并发独占/crash safety/Chroma API/test gaps；W2 Task 21-28 全部完成，下一步 W3 Retrieval。
- 2026-07-23 · W3 Task 29 `mb_retrieval.hybrid` 完成:
  `hybrid_retrieve` 入口：query embedding 由调用方预计算 → Chroma dense top-50 L1 + jieba tokenized FTS5 BM25 top-50 L1 → 等权 RRF (k=60) → 30 天半衰期 time decay → top-8 RetrievedChunk。
  关键设计：密集+稀疏通道对齐为 L1 一致粒度，避免 L2 mapping 无 manifest 问题；jieba 分词后 OR 连接 + 长度截断防 FTS5 1000 字符溢出；FTS5 异常降级为仅密集通道；`_speaker_name` 空串 guard；`_meeting_timestamp` 假值安全前馈。
  单 agent 首轮审查发现：FTS5 溢出 ValueError 未捕获、密集通道无 status 过滤、`started_at` 假值回退、speaker 空串 schema 违反、`_tokenize_query` 双重验证。全部修复。
  **18/18 retrieval tests；retrieval+storage+pipeline 82/82 全仓 pytest；目标 Ruff + focused mypy + git diff --check 全绿。**
  下一步 W3 前端：Streamlit UI 多页面重构 + 持久化 Ingest 页面。
- 2026-07-23 · W3 Task 30 Streamlit services + durable Ingest 完成:
  将 W1 单体 `streamlit_app.py` 重构为 `st.navigation` 多页面入口；新增 durable Ingest、ready meeting list、meeting detail 三页；页面只 import `apps.web.services`。
  `services` 集成 pipeline/embedding/saga/query/lifecycle；ResourceContext 用共享 RLock 串行所有共享 SQLite/Chroma/embedding 操作；ExitStack 保证 partial startup 释放；每次 ingest 创建并 `aclose` 独立 LLMClient，避免跨 event loop transport 复用。
  隐私 consent 文本按配置 data_root/provider 版本化；上传 1MB / 文本 40k 上限，拒绝 NUL/未知编码；startup reconcile error 在侧边栏可见。
  1 agent 对抗审查发现 process-global unlocked resources critical、LLM cross-loop、daemon job ownership、partial startup leak、input size、import denylist、hard-coded consent 等；当前 Task 修复 critical + lifecycle/thread/input/import/privacy，recovery operation/job registry 延后后续任务。
  **8 web tests（service ingest/query/lifecycle/import allowlist）+ 全仓回归；Ruff + focused mypy 绿。**
- 2026-07-26 · **W3.5 Task 31** ADR-009 时态语义 + SQLite v1->v2 迁移:
  `_resolve_temporal_context` 统一 meeting_date/source/IANA 时区/表达式; source `started_at`
  优先于 Pass1 推断, 无可信日期留 None **不回退 created_at**; `Pass1Result.meeting_date`
  AwareDatetime->date (frozen-schema 变更授权); `Commitment.deadline_expression`;
  `RetrievedChunk.meeting_date` nullable; 默认时区 Asia/Shanghai; `migrate_schema` 用
  `PRAGMA user_version` 事务幂等 + column_exists + 拒 future schema。双 agent 审查收敛。
- 2026-07-26 · **W4 Task 32** Pass4 摘要持久化: meetings 加 `meeting_summary` + `tldr_json`
  (schema v2); `insert_meeting` 写 Pass4 产物; `MeetingRecord` + `get_meeting_detail` 投影。
- 2026-07-26 · **W4 Task 33** Recovery reset workflow: `reset_meeting` 删 stuck 会议
  (SQLite 级联 + Chroma), 拒 ready; `list_stuck_meetings`; list 页 reset 按钮 + ingest 页提示。
- 2026-07-26 · **W4 Task 34** 跨会议 QA + CitationEnforcer: `ask_question` hybrid_retrieve
  -> AnswerDraft -> `_enforce_citations` 校验 source.chunk_id 在检索上下文 (幻觉重试 2 轮,
  仍失败 degraded); 4_qa chat 页 (project filter + in-session history + 引用 popover)。
- 2026-07-26 · **W5 Task 35** Commitment tracker 状态机: `run_commitment_tracker` (LLM 配对
  open commitments vs 新会议 chunks -> StateTransition, 幻觉护栏 commitment_id/chunk_id
  不在集合即跳过) + `run_due_date_scan` (RULE: PENDING 超期 -> UNKNOWN);
  `append_state_transition` 同事务更新 current_state; `make_transition_id`。
  **未自动挂 ingest** (仅测试调用)。
- 2026-07-26 · **W5 Task 36** Commitment Kanban: 5_kanban 4 列 (PENDING/DONE/MODIFIED/UNKNOWN)
  + metric 行; `list_all_commitments` 分组; `CommitmentsByState` model。
- 2026-07-26~28 · **bugfix** (PR 合并, 未跑对抗审查): 日期解析 (search 改非 fullmatch) /
  Pass2 跨 chunk 去重 prompt / Pass4 摘要过长减长度 / Pass2 strict utterance whitelist /
  eval rate-limit guard (3s sleep) / smart quotes merge artifact。**引入 29 ruff + 2 mypy 回归** (§7.4)。
- 2026-07-28 · **文档补登** (本次): TECHNICAL.md §3 加 §3.21 hybrid (Task 29 之前漏登) +
  §3.22 commitment_tracker + §3.23 apps.web.services; §3.13/3.14/3.16 inline 补时态/迁移/新 API;
  §4.5 加 ADR-009; §6.1 加 W3/W3.5/W4/W5 行; §6.2 加 Task 31-36 + bugfix 行; §6.3 推进 next step;
  §7.4 记回归债; plan tracker + 外层 CLAUDE.md 同步。**按用户指示暂免对抗审查, 仅更新文档**。
  当前: 102 tests pass, ruff 29 errors + mypy 2 errors 待清。
- 2026-07-28 · **清回归债** (本次, 同日): ruff 29->0 + mypy 2->0 (含修复后被揭露的既存 10 个)。
  真 bug 修 3: (1) `embedding.py` `__all__` 误列方法名 `embed_batch`/`embed_batch_cached` (实为类方法);
  (2) `sqlite_repo.py::delete_meeting` rollback `except Exception:` 漏 `as exc` 致 NameError;
  (3) `streamlit_app.py` nav 只注册 3 页, `4_qa.py`/`5_kanban.py` 未接进 `st.navigation` (Task 34/36 遗漏)
  + 死变量 `pages` 残留 -> 补成 5 页 nav。
  merge artifact 修 1: `schema.py` 重复定义 `DEFAULT_DB_FILENAME`/`MIN_SQLITE_VERSION`/`_log` (Task 31, 删后者)。
  类型修: `client.py:394` resp 重复注解; `client.py:577` openai create overload (type: ignore);
  `commitment_tracker.py:184` to_state Literal (运行时已校验); `ingest.py:171` embeddings ndarray;
  `1_ingest.py:134` persist_result attr。配置: 加 `[tool.mypy]` (jieba override + warn_unused_ignores)
  + `apps/__init__.py` (消 namespace 双名歧义)。
  **当前: 102 tests pass, ruff 0 errors, mypy 0 errors (46 files)。三绿。**
- 2026-07-29 · **Task 37 综合分析闭环**:
  (1) ingest service 挂 CommitmentTracker: `persist_meeting` 成功且 `disposition=="created"` 后,
  于 `with lock` 内 `asyncio.run(run_commitment_tracker(conn, chroma, output.l2_chunks,
  meeting_id, llm, project_id=...))` 配对同项目 open commitments vs 新会议 L2 chunks;
  对称 `pipeline_runner` 加 `tracker_runner` 注入参数 (默认新建独立 LLMClient+aclose, 注入时
  llm=None 零真实 API); `already_ready` 不重复跑 (避免重复 StateTransition); tracker 失败
  `_log.warning` 不阻断 ingest (persist 已成功)。
  (2) 2_meeting_list + 5_kanban 加 sidebar project filter (复用 4_qa inline strip+空串->None
  模式, service `list_ready_meetings`/`list_all_commitments` 已支持 project_id)。
  修 1 个测试 bug: tracker 调用改全关键字传参 (mock `**kwargs` 收不到位置参数致 TypeError)。
  落地: apps/web/services/ingest.py + pages/{2_meeting_list,5_kanban}.py +
  tests/web/test_services_ingest.py (happy path 改 + 3 新用例)。
  **105 tests pass (新 3), ruff 0, mypy 0。** "多场会议存进项目 -> 综合分析"闭环:
  ingest 归项目 + 跨会议 QA (带引用) + 承诺自动跨会议追踪 + 列表/看板按项目筛。
- 2026-07-29 · **Task 38 项目可见性**:
  用户试用发现: 导入页 project_id 是裸 text_input, 拼错即静默建新项目 (`_ensure_project`
  INSERT OR IGNORE), 且无项目列表页/查询函数。
  (1) `sqlite_repo.list_projects(conn) -> list[ProjectRecord]`: LEFT JOIN meetings 只算
      status='ready' (ingested/failed 不计数), 空项目也返回, created_at DESC。`ProjectRecord`
      (id/name/meeting_count/created_at) frozen slots。
  (2) service facade `list_projects(conn, *, lock)` + `__init__.py` 导出。
  (3) 1_ingest text_input -> selectbox (不归属/已有项目/➕新建), 杜绝拼错分家。
  (4) 2_meeting_list 顶部加项目概览区卡片 grid (name + meeting_count + 筛选按钮, 点击联动
      sidebar selectbox); sidebar text_input -> selectbox (全部/项目们)。
  落地: sqlite_repo.py + services/{meetings,__init__}.py + pages/{1_ingest,2_meeting_list}.py
  + tests/web/test_services_meetings.py (3 新用例: 空/只算ready/排序)。
  **108 tests pass (新 3), ruff 0, mypy 0。** 项目成为一等可见公民。
- 2026-07-29 · **Task 39 会议复制 + 前置查重** (ADR-010 Superseded):
  用户需求"同一场会议可属不同项目"。合成主键方案 (6 表重建+110 处查询改+200+测试改) 风险过高
  (SQLite FK 必须指向唯一列, meetings.id 降级后子表 FK 全失效), 改用**复制方案**:
  (1) `sqlite_repo.copy_meeting_to_project(conn, src_mid, target_project_id)`: 读源会议全量 +
      SQL REPLACE(old_mid, new_mid) 换所有 ID 前缀 (utterance/decision/commitment/participant +
      内部引用 supporting_utterance_ids/parent_decision_id/source_utterance_id) + 插入新 project_id
      下 + status 直接 ready + FTS5 sync; 单事务失败 rollback; 源需 ready; 幂等 (同源同 target 二次复制算出同 new_mid)。
  (2) `chroma_repo.copy_chunks_by_meeting`: 读源 chunks (含 embeddings) -> chunk_id 换前缀 +
      metadata.meeting_id 换新 -> 向量值不变 upsert (不调 SiliconFlow)。
  (3) `3_meeting_detail` 加「复制到其他项目」expander (selectbox 选目标项目 + 按钮)。
  (4) ingest 前置查重: pipeline 前算 meeting_id 查库, 命中 ready 跳过 pipeline 省 3 分钟,
      命中 ingested/failed 提示 reset (省 API 成本)。
  ADR-010 标 Superseded (原合成主键设计保留作参考, make_meeting_pk + RawTranscript.meeting_pk
  字段保留 additive)。落地: sqlite_repo.py + chroma_repo.py + services/{meetings,__init__,ingest}.py
  + pages/3_meeting_detail.py + tests/web/test_services_{meetings,ingest}.py (新 2 用例)。
  **110 tests pass (新 2), ruff 0, mypy 0。** 复用 LLM 结果+向量, 不跑 pipeline。
- 2026-07-30 · **Task 40 事项人工审核** (方式 B: 入库后可删):
  LLM 提取 decisions/commitments 会误抽 (如 "打开摄像头" 被当成 commitment 待办)。
  不拆分 ingest 原子流程, 在会议详情页给每条 decision/commitment 加删除按钮, 误抽直接删。
  (1) `sqlite_repo.delete_commitment(conn, cid)`: 单事务删 commitment + 连带删 state_transitions
      历史 (用户已确认连带删); 不存在 no-op 返回 False (幂等)。不更新 Chroma has_commitment
      flag (检索优化项非正确性项, QA 按内容检索不靠 flag; 记 §7 近似)。
  (2) `sqlite_repo.delete_decision(conn, did)`: 单条删; child 的 parent_decision_id
      因 ON DELETE SET NULL 变 NULL。
  (3) service facade delete_commitment/delete_decision (with lock) + __init__ 导出。
  (4) 3_meeting_detail 决议/承诺 tab 每条加「删除」按钮 (columns 布局, 文字左按钮右)。
  落地: sqlite_repo.py + services/{meetings,__init__}.py + pages/3_meeting_detail.py
  + tests/web/test_services_meetings.py (新 2 用例: cascade history / 不影响其他)。
  **112 tests pass (新 2), ruff 0, mypy 0。** 误抽事项用户可一键删除。
- 2026-07-30 · **Task 41 项目页 + 从其他项目导入 + 列表点击进详情**:
  痛点: (1) 会议列表无点击入口, 要手复制 meeting_id; (2) 复制功能藏在详情页, 用户希望
  反向在目标项目点"从其他项目导入"。
  (1) 新增 `6_projects.py` 页 (侧边栏第 6 页 "项目"): 项目列表视图 (新建项目 + 卡片grid,
  每卡「进入」/「导入」按钮) + 项目详情视图 (本项目会议列表 + 「从其他项目导入」展开区:
  selectbox 列其他项目所有 ready 会议, 选源 copy_meeting 到本项目)。两视图用 st.query_params
  project_id 切换。
  (2) 2_meeting_list 会议标题改 `st.button`, 点击设 query_params[meeting_id] + st.switch_page
  跳 3_meeting_detail (详情页已支持读 query_params)。
  (3) test_page_imports 白名单加 pathlib (page 用 Path 构造 switch_page 路径)。
  落地: apps/web/pages/{6_projects,2_meeting_list}.py + streamlit_app.py + tests/web/test_page_imports.py。
  **112 tests pass, ruff 0, mypy 0 (47 files)。6 pages。**
- 2026-08-10 · **Task 43 时间线会议级粒度 + 导入填日期**:
  之前时间线用 created_at (导入瞬间) 导致事件挤一起。改为会议级粒度 + 用户填日期。
  (1) 1_ingest 加 date_input "会议发生日期 (可选)", 透传 pipeline。
  (2) pipeline `_resolve_temporal_context` 加 meeting_date_override 参数, source='user_input'
      优先于 source_started_at/transcript_inferred。MeetingDateSource Literal 加 'user_input'。
  (3) list_project_timeline 改返回会议级 TimelineEvent (event_time/meeting_id/title/
      meeting_date/meeting_summary/decisions/pending_commitments/done_commitments),
      每会议聚合它的 decisions + commitments, 按 meeting_date DESC 排序。
  (4) 6_projects SVG 改: 每会议一个圆形标记 (不同颜色), 按 meeting_date 比例分布在箭头上,
      hover 弹卡显示标题/日期/决策/承诺。零日期项目等距分布。删旧 fine-grained 渲染。
  落地: 1_ingest.py + 6_projects.py + ingest.py + pipeline.py + schemas.py + sqlite_repo.py
  + tests/web/test_services_meetings.py。
  **117 tests pass, ruff 0, mypy 0。** 时间线按真实日期比例分布, 不再挤一起。
- 2026-08-18 · **bugfix 新建项目未入库**:
  用户试用发现: 6_projects 页点「新建项目」后项目列表不更新。根因是 Task 41 的新建按钮只写
  `st.query_params["project_id"]` (跳详情视图), 从未 INSERT projects 表, 所以 list_projects 永远读不到。
  (1) `sqlite_repo.create_project(conn, project_id, *, name=None) -> bool`: 公共 API, 显式入库,
      `INSERT OR IGNORE` 幂等 (重复建同 id 返回 False 不报错), 空 id 抛 ValueError; 区别于
      `_ensure_project` (会议插入时的隐式兜底)。
  (2) service facade `create_project(conn, *, project_id, name, lock)` + __init__ 导出。
  (3) 6_projects 新建按钮改先 `create_project` 再设 query_params 跳详情。
  落地: sqlite_repo.py + services/{meetings,__init__}.py + pages/6_projects.py
  + tests/web/test_services_meetings.py (新 3 用例: 入库可见/幂等+空 id 拒绝/自定义 name)。
  **134 tests pass, ruff 0, mypy 0。**
- 2026-08-18 · **Task 44 手动完成/编辑承诺 + Kanban 四栏数据源修正**:
  用户需求: 全局 + 项目承诺看板的每张待办卡片加「完成」「编辑」按钮。
  (1) `sqlite_repo.complete_commitment(conn, id) -> bool`: 追加 StateTransition(current→DONE,
      trigger=MANUAL, confidence=1.0) 并更新 current_state; 已 DONE/不存在幂等返回 False;
      transition seq 按条数 COUNT+1 递增 (避开 commitment_tracker/due_date_scan 硬编码 seq=1
      撞 PRIMARY KEY 的坑)。
  (2) `sqlite_repo.update_commitment(conn, id, *, content, owner, deadline) -> bool`: 编辑
      content/owner/deadline, 空 content 抛 ValueError, owner 经 `_resolve_or_create_participant`
      反查/补建 participant, 单事务。
  (3) 修 Kanban 数据源 bug: `list_all_commitments` 原来调 `list_open_commitments` (只扫 PENDING),
      DONE/MODIFIED/UNKNOWN 三栏永远为空 —— 新增 `sqlite_repo.list_commitments` (全状态) 替换。
  (4) 5_kanban + 6_projects 每张卡片加「完成」(非 DONE 才显示) +「编辑」(st.dialog 弹窗,
      编辑 content/owner/deadline, 日期未变保留原时刻)。
  落地: sqlite_repo.py + services/{meetings,__init__}.py + pages/{5_kanban,6_projects}.py
  + tests/web/test_services_meetings.py (新 3 用例)。
  **137 tests pass, ruff 0, mypy 0。** Kanban 可手动完成/编辑承诺, 四栏真实可见。
- 2026-08-20 · **PR #8 合并 (同事 wyj070323-hub): 会议删除 + 导入页新建项目落库 + 会议名称兜底**:
  (1) 会议列表每场 ready 会议加「删除」popover (二次确认, 不可恢复): 存储层拆出
      `delete_meeting_any` (任意 status 破坏性原语, 幂等), 原 `delete_meeting` 保持
      恢复路径 gate 契约 (拒绝 ready); service 层 `services/recovery.delete_meeting`
      只收 ready, 先删 Chroma chunks 再删 SQLite 级联。
  (2) 导入页「新建项目」显式落库 (1_ingest 建 project 先 `create_project` 再 ingest)。
  (3) 会议名称兜底: pipeline `_resolve_meeting_title` (Pass1 标题 -> Pass4 tldr[0] ->
      首条 utterance 截 50 字 -> 「未命名会议」), `_run_pass4_safe` 改返回
      `(Pass4Result, succeeded)`; 落库不再出现 "(untitled meeting)"。
  (4) `upsert_project_summary` 补显式事务 commit (修共享连接事务泄漏 -> 下一次
      insert_meeting BEGIN 报错的 bug)。
  (5) UI 文案「项目 ID」->「项目名称」。
  **冲突解决**: 与 Task 44 的 `create_project` 重叠 -- 取 bool 返回值 (Task 44) +
  显式事务 commit (PR #8); services facade 取 bool 版; 测试两侧合并为 2 用例。
  落地: 见 git log `Merge PR #8` (0e83a06)。
  **合并后 145 tests pass, ruff 0, mypy 0。**
- 2026-08-01 · **Task 42 项目级总结 + 进度视图** (ADR-011):
  产品定位: 项目进行中任意人加入, 通过项目概况+进度跟踪快速上手。避开与腾讯会议单会议总结竞争。
  (1) `run_project_summary` Pass: 读项目下 ready 会议的 Pass4 摘要+决策+承诺, LLM 聚合成
      ProjectSummary (project_summary 300-2500 字 + tldr 3-5 条 + key_decisions + open_commitments)。
      基于已有摘要二次聚合, 不重读原文 (省 token)。
  (2) schema v3: projects 加 summary/summary_tldr_json/summary_updated_at 列 (ALTER 幂等)。
  (3) ingest created 后自动更新项目概况 (对称 tracker, 失败不阻断; project_summary_runner 注入)。
      copy 不自动触发 (保持纯同步)。
  (4) 6_projects 项目详情视图: 概况区 (summary+tldr+更新时间) + 仪表盘 (会议数/待办/已完成/超期)
      + 时间线 (会议导入/决策做出/承诺状态变化, time DESC)。
  (5) LLMClient + FakeLLM pass_name Literal 加 'project_summary'。
  修 2 bug: FakeLLM pass_name 缺 project_summary; timeline SQL cm.content 应为 c.content。
  落地: schemas.py + passes/project_summary.py + schema.py (v3) + sqlite_repo.py +
  services/{ingest,meetings,__init__}.py + pages/6_projects.py + llm/{client,testing}.py +
  tests/web/test_services_meetings.py (新 5 用例) + docs/adr/011。
  **117 tests pass (新 5), ruff 0, mypy 0 (48 files)。** 项目级总结闭环。
| 011 | 项目级总结 (基于摘要二次聚合 + 滚动更新) | Accepted |
- 2026-08-26 · **阶段 A 矛盾检测 + 决策路径 (Step 0-6, ADR-012)**:
  产品定位: 竞品调研确认「跨会议矛盾检测/决策路径」是开源空白, 落地 Pass3 能力。
  (1) Step 0: ADR-012 (增量配对非一次性全量 + MVP 2 类 + facts 推迟阶段 B)。
  (2) Step 1: schemas 加 Contradiction/ContradictionDraft + 5 别名; ids 加 make_contradiction_id。
  (3) Step 2: contradictions 第 9 张表 + mapper + 5 repo 函数 (ON CONFLICT(id) 幂等)。
  (4) Step 3: run_contradiction_detector 增量配对 + 幻觉护栏 + 幂等 + decision_reversal 副作用。
  (5) Step 4: ingest 接线 (contradiction_runner 注入) + lifecycle 启动 run_due_date_scan。
  (6) Step 5: meetings facade + 7_contradictions 页 (矛盾列表 + 决策路径)。
  (7) Step 6: 补 test_contradictions.py (storage) + 双 agent 对抗审查。
  审查发现并修复 (3 major + 3 minor/nit):
  - INSERT OR IGNORE → ON CONFLICT(id) DO NOTHING (不吞 FK/CHECK 违反)
  - set_decision_parent 解耦插入 (幂等自愈父链) + 同次覆盖 log.warning
  - project_id=None 早退 (项目内语义); _fmt_decision/_fmt_commitment 补字段
  - BEGIN 移 try 对齐现有写入口; schema.py 头注释更新表/CHECK/SET NULL 数
  已知限制: copy_meeting_to_project 不复制矛盾; existing 实体列表无上限 (待加 cap)。
  落地: git log Step 0/3/4.1/4.2 (13a9b4b) + PR #13 Step 5 合并 (bc6ad30)。
  **163 tests pass (新 18), ruff 0, mypy 0。** 矛盾检测/决策路径闭环。
- 2026-08-26 · **阶段 B 时序事实层 (Step 0-6, ADR-013)**:
  产品定位: 竞品调研「时序事实层」——回答「目标人群 7 月 Z 世代、8 月改 25-35 岁, 是哪次会议定的」。
  借 graphiti 的「有效区间 + 冲突作废」范式落在 SQLite, 不引 Neo4j。补齐阶段 A 没做的 factual/stance。
  (1) Step 0: ADR-013 (7 条决策: post-ingest 抽取 / triple 约定 / valid_from=meeting_date /
      半开区间 / 身份键 strip+casefold / 幂等 id / 无 project_id)。
  (2) Step 1: schemas 加 Fact/FactDraft/FactId; ids 加 make_fact_id。
  (3) Step 2: facts 第 10 张表 (无枚举 CHECK) + mapper + 3 repo 函数。
  (4) Step 3: run_fact_extractor LLM 抽取 + _reconcile_facts / _detect_fact_contradictions 纯规则。
  (5) Step 4: ingest 接线 (fact_extractor_runner 注入)。
  (6) Step 5: list_facts facade + 8_facts 页 (事实时间线)。
  (7) Step 6: 补 test_facts.py + test_fact_extractor.py + ingest 测试; 双 agent 对抗审查。
  审查发现并修复 (1 critical + 5 minor/nit):
  - insert_fact INSERT OR IGNORE → ON CONFLICT(id) DO NOTHING (复现阶段 A 的 critical)
  - value strip 归一化; reconcile 内 old_fact 去重 (避免多 drift)
  - _reconcile/_detect 加 project_id=None 早退; insert_contradiction 返回值检查; 注释行号
  已知限制: facts 不参与 copy; quote 无 substring 护栏; value 措辞变化产生假矛盾 (D6)。
  落地: PR #14-18 (同事 A 部分) + Step 5/6 (本地)。
  **174 tests pass (新 11), ruff 0, mypy 0。** 时序事实层闭环。
