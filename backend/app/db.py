"""SQLite 初始化、每请求连接与原子状态持久化。"""

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import aiosqlite

from .config import settings


DDL = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  visitor_id TEXT NOT NULL,
  session_id TEXT,
  event_name TEXT NOT NULL,
  payload_json TEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY,
  visitor_id TEXT NOT NULL,
  role TEXT NOT NULL,
  difficulty TEXT NOT NULL,
  prompt_version TEXT DEFAULT 'v1.3',
  actual_rounds INTEGER DEFAULT 0,
  request_count INTEGER DEFAULT 0,
  stumped_streak INTEGER DEFAULT 0,
  state_json TEXT,
  stop_reason TEXT,
  has_contradiction INTEGER DEFAULT 0,
  sanitized_project_text TEXT,
  sanitized_qa_json TEXT,
  report_json TEXT,
  total_tokens INTEGER DEFAULT 0,
  estimated_cost_cny REAL DEFAULT 0,
  feedback_rating TEXT,
  feedback_comment TEXT,
  bad_case_tag TEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  client_ip TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  project_json TEXT,
  last_question TEXT,
  last_client_message_id TEXT,
  last_request_status TEXT,
  last_reply TEXT,
  last_response_json TEXT,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_events_visitor_created
ON events(visitor_id, created_at);
CREATE INDEX IF NOT EXISTS idx_events_name_created
ON events(event_name, created_at);
CREATE INDEX IF NOT EXISTS idx_sessions_ip_created
ON sessions(client_ip, created_at);
CREATE INDEX IF NOT EXISTS idx_sessions_visitor_created
ON sessions(visitor_id, created_at);
"""


async def open_connection() -> aiosqlite.Connection:
    """打开独立连接，并启用等待锁与外键约束。"""
    connection = await aiosqlite.connect(settings.database_file, isolation_level=None)
    connection.row_factory = aiosqlite.Row
    await connection.execute("PRAGMA busy_timeout = 5000")
    await connection.execute("PRAGMA foreign_keys = ON")
    return connection


async def get_db() -> AsyncIterator[aiosqlite.Connection]:
    """FastAPI 每请求依赖，流式响应结束后也会关闭连接。"""
    connection = await open_connection()
    try:
        yield connection
    finally:
        await connection.close()


async def init_db() -> None:
    """启动时启用 WAL，并按 PRD 创建双表及必要索引。"""
    settings.database_file.parent.mkdir(parents=True, exist_ok=True)
    connection = await open_connection()
    try:
        await connection.execute("PRAGMA journal_mode = WAL")
        await connection.executescript(DDL)
        await connection.commit()
    finally:
        await connection.close()


async def insert_event(
    db: aiosqlite.Connection,
    visitor_id: str,
    event_name: str,
    session_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    """写入漏斗或安全审计事件，不保存简历原文。"""
    payload_json = (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if payload is not None
        else None
    )
    await db.execute(
        """
        INSERT INTO events(visitor_id, session_id, event_name, payload_json)
        VALUES (?, ?, ?, ?)
        """,
        (visitor_id, session_id, event_name, payload_json),
    )
    await db.commit()


async def create_session_with_rate_limit(
    db: aiosqlite.Connection,
    *,
    visitor_id: str,
    client_ip: str,
    role: str,
    difficulty: str,
    state_json: str,
    project_text: str,
    project_json: str,
) -> tuple[str | None, int]:
    """在写事务内完成小时频控计数与建场，防止并发绕过。"""
    await db.execute("BEGIN IMMEDIATE")
    try:
        cursor = await db.execute(
            """
            SELECT COUNT(*) AS count FROM sessions
            WHERE client_ip = ? AND created_at >= datetime('now', '-1 hour')
            """,
            (client_ip,),
        )
        row = await cursor.fetchone()
        recent_count = int(row["count"])
        if recent_count >= settings.RATE_LIMIT_PER_HOUR:
            await db.rollback()
            return None, recent_count

        session_id = uuid4().hex
        await db.execute(
            """
            INSERT INTO sessions(
              session_id, visitor_id, role, difficulty, state_json,
              sanitized_project_text, project_json, sanitized_qa_json,
              client_ip, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?, 'active')
            """,
            (
                session_id,
                visitor_id,
                role,
                difficulty,
                state_json,
                project_text,
                project_json,
                client_ip,
            ),
        )
        await db.execute(
            """
            INSERT INTO events(visitor_id, session_id, event_name, payload_json)
            VALUES (?, ?, 'start_session', ?)
            """,
            (
                visitor_id,
                session_id,
                json.dumps({"role": role, "difficulty": difficulty}, ensure_ascii=False),
            ),
        )
        await db.commit()
        return session_id, recent_count + 1
    except Exception:
        await db.rollback()
        raise


async def get_session(
    db: aiosqlite.Connection, session_id: str
) -> aiosqlite.Row | None:
    """读取单场次快照。"""
    cursor = await db.execute(
        "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
    )
    return await cursor.fetchone()


async def update_session(
    db: aiosqlite.Connection, session_id: str, **fields: Any
) -> None:
    """仅按白名单字段更新会话，并刷新更新时间。"""
    allowed = {
        "actual_rounds",
        "request_count",
        "stumped_streak",
        "state_json",
        "stop_reason",
        "has_contradiction",
        "sanitized_qa_json",
        "report_json",
        "total_tokens",
        "estimated_cost_cny",
        "feedback_rating",
        "feedback_comment",
        "bad_case_tag",
        "status",
        "last_question",
        "last_client_message_id",
        "last_request_status",
        "last_reply",
        "last_response_json",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"不允许更新会话字段：{', '.join(sorted(unknown))}")
    if not fields:
        return
    assignments = ", ".join(f"{name} = ?" for name in fields)
    values = list(fields.values())
    values.append(session_id)
    await db.execute(
        f"""
        UPDATE sessions SET {assignments}, updated_at = CURRENT_TIMESTAMP
        WHERE session_id = ?
        """,
        values,
    )
    await db.commit()


async def add_session_usage(
    db: aiosqlite.Connection,
    session_id: str,
    *,
    tokens: int,
    cost_cny: float,
) -> None:
    """以单条原子更新累加 Token 与成本，避免并发覆盖。"""
    await db.execute(
        """
        UPDATE sessions
        SET total_tokens = total_tokens + ?,
            estimated_cost_cny = estimated_cost_cny + ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE session_id = ?
        """,
        (tokens, cost_cny, session_id),
    )
    await db.commit()
