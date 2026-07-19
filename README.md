# MeetingBridge

> 寄生在飞书 / 腾讯会议之上的**会议增强层** —— 不做 ASR、不做录制,只消费"已有转写文本",
> 在跨会议差异化能力(承诺追踪、带引用 QA、矛盾检测、决策路径)上做深。
>
> **8 周 Web Demo**,粘贴/上传模拟,不对接真实会议 SDK。

**当前进度**: W1 (Task 0-20) 全部完成 —— 骨架 + Ingest + Chunker + Pipeline(Pass1/2/4)+ 冒烟测试 5/5 通过。

---

## 一分钟看懂它能做什么

给一份会议转写(SRT / VTT / TXT / JSON),吐出结构化分析结果:

- **摘要 + 三句话总结** (Pass4)
- **决议清单** —— who / what / 决策类型 / 引用原话 (Pass2)
- **承诺清单** —— owner / action / deadline 三元组 + 原话引用 (Pass2)
- **议程 + 参会人** (Pass1)
- **两级分段** —— L1 逐 utterance 溯源锚点 / L2 语义段(300-600 char)

**关键设计**:
- LLM 唯一入口 `LLMClient`(基于 openai SDK + DeepSeek `base_url`),配 tenacity 重试 + Pydantic 反哺重试
- 多层兜底:Pass1 低置信 → to_l2_chunks / 独白 → fallback_hard_split / Pass4 失败 → placeholder;**Pipeline 永不 crash**
- `blake3(canonical)` 生成 meeting_id,**幂等**:同一转写两次跑 meeting_id 一致(Storage 层可去重)
- 5 workspace member(mb-core / mb-shared / mb-llm / mb-storage / mb-retrieval),严格分层

---

## 快速上手

### 1. 环境要求

- Windows 10/11(路径与规则针对 Windows;Linux/Mac 需自行调 `D:\meetingbridge-data` 之类的路径)
- Python 3.11-3.13
- [`uv`](https://github.com/astral-sh/uv) (通过 `pip install --user uv` 装)

### 2. 克隆 + 装依赖

```powershell
git clone https://github.com/LiWenkai19/MeetingBridge.git
cd MeetingBridge
uv sync --group dev
```

### 3. 配 API key

复制 `.env.example` → `.env.local`,填 DeepSeek API key(SiliconFlow key 可选,W1 UI 不用):

```
MB_DEEPSEEK_API_KEY=sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

`.env.local` 已在 `.gitignore` 里,永不进 git。

### 4. 跑冒烟测试(不烧 token,秒级)

```powershell
uv run pytest tests/integration/test_pipeline_smoke.py -v
```

预期: `5 passed in 0.16s`。

### 5. 起 UI 体验(真调 DeepSeek,5-15 秒/次)

```powershell
uv run python -m streamlit run apps/web/streamlit_app.py
```

浏览器自动开 <http://localhost:8501>,粘贴 SRT/TXT 文本或拖上传文件,点 **🚀 跑 Pipeline**。

---

## 项目结构

```
MeetingBridge/
├── apps/web/streamlit_app.py       # W1 极简体验 UI
├── packages/
│   ├── shared/  mb_shared/         # 配置 / ID / 日志 / embedding
│   ├── core/    mb_core/           # Ingest + Chunker + Passes + Pipeline
│   ├── llm/     mb_llm/            # LLMClient + FakeLLM
│   ├── storage/ mb_storage/        # (W2 落地 SQLite + Chroma)
│   └── retrieval/ mb_retrieval/    # (W3 落地 混合检索)
├── tests/
│   ├── conftest.py                 # 全局 fixture (fake_llm / SRT samples / factory)
│   └── integration/                # 端到端冒烟测试
├── docs/
│   ├── TECHNICAL.md                # 技术文档 (随 Task 更新)
│   └── adr/                        # 6 个 ADR
├── .env.example                    # 配置模板
├── pyproject.toml                  # uv workspace root
└── uv.lock                         # 依赖锁
```

---

## 已完成的 Task (W1: 0-20)

| 阶段 | 内容 | Task |
|---|---|---|
| A · 骨架 & Shared | uv workspace / schemas / config / ids / logging / 依赖钉版 | 0-5 |
| B · LLM & Embedding | LLMClient (tenacity + Pydantic 反哺) / FakeLLM / SiliconFlow embedding | 6-8 |
| C · Ingest | IngestionAdapter Protocol / UploadAdapter (SRT/VTT/TXT/JSON) / MockAdapter | 9-12 |
| D · Chunker | L1 逐 utterance / L2 语义段 / 独白 800 token 硬切兜底 | 13-15 |
| E · Pipeline | Pass1 分段 / Pass2 决策+承诺 / Pass4 摘要 / run_pipeline 编排 | 16-18 |
| F · 冒烟测试 | conftest fixture / 端到端 5 test | 19-20 |

**累计**: 35 Task、52+ 轮对抗性审查、消化 255+ findings(含 13 critical + 59+ major)、6 ADR。详见 [`docs/TECHNICAL.md`](docs/TECHNICAL.md)。

---

## W1 边界(诚实标注)

- **不落 DB**:所有结果只在内存 / UI session,刷新即失(W2 起补 Storage)
- **无检索 / QA**:W3 起补
- **无 UI 分页**:单文件 pipeline,无历史会议列表(W3 起补)
- **推理走云端**:转写文本会发到 DeepSeek 用于抽取(SiliconFlow embedding 现暂未启用)
- **Windows 优先**:数据默认 `D:\meetingbridge-data\`,启动时拒绝云盘同步路径

---

## 隐私边界

- **存储本地**:未来 SQLite + Chroma 全部落 `D:\meetingbridge-data\`,不上云
- **PII 日志脱敏**:INFO 级日志对 chunk 文本 / quote / statement 等字段做 sha256 hash
- **API key**:仅在 `.env.local`(gitignored),日志侧无泄露路径

---

## 技术栈

- **语言**:Python 3.11-3.13
- **UI**:Streamlit 1.40+
- **schema / 校验**:Pydantic v2 + pydantic-settings v2
- **LLM**:openai SDK 1.40+(通过 DeepSeek base_url)+ tenacity(重试)
- **Embedding**:SiliconFlow HTTP API(BGE-M3,1024 维)
- **Storage**:SQLite + FTS5 / ChromaDB 1.x(W2 起)
- **日志**:structlog 24.4(JSON 输出 + PII redaction processor)
- **ID**:blake3 8-byte 16-hex 指纹
- **依赖 / 构建**:uv workspace(5 member,hatchling)

---

## 开发工作流

每完成一个 Task,派 1-2 个独立 [Explore agent](https://docs.claude.com/) 做对抗性审查,产出结构化 findings。critical/major 必修,minor/nit 记 backlog。累计 250+ findings 已消化 → 详见 [`docs/TECHNICAL.md`](docs/TECHNICAL.md) §6 与开发计划追踪日志。

关键节点(schema 冻结 / LLMClient / Pipeline 编排)强制走**双 agent 并行 + 收敛审查**三轮制。

---

## License

MIT (待正式添加 LICENSE 文件)。
