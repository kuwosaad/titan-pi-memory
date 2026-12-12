"""Compact text renderings of search results and scenes for agent contexts.

A card is two lines: what the memory says, then how to open its evidence.
Rendering is pure and deterministic so identical inputs always produce
byte-identical text.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

DEFAULT_CARD_ITEMS = 6
DEFAULT_CARD_CHARS = 2400
# Atomic memories are shown whole: in a 2,752-memory store the longest text
# was 619 characters (p99 240), so this bound only guards pathological rows.
DEFAULT_SNIPPET_CHARS = 700
# Source passages are 500-character conversation windows; keep their lead.
PASSAGE_SNIPPET_CHARS = 320
# Share of a card result reserved for accepted patterns when any are relevant.
CARD_PATTERN_ITEMS = 2
CARD_PATTERN_CHARS = 300
# Source passages added beyond the legacy brief's items (see _select_card_hits).
CARD_EXTRA_PASSAGES = 2
DEFAULT_SCENE_CHARS = 4000
MAX_TOOL_LINES = 12
TOOL_LINE_CHARS = 160
NEIGHBOR_SNIPPET_CHARS = 90

MemoryKey = Tuple[str, str]


def _squash(value: Any) -> str:
    return " ".join(str(value or "").split())


def _clip(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def memory_key(card: Mapping[str, Any], active_agent: str = "") -> MemoryKey:
    """Identity of one delivered record: owning agent plus a stable address."""

    source = str(card.get("source_agent") or active_agent or "")
    address = str(card.get("id") or "")
    if not address:
        events = ",".join(str(event) for event in card.get("source_event_ids") or [])
        address = f"{card.get('scene_id') or ''}#{events}"
    return (source, address)


def card_from_memory(memory: Mapping[str, Any], source_agent: str = "") -> Dict[str, Any]:
    """Keep only the fields a card can show."""

    card: Dict[str, Any] = {
        "id": memory.get("id"),
        "source_agent": memory.get("source_agent") or source_agent,
        "scene_id": memory.get("scene_id"),
        "ts": memory.get("ts"),
        "stream": memory.get("stream"),
        "type": memory.get("type"),
        "text": memory.get("text"),
    }
    for name in ("result_kind", "role", "correction_status", "event_date", "source_event_ids"):
        if memory.get(name):
            card[name] = memory[name]
    return card


def _card_lines(card: Mapping[str, Any], index: int, active_agent: str, snippet_chars: int,
                passage_chars: int = PASSAGE_SNIPPET_CHARS) -> List[str]:
    date = str(card.get("ts") or "")[:10] or "undated"
    if card.get("result_kind") == "source_passage":
        label = f"{card.get('role') or 'conversation'} passage"
        snippet_chars = passage_chars
    else:
        label = f"{card.get('stream') or 'rough'}/{card.get('type') or 'fact'}"
    if card.get("correction_status"):
        label += f" {card['correction_status']}"
    lines = [f"{index}. [{date} {label}] {_clip(_squash(card.get('text')), snippet_chars)}"]

    pointers = []
    if card.get("id"):
        pointers.append(f"id={card['id']}")
    if card.get("scene_id"):
        pointers.append(f"scene={card['scene_id']}")
    source = str(card.get("source_agent") or "")
    if source and source != active_agent:
        pointers.append(f"agent={source}")
    if card.get("event_date") and str(card["event_date"])[:10] != date:
        pointers.append(f"event={str(card['event_date'])[:10]}")
    if pointers:
        lines.append("   " + " ".join(pointers))
    return lines


def render_cards(
    cards: List[Mapping[str, Any]],
    *,
    active_agent: str = "",
    max_items: int = DEFAULT_CARD_ITEMS,
    max_chars: int = DEFAULT_CARD_CHARS,
    snippet_chars: int = DEFAULT_SNIPPET_CHARS,
    passage_chars: int = PASSAGE_SNIPPET_CHARS,
    is_seen: Optional[Callable[[MemoryKey], bool]] = None,
) -> Tuple[str, List[MemoryKey], int]:
    """Render cards within the item and character budgets.

    A record the session already holds becomes a one-line pointer. Returns the
    text, the keys of records rendered in full (for the caller to remember),
    and the number of entries shown, pointers included.
    """

    if max_items <= 0 or max_chars <= 0:
        return "", [], 0
    from app.runtime.read_session import already_returned

    lines: List[str] = []
    delivered: List[MemoryKey] = []
    total = 0
    count = 0
    for card in cards:
        if count >= max_items:
            break
        key = memory_key(card, active_agent)
        if is_seen is not None and is_seen(key):
            # A passage has no memory id; its scene is the address to reuse.
            address = str(card.get("id") or card.get("scene_id") or key[1])
            pointer = already_returned(address)
            source = key[0]
            if source and source != active_agent:
                pointer += f" agent={source}"
            block = [f"{count + 1}. {pointer}"]
            full = False
        else:
            block = _card_lines(card, count + 1, active_agent, snippet_chars, passage_chars)
            full = True
        size = sum(len(line) + 1 for line in block)
        if total + size > max_chars + 1:
            continue
        lines.extend(block)
        total += size
        count += 1
        if full:
            delivered.append(key)
    return "\n".join(lines), delivered, count


def _excerpt(text: str, limit: int) -> Tuple[str, bool]:
    """Keep the opening and the conclusion of an over-long message."""

    if limit <= 0 or len(text) <= limit:
        return text, False
    head = max(1, int(limit * 0.7))
    tail = max(0, limit - head)
    omitted = len(text) - head - tail
    middle = f" …[+{omitted} chars]… "
    return text[:head].rstrip() + middle + (text[-tail:].lstrip() if tail else ""), True


def scene_header(scene: Mapping[str, Any]) -> str:
    scene_id = str(scene.get("scene_id") or "")
    session_id = str(scene.get("session_id") or "")
    parts = [f"scene {scene_id}", str(scene.get("ts") or "")[:16], str(scene.get("kind") or "")]
    if session_id and not scene_id.startswith(session_id):
        parts.append(f"session {session_id}")
    parts.append(f"evidence {scene.get('evidence_status') or 'partial'}")
    return " | ".join(part for part in parts if part)


def _scene_turns(scene: Mapping[str, Any]) -> Iterator[Tuple[str, str]]:
    has_message = False
    for message in scene.get("messages") or []:
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        label = str(message.get("role") or "message")
        if message.get("event_id"):
            label += f" ({message['event_id']})"
        has_message = True
        yield label, content
    if not has_message:
        for label, name in (("user", "extraction_user_text"), ("assistant", "extraction_assistant_text")):
            content = str(scene.get(name) or "").strip()
            if content:
                yield label, content


def _tool_lines(scene: Mapping[str, Any]) -> List[str]:
    calls = list(scene.get("tool_calls") or [])
    lines = []
    for call in calls[:MAX_TOOL_LINES]:
        line = f"tool {call.get('name') or 'unknown'} {call.get('status') or 'unknown'}"
        summary = _squash(call.get("summary"))
        if summary:
            line += f": {summary}"
        paths = [str(path) for path in call.get("file_paths") or []]
        if paths:
            line += f" [{', '.join(paths[:3])}]"
        lines.append(_clip(line, TOOL_LINE_CHARS))
    if len(calls) > MAX_TOOL_LINES:
        lines.append(f"+{len(calls) - MAX_TOOL_LINES} more tool calls")
    return lines


def render_scene(scene: Mapping[str, Any], max_chars: int = DEFAULT_SCENE_CHARS) -> Tuple[str, bool]:
    """Render a scene as a readable transcript. ``max_chars=0`` is unbounded.

    Returns the text and whether any message was shortened.
    """

    header = scene_header(scene)
    turns = list(_scene_turns(scene))
    tools = _tool_lines(scene)
    truncated = False
    body: List[str] = []
    total_content = sum(len(content) for _label, content in turns)
    if max_chars > 0 and turns:
        fixed = len(header) + sum(len(line) + 1 for line in tools) + sum(len(label) + 3 for label, _ in turns)
        available = max(200, max_chars - fixed)
        if total_content > available:
            # Short messages keep their full text; the long ones share the rest.
            cap = available // len(turns)
            short = sum(len(content) for _label, content in turns if len(content) <= cap)
            long_count = sum(1 for _label, content in turns if len(content) > cap)
            cap = max(cap, (available - short) // max(1, long_count))
            shortened = []
            for label, content in turns:
                text, cut = _excerpt(content, cap)
                truncated = truncated or cut
                shortened.append((label, text))
            turns = shortened
    for label, content in turns:
        body.append(f"{label}: {content}")
    if not turns:
        raw_count = len(scene.get("raw_events") or [])
        body.append(f"no message text; {raw_count} raw events (detail=\"full\")")
    lines = [header, *body, *tools]
    if truncated:
        shown = sum(len(content) for _label, content in turns)
        lines.append(f"[truncated: {shown} of {total_content} chars; raise max_chars or use detail=\"full\"]")
    return "\n".join(lines), truncated


def neighbor_header(scene: Mapping[str, Any], offset: int) -> str:
    """One line describing an adjacent scene, enough to decide whether to open it."""

    preview = ""
    for _label, content in _scene_turns(scene):
        preview = _clip(_squash(content), NEIGHBOR_SNIPPET_CHARS)
        break
    line = f"{offset:+d} {scene.get('scene_id')} | {str(scene.get('ts') or '')[:16]}"
    return f"{line} | {preview}" if preview else line
