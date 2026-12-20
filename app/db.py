import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

from app.error_handler import StageError


def _is_postgres(database_url: str) -> bool:
    low = (database_url or "").strip().lower()
    return low.startswith("postgres://") or low.startswith("postgresql://")


def _sqlite_path(database_url: str) -> str:
    raw = (database_url or "").strip()
    if not raw:
        return "data/pipeline.db"
    if raw.startswith("sqlite:///"):
        path = raw[len("sqlite:///") :]
    elif raw.startswith("sqlite://"):
        path = raw[len("sqlite://") :]
    else:
        path = raw

    path = path.strip()
    if not path or path in {".", "./"}:
        return "data/pipeline.db"
    return path


class StateDB:
    """Free-tier state tracker with duplicate-upload lock and post-upload row deletion."""

    def __init__(self, database_url: str):
        self.database_url = database_url
        self.is_pg = _is_postgres(database_url)
        if not self.is_pg:
            db_file = Path(_sqlite_path(database_url))
            if db_file.exists() and db_file.is_dir():
                db_file = db_file / "pipeline.db"
            try:
                db_file.parent.mkdir(parents=True, exist_ok=True)
            except PermissionError:
                db_file = Path("/tmp/pipeline.db")
                db_file.parent.mkdir(parents=True, exist_ok=True)
            self.sqlite_file = str(db_file)

    def _connect_sqlite(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(self.sqlite_file)
        except sqlite3.OperationalError:
            fallback = Path("/tmp/pipeline.db")
            fallback.parent.mkdir(parents=True, exist_ok=True)
            self.sqlite_file = str(fallback)
            conn = sqlite3.connect(self.sqlite_file)
        conn.row_factory = sqlite3.Row
        return conn

    def _connect_pg(self) -> Any:
        try:
            import psycopg
        except Exception as exc:
            raise StageError("db_init", "psycopg is required for PostgreSQL DATABASE_URL", cause=exc) from exc
        return psycopg.connect(self.database_url)

    def init_schema_sync(self) -> None:
        ddl_sqlite = """
        CREATE TABLE IF NOT EXISTS video_jobs (
            job_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            topic TEXT NOT NULL,
            format TEXT NOT NULL,
            mood TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            yt_done INTEGER NOT NULL DEFAULT 0,
            ig_done INTEGER NOT NULL DEFAULT 0,
            meta_json TEXT NOT NULL DEFAULT '{}'
        );
        """
        ddl_pg = """
        CREATE TABLE IF NOT EXISTS video_jobs (
            job_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            topic TEXT NOT NULL,
            format TEXT NOT NULL,
            mood TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            yt_done INTEGER NOT NULL DEFAULT 0,
            ig_done INTEGER NOT NULL DEFAULT 0,
            meta_json TEXT NOT NULL DEFAULT '{}'
        );
        """
        try:
            if self.is_pg:
                with self._connect_pg() as conn:
                    with conn.cursor() as cur:
                        cur.execute(ddl_pg)
                    conn.commit()
            else:
                with self._connect_sqlite() as conn:
                    conn.execute(ddl_sqlite)
                    conn.commit()
        except Exception as exc:
            raise StageError("db_init", f"Failed to initialize DB schema: {exc}", cause=exc) from exc

    def create_job_sync(self, job_id: str, channel_id: str, topic: str, fmt: str, mood: str, meta: dict[str, Any] | None = None) -> bool:
        """Returns False if job_id already exists (prevents duplicate run)."""
        meta_str = json.dumps(meta or {}, ensure_ascii=False)
        try:
            if self.is_pg:
                with self._connect_pg() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO video_jobs (job_id, channel_id, topic, format, mood, status, yt_done, ig_done, meta_json)
                            VALUES (%s, %s, %s, %s, %s, 'running', 0, 0, %s)
                            ON CONFLICT (job_id) DO NOTHING
                            RETURNING job_id
                            """,
                            (job_id, channel_id, topic, fmt, mood, meta_str),
                        )
                        inserted = cur.fetchone() is not None
                    conn.commit()
                    return inserted
            else:
                with self._connect_sqlite() as conn:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO video_jobs
                        (job_id, channel_id, topic, format, mood, status, yt_done, ig_done, meta_json)
                        VALUES (?, ?, ?, ?, ?, 'running', 0, 0, ?)
                        """,
                        (job_id, channel_id, topic, fmt, mood, meta_str),
                    )
                    conn.commit()
                    return cur.rowcount > 0
        except Exception as exc:
            raise StageError("db_create_job", f"Failed to create job '{job_id}': {exc}", cause=exc) from exc

    def mark_platform_done_sync(self, job_id: str, platform: str) -> None:
        col = "yt_done" if platform == "yt" else "ig_done"
        try:
            if self.is_pg:
                with self._connect_pg() as conn:
                    with conn.cursor() as cur:
                        cur.execute(f"UPDATE video_jobs SET {col} = 1 WHERE job_id = %s", (job_id,))
                    conn.commit()
            else:
                with self._connect_sqlite() as conn:
                    conn.execute(f"UPDATE video_jobs SET {col} = 1 WHERE job_id = ?", (job_id,))
                    conn.commit()
        except Exception as exc:
            raise StageError("db_update", f"Failed marking {platform} done for '{job_id}': {exc}", cause=exc) from exc

    def delete_job_if_published_sync(self, job_id: str) -> bool:
        """Deletes DB record ONLY after both YouTube and Instagram private uploads succeed."""
        try:
            if self.is_pg:
                with self._connect_pg() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "DELETE FROM video_jobs WHERE job_id = %s AND yt_done = 1 AND ig_done = 1 RETURNING job_id",
                            (job_id,),
                        )
                        deleted = cur.fetchone() is not None
                    conn.commit()
                    return deleted
            else:
                with self._connect_sqlite() as conn:
                    cur = conn.execute(
                        "DELETE FROM video_jobs WHERE job_id = ? AND yt_done = 1 AND ig_done = 1",
                        (job_id,),
                    )
                    conn.commit()
                    return cur.rowcount > 0
        except Exception as exc:
            raise StageError("db_cleanup", f"Failed deleting completed job '{job_id}': {exc}", cause=exc) from exc

    async def init_schema(self) -> None:
        await asyncio.to_thread(self.init_schema_sync)

    async def create_job(self, job_id: str, channel_id: str, topic: str, fmt: str, mood: str, meta: dict[str, Any] | None = None) -> bool:
        return await asyncio.to_thread(self.create_job_sync, job_id, channel_id, topic, fmt, mood, meta)

    async def mark_platform_done(self, job_id: str, platform: str) -> None:
        await asyncio.to_thread(self.mark_platform_done_sync, job_id, platform)

    async def delete_job_if_published(self, job_id: str) -> bool:
        return await asyncio.to_thread(self.delete_job_if_published_sync, job_id)
