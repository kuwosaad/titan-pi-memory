# Scene evidence contract

Titan treats a memory as an address and a scene as its evidence.

## Evidence

Version-1 scenes store the sanitized, normalized event payload Titan admitted
after adapter bounds and secret redaction. Events are ordered by ledger
sequence, deduplicated by `(session_id, event_id)`, and retained in the scene
so the scene remains readable after the temporary event ledger is pruned.

`complete` means every covered event is present and message/tool provenance
points to source event IDs in the scene. `partial` means Titan cannot prove
that claim. Known missing IDs are listed in `missing_source_event_ids`; the
list may be empty when a legacy scene has no provable lineage. Legacy scenes
remain version 0 and partial.

## Retrieval

Memory search returns `scene_refs` only: the scene ID, evidence status,
evidence version, and missing IDs. The full scene is fetched explicitly with
`get_scene_context` (or the scene HTTP/MCP equivalent).

## Checkpoints

`checkpoints.json` records events that have been classified and whose pending
evidence reference is durable. `scene_checkpoints.json` records the highest
contiguous event sequence whose evidence is durably stored or explicitly
marked missing. Only the latter checkpoint permits ledger pruning.

`event_index.json` is an append-only seen-event registry. Pruning removes
temporary event payloads but never removes index entries, so a previously
admitted event remains a duplicate forever.

## Checking stored memories

Run `titan verify` to inspect the default agent, `titan verify --agent codex`
for one agent, or `titan verify --all` for the shared store and all agent
stores. Add `--json` for machine-readable output. The command reads the stores
without changing them and exits nonzero if a store cannot be read, a new memory
has no scene, its source events are absent from that scene, or its quoted
evidence does not match recorded scene content.

On the first normal writable opening after this feature is installed, Titan
marks existing orphan memories `legacy_unprovable`. Verification reports those
rows separately; they do not make the command fail. Recall excludes every
orphan, including legacy rows. A read-only check before the first writable
opening reports pre-existing orphans as legacy, but does not mark them itself.

A running SQLite WAL store is checked using its existing WAL and shared-memory
files. If the WAL exists without the shared-memory file, verification reports
an error so it does not create a file in the store directory. Retry once the
store has its sidecars or is checkpointed. Concurrent removal of SQLite
sidecars can prevent a stable read; retry if verification reports a change.

This checks traceability, not whether a source is truthful or a memory's
conclusion follows from it. It does not detect coordinated edits to both a
scene and its derived memory.
