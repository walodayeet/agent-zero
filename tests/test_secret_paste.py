"""Pasted credentials must not reach the transcript.

A key pasted into the composer used to be written verbatim into `chat.json`, the
turn journal, and every state push -- all of which are exported and shared. The
message is now rewritten to reference a file, the value lives at 0600 outside
every served directory, and any later echo of it is masked.
"""

import os
import stat

import pytest

from helpers import secret_paste, secrets


@pytest.fixture(autouse=True)
def _clean_state(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_paste.files, "get_abs_path", lambda *p: str(tmp_path.joinpath(*p)))
    # v3 difference: `helpers/plugins.get_plugins_list()` lacks the reference's
    # `Path(root).mkdir(parents=True, exist_ok=True)` guard before `iterdir()`
    # (reference helpers/plugins.py:286-287, v3 helpers/plugins.py:271-274), so
    # plugin discovery raises FileNotFoundError under a tmp base dir. Pre-create
    # the roots so the real `get_secrets_manager()` factory is exercised.
    (tmp_path / "usr" / "plugins").mkdir(parents=True, exist_ok=True)
    (tmp_path / "plugins").mkdir(parents=True, exist_ok=True)
    secret_paste._ephemeral_values.clear()
    yield
    secret_paste._ephemeral_values.clear()
    # Calling the real factory below runs plugin discovery and extension class
    # resolution, both of which cache keyed on (profile, project) = ("none",
    # "none") rather than per base dir. Left behind, the next test in the process
    # resolves paths built from THIS tmp base dir, so its extension hooks silently
    # stop running. `enabled_plugins_paths(plugins)` is the one that matters there
    # (bisected: dropping it alone reproduces
    # `test_model_gate_backend_reject.py:40` KeyError 'model_not_configured');
    # the rest are cleared for the same class of leak.
    # `helpers.subagents.PATHS_CACHE_AREA` needs no clear: subagents.py:15 calls
    # `cache.toggle_area(PATHS_CACHE_AREA, False)`, so its get() always returns
    # the default and add() never stores.
    from helpers import cache, extension as _ext

    for area in (
        "plugins_list(plugins)",
        "enabled_plugins(plugins)",
        "enabled_plugins_paths(plugins)",
        "plugin_hooks(plugins)",
        "model_presets(plugins)",
        "model_providers(plugins)",
    ):
        cache.clear(area)
    for area in (
        _ext._EXTENSIONS_CACHE_AREA,
        _ext._CLASSES_CACHE_AREA,
        _ext._WEBUI_MANIFEST_CACHE_AREA,
    ):
        cache.clear(area)


def _mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_pasted_key_never_survives_in_the_message():
    key = "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    text = f"here is my key {key}, use it"

    rewritten, stored = secret_paste.stash_pasted_secrets(text)

    assert key not in rewritten
    assert len(stored) == 1
    relative, alias = stored[0]
    assert alias == "API_KEY"
    assert relative in rewritten


def test_stored_file_is_private_and_holds_the_value(tmp_path):
    key = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    _, stored = secret_paste.stash_pasted_secrets(f"token: {key}")

    # `stash_pasted_secrets` reports a path relative to the base dir, which the
    # fixture points at tmp_path.
    path = tmp_path / stored[0][0]
    # Only the owner may read a stored credential.
    assert _mode(str(path)) == 0o600
    assert path.read_text() == key


def test_named_key_keeps_its_name_as_the_alias():
    # The key name tells the agent what it was handed; a generic alias loses that.
    _, stored = secret_paste.stash_pasted_secrets(
        "OPENAI_API_KEY=sk-proj-ABCDEFGHIJKLMNOPQRSTUV1234567890"
    )
    assert stored[0][1] == "OPENAI_API_KEY"


@pytest.mark.parametrize(
    "text",
    [
        "my password is correct-horse-battery-staple",
        "the path is /home/walos/G/work/agent-zero-native/helpers/secrets.py",
        "normal sentence about deploying the app to production today",
        "see https://example.com/some/long/path/for/docs",
    ],
)
def test_ordinary_text_is_left_alone(text):
    # A false positive rewrites something the user wrote, so detection stays
    # conservative.
    rewritten, stored = secret_paste.stash_pasted_secrets(text)
    assert rewritten == text
    assert stored == []


def test_two_pastes_in_the_same_second_do_not_collide():
    # The filename used to be alias+second+pid, so the second paste hit O_EXCL and
    # was silently skipped, leaving the plaintext in the message.
    a = "sk-proj-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    b = "sk-proj-BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
    _, stored = secret_paste.stash_pasted_secrets(f"{a} and {b}")
    assert len(stored) == 2
    assert stored[0][0] != stored[1][0]


def test_ephemeral_value_masks_like_a_stored_secret():
    key = "sk-proj-MASKMEMASKMEMASKMEMASKMEMASKMEMASK0"
    secret_paste.register_ephemeral_secret(key, "PASTED_KEY")

    manager = secrets.get_secrets_manager()
    masked = manager.mask_values(f"the agent echoed {key} back")

    assert key not in masked


def test_streaming_filter_masks_a_pasted_value_across_chunks():
    # `mask_values` only covers the final write; the stream needs the value too or
    # it reaches the browser token by token.
    key = "sk-proj-STREAMSTREAMSTREAMSTREAMSTREAMSTREAM"
    secret_paste.register_ephemeral_secret(key, "STREAM_KEY")

    stream = secrets.get_secrets_manager().create_streaming_filter()
    out = "".join(stream.process_chunk(key[i : i + 12]) for i in range(0, len(key), 12))
    out += stream.finalize()

    assert key not in out
    assert key[:20] not in out


@pytest.mark.parametrize(
    "identifier",
    [
        # This install's chat-id format, and every digest shape that is not a credential.
        "0F151770-5DBB-4AB5-A3AF-1C7364F165DF",
        "a94a8fe5ccb19ba61c4c0873d391e987982fbbd3",
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "A94A8FE5CCB19BA61C4C0873D391E987982FBBD3",
    ],
)
def test_identifiers_are_not_treated_as_secrets(identifier):
    # A UUID or hex digest satisfies "long + mixed classes", so it used to be
    # lifted out and masked in every later output. Pasting a chat id must not
    # rewrite the message.
    rewritten, stored = secret_paste.stash_pasted_secrets(identifier)
    assert rewritten == identifier
    assert stored == []


def test_reference_is_absolute_because_the_agent_shell_cwd_is_usr_workdir(tmp_path):
    # The agent's shell runs in `usr/workdir`, so a relative `usr/tmp/...` resolved
    # to `usr/workdir/usr/tmp/...` and the suggested `cat` failed.
    _, stored = secret_paste.stash_pasted_secrets(
        "sk-proj-ABSOLUTEPATHabcdefghijklmnopqrstuvwxyz12"
    )
    path = stored[0][0]
    assert os.path.isabs(path)
    assert "usr/workdir" not in path


def test_reset_of_one_chat_does_not_delete_another_chats_paste(tmp_path):
    """`AgentContext.reset()` also runs for parallel tool workers.

    `helpers/parallel_tools._remove_context` resets a worker context after every
    direct parallel tool job (agent_parallel_tools is on). A global wipe there
    deleted the paste the running turn was about to `cat`, so stores are scoped
    per chat.
    """
    _, mine = secret_paste.stash_pasted_secrets(
        "sk-proj-MINEMINEMINEMINEMINEMINEMINEMINEMINE12", "chat-a"
    )
    _, theirs = secret_paste.stash_pasted_secrets(
        "sk-proj-THEIRSTHEIRSTHEIRSTHEIRSTHEIRSTHEIRS12", "chat-b"
    )
    live = tmp_path / mine[0][0]
    other = tmp_path / theirs[0][0]
    assert live.exists() and other.exists()

    # A different context resetting (the parallel-worker case) must touch neither.
    secret_paste.cleanup_pasted_secrets("chat-worker")
    assert live.exists(), "another chat's reset must not delete this paste"

    # The owning chat's reset removes only its own.
    secret_paste.cleanup_pasted_secrets("chat-a")
    assert not live.exists()
    assert other.exists()


def test_cleanup_without_a_context_id_still_clears_everything(tmp_path):
    # Explicit whole-directory clear stays available for operator use.
    secret_paste.stash_pasted_secrets("sk-proj-SWEEPSWEEPSWEEPSWEEPSWEEPSWEEP1234", "chat-a")
    secret_paste.stash_pasted_secrets("sk-proj-SWEEPSWEEPSWEEPSWEEPSWEEPSWEEP5678", "chat-b")

    removed = secret_paste.cleanup_pasted_secrets()

    assert removed == 2
    root = tmp_path / secret_paste._SECRET_DIR
    assert not [p for p in root.rglob("*") if p.is_file()]


def test_cleanup_removes_stored_pastes(tmp_path):
    secret_paste.stash_pasted_secrets("sk-proj-CLEANUPCLEANUPCLEANUPCLEANUP1234")
    directory = tmp_path / secret_paste._SECRET_DIR
    assert list(directory.iterdir())

    removed = secret_paste.cleanup_pasted_secrets()

    assert removed == 1
    assert not list(directory.iterdir())


# ------------------------------------------------------------------ queue path
def test_queued_message_is_redacted_before_storage(monkeypatch, tmp_path):
    """A running chat routes the composer to the queue, which persists the text.

    `mq.add` stored the raw value, so a paste while agent was working landed in
    chat.json through `output_data` -- the leak this module exists to prevent.
    """
    from unittest.mock import MagicMock

    from helpers import message_queue as mq

    monkeypatch.setattr(secret_paste.files, "get_abs_path", lambda *p: str(tmp_path.joinpath(*p)))
    monkeypatch.setattr(mq, "UPLOAD_FOLDER", "/nonexistent")

    ctx = MagicMock()
    store = {"message_queue": []}
    ctx.get_data.side_effect = lambda key, default=None: store.get(key, default)
    ctx.set_data.side_effect = lambda key, value: store.__setitem__(key, value)
    ctx.set_output_data.side_effect = lambda key, value: None
    ctx.id = "ctx"

    key = "sk-proj-QUEUEDQUEUEDQUEUEDQUEUEDQUEUED1234"
    mq.add(ctx, f"my key is {key}")

    queued = store["message_queue"]
    assert len(queued) == 1
    assert key not in queued[0]["text"]
    assert "secret API_KEY stored in file" in queued[0]["text"]


def test_mask_emits_the_canonical_placeholder(tmp_path):
    """A doubled trailing delimiter breaks `replace_placeholders`.

    `ALIAS_PATTERN` is `§§secret(KEY)` with no trailing delimiter, so emitting
    `§§secret(KEY)§§` left a stray `§§` after substitution.
    """
    key = "sk-proj-CANONICALCANONICALCANONICALCANON12"
    _, stored = secret_paste.stash_pasted_secrets(key, "chat-x")
    masked = secret_paste.mask_ephemeral(f"echo {key}")

    assert masked == "echo §§secret(API_KEY)"
    assert "§§§§" not in masked


def test_sweep_reaches_pastes_inside_per_chat_subdirs(tmp_path, monkeypatch):
    """Pastes live in `usr/tmp/secrets/<context_id>/`, so a root-only sweep
    reached no file and the 24 h retention never ran."""
    import os
    import time

    _, stored = secret_paste.stash_pasted_secrets(
        "sk-proj-OLDSWEEPOLDSWEEPOLDSWEEPOLDSWEEP12", "chat-old"
    )
    path = tmp_path / stored[0][0]
    assert path.exists()
    old = time.time() - (secret_paste._MAX_AGE_SECONDS + 60)
    os.utime(path, (old, old))

    secret_paste._sweep_old_files()

    assert not path.exists(), "sweep must descend into the per-chat directory"


def test_cleanup_deregisters_the_masked_value(tmp_path):
    """A deleted file must stop masking itself.

    Otherwise the value redacts unrelated output for the rest of the process and
    `mask_ephemeral` walks a growing list on every log line.
    """
    key = "sk-proj-DEREGISTERDEREGISTERDEREGISTER123"
    secret_paste.stash_pasted_secrets(key, "chat-y")
    assert secret_paste.mask_ephemeral(key) != key

    secret_paste.cleanup_pasted_secrets("chat-y")

    assert secret_paste.mask_ephemeral(key) == key


def test_ephemeral_registry_is_bounded():
    # Unbounded growth makes every log line slower, forever.
    for i in range(secret_paste._EPHEMERAL_LIMIT + 10):
        secret_paste.register_ephemeral_secret(f"sk-proj-BOUND{i:030d}", "API_KEY")
    assert len(secret_paste._ephemeral_values) <= secret_paste._EPHEMERAL_LIMIT


def test_swept_file_stops_masking(tmp_path):
    """Expiry must deregister the value, not just delete the file.

    Otherwise the value redacts unrelated output process-wide, holds a slot in the
    32-entry registry, and eventually evicts a NEWER paste (the cap pops insertion
    order).
    """
    import os
    import time

    key = "sk-proj-SWEEPDEREGSWEEPDEREGSWEEPDEREG123"
    _, stored = secret_paste.stash_pasted_secrets(key, "chat-sweep")
    path = tmp_path / stored[0][0]
    assert secret_paste.mask_ephemeral(key) != key

    old = time.time() - (secret_paste._MAX_AGE_SECONDS + 60)
    os.utime(path, (old, old))
    secret_paste._sweep_old_files()

    assert not path.exists(), "the expired file must be removed"
    assert secret_paste.mask_ephemeral(key) == key, "a swept value must stop masking"
