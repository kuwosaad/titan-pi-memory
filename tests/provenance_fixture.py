"""Construct source scenes for synthetic memory fixtures before test writes."""
from app.storage.memories import JsonMemoryRepository, SqliteMemoryRepository
from app.storage.scenes import JsonSceneRepository, SqliteSceneRepository


def seed_scenes(repo, records):
    if isinstance(repo, JsonMemoryRepository):
        scenes = JsonSceneRepository(repo._path.parent / "scenes.json")
    elif isinstance(repo, SqliteMemoryRepository):
        if repo._read_only:
            return
        scenes = SqliteSceneRepository(repo.db_path, initialize=False)
    else:
        return
    pending = {}
    for record in records:
        scene_id = str(record.get("scene_id") or "").strip()
        if not scene_id:
            scene_id = f"fixture:{record.get('session_id') or 'session'}:{record.get('turn') or 0}"
            record["scene_id"] = scene_id
        if scenes.get_scene(scene_id) or scene_id in pending:
            continue
        provenance = record.get("provenance") or {}
        event_ids = list(record.get("source_event_ids") or [])
        messages = [{"role": role, "content": str(provenance.get(role) or "")}
                    for role in ("user", "assistant") if provenance.get(role)]
        pending[scene_id] = {
            "scene_id": scene_id, "session_id": str(record.get("session_id") or "fixture"),
            "turn": int(record.get("turn") or 0), "kind": "message_exchange",
            "ts": str(record.get("ts") or "2026-01-01T00:00:00Z"),
            "source_event_ids": event_ids,
            "raw_events": [{"event_id": event_id} for event_id in event_ids],
            "messages": messages, "extraction_user_text": str(provenance.get("user") or ""),
            "extraction_assistant_text": str(provenance.get("assistant") or ""),
        }
    if pending:
        if isinstance(repo, SqliteMemoryRepository):
            scenes = SqliteSceneRepository(repo.db_path)
        scenes.append_scenes(list(pending.values()))


def seed_and_append(repo, records):
    seed_scenes(repo, records)
    return repo.append_memories(records)
