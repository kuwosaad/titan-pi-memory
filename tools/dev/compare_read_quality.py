"""Compare what legacy compact search and card search deliver on one store.

For a deterministic query set (a fixed list plus known-item queries built from
a seeded sample of stored memories) it reports, per query and in aggregate:
the ordered delivered items of each format, their overlap, whether the known
item or its scene was delivered, patterns shown, the share of clipped card
snippets, and characters per result. Prints JSON.

Point it at a copy of a store: searches may write retrieval bookkeeping.

    python3 tools/dev/compare_read_quality.py \\
        --store-home /path/to/copy/agents/opencode --agent opencode
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional

FIXED_QUERIES = (
    "Titan MCP server tool profile decision",
    "graph UI brightness experiment",
    "setup wizard model configuration",
    "embedding provider configuration",
    "what failed during installation",
    "decision about SQLite storage",
)
_STOPWORDS = frozenset(
    "about after also because been before being between both could does doing during each from have "
    "into just more most must only other over same should some such than that their them then there "
    "these they this those through under until very were what when where which while will with would "
    "your user assistant".split()
)
_CARD_POINTER = re.compile(r"^\s+(?:id=(\S+)\s*)?(?:scene=(\S+))?")


def _content_words(text: str, limit: int = 6) -> str:
    words = []
    for word in re.findall(r"[a-z0-9][a-z0-9_.-]{3,}", text.lower()):
        if word not in _STOPWORDS and word not in words:
            words.append(word)
        if len(words) == limit:
            break
    return " ".join(words)


def _known_items(db_path: Path, count: int, seed: int) -> list[dict]:
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        rows = conn.execute("SELECT id, text, scene_id FROM memories ORDER BY id").fetchall()
    sample = random.Random(seed).sample(rows, min(count, len(rows)))
    items = []
    for memory_id, text, scene_id in sample:
        query = _content_words(str(text or ""))
        if query:
            items.append({"query": query, "id": memory_id, "scene_id": scene_id})
    return items


def _is_subsequence(needle: list, haystack: list) -> bool:
    remaining = iter(haystack)
    return all(item in remaining for item in needle)


def _legacy_items(payload: dict) -> list[dict]:
    return [
        {"key": memory.get("id") or f"passage@{memory.get('scene_id')}", "scene_id": memory.get("scene_id")}
        for memory in payload.get("memories") or []
    ]


def _card_items(payload: dict) -> tuple[list[dict], int]:
    """Delivered items and how many card snippets were clipped."""

    items, clipped = [], 0
    lines = str(payload.get("brief") or "").splitlines()
    for index, line in enumerate(lines):
        if re.match(r"^\d+\. \[", line) and index + 1 < len(lines):
            clipped += line.endswith("…")
            match = _CARD_POINTER.match(lines[index + 1])
            memory_id, scene_id = (match.group(1), match.group(2)) if match else (None, None)
            items.append({"key": memory_id or f"passage@{scene_id}", "scene_id": scene_id})
    return items, clipped


async def _compare(query: str, known: Optional[dict]) -> dict:
    from entrypoints import mcp_server

    legacy = await mcp_server.query_memories(query=query, detail="compact")
    cards = await mcp_server.query_memories(query=query, detail="cards", force_full=True)
    legacy_items = _legacy_items(legacy)
    card_items, clipped = _card_items(cards)
    legacy_keys = [item["key"] for item in legacy_items]
    card_keys = [item["key"] for item in card_items]
    union = set(legacy_keys) | set(card_keys)
    result = {
        "query": query,
        "legacy_ids": legacy_keys,
        "card_ids": card_keys,
        "same_order": legacy_keys == card_keys,
        "legacy_is_card_prefix": card_keys[:len(legacy_keys)] == legacy_keys,
        "overlap": round(len(set(legacy_keys) & set(card_keys)) / len(union), 3) if union else 1.0,
        "legacy_missing_from_cards": [key for key in legacy_keys if key not in card_keys],
        "legacy_is_card_subsequence": _is_subsequence(legacy_keys, card_keys),
        "legacy_in_cards": round(len(set(legacy_keys) & set(card_keys)) / len(legacy_keys), 3) if legacy_keys else 1.0,
        "card_order_keeps_legacy_order": [key for key in card_keys if key in legacy_keys]
        == [key for key in legacy_keys if key in card_keys],
        "legacy_patterns": len(legacy.get("pattern_refs") or []),
        "card_patterns": len(cards.get("pattern_refs") or []),
        "card_clipped": clipped,
        "legacy_chars": len(json.dumps(legacy, ensure_ascii=False)),
        "card_chars": len(json.dumps(cards, ensure_ascii=False)),
    }
    if known:
        for name, items in (("legacy", legacy_items), ("cards", card_items)):
            result[f"{name}_known_item"] = any(item["key"] == known["id"] for item in items)
            result[f"{name}_known_scene"] = any(item["scene_id"] == known["scene_id"] for item in items)
    return result


def _summary(rows: list[dict]) -> dict:
    def mean(key: str, subset: list[dict]) -> Optional[float]:
        values = [float(row[key]) for row in subset if key in row]
        return round(sum(values) / len(values), 4) if values else None

    known = [row for row in rows if "legacy_known_item" in row]
    cards_total = sum(len(row["card_ids"]) for row in rows)
    return {
        "queries": len(rows),
        "same_order_rate": mean("same_order", rows),
        "legacy_prefix_of_cards_rate": mean("legacy_is_card_prefix", rows),
        "mean_overlap": mean("overlap", rows),
        "legacy_items_missing_from_cards": sum(len(row["legacy_missing_from_cards"]) for row in rows),
        "legacy_subsequence_rate": mean("legacy_is_card_subsequence", rows),
        "mean_legacy_items_in_cards": mean("legacy_in_cards", rows),
        "relative_order_kept_rate": mean("card_order_keeps_legacy_order", rows),
        "mean_legacy_items": round(sum(len(row["legacy_ids"]) for row in rows) / len(rows), 2) if rows else None,
        "mean_card_items": round(cards_total / len(rows), 2) if rows else None,
        "known_item_recall": {"legacy": mean("legacy_known_item", known), "cards": mean("cards_known_item", known)},
        "known_scene_recall": {"legacy": mean("legacy_known_scene", known), "cards": mean("cards_known_scene", known)},
        "patterns_shown": {"legacy": sum(row["legacy_patterns"] for row in rows),
                           "cards": sum(row["card_patterns"] for row in rows)},
        "clipped_card_share": round(sum(row["card_clipped"] for row in rows) / cards_total, 4) if cards_total else 0.0,
        "mean_chars": {"legacy": mean("legacy_chars", rows), "cards": mean("card_chars", rows)},
    }


async def _run(queries: list[str], known_count: int, seed: int) -> dict:
    from entrypoints import mcp_server

    known = _known_items(mcp_server._RUNTIME_CONTEXT.memory_db_path, known_count, seed)
    rows = [await _compare(query, None) for query in queries]
    known_rows = [await _compare(item["query"], item) for item in known]
    return {
        "fixed": {"summary": _summary(rows), "rows": rows},
        "known_items": {"seed": seed, "summary": _summary(known_rows), "rows": known_rows},
        "all": _summary(rows + known_rows),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--store-home", required=True, help="agent home, e.g. <titan>/agents/<agent> (use a copy)")
    parser.add_argument("--agent", required=True, help="agent name owning the store")
    parser.add_argument("--query", action="append", dest="queries", help="fixed query (repeatable)")
    parser.add_argument("--known-items", type=int, default=20, help="known-item queries to sample")
    parser.add_argument("--seed", type=int, default=7, help="sampling seed")
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]), help="Titan checkout")
    args = parser.parse_args()

    store_home = Path(args.store_home).expanduser().resolve()
    os.environ.update({"TITAN_HOME": str(store_home), "TITAN_AGENT_NAME": args.agent})
    if store_home.parent.name == "agents":
        os.environ["TITAN_SHARED_HOME"] = str(store_home.parent.parent)
    repo = Path(args.repo).expanduser().resolve()
    sys.path.insert(0, str(repo))
    os.chdir(repo)
    report = asyncio.run(_run(list(args.queries or FIXED_QUERIES), args.known_items, args.seed))
    print(json.dumps({"store_home": str(store_home), "agent": args.agent, **report}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
