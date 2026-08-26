r"""
mb_storage.schema — SQLite DDL + open_database (W2 阶段第一步)
==============================================================

架构文档 §4.4 line 297-307 的 9 张主表 (projects / meetings / participants /
utterances / utterances_fts / decisions / commitments / state_transitions /
contradictions) 的 DDL 常量 + PRAGMA + 幂等 initialize_schema + open_database
Path 组装.

**注意**: 本 docstring 用 raw string (顶部 r 前缀) 因内含 Windows 路径反斜杠
(D:\meetingbridge-data\...), 否则 Python 3.12+ 触发 SyntaxWarning: invalid escape.

## Task 21 落地范围

**含**:
- DDL 常量元组 (`_DDL_STATEMENTS`), IF NOT EXISTS 幂等
- 10 处 enum CHECK 约束 (values 与 mb_core.schemas Literal 一一对齐; contradictions 加
  type/severity/status/entity_kind_a/entity_kind_b 5 处) + decisions 1 处 self-loop CHECK
- 6 处 FK ON DELETE SET NULL (avoid single-participant/meeting 删除阻塞, ADR-006;
  新增 contradictions.project_id)
- 补齐架构漂移的 7 列 (ADR-006): decisions.made_by/quote; commitments.
  supporting_utterance_ids/quote/confidence; state_transitions.confidence
- `apply_pragmas(conn)` — 架构 §4.4 line 341: WAL + busy_timeout=5000; 加 foreign_keys=ON
- `initialize_schema(conn)` — 显式 BEGIN/COMMIT/ROLLBACK 事务包裹
- `open_database(data_root, filename="meetingbridge.db")` — Path 组装 + connect + PRAGMA + DDL
- `close_database(conn)` — WAL checkpoint 后 close (Windows 长驻场景)

**不含** (docstring 显式声明, 避免下一 Task 重造):
- `embedding_cache` 表 — 架构 line 339 明确要求独立文件 `D:\meetingbridge-data\cache.db`
  (避免 VACUUM 阻塞主库). 未来单独一 Task 开一个 `open_cache_database()` 分支.
- FTS5 sync triggers — external-content 模式要求写入时手动 INSERT INTO utterances_fts
  或加 3 个 AFTER INSERT/UPDATE/DELETE triggers. 二者都依赖写入路径落地, 本 Task 不做.
- 字段名 mapper (Decision.statement → content / Commitment.action → content /
  Commitment.deadline → due_date / Utterance.start_ms → start_ts). 见 ADR-003
  决策 2, 责任在下一 Task `mb_storage.mappers`.
- 索引 — retrieval query pattern 未落地, 早补易漂移 (常见坑: 覆盖索引缺列, 反倒把
  SQLite 优化器带偏). W3 起 HybridRetriever 时按 EXPLAIN QUERY PLAN 补.
- Chroma 初始化 — ADR-004 chromadb 1.x spike 独立 Task.
- 云盘同步护栏 — `mb_shared.config.Settings.data_root` 启动时已校验 (Task 2 落地).

## 契约 (关键)

### PRAGMA 契约 (架构 §4.4 line 341)

- `journal_mode = WAL` — 并发读写不阻塞. 首次设置会创建 -wal / -shm 兄弟文件,
  Windows 上 sqlite 会持有这两个文件到 conn.close() (**Streamlit 长驻场景务必显式
  close, 或用 close_database()**). PRAGMA 返回一行 (新 mode); 显式 fetch 避免歧义.
- `busy_timeout = 5000` — 5s 等锁, 与架构显式值一致.
- `foreign_keys = ON` — **SQLite 默认关**, 必须每连接强开, 否则 FK 约束是摆设.

### 事务契约

Python stdlib `sqlite3` 在 `isolation_level=""` (默认) 下**不**为 DDL 隐式 BEGIN
(仅 INSERT/UPDATE/DELETE/REPLACE 前隐式). 因此 `with conn:` 上下文管理器在纯 DDL
序列上 **不构成事务** —— 无 commit/rollback 语义. 本文件 `initialize_schema` 用
显式 `BEGIN → for-loop → COMMIT / except → ROLLBACK` 保证契约: 任一 DDL 失败整体
回滚, 避免半初始化的库.

### CHECK 约束值集契约 (与 mb_core.schemas 同步)

**改一处改两处**: 本文件顶部私有常量元组 `_COMMITMENT_STATES` 等承载 CHECK IN 的
枚举值, 值集必须与 `mb_core.schemas` 的 Literal 完全对齐. 修改 mb_core.schemas 的
Literal 时**必须同步**本文件常量. 不 from mb_core import 是刻意选择 —— 避免
storage→core 依赖反转 (ADR-003 分层意图: storage 只 mapping, 不引 core 类型).

### FTS5 契约

`utterances_fts` 用 external-content 模式 (`content='utterances',
content_rowid='rowid'`), **不复制文本数据**, 仅索引. 写入端在下一 Task 补:
```sql
INSERT INTO utterances_fts(rowid, text) VALUES (new.rowid, new.text);
```
或 3 个 AFTER INSERT/UPDATE/DELETE trigger. 本 Task 建表后, 未加入索引的
utterance 走 FTS5 MATCH 查询会返回空 —— 是符合契约的空, 不是 bug.

`tokenize='unicode61'`: SQLite 内置 tokenizer, 对 Latin 好, 对 CJK **按 codepoint
切**. 架构 §4.5.1 line 353 说"jieba+英文空格": 中文 tokenization **在写入端预处理**,
把 jieba 切好的 tokens 用空格 join 后存进 `utterances.text` 复制列或独立
`utterances_fts` 手动插入; FTS5 层不装 jieba tokenizer.

**W2 已知漂移**: 未加 CJK 专用 tokenizer 之前, 单字查询 (如"李"匹配"李四") 可能
命中过多. W3 中期评估.

### created_at 时间格式契约

- SQL 侧默认 `strftime('%Y-%m-%dT%H:%M:%fZ', 'now')` 产出**毫秒精度** ISO-8601 UTC
  (`2026-07-20T10:30:00.123Z`).
- Pydantic 侧 `AwareDatetime.isoformat()` 默认**微秒精度**带偏移
  (`2026-07-20T10:30:00.123456+00:00`).
- 反向 hydrate: Python 3.11+ `datetime.fromisoformat()` 二者都能 parse (Z 支持自 3.11).
- **等值比较陷阱**: `dt == datetime.now(UTC)` 存-读一次后微秒被截断, 会偶发不等.
  Mapper 层 (下一 Task) 若做等值断言, 需 `dt.replace(microsecond=(dt.microsecond // 1000) * 1000)`
  统一到毫秒精度.

### 列名与 Pydantic schema 字段名的解耦 (ADR-003 决策 2)

DDL 忠于架构 §4.4 (SQL 列名), Pydantic schema 忠于业务语义. **两侧不动**,
mapping 集中在下一 Task 的 `mb_storage.mappers`. 已知需 mapping:

| Pydantic (schema) | SQL 列 | 出处 |
|---|---|---|
| `Decision.statement` | `decisions.content` | ADR-003 决策 2 |
| `Commitment.action` | `commitments.content` | 架构 line 304 (ADR-003 未明写) |
| `Commitment.deadline` | `commitments.due_date` | ADR-003 决策 2 |
| `Utterance.start_ms / end_ms` | `utterances.start_ts / end_ts` | 架构 line 300 |

## 引用

- 架构 §4.4 (line 292-341) — DDL + PRAGMA + Saga
- ADR-003 (schema/SQL 字段名解耦) — mapping 责任在 mb_storage
- ADR-004 (chromadb 1.x 升级) — Chroma 部分不在本文件
- ADR-006 (本 Task 补齐架构漂移) — decisions/commitments/state_transitions 补 7 列 + CHECK + FK SET NULL
- Task 2 (mb_shared.config) — data_root 云盘护栏
"""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Final

_log = logging.getLogger(__name__)


DEFAULT_DB_FILENAME: Final[str] = "meetingbridge.db"


_ADD_COL_RE = re.compile(
    r"ALTER\s+TABLE\s+(?P<table>\w+)\s+ADD\s+(?:COLUMN\s+)?(?P<column>\w+)",
    re.IGNORECASE,
)

# 3.35 (2021-03) 是"FTS5 + WAL + 事务里创建虚表"的稳妥基线. Python 3.11+ 官方
# wheel 附带的 sqlite 全部 >= 3.40, 但 conda / 老 Windows Store Python / 精简发行版
# 可能落到 3.6.x, 需要前置 fail-fast.
MIN_SQLITE_VERSION: Final[tuple[int, int, int]] = (3, 35, 0)

# ADR-009 时间语义 schema 版本号。每次 schema 变更递增 1，迁移自动补差。
# Task 42 (ADR-011): v3 加 projects 项目总结列。
_SCHEMA_VERSION: Final[int] = 3


# ─── version ║ upgrade <function> ──────────────────────────────
_MIGRATIONS: Final[dict[int, str]] = {
    1: """\
ALTER TABLE meetings ADD COLUMN meeting_date TEXT;
ALTER TABLE meetings ADD COLUMN meeting_date_source TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE meetings ADD COLUMN meeting_timezone TEXT;
ALTER TABLE meetings ADD COLUMN meeting_date_expression TEXT;
ALTER TABLE commitments ADD COLUMN deadline_expression TEXT;

-- 回填已有源时刻的旧行
UPDATE meetings
   SET meeting_date      = substr(started_at, 1, 10),
       meeting_date_source = 'source_started_at',
       meeting_timezone    = 'UTC'
 WHERE started_at IS NOT NULL;
""",
    2: """\
ALTER TABLE meetings ADD COLUMN meeting_summary TEXT;
ALTER TABLE meetings ADD COLUMN tldr_json TEXT NOT NULL DEFAULT '[]';
""",
    3: """\
ALTER TABLE projects ADD COLUMN summary TEXT;
ALTER TABLE projects ADD COLUMN summary_tldr_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE projects ADD COLUMN summary_updated_at TEXT;
""",
}


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    if not rows:
        return False
    return any(row[1].upper() == column.upper() for row in rows)

__all__ = [
    "DEFAULT_DB_FILENAME",
    "MIN_SQLITE_VERSION",
    "apply_pragmas",
    "close_database",
    "initialize_schema",
    "open_database",
]


# ─── CHECK 约束值集常量 (与 mb_core.schemas Literal 一一对齐) ─────
#
# **改一处改两处**: 修改 mb_core.schemas 里对应的 Literal 时, 必须同步本文件.
# 不 from mb_core import 避免 storage→core 依赖反转 (ADR-003 分层意图).

_COMMITMENT_STATES: Final[tuple[str, ...]] = ("PENDING", "DONE", "MODIFIED", "UNKNOWN")
_DECISION_TYPES: Final[tuple[str, ...]] = (
    "technical", "process", "resource", "product", "other",
)
_STATE_TRANSITION_TRIGGERS: Final[tuple[str, ...]] = ("RULE", "LLM", "MANUAL")
# 矛盾检测 (ADR-012)。枚举 4 值一次写全, MVP 只产出前两个
# (decision_reversal / commitment_conflict)。与 mb_core.schemas 的 Literal 一一对齐。
_CONTRADICTION_TYPES: Final[tuple[str, ...]] = (
    "factual_contradiction", "decision_reversal", "commitment_conflict", "stance_drift",
)
_CONTRADICTION_SEVERITIES: Final[tuple[str, ...]] = ("critical", "major", "minor")
_CONTRADICTION_STATUSES: Final[tuple[str, ...]] = ("open", "resolved", "dismissed")
_CONTRADICTION_ENTITY_KINDS: Final[tuple[str, ...]] = ("decision", "commitment", "fact")


def _sql_in_clause(values: tuple[str, ...]) -> str:
    """把 ('a','b','c') 拼成 SQL "IN ('a','b','c')" 片段. 值集全 ASCII 无引号, 直拼安全."""
    return "IN (" + ", ".join(f"'{v}'" for v in values) + ")"


# ─── DDL 常量元组 (顺序敏感: FK 目标表必须先建) ─────────────────
#
# 每条语句独立执行 (sqlite3.Connection.execute 一次一条; executescript 走 autocommit,
# 与本文件"initialize_schema 用显式事务包裹"契约冲突, 故不用).

_DDL_STATEMENTS: Final[tuple[str, ...]] = (
    # 1. projects — 顶层容器 (跨会议聚合的锚点).
    """
    CREATE TABLE IF NOT EXISTS projects (
        id          TEXT PRIMARY KEY,
        name        TEXT NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )
    """,
    # 2. meetings — FK projects. project_id nullable: W2 允许无项目会议.
    # ADR-009 增加 meeting_date/date_source/timezone/expression 四列.
    # Task 33 增加 meeting_summary/tldr_json 两列.
    """
    CREATE TABLE IF NOT EXISTS meetings (
        id          TEXT PRIMARY KEY,
        project_id  TEXT,
        title       TEXT,
        started_at  TEXT,
        source      TEXT,
        raw_path    TEXT,
        status      TEXT NOT NULL DEFAULT 'ingested',
        meeting_date              TEXT,
        meeting_date_source       TEXT NOT NULL DEFAULT 'unknown',
        meeting_timezone          TEXT,
        meeting_date_expression   TEXT,
        meeting_summary           TEXT,
        tldr_json                 TEXT NOT NULL DEFAULT '[]',
        created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        FOREIGN KEY (project_id) REFERENCES projects(id)
    )
    """,
    # 3. participants — 会议内说话人身份. unified_person_id 跨会议实体消解 (W6+).
    """
    CREATE TABLE IF NOT EXISTS participants (
        id                  TEXT PRIMARY KEY,
        meeting_id          TEXT NOT NULL,
        display_name        TEXT NOT NULL,
        unified_person_id   TEXT,
        FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
    )
    """,
    # 4. utterances — 转写基本单元.
    # start_ts/end_ts 单位 ms (对应 Utterance.start_ms/end_ms, mapper 改名不改单位).
    # speaker_id nullable → SET NULL: W6 合并 participants 时不阻塞.
    """
    CREATE TABLE IF NOT EXISTS utterances (
        id          TEXT PRIMARY KEY,
        meeting_id  TEXT NOT NULL,
        speaker_id  TEXT,
        start_ts    INTEGER,
        end_ts      INTEGER,
        text        TEXT NOT NULL,
        seq         INTEGER NOT NULL,
        FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE,
        FOREIGN KEY (speaker_id) REFERENCES participants(id) ON DELETE SET NULL
    )
    """,
    # 5. utterances_fts — FTS5 external-content 索引. 见文件顶 "FTS5 契约"节.
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS utterances_fts USING fts5(
        text,
        content='utterances',
        content_rowid='rowid',
        tokenize='unicode61'
    )
    """,
    # 6. decisions — ADR-006 补齐架构漂移: 加 made_by/quote 列.
    # decision_type CHECK 5 值; parent_decision_id 自引用 + CHECK 防自环 + SET NULL.
    # supporting_utterance_ids: JSON array TEXT (SQLite 无 array 类型).
    # made_by: JSON array TEXT (集体决策 min_length=1).
    f"""
    CREATE TABLE IF NOT EXISTS decisions (
        id                          TEXT PRIMARY KEY,
        meeting_id                  TEXT NOT NULL,
        content                     TEXT NOT NULL,
        decision_type               TEXT NOT NULL CHECK (decision_type {_sql_in_clause(_DECISION_TYPES)}),
        confidence                  REAL NOT NULL,
        made_by                     TEXT NOT NULL,
        supporting_utterance_ids    TEXT NOT NULL,
        quote                       TEXT NOT NULL,
        parent_decision_id          TEXT,
        created_at                  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        CHECK (parent_decision_id IS NULL OR parent_decision_id != id),
        FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE,
        FOREIGN KEY (parent_decision_id) REFERENCES decisions(id) ON DELETE SET NULL
    )
    """,
    # 7. commitments — ADR-006 补齐架构漂移: 加 supporting_utterance_ids/quote/
    # confidence 三列. current_state CHECK 4 值. source_utterance_id 保留作 UI 主要
    # 溯源锚 (mapper 层从 utterance_ids[0] 填). ON DELETE SET NULL 让删原句时承诺保留.
    # ADR-009 deadline_expression 列.
    f"""
    CREATE TABLE IF NOT EXISTS commitments (
        id                          TEXT PRIMARY KEY,
        meeting_id                  TEXT NOT NULL,
        owner_participant_id        TEXT,
        content                     TEXT NOT NULL,
        due_date                    TEXT,
        current_state               TEXT NOT NULL CHECK (current_state {_sql_in_clause(_COMMITMENT_STATES)}),
        confidence                  REAL NOT NULL,
        quote                       TEXT NOT NULL,
        supporting_utterance_ids    TEXT NOT NULL,
        source_utterance_id         TEXT,
        deadline_expression         TEXT,
        last_checked_at             TEXT,
        created_at                  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE,
        FOREIGN KEY (owner_participant_id) REFERENCES participants(id) ON DELETE SET NULL,
        FOREIGN KEY (source_utterance_id) REFERENCES utterances(id) ON DELETE SET NULL
    )
    """,
    # 8. state_transitions — ADR-006 补齐: 加 confidence 列.
    # trigger / from_state / to_state 三处 CHECK.
    # evidence_chunk_id 无 FK: chunk 存 Chroma, SQL 侧不建 chunks 表.
    # evidence_meeting_id SET NULL 让删证据会议时 transition 保留.
    f"""
    CREATE TABLE IF NOT EXISTS state_transitions (
        id                      TEXT PRIMARY KEY,
        commitment_id           TEXT NOT NULL,
        from_state              TEXT NOT NULL CHECK (from_state {_sql_in_clause(_COMMITMENT_STATES)}),
        to_state                TEXT NOT NULL CHECK (to_state {_sql_in_clause(_COMMITMENT_STATES)}),
        transition_time         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        trigger                 TEXT NOT NULL CHECK (trigger {_sql_in_clause(_STATE_TRANSITION_TRIGGERS)}),
        confidence              REAL NOT NULL,
        evidence_meeting_id     TEXT,
        evidence_chunk_id       TEXT,
        reasoning               TEXT,
        FOREIGN KEY (commitment_id) REFERENCES commitments(id) ON DELETE CASCADE,
        FOREIGN KEY (evidence_meeting_id) REFERENCES meetings(id) ON DELETE SET NULL
    )
    """,
    # 9. contradictions — 跨会议矛盾 (ADR-012, Pass3)。引用型实体:
    # entity_id_a/b 是多态软引用 (decision 或 commitment, 由 entity_kind_* 承载指向),
    # 故无 FK (对齐 state_transitions.evidence_chunk_id 无 FK 的理由)。
    # detected_meeting_id → meetings CASCADE: 矛盾是「某次会议引入的」, 删会议跟着走。
    # project_id → projects SET NULL: 矛盾保留, 仅脱离项目 (对齐 meetings.project_id)。
    # evidence_chunk_id 无 FK: chunk 存 Chroma 不在 SQLite。
    f"""
    CREATE TABLE IF NOT EXISTS contradictions (
        id                    TEXT PRIMARY KEY,
        project_id            TEXT,
        type                  TEXT NOT NULL CHECK (type {_sql_in_clause(_CONTRADICTION_TYPES)}),
        severity              TEXT NOT NULL CHECK (severity {_sql_in_clause(_CONTRADICTION_SEVERITIES)}),
        status                TEXT NOT NULL CHECK (status {_sql_in_clause(_CONTRADICTION_STATUSES)}),
        description           TEXT NOT NULL,
        entity_kind_a         TEXT NOT NULL CHECK (entity_kind_a {_sql_in_clause(_CONTRADICTION_ENTITY_KINDS)}),
        entity_id_a           TEXT,
        entity_kind_b         TEXT NOT NULL CHECK (entity_kind_b {_sql_in_clause(_CONTRADICTION_ENTITY_KINDS)}),
        entity_id_b           TEXT,
        detected_meeting_id   TEXT NOT NULL,
        evidence_chunk_id     TEXT,
        reasoning             TEXT,
        confidence            REAL NOT NULL,
        created_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE SET NULL,
        FOREIGN KEY (detected_meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
    )
    """,
    # 10. facts — 时序事实层 (ADR-013, Step 2)。轻量表, 无枚举 CHECK (entity/attribute/
    # value 自由文本), 仅 confidence 一条 0..1 范围 CHECK (与 Pydantic 的 ge/le 对称)。
    # source_meeting_id → meetings CASCADE: 事实是「某次会议引入的」, 删会议跟着走
    # (对齐 decisions/commitments 的 meeting_id CASCADE)。
    # 无 project_id 列 (ADR-013 D7): 项目过滤靠 source_meeting_id → meetings.project_id JOIN。
    # valid_from/valid_to 用 TEXT 存 ISO date, 半开区间 [valid_from, valid_to) (ADR-013 D4)。
    """
    CREATE TABLE IF NOT EXISTS facts (
        id                TEXT PRIMARY KEY,
        entity            TEXT NOT NULL,
        attribute         TEXT NOT NULL,
        value             TEXT NOT NULL,
        valid_from        TEXT,
        valid_to          TEXT,
        source_meeting_id TEXT NOT NULL,
        quote             TEXT NOT NULL,
        confidence        REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
        created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        FOREIGN KEY (source_meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
    )
    """,
)


# ─── PRAGMA 应用 ────────────────────────────────────────────────


def apply_pragmas(conn: sqlite3.Connection) -> None:
    """应用架构 §4.4 line 341 的 PRAGMA 组合到已打开连接.

    - `journal_mode=WAL`: 并发读写不阻塞. 首次启用会创建 .db-wal / .db-shm 兄弟文件,
      Windows 上 sqlite 会持有这两个文件到 conn.close() (**Streamlit 长驻场景务必显式
      close, 或用 close_database()**). PRAGMA 返回一行 (新 mode); 显式 fetch 避免歧义.
    - `busy_timeout=5000`: SQLite 等锁 5s 后 raise sqlite3.OperationalError.
    - `foreign_keys=ON`: SQLite **每连接** 默认关闭 FK 约束; 未 ON 时 ON DELETE
      CASCADE/SET NULL 都是摆设.

    幂等: 重复调用不产生副作用.
    """
    cur = conn.cursor()
    try:
        # journal_mode PRAGMA 是 query-form, fetch 避免驱动内部游标状态残留.
        cur.execute("PRAGMA journal_mode = WAL")
        cur.fetchone()
        cur.execute("PRAGMA busy_timeout = 5000")
        cur.execute("PRAGMA foreign_keys = ON")
    finally:
        cur.close()


# ─── DDL 幂等执行 ───────────────────────────────────────────────


def initialize_schema(conn: sqlite3.Connection) -> None:
    """在已打开连接上顺序执行所有 DDL 语句 (IF NOT EXISTS 幂等), 然后跑迁移。

    **显式事务包裹**: Python stdlib sqlite3 在默认 isolation_level="" 下不为 DDL
    隐式 BEGIN, 因此 `with conn:` 无 commit/rollback 语义. 本函数用显式
    BEGIN → for-loop → COMMIT / except → ROLLBACK 保证契约: 任一 DDL 失败整体回滚,
    避免半初始化的库.

    虚表 (FTS5 VIRTUAL TABLE) 在事务里创建是合法的 (SQLite >= 3.35, open_database
    已前置校验).

    **前置**: `apply_pragmas(conn)` 应先调 (open_database 已保证).
    重复调用: 全部 IF NOT EXISTS, 已存在的表不重建.
    """
    try:
        conn.execute("BEGIN")
        for ddl in _DDL_STATEMENTS:
            conn.execute(ddl)
        _run_migrations(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _run_migrations(conn: sqlite3.Connection) -> None:
    """从 `PRAGMA user_version` 起按序完成未跑的迁移。带 column_exists 幂等保护。"""
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current > _SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库 schema v{current} 高于当前代码 v{_SCHEMA_VERSION}，"
            "请升级 mb-storage 或迁移数据后重建。"
        )
    for version in range(current + 1, _SCHEMA_VERSION + 1):
        sql = _MIGRATIONS.get(version)
        if sql is None:
            raise RuntimeError(f"缺少迁移 v{version} 的 SQL")
        for statement in sql.split(";"):
            statement = statement.strip()
            if not statement:
                continue
            upper = statement.upper()
            if upper.startswith("ALTER TABLE ") and "ADD COLUMN" in upper:
                m = _ADD_COL_RE.match(statement)
                if m is not None:
                    table = m.group("table")
                    column = m.group("column")
                    if _column_exists(conn, table, column):
                        continue  # 幂等：列已经存在
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version}")


# ─── 顶层入口 ───────────────────────────────────────────────────


def open_database(
    data_root: Path | str,
    *,
    filename: str = DEFAULT_DB_FILENAME,
    check_same_thread: bool = False,
) -> sqlite3.Connection:
    """打开 (或首次创建) MeetingBridge SQLite 主库, 保证 schema 已初始化.

    参数
    ----
    data_root
        数据根目录 (来自 `mb_shared.config.Settings.data_root`; 已在 Settings 层校验
        非云盘同步路径). 不存在则创建 (parents=True, exist_ok=True), 便于测试用
        `tmp_path` 传入. 若 data_root 在只读盘 (光驱/写保护 U 盘) 或权限受限目录
        (Windows `C:\\Program Files\\...`), `mkdir` 抛 PermissionError/OSError;
        调用方 (Streamlit 启动流程) 应捕获并提示用户改 Settings.data_root.
    filename
        库文件名, 默认 `meetingbridge.db`. **内部参数, 不接受终端用户输入**;
        若未来某 Task 想暴露给 UI, 调用方须先白名单校验
        (`re.match(r'^[a-zA-Z0-9_.-]+\\.db$', filename)`), 否则用户可传
        `../../etc/passwd.db` 逃出 data_root.
    check_same_thread
        默认 `False` — Streamlit ScriptRunner 每次 rerun 可能在不同线程访问同一
        Connection, 若走 stdlib 默认 True 会 raise ProgrammingError.
        **调用方责任**: 关闭 check_same_thread 后, 若多线程并发写入, 须用
        `threading.Lock` 串行化 (或 Repository 层内建 Lock). W1-W2 pytest 单线程
        场景不受影响.

    返回
    ----
    `sqlite3.Connection`, 已应用 PRAGMA + 初始化 schema. `row_factory` 设为
    `sqlite3.Row` 便于列名访问 (`row["id"]`); Repository 层若需 tuple 拆包可覆盖
    (`conn.row_factory = None`).

    **调用方负责 close** (推荐用 `close_database()` 而非 `conn.close()`, 前者会先
    checkpoint WAL, 避免 Windows 上 -wal 文件残留). Streamlit 场景应在 session
    结束 (或 `on_stop` 回调) 显式 close.

    幂等: 已存在的库文件不清空; DDL IF NOT EXISTS.

    Raises
    ------
    RuntimeError
        SQLite 版本 < 3.35 (FTS5 IF NOT EXISTS + 事务虚表 需要).
    sqlite3.OperationalError
        DDL 失败 (罕见, e.g. tokenizer 不识别). initialize_schema 会 rollback.
    PermissionError / OSError
        data_root 不可写 (只读盘 / 权限不足).
    """
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        raise RuntimeError(
            f"需要 SQLite >= {'.'.join(map(str, MIN_SQLITE_VERSION))} "
            f"(FTS5 IF NOT EXISTS + 事务虚表), 当前 {sqlite3.sqlite_version}"
        )

    data_root_path = Path(data_root)
    data_root_path.mkdir(parents=True, exist_ok=True)
    db_path = data_root_path / filename
    is_new = not db_path.exists()

    # sqlite3.connect 在 Python 3.11+ 通过 os.fspath 直接接受 Path, 但显式 str 便于
    # 日志格式化和 mypy overload 消歧.
    conn = sqlite3.connect(str(db_path), check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row

    apply_pragmas(conn)
    initialize_schema(conn)

    if is_new:
        _log.info("首次创建 SQLite 主库: %s (sqlite %s)", db_path, sqlite3.sqlite_version)
    else:
        _log.info("打开已存在 SQLite 主库: %s", db_path)

    return conn


def close_database(conn: sqlite3.Connection) -> None:
    """关闭 SQLite 主库连接, 尝试先 checkpoint WAL 到主库文件.

    Windows 上 sqlite 独占 `.db-wal`/`.db-shm` 文件到 conn.close(). 若不 checkpoint
    就 close, 数据仍在 -wal 分支未合并回主库; 用户手动删库/换库/云同步整个 data_root
    可能: (1) 删除失败 (WinError 32 file in use); (2) 主库 .db 里数据落后于 -wal,
    用户以为数据丢了.

    本 helper 先 `PRAGMA wal_checkpoint(TRUNCATE)` 尝试合并 (失败静默吞, 不阻塞
    close), 再 `conn.close()`.

    幂等: 重复调用已关闭的 conn 时 sqlite3 会自 raise ProgrammingError, 由调用方
    捕获或用 try/finally 单次 close 即可.
    """
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        # checkpoint 失败不阻塞 close (常见于连接已被其他游标持有).
        pass
    finally:
        conn.close()
