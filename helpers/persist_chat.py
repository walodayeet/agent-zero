import json
import os
import tempfile
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from datetime import datetime
from typing import Any

from agent import Agent, AgentConfig, AgentContext, AgentContextType
from helpers import files, history, settings, turn_journal
from helpers.litellm_transport import delete_stored_response_ids
from helpers.localization import Localization
from initialize import initialize_agent

from helpers.log import Log, LogItem
from helpers.print_style import PrintStyle

CHATS_FOLDER = "usr/chats"
LOG_SIZE = 1000
CHAT_FILE_NAME = "chat.json"
SAVED_CHAT_CONTEXT_DATA_KEY = "_persist_chat_saved"


def _fallback_datetime_iso() -> str:
    return datetime.fromtimestamp(0, tz=Localization.get().get_tzinfo()).isoformat()


def _parse_persisted_datetime(value: str | None) -> datetime:
    raw_value = value or _fallback_datetime_iso()
    dt = datetime.fromisoformat(raw_value)
    if dt.tzinfo is None:
        dt = Localization.get().localize_naive_datetime(dt)
    return dt


# `agent_init/_10_initial_message` writes a synthetic `Hello!` seed turn plus its
# greeting response on the first turn, and the seed row carries `initial_seed`
# metadata. The greeting row's text is the `text` field of
# `prompts/fw.initial_message.md`. On a migrated chat that hook never ran, so the
# greeting row is a legacy artifact stamped at import time, not conversation time.
_INITIAL_SEED_KEY = "initial_seed"
_GREETING_MARKERS = ("**Hello!", "I'm **Agent Zero**")


def _is_synthetic_row(item: "LogItem") -> bool:
    kvps = item.kvps if isinstance(item.kvps, dict) else {}
    if kvps.get(_INITIAL_SEED_KEY):
        return True
    content = str(item.content or "").lstrip()
    return all(marker in content[:200] for marker in _GREETING_MARKERS)


def _fallback_last_message(log: "Log", created_at: datetime | None) -> datetime:
    """Stamp for a chat.json written without `last_message`.

    Order matters: the newest row in a migrated chat is frequently the synthetic
    greeting, whose timestamp is the import time. Taking it would re-encode that
    artifact as real activity, so synthetic rows are skipped.
    """
    for item in reversed(getattr(log, "logs", []) or []):
        if _is_synthetic_row(item):
            continue
        stamp = getattr(item, "timestamp", None)
        if not stamp:
            continue
        return datetime.fromtimestamp(stamp, tz=Localization.get().get_tzinfo())
    return created_at or Localization.get().now()


def _resolved_last_message(data: dict[str, Any], log: "Log", created_at: datetime) -> datetime:
    """`last_message` verbatim when present; otherwise derive from real activity."""
    raw = data.get("last_message")
    if raw:
        try:
            return _parse_persisted_datetime(raw)
        except (TypeError, ValueError):
            pass
    return _fallback_last_message(log, created_at)


def get_chat_folder_path(ctxid: str):
    """
    Get the folder path for any context (chat or task).

    Args:
        ctxid: The context ID

    Returns:
        The absolute path to the context folder
    """
    return files.get_abs_path(CHATS_FOLDER, ctxid)

def get_chat_msg_files_folder(ctxid: str):
    return files.get_abs_path(get_chat_folder_path(ctxid), "messages")

class LifecycleConflict(RuntimeError):
    """A different operation owns this chat lifecycle."""


class RestoreIndexError(RuntimeError):
    """Restore committed to disk but its sidebar index entry could not be updated."""

    def __init__(self, ctxid: str, *, changed: bool = True):
        super().__init__(f"Chat restored but index update failed: {ctxid}")
        self.ctxid = ctxid
        self.changed = changed


class _LifecycleState:
    def __init__(self):
        self.lock = threading.RLock()
        self.generation = 0
        self.operation = None


_LIFECYCLE_STATES: weakref.WeakValueDictionary[str, _LifecycleState] = weakref.WeakValueDictionary()
_LIFECYCLE_STATES_GUARD = threading.Lock()


def _lifecycle_state(ctxid: str) -> _LifecycleState:
    with _LIFECYCLE_STATES_GUARD:
        state = _LIFECYCLE_STATES.get(ctxid)
        if state is None:
            state = _LifecycleState()
            _LIFECYCLE_STATES[ctxid] = state
        return state


def begin_lifecycle(ctxid: str, expected_context):
    state = _lifecycle_state(ctxid)
    with state.lock:
        with AgentContext._contexts_lock:
            if state.operation is not None or AgentContext._contexts.get(ctxid) is not expected_context:
                raise LifecycleConflict(f"Chat lifecycle is busy or changed: {ctxid}")
            token = object()
            state.operation = token
            state.generation += 1
            return state, token


def end_lifecycle(handle):
    state, token = handle
    with state.lock:
        with AgentContext._contexts_lock:
            if state.operation is not token:
                raise RuntimeError("Chat lifecycle operation ownership lost")
            state.operation = None


def restore_chat_file(ctxid: str, commit, lifecycle=None):
    state = _lifecycle_state(ctxid)
    own = lifecycle is None
    if own:
        with state.lock:
            lifecycle = begin_lifecycle(ctxid, AgentContext.get(ctxid))
    token_state, token = lifecycle
    removed = None
    try:
        with state.lock:
            if token_state is not state or state.operation is not token:
                raise LifecycleConflict(f"Chat lifecycle ownership lost: {ctxid}")
            changed = commit()
            if changed:
                with AgentContext._contexts_lock:
                    removed = AgentContext._contexts.pop(ctxid, None)
                    AgentContext._reserved_ids.discard(ctxid)
                state.generation += 1
                try:
                    remove_chat_index_entry(ctxid)
                except Exception as exc:
                    with _INDEX_LOCK:
                        if _INDEX_META_CACHE is not None:
                            _INDEX_META_CACHE.pop(ctxid, None)
                    raise RestoreIndexError(ctxid, changed=True) from exc
        return changed
    finally:
        try:
            if removed and removed.task:
                removed.task.kill()
        finally:
            if own:
                end_lifecycle(lifecycle)


def save_tmp_chat(context: AgentContext, *, lifecycle=None):
    """Save a still-registered context without racing its deletion."""
    if context.type == AgentContextType.BACKGROUND:
        return
    state = _lifecycle_state(context.id)
    with state.lock:
        authorized = lifecycle is not None and lifecycle[0] is state and lifecycle[1] is state.operation
        if (state.operation is not None and not authorized) or AgentContext.get(context.id) is not context:
            return
        path = _get_chat_file_path(context.id)
        data = _serialize_context(context)
        js = _safe_json_serialize(data, ensure_ascii=False, separators=(",", ":"))
        _write_atomic(path, js)
        update_chat_index(context)
        mark_chat_saved(context)


def save_tmp_chats():
    """Save all contexts to the chats folder"""
    for context in AgentContext.all():
        # Skip BACKGROUND contexts as they should be ephemeral
        if context.type == AgentContextType.BACKGROUND:
            continue
        save_tmp_chat(context)


# Per-context async save ordering. Successive iterations may submit a persistent
# save while an earlier worker write is still running; without a guard two
# ``os.replace`` calls can land out of order and leave an older snapshot behind.
_SAVE_LOCKS: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()
_SAVE_LOCKS_GUARD = threading.Lock()


def _save_lock(ctxid: str) -> Any:
    import asyncio

    with _SAVE_LOCKS_GUARD:
        lock = _SAVE_LOCKS.get(ctxid)
        if lock is None:
            lock = asyncio.Lock()
            _SAVE_LOCKS[ctxid] = lock
        return lock


async def save_tmp_chat_async(context: AgentContext) -> None:
    """Save one context off the event loop, serialized per context."""
    import asyncio

    if context.type == AgentContextType.BACKGROUND:
        return
    async with _save_lock(context.id):
        await asyncio.to_thread(save_tmp_chat, context)


async def save_tmp_chats_async() -> None:
    """Save every context, waiting for that context's in-flight write first."""
    import asyncio

    for context in AgentContext.all():
        if context.type == AgentContextType.BACKGROUND:
            continue
        async with _save_lock(context.id):
            await asyncio.to_thread(save_tmp_chat, context)


def load_tmp_chats():
    """Load all contexts from the chats folder, replacing resident snapshots."""
    _convert_v080_chats()
    ctxids = []
    with settings.version_cache_scope():
        for folder_name in files.list_files(CHATS_FOLDER, "*"):
            if not files.exists(_get_chat_file_path(folder_name)):
                continue
            context = _load_chat(folder_name, replace=True)
            if context is not None:
                ctxids.append(context.id)
    return ctxids


CHAT_INDEX_FILE_NAME = ".a0_chat_index.json"
_INDEX_LOCK = threading.RLock()
_INDEX_META_CACHE: dict[str, dict[str, Any]] | None = None


def _chat_index_path() -> str:
    return files.get_abs_path("usr", CHAT_INDEX_FILE_NAME)


def _chat_meta_from_data(data: dict[str, Any]) -> dict[str, Any]:
    """Compact sidebar metadata, without histories/log bodies."""
    ctxid = str(data.get("id") or "")
    created = data.get("created_at") or _fallback_datetime_iso()
    log = data.get("log") or {}
    logs = log.get("logs") if isinstance(log, dict) else None
    output_data = data.get("output_data") if isinstance(data.get("output_data"), dict) else {}
    return {
        "id": ctxid,
        # Never fall back to the context id: it is a UUID and renders verbatim in
        # the sidebar. An empty name lets chats-store.displayName() use "Chat #N".
        "name": data.get("name") or "",
        "created_at": created,
        "no": 0,
        "log_guid": (log.get("guid") if isinstance(log, dict) else "") or "",
        "log_version": len(logs) if isinstance(logs, list) else 0,
        "log_length": len(logs) if isinstance(logs, list) else 0,
        "paused": False,
        "last_message": data.get("last_message") or created,
        "type": data.get("type") or AgentContextType.USER.value,
        "running": False,
        "agent_profile": data.get("agent_profile") or "",
        **output_data,
    }


def _read_chat_index() -> dict[str, Any]:
    path = _chat_index_path()
    if not files.exists(path):
        return {"version": 1, "entries": {}}
    try:
        data = json.loads(files.read_file(path))
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "entries": {}}


def _write_chat_index(index: dict[str, Any]) -> None:
    _write_atomic(_chat_index_path(), json.dumps(index, ensure_ascii=False))


def refresh_chat_index() -> dict[str, Any]:
    """Build/refresh the sidebar metadata index by stat-ing chat files.

    Only chats whose file changed since the indexed size/mtime are parsed. The
    index lets startup render the sidebar without deserializing every history.
    """
    with _INDEX_LOCK:
        return _refresh_chat_index_locked()


def _refresh_chat_index_locked() -> dict[str, Any]:
    global _INDEX_META_CACHE
    index = _read_chat_index()
    entries: dict[str, Any] = index.get("entries") or {}
    root = files.get_abs_path(CHATS_FOLDER)
    seen: set[str] = set()
    dirty = False
    try:
        folders = [entry for entry in os.scandir(root) if entry.is_dir(follow_symlinks=False)]
    except OSError:
        folders = []
    for folder in folders:
        ctxid = folder.name
        chat_file = os.path.join(folder.path, CHAT_FILE_NAME)
        try:
            stat = os.stat(chat_file)
        except OSError:
            continue
        seen.add(ctxid)
        cached = entries.get(ctxid) or {}
        signature = [stat.st_mtime_ns, stat.st_size]
        if cached.get("signature") == signature and isinstance(cached.get("meta"), dict):
            # Older builds wrote the context id as the name when chat.json had no
            # name, so the sidebar rendered a raw UUID. Re-derive just those rows
            # instead of requiring the user to touch every chat file again.
            if str((cached["meta"] or {}).get("name") or "") != ctxid:
                continue
        try:
            data = json.loads(files.read_file(chat_file))
            meta = _chat_meta_from_data(data)
        except Exception:
            continue
        entries[ctxid] = {"signature": signature, "meta": meta}
        dirty = True
    for ctxid in list(entries):
        if ctxid not in seen:
            entries.pop(ctxid, None)
            dirty = True
    if dirty:
        index = {"version": 1, "entries": entries}
        _write_chat_index(index)
    _INDEX_META_CACHE = {
        ctxid: dict(entry["meta"])
        for ctxid, entry in entries.items()
        if isinstance(entry.get("meta"), dict)
    }
    return index


def indexed_chat_outputs() -> list[dict[str, Any]]:
    """Return cached sidebar metadata. No per-push disk scan or JSON refresh."""
    global _INDEX_META_CACHE
    with _INDEX_LOCK:
        if _INDEX_META_CACHE is None:
            index = _read_chat_index()
            _INDEX_META_CACHE = {
                ctxid: dict(entry["meta"])
                for ctxid, entry in (index.get("entries") or {}).items()
                if isinstance(entry.get("meta"), dict)
            }
        return [dict(row) for row in _INDEX_META_CACHE.values()]


def _cache_index_meta(ctxid: str, meta: dict[str, Any] | None) -> None:
    global _INDEX_META_CACHE
    with _INDEX_LOCK:
        if _INDEX_META_CACHE is None:
            # Warm from the on-disk index: starting from `{}` and inserting one
            # id made `indexed_chat_outputs()` report a single chat for the rest
            # of the process, which silently emptied every consumer of the index
            # (subagent child discovery, lazy hydration hints).
            index = _read_chat_index()
            _INDEX_META_CACHE = {
                entry_id: dict(entry["meta"])
                for entry_id, entry in (index.get("entries") or {}).items()
                if isinstance(entry, dict) and isinstance(entry.get("meta"), dict)
            }
        if meta is None:
            _INDEX_META_CACHE.pop(ctxid, None)
        else:
            _INDEX_META_CACHE[ctxid] = dict(meta)


def _chat_meta_from_context(context: AgentContext) -> dict[str, Any]:
    output_data = {
        k: v
        for k, v in (getattr(context, "output_data", None) or {}).items()
        if not k.startswith("_")
    }
    log = getattr(context, "log", None)
    profile = ""
    agent = getattr(context, "agent0", None)
    if agent is not None and getattr(agent, "config", None) is not None:
        profile = str(getattr(agent.config, "profile", "") or "")
    elif getattr(context, "config", None) is not None:
        profile = str(getattr(context.config, "profile", "") or "")
    return {
        "id": context.id,
        # Never fall back to the context id: it is a UUID and renders verbatim in
        # the sidebar. An empty name lets chats-store.displayName() use "Chat #N".
        "name": getattr(context, "name", None) or "",
        "created_at": (
            Localization.get().serialize_datetime(getattr(context, "created_at", None))
            if getattr(context, "created_at", None)
            else _fallback_datetime_iso()
        ),
        "no": getattr(context, "no", 0),
        "log_guid": getattr(log, "guid", "") or "",
        "log_version": len(getattr(log, "updates", []) or []),
        "log_length": len(getattr(log, "logs", []) or []),
        "paused": bool(getattr(context, "paused", False)),
        "last_message": (
            Localization.get().serialize_datetime(getattr(context, "last_message", None))
            if getattr(context, "last_message", None)
            else _fallback_datetime_iso()
        ),
        "type": getattr(getattr(context, "type", None), "value", AgentContextType.USER.value),
        "running": False,
        "agent_profile": profile,
        **output_data,
    }


def update_chat_index(context: AgentContext) -> None:
    try:
        chat_file = _get_chat_file_path(context.id)
        stat = os.stat(chat_file)
    except Exception:
        return
    try:
        meta = _chat_meta_from_context(context)
        signature = [stat.st_mtime_ns, stat.st_size]
        with _INDEX_LOCK:
            index = _read_chat_index()
            entries = index.setdefault("entries", {})
            existing = entries.get(context.id) or {}
            # Hydration calls this on every open; rewriting the whole index (plus
            # fsync) when nothing changed is pure latency on the load path.
            if existing.get("signature") == signature and existing.get("meta") == meta:
                _cache_index_meta(context.id, meta)
                return
            entries[context.id] = {"signature": signature, "meta": meta}
            _write_chat_index({"version": 1, "entries": entries})
            _cache_index_meta(context.id, meta)
    except Exception:
        return


def remove_chat_index_entry(ctxid: str) -> None:
    with _INDEX_LOCK:
        index = _read_chat_index()
        entries = index.get("entries") or {}
        if ctxid in entries:
            entries.pop(ctxid, None)
            try:
                _write_chat_index({"version": 1, "entries": entries})
            except Exception:
                _cache_index_meta(ctxid, None)
                raise
        _cache_index_meta(ctxid, None)


_HYDRATE_LOCKS: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()
_HYDRATE_LOCKS_GUARD = threading.Lock()


def load_chat(ctxid: str) -> AgentContext | None:
    """Hydrate one saved chat on demand (single-flight, no-op if in memory)."""
    return _load_chat(ctxid, replace=False)


def _load_chat(ctxid: str, *, replace: bool) -> AgentContext | None:
    existing = AgentContext.get(ctxid)
    if existing and not replace:
        return existing
    with _HYDRATE_LOCKS_GUARD:
        lock = _HYDRATE_LOCKS.setdefault(ctxid, threading.Lock())
    with lock:
        existing = AgentContext.get(ctxid)
        if existing and not replace:
            return existing
        state = _lifecycle_state(ctxid)
        with state.lock:
            existing = AgentContext.get(ctxid)
            if existing and not replace:
                return existing
            path = _get_chat_file_path(ctxid)
            if not files.exists(path):
                return None
            try:
                data = json.loads(files.read_file(path))
            except Exception:
                return None
            generation = state.generation
        if not isinstance(data, dict) or data.get("id") != ctxid:
            return None
        try:
            context = _deserialize_context(data, register=False)
            if existing is not None:
                if not data.get("created_at"):
                    context.created_at = existing.created_at
                if not data.get("last_message"):
                    context.last_message = existing.last_message
        except Exception as exc:
            # load_all_chats catches this per chat, but load_chat is called bare
            # from the API/plugin paths: an unmigrated chat.json used to surface
            # as an unopenable chat (500) instead of a clean "not found".
            PrintStyle.error(f"Failed to load chat {ctxid}: {exc}")
            return None
        with state.lock:
            published = AgentContext._publish_loaded(context, state, generation, existing)
            if published is not context:
                return published
            mark_chat_saved(context)
            update_chat_index(context)
        if existing and existing is not context and existing.task:
            existing.task.kill()
        if turn_journal.incomplete(ctxid):
            context.data["turn_journal_incomplete"] = True
            if str(settings.get_settings().get("turn_journal_resume") or "report") == "report":
                turn_journal.append(ctxid, "turn_resumed")
        return context


def _get_chat_file_path(ctxid: str):
    return files.get_abs_path(CHATS_FOLDER, ctxid, CHAT_FILE_NAME)


def chat_file_exists(ctxid: str) -> bool:
    """True if this context has a persisted chat.json on disk."""
    return files.exists(_get_chat_file_path(ctxid))


def _write_atomic(path: str, content: str) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content.encode("utf-8", "replace").decode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        files.fsync_directory(directory)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def mark_chat_saved(context: AgentContext) -> None:
    context.data[SAVED_CHAT_CONTEXT_DATA_KEY] = True


_saved_chat_ids_cache: tuple[Any, set[str]] | None = None


def saved_chat_ids() -> set[str]:
    """Chat folders that contain a chat file; cached until the chats dir changes."""
    global _saved_chat_ids_cache

    root = files.get_abs_path(CHATS_FOLDER)
    try:
        root_mtime: Any = os.stat(root).st_mtime_ns
    except OSError:
        root_mtime = None

    # Root mtime alone misses a deleted/added chat file inside an existing folder.
    children: list[tuple[str, int, int, int]] = []
    if root_mtime is not None:
        try:
            with os.scandir(root) as iterator:
                for entry in iterator:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        dir_mtime = entry.stat(follow_symlinks=False).st_mtime_ns
                        chat_file = os.path.join(entry.path, CHAT_FILE_NAME)
                        try:
                            chat_stat = os.stat(chat_file)
                            chat_stamp = (chat_stat.st_mtime_ns, chat_stat.st_size)
                        except OSError:
                            chat_stamp = (-1, -1)
                        children.append((entry.name, dir_mtime, *chat_stamp))
                    except OSError:
                        continue
        except OSError:
            pass
    signature: Any = (root_mtime, tuple(sorted(children)))

    if _saved_chat_ids_cache is not None and _saved_chat_ids_cache[0] == signature:
        return set(_saved_chat_ids_cache[1])

    ids = {
        files.basename(files.dirname(path))
        for path in files.find_existing_paths_by_pattern(
            files.get_abs_path(CHATS_FOLDER, "*", CHAT_FILE_NAME)
        )
    }
    _saved_chat_ids_cache = (signature, ids)
    return set(ids)


def _convert_v080_chats():
    json_files = files.list_files(CHATS_FOLDER, "*.json")
    for file in json_files:
        path = files.get_abs_path(CHATS_FOLDER, file)
        name = file.rstrip(".json")
        new = _get_chat_file_path(name)
        files.move_file(path, new)


def load_json_chats(jsons: list[str]):
    """Load contexts from JSON strings.

    Each imported chat is written to disk immediately. It used to stay
    memory-only: `_deserialize_context` builds a new ctxid but nothing saved it,
    and `api/chat_load.py` just returns the ids, so a reload (or any restart)
    before another component happened to save lost the entire import.
    """
    ctxids = []
    for js in jsons:
        data = json.loads(js)
        if "id" in data:
            del data["id"]  # remove id to get new
        ctx = _deserialize_context(data)
        try:
            save_tmp_chat(ctx)
        except Exception as exc:
            PrintStyle.error(f"Failed to persist imported chat {ctx.id}: {exc}")
        ctxids.append(ctx.id)
    return ctxids


def export_json_chat(context: AgentContext):
    """Export context as JSON string.

    Export is a wire/transfer projection: private admission metadata (the salted
    attachment fingerprint) is stripped here and remains available only in the
    on-disk chat file. Imported/exported chats therefore fall back to the legacy
    name/content retry behaviour.
    """
    data = _serialize_context(context, include_private=False)
    js = _safe_json_serialize(data, ensure_ascii=False)
    return js


def _lcm_db_path() -> str:
    """Path of the LCM database, matching `lcm_runtime.bootstrap_db()`.

    `lcm_runtime` exposes no module-level path attribute, so resolve it the same
    way the plugin does: the configured `data_dir`, else `<plugin_dir>/data`.
    """
    from helpers import files as _files
    from helpers.plugins import get_plugin_config

    data_dir = ""
    try:
        cfg = get_plugin_config("a0_lcm") or {}
        if isinstance(cfg, dict):
            data_dir = str(cfg.get("data_dir") or "").strip()
    except Exception:
        data_dir = ""
    if not data_dir:
        data_dir = _files.get_abs_path("usr/plugins/a0_lcm/data")
    return _files.get_abs_path(data_dir, "lcm.db")


def _purge_lcm_session(ctxid: str) -> None:
    """Delete this chat's LCM rows.

    `delete_session_messages` existed with no caller, so deleting a chat left its
    LCM messages behind forever: 5,069 session ids shaped like chat ids had no
    chat directory, 26,480 orphaned message rows, plus embedding rows.
    Best-effort -- a missing/broken plugin must not block the delete.
    """
    try:
        from usr.plugins.a0_lcm.helpers import lcm_runtime

        store_obj = lcm_runtime.peek_store()
        if store_obj is not None:
            store_obj.delete_session_messages(ctxid)
            return
    except Exception as exc:
        PrintStyle.warning(f"LCM purge skipped for {ctxid} (store path): {exc}")
        return

    # `peek_store` is None until LCM initializes in-process, so a delete right
    # after a restart silently skipped the purge and the rows survived. Fall back
    # to removing the session straight from the database file -- cheap, and it
    # must not bootstrap the whole engine. The `msg_fts_delete` trigger keeps the
    # FTS index in sync; embeddings have no foreign key, so clear them explicitly.
    try:
        import os as _os
        import sqlite3

        db_path = _lcm_db_path()
        if not _os.path.isfile(db_path):
            return
        # The live store holds WAL write locks (30 s busy_timeout on its own
        # connection, 5 s on the reader). A second connection must wait at least
        # as long, or a purge racing a turn fails and the rows outlive the chat.
        conn = sqlite3.connect(db_path, timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            try:
                conn.execute(
                    "DELETE FROM lcm_message_embedding WHERE store_id IN "
                    "(SELECT store_id FROM messages WHERE session_id = ?)",
                    (ctxid,),
                )
            except sqlite3.OperationalError as exc:
                # Pre-embedding schemas have no such table. The store tolerates
                # that, so the purge must too: without this the whole delete
                # aborted and the messages survived.
                if "no such table" not in str(exc).lower():
                    raise
            conn.execute("DELETE FROM messages WHERE session_id = ?", (ctxid,))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        # A failed fallback must be distinguishable from "this chat had no rows",
        # or orphaned LCM data looks like a clean delete.
        PrintStyle.error(
            f"LCM purge failed for {ctxid} (fallback DB path {locals().get('db_path', '?')}): {exc}"
        )


def remove_chat(ctxid):
    """Delete storage only if no context is registered for this id."""
    return delete_chat(ctxid, None)


def delete_chat(ctxid, expected_context, *, reset=False, lifecycle=None):
    """Delete the expected lifecycle, or an orphan when expected_context is None."""
    if not isinstance(ctxid, str) or not ctxid.strip():
        raise ValueError("remove_chat: context id must not be empty")
    own = lifecycle is None
    if own:
        try:
            lifecycle = begin_lifecycle(ctxid, expected_context)
        except LifecycleConflict:
            return False
    state, token = lifecycle
    try:
        with state.lock:
            if state is not _lifecycle_state(ctxid) or state.operation is not token or AgentContext.get(ctxid) is not expected_context:
                return False
        if reset and expected_context is not None:
            expected_context.reset()
        return AgentContext.remove(ctxid, expected_context=expected_context, delete_storage=True)
    finally:
        if own:
            end_lifecycle(lifecycle)


def _delete_chat_local(ctxid: str) -> list[str]:
    """Delete local data while the caller holds the per-id lifecycle lock."""
    response_ids = _provider_response_ids_for_chat(ctxid)
    chat_folder = get_chat_folder_path(ctxid)
    files.delete_dir(chat_folder)
    if os.path.exists(chat_folder):
        if not chat_file_exists(ctxid):
            remove_chat_index_entry(ctxid)
        raise OSError(f"Failed to delete chat directory: {ctxid}")
    _purge_lcm_session(ctxid)
    remove_chat_index_entry(ctxid)
    return response_ids


def _delete_provider_response_ids(response_ids: list[str]) -> None:
    if response_ids:
        delete_stored_response_ids(response_ids)


def remove_msg_files(ctxid):
    """Remove all message files for a chat or task context"""
    if not isinstance(ctxid, str) or not ctxid.strip():
        raise ValueError("remove_msg_files: context id must not be empty")
    path = get_chat_msg_files_folder(ctxid)
    files.delete_dir(path)


def _serialize_context(context: AgentContext, *, include_private: bool = True):
    profile = str(
        getattr(context.agent0.config, "profile", None)
        or getattr(context.config, "profile", None)
        or ""
    )

    # serialize agents
    agents = []
    agent = context.agent0
    while agent:
        agents.append(_serialize_agent(agent))
        agent = agent.data.get(Agent.DATA_NAME_SUBORDINATE, None)


    data = {k: v for k, v in context.data.items() if not k.startswith("_")}
    output_data = {k: v for k, v in context.output_data.items() if not k.startswith("_")}

    return {
        "id": context.id,
        "name": context.name,
        "created_at": (
            Localization.get().serialize_datetime(context.created_at)
            if context.created_at
            else _fallback_datetime_iso()
        ),
        "type": context.type.value,
        "last_message": (
            Localization.get().serialize_datetime(context.last_message)
            if context.last_message
            else _fallback_datetime_iso()
        ),
        "agents": agents,
        "paused": bool(getattr(context, "paused", False)),
        "streaming_agent": (
            context.streaming_agent.number if context.streaming_agent else 0
        ),
        "agent_profile": profile,
        "log": _serialize_log(context.log, include_private=include_private),
        "data": data,
        "output_data": output_data,
    }


def _serialize_agent(agent: Agent):
    data = {k: v for k, v in agent.data.items() if not k.startswith("_")}

    history = agent.history.serialize()

    return {
        "number": agent.number,
        "agent_profile": str(getattr(agent.config, "profile", "") or ""),
        "data": data,
        "history": history,
    }


def _row_attachment_fingerprint(value) -> dict | None:
    """Validate a persisted salted attachment fingerprint.

    Only a per-message salt and its HMAC over the attachment content digest are
    stored. Legacy or malformed values return None so duplicate lookup keeps its
    previous name/text behaviour. The fixed ASCII-hex lengths match the
    admission comparison and prevent malformed strings reaching compare_digest.
    """
    if not isinstance(value, dict):
        return None
    salt = value.get("salt")
    fingerprint = value.get("fingerprint")
    if not isinstance(salt, str) or not isinstance(fingerprint, str):
        return None
    if (
        len(salt) != 32
        or len(fingerprint) != 64
        or any(char not in "0123456789abcdefABCDEF" for char in salt)
        or any(char not in "0123456789abcdefABCDEF" for char in fingerprint)
    ):
        return None
    try:
        if len(bytes.fromhex(salt)) != 16:
            return None
    except (TypeError, ValueError):
        return None
    return {"salt": salt.lower(), "fingerprint": fingerprint.lower()}


def _serialize_log(log: Log, *, include_private: bool = True):
    # Guard against concurrent log mutations while serializing.
    with log._lock:
        kept = list(log.logs[-LOG_SIZE:])
        logs = [item.output() for item in kept]
        # The fingerprint is a row attribute (never part of `output()` because
        # that projection also serves clients). Only DISK serialization carries
        # it: `export_json_chat` disables private fields, so the digest can never
        # reach an HTTP/socket client.
        if include_private:
            for item, row_payload in zip(kept, logs):
                fingerprint = _row_attachment_fingerprint(
                    getattr(item, "attachment_fingerprint", None)
                )
                if fingerprint is not None:
                    row_payload["attachment_fingerprint"] = fingerprint
        # Write-side guard only: a `finished: false` row with successors cannot be
        # live. The read side does the authoritative heal, keyed on the turn
        # journal, because a mid-turn kill leaves the stranded row LAST.
        for index, row in enumerate(logs[:-1]):
            kvps = row.get("kvps")
            if isinstance(kvps, dict) and kvps.get("finished") is False:
                kvps = dict(kvps)
                kvps["finished"] = True
                row["kvps"] = kvps
        guid = log.guid
        progress = log.progress
        progress_no = log.progress_no
        # `_deserialize_log` reads this back; without it a revived chat always
        # looked idle even when it was mid-turn.
        progress_active = log.progress_active
        # The client keeps `log_version` = len(updates). Restoring the item list
        # with a fresh `[0..N-1]` update space while keeping the guid left every
        # open tab on a stale cursor: its deltas came back empty and the answer
        # needed a reload. Persist the cursor space, shifted into the kept window.
        base_no = kept[0].no if kept else 0
        updates = [int(cursor) - base_no for cursor in log.updates if cursor >= base_no]
    return {
        "guid": guid,
        "logs": logs,
        "updates": updates,
        "progress": progress,
        "progress_no": progress_no,
        "progress_active": progress_active,
    }


def _deserialize_context(data, *, register=True):
    if not isinstance(data, dict):
        data = {}
    profile = data.get("agent_profile")
    override_settings = {"agent_profile": profile} if profile else None
    config = initialize_agent(override_settings=override_settings)
    log = _deserialize_log(data.get("log", None), str(data.get("id") or ""))

    context_data = data.get("data")
    context_output = data.get("output_data")
    context_type = AgentContextType.USER
    try:
        context_type = AgentContextType(data.get("type", AgentContextType.USER.value))
    except (ValueError, TypeError):
        context_type = AgentContextType.USER

    resolved_created_at = _parse_persisted_datetime(data.get("created_at"))
    resolved_last_message = _resolved_last_message(
        data, log, resolved_created_at
    )

    context = AgentContext(
        config=config,
        id=data.get("id", None),  # get new id
        name=data.get("name", None),
        created_at=resolved_created_at,
        type=context_type,
        last_message=resolved_last_message,
        log=log,
        # Round-trip the flag: it is serialized above, but this hardcoded False
        # meant a chat paused before a restart came back unpaused.
        paused=bool(data.get("paused", False)),
        data=context_data if isinstance(context_data, dict) else {},
        output_data=context_output if isinstance(context_output, dict) else {},
        _register=register,
        # agent0=agent0,
        # streaming_agent=straming_agent,
    )

    agents = data.get("agents", [])
    agent0 = _deserialize_agents(agents if isinstance(agents, list) else [], config, context)
    streaming_agent = agent0
    while streaming_agent and streaming_agent.number != data.get("streaming_agent", 0):
        streaming_agent = streaming_agent.data.get(Agent.DATA_NAME_SUBORDINATE, None)

    context.agent0 = agent0
    context.config = agent0.config
    context.streaming_agent = streaming_agent

    return context


def _deserialize_agent_config(
    agent_data: dict[str, Any], fallback_config: AgentConfig
) -> AgentConfig:
    fallback_profile = str(getattr(fallback_config, "profile", "") or "")
    profile = str(agent_data.get("agent_profile") or fallback_profile).strip()
    if profile == fallback_profile:
        return fallback_config
    override_settings = {"agent_profile": profile} if profile else None
    return initialize_agent(override_settings=override_settings)


def _deserialize_agents(
    agents: list[dict[str, Any]], config: AgentConfig, context: AgentContext
) -> Agent:
    prev: Agent | None = None
    zero: Agent | None = None

    for ag in agents:
        if not isinstance(ag, dict):
            continue
        try:
            number = int(ag.get("number", 0) or 0)
        except (TypeError, ValueError):
            number = 0
        current = Agent(
            number=number,
            config=_deserialize_agent_config(ag, config),
            context=context,
        )
        current.data = ag.get("data", {})
        current.history = history.deserialize_history(
            ag.get("history", ""), agent=current
        )
        if not zero:
            zero = current

        if prev:
            prev.set_data(Agent.DATA_NAME_SUBORDINATE, current)
            current.set_data(Agent.DATA_NAME_SUPERIOR, prev)
        prev = current

    return zero or Agent(0, config, context)


# def _deserialize_history(history: list[dict[str, Any]]):
#     result = []
#     for hist in history:
#         content = hist.get("content", "")
#         msg = (
#             HumanMessage(content=content)
#             if hist.get("type") == "human"
#             else AIMessage(content=content)
#         )
#         result.append(msg)
#     return result


def _deserialize_log(data: dict[str, Any], context_id: str = "") -> "Log":
    if not isinstance(data, dict):
        data = {}
    log = Log()
    log.guid = data.get("guid", str(uuid.uuid4()))
    log.set_initial_progress()
    # Restore the persisted progress cursor. `progress_no` decides whether a later
    # item may overwrite the progress text (`Log._update_item` compares
    # `item.no >= self.progress_no`), and it was serialized but never read back —
    # `set_initial_progress()` resets it to 0, so the first item of a revived chat
    # always clobbered the restored progress.
    saved_progress = data.get("progress")
    if isinstance(saved_progress, str) and saved_progress:
        saved_no = data.get("progress_no")
        log.progress = saved_progress
        log.progress_active = bool(data.get("progress_active", False))
        pending_progress_no = saved_no if isinstance(saved_no, int) else 0
    else:
        pending_progress_no = None

    # Deserialize the list of LogItem objects
    i = 0
    for item_data in data.get("logs", []):
        if not isinstance(item_data, dict):
            continue
        agentno = item_data.get("agentno")
        if agentno is None:
            agentno = item_data.get("agent_number", 0)
        raw_kvps = item_data.get("kvps")
        log.logs.append(
            LogItem(
                log=log,  # restore the log reference
                no=i,  # item_data["no"],
                type=item_data.get("type", "agent"),
                heading=item_data.get("heading", ""),
                content=item_data.get("content", ""),
                kvps=OrderedDict(raw_kvps) if isinstance(raw_kvps, dict) and raw_kvps else None,
                timestamp=item_data.get("timestamp", 0.0),
                agentno=agentno,
                id=item_data.get("id"),
                attachment_fingerprint=_row_attachment_fingerprint(
                    item_data.get("attachment_fingerprint")
                ),
            )
        )
        i += 1

    # Heal a file written mid-turn. A `finished: false` row is a dead stream
    # unless the turn is STILL running, and position cannot tell us that: a chat
    # saved while the daemon was killed has the stranded row as its LAST item, so
    # slicing `[:-1]` misses the common case. The turn journal is the authority --
    # `incomplete()` is True when the last recorded event is not `turn_end` /
    # `turn_resumed`.
    # A `finished: false` row is a corpse unless the turn is genuinely still
    # running. Two independent rules:
    #   1. position -- a row with successors can never be live;
    #   2. the journal -- `incomplete()` is True when the last event is not
    #      `turn_end` / `turn_resumed`, i.e. the turn was killed, so even a
    #      trailing row is dead. A hydrated chat cannot itself be mid-turn.
    # Without rule 2 the common kill-mid-turn file (stranded row LAST) hangs the
    # answer pane forever on a live stream that will never receive chunks.
    try:
        killed = turn_journal.incomplete(context_id) if context_id else True
    except Exception:
        killed = True
    healed = 0
    last_index = len(log.logs) - 1
    for index, item in enumerate(log.logs):
        kvps = item.kvps
        if not isinstance(kvps, dict) or kvps.get("finished") is not False:
            continue
        if index != last_index or killed:
            kvps["finished"] = True
            healed += 1
    if healed:
        PrintStyle.debug(
            f"healed {healed} stranded streaming row(s) in chat {context_id or '?'}"
        )

    # Restore the update cursor space so a connected client's `log_version`
    # keeps meaning the same thing across a daemon restart. Legacy files have no
    # `updates`: their space cannot be reconstructed, so mint a new guid and let
    # the client's guid-reset resync fire instead of leaving it on stale cursors.
    saved_updates = data.get("updates")
    if isinstance(saved_updates, list) and saved_updates:
        restored: list[int] = []
        for cursor in saved_updates:
            if isinstance(cursor, int) and 0 <= cursor < len(log.logs):
                restored.append(cursor)
        if restored:
            log.updates = restored
        else:
            log.updates = list(range(len(log.logs)))
            log.guid = str(uuid.uuid4())
    else:
        log.updates = list(range(len(log.logs)))
        log.guid = str(uuid.uuid4())
    # Items were created with the pre-mint guid; a stale guid on them would make
    # `LogItem.update()` a silent no-op after a legacy load.
    for item in log.logs:
        item.guid = log.guid

    # Clamp AFTER the items exist: `_serialize_log` keeps only the last LOG_SIZE
    # items and their `no` values are renumbered from 0 here, so a cursor from the
    # full log can sit past the end (real file: progress_no 1002 vs 1000 items) and
    # could never be cleared again. Clamping before the loop saw len()==0.
    if pending_progress_no is not None:
        log.progress_no = max(0, min(pending_progress_no, len(log.logs)))

    return log


def _safe_json_serialize(obj, **kwargs):
    def serializer(o):
        if isinstance(o, dict):
            return {k: v for k, v in o.items() if is_json_serializable(v)}
        elif isinstance(o, (list, tuple)):
            return [item for item in o if is_json_serializable(item)]
        elif is_json_serializable(o):
            return o
        else:
            return None  # Skip this property

    def is_json_serializable(item):
        try:
            json.dumps(item)
            return True
        except (TypeError, OverflowError):
            return False

    return json.dumps(obj, default=serializer, **kwargs)


def _provider_response_ids_for_chat(ctxid: str) -> list[str]:
    try:
        data = json.loads(files.read_file(_get_chat_file_path(ctxid)))
    except Exception:
        return []
    if _responses_delete_disabled(data):
        return []
    return _collect_response_ids(data)


def _responses_delete_disabled(data: dict[str, Any]) -> bool:
    if data.get("responses_delete_on_chat_delete") is False:
        return True
    context_data = data.get("data")
    if isinstance(context_data, dict) and context_data.get("responses_delete_on_chat_delete") is False:
        return True
    for agent_data in data.get("agents", []) or []:
        if not isinstance(agent_data, dict):
            continue
        state = agent_data.get("data")
        if isinstance(state, dict) and state.get("responses_delete_on_chat_delete") is False:
            return True
    return False


def _collect_response_ids(data: Any) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        response_id = str(value or "").strip()
        if response_id and response_id not in seen:
            seen.add(response_id)
            found.append(response_id)

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            state = obj.get(Agent.DATA_NAME_RESPONSES_STATE)
            if isinstance(state, dict):
                add(state.get("response_id"))
                for response_id in state.get("response_ids") or []:
                    add(response_id)

            metadata = obj.get("metadata")
            if isinstance(metadata, dict):
                responses = metadata.get("responses")
                if isinstance(responses, dict):
                    add(responses.get("response_id"))

            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)
        elif isinstance(obj, str) and '"response_id"' in obj:
            try:
                walk(json.loads(obj))
            except Exception:
                return

    walk(data)
    return found
