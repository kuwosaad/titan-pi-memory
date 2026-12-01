from __future__ import annotations

import re
import sqlite3


def ensure_memory_store_metadata(conn: sqlite3.Connection) -> None:
    """Create human-readable metadata for portable Titan memory DBs."""

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    rows = {
        "schema_name": "titan_memory_store",
        "schema_version": "3",
        "storage_model": "scene_first",
        "portable_unit": "memory_store.db",
        "description": "Ordered lossless scenes are the source of truth; memories are extracted from scenes.",
    }
    for key, value in rows.items():
        conn.execute(
            """
            INSERT INTO metadata (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
            """,
            (key, value),
        )


def ensure_memory_readable_views(conn: sqlite3.Connection) -> None:
    conn.execute("DROP VIEW IF EXISTS readable_memories")
    conn.execute(
        """
        CREATE VIEW readable_memories AS
        SELECT
            id AS memory_id,
            session_id AS conversation_id,
            turn,
            scene_id,
            stream,
            COALESCE(memory_kind, type, '') AS memory_kind,
            text AS memory_text,
            source_type,
            source_reliability,
            verification_status,
            ts AS created_at
        FROM memories
        """
    )


_PATTERN_DDL = """
        CREATE TABLE IF NOT EXISTS patterns (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            kind TEXT NOT NULL,
            scope TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'candidate',
            summary TEXT NOT NULL,
            recommended_behavior TEXT NOT NULL,
            applies_when TEXT NOT NULL DEFAULT '',
            does_not_apply_when TEXT NOT NULL DEFAULT '',
            trigger_terms_json TEXT NOT NULL DEFAULT '[]',
            confidence REAL NOT NULL DEFAULT 0.0,
            actionability REAL NOT NULL DEFAULT 0.0,
            retrieval_value REAL NOT NULL DEFAULT 0.0,
            canonical_key TEXT,
            mined_run_id TEXT,
            last_refreshed_at TEXT,
            last_applied_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'agent'
        );

        CREATE INDEX IF NOT EXISTS idx_patterns_status_updated ON patterns(status, updated_at DESC);
        CREATE INDEX IF NOT EXISTS idx_patterns_scope_status ON patterns(scope, status);
        CREATE INDEX IF NOT EXISTS idx_patterns_canonical_key ON patterns(canonical_key);

        CREATE TABLE IF NOT EXISTS pattern_evidence (
            pattern_id TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            scene_id TEXT,
            role TEXT NOT NULL DEFAULT 'support',
            score REAL NOT NULL DEFAULT 0.0,
            PRIMARY KEY (pattern_id, memory_id, role),
            FOREIGN KEY (pattern_id) REFERENCES patterns(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_pattern_evidence_memory ON pattern_evidence(memory_id);
        CREATE INDEX IF NOT EXISTS idx_pattern_evidence_pattern_role ON pattern_evidence(pattern_id, role);

        CREATE TABLE IF NOT EXISTS pattern_applications (
            id TEXT PRIMARY KEY,
            pattern_id TEXT NOT NULL,
            query TEXT NOT NULL,
            task_id TEXT,
            retrieved_at TEXT NOT NULL,
            shown_at TEXT,
            used_at TEXT,
            outcome_observed_at TEXT,
            was_used INTEGER,
            outcome TEXT,
            feedback TEXT,
            FOREIGN KEY (pattern_id) REFERENCES patterns(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_pattern_applications_pattern_time ON pattern_applications(pattern_id, retrieved_at DESC);

        CREATE TABLE IF NOT EXISTS pattern_mining_runs (
            id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            processor_version TEXT NOT NULL,
            processor_config_hash TEXT NOT NULL,
            mode TEXT NOT NULL,
            memory_count INTEGER NOT NULL DEFAULT 0,
            candidate_count INTEGER NOT NULL DEFAULT 0,
            accepted_count INTEGER NOT NULL DEFAULT 0,
            error TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_pattern_mining_runs_processor ON pattern_mining_runs(processor_version, processor_config_hash, started_at DESC);

        CREATE TABLE IF NOT EXISTS pattern_memory_processing (
            memory_id TEXT NOT NULL,
            processor_version TEXT NOT NULL,
            processor_config_hash TEXT NOT NULL,
            processed_at TEXT NOT NULL,
            run_id TEXT NOT NULL,
            status TEXT NOT NULL,
            pattern_ids_json TEXT NOT NULL DEFAULT '[]',
            error TEXT,
            PRIMARY KEY (memory_id, processor_version, processor_config_hash),
            FOREIGN KEY (run_id) REFERENCES pattern_mining_runs(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_pattern_memory_processing_run ON pattern_memory_processing(run_id);
        CREATE INDEX IF NOT EXISTS idx_pattern_memory_processing_processor ON pattern_memory_processing(processor_version, processor_config_hash, processed_at DESC);
        """


def ensure_pattern_tables(conn: sqlite3.Connection) -> None:
    """Create durable pattern, evidence, application, and mining ledger tables."""

    script = _PATTERN_DDL
    from .lean_layout import lean_store_enabled

    if lean_store_enabled():
        # Lean layout: an index on an empty pattern table costs a page per
        # store and serves no query; create it once the table has rows.
        statements = [part.strip() for part in script.split(";") if part.strip()]
        tables = [stmt for stmt in statements if not stmt.startswith("CREATE INDEX")]
        conn.executescript(";\n".join(tables) + ";")
        for stmt in statements:
            if stmt.startswith("CREATE INDEX"):
                table = re.search(r"\bON\s+(\w+)\s*\(", stmt).group(1)
                if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None:
                    conn.execute(stmt)
                else:
                    name = re.search(r"EXISTS\s+(\w+)", stmt).group(1)
                    conn.execute(f"DROP INDEX IF EXISTS {name}")
    else:
        conn.executescript(script)
    application_columns = {
        row["name"] if isinstance(row, sqlite3.Row) else row[1]
        for row in conn.execute("PRAGMA table_info(pattern_applications)").fetchall()
    }
    for column in ("shown_at", "used_at", "outcome_observed_at"):
        if column not in application_columns:
            conn.execute(f"ALTER TABLE pattern_applications ADD COLUMN {column} TEXT")


def ensure_scene_readable_views(conn: sqlite3.Connection) -> None:
    columns = {
        row["name"] if isinstance(row, sqlite3.Row) else row[1]
        for row in conn.execute("PRAGMA table_info(scenes)").fetchall()
    }
    if "lean_flags" in columns:
        # Lean layout: derive the texts exactly as the read path does.
        from .lean_layout import ASSISTANT_TEXT_SQL, USER_TEXT_SQL

        user_sql, assistant_sql = USER_TEXT_SQL, ASSISTANT_TEXT_SQL
    else:
        user_sql, assistant_sql = "extraction_user_text", "extraction_assistant_text"
    conn.execute("DROP VIEW IF EXISTS readable_scenes")
    conn.execute(
        f"""
        CREATE VIEW readable_scenes AS
        SELECT
            scene_id,
            session_id AS conversation_id,
            scene_seq,
            start_event_seq,
            end_event_seq,
            kind,
            ts AS created_at,
            anchor_event_id,
            evidence_version,
            evidence_status,
            missing_source_event_ids_json,
            substr({user_sql}, 1, 500) AS user_text,
            substr({assistant_sql}, 1, 500) AS assistant_text,
            tool_calls_json,
            length(tool_calls_json) AS tool_call_bytes,
            length(raw_events_json) AS raw_event_bytes,
            raw_events_json
        FROM scenes
        """
    )
    conn.execute("DROP VIEW IF EXISTS conversation_timeline")
    conn.execute(
        f"""
        CREATE VIEW conversation_timeline AS
        SELECT
            session_id AS conversation_id,
            scene_seq,
            scene_id,
            kind,
            ts AS created_at,
            evidence_version,
            evidence_status,
            CASE
                WHEN {user_sql} != '' AND {assistant_sql} != '' THEN 'message_exchange'
                WHEN {user_sql} != '' THEN 'user_text'
                WHEN {assistant_sql} != '' THEN 'assistant_text'
                ELSE 'raw_event'
            END AS content_kind,
            length(tool_calls_json) AS tool_call_bytes,
            substr(trim({user_sql} || ' ' || {assistant_sql}), 1, 700) AS text_preview
        FROM scenes
        ORDER BY session_id, scene_seq IS NULL, scene_seq ASC, ts ASC
        """
    )
