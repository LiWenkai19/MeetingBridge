# MeetingBridge 技术文档

> **维护约定**: 每完成一个 Task 后追加/修改本文档相关章节 (§3 模块清单、§6 开发进度、必要时 §4 契约)。
> 权威架构见 `../docs/ARCHITECTURE.md`; 本文档记录**当前实际落地状态**, 与源码同步演化。

- **最后更新**: 2026-07-19 (W1 阶段 F · Task 19-20 完成, **W1 全部收官**; 4/4 冒烟测试 3.26s 通过)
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

**W1 已知限制** (阶段二演化):
- `cost_usd = 0.0` 硬编码 (W2 从 structlog trace 聚合)
- `total_char > 40000` fail-fast (W2 map-reduce 长会议分段并行)
- Pass2 串行 (架构 §4.3 line 267 prompt caching 复用, W2 可 `asyncio.gather` 提速)
- 无 progress_callback (W4 Streamlit UI 加)
- `model_used` 硬编码 "deepseek-chat" fallback (W2 从 llm/settings 拿)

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

### 6.1 W1 阶段总览

| 阶段 | Task | 状态 |
|---|---|---|
| **A: 骨架 + shared** | 0-5 | ✅ 全部完成 |
| **B: LLM + Embedding Gateway** | 6-8 | ✅ 全部完成 |
| **C: Ingest 层** | 9-12 | ✅ 全部完成 |
| **D: Chunker** | 13-15 | ✅ 全部完成 |
| **E: Pipeline 空壳** | 16-18 | ✅ 全部完成 |
| **F: 冒烟测试** | 19-20 | ✅ 全部完成 (4/4 test 绿, 3.26s) |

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

**累计**: **35 Task 完成, 52+ 轮独立 review, 消化 255+ findings** (含 13 critical / 59+ major)。**W1 全部收官, 5/5 冒烟测试 0.16s 通过**。

### 6.3 W1 收官验证

**冒烟测试通过 (5/5, 0.16s)** — `python -m uv run pytest tests/integration/test_pipeline_smoke.py -v`:
- `test_pipeline_multispeaker_happy_path`: Pass1 → 组装 → Pass2 → Pass4 主路径 (身份断言强绑 fixture)
- `test_pipeline_monologue_branch`: unique speaker=1 → fallback_hard_split, 跳过 Pass1 (精确队列 [pass2, pass4])
- `test_pipeline_pass1_llm_exception_fallback`: Pass1 异常 → to_l2_chunks 启发式兜底, chunk_source="heuristic"
- `test_pipeline_pass4_fallback_on_llm_error`: FakeLLM 队列耗尽 → placeholder Pass4Result (含 "失败")
- `test_pipeline_meeting_id_stable_across_runs`: 两次运行 meeting_id + utterance_id 完全一致

**下一步 (W2 起点, 待用户确认)**:
- Task 21+: Storage 层落地 (SQLite + FTS5 + Chroma), 消费 PipelineOutput 落表
- ADR-004 chromadb 1.x spike 需先跑 (Task 12 已标注前置)
- Streamlit UI (apps/web) 从 W3 起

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
- **架构 §5.1 line 507 `ingestion_warnings: list[str]`** → 已删, 由 Degradation 结构化替代 (ADR-002)
- **架构 §5.5 StateTransition 代码块缺 `commitment_id` 字段** → schema 已加 (Task 1d 落地),
  架构文档待补
- **架构 §4.5.2 line 385 "每次 transition 必须留 evidence_chunk_id"** → schema 只对 LLM
  trigger 强制, 架构文档措辞待澄清

### 7.3 Task 12 (mb-storage) 落地前需先跑 chromadb 1.x spike (ADR-004 验证清单)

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
