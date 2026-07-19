# ADR 005: W1 structured() 默认走 json_object 模式,不走 json_schema strict

- 状态: Accepted
- 决策日期: 2026-07-18
- 决策者: A 同学 + Task 7c 双 agent review

## 上下文

Task 7c LLMClient.structured() 落地时,初版实现按架构 §4.6 line 428-430 走三档策略:
1. 主路径 `response_format={"type":"json_schema","json_schema":{...,"strict":true}}`
2. 降级 `response_format={"type":"json_object"}`
3. 兜底纯文本 + json.loads

两位独立 review agent 一致指出 2 条 critical:

1. **DeepSeek 不完整支持 json_schema strict**: 首次调用 100% 触发 BadRequestError
   (msg 含 "response_format" / "json_schema" / "strict")。初版半实现降级逻辑 (设
   use_strict=False 后 raise _DowngradeToJsonMode) 未真正切换重跑,直接 RuntimeError
   → Task 16-18 Pass 全部无法运行。

2. **Pydantic model_json_schema() 与 OpenAI strict 契约不符**:
   Pass1Result 中 `meeting_date: AwareDatetime | None = Field(default=None)`,
   Decision.parent_decision_id, CommitmentDraft.deadline, SourceRef.timestamp_sec,
   RetrievedChunk.dense_score/bm25_score 等**Optional-with-default**字段:
   - 生成的 JSON schema 里这些字段**不在** `required[]`
   - properties 里带 `"default": null` (OpenAI strict 不接受 default 关键字)
   - 即使 DeepSeek 支持 strict,OpenAI strict 也会 400
     "Missing properties from required" 或 "unsupported keyword default"

## 决策

**W1 default 走 json_object mode**,不走 json_schema strict。原因:

- json_object 是 DeepSeek 完整支持的稳定路径 (Pydantic v2 二次校验替代 strict 保证)
- Pydantic 反哺重试 (Instructor-style) 是 W1 想要的核心机制,不依赖 provider strict
- 避免为兼容 strict 而给 model_json_schema 加 post-process (走 `default` 剥离 +
  强制 required 填充),侵入 Task 1c 已冻结的 schema 契约

**Settings 加 `deepseek_use_json_schema_strict: bool = False`** 开关:
- 默认 False → structured() 走 json_object
- True → 走 json_schema strict (阶段二切换 OpenAI/Anthropic 时开启,需配合
  schema post-process 处理 default 字段)

## 未做的事 (W1 明确推迟)

- ~~自动降级 (首次 strict 失败切 json_object 重跑)~~ —— 默认关闭 strict 后无需求
- ~~schema post-process 剥离 default 字段~~ —— 未启用 strict 就用不上
- ~~纯文本 + json.loads 兜底~~ —— json_object 已够,兜底路径 W1 不落地

## 移除的初版代码

- `_DowngradeToJsonMode` 内部 Exception 类
- BadRequestError catch → raise _DowngradeToJsonMode 分支
- `except _DowngradeToJsonMode` → RuntimeError 分支
- `use_strict` 局部变量的 dead assignment

## 后果

- **Task 16-18 (Pass1/2/4) 无需感知 strict/json_object 区别**,直接调 structured() 即可
- **Task 22+ (QA 页面) 用 AnswerDraft schema** 通过 json_object + Pydantic 反哺
- **阶段二切 OpenAI/Anthropic** 需要:
  1. 打开 `deepseek_use_json_schema_strict=True` (或增加 provider 特定开关)
  2. 在 structured() 内加 `_strip_default_and_force_required(schema_json)` 后处理
  3. 更新架构 §4.6 line 428-431 描述 provider-specific 分支

## 观测性影响

- LLMCallTrace.retry_count 语义: complete() 单轮内计数, structured() **跨反哺轮累加**
  (已在 LLMCallTrace docstring 明确)
- LLMCallTrace.structured_retry_count: 反哺失败次数, 0 = 首轮通过
- W1 若观察到 structured_retry_count 持续 > 0, 说明 prompt 给 LLM 的 schema 描述不够,
  应改进 prompt engineering (W3 prompt iteration 阶段处理)

## 审查回响

- Agent A (契约+SDK API) & Agent B (控制流+数据流) 一致 flag F1/F2 为 critical,
  本 ADR 同时消除两条 blocker
- Agent A F3 (dead code `use_strict = False`)、F5 (retry_count max vs sum)、
  F6 (DRY 重复) 已在本次修复顺手处理或延后到 W2
- Agent B F3 (docstring 语义)、F5 (nit resp scope) 顺手加 `resp: ChatCompletion | None = None`
  顶部初始化
