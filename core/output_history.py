# coding: utf-8
"""本机 SQLite 持久化的最近语音输出记录（仅本地读写，不外发）。"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from core import runtime_settings


_DEFAULT_DB_PATH = runtime_settings.ROOT_DIR / "logs" / "output-history.sqlite3"
DB_PATH = _DEFAULT_DB_PATH
MAX_ENTRIES = 500
BUSY_TIMEOUT_SECONDS = 0.2

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS output_history (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    created_at REAL NOT NULL
)
"""


def _path() -> Path:
    path = Path(DB_PATH)
    if path == _DEFAULT_DB_PATH:
        path = Path(runtime_settings.ROOT_DIR) / "logs" / "output-history.sqlite3"
    return path


def history_epoch():
    """仅读取清空代次。锁冲突时本次仅用静态词表。"""
    path = _path()
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)
        try:
            return (str(path), conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT_SECONDS)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_SECONDS * 1000)}")
        conn.execute(_CREATE_SQL)
        yield conn
    finally:
        try:
            conn.close()
        except Exception:
            pass


def record_output(task_id: str, text: str) -> bool:
    """保存/更新一条最终非空输出；任何故障都静默忽略，不阻塞识别。"""
    try:
        if task_id is None:
            return False
        row_id = str(task_id)
        if not row_id or not isinstance(text, str) or not text.strip():
            return False

        now = float(time.time())
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO output_history (id, text, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET text = excluded.text
                """,
                (row_id, text, now),
            )
            conn.execute(
                """
                DELETE FROM output_history
                WHERE id NOT IN (
                    SELECT id FROM output_history
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                )
                """,
                (MAX_ENTRIES,),
            )
            conn.commit()
        return True
    except Exception:
        return False


def list_outputs(limit: int = 500) -> list[dict[str, Any]]:
    """返回最新优先的输出记录；读取失败时返回空列表。"""
    try:
        limit_value = int(limit)
        if limit_value <= 0:
            return []

        with _connect() as conn:
            rows = conn.execute(
                """
                SELECT id, text, created_at
                FROM output_history
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (limit_value,),
            ).fetchall()

        return [
            {
                "id": str(row[0]),
                "text": str(row[1]),
                "created_at": float(row[2]),
            }
            for row in rows
        ]
    except Exception:
        return []


def clear_outputs() -> None:
    """清空全部输出记录；任何故障都静默忽略。"""
    try:
        with _connect() as conn:
            conn.execute("DELETE FROM output_history")
            # 专用库的清空代次与删除在同一事务提交。
            epoch = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.execute(f"PRAGMA user_version = {(epoch + 1) & 0x7fffffff}")
            conn.commit()
    except Exception:
        pass
