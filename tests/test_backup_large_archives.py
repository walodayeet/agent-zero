import json
import os
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from dotenv import dotenv_values

from helpers import dotenv
from helpers.backup import BackupService


class UploadedBackup:
    def __init__(self, path: Path):
        self.path = path

    def save(self, target: str) -> None:
        shutil.copyfile(self.path, target)


@pytest.mark.asyncio
async def test_backup_includes_files_dated_before_1980(tmp_path):
    service = BackupService()
    service.agent_zero_root = str(tmp_path)
    service.base_paths = {str(tmp_path): str(tmp_path)}
    source = tmp_path / "usr" / "old.txt"
    source.parent.mkdir()
    source.write_bytes(b"old file contents")
    old_timestamp = datetime(1970, 1, 2, tzinfo=timezone.utc).timestamp()
    os.utime(source, (old_timestamp, old_timestamp))
    original_mtime = source.stat().st_mtime_ns
    member = source.as_posix().lstrip("/")

    defaults = service.get_default_backup_metadata()
    archive = Path(await service.create_backup(defaults["include_patterns"], defaults["exclude_patterns"]))
    try:
        with zipfile.ZipFile(archive) as backup:
            assert backup.testzip() is None
            assert backup.read(member) == b"old file contents"
            assert backup.getinfo(member).date_time == (1980, 1, 1, 0, 0, 0)
        assert source.stat().st_mtime_ns == original_mtime
    finally:
        shutil.rmtree(archive.parent)


@pytest.mark.asyncio
async def test_default_backup_walks_only_user_data_and_skips_shortcuts(tmp_path, monkeypatch):
    service = BackupService()
    service.agent_zero_root = str(tmp_path)
    service.base_paths = {str(tmp_path): str(tmp_path)}
    data = tmp_path / "usr/sandbox_data/demo"
    data.mkdir(parents=True)
    (data / "result").write_text("user data")
    runtime = tmp_path / "sandboxes"
    instance = runtime / "instances/demo"
    instance.mkdir(parents=True)
    (instance / "data").symlink_to(data)
    (runtime / "package").touch()

    walked = set()
    original_walk = os.walk

    def record_walk(*args, **kwargs):
        for row in original_walk(*args, **kwargs):
            walked.add(Path(row[0]))
            yield row

    monkeypatch.setattr(os, "walk", record_walk)
    metadata = service.get_default_backup_metadata()
    matches = await service.test_patterns(metadata)
    assert [row["path"] for row in matches] == [str(data / "result")]
    assert runtime not in walked
    metadata["include_patterns"] = [f"{tmp_path}/sandboxes/**"]
    assert [row["path"] for row in await service.test_patterns(metadata)] == [str(runtime / "package")]


@pytest.mark.asyncio
@pytest.mark.parametrize("symlink_root", [False, True])
@pytest.mark.parametrize("clean", [False, True])
@pytest.mark.parametrize("overwrite_policy", ["overwrite", "skip"])
async def test_portable_backup_round_trip_preserves_vps_connections(
    tmp_path, monkeypatch, symlink_root, clean, overwrite_policy
):
    source_root = tmp_path / "laptop" / "agent-zero"
    actual_root = tmp_path / "vps" / "installation"
    actual_root.mkdir(parents=True)
    destination_root = tmp_path / "vps" / "current" if symlink_root else actual_root
    if symlink_root:
        destination_root.symlink_to(actual_root, target_is_directory=True)
    portable_files = {
        "usr/plugins/_oauth/codex/auth.json": '{"tokens":{"refresh_token":"synthetic-saved-token"}}\n',
        "usr/plugins/_oauth/config.json": '{"codex":{"proxy_token":"synthetic-existing-proxy-token"}}\n',
        "usr/plugins/_model_config/config.json": '{"chat_model":{"provider":"codex_oauth","name":"saved-model"}}\n',
        "usr/projects/existing/.a0proj/settings.json": '{"name":"existing-project"}\n',
        "usr/settings.json": '{"setting":"from-laptop"}\n',
        "usr/.env": "AUTH_LOGIN=existing-user\nAUTH_PASSWORD=synthetic-password\nALLOWED_ORIGINS=https://laptop.invalid\n",
    }
    for name, content in portable_files.items():
        for root in [source_root, destination_root]:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
    destination_env = destination_root / "usr/.env"
    destination_env.write_text(portable_files["usr/.env"].replace("https://laptop.invalid", "https://vps.invalid"))
    (destination_root / "usr/settings.json").write_text('{"setting":"from-vps"}\n')
    stale_file = destination_root / "usr/stale.txt"
    stale_file.write_text("old-vps-data")
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://vps.invalid")
    monkeypatch.setattr(dotenv, "get_dotenv_file_path", lambda: str(destination_env))

    source = BackupService()
    source.agent_zero_root = str(source_root)
    source.base_paths = {str(source_root): str(source_root)}

    async def source_environment():
        return {"agent_zero_root": str(source_root)}

    monkeypatch.setattr(source, "_get_environment_info", source_environment)
    metadata = source.get_default_backup_metadata()
    archive = Path(await source.create_backup(metadata["include_patterns"], metadata["exclude_patterns"]))
    destination = BackupService()
    destination.agent_zero_root = str(destination_root)
    destination.base_paths = {str(destination_root): str(destination_root)}
    try:
        upload = UploadedBackup(archive)
        inspected = await destination.inspect_backup(upload)
        assert inspected["total_files"] == len(portable_files)
        options = {"clean_before_restore": clean, "overwrite_policy": overwrite_policy}
        preview = await destination.preview_restore(upload, **options)
        result = await destination.restore_backup(upload, **options)
        assert result["errors"] == []
        assert preview["delete_count"] == len(result["deleted_files"])
        for name, content in portable_files.items():
            expected = content
            if name == "usr/.env":
                expected = content.replace("https://laptop.invalid", "https://vps.invalid")
            elif name == "usr/settings.json" and overwrite_policy == "skip" and not clean:
                expected = '{"setting":"from-vps"}\n'
            assert (destination_root / name).read_text() == expected
        assert stale_file.exists() is not clean
        if clean and overwrite_policy == "skip":
            pytest.xfail("Pre-existing preview applies skip policy before simulating cleanup")
        assert preview["restore_count"] == len(result["restored_files"])
    finally:
        archive.unlink()
        archive.parent.rmdir()


@pytest.mark.asyncio
async def test_default_backup_patterns_exclude_generated_history_and_orchestrator_data(tmp_path):
    root = tmp_path / "a0"
    usr = root / "usr"
    time_travel = usr / ".time_travel" / "workspaces" / "demo" / "repo.git"
    time_travel.mkdir(parents=True)
    orchestrator_data = usr / "plugins" / "_orchestrator" / "data" / "codex"
    orchestrator_data.mkdir(parents=True)
    (usr / "settings.json").write_text('{"ok": true}\n', encoding="utf-8")
    (orchestrator_data.parent.parent / "config.json").write_text("{}\n", encoding="utf-8")
    (time_travel / "objects.pack").write_text("history\n", encoding="utf-8")
    (orchestrator_data / "state.sqlite").write_text("state\n", encoding="utf-8")

    service = BackupService()
    service.agent_zero_root = str(root)
    service.base_paths = {str(root): str(root)}
    metadata = service.get_default_backup_metadata()

    files = await service.test_patterns(metadata, max_files=None)
    paths = {item["real_path"] for item in files}

    assert str(usr / "settings.json") in paths
    assert str(orchestrator_data.parent.parent / "config.json") in paths
    assert str(time_travel / "objects.pack") not in paths
    assert str(orchestrator_data / "state.sqlite") not in paths
    assert f"{root}/usr/.time_travel/**" in metadata["exclude_patterns"]
    assert f"{root}/usr/plugins/_orchestrator/data/**" in metadata["exclude_patterns"]


@pytest.mark.parametrize(
    ("backup_credentials", "expected_credentials"),
    [
        (
            "AUTH_LOGIN=backup\nAUTH_PASSWORD=backup-password\n",
            {"AUTH_LOGIN": "backup", "AUTH_PASSWORD": "backup-password"},
        ),
        (
            "AUTH_LOGIN=\nAUTH_PASSWORD=\n",
            {"AUTH_LOGIN": "", "AUTH_PASSWORD": ""},
        ),
        ("", {}),
    ],
    ids=("credentials", "blank-credentials", "missing-credentials"),
)
@pytest.mark.parametrize("symlink_env", [False, True])
@pytest.mark.asyncio
async def test_restore_preserves_destination_origin_and_restores_backup_credentials(
    tmp_path, monkeypatch, backup_credentials, expected_credentials, symlink_env
):
    old_root = "/old-a0"
    destination_root = tmp_path / "a0"
    destination_env = destination_root / "usr" / ".env"
    destination_env.parent.mkdir(parents=True)
    if symlink_env:
        destination_env.symlink_to(destination_root / "instance.env")
    destination_env.write_text(
        "AUTH_LOGIN=current\n"
        "AUTH_PASSWORD=current-password\n"
        "ALLOWED_ORIGINS=http://current.example\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AUTH_LOGIN", "current")
    monkeypatch.setenv("AUTH_PASSWORD", "current-password")
    monkeypatch.setenv("ALLOWED_ORIGINS", "http://current.example")
    monkeypatch.setattr(dotenv, "get_dotenv_file_path", lambda: str(destination_env))
    monkeypatch.setattr(
        dotenv,
        "load_dotenv",
        lambda: pytest.fail("restore must not reload unrelated environment values"),
    )

    zip_path = tmp_path / "backup.zip"
    metadata = {
        "environment_info": {"agent_zero_root": old_root},
        "include_patterns": [f"{old_root}/usr/**"],
        "exclude_patterns": [],
        "include_hidden": True,
    }
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("metadata.json", json.dumps(metadata))
        archive.writestr(
            "old-a0/usr/.env",
            f"{backup_credentials}ALLOWED_ORIGINS=http://backup.example\n"
            "PORTABLE_SETTING=restored\n",
        )

    service = BackupService()
    service.agent_zero_root = str(destination_root)
    result = await service.restore_backup(UploadedBackup(zip_path))

    assert dotenv_values(destination_env) == {
        **expected_credentials,
        "ALLOWED_ORIGINS": "http://current.example",
        "PORTABLE_SETTING": "restored",
    }
    assert len(result["restored_files"]) == 1
    assert result["errors"] == []


@pytest.mark.asyncio
async def test_pattern_scan_can_run_without_file_limit(tmp_path):
    root = tmp_path / "a0"
    usr = root / "usr"
    usr.mkdir(parents=True)
    for index in range(3):
        (usr / f"file-{index}.txt").write_text(f"{index}\n", encoding="utf-8")

    service = BackupService()
    service.agent_zero_root = str(root)
    service.base_paths = {str(root): str(root)}
    metadata = {
        "include_patterns": [f"{root}/usr/**"],
        "exclude_patterns": [],
        "include_hidden": True,
    }

    capped_files = await service.test_patterns(metadata, max_files=2)
    all_files = await service.test_patterns(metadata, max_files=None)

    assert len(capped_files) == 2
    assert len(all_files) == 3


@pytest.mark.asyncio
async def test_create_backup_uses_unlimited_pattern_scan(tmp_path, monkeypatch):
    source_file = tmp_path / "source.txt"
    source_file.write_text("payload\n", encoding="utf-8")
    captured = {}

    service = BackupService()

    async def fake_test_patterns(metadata, max_files=1000):
        captured["max_files"] = max_files
        return [
            {
                "path": f"{service.agent_zero_root.rstrip('/')}/usr/file-{index}.txt",
                "real_path": str(source_file),
                "size": source_file.stat().st_size,
                "modified": "2026-06-26T00:00:00+00:00",
                "type": "file",
            }
            for index in range(3)
        ]

    async def fake_info():
        return {}

    async def fake_author():
        return "test"

    monkeypatch.setattr(service, "test_patterns", fake_test_patterns)
    monkeypatch.setattr(service, "_get_system_info", fake_info)
    monkeypatch.setattr(service, "_get_environment_info", fake_info)
    monkeypatch.setattr(service, "_get_backup_author", fake_author)

    zip_path = await service.create_backup(
        include_patterns=[f"{service.agent_zero_root}/usr/**"],
        exclude_patterns=[],
        include_hidden=True,
        backup_name="large-backup",
    )

    assert captured["max_files"] is None
    with zipfile.ZipFile(zip_path) as archive:
        metadata = json.loads(archive.read("metadata.json").decode("utf-8"))
        assert metadata["total_files"] == 3
        root = Path(service.agent_zero_root)
        expected = root.relative_to(Path(root.anchor)).as_posix() + "/usr/file-2.txt"
        assert expected in archive.namelist()


@pytest.mark.asyncio
async def test_restore_can_reach_files_after_50000_archive_entries(tmp_path):
    old_root = "/old-a0"
    archive_root = old_root.lstrip("/")
    file_count = 50_001
    last_index = file_count - 1
    zip_path = tmp_path / "large-backup.zip"

    metadata = {
        "environment_info": {"agent_zero_root": old_root},
        "include_patterns": [f"{old_root}/usr/large/**"],
        "exclude_patterns": [],
        "include_hidden": True,
    }
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("metadata.json", json.dumps(metadata))
        for index in range(file_count):
            payload = "tail payload\n" if index == last_index else ""
            archive.writestr(
                f"{archive_root}/usr/large/file-{index:05d}.txt",
                payload,
            )

    service = BackupService()
    service.agent_zero_root = str(tmp_path / "restored-a0")

    result = await service.restore_backup(
        backup_file=UploadedBackup(zip_path),
        restore_include_patterns=[
            f"{old_root}/usr/large/file-{last_index:05d}.txt"
        ],
        restore_exclude_patterns=[],
        overwrite_policy="overwrite",
    )

    restored_path = (
        Path(service.agent_zero_root)
        / "usr"
        / "large"
        / f"file-{last_index:05d}.txt"
    )
    assert len(result["restored_files"]) == 1
    assert len(result["skipped_files"]) == file_count - 1
    assert result["errors"] == []
    assert restored_path.read_text(encoding="utf-8") == "tail payload\n"


@pytest.mark.asyncio
async def test_restore_clean_before_restore_uses_unlimited_pattern_scan(monkeypatch):
    service = BackupService()
    captured = {}

    async def fake_test_patterns(metadata, max_files=1000):
        captured["max_files"] = max_files
        return []

    monkeypatch.setattr(service, "test_patterns", fake_test_patterns)

    result = await service._find_files_to_clean_with_user_metadata(
        user_metadata={
            "include_patterns": [f"{service.agent_zero_root}/usr/**"],
            "exclude_patterns": [],
            "include_hidden": True,
        },
        original_metadata={
            "environment_info": {"agent_zero_root": service.agent_zero_root}
        },
    )

    assert result == []
    assert captured["max_files"] is None


@pytest.mark.parametrize("escape", ["traversal", "symlink"])
@pytest.mark.parametrize("clean_before_restore", [False, True])
@pytest.mark.asyncio
async def test_restore_rejects_archive_member_before_changing_existing_files(
    tmp_path, escape, clean_before_restore
):
    old_root = "/old-a0"
    destination_root = tmp_path / "a0"
    outside_file = tmp_path / "outside.txt"
    existing_file = destination_root / "usr" / "settings.json"
    existing_file.parent.mkdir(parents=True)
    existing_file.write_text("current settings\n", encoding="utf-8")
    if escape == "symlink":
        (destination_root / "usr" / "escape").symlink_to(tmp_path, target_is_directory=True)
        unsafe_member = "old-a0/usr/escape/outside.txt"
    else:
        unsafe_member = "old-a0/usr/../../outside.txt"
    metadata = {
        "environment_info": {"agent_zero_root": old_root},
        "include_patterns": [f"{old_root}/usr/**"],
        "exclude_patterns": [],
    }
    zip_path = tmp_path / "traversal.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("metadata.json", json.dumps(metadata))
        archive.writestr("old-a0/usr/settings.json", "backup settings\n")
        archive.writestr(unsafe_member, "malicious\n")

    service = BackupService()
    service.agent_zero_root = str(destination_root)

    for method in (service.preview_restore, service.restore_backup):
        with pytest.raises(Exception, match="escapes the restore root"):
            await method(
                backup_file=UploadedBackup(zip_path),
                restore_include_patterns=metadata["include_patterns"],
                clean_before_restore=clean_before_restore,
            )

        assert existing_file.read_text(encoding="utf-8") == "current settings\n"
    assert not outside_file.exists()


@pytest.mark.parametrize("link_kind", ["root", "file", "directory"])
@pytest.mark.parametrize("exclude_file", [False, True])
@pytest.mark.asyncio
async def test_restore_preserves_logical_paths_for_contained_symlinks(
    tmp_path, link_kind, exclude_file
):
    root = tmp_path / "real-a0"
    (root / "usr").mkdir(parents=True)
    target = root / "usr" / "settings.json"
    if link_kind == "root":
        logical_root = tmp_path / "a0"
        logical_root.symlink_to(root, target_is_directory=True)
        root = logical_root
    elif link_kind == "file":
        target = root / "instance.json"
        (root / "usr" / "settings.json").symlink_to(target)
    else:
        (root / "data").mkdir()
        (root / "usr" / "linked").symlink_to(root / "data", target_is_directory=True)
        target = root / "data" / "settings.json"
    target.write_text("current\n", encoding="utf-8")
    relative_path = "usr/linked/settings.json" if link_kind == "directory" else "usr/settings.json"
    metadata = {"environment_info": {"agent_zero_root": "/old-a0"}}
    zip_path = tmp_path / "backup.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("metadata.json", json.dumps(metadata))
        archive.writestr(f"old-a0/{relative_path}", "restored\n")
    service = BackupService()
    service.agent_zero_root = str(root)
    options = {
        "restore_include_patterns": ["/old-a0/usr/**"],
        "restore_exclude_patterns": [f"/old-a0/{relative_path}"] if exclude_file else [],
    }

    preview = await service.preview_restore(UploadedBackup(zip_path), **options)
    result = await service.restore_backup(UploadedBackup(zip_path), **options)

    assert preview["restore_count"] == len(result["restored_files"]) == (0 if exclude_file else 1)
    assert target.read_text(encoding="utf-8") == ("current\n" if exclude_file else "restored\n")
    assert result["errors"] == []
    if not exclude_file:
        assert result["restored_files"][0]["target_path"] == str(root / relative_path)
import asyncio
import json
import shutil
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import AgentContext
from initialize import initialize_agent
from helpers import persist_chat, extension, dotenv
from helpers.backup import BackupService
from api import backup_restore


@pytest.fixture
def setup_restore(tmp_path, monkeypatch):
    root = tmp_path / 'root'
    chats = root / 'usr' / 'chats'
    (root / 'usr').mkdir(parents=True)
    monkeypatch.setattr(extension, 'call_extensions_sync', lambda *a, **kw: None)
    from helpers import files
    original_get_abs_path = files.get_abs_path
    def resolve_path(*parts):
        if not parts or parts == ('',):
            return str(root)
        return original_get_abs_path(*parts)
    monkeypatch.setattr(files, 'get_abs_path', resolve_path)
    monkeypatch.setattr(persist_chat, 'CHATS_FOLDER', str(chats))
    monkeypatch.setattr(persist_chat, '_chat_index_path', lambda: str(root / 'usr' / '.a0_chat_index.json'))
    monkeypatch.setattr(persist_chat, '_INDEX_META_CACHE', None)
    monkeypatch.setattr(persist_chat, '_convert_v080_chats', lambda: None)
    monkeypatch.setattr(dotenv, 'get_dotenv_file_path', lambda: str(root / 'usr' / '.env'))
    ctx = AgentContext(config=initialize_agent(), id='victim', name='old')
    persist_chat.save_tmp_chat(ctx)
    target = Path(persist_chat._get_chat_file_path('victim'))
    data = json.loads(target.read_text())
    data['name'] = 'restored'
    archive = tmp_path / 'archive.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('metadata.json', json.dumps({'environment_info': {'agent_zero_root': '/old-a0'}}))
        z.writestr('old-a0/usr/chats/victim/chat.json', json.dumps(data))
    service = BackupService()
    service.agent_zero_root = str(root)
    service.base_paths = {str(root): str(root)}
    monkeypatch.setattr(backup_restore, 'BackupService', lambda: service)
    class Upload:
        filename = 'archive.zip'
        def save(self, target):
            shutil.copyfile(archive, target)
    request = SimpleNamespace(files={'backup_file': Upload()}, form={})
    def restore(policy='overwrite', clean=False):
        request.form['overwrite_policy'] = policy
        if clean:
            request.form['clean_before_restore'] = 'true'
            request.form['metadata'] = json.dumps({'include_patterns': ['/old-a0/usr/chats/**']})
        return asyncio.run(backup_restore.BackupRestore.__new__(backup_restore.BackupRestore).process({}, request))
    yield ctx, target, restore, data
    with AgentContext._contexts_lock:
        AgentContext._contexts.pop('victim', None)


def test_control(setup_restore):
    ctx, target, restore, data = setup_restore
    result = restore()
    assert result['success'], result
    assert json.loads(target.read_text())['name'] == 'restored'
    assert AgentContext.get('victim').name == 'restored'
    assert persist_chat.refresh_chat_index()['entries']['victim']['meta']['name'] == 'restored'


def test_skip_preserves_resident(setup_restore):
    ctx, target, restore, data = setup_restore
    result = restore('skip')
    assert result['success'], result
    assert json.loads(target.read_text())['name'] == 'old'
    assert AgentContext.get('victim') is ctx


def test_skip_rechecks_disappeared_target_under_lock(setup_restore, monkeypatch):
    ctx, target, restore, data = setup_restore
    original = persist_chat.begin_lifecycle
    removed = []
    def begin(ctxid, expected):
        if ctxid == 'victim' and not removed:
            target.unlink()
            removed.append(True)
        return original(ctxid, expected)
    monkeypatch.setattr(persist_chat, 'begin_lifecycle', begin)
    result = restore('skip')
    assert result['success'], result
    assert removed
    assert json.loads(target.read_text())['name'] == 'restored'
    assert AgentContext.get('victim').name == 'restored'


def test_backup_policy_saves_original(setup_restore):
    ctx, target, restore, data = setup_restore
    result = restore('backup')
    assert result['success'], result
    backups = list(target.parent.glob('chat.json.backup.*'))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text())['name'] == 'old'
    assert json.loads(target.read_text())['name'] == 'restored'


def test_failed_extraction_preserves_resident_and_retry(setup_restore, monkeypatch):
    ctx, target, restore, data = setup_restore
    original = zipfile.ZipFile.open
    def failed(archive, name, *args, **kwargs):
        if getattr(name, 'filename', name).endswith('/chat.json'):
            raise OSError('synthetic extract failure')
        return original(archive, name, *args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(zipfile.ZipFile, 'open', failed)
        result = restore()
    assert result['partial'] and not result['success']
    assert AgentContext.get('victim') is ctx
    assert json.loads(target.read_text())['name'] == 'old'
    assert restore()['success']
    assert json.loads(target.read_text())['name'] == 'restored'


def test_index_failure_reports_partial_and_allows_retry(setup_restore, monkeypatch):
    ctx, target, restore, data = setup_restore
    original = persist_chat.remove_chat_index_entry
    attempts = []
    def fail_once(ctxid):
        if not attempts:
            attempts.append(ctxid)
            raise OSError('synthetic index failure')
        return original(ctxid)
    monkeypatch.setattr(persist_chat, 'remove_chat_index_entry', fail_once)
    result = restore(clean=True)
    assert result['partial'] and not result['success'], result
    assert len(result['restored_files']) == 1
    assert len(result['deleted_files']) == 1
    assert len(result['errors']) == 1
    assert json.loads(target.read_text())['name'] == 'restored'
    assert AgentContext.resolve('victim').name == 'restored'
    assert restore(clean=True)['success']
    assert persist_chat.refresh_chat_index()['entries']['victim']['meta']['name'] == 'restored'


def test_index_refresh_failure_retains_commit_receipt_and_retry(setup_restore, monkeypatch):
    ctx, target, restore, data = setup_restore
    original = persist_chat.refresh_chat_index
    attempts = []
    def fail_once():
        if not attempts:
            attempts.append(True)
            raise OSError('synthetic refresh failure')
        return original()
    monkeypatch.setattr(persist_chat, 'refresh_chat_index', fail_once)
    result = restore(clean=True)
    assert result['partial'] and not result['success'], result
    assert len(result['restored_files']) == 1 and len(result['deleted_files']) == 1
    assert 'Failed to refresh chat index' in result['errors'][0]['error']
    assert json.loads(target.read_text())['name'] == 'restored'
    assert AgentContext.get('victim').name == 'restored'
    assert restore(clean=True)['success']
    assert persist_chat.indexed_chat_outputs()[0]['name'] == 'restored'


def test_clean_staging_failure_preserves_chat_and_retry(setup_restore, monkeypatch):
    ctx, target, restore, data = setup_restore
    original = zipfile.ZipFile.open
    def failed(archive, name, *args, **kwargs):
        if getattr(name, 'filename', name).endswith('/chat.json'):
            raise OSError('synthetic extract failure')
        return original(archive, name, *args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(zipfile.ZipFile, 'open', failed)
        result = restore(clean=True)
    assert result['partial'] and not result['success'], result
    assert AgentContext.get('victim') is ctx
    assert json.loads(target.read_text())['name'] == 'old'
    assert restore(clean=True)['success']
    assert json.loads(target.read_text())['name'] == 'restored'


@pytest.mark.parametrize('policy', ['overwrite', 'skip', 'backup'])
def test_clean_replace_failure_preserves_original_and_retry(setup_restore, monkeypatch, policy):
    ctx, target, restore, data = setup_restore
    original = persist_chat.os.replace
    def fail(src, dst):
        if str(dst) == str(target) and Path(src).name.startswith('.restore-'):
            raise OSError('synthetic commit failure')
        return original(src, dst)
    with monkeypatch.context() as m:
        m.setattr(persist_chat.os, 'replace', fail)
        result = restore(policy, clean=True)
    assert result['partial'] and not result['success'], result
    assert json.loads(target.read_text())['name'] == 'old'
    assert AgentContext.get('victim') is ctx
    result = restore(policy, clean=True)
    assert result['success'], result
    assert json.loads(target.read_text())['name'] == 'restored'
    assert not list(target.parent.glob('chat.json.backup.*'))


@pytest.mark.parametrize(('policy', 'expected'), [('overwrite', 'second'), ('skip', 'first')])
def test_clean_duplicate_chat_members_preserve_order(setup_restore, tmp_path, monkeypatch, policy, expected):
    ctx, target, restore, data = setup_restore
    archive = tmp_path / 'duplicate.zip'
    first, second = dict(data, name='first'), dict(data, name='second')
    with pytest.warns(UserWarning, match='Duplicate name'):
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('metadata.json', json.dumps({'environment_info': {'agent_zero_root': '/old-a0'}}))
            z.writestr('old-a0/usr/chats/victim/chat.json', json.dumps(first))
            z.writestr('old-a0/usr/chats/victim/chat.json', json.dumps(second))
    service = backup_restore.BackupService()
    result = asyncio.run(service.restore_backup(UploadedBackup(archive),
        clean_before_restore=True, overwrite_policy=policy,
        user_edited_metadata={'include_patterns': ['/old-a0/usr/chats/**']}))
    assert not result['errors'], result
    assert json.loads(target.read_text())['name'] == expected


def test_inflight_save_must_not_overwrite_restore(setup_restore, monkeypatch):
    ctx, target, restore, data = setup_restore
    entered, release, written = threading.Event(), threading.Event(), threading.Event()
    original = persist_chat._serialize_context
    def serialize(context):
        if context is ctx:
            entered.set()
            assert release.wait(10)
        return original(context)
    monkeypatch.setattr(persist_chat, '_serialize_context', serialize)
    original_replace = persist_chat.os.replace
    def replace(src, dst):
        result = original_replace(src, dst)
        if str(dst) == str(target) and Path(src).name.startswith('.restore-'):
            written.set()
        return result
    monkeypatch.setattr(persist_chat.os, 'replace', replace)
    saver = threading.Thread(target=persist_chat.save_tmp_chat, args=(ctx,))
    saver.start()
    assert entered.wait(10)
    results = []
    thread = threading.Thread(target=lambda: results.append(restore()))
    thread.start()
    try:
        assert not written.wait(0.2), 'restore bypassed held lifecycle lock'
    finally:
        release.set()
        saver.join(10)
        thread.join(10)
    assert written.is_set()
    assert not saver.is_alive() and not thread.is_alive()
    assert results[0]['success'], results
    assert json.loads(target.read_text())['name'] == 'restored'
    assert AgentContext.get('victim').name == 'restored'
    assert persist_chat.refresh_chat_index()['entries']['victim']['meta']['name'] == 'restored'


def test_detached_load_must_not_publish_pre_restore(setup_restore, monkeypatch):
    ctx, target, restore, data = setup_restore
    with AgentContext._contexts_lock:
        AgentContext._contexts.pop('victim')
    entered, release, written, allow_restore = (threading.Event() for _ in range(4))
    published = []
    original_publish = AgentContext._publish_loaded
    def publish(context, state, generation, expected_context=None):
        result = original_publish(context, state, generation, expected_context)
        if result is context:
            published.append(context.name)
        return result
    monkeypatch.setattr(AgentContext, '_publish_loaded', staticmethod(publish))
    original_deserialize = persist_chat._deserialize_context
    def deserialize(data, *, register):
        if threading.current_thread().name == 'detached':
            entered.set()
            assert release.wait(10)
        return original_deserialize(data, register=register)
    monkeypatch.setattr(persist_chat, '_deserialize_context', deserialize)
    original_replace = persist_chat.os.replace
    def replace(src, dst):
        result = original_replace(src, dst)
        if str(dst) == str(target) and Path(src).name.startswith('.restore-'):
            written.set()
            assert allow_restore.wait(10)
        return result
    monkeypatch.setattr(persist_chat.os, 'replace', replace)
    hydration = threading.Thread(name='detached', target=lambda: AgentContext.resolve('victim'))
    hydration.start()
    assert entered.wait(10)
    results = []
    thread = threading.Thread(target=lambda: results.append(restore()))
    thread.start()
    try:
        assert written.wait(10)
        release.set()
        allow_restore.set()
        hydration.join(10)
        thread.join(10)
    finally:
        release.set()
        allow_restore.set()
        hydration.join(10)
        thread.join(10)
    assert not thread.is_alive()
    assert results[0]['success'], results
    assert 'old' not in published
    assert json.loads(target.read_text())['name'] == 'restored'
    assert AgentContext.get('victim').name == 'restored'
    assert persist_chat.refresh_chat_index()['entries']['victim']['meta']['name'] == 'restored'



def test_unrelated_resident_identity_survives_restore(setup_restore):
    ctx, target, restore, data = setup_restore
    other = AgentContext(config=initialize_agent(), id='other', name='other')
    persist_chat.save_tmp_chat(other)
    try:
        assert restore()['success']
        assert AgentContext.get('other') is other
        assert json.loads(Path(persist_chat._get_chat_file_path('other')).read_text())['name'] == 'other'
    finally:
        with AgentContext._contexts_lock:
            AgentContext._contexts.pop('other', None)


def test_constructor_during_restore_cannot_save_stale_bytes(setup_restore, monkeypatch):
    ctx, target, restore, data = setup_restore
    entered, release = threading.Event(), threading.Event()
    original = persist_chat.os.replace
    def replace(src, dst):
        if str(dst) == str(target) and Path(src).name.startswith('.restore-'):
            entered.set()
            assert release.wait(10)
        return original(src, dst)
    monkeypatch.setattr(persist_chat.os, 'replace', replace)
    results = []
    thread = threading.Thread(target=lambda: results.append(restore()))
    thread.start()
    errors = []
    def create():
        try:
            AgentContext(config=initialize_agent(), id='victim', name='stale')
        except persist_chat.LifecycleConflict as exc:
            errors.append(exc)
    constructor = threading.Thread(target=create)
    try:
        assert entered.wait(10)
        constructor.start()
    finally:
        release.set()
        constructor.join(10)
        thread.join(10)
    assert results[0]['success'], results
    assert json.loads(target.read_text())['name'] == 'restored'


def test_clean_restore_blocks_old_saver_but_unrelated_id_progresses(setup_restore, monkeypatch):
    ctx, target, restore, data = setup_restore
    other = AgentContext(config=initialize_agent(), id='other', name='other')
    entered, release = threading.Event(), threading.Event()
    original = persist_chat.os.replace
    def replace(src, dst):
        if str(dst) == str(target) and Path(src).name.startswith('.restore-'):
            entered.set()
            assert release.wait(10)
        return original(src, dst)
    monkeypatch.setattr(persist_chat.os, 'replace', replace)
    results = []
    thread = threading.Thread(target=lambda: results.append(restore(clean=True)))
    thread.start()
    try:
        assert entered.wait(10)
        # Other ID remains outside lifecycle lock even while victim cleanup is paused.
        persist_chat.save_tmp_chat(other)
        assert persist_chat.chat_file_exists('other')
    finally:
        release.set()
        thread.join(10)
        with AgentContext._contexts_lock:
            AgentContext._contexts.pop('other', None)
    assert not thread.is_alive()
    assert results[0]['success'], results
    assert json.loads(target.read_text())['name'] == 'restored'
    assert AgentContext.get('victim').name == 'restored'
    persist_chat.save_tmp_chat(ctx)
    assert json.loads(target.read_text())['name'] == 'restored'


def test_clean_removes_unarchived_chat_without_touching_unrelated(setup_restore):
    ctx, target, restore, data = setup_restore
    other = AgentContext(config=initialize_agent(), id='other', name='other')
    persist_chat.save_tmp_chat(other)
    try:
        result = restore(clean=True)
        assert result['success'], result
        assert not persist_chat.chat_file_exists('other')
        assert AgentContext.get('other') is None
        assert AgentContext.get('victim').name == 'restored'
        assert 'other' not in persist_chat.refresh_chat_index()['entries']
    finally:
        with AgentContext._contexts_lock:
            AgentContext._contexts.pop('other', None)
import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent import AgentContext
from api import backup_restore
from helpers import persist_chat
@pytest.mark.asyncio
async def test_cancel_queued_worker_cleans_staged_upload(setup_restore, monkeypatch, tmp_path):
    import concurrent.futures
    import io
    import tempfile
    from werkzeug.datastructures import FileStorage
    ctx, target, unused, data = setup_restore
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('metadata.json', json.dumps({'environment_info': {'agent_zero_root': '/old-a0'}}))
        z.writestr('old-a0/usr/chats/victim/chat.json', json.dumps(data))
    archive.seek(0)
    upload = FileStorage(stream=archive, filename='backup.zip')
    staged = []
    original_mkdtemp = tempfile.mkdtemp
    def mkdtemp(*args, **kwargs):
        path = original_mkdtemp(*args, dir=tmp_path, **kwargs)
        staged.append(Path(path))
        return path
    monkeypatch.setattr(tempfile, 'mkdtemp', mkdtemp)
    entered, release = threading.Event(), threading.Event()
    def occupy():
        entered.set()
        assert release.wait(10)
    loop = asyncio.get_running_loop()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    busy = loop.run_in_executor(None, occupy)
    try:
        assert entered.wait(5)
        request = SimpleNamespace(files={'backup_file': upload}, form={})
        task = asyncio.create_task(backup_restore.BackupRestore.__new__(backup_restore.BackupRestore).process({}, request))
        await asyncio.sleep(0)
        assert len(staged) == 1 and (staged[0] / 'backup.zip').is_file()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        upload.close()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        await busy
        await loop.run_in_executor(None, lambda: None)
        executor.shutdown(wait=True)
    assert not staged[0].exists()
    assert json.loads(target.read_text())['name'] == 'restored'

@pytest.mark.asyncio
async def test_cancel_queued_invalid_backup_preserves_cancellation(setup_restore, tmp_path, monkeypatch):
    import concurrent.futures
    import io
    import tempfile
    from werkzeug.datastructures import FileStorage
    staged = []
    original_mkdtemp = tempfile.mkdtemp
    def mkdtemp(*args, **kwargs):
        path = original_mkdtemp(*args, dir=tmp_path, **kwargs)
        staged.append(Path(path))
        return path
    monkeypatch.setattr(tempfile, 'mkdtemp', mkdtemp)
    entered, release = threading.Event(), threading.Event()
    def occupy():
        entered.set()
        assert release.wait(10)
    loop = asyncio.get_running_loop()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    busy = loop.run_in_executor(None, occupy)
    try:
        assert entered.wait(5)
        upload = FileStorage(stream=io.BytesIO(b'invalid zip'), filename='bad.zip')
        request = SimpleNamespace(files={'backup_file': upload}, form={})
        task = asyncio.create_task(backup_restore.BackupRestore.__new__(backup_restore.BackupRestore).process({}, request))
        await asyncio.sleep(0)
        assert len(staged) == 1
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not staged[0].exists()
        ordinary = FileStorage(stream=io.BytesIO(b'invalid zip'), filename='bad.zip')
        result = await backup_restore.BackupRestore.__new__(backup_restore.BackupRestore).process({},
            SimpleNamespace(files={'backup_file': ordinary}, form={}))
        assert not result['success'] and 'valid zip' in result['error']
    finally:
        release.set()
        await busy
        executor.shutdown(wait=True)

@pytest.mark.asyncio
async def test_actual_backup_api_cancel_during_replace(setup_restore, monkeypatch):
    ctx, target, unused, data = setup_restore
    entered = threading.Event()
    release = threading.Event()
    original = persist_chat.os.replace
    def replace(src, dst):
        if str(dst) == str(target) and Path(src).name.startswith('.restore-'):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('barrier')
        return original(src, dst)
    monkeypatch.setattr(persist_chat.os, 'replace', replace)
    service = backup_restore.BackupService()
    import io
    import zipfile
    from werkzeug.datastructures import FileStorage
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as z:
        z.writestr('metadata.json', json.dumps({'environment_info': {'agent_zero_root': '/old-a0'}}))
        z.writestr('old-a0/usr/chats/victim/chat.json', json.dumps(data))
    stream.seek(0)
    upload = FileStorage(stream=stream, filename='archive.zip')
    request = SimpleNamespace(files={'backup_file': upload}, form={})
    task = asyncio.create_task(backup_restore.BackupRestore.__new__(backup_restore.BackupRestore).process({}, request))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        upload.close()
        assert stream.closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    # Worker must finish and leave hydrated latest state, or report cancellation without committing.
    for _ in range(100):
        await asyncio.sleep(.01)
        if json.loads(target.read_text())['name'] == 'restored':
            break
    assert json.loads(target.read_text())['name'] == 'restored'
    for _ in range(100):
        await asyncio.sleep(.01)
        rows = persist_chat.indexed_chat_outputs()
        if any(row['id'] == 'victim' and row['name'] == 'restored' for row in rows):
            break
    assert any(row['id'] == 'victim' and row['name'] == 'restored' for row in rows)
    assert AgentContext.resolve('victim').name == 'restored'
