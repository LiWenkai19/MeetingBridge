# MeetingBridge

> 寄生在飞书 / 腾讯会议之上的**会议增强层** —— 不做 ASR、不做录制,只消费"已有转写文本",
> 在跨会议差异化能力(承诺追踪、带引用 QA、矛盾检测、决策路径)上做深。
>
> **8 周 Web Demo**,粘贴/上传模拟,不对接真实会议 SDK。

**当前进度**: W1–W3 (Task 0-30) 全部完成 — 骨架 + Ingest + Chunker + Pipeline (Pass1/2/4) + Storage (SQLite+Chroma+Saga) + Retrieval (Hybrid) + Web (多页面) · 91 test 全绿。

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
- **多层兜底**:每一步 AI 调用失败都有备用方案——分段失败走字符切分、摘要失败用占位文本——不会整个程序崩溃。
- 重复处理会自动跳过:同一份转写无论导入多少次，系统通过指纹识别去重，不会产生重复数据
- **本地持久化**:断网也能用，数据存你电脑上，不依赖任何云端数据库。关机重启后数据还在。
- **双重查找**（将来 QA 功能使用）:既能按关键词精确匹配，也能按句子含义搜索——搜"付钱"也能找到包含"转账"的发言。
- **项目代码**按职责拆成 5 个独立模块，互不干扰、易于维护。

---

## 通俗版介绍（给不写代码的人）

### 这到底是什么？

**每次开会**，你和同事在飞书/腾讯会议上聊了很多事情——谁做了什么承诺、做了什么决定、什么时候要完成。但没有分析工具，一周后你可能就忘了谁说了什么。

**MeetingBridge** 就是帮你记住和管理这些东西的工具。你把会议的文字记录粘贴进去，它自动帮你分析：

- 把会上说了什么梳理清楚：参会人、话题、决议、待办、总结
- 以后还可以搜索和提问："李四承诺了什么？""上次讨论 API 升级是哪次会议？"

### 怎么用？

1. 把会议的 SRT 字幕文件或粘贴文字丢进来
2. AI 自动分析并保存到本地
3. 在会议列表和详情页查看结果

### 数据在哪里？

全部在你的电脑上（`D:\meetingbridge-data\`），不上传任何云端，断网也能查看历史记录。只有分析时需要联网调 AI。

### 为什么只有 Pass1、Pass2、Pass4，没有 Pass3？

原计划有 Pass3（术语词典）和 Pass4 的分层摘要，但**被砍掉了**——因为对 8 周演示版的观感贡献不大。架构文档列了这些"砍掉不做的"：

> Pass3 术语词典 Agent、Pass4 分层摘要、Chrome 扩展、FastAPI 独立进程、Dashboard 环形图、A/B 流量分流、10 场评测收敛到 5 场... 等等。

砍掉的原则：**如果 demo 用不到，就先不做**。先做对体验影响最大的功能——导入、分析、查看结果。术语词典和分层摘要留到以后再补。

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

复制 `.env.example` → `.env.local`,填 DeepSeek API key (SiliconFlow key 可选,不上传文件/不用 QA 页面时可略过):

```
MB_DEEPSEEK_API_KEY=sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
MB_SILICONFLOW_API_KEY=sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

`.env.local` 已在 `.gitignore` 里,永不进 git。

### 4. 跑测试（不耗 API 额度，秒级完成）

```powershell
uv run pytest tests/integration/test_pipeline_smoke.py -v
```

预期: `91 passed` 全部通过。

### 5. 启动网页界面（真正调用 AI，需要联网）

```powershell
uv run python -m streamlit run apps/web/streamlit_app.py
```

浏览器自动开 <http://localhost:8501>,三页面:
- **导入会议** — 粘贴/上传 SRT/VTT/TXT/JSON → Pipeline → 持久化
- **会议列表** — 查看所有已导入的会议
- **会议详情** — 查看转写/决议/承诺明细

---

## 项目结构

```
MeetingBridge/
├── apps/web/
│   ├── streamlit_app.py             # W3 多页面入口 (st.navigation)
│   ├── pages/                       # 3 页面 (导入/列表/详情)
│   └── services/                    # 应用边界 (lifecycle/ingest/meetings)
├── packages/
│   ├── shared/  mb_shared/         # 配置 / ID / 日志 / embedding
│   ├── core/    mb_core/           # Ingest + Chunker + Passes + Pipeline
│   ├── llm/     mb_llm/            # LLMClient + FakeLLM
│   ├── storage/ mb_storage/        # SQLite(8表+FTS5) + ChromaRepo + Saga + Reconcile
│   └── retrieval/ mb_retrieval/    # HybridRetriever (dense+BM25+RRF+time decay)
├── tests/
│   ├── conftest.py                 # 全局 fixture (fake_llm / SRT samples / factory)
│   ├── integration/                # 端到端 pipeline + provenance 测试
│   ├── storage/                    # schema/mappers/sqlite/chroma/saga/reconcile
│   ├── retrieval/                  # hybrid retrieval 测试
│   └── web/                        # UI services + import allowlist 测试
├── docs/
│   ├── TECHNICAL.md                # 技术文档 (随 Task 更新)
│   └── adr/                        # 8 个 ADR
├── .env.example                    # 配置模板 (MB_ 前缀)
├── pyproject.toml                  # uv workspace root
└── uv.lock                         # 依赖锁
```

---

## 已完成 Task (W1–W3: 0-30)

| 阶段 | 内容 | Task |
|---|---|---|
| A · 骨架 & Shared | uv workspace / schemas / config / ids / logging / 依赖钉版 | 0-5 |
| B · LLM & Embedding | LLMClient (tenacity + Pydantic 反哺) / FakeLLM / SiliconFlow embedding | 6-8 |
| C · Ingest | IngestionAdapter Protocol / UploadAdapter (SRT/VTT/TXT/JSON) / MockAdapter | 9-12 |
| D · Chunker | L1 逐 utterance / L2 语义段 / 独白 800 token 硬切兜底 | 13-15 |
| E · Pipeline | Pass1 分段 / Pass2 决策+承诺 / Pass4 摘要 / run_pipeline 编排 | 16-18 |
| F · 冒烟测试 | conftest fixture / 端到端 5 test | 19-20 |
| G · Storage | SQLite schema (8表+FTS5) / mappers / sqlite_repo 读写 / ChromaDB spike + chroma_repo / Saga / Reconcile | 21-28 |
| H · Retrieval | HybridRetriever (dense+BM25+RRF+time decay) | 29 |
| I · Web UI | 多页面 Streamlit (导入/列表/详情) + durable ingest + services 边界 | 30 |

**累计**: 45 Task、75+ 轮对抗性审查、消化 393+ findings(含 23 critical + 95+ major)、8 ADR。详见 [`docs/TECHNICAL.md`](docs/TECHNICAL.md)。

---

## 当前局限（诚实地告诉你现在还不能做什么）

- **分析需要联网**:文本会发给 DeepSeek（AI 分析）和 SiliconFlow（文本向量化），需要联网且有 API 额度。
- **只支持 DeepSeek**: 暂时没用其他 AI 服务（如 Claude、GPT）。
- **还不能搜索或提问**: 后台搜索能力已经完成，但网页界面上还没有搜索框和问答功能。这是下一步要做的。
- **不能追踪承诺状态和检测矛盾**: 跨会议分析属于后续功能。
- **不能处理超长会议**: 超过 40000 字的转写文本目前会被拒绝。
- **设计上优先支持 Windows**: 数据默认存 `D:\meetingbridge-data\`，启动时会检查不在云盘同步文件夹下（避免文件被锁定）。

---

## 隐私保护

- **数据存在本地**: 所有分析和索引结果存你电脑的 `D:\meetingbridge-data\` 文件夹，不会上传到任何云端服务器。
- **日志不泄露内容**: 运行日志里不会记录你的会议原文——敏感内容会被替换成不可逆的加密指纹。
- **API 密钥安全**: 你的 DeepSeek 和 SiliconFlow 密钥只存在 `.env.local` 文件里，不会被提交到 Git 仓库。

---

## 技术栈

- **语言**:Python 3.11-3.13
- **UI**:Streamlit 1.40+
- **schema / 校验**:Pydantic v2 + pydantic-settings v2
- **LLM**:openai SDK 1.40+(通过 DeepSeek base_url)+ tenacity(重试)
- **Embedding**:SiliconFlow HTTP API(BGE-M3,1024 维)
- **Storage**:SQLite(8 表 + FTS5 BM25)+ ChromaDB 1.x, Saga 三状态机 + 崩溃恢复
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
