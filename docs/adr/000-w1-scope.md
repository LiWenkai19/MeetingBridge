# ADR 000: W1 Task 0 交付范围与已知漂移

- 状态: Accepted
- 决策日期: 2026-07-18
- 决策者: A 同学 (执行) + Adversarial Review Agent (审查)

## 上下文

架构文档 `../ARCHITECTURE.md` §6 描绘了完整的目录树 (~130 项)。
Task 0 只落地骨架子集,不建全部空文件。审查发现如果不显式记录,
Task 5/W2 会重复漏项。

## 决策

**Task 0 建立以下最小集**:

1. 根 `pyproject.toml` (uv workspace root, 依赖表暂空)
2. 5 个 workspace member 的 `pyproject.toml` (最小 hatchling 骨架)
3. 每个 `src/mb_<slug>/__init__.py` (含 passes/, ingest/ 子包)
4. 目录树: apps/web/{pages,components,services}, packages/*/src/,
   tests/{unit,integration,smoke}, scripts, evals/datasets/golden_meetings,
   samples, docs/adr
5. `.env.example` (含 MB_ 前缀契约注释)
6. `.gitignore` (Python + Windows + Streamlit secrets;
   *注意* 不用 `*.jsonl` 全库通配, 因 evals/*.jsonl 是要入库的 gold 数据)
7. `README.md` (含 Task 0 已建 vs 待建对照)
8. 本 ADR

**Task 0 明确不建 (归入后续 Task)**:

| 文件 / 目录 | 归属 Task |
|---|---|
| `apps/web/main.py`, `state.py`, `services/api.py` | W3-W6 |
| `apps/web/pages/1_ingest.py` 等 4 页 + `9_debug.py` | W3-W6 |
| `packages/*/src/mb_*/**.py` 各功能模块 | Task 1a-20 |
| `evals/qa_pairs.jsonl`, `contradiction_cases.jsonl` | B 同学 W2-W6 逐步写入 |
| `evals/metrics/`, `evals/runners/`, `evals/reports/` | W4-W6 |
| `docs/adr/001-004-*.md` (架构 §6 line 709-712 列出的 4 篇) | 待相应决策点写 |
| `docs/runbook/*.md` | W7-W8 |
| `scripts/{bootstrap,run-demo,eval}.ps1` | W7-W8 |
| `scripts/benchmark_embedding.py` | 已改走 SiliconFlow API, 该脚本降级为 W2+ 可选 |
| `.github/workflows/ci.yml` | W2 |
| `.pre-commit-config.yaml` | W2 (架构 §4.7 强约束: pages/ 禁止 import packages.storage/llm) |
| `uv.lock` | Task 5 首次 `uv sync` 自动生成 |
| `tests/conftest.py` + 各测试 | Task 19-20 |

## 已知偏差(architecture drift, 记录不修)

1. **架构文档物理位置**: `E:\25-26summer\会议分析Agent\docs\ARCHITECTURE.md`,
   在 `meetingbridge/` 仓库外的父目录。§6 目录树把 `docs/architecture.md` 画在
   `meetingbridge/docs/` 内。
   - **处理**: W7-W8 交付时通过 `scripts/prepare_release.ps1` (待建) 复制进仓库内;
     或在项目 GH Release 时把父目录 `docs/` 一起打包。
   - README 已在顶部标注此漂移。

2. **Scripts 目录中 `benchmark_embedding.py`**:
   架构文档 §7 W1 硬同步点原本是"BGE-M3 CPU 吞吐 spike 定生死"。
   用户 Task 0 决策改走 SiliconFlow API,该 spike 降级为可选,该脚本推迟到 W2+ 或彻底不做。

3. **中文路径风险**:
   项目上级目录 `会议分析Agent` 含中文,已知在 `subprocess.run(shell=True)`、
   HuggingFace 缓存下载等场景可能命中 GBK 回退。
   - **缓解**: README 强制要求 `PYTHONUTF8=1 + chcp 65001`;
     `scripts/bootstrap.ps1` (W7 建) 首行执行。

## 对抗性审查记录

Task 0 由 Explore agent 独立审查,产出 10 条 findings:
- 2 条 critical (workspace pyproject 缺失 + `*.jsonl` 挡 gold 数据) —— 已修
- 5 条 major (架构文档路径、前缀契约、目录漂移未记录、dist/import 命名、`.gitignore` D:\ 死行) —— 已修/已记录
- 3 条 minor (README 私有 plan 路径、`.streamlit/secrets.toml` 缺失、中文路径) —— 已修/已记录

**收敛审查(第二轮)** 由第二个独立 Explore agent 执行,verify 10 条 FIXED + 发现 1 条 NEW critical:
- **NEW-C1**: 根 `pyproject.toml` 声明 `name = "meetingbridge"` 与 `dependencies = [...]` 但缺 `[build-system]`,
  `uv sync` 会 fallback 到 setuptools 尝试把 root 装成 editable package,因找不到 `meetingbridge/` 顶层目录而失败。
  - **修复**: 根 pyproject 加 `[tool.uv] package = false` 声明 virtual workspace root。
  - **状态**: 已修 (Task 0 收敛修复)。

Review agent 未 flag 但值得未来注意:
- `docs/adr/003-utterance-id-not-substring.md` (M1 已采纳) 应在 Task 1c 冻结 Decision schema 时同步写。
