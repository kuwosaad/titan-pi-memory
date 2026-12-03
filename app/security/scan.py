"""Count credential-shaped values in existing Titan stores, read-only."""
from collections import Counter
import json
from pathlib import Path
import sqlite3
from typing import Any

from app.security.detector import sanitize

# IDs and metadata are not scanned as free text: random event IDs and hashes
# otherwise look like keys. Embedded JSON is decoded before inspection.
_COLUMNS = {
    'memories': ('text', 'provenance_user', 'provenance_assistant', 'subject',
                 'scope', 'attribute', 'correction_evidence'),
    'scenes': ('raw_events_json', 'messages_json', 'tool_calls_json',
               'extraction_user_text', 'extraction_assistant_text'),
    'patterns': ('title', 'summary', 'recommended_behavior', 'applies_when',
                 'does_not_apply_when', 'trigger_terms_json'),
    'pattern_applications': ('query', 'outcome', 'feedback'),
    'pattern_mining_runs': ('error',),
    'pattern_memory_processing': ('error',),
}


def _count(value: Any) -> Counter[str]:
    if isinstance(value, str) and value[:1] in '[{':
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            pass
    return sanitize(value)[1]


def scan_database(path: Path) -> dict[str, Counter[str]]:
    # An absent SQLite SHM file could otherwise be created by a read-only
    # connection to a WAL database. Fail instead of changing the store.
    if Path(str(path) + '-wal').exists() and not Path(str(path) + '-shm').exists():
        raise OSError('active WAL cannot be scanned without its shared-memory file')
    counts: dict[str, Counter[str]] = {}
    connection = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        for table, candidates in _COLUMNS.items():
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            available = {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}
            columns = [column for column in candidates if column in available]
            result: Counter[str] = Counter()
            if columns:
                names = ', '.join(f'"{column}"' for column in columns)
                for row in connection.execute(f'SELECT {names} FROM "{table}"'):
                    for value in row:
                        result.update(_count(value))
            counts[table] = result
    finally:
        connection.close()
    return counts


def scan_text_file(path: Path) -> Counter[str]:
    counts: Counter[str] = Counter()
    if path.suffix == '.jsonl':
        with path.open(encoding='utf-8') as handle:
            for line in handle:
                counts.update(_count(line.strip()))
    else:
        with path.open(encoding='utf-8') as handle:
            counts.update(_count(handle.read()))
    return counts
