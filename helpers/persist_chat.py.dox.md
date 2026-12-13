# persist_chat.py DOX

## Purpose

- Own the `persist_chat.py` helper module.
- This module persists and reloads chat contexts and message artifacts.
- Keep this file-level DOX profile synchronized with `persist_chat.py` because this directory is intentionally flat.

## Ownership

- `persist_chat.py` owns the runtime implementation.
- `persist_chat.py.dox.md` owns durable notes about responsibilities, contracts, side effects, and verification for that implementation.
- Top-level functions:
- `_fallback_datetime_iso() -> str`
- `_parse_persisted_datetime(value: str | None) -> datetime`
- `get_chat_folder_path(ctxid: str)`: Get the folder path for any context (chat or task).
- `get_chat_msg_files_folder(ctxid: str)`
- `save_tmp_chat(context: AgentContext)`: Save context to the chats folder
- `save_tmp_chats()`: Save all contexts to the chats folder
- `load_tmp_chats()`: Load all contexts from the chats folder
- `_get_chat_file_path(ctxid: str)`
- `chat_file_exists(ctxid: str) -> bool`
- `_convert_v080_chats()`
- `load_json_chats(jsons: list[str])`: Load contexts from JSON strings
- `export_json_chat(context: AgentContext)`: Export context as JSON string
- `remove_chat(ctxid)`: Remove orphan storage only if no context is registered.
- `delete_chat(ctxid, expected_context, *, reset=False)`: Delete the expected lifecycle, or orphan storage when expected context is `None`.
- `remove_msg_files(ctxid)`: Remove all message files for a chat or task context
- `mark_chat_saved(context: AgentContext) -> None`
- `saved_chat_ids() -> set[str]`
- `_serialize_context(context: AgentContext)`
- `_serialize_agent(agent: Agent)`
- `_serialize_log(log: Log)`
- `_deserialize_context(data)`
- `_deserialize_agent_config(agent_data: dict[str, Any], fallback_config: AgentConfig) -> AgentConfig`
- `_deserialize_agents(agents: list[dict[str, Any]], config: AgentConfig, context: AgentContext) -> Agent`
- `_deserialize_log(data: dict[str, Any]) -> 'Log'`
- `_safe_json_serialize(obj, **kwargs)`
- Notable constants/configuration names: `CHATS_FOLDER`, `LOG_SIZE`, `CHAT_FILE_NAME`, `SAVED_CHAT_CONTEXT_DATA_KEY`.

## Runtime Contracts

- `saved_chat_ids()` is cached against the chats directory mtime; creating or removing a chat folder invalidates it. The returned set is always a copy.
- Sidebar metadata never uses the context id as the display name. `_chat_meta_from_data()` and `_chat_meta_from_context()` emit `name: ""` when a chat has none, so `chats-store.js::displayName()` falls back to `Chat #N`. Returning the id there surfaced a raw UUID in the sidebar (chats persisted before naming existed).
- `refresh_chat_index()` re-derives a row whose cached `meta.name` still equals its context id, even when the `chat.json` signature is unchanged; otherwise the stale UUID survives every restart. Covered by `tests/test_chat_index_lazy.py`.
- Helper modules own reusable framework APIs and must preserve public callers unless all callers, tests, and docs are updated together.
- Update this file whenever public functions, classes, persistence behavior, path/security assumptions, side effects, or cross-module contracts change.
- Observed side-effect areas: filesystem reads, filesystem writes, filesystem deletion, settings/state persistence, scheduler state.
- Imported dependency areas include: `agent`, `collections`, `datetime`, `helpers`, `helpers.localization`, `helpers.log`, `initialize`, `json`, `typing`, `uuid`.
- Serialized chats store `agent_profile` both at the context level for the main chat and on each serialized agent so subordinate profiles survive server restart.
- Deserialization must rebuild each agent with its serialized profile when present, falling back to the context profile for older chat files.
- Chat loading skips directories without `chat.json`, malformed data, and files whose embedded id differs from their folder. Bulk loading replaces resident contexts only when their lifecycle remains unchanged during hydration.
- Saves and deletion serialize per context id; lazy hydration publishes only if its lifecycle did not change while it initialized. The registry lock is not held across storage I/O.
- Lifecycle admission uses a per-ID token, rejects stale owners or overlapping operations, and is released on success, errors, and cancellation. It fences context publication and non-owner saves without holding the registry lock across callbacks, I/O, or awaits.
- Delete rejects a stale expected context. Local folder, index and LCM cleanup use the per-ID lock; callbacks and provider deletion run outside that lock while lifecycle admission remains held.
- Restore stages content before committing under the per-ID lock; a successful commit evicts the resident context and invalidates stale hydration and sidebar metadata. `RestoreIndexError.changed` reports a committed file even when index removal fails.
- `load_tmp_chats()` reuses one Git version through `settings.version_cache_scope()` for its per-file restoration loop. Each agent still receives normal settings/credential reads and initialization hooks; the scope expires after the load, including failures.
- Chat saves write and fsync a same-directory temporary file, atomically replace `chat.json`, and fsync the directory so an interrupted save cannot truncate the previous chat.
- Log rows may carry a disk-only `attachment_fingerprint` (`salt` + salted HMAC of the attachment content digest) written by `_serialize_log` from the row attribute. `_serialize_context(include_private=False)` / `export_json_chat` and the HTTP export omit it; `_deserialize_log` validates it and returns None for legacy/malformed values.
- Contexts are marked with private `SAVED_CHAT_CONTEXT_DATA_KEY` only after a successful save or load from disk so snapshot code can detect deleted chat files without hiding fresh unsaved chats.
- `chat_file_exists(ctxid)` reads the current `chat.json` path so snapshot pruning can confirm a missing file after taking an earlier directory listing.
- Chat and message-file removal reject empty or whitespace-only context IDs before provider or filesystem deletion begins.

## Key Concepts

- Important called helpers/classes observed in the source: `datetime.fromtimestamp.isoformat`, `datetime.fromisoformat`, `files.get_abs_path`, `_get_chat_file_path`, `files.make_dirs`, `_serialize_context`, `_safe_json_serialize`, `files.write_file`, `_convert_v080_chats`, `files.list_files`, `get_chat_folder_path`, `files.delete_dir`, `get_chat_msg_files_folder`, `agent.history.serialize`, `initialize_agent`, `_deserialize_log`, `AgentContext`, `_deserialize_agent_config`, `_deserialize_agents`, `Log`, `log.set_initial_progress`.
- Keep request/response, tool, or helper semantics documented here at the same time as source changes.

## Work Guidance

- Preserve public helper APIs used by core code and plugins unless every caller is updated.
- Keep path, auth, secret, persistence, network, and subprocess behavior explicit and bounded.
- Prefer adding cohesive helper functions here only when behavior is reused across modules.

## Verification

- Run targeted tests for changed helper behavior; run security regressions for auth, filesystem, WebSocket, tunnel, upload, or secret-handling helpers.
- Related tests observed by source search:
  - `tests/test_api_chat_lifetime.py`
  - `tests/test_browser_agent_regressions.py`
  - `tests/test_persist_chat_log_ids.py`
  - `tests/test_snapshot_parity.py`
  - `tests/test_subagent_profiles.py`
  - `tests/test_tool_action_contracts.py`

## Child DOX Index

No child DOX files.
