# ADR-011: 项目级总结 (基于摘要二次聚合 + 滚动更新)

- Status: Accepted
- Date: 2026-08-01
- Task: 42

## Context

产品定位: 项目进行中, 任意时间任意人加入, 通过"已有会议总结 + 进度跟踪"快速了解项目概况
和当前进度。避开与腾讯会议单会议总结竞争, 聚焦项目维度纵向知识沉淀。

现状缺项目级总结 (跨会议聚合)。需要: 把一个项目下所有会议的摘要/决策/承诺聚合成一份
"项目概况", 新人看一份就懂全貌; 滚动更新 (导入新会议后自动刷新)。

## Decision

### 基于已有摘要二次聚合 (不重读原文)

`run_project_summary`: 读项目下所有 ready 会议的 Pass4 摘要 + decisions + commitments,
喂给 LLM 聚合成 `ProjectSummary` (project_summary 300-2500 字 + project_tldr 3-5 条 +
key_decisions + open_commitments)。

不重读转写原文 (省 token, 避免 6 场会议几十万字超上下文窗口)。

### 滚动更新: 导入新会议后自动

ingest service `run_ingest_pipeline` 在 tracker 之后、`created` 分支内调
`run_project_summary` + `upsert_project_summary` 写回 projects 表。
失败不阻断 ingest (与 tracker 一致)。对称 `project_summary_runner` 注入 (测试零真实 API)。

### 存哪: projects 表加列 (schema v3)

projects 加 `summary` / `summary_tldr_json` / `summary_updated_at`。
旧项目 summary=NULL (首次进项目页提示"暂未生成")。

### copy 不自动触发

`copy_meeting_to_project` 复制后**不**自动跑 project_summary (保持 copy 纯同步、零 LLM
依赖; 它的卖点是"不跑 pipeline")。概况延迟到下次 ingest 更新, 或用户在项目页感知。
若需要立即可用, 后续加项目页"手动刷新概况"按钮。

## Consequences

- ProjectSummary schema additive (不动现有)。
- schema v3 迁移 (projects 加 3 列)。
- LLMClient + FakeLLM 的 pass_name Literal 加 'project_summary'。
- 进度视图 (时间线 + 仪表盘) 复用现有 list_meetings / list_all_commitments /
  list_project_timeline, 不需新数据源。
