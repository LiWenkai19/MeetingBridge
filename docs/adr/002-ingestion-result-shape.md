# ADR 002: 摄入降级 (Degradation) 内嵌 RawTranscript

- 状态: Accepted (取代原 v1: "IngestionResult 允许阶段二扩字段")
- 决策日期: 2026-07-18
- 决策者: A 同学 + Task 1b review agent (契约) + Task 1b review agent (跨 schema)

## 上下文

Task 1b 起草时设计了独立类型 `IngestionResult { transcript, degradations, elapsed_ms }`
作为 `IngestionAdapter.fetch()` 的返回。两位独立审查者一致指出:

1. 架构文档 §4.1 line 218 明确 Protocol 签名 `fetch(self) -> RawTranscript`,
   这是永久基座 #2 的一部分 (架构 §3 line 33)。
2. line 221 里 `IngestionResult.degradations` 只是描述性提及,不构成 Protocol 契约。
3. 保留 IngestionResult 的替代路径都糟糕:
   - **A. 让 adapter 实现两个方法** → 契约分裂,degradations 一致性问题。
   - **B. 改 Protocol 为 `fetch() -> IngestionResult`** → 违反永久基座,需要架构文档改。
4. 原 ADR-002 v1 自己也承认 "IngestionResult 不是 adapter 契约面",实际上是把
   契约挖了个洞出来。

## 决策

**删除 IngestionResult**,把 `degradations` 与 `metrics` (含 elapsed_ms) 折进
RawTranscript 本身:

```python
class RawTranscript(MBBaseModel):
    meeting_id: str
    source: SourceInfo
    meta: MeetingMeta
    utterances: list[Utterance]                              # required (no default)
    platform_summary: PlatformSummary | None = None
    provenance: Provenance
    degradations: list[Degradation] = []                     # 从 IngestionResult 折入
    metrics: dict[str, int | float] = {}                     # 逃生舱,W1 至少写 elapsed_ms
```

配套决策:

1. **`ingestion_warnings: list[str]` 字段删除** (Task 1a 前版本引入的双轨设计
   已被 review 判定为不必要重复),Degradation 是唯一渠道;UI 若需人类可读文本
   用 `f"{d.category}: count={d.count}"` 渲染。
2. **`utterances` 改回 required** (去掉 default_factory=list): adapter 若无法解析
   必须抛 `IngestionRejectedError` (Task 10 落地),而不是返回空 transcript。
   罕见的"platform_summary 有内容但 utterances 全部失败"场景仍可显式构造空列表,
   但 `Provenance` 三字段强制全 0.0 (由 model_validator 校验)。
3. **两个 model_validator 加进 RawTranscript**:
   - `_check_utterance_id_prefix`: 每条 utterance_id 前缀 = meeting_id + '#'
   - `_check_empty_utterances_provenance`: 空 utterances → provenance 全 0.0
4. **Degradation 加 `_check_severity_matches_category` model_validator**: category ×
   severity 强制映射 (`non_text_char_high` 只允许 error, `duplicate_meeting_id`
   只允许 info, 等)。

## 保留可扩展性

RawTranscript.metrics 是 `dict[str, int | float]` 逃生舱,阶段二加
`token_count / cost_usd / retry_count / http_latency_ms` 时不改 schema,直接写 key。
这解决了 IngestionResult.elapsed_ms 单一字段裸放的散乱风险。

## DegradationCategory 枚举 (Task 1b 从 7 扩到 9)

从架构 §4.1 line 221-226 拆解 + review agent 补充:

| 值 | 来源 |
|---|---|
| `speaker_unknown_fallback` | §4.1 line 221 fallback |
| `timestamp_missing` | §4.1 line 221 隐含 |
| `language_detect_low_conf` | §4.1 line 224 语言检测 |
| `monologue` | §4.1 line 225 独白场景 |
| `non_text_char_high` | §4.1 line 226 乱码 >30% |
| `duplicate_meeting_id` | 架构 §3.1 line 141 幂等检查 |
| `encoding_repaired` | §4.8 隐私边界外的通用清洗 |
| **`utterance_dropped_empty`** (新增) | Utterance docstring 承诺的"清洗后为空丢弃" |
| **`parse_regex_failed`** (新增) | §4.1 line 221 启发式正则失败的兜底 |

阶段二**可以**加新枚举值 (加到 Literal + 更新 _CATEGORY_ALLOWED_SEVERITY);
**不能**改现有枚举值的字符串。

## category × severity 强制映射

见 `schemas.py::_CATEGORY_ALLOWED_SEVERITY`。UI 拒收 gate (W4) 直接依赖此映射:

- **error**: UI 阻塞并展示红色横幅 (只有 `non_text_char_high` 和 `parse_regex_failed` 可达)。
- **warn**: UI 展示黄色告警但允许继续。
- **info**: 仅记录,UI 静默。

Adapter 若给 category 传了不在映射内的 severity,Pydantic 直接 ValidationError,
防止 UI 层各自解释。

## 后果

- **Task 9 (IngestionAdapter Protocol)**: 签名严格是 `fetch() -> RawTranscript`,
  与架构 §4.1 line 218 完全对齐,零 diff。
- **Task 10a-e (UploadAdapter 实现)**: adapter 内部计算 `elapsed_ms` 后写入
  `transcript.metrics['elapsed_ms']`,写 degradations 后放入 `transcript.degradations`。
  不再有独立 IngestionResult。
- **UI (W4 Debug 面板)**: 消费 `transcript.degradations` (list) + `transcript.metrics`
  (dict);枚举时用 `typing.get_args(DegradationCategory)`。
- **原 ADR-002 v1 措辞已废弃**: IngestionResult 类型不存在。

## 保留的开放问题

- 阶段二拿到飞书/腾讯真实降级样本后,可能需要给 `Degradation` 加
  `utterance_range: tuple[int,int] | None` 字段定位问题区间;届时 additive 兼容。
- `metrics` 的 key 命名约定 (elapsed_ms / http_latency_ms / retry_count / ...)
  应在 W2 storage 落库前统一为一个常量集合 (`mb_core.schemas.MetricKey`),避免拼写漂移。
