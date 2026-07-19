# ADR 001: PlatformSummary schema 阶段一属试探性设计

- 状态: Accepted (tentative — 阶段二对接前允许改)
- 决策日期: 2026-07-18
- 决策者: A 同学 + Task 1a review agent(A/B)

## 上下文

架构文档 §5.1 line 505 只声明 `platform_summary: PlatformSummary | None`,
没有展开 PlatformSummary 的字段。W1 阶段:

- 没有飞书/腾讯真实 API payload 样本 (proposal 明说"粘贴/上传模拟",无授权)。
- Upload/Paste/Mock 三个 adapter 都不会填 platform_summary,一直是 None。
- 但 Task 1a 冻结 schema 时必须给出字段定义,否则 Pydantic 无法构造模型。

review agent 提出的风险:阶段二拿到飞书 API 后如果字段名/结构与本次猜测不符,
会遇到"改 schema 破坏冻结契约"或"adapter 层做映射丢语义"的两难。

## 决策

**Task 1a 落地一个"最小猜测 + 逃生舱"版本**,并显式标注为试探性:

```python
class PlatformSummary(MBBaseModel):
    summary_text: str | None = None    # 有些平台只给要点无正文,故 Optional
    key_points: list[str] = []
    platform: str                       # 与 SourceInfo.platform 保持一致
    raw: dict[str, Any] | None = None   # 逃生舱: 平台原始 payload,不丢字段
```

**豁免"永久基座冻结"规则**: 本 schema 在阶段二对接前允许改字段名/加字段/删字段,
无需 ADR 重签。修改时必须同步更新:
- 本 ADR (从 tentative → stable)
- 架构文档 §5.1 (加 line-level 展开)
- 使用该字段的 UI 组件 (阶段一无,阶段二 Meeting Detail 页可能加)

## 与其他"永久基座"的区别

架构文档 §3 TL;DR 列了三件永久基座:
1. `RawTranscript / Utterance / Chunk / PassResult` 四个 schema
2. `IngestionAdapter` Protocol
3. `LLMClient` 薄封装

PlatformSummary 是 RawTranscript 的**可选嵌套**字段,本身不在永久基座清单里,
且 Demo 期不生成也不消费,风险敞口最小。这是允许 tentative 的判断依据。

## 后果

- 阶段二对接飞书/腾讯时,团队应在拿到 payload 样本后:
  1. 修 PlatformSummary schema 到真实结构
  2. 写迁移脚本处理"阶段一 tentative 结构"存量数据 (预计 Demo 期无落盘,零成本)
  3. 更新本 ADR 状态为 Stable
- Demo 期任何代码若用了 PlatformSummary 的具体字段,必须在改动位置加注释
  `# TENTATIVE: PlatformSummary 阶段一试探性 schema, 见 ADR-001`。

## 审查回响

Task 1a review agent A (契约视角) 建议同样,已采纳。
review agent B (Pydantic 视角) 追加 `max_length=50_000` for summary_text,已采纳。
