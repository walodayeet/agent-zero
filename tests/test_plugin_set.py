"""Plugin set lockfile export, diff and signature verification."""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files, plugin_set, plugin_signature, plugins


def write_plugin(root: Path, name: str, version: str = "1.0", **manifest) -> Path:
    plugin_dir = root / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    lines = [f"name: {name}", f"version: '{version}'"]
    for key, value in manifest.items():
        if isinstance(value, list):
            lines.append(f"{key}:")
            lines.extend(f"  - {item}" for item in value)
        else:
            lines.append(f"{key}: {value}")
    (plugin_dir / "plugin.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (plugin_dir / "hooks.py").write_text("# hooks\n", encoding="utf-8")
    return plugin_dir


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    user_root = tmp_path / "usr" / "plugins"
    builtin_root = tmp_path / "plugins"
    user_root.mkdir(parents=True)
    builtin_root.mkdir(parents=True)

    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    monkeypatch.setattr(plugins, "get_plugin_roots", lambda name="": [str(user_root), str(builtin_root)])
    plugins.cache.clear(plugins.PLUGINS_LIST_CACHE_AREA)
    try:
        yield user_root
    finally:
        plugins.cache.clear(plugins.PLUGINS_LIST_CACHE_AREA)


@pytest.fixture()
def two_plugins(roots):
    write_plugin(roots, "alpha", "1.0", capabilities=["fs.write.any"], runtime="subprocess", surfaces=["api"])
    write_plugin(roots, "beta", "2.3")
    return roots


def test_export_load_roundtrip(two_plugins, tmp_path):
    lock = tmp_path / "lock" / "plugins.lock.json"
    exported = plugin_set.export_set(str(lock))

    assert lock.is_file()
    on_disk = json.loads(lock.read_text(encoding="utf-8"))
    assert on_disk == exported
    assert on_disk["version"] == 1
    assert set(on_disk["plugins"]) == {"alpha", "beta"}

    alpha = on_disk["plugins"]["alpha"]
    assert alpha["version"] == "1.0"
    assert alpha["capabilities"] == ["fs.write.any"]
    assert alpha["runtime"] == "subprocess"
    assert alpha["surfaces"] == ["api"]
    assert alpha["integrity"] == plugin_signature.compute_integrity(two_plugins / "alpha")
    assert alpha["enabled"] == "enabled"

    assert plugin_set.load_set(str(lock)) == exported
    diff = plugin_set.diff_set(str(lock))
    assert diff == {"added": [], "removed": [], "changed": []}


def test_export_uses_default_state_path(two_plugins, tmp_path):
    exported = plugin_set.export_set()
    expected = tmp_path / "usr" / "state" / "plugins.lock.json"
    assert expected.is_file()
    assert plugin_set.load_set() == exported


def test_diff_detects_version_change(two_plugins, tmp_path):
    lock = tmp_path / "plugins.lock.json"
    plugin_set.export_set(str(lock))

    write_plugin(two_plugins, "alpha", "1.1", capabilities=["fs.write.any"], runtime="subprocess", surfaces=["api"])

    diff = plugin_set.diff_set(str(lock))
    assert diff["added"] == []
    assert diff["removed"] == []
    assert [entry["name"] for entry in diff["changed"]] == ["alpha"]
    fields = diff["changed"][0]["fields"]
    assert fields["version"] == {"old": "1.0", "new": "1.1"}
    assert fields["integrity"]["old"] == plugin_set.load_set(str(lock))["plugins"]["alpha"]["integrity"]
    assert fields["integrity"]["new"] == plugin_signature.compute_integrity(two_plugins / "alpha")


def test_diff_detects_added_and_removed(two_plugins, tmp_path):
    lock = tmp_path / "plugins.lock.json"
    plugin_set.export_set(str(lock))

    import shutil

    shutil.rmtree(two_plugins / "beta")
    write_plugin(two_plugins, "gamma", "0.1")
    plugins.cache.clear(plugins.PLUGINS_LIST_CACHE_AREA)

    diff = plugin_set.diff_set(str(lock))
    assert diff["added"] == ["gamma"]
    assert diff["removed"] == ["beta"]
    assert diff["changed"] == []


def test_toggle_state_reads_config(two_plugins, tmp_path):
    (two_plugins / "beta" / "config.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
    (two_plugins / "alpha" / ".toggle-0").write_text("", encoding="utf-8")

    exported = plugin_set.export_set(str(tmp_path / "lock.json"))
    assert exported["plugins"]["beta"]["enabled"] == "disabled"
    assert exported["plugins"]["alpha"]["enabled"] == "disabled"


def test_export_fails_open_on_broken_manifest(two_plugins, tmp_path):
    broken = two_plugins / "broken"
    broken.mkdir()
    (broken / "plugin.yaml").write_text("name: [unclosed\n", encoding="utf-8")
    plugins.cache.clear(plugins.PLUGINS_LIST_CACHE_AREA)

    exported = plugin_set.export_set(str(tmp_path / "lock.json"))
    assert set(exported["plugins"]) == {"alpha", "beta"}
    assert "broken" in exported["errors"]


def test_verify_set_reports_unsigned(two_plugins, tmp_path):
    lock = tmp_path / "lock.json"
    plugin_set.export_set(str(lock))

    report = plugin_set.verify_set(str(lock))
    assert report["ok"] is False
    assert report["unsigned"] == ["alpha", "beta"]
    assert report["invalid"] == []
    assert report["missing"] == []
    assert report["plugins"]["alpha"]["reason"] == "unsigned"


def test_verify_set_accepts_trusted_signature(two_plugins, tmp_path, monkeypatch):
    lock = tmp_path / "lock.json"
    plugin_set.export_set(str(lock))

    private_pem, public_pem = plugin_signature.generate_keypair()
    plugin_signature.sign_plugin(two_plugins / "alpha", private_pem)
    plugin_signature.add_trusted_key("release", public_pem)

    report = plugin_set.verify_set(str(lock))
    assert report["plugins"]["alpha"]["ok"] is True
    assert report["plugins"]["alpha"]["key"] == "release"
    assert report["plugins"]["beta"]["reason"] == "unsigned"
    assert report["unsigned"] == ["beta"]
    assert report["ok"] is False


def test_verify_set_flags_missing_plugin(two_plugins, tmp_path):
    lock = tmp_path / "lock.json"
    plugin_set.export_set(str(lock))

    import shutil

    shutil.rmtree(two_plugins / "beta")
    plugins.cache.clear(plugins.PLUGINS_LIST_CACHE_AREA)

    report = plugin_set.verify_set(str(lock))
    assert report["missing"] == ["beta"]
    assert report["plugins"]["beta"]["reason"] == "missing"
