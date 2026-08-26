"""
MeetingBridge 数据 schema (永久基座)
=====================================

架构文档 §5 是权威定义;本模块严格按 §5.1-§5.5 落地,不擅自扩字段。
所有下游 (Pass/Retrieval/UI/Storage) 从这里 import 类型,不允许在别处重定义。

W1 冻结策略:
- Task 1a: 6 个基础 schema (SpeakerInfo/SourceInfo/MeetingMeta/Provenance/
           PlatformSummary/Utterance) + `MBBaseModel` 基类 + `Lang` 类型别名
- Task 1b: RawTranscript + Degradation + DegradationCategory (degradations 内嵌到
           RawTranscript,忠于架构 §4.1 line 218 `fetch() -> RawTranscript`)
- Task 1c: Chunk / Pass1-4 / MeetingExtraction / PipelineMeta
- Task 1d: RetrievedChunk / Answer / SourceRef / StateTransition

改动准则:
- 增字段: 允许 (要求带 default,不破坏向后兼容)
- 改字段类型/删字段: 需先写 ADR,再全栈搜引用改
- 溯源锚点 `utterance_id` 格式 (`meeting_id + '#' + zero-padded seq`) 一旦冻结不可改
- 时间字段一律 tz-aware (AwareDatetime),UTC 契约由 schema 层执行

Pydantic v2 用法约定:
- 所有 model 继承 `MBBaseModel` 以统一 `extra="forbid"` 等 config
- 所有 Field 用关键字形式 `Field(default=..., ...)` (避免与 default_factory 混淆)
- `from __future__ import annotations` 已启用;当前无自引用/循环引用,无需 model_rebuild
- **model 视为冻结**: `validate_assignment=True` 只捕捉 __setattr__,list.append 等
  in-place mutation 不触发校验。任何修改一律走 `model.model_copy(update={...})`,
  不要直接改 `.utterances.append(...)` 之类。Pass/Chunker/Adapter 都遵守此约定。
"""

from __future__ import annotations

from datetime import date
from types import MappingProxyType
from typing import Annotated, Any, Literal, TypeAlias
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)


# ─────────────────────────────────────────────────────────────────────
# 基类 & 类型别名 (一次冻结,全模块复用)
# ─────────────────────────────────────────────────────────────────────

# 语言标签: 会议整体语言 (MeetingMeta.language) 和单条发言语言 (Utterance.lang) 共用。
# 阶段二可能扩 "ja" / "unknown"; 新增枚举值时需同步检查:
#   - Pass1 detect 是否返回新值
#   - HybridRetriever where 过滤是否白名单化 language
#   - UI 语言下拉是否枚举 Lang (用 typing.get_args(Lang),不用 .__args__)
Lang: TypeAlias = Literal["zh", "en", "mixed"]


class MBBaseModel(BaseModel):
    """MeetingBridge 全部 schema 的基类。

    统一策略:
    - `extra="forbid"`: 拒收未声明字段。目标是"归一化" —— adapter/pass 层要显式
      白名单挑字段构造 model,不允许把 raw dict 直接 `model_validate` 塞进来。
    - `str_strip_whitespace=True`: 所有 str 自动 strip,消除粘贴带来的头尾空白/换行。
      **注意 v2 行为**: strip 在 length/pattern 校验之前应用,`"  a1b2c3d4e5f6g7h8#00042\\n"`
      会被静默 strip 后 pattern 通过,这是设计意图。
    - `validate_assignment=True`: 赋值时也走校验 (防止绕过构造的字段修改)。
      **不覆盖**: list.append / dict[k]=v 等 in-place mutation 不触发。
      开发约定: **model 视为冻结**,修改一律走 `model_copy(update={...})`。

    对 LLM structured output 的影响: OpenAI strict / Anthropic tool_use 都要求
    `additionalProperties: false`, extra="forbid" 生成的 JSON schema 兼容。
    """

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        validate_assignment=True,
    )


# ─────────────────────────────────────────────────────────────────────
# SpeakerInfo — 单个说话人的规范化标识
# ─────────────────────────────────────────────────────────────────────
class SpeakerInfo(MBBaseModel):
    """架构 §5.1 comment: `{display_name, normalized_id?, confidence}`.

    - `display_name`: 转写文件里出现的原始说话人字符串 (可能带空格/别名/'unknown')。
    - `normalized_id`: 跨会议消歧后的稳定 ID (Demo 期字符串匹配即可,W2+ 才做算法消歧);
      未消歧或匿名时留 None。
    - `confidence`: 说话人识别置信度 (0-1)。
      **缺省语义**: 若转写文件本身就带说话人名字 (srt/json 显式给出),视为可信,默认 1.0。
      正则解析失败 fallback 到 'unknown' 时,adapter 必须显式传 0.0,不要依赖默认值。
    """

    display_name: str = Field(..., min_length=1, max_length=500)
    normalized_id: str | None = Field(default=None)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


# ─────────────────────────────────────────────────────────────────────
# SourceInfo — 转写来源
# ─────────────────────────────────────────────────────────────────────
class SourceInfo(MBBaseModel):
    """架构 §5.1 comment: `{platform, adapter_version, fetched_at,
    external_id?, raw_payload_ref?}`.

    - `platform`: IngestionAdapter.source_platform 的取值,
      Demo 期只有 `'upload'` / `'paste'` / `'mock'`;阶段二加 `'feishu'` / `'tencent'`。
    - `adapter_version`: adapter 语义版本,方便重放/回归时区分不同解析规则。
    - `fetched_at`: **adapter 开始处理 raw payload 的时刻** (UTC, tz-aware)。
      与 RawTranscript.metrics.elapsed_ms 配合可推算完成时刻。
      不是会议本身的开始时间 (那是 MeetingMeta.started_at)。
    - `external_id`: 上游平台里的会议 ID (若有);粘贴/上传通常为 None。
    - `raw_payload_ref`: 原始 payload 落盘路径 (相对 `data_root`);
      None 表示未持久化原文。
    """

    platform: str = Field(..., min_length=1, max_length=64)
    adapter_version: str = Field(..., min_length=1, max_length=32)
    fetched_at: AwareDatetime = Field(...)
    external_id: str | None = Field(default=None, max_length=256)
    raw_payload_ref: str | None = Field(default=None, max_length=512)


# ─────────────────────────────────────────────────────────────────────
# MeetingMeta — 会议元信息
# ─────────────────────────────────────────────────────────────────────
class MeetingMeta(MBBaseModel):
    """架构 §5.1 comment: `{title?, started_at?, duration_sec?,
    language, participants[]}`.

    - `title`: 会议标题,粘贴/上传常为 None (Pass1 会回填)。
    - `started_at`: 会议真实开始时间 (**UTC, tz-aware**);上传 srt 通常拿不到,None。
    - `duration_sec`: 会议时长;若可从 utterances 最后一条 end_ms 推算,由 adapter 填。
    - `language`: **必填**,架构 §4.1 明说语言检测由 adapter 承担并写入 meta.language,
      fetch 结束时一定有值。fallback 策略在 adapter 层做 (默认 'zh' + 降 Provenance.text_confidence
      + 写 Degradation(category='language_detect_low_conf')),不通过 schema 放开为 Optional。
    - `participants`: 出席者的显式名单 (若上游提供);
      Demo 期通常空列表,Pass1 结束后由 `Pass1Result.participants` 覆盖真相。
    """

    title: str | None = Field(default=None, max_length=500)
    started_at: AwareDatetime | None = Field(default=None)
    duration_sec: int | None = Field(default=None, ge=0)
    language: Lang = Field(...)
    participants: list[str] = Field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────
# Provenance — 数据可信度自评
# ─────────────────────────────────────────────────────────────────────
class Provenance(MBBaseModel):
    """架构 §5.1 comment: `{timestamps, speakers, text_confidence}`.

    三个 0-1 float,给下游 (Chunker / UI 展示) 一个数据质量画像:

    - `timestamps`: 时间戳可靠度。srt/vtt 时间戳完整 -> 1.0;
      txt 只有部分时间戳 -> 0.5;完全无时间戳 -> 0.0。
    - `speakers`: 说话人识别可靠度。所有 utterance 都有明确 speaker -> 1.0;
      混杂 unknown 按比例扣;全独白 (无切换) -> 独白场景另判。
    - `text_confidence`: 文本置信度。ASR 若给出置信度就直接用;
      纯粘贴/上传假定为 1.0。

    **空 utterances 契约**: 若 RawTranscript.utterances 为空,三字段必须全部 0.0
    (表示 "nothing usable"),由 RawTranscript.model_validator 强制。
    """

    timestamps: float = Field(..., ge=0.0, le=1.0)
    speakers: float = Field(..., ge=0.0, le=1.0)
    text_confidence: float = Field(..., ge=0.0, le=1.0)


# ─────────────────────────────────────────────────────────────────────
# PlatformSummary — 平台自带摘要 (可选,阶段二对接前允许改)
# ─────────────────────────────────────────────────────────────────────
class PlatformSummary(MBBaseModel):
    """架构 §5.1 `platform_summary: PlatformSummary | None`,未展开字段。

    **TENTATIVE**: W1 无飞书/腾讯真实 payload 样本,当前字段是最小猜测;阶段二对接前
    此 schema 允许改动 (见 `docs/adr/001-platform-summary-tentative.md`)。

    - `summary_text`: 平台摘要正文 (可能是 HTML 富文本,由 adapter 决定是否清洗);
      有些平台只给要点无正文,故 Optional。
    - `key_points`: 平台生成的要点列表 (若上游支持)。
    - `platform`: 来源平台标签 (与 SourceInfo.platform 保持一致)。
    - `raw`: 平台原始 payload (逃生舱),便于阶段二对接时不丢字段。
    """

    summary_text: str | None = Field(default=None, min_length=1, max_length=50_000)
    key_points: list[str] = Field(default_factory=list)
    platform: str = Field(..., min_length=1, max_length=64)
    raw: dict[str, Any] | None = Field(default=None)


# ─────────────────────────────────────────────────────────────────────
# Utterance — 最小粒度发言 (L1 溯源锚点)
# ─────────────────────────────────────────────────────────────────────

# utterance_id 格式: <blake3-16hex meeting_id>#<zero-padded seq>
# - meeting_id 部分固定 16 hex (blake3(canonical)[:16], 见 mb_shared.ids)
# - seq 部分 5-10 位十进制 (W1 用 5 位 = 最多 99999 条 utterance,
#   45min 会议按每 3s 一条估算约 900 条,5 位远远够;10 位是阶段二扩展余量)
UTTERANCE_ID_PATTERN = r"^[a-f0-9]{16}#\d{5,10}$"


class Utterance(MBBaseModel):
    """架构 §5.1: **最小粒度 = 一次连续发言**;所有下游溯源锚定 `utterance_id`。

    - `utterance_id`: 格式 `<meeting_id:16hex>#<seq:5-10digits>`,
      例 `"a1b2c3d4e5f6g7h8#00042"`。schema 层用正则强制此格式,防止绕过
      `mb_shared.ids.make_utterance_id` 手写非法 ID。
      **前缀一致性**: 由 RawTranscript.model_validator 强制
      `utterance_id.startswith(meeting_id + '#')`。
    - `speaker`: 见 SpeakerInfo。
    - `start_ms` / `end_ms`: 相对会议开始的毫秒偏移;None 表示原始文件无时间戳。
    - `text`: 清洗后文本 (LLM 输入 / embedding 输入)。
      **adapter 责任**: 清洗后为空的 utterance 应由 adapter 主动丢弃并写
      `Degradation(category='utterance_dropped_empty')`,不要构造 Utterance 实例
      (schema 层 min_length=1 会 crash)。
      `max_length=20000` 防止 adapter bug 把整篇转写当一条 utterance 塞进来。
    - `text_original`: 若清洗过 (去重复空格、修正编码等) 保留原文;等于 text 时可 None。
    - `lang`: 单条发言语言;Pass1 前可为 None,由启发式 detect 填。
    - `tags`: Pass1 回填字段 (例: 章节标签、话题标签);W1 阶段固定空列表。
    """

    utterance_id: str = Field(
        ...,
        min_length=22,  # 16 + 1 + 5 = 最小合法长度
        max_length=64,
        pattern=UTTERANCE_ID_PATTERN,
    )
    speaker: SpeakerInfo
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, ge=0)
    text: str = Field(..., min_length=1, max_length=20_000)
    text_original: str | None = Field(default=None, max_length=20_000)
    lang: Lang | None = Field(default=None)
    tags: list[str] = Field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────
# Degradation & DegradationCategory — 摄入降级结构化上报
# ─────────────────────────────────────────────────────────────────────

# 降级类别 (架构 §4.1 line 221-226 列举的场景):
# - "speaker_unknown_fallback": 正则解析说话人失败, fallback 到 "unknown"
# - "timestamp_missing":        某些行无时间戳
# - "language_detect_low_conf": 语言检测置信度低,兜底填 "zh"
# - "monologue":                独白场景 (无说话人切换)
# - "non_text_char_high":       乱码/HTML 非文本字符占比 >30% (拒收前一步的降级)
# - "duplicate_meeting_id":     幂等命中已入库会议,跳过重复摄入
# - "encoding_repaired":        原文有编码问题,已尝试修复
# - "utterance_dropped_empty":  清洗后为空的 utterance 被 adapter 主动丢弃
# - "parse_regex_failed":       整行无法匹配启发式正则 (架构 §4.1 line 221 的兜底)
DegradationCategory: TypeAlias = Literal[
    "speaker_unknown_fallback",
    "timestamp_missing",
    "language_detect_low_conf",
    "monologue",
    "non_text_char_high",
    "duplicate_meeting_id",
    "encoding_repaired",
    "utterance_dropped_empty",
    "parse_regex_failed",
]

# category × severity 强制映射 (给 UI 拒收 gate 用):
# - "error": UI 应阻塞并展示红色横幅
# - "warn":  UI 展示黄色告警但允许继续
# - "info":  仅记录,UI 静默
# 用 MappingProxyType 包裹为只读视图,避免测试 monkeypatch 忘 restore 造成跨测试污染。
_CATEGORY_ALLOWED_SEVERITY: MappingProxyType[str, frozenset[str]] = MappingProxyType({
    "non_text_char_high": frozenset({"error"}),
    "duplicate_meeting_id": frozenset({"info"}),
    "monologue": frozenset({"info", "warn"}),
    "encoding_repaired": frozenset({"info", "warn"}),
    "speaker_unknown_fallback": frozenset({"warn"}),
    "timestamp_missing": frozenset({"info", "warn"}),
    "language_detect_low_conf": frozenset({"warn"}),
    "utterance_dropped_empty": frozenset({"info", "warn"}),
    "parse_regex_failed": frozenset({"warn", "error"}),
})


class Degradation(MBBaseModel):
    """架构 §4.1 line 221 提到的结构化降级上报,内嵌到 RawTranscript.degradations。

    - `category`: 见 DegradationCategory。
    - `count`: 该类事件在本次摄入中的**独立触发次数**。
      对整场一次性事件 (monologue / duplicate_meeting_id / language_detect_low_conf)
      固定为 1;对逐行/逐 utterance 事件是命中次数。
    - `sample`: 一条代表性样本文本 (最长 200 字,给 UI 展示时截断);
      不是所有 category 都有意义 (如 monologue),留 Optional。
    - `severity`: 'info' | 'warn' | 'error';影响 UI 展示颜色和是否阻塞。
      **强制映射**: 见 _CATEGORY_ALLOWED_SEVERITY,由 model_validator 校验;
      例 non_text_char_high 只允许 error, duplicate_meeting_id 只允许 info。
    """

    category: DegradationCategory
    count: int = Field(..., ge=1)
    sample: str | None = Field(default=None, max_length=200)
    severity: Literal["info", "warn", "error"] = Field(default="warn")

    @model_validator(mode="after")
    def _check_severity_matches_category(self) -> Degradation:
        allowed = _CATEGORY_ALLOWED_SEVERITY.get(self.category, frozenset())
        if self.severity not in allowed:
            raise ValueError(
                f"Degradation category={self.category!r} 只允许 severity in "
                f"{sorted(allowed)}, 收到 {self.severity!r}"
            )
        return self


# ─────────────────────────────────────────────────────────────────────
# RawTranscript — 摄入归一化后的完整转写 (永久基座 #1)
# ─────────────────────────────────────────────────────────────────────

# meeting_id 格式: blake3(canonical_content)[:16]
# canonical_content 由 adapter 生成 (通常是清洗后的所有 utterance.text 顺序拼接),
# 保证同一份内容 = 同一 meeting_id (幂等)。
MEETING_ID_PATTERN = r"^[a-f0-9]{16}$"


class RawTranscript(MBBaseModel):
    """架构 §5.1 line 500-508 (`fetch() -> RawTranscript` 是永久基座 #2 的一部分)。

    **永久基座 #1**: 一旦冻结,阶段二加 Feishu/Tencent adapter 时不改字段名/语义。

    - `meeting_id`: blake3(canonical)[:16] 十六进制;与 Utterance.utterance_id
      前缀强绑定 (下方 model_validator 强制)。
    - `source`: 见 SourceInfo。
    - `meta`: 见 MeetingMeta。
    - `utterances`: **必填有序列表**,seq 与 utterance_id 中的 seq 一致。
      不允许 default 空列表 —— adapter 若无法解析必须抛异常,而非返回"空 transcript"。
      **空列表边界**: 若 adapter 显式构造空 utterances (罕见,例如 platform_summary
      有值但转写全部无法解析),Provenance 三字段必须全部 0.0。
    - `platform_summary`: 见 PlatformSummary,通常 None。
    - `provenance`: 见 Provenance;由 adapter 计算 (基于 utterance 的 speaker/text/timestamps 覆盖率)。
    - `degradations`: 结构化降级事件列表 (架构 §4.1 line 221);每类合并 count。
      **单一渠道**: 早期设计的 `ingestion_warnings: list[str]` 已合并进此结构,
      UI 若需人类可读文本可用 `f"{d.category}: count={d.count}"` 渲染。
    - `metrics`: adapter 性能字段 (elapsed_ms, bytes_read 等) 的逃生舱,
      dict[str, int|float] 允许阶段二扩字段不改 schema。W1 至少写入 `elapsed_ms`。
      **Pydantic v2 lax mode note**: 传 `{'elapsed_ms': '100'}` (str) 会被 coerce
      为 int(100);adapter 若需要严格数值语义,应自行传 int/float,不要依赖 coerce。
    """

    meeting_id: str = Field(..., pattern=MEETING_ID_PATTERN)
    # Task 39 / ADR-010: 合成业务主键 (project_id + meeting_id). pipeline 不填 (None),
    # ingest service 在 persist 前用 make_meeting_pk(project_id, meeting_id) 合成并写入.
    # None 表示尚未绑定项目 (无项目会议用空串占位, 见 make_meeting_pk).
    meeting_pk: str | None = Field(default=None, pattern=MEETING_ID_PATTERN)
    source: SourceInfo
    meta: MeetingMeta
    utterances: list[Utterance] = Field(...)
    platform_summary: PlatformSummary | None = Field(default=None)
    provenance: Provenance
    degradations: list[Degradation] = Field(default_factory=list)
    metrics: dict[str, int | float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_utterance_id_prefix(self) -> RawTranscript:
        """架构 §5.1 line 491 硬约束: 每条 utterance_id 前缀 = meeting_id。

        绕过 `mb_shared.ids.make_utterance_id` 手写 dict 时 schema 层兜底。
        O(N),但 fetch 层每次调用只跑一次,900 条 utterance 微秒级。
        """
        expected = self.meeting_id + "#"
        for i, u in enumerate(self.utterances):
            if not u.utterance_id.startswith(expected):
                raise ValueError(
                    f"utterances[{i}].utterance_id={u.utterance_id!r} 不以 "
                    f"meeting_id + '#' = {expected!r} 开头"
                )
        return self

    @model_validator(mode="after")
    def _check_empty_utterances_provenance(self) -> RawTranscript:
        """空 utterances 语义强制: provenance 三字段必须全部 0.0。

        避免 adapter 各行其是 (A 写 1.0 vacuously-true, B 写 0.0),
        统一到 "nothing usable" 语义。
        """
        if not self.utterances:
            p = self.provenance
            if not (p.timestamps == 0.0 and p.speakers == 0.0 and p.text_confidence == 0.0):
                raise ValueError(
                    "utterances 为空时,provenance 三字段必须全部 0.0,"
                    f"收到 timestamps={p.timestamps}, speakers={p.speakers}, "
                    f"text_confidence={p.text_confidence}"
                )
        return self


# ─────────────────────────────────────────────────────────────────────
# ID 命名空间 (schema 层强 pattern 校验,防 LLM 幻觉 / 手写非法 ID)
# ─────────────────────────────────────────────────────────────────────

# chunk_id 格式:
# - L1: 直接等于 utterance_id, 例 "a1b2c3d4e5f6g7h8#00042" (匹配 UTTERANCE_ID_PATTERN)
# - L2: <meeting_id>#L2#<zero-padded seq>, 例 "a1b2c3d4e5f6g7h8#L2#00003"
# L2 前缀里的 "#L2#" 让 utterance_id 与 chunk_id 命名空间不重叠。
# seq 部分统一 5-10 位十进制 (与 UTTERANCE_ID_PATTERN 对齐,避免宽严不一致)。
CHUNK_ID_PATTERN = r"^[a-f0-9]{16}#(?:\d{5,10}|L2#\d{5,10})$"

# decision_id / commitment_id 格式: <meeting_id>#dec#<seq> / <meeting_id>#com#<seq>
# 与 CHUNK_ID_PATTERN / UTTERANCE_ID_PATTERN 命名空间正交 (前缀 #dec# / #com# 唯一)。
# seq 部分统一 5-10 位十进制 (与 utterance/chunk 对齐,mb_shared.ids 一套 zero-pad 逻辑)。
DECISION_ID_PATTERN = r"^[a-f0-9]{16}#dec#\d{5,10}$"
COMMITMENT_ID_PATTERN = r"^[a-f0-9]{16}#com#\d{5,10}$"

# Typed string aliases (schema 层元素级 pattern 校验)
# 用法: `list[UtteranceId]` 会自动对每个 element 应用 pattern。
UtteranceId: TypeAlias = Annotated[str, StringConstraints(pattern=UTTERANCE_ID_PATTERN)]
ChunkId: TypeAlias = Annotated[str, StringConstraints(pattern=CHUNK_ID_PATTERN)]
DecisionId: TypeAlias = Annotated[str, StringConstraints(pattern=DECISION_ID_PATTERN)]
CommitmentId: TypeAlias = Annotated[str, StringConstraints(pattern=COMMITMENT_ID_PATTERN)]


# ─────────────────────────────────────────────────────────────────────
# Chunk — 检索基本单位 (永久基座 #1 的一部分)
# ─────────────────────────────────────────────────────────────────────
class Chunk(MBBaseModel):
    """架构 §5.2 line 513-526。

    **永久基座 #1 一部分**: chunk 是 embedding/检索/引用的基本单位。

    - `chunk_id`: L1 时 = utterance_id;L2 时 = `<meeting_id>#L2#<seq>`。
      前缀 16 字符 == meeting_id (由本类 model_validator 强制)。
    - `meeting_id`: 冗余字段 (SQL FK 需要独立列)。
    - `level`: L1=单条 utterance 精准溯源;L2=300-600 字语义段检索主力。
    - `utterance_ids`: L1 恰好 1 元素 (= chunk_id);L2 至少 2 元素 (由 model_validator 强制)。
      **Pass2 溯源硬约束**: Decision/Commitment 的 utterance_ids 必须是所属 chunk 的
      utterance_ids 子集,由 Pass2 校验器在 W2 落地 (W1 只加字段)。
      **元素格式**: 元素类型是 `UtteranceId` (StringConstraints pattern),
      非法 utterance_id 字符串会被 schema 层拒收。
    - `text`: 清洗后文本 (LLM 输入 / embedding 输入)。L2 用 "\\n" 拼接 utterance 文本。
      L1 max=20000 (等同 Utterance.text),L2 max=5000 (300-600 字目标的 8x 冗余,防 chunker bug),
      由 model_validator 按 level 差异化。
    - `text_span`: 原文 offset (start, end),溯源用;chunker 若无 offset 追踪可 None。
      **LLM 兼容 note**: Chunk 不进 LLM output schema (Pass1 用 `Pass1ChunkDraft`,
      Pipeline 层组装完整 Chunk),tuple 类型不影响 OpenAI strict。
    - `token_count`: BGE-M3 tokenizer 算的 token 数;embedding 8k 上限校验依据。
      **不进 LLM output**: 由 Pipeline 层从 mb_shared.embedding 计算填入。
    - `speakers`: 该 chunk 涉及的说话人 display_name 去重列表;L1 一元素,L2 多元素。
      **不进 LLM output**: 由 Pipeline 从 utterance_ids 反查 utterance.speaker 填入。
    - `start_ms` / `end_ms`: chunk 的时间跨度 (取 utterances 首尾)。
    - `topic`: Pass1 回填的话题标签;W1 无 Pass1 时可 None。
    - `chunk_source`: 来源标签,三种取值:
      * `'pass1'`: Pass1 LLM 分段得到的 L2 chunk
      * `'heuristic'`: Pass1 失败后的兜底切分 (架构 §4.3 line 281-283)
      * `'l1_from_utterance'`: chunker 直接从 utterance 派生的 L1 chunk (不经 LLM)
    """

    chunk_id: ChunkId = Field(..., min_length=22, max_length=64)
    meeting_id: str = Field(..., pattern=MEETING_ID_PATTERN)
    level: Literal["L1", "L2"] = Field(...)
    utterance_ids: list[UtteranceId] = Field(..., min_length=1)
    text: str = Field(..., min_length=1, max_length=20_000)  # L1 上限;L2 由 validator 卡 5000
    text_span: tuple[int, int] | None = Field(default=None)
    token_count: int = Field(..., ge=0)
    speakers: list[str] = Field(..., min_length=1)
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, ge=0)
    topic: str | None = Field(default=None, max_length=200)
    chunk_source: Literal["pass1", "heuristic", "l1_from_utterance"] = Field(...)

    @model_validator(mode="after")
    def _check_ids_and_level(self) -> Chunk:
        """L1/L2 utterance_ids 数量 + chunk_id 前缀 + utterance_ids meeting_id 前缀。"""
        # chunk_id 前 16 字符 = meeting_id
        if self.chunk_id[:16] != self.meeting_id:
            raise ValueError(
                f"chunk_id={self.chunk_id!r} 前 16 字符必须等于 meeting_id="
                f"{self.meeting_id!r}"
            )
        # 每条 utterance_id 前缀 = meeting_id + '#'
        expected_prefix = self.meeting_id + "#"
        for i, uid in enumerate(self.utterance_ids):
            if not uid.startswith(expected_prefix):
                raise ValueError(
                    f"utterance_ids[{i}]={uid!r} 不以 meeting_id + '#' = "
                    f"{expected_prefix!r} 开头"
                )
        # L1/L2 utterance_ids 数量
        if self.level == "L1":
            if len(self.utterance_ids) != 1:
                raise ValueError(
                    f"L1 chunk 必须恰好 1 条 utterance_id, 收到 {len(self.utterance_ids)}"
                )
            if self.utterance_ids[0] != self.chunk_id:
                raise ValueError(
                    f"L1 chunk_id={self.chunk_id!r} 必须等于其唯一 utterance_id="
                    f"{self.utterance_ids[0]!r}"
                )
            # L1 text 上限用 20000 (Utterance.text 同)
        else:  # L2
            if len(self.utterance_ids) < 2:
                raise ValueError(
                    f"L2 chunk 至少 2 条 utterance_id, 收到 {len(self.utterance_ids)}"
                )
            if len(self.text) > 5000:
                raise ValueError(
                    f"L2 chunk.text 上限 5000 字, 收到 {len(self.text)} —— chunker bug 或需拆分"
                )
        return self


# ─────────────────────────────────────────────────────────────────────
# Pass1: 分段 + 参会人 (LLM 输出的第一层)
# ─────────────────────────────────────────────────────────────────────
class Pass1ChunkDraft(MBBaseModel):
    """Pass1 LLM output 用的**轻量 chunk 边界**。

    架构 §4.3 line 264-266 明说 Pass1 输出的是 `{chunk_id, topic, utterance_range}`,
    并非完整 Chunk。此类型仅让 LLM 输出边界信息,Pipeline 层再从 utterances 组装
    text / token_count / speakers / text_span / chunk_source 得到完整 Chunk。

    这样 (1) LLM output schema 保持简单,strict mode 更稳;
    (2) 物理量 (token_count) 由 mb_shared.embedding 计算,避免 LLM 幻觉。

    - `chunk_id`: 建议 Pipeline 生成后传给 LLM 让它挑,或 LLM 自造 (schema pattern 兜底)。
    - `level`: Pass1 只输出 'L2' (L1 由 chunker 从 utterances 派生);
      **strict 兼容**: 必填 (无 default),LLM 每次显式输出 'L2',单值 Literal 保持契约。
    - `utterance_ids`: chunk 覆盖的 utterance_id 有序列表 (至少 2 条,L2 语义);元素 pattern 校验。
    - `topic`: chunk 话题标签。
    """

    chunk_id: ChunkId = Field(..., min_length=22, max_length=64)
    level: Literal["L2"] = Field(...)
    utterance_ids: list[UtteranceId] = Field(..., min_length=2)
    topic: str = Field(..., min_length=1, max_length=200)


class Participant(MBBaseModel):
    """架构 §5.3 line 535 comment: `{name, role?, aliases[]}`.

    Pass1 从 utterance.speaker.display_name 归纳出的参会人清单。
    - `name`: 主显示名 (取 display_name 中出现最频繁或最完整的形式)。
    - `role`: 会议中的角色 (主持人/项目经理/研发/客户/...),Pass1 若无法判断则 None。
    - `aliases`: 别名列表 (含缩写、译名、职级简称等),用于 W2+ 跨会议消歧。
      **去重与不含 name**: 由 model_validator 强制 (去重后不含 name 本身)。
    """

    name: str = Field(..., min_length=1, max_length=200)
    role: str | None = Field(default=None, max_length=100)
    aliases: list[str] = Field(default_factory=list)

    @field_validator("aliases", mode="after")
    @classmethod
    def _dedupe_aliases(cls, v: list[str]) -> list[str]:
        """aliases 内部去重,保序;name 本身的过滤在 model_validator (需 name context)。"""
        seen: set[str] = set()
        cleaned: list[str] = []
        for a in v:
            if a in seen:
                continue
            seen.add(a)
            cleaned.append(a)
        return cleaned

    @model_validator(mode="after")
    def _strip_name_from_aliases(self) -> Participant:
        """从 aliases 移除 name 本身。W2 消歧时避免自命中打分虚高。

        用 self.aliases = ... 触发 field_validator + validate_assignment 正常走一次
        (Pydantic v2 mode='after' model_validator 里的赋值不递归 model_validator)。
        """
        if self.name in self.aliases:
            self.aliases = [a for a in self.aliases if a != self.name]
        return self


class AgendaItem(MBBaseModel):
    """架构 §5.3 line 536 comment: `{topic, chunk_ids[]}`.

    Pass1 抽的会议议程条目;每条议程指向若干 chunk。
    - `topic`: 议程标题 (Pass1 生成,20-100 字为宜)。
    - `chunk_ids`: 关联的 chunk_id 列表。**通常是 L2** (议程粒度 = 语义段),
      Pass1 无法归并成 L2 时允许 L1 fallback (罕见,但不禁止)。
      与 Decision.utterance_ids (只 L1) 命名不同,消费方需注意区分。
    """

    topic: str = Field(..., min_length=1, max_length=300)
    chunk_ids: list[ChunkId] = Field(..., min_length=1)


class Pass1Result(MBBaseModel):
    """架构 §5.3 line 531-539: Pass1 = 分段 + 参会人。

    Pass1 是 LLM structured output;走 LLMClient.structured。
    **LLM 契约约定**: 所有字段 required,LLM 无对应内容时传空 list;
    这样 OpenAI strict / Anthropic tool_use 都可走 required 路径,避免 default 兼容坑。

    - `meeting_id`: 冗余但必填,方便 Pass1 输出独立落盘时能自证。
    - `title`: Pass1 从 utterance 内容 + platform_summary 归纳的会议标题。
    - `meeting_date`: 仅在 utterance 含可验证的完整年月日时填写日历日期；否则 None。
      来源 `MeetingMeta.started_at` 的日期由 Pipeline 组装 `MeetingTemporalContext`，不要求
      LLM 重复推断。
    - `meeting_date_expression`: transcript 中支持 meeting_date 的最小原文片段；二者须同时
      为值或同时为 null，Pipeline 还会做 substring + 确定性日期复核。
    - `participants`: 归纳的参会人清单;LLM 无法归纳时传 `[]`。
    - `agenda`: 议程条目;LLM 无议程结构时传 `[]`。
    - `chunks`: Pass1 分段结果 **(轻量草稿, Pipeline 层组装完整 Chunk)**;
      LLM 无有效分段时传 `[]`,Pipeline 应触发启发式兜底 (架构 §4.3 line 281-283)。
    - `language`: 会议主体语言 (Pass1 二次确认,可覆盖 MeetingMeta.language)。
    - `confidence`: Pass1 自评分段置信度 (0-1);< 0.6 时 Pipeline 应触发启发式兜底。
    """

    meeting_id: str = Field(..., pattern=MEETING_ID_PATTERN)
    title: str = Field(..., min_length=1, max_length=500)
    meeting_date: date | None = Field(default=None)
    meeting_date_expression: str | None = Field(default=None, min_length=1, max_length=200)
    participants: list[Participant] = Field(...)
    agenda: list[AgendaItem] = Field(...)
    chunks: list[Pass1ChunkDraft] = Field(...)
    language: Lang = Field(...)
    confidence: float = Field(..., ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_meeting_date_expression_pair(self) -> Pass1Result:
        if (self.meeting_date is None) != (self.meeting_date_expression is None):
            raise ValueError(
                "meeting_date 与 meeting_date_expression 必须同时有值或同时为 null"
            )
        return self


MeetingDateSource: TypeAlias = Literal[
    "source_started_at", "transcript_inferred", "user_input", "unknown"
]


class MeetingTemporalContext(MBBaseModel):
    """ADR-009: Pipeline 单点解析的会议日历日期及其来源。"""

    meeting_date: date | None = Field(default=None)
    source: MeetingDateSource = Field(...)
    timezone_name: str = Field(..., min_length=1, max_length=128)
    source_expression: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _validate_temporal_context(self) -> MeetingTemporalContext:
        try:
            ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"timezone_name={self.timezone_name!r} 不是有效 IANA timezone"
            ) from exc
        if self.source == "unknown":
            if self.meeting_date is not None or self.source_expression is not None:
                raise ValueError("unknown 时间来源要求 meeting_date/source_expression 均为 null")
        elif self.source == "source_started_at":
            if self.meeting_date is None or self.source_expression is not None:
                raise ValueError(
                    "source_started_at 要求 meeting_date 有值且 source_expression 为 null"
                )
        elif self.source == "user_input":
            if self.meeting_date is None or self.source_expression is not None:
                raise ValueError(
                    "user_input 要求 meeting_date 有值且 source_expression 为 null"
                )
        elif self.meeting_date is None or self.source_expression is None:
            raise ValueError(
                "transcript_inferred 要求 meeting_date/source_expression 均有值"
            )
        return self


# ─────────────────────────────────────────────────────────────────────
# Pass2: 决策 + 承诺 (LLM 输出)
# ─────────────────────────────────────────────────────────────────────

# Decision 分类 (架构 §4.4 SQL decisions.decision_type 列):
# - "technical": 技术方案/技术选型
# - "process":   流程/规范/节奏
# - "resource":  人力/预算/时间分配
# - "product":   产品定义/需求/优先级
# - "other":     兜底
DecisionType: TypeAlias = Literal["technical", "process", "resource", "product", "other"]


class Decision(MBBaseModel):
    """架构 §5.3 line 541-548 + 架构 §4.4 line 302 (SQL decision_type 列).

    Pass2 从会议 chunk 里抽的**决策条目**;每条决策必须携带 utterance_ids 溯源。
    - `id`: 唯一 ID,格式 `<meeting_id>#dec#<seq>`;由 Pipeline 生成 (mb_shared.ids)。
    - `statement`: 决策内容 (1000 字内清晰陈述)。
      **SQL 列名 mapping**: storage 层写入 SQL `decisions.content` (见 ADR-003)。
    - `decision_type`: 决策分类,LLM 从 5 类中选一;架构 §4.4 SQL 列。
    - `made_by`: 参与决策的人 (name 列表),**至少 1 条** (集体决策用显式 'collective' sentinel)。
      Pass1.participants 集合内校验由 Pass2 校验器 W2 落地。
    - `utterance_ids`: **硬约束** (架构 §4.3 line 278):
      必须是决策所属 chunk 的 utterance_ids 子集;W2 校验器兜底,W1 只加元素级 pattern。
      **只能是 L1** (UtteranceId pattern) —— 与 AgendaItem.chunk_ids 区分。
    - `quote`: 允许 LLM 意译,作为 UI 展示副本;**不做 substring 校验**
      (架构 §2.3 line 118 的 M1 决策)。
    - `parent_decision_id`: 上游决策 ID (跨会议追溯);null 表示根决策。
    - `confidence`: LLM 自评置信度;UI 展示时 <0.5 打灰色。
    """

    id: DecisionId = Field(..., min_length=22, max_length=64)
    statement: str = Field(..., min_length=1, max_length=1000)
    decision_type: DecisionType = Field(...)
    made_by: list[str] = Field(..., min_length=1)
    utterance_ids: list[UtteranceId] = Field(..., min_length=1)
    quote: str = Field(..., min_length=1, max_length=2000)
    parent_decision_id: DecisionId | None = Field(default=None)
    confidence: float = Field(..., ge=0.0, le=1.0)


class CommitmentDraft(MBBaseModel):
    """Pass2 LLM output 用的**轻量 Commitment 草稿** (不含 initial_state)。

    与 Pass1ChunkDraft 对称: LLM 只输出业务字段,Pipeline 层组装 `initial_state='PENDING'`
    得到完整 Commitment。这样 OpenAI strict / Anthropic tool_use 都不会因单值 Literal
    default 被剥离出 required[] 而拒收 schema。

    字段与 Commitment 完全一致,只**缺 initial_state**;下游 (Pipeline Task 18) 通过
    `Commitment(**draft.model_dump())` 自动补 default 得到完整 Commitment。
    """

    id: CommitmentId = Field(..., min_length=22, max_length=64)
    owner: str = Field(..., min_length=1, max_length=200)
    action: str = Field(..., min_length=1, max_length=1000)
    deadline: AwareDatetime | None = Field(default=None)
    deadline_expression: str | None = Field(default=None, min_length=1, max_length=200)
    utterance_ids: list[UtteranceId] = Field(..., min_length=1)
    quote: str = Field(..., min_length=1, max_length=2000)
    confidence: float = Field(..., ge=0.0, le=1.0)


class Commitment(MBBaseModel):
    """架构 §5.3 line 550-558.

    Pass2 抽的**承诺/待办**;是"承诺追踪"卖点 #1 的数据源。
    - `id`: 唯一 ID,格式 `<meeting_id>#com#<seq>`。
    - `owner`: 承诺方 (**必须**在 Pass1.participants 名字/别名内,Pass2 校验器 W2 落地);
      W1 用 str 名字,W2+ 消歧后 SQL 表额外落 owner_participant_id 外键 (schema 不变)。
    - `action`: 承诺内容 (动词开头,例"张三下周三前提交测试报告")。
    - `deadline`: 已安全解析的 UTC tz-aware deadline。相对表达仅在 Pipeline 有可信会议日期
      与显式时区时允许解析；禁止使用 SourceInfo.fetched_at 或导入时刻补全。
    - `deadline_expression`: 被引用 utterance 中的最小时间原文。无法安全解析时保留该字段，
      deadline 为 None，供 UI/后续人工校正使用。
      **SQL 列名 mapping**: storage 层写入 SQL `commitments.due_date` (见 ADR-003)。
    - `utterance_ids`: 同 Decision.utterance_ids 硬约束 (只 L1)。
    - `quote`: 允许意译。
    - `confidence`: LLM 自评置信度。
    - `initial_state`: 只允许 'PENDING' (架构 §5.5 承诺创建时唯一状态);
      **不进 LLM output**: Pipeline 层硬编码,避免 LLM 每条 commitment 多花 token
      输出唯一合法值。CommitmentDraft (未来 Task 17 可能引入) 剥离此字段。
      后续状态变化在 state_transitions 表追踪,不改本对象。
    """

    id: CommitmentId = Field(..., min_length=22, max_length=64)
    owner: str = Field(..., min_length=1, max_length=200)
    action: str = Field(..., min_length=1, max_length=1000)
    deadline: AwareDatetime | None = Field(default=None)
    deadline_expression: str | None = Field(default=None, min_length=1, max_length=200)
    utterance_ids: list[UtteranceId] = Field(..., min_length=1)
    quote: str = Field(..., min_length=1, max_length=2000)
    confidence: float = Field(..., ge=0.0, le=1.0)
    initial_state: Literal["PENDING"] = Field(default="PENDING")


class Pass2Result(MBBaseModel):
    """架构 §5.3 line 560-562: Pass2 = 决策 + 承诺。

    Pass2 对每个 L2 chunk 独立调用一次 LLM;本对象是 Pipeline 层将所有 chunk 的输出合并
    后的最终结果。
    **LLM 契约约定**: decisions/commitments required (无内容传 `[]`),同 Pass1Result。
    commitments 元素是 `CommitmentDraft` (无 initial_state,strict 兼容);
    Pipeline 层组装完整 Commitment 后再落库 —— schema 层保留 draft 类型作为 LLM 契约。
    """

    decisions: list[Decision] = Field(...)
    commitments: list[CommitmentDraft] = Field(...)


# ─────────────────────────────────────────────────────────────────────
# Pass4-lite: 全局摘要 (LLM 输出)
# ─────────────────────────────────────────────────────────────────────
class Pass4Result(MBBaseModel):
    """架构 §5.3 line 564-567: Pass4-lite = 全局摘要 + 3 条 TL;DR。

    Demo 期只保留全局摘要;阶段二再加 chunk_summaries[] 和 key_quotes[]。
    - `meeting_summary`: **500-800 字目标** (架构 §5.3 line 565)。
      schema 层收紧到 300-2500 (300 兜住 LLM 严重欠交付,2500 兜住英文场景 3-4x 长度)。
    - `tldr`: 恰好 3 条 (架构 line 566),每条 20-80 字;
      **strict length**: min_length=3, max_length=3 强制。
    """

    meeting_summary: str = Field(..., min_length=300, max_length=2500)
    tldr: list[str] = Field(..., min_length=3, max_length=3)


# ─────────────────────────────────────────────────────────────────────
# ProjectSummary - 项目级总结 (Task 42, ADR-011)
# 跨会议聚合: 基于项目下所有 ready 会议的 Pass4 摘要 + decisions + commitments
# 二次聚合, 不重读转写原文。导入新会议后自动更新 (对称 tracker)。
# ─────────────────────────────────────────────────────────────────────
class ProjectSummary(MBBaseModel):
    """项目级概况, 供新人快速了解项目 (ADR-011)。

    - `project_summary`: 项目在做什么 / 目标 / 参与方 / 关键决策脉络 (300-2500 字)。
    - `project_tldr`: 3-5 条要点 (新人快速上手)。
    - `key_decisions`: 跨会议关键决策摘要列表 (每条一句话)。
    - `open_commitments`: 当前未完成承诺摘要 (让新人知道"还差什么")。
    """

    project_summary: str = Field(..., min_length=300, max_length=2500)
    project_tldr: list[str] = Field(..., min_length=1, max_length=10)
    key_decisions: list[str] = Field(..., min_length=0, max_length=50)
    open_commitments: list[str] = Field(..., min_length=0, max_length=50)


# ─────────────────────────────────────────────────────────────────────
# PipelineMeta — 一次 pipeline 运行的元信息
# ─────────────────────────────────────────────────────────────────────
class PipelineMeta(MBBaseModel):
    """架构 §5.3 line 574 comment: `{total_cost_usd, total_latency_s, model_used, pipeline_version}`.

    - `total_cost_usd`: 累计成本 (Pass1 + Pass2 * N chunks + Pass4);
      来源: LLMCallTrace.cost_usd 累加 (Task 6 落地)。
    - `total_latency_s`: 从 Pipeline.run() 进入到返回的墙钟时间。
    - `model_used`: LLM model_id (例 "deepseek-chat");多模型时用 "|" 拼接。
    - `pipeline_version`: 代码版本 (mb_core.__version__ 或 git short SHA);
      评测重放时区分不同代码版本产生的差异。
    """

    total_cost_usd: float = Field(..., ge=0.0)
    total_latency_s: float = Field(..., ge=0.0)
    model_used: str = Field(..., min_length=1, max_length=200)
    pipeline_version: str = Field(..., min_length=1, max_length=64)


# ─────────────────────────────────────────────────────────────────────
# MeetingExtraction — 一次 pipeline 运行的完整产出
# ─────────────────────────────────────────────────────────────────────
class MeetingExtraction(MBBaseModel):
    """架构 §5.3 line 569-575: 顶层聚合对象,`run_pipeline()` 的返回值。

    - `meeting_id`: 冗余,方便对象独立落盘时自证;必须 == pass1.meeting_id (validator 强制)。
    - `pass1` / `pass2` / `pass4`: 三个 Pass 的结果;pass4 用 pass4-lite 名义。
    - `pipeline_meta`: 见 PipelineMeta。
    """

    meeting_id: str = Field(..., pattern=MEETING_ID_PATTERN)
    pass1: Pass1Result
    pass2: Pass2Result
    pass4: Pass4Result
    pipeline_meta: PipelineMeta

    @model_validator(mode="after")
    def _check_meeting_id_consistency(self) -> MeetingExtraction:
        if self.meeting_id != self.pass1.meeting_id:
            raise ValueError(
                f"MeetingExtraction.meeting_id={self.meeting_id!r} 与 "
                f"pass1.meeting_id={self.pass1.meeting_id!r} 不一致"
            )
        return self


# ─────────────────────────────────────────────────────────────────────
# Retrieval / Answer schema (架构 §5.4 line 579-598)
# ─────────────────────────────────────────────────────────────────────
class RetrievedChunk(MBBaseModel):
    """架构 §5.4 line 580-591: HybridRetriever 返回的融合排名结果。

    - `chunk_id`: 通过 UtteranceId (L1) 或 ChunkId (L2) pattern 之一;不强制 typed alias
      因为 retrieval 返回混合 L1/L2。
    - `meeting_id`: 冗余,给 UI 快速渲染无需回查。
    - `meeting_title`: 冗余同上。
    - `meeting_date`: canonical 会议日历日期；未知时为 None，禁止用导入时间冒充。
      用于时间衰减权重展示。
    - `speaker`: 主说话人 display_name (L2 时取首发言人;若涉及多人 UI 需另查)。
    - `text`: chunk 文本 (用于 UI 直接展示,免二次查询)。
    - `dense_score` / `bm25_score`: 两路检索的原始分数;None 表示该路未召回。
    - `time_weight`: 时间衰减权重 (0-1,越近越大)。
    - `rrf_score`: dense + bm25 融合后的 RRF 分数 (未乘 time_weight)。
    - `final_score`: rrf_score × time_weight,前端排序依据。
    """

    chunk_id: ChunkId = Field(..., min_length=22, max_length=64)
    meeting_id: str = Field(..., pattern=MEETING_ID_PATTERN)
    meeting_title: str = Field(..., min_length=1, max_length=500)
    meeting_date: date | None = Field(default=None)
    speaker: str = Field(..., min_length=1, max_length=200)
    text: str = Field(..., min_length=1, max_length=20_000)
    dense_score: float | None = Field(default=None)
    bm25_score: float | None = Field(default=None)
    time_weight: float = Field(..., ge=0.0, le=1.0)
    rrf_score: float = Field(..., ge=0.0)
    final_score: float = Field(..., ge=0.0)


class SourceRef(MBBaseModel):
    """架构 §5.4 line 595 comment: Answer.sources 元素。

    UI 渲染 [1][2] 角标引用时的完整信息载体;点击引用跳源会议 timestamp。
    - `chunk_id`: 引用的 chunk (L1 utterance_id 优先,精准溯源)。**typed alias**: ChunkId。
    - `meeting_id` / `meeting_title`: 冗余给 UI。
    - `timestamp_sec`: 秒级偏移 (start_ms / 1000);若原文无时间戳则 None。
    - `speaker`: 发言人。
    - `snippet`: 摘录片段 (前 200 字,已 strip);UI hover 卡片直接展示。
    """

    chunk_id: ChunkId = Field(..., min_length=22, max_length=64)
    meeting_id: str = Field(..., pattern=MEETING_ID_PATTERN)
    meeting_title: str = Field(..., min_length=1, max_length=500)
    timestamp_sec: int | None = Field(default=None, ge=0)
    speaker: str = Field(..., min_length=1, max_length=200)
    snippet: str = Field(..., min_length=1, max_length=200)

    @field_validator("snippet", mode="before")
    @classmethod
    def _truncate_snippet(cls, v: object) -> object:
        """截断超长摘录到 200 字而非拒绝重试。

        LLM 常把整段原文 (如 markdown 表格) 塞进 snippet, 触发 `max_length=200`
        校验失败并白跑 3 轮反哺。snippet 仅是 hover 卡片的展示摘录, 截断无损
        语义 (与 docstring「前 200 字」意图一致), 故静默截断。
        """
        if isinstance(v, str) and len(v) > 200:
            return v[:200]
        return v


class AnswerDraft(MBBaseModel):
    """Answer 的 LLM output 版 (无 degraded default,strict 兼容)。

    与 Pass1ChunkDraft / CommitmentDraft 对称:LLM 显式输出所有字段,不依赖 default。
    Pipeline 层 (Task 22+ QA 页面) 拿到 draft 后可透传 (`Answer(**draft.model_dump())`),
    或 CitationEnforcer 校验失败时替换 degraded=True 再落库。
    """

    answer_md: str = Field(..., min_length=1, max_length=5_000)
    sources: list[SourceRef] = Field(...)
    confidence: float = Field(..., ge=0.0, le=1.0)
    degraded: bool = Field(...)

    @model_validator(mode="after")
    def _check_sources_degraded_consistency(self) -> AnswerDraft:
        """架构 §4.5.5 line 413 硬约束: 无引用必须 degraded=True (不允许无源猜测)。"""
        if not self.sources and not self.degraded:
            raise ValueError(
                "sources 为空时 degraded 必须为 True (架构 §4.5.5 line 413 硬约束: "
                "不允许无源猜测答案)"
            )
        return self


class Answer(MBBaseModel):
    """架构 §5.4 line 593-598 + §4.5.5 CitationEnforcer。

    LLM 输出走 AnswerDraft (strict 兼容);本类型是 Pipeline 组装后的最终结果 (含 default)。
    **CitationEnforcer 硬约束** (架构 line 407-414): LLMClient.structured 校验层
    确保每条 sources[i].chunk_id 都在 retrieval_context 内;越界则重试 2 次,
    再失败降级 degraded=True 不无源猜测。

    - `answer_md`: LLM 生成的 markdown 答案;含 `[1][2]` 角标 (与 sources 顺序对应)。
      max_length=5000 (≈中文 1500 字,2 页,与 Decision.statement 1000 的克制风格一致)。
    - `sources`: 引用来源;可为空但空时 `degraded=True` (validator 强制)。
    - `confidence`: LLM 自评置信度;< 0.5 UI 打灰色 warning。
    - `degraded`: True 表示证据不足或校验失败,UI 展示"置信度不足"提示。
    """

    answer_md: str = Field(..., min_length=1, max_length=5_000)
    sources: list[SourceRef] = Field(...)
    confidence: float = Field(..., ge=0.0, le=1.0)
    degraded: bool = Field(default=False)

    @model_validator(mode="after")
    def _check_sources_degraded_consistency(self) -> Answer:
        """同 AnswerDraft: sources 空必 degraded=True。"""
        if not self.sources and not self.degraded:
            raise ValueError(
                "sources 为空时 degraded 必须为 True (架构 §4.5.5 line 413 硬约束: "
                "不允许无源猜测答案)"
            )
        return self


# ─────────────────────────────────────────────────────────────────────
# 承诺状态机 (架构 §5.5 line 600-612)
# ─────────────────────────────────────────────────────────────────────

# 4 状态 (架构 §4.5.2 line 372-378 简化决定):
# - PENDING:  刚创建,等待新会议消息更新
# - DONE:     新会议提到完成
# - MODIFIED: 新会议提到改期/修改内容
# - UNKNOWN:  过 due_date 且无更新 (显式不误判 OVERDUE)
CommitmentState: TypeAlias = Literal["PENDING", "DONE", "MODIFIED", "UNKNOWN"]

# 状态转换触发源:
# - RULE:   定时规则扫描 (架构 §4.5.2 line 381 - due_date < now AND state=PENDING → UNKNOWN)
# - LLM:    新会议 chunk × open commitment 的 LLM pair-wise 判定 (line 382-383)
# - MANUAL: 用户在 Kanban 页手动切换 (架构 §4.7 - st.selectbox)
StateTransitionTrigger: TypeAlias = Literal["RULE", "LLM", "MANUAL"]


class StateTransition(MBBaseModel):
    """架构 §5.5 line 603-612 承诺状态转换事件。

    每次 commitment 状态变化都在 state_transitions 表存一条 (架构 §4.4 SQL DDL);
    UI 时间轴渲染 + 评测重放都依赖此表。**永久基座关联**: commitment_id 引用
    Commitment.id,离线聚合时按 commitment_id + transition_time 排序还原状态历史。

    - `commitment_id`: 关联的 commitment (Commitment.id pattern)。
    - `from_state` / `to_state`: 状态迁移;允许 same-state (例如 PENDING → PENDING 只
      是刷新 last_checked_at,虽然罕见但 schema 不禁止)。
    - `transition_time`: 迁移发生时刻 (UTC, tz-aware)。
    - `trigger`: RULE / LLM / MANUAL 之一。
    - `evidence_meeting_id`: 触发本次迁移的证据会议 (LLM trigger 必填,RULE/MANUAL 可 None)。
    - `evidence_chunk_id`: 证据 chunk (chunk_id pattern,L1 utterance_id 优先);
      LLM trigger 必填 (架构 §4.5.2 line 385 "每次 transition 必须留 evidence_chunk_id")。
    - `reasoning`: LLM 生成的解释文本 (RULE 触发时可写规则字符串,MANUAL 时可空)。
    - `confidence`: LLM 自评置信度 (RULE 触发固定 1.0, MANUAL 固定 1.0)。
    """

    commitment_id: CommitmentId = Field(..., min_length=22, max_length=64)
    from_state: CommitmentState = Field(...)
    to_state: CommitmentState = Field(...)
    transition_time: AwareDatetime = Field(...)
    trigger: StateTransitionTrigger = Field(...)
    evidence_meeting_id: str | None = Field(default=None, pattern=MEETING_ID_PATTERN)
    evidence_chunk_id: ChunkId | None = Field(default=None, min_length=22, max_length=64)
    reasoning: str = Field(..., max_length=2000)
    confidence: float = Field(..., ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _check_llm_trigger_has_evidence(self) -> StateTransition:
        """架构 §4.5.2 line 385: LLM 触发的 transition 必须留证据 chunk_id。"""
        if self.trigger == "LLM":
            if self.evidence_chunk_id is None or self.evidence_meeting_id is None:
                raise ValueError(
                    "trigger='LLM' 的 StateTransition 必须同时提供 evidence_meeting_id "
                    "和 evidence_chunk_id (架构 §4.5.2 line 385 硬约束)"
                )
        return self


# 矛盾检测 (Pass3, ADR-012)。类型枚举 4 值一次写全，MVP 只产出前两个。
ContradictionType: TypeAlias = Literal[
    "factual_contradiction",  # 事实矛盾（阶段 B，暂不产出）
    "decision_reversal",      # 决策反转：后来会议推翻了早先决策
    "commitment_conflict",    # 承诺冲突：新承诺与旧承诺内容/deadline 冲突
    "stance_drift",           # 立场漂移（阶段 B，暂不产出）
]
ContradictionSeverity: TypeAlias = Literal["critical", "major", "minor"]
ContradictionStatus: TypeAlias = Literal["open", "resolved", "dismissed"]
# entity_kind 说明 entity_id 指向哪张表（决策/承诺/事实），因为 entity_id 是多态的，
# 无法用单一 FK，与 state_transitions.evidence_chunk_id「无 FK 软引用」同理。
ContradictionEntityKind: TypeAlias = Literal["decision", "commitment", "fact"]
# contradiction_id 复用 MEETING_ID_PATTERN（16 hex），由 blake3 幂等生成（见 4.2）。
ContradictionId: TypeAlias = Annotated[str, StringConstraints(pattern=MEETING_ID_PATTERN)]


class ContradictionDraft(MBBaseModel):
    """LLM output 版（strict 兼容，无 id/status/detected_meeting_id，对称 CommitmentDraft）。"""
    type: ContradictionType = Field(...)
    severity: ContradictionSeverity = Field(...)
    description: str = Field(..., min_length=1, max_length=2000)
    entity_kind_a: ContradictionEntityKind = Field(...)   # 已有实体（较早会议）
    entity_id_a: str | None = Field(default=None, max_length=64)
    entity_kind_b: ContradictionEntityKind = Field(...)   # 新会议实体
    entity_id_b: str | None = Field(default=None, max_length=64)
    evidence_chunk_id: ChunkId | None = Field(default=None, min_length=22, max_length=64)
    reasoning: str = Field(..., max_length=2000)
    confidence: float = Field(..., ge=0.0, le=1.0)


class Contradiction(MBBaseModel):
    """持久化后完整形态（id/status/detected_meeting_id 由 repo 层填，对称 Commitment）。"""
    id: ContradictionId = Field(...)
    type: ContradictionType = Field(...)
    severity: ContradictionSeverity = Field(...)
    status: ContradictionStatus = Field(default="open")
    description: str = Field(..., min_length=1, max_length=2000)
    entity_kind_a: ContradictionEntityKind = Field(...)
    entity_id_a: str | None = Field(default=None, max_length=64)
    entity_kind_b: ContradictionEntityKind = Field(...)
    entity_id_b: str | None = Field(default=None, max_length=64)
    detected_meeting_id: str = Field(..., pattern=MEETING_ID_PATTERN)
    evidence_chunk_id: ChunkId | None = Field(default=None, min_length=22, max_length=64)
    reasoning: str = Field(..., max_length=2000)
    confidence: float = Field(..., ge=0.0, le=1.0)


# 时序事实层 (阶段 B, ADR-013)。draft=LLM 输出, 完整=持久化, 对称 Contradiction。
# fact_id 复用 MEETING_ID_PATTERN (16 hex), 由 blake3 幂等生成 (见 4.2)。
FactId: TypeAlias = Annotated[str, StringConstraints(pattern=MEETING_ID_PATTERN)]


class FactDraft(MBBaseModel):
    """LLM output 版 (strict 兼容, 无 id/valid_*/source_meeting_id, 对称 ContradictionDraft)。

    entity=领域/主题, attribute=维度(无子维度填 "整体"), value=取值。三者是规则匹配的键,
    prompt 必须强制跨会议同一事实用完全相同的 entity+attribute 字符串 (见 Step 3)。
    """
    entity: str = Field(..., min_length=1, max_length=200)
    attribute: str = Field(..., min_length=1, max_length=200)
    value: str = Field(..., min_length=1, max_length=500)
    quote: str = Field(..., min_length=1, max_length=2000)   # 原文引用 (从 decision/commitment 的 statement/quote 取)
    confidence: float = Field(..., ge=0.0, le=1.0)


class Fact(MBBaseModel):
    """持久化后完整形态 (id/valid_*/source_meeting_id 由 extractor 填, 对称 Contradiction)。"""
    id: FactId = Field(...)
    entity: str = Field(..., min_length=1, max_length=200)
    attribute: str = Field(..., min_length=1, max_length=200)
    value: str = Field(..., min_length=1, max_length=500)
    valid_from: date | None = Field(default=None)   # source 会议的 meeting_date; 未知=None (ADR-013 D3)
    valid_to: date | None = Field(default=None)     # 被更新时置为后续会议日期; 否则 None=至今
    source_meeting_id: str = Field(..., pattern=MEETING_ID_PATTERN)
    quote: str = Field(..., min_length=1, max_length=2000)
    confidence: float = Field(..., ge=0.0, le=1.0)


__all__ = [
    "AgendaItem",
    "Answer",
    "AnswerDraft",
    "CHUNK_ID_PATTERN",
    "COMMITMENT_ID_PATTERN",
    "Chunk",
    "ChunkId",
    "Commitment",
    "CommitmentDraft",
    "CommitmentId",
    "CommitmentState",
    "Contradiction",
    "ContradictionDraft",
    "ContradictionEntityKind",
    "ContradictionId",
    "ContradictionSeverity",
    "ContradictionStatus",
    "ContradictionType",
    "DECISION_ID_PATTERN",
    "Decision",
    "DecisionId",
    "DecisionType",
    "Degradation",
    "DegradationCategory",
    "Fact",
    "FactDraft",
    "FactId",
    "Lang",
    "MBBaseModel",
    "MEETING_ID_PATTERN",
    "MeetingExtraction",
    "MeetingMeta",
    "Participant",
    "Pass1ChunkDraft",
    "Pass1Result",
    "Pass2Result",
    "Pass4Result",
    "PipelineMeta",
    "PlatformSummary",
    "Provenance",
    "RawTranscript",
    "RetrievedChunk",
    "SourceInfo",
    "SourceRef",
    "SpeakerInfo",
    "StateTransition",
    "StateTransitionTrigger",
    "UTTERANCE_ID_PATTERN",
    "Utterance",
    "UtteranceId",
]
