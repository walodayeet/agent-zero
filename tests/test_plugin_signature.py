"""Plugin integrity digests plus Ed25519 sign/verify against trusted keys."""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files, plugin_signature as sig


@pytest.fixture()
def plugin_dir(tmp_path):
    root = tmp_path / "demo_plugin"
    (root / "tools").mkdir(parents=True)
    (root / "plugin.yaml").write_text("name: demo_plugin\nversion: '1.0'\n", encoding="utf-8")
    (root / "tools" / "run.py").write_text("print('hi')\n", encoding="utf-8")
    return root


@pytest.fixture()
def key_store(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    return tmp_path / "usr" / "state" / "plugin_keys.json"


def test_compute_integrity_is_deterministic(plugin_dir):
    first = sig.compute_integrity(plugin_dir)
    second = sig.compute_integrity(plugin_dir)
    assert first == second
    assert len(first) == 64


def test_compute_integrity_tracks_content(plugin_dir):
    before = sig.compute_integrity(plugin_dir)
    (plugin_dir / "tools" / "run.py").write_text("print('changed')\n", encoding="utf-8")
    assert sig.compute_integrity(plugin_dir) != before

    renamed = sig.compute_integrity(plugin_dir)
    (plugin_dir / "tools" / "run.py").rename(plugin_dir / "tools" / "other.py")
    assert sig.compute_integrity(plugin_dir) != renamed


def test_compute_integrity_ignores_build_junk(plugin_dir):
    before = sig.compute_integrity(plugin_dir)
    cache = plugin_dir / "__pycache__"
    cache.mkdir()
    (cache / "run.cpython-312.pyc").write_bytes(b"junk")
    (plugin_dir / "tools" / "run.pyc").write_bytes(b"junk")
    node = plugin_dir / "node_modules" / "pkg"
    node.mkdir(parents=True)
    (node / "index.js").write_text("module.exports = 1\n", encoding="utf-8")
    assert sig.compute_integrity(plugin_dir) == before


def test_sign_and_verify_roundtrip(plugin_dir, key_store):
    private_pem, public_pem = sig.generate_keypair()
    path = sig.sign_plugin(plugin_dir, private_pem)

    assert Path(path) == plugin_dir / "plugin.sig"
    envelope = json.loads(Path(path).read_text(encoding="utf-8"))
    assert envelope["algorithm"] == "ed25519"
    assert envelope["integrity"] == sig.compute_integrity(plugin_dir)
    assert envelope["key_fingerprint"] == sig.key_fingerprint(public_pem)

    result = sig.verify_plugin(plugin_dir, public_pem)
    assert result == {
        "ok": True,
        "integrity_match": True,
        "signature_valid": True,
        "reason": "ok",
    }
    # the signature file itself never participates in the digest
    assert envelope["integrity"] == sig.compute_integrity(plugin_dir)


def test_signature_ignored_by_integrity(plugin_dir):
    before = sig.compute_integrity(plugin_dir)
    private_pem, _ = sig.generate_keypair()
    sig.sign_plugin(plugin_dir, private_pem)
    assert sig.compute_integrity(plugin_dir) == before


def test_verify_detects_tampering(plugin_dir):
    private_pem, public_pem = sig.generate_keypair()
    sig.sign_plugin(plugin_dir, private_pem)
    (plugin_dir / "tools" / "run.py").write_text("print('evil')\n", encoding="utf-8")

    result = sig.verify_plugin(plugin_dir, public_pem)
    assert result["ok"] is False
    assert result["integrity_match"] is False
    assert result["reason"] == "integrity_mismatch"


def test_verify_rejects_untrusted_key(plugin_dir):
    private_pem, _ = sig.generate_keypair()
    _, other_public = sig.generate_keypair()
    sig.sign_plugin(plugin_dir, private_pem)

    result = sig.verify_plugin(plugin_dir, other_public)
    assert result["ok"] is False
    assert result["integrity_match"] is True
    assert result["signature_valid"] is False
    assert result["reason"] == "invalid_signature"


def test_verify_unsigned_plugin(plugin_dir, key_store):
    _, public_pem = sig.generate_keypair()
    result = sig.verify_plugin(plugin_dir, public_pem)
    assert result == {
        "ok": False,
        "integrity_match": False,
        "signature_valid": False,
        "reason": "unsigned",
    }
    trusted = sig.verify_with_trusted(plugin_dir)
    assert trusted["ok"] is False
    assert trusted["reason"] == "unsigned"
    assert trusted["key"] == ""


def test_trusted_key_store_roundtrip(key_store):
    private_pem, public_pem = sig.generate_keypair()
    sig.add_trusted_key("release", public_pem)

    assert sig.load_trusted_keys() == [public_pem]
    entries = sig.load_trusted_key_entries()
    assert entries[0]["name"] == "release"
    assert entries[0]["added_at"]

    assert sig.remove_trusted_key("release") is True
    assert sig.load_trusted_keys() == []
    assert sig.remove_trusted_key("release") is False


def test_add_trusted_key_rejects_non_ed25519(key_store):
    with pytest.raises(ValueError):
        sig.add_trusted_key("bogus", b"not a pem")


def test_verify_with_trusted_finds_matching_key(plugin_dir, key_store):
    private_pem, public_pem = sig.generate_keypair()
    other_private, other_public = sig.generate_keypair()
    sig.sign_plugin(plugin_dir, private_pem)

    sig.add_trusted_key("old", other_public)
    sig.add_trusted_key("release", public_pem)

    result = sig.verify_with_trusted(plugin_dir)
    assert result["ok"] is True
    assert result["key"] == "release"


def test_verify_with_trusted_reports_unknown_key(plugin_dir, key_store):
    private_pem, _ = sig.generate_keypair()
    _, other_public = sig.generate_keypair()
    sig.sign_plugin(plugin_dir, private_pem)
    sig.add_trusted_key("unrelated", other_public)

    result = sig.verify_with_trusted(plugin_dir)
    assert result["ok"] is False
    assert result["signature_valid"] is False
    assert result["reason"] == "unknown_key"
    assert result["key"] == ""


def test_verify_with_trusted_without_keys(plugin_dir, key_store):
    private_pem, _ = sig.generate_keypair()
    sig.sign_plugin(plugin_dir, private_pem)
    result = sig.verify_with_trusted(plugin_dir)
    assert result["ok"] is False
    assert result["reason"] == "no_trusted_keys"
