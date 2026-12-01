"""Regression tests for Pass 24 fixes:
1. helpers/network.py is_loopback_address handles IPv6 disabled / socket.gaierror gracefully.
2. helpers/system_packages.py run_runtime_apt handles missing freedesktop_os_release safely.
3. helpers/turn_metrics.py ensures mkdir is called on custom A0_TURN_METRICS_FILE override path.
4. helpers/file_archives.py normalize_paths handles None, str, and list safely.
5. helpers/file_archives.py resolve_archive_path validates path is non-empty str.
6. helpers/file_transfers.py write_stream_atomic falls back to os.replace when os.link is not supported.
7. helpers/timed_input.py timeout_input catches EOFError.
8. helpers/turn_journal.py compact uses safe temporary file.
"""

from unittest.mock import patch, MagicMock
from pathlib import Path
import socket
import pytest


def test_is_loopback_address_with_ipv6_disabled():
    from helpers.network import is_loopback_address

    def mock_gai(host, port, family, socktype):
        if family == socket.AF_INET:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        raise socket.gaierror(-9, "Address family not supported")

    with patch("socket.getaddrinfo", side_effect=mock_gai):
        assert is_loopback_address("localhost") is True

    def mock_gai_fail(host, port, family, socktype):
        raise socket.gaierror(-2, "Name or service not known")

    with patch("socket.getaddrinfo", side_effect=mock_gai_fail):
        assert is_loopback_address("unknown.domain") is False


def test_system_packages_missing_os_release(monkeypatch):
    import platform
    from helpers import system_packages

    monkeypatch.setattr(platform, "freedesktop_os_release", MagicMock(side_effect=OSError("No such file")))
    # Should not raise OSError
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        res = system_packages.run_runtime_apt(["apt-get", "check"], timeout=10)
        assert res.returncode == 0


def test_turn_metrics_mkdir_on_override_path(tmp_path, monkeypatch):
    from helpers.turn_metrics import TurnMetrics
    custom_metrics_dir = tmp_path / "deep" / "nested" / "metrics"
    custom_metrics_file = custom_metrics_dir / "turns.jsonl"

    monkeypatch.setenv("A0_TURN_METRICS", "1")
    monkeypatch.setenv("A0_TURN_METRICS_FILE", str(custom_metrics_file))

    tm = TurnMetrics("test_ctx_metrics", model="gpt-4")
    tm.end(status="ok")

    assert custom_metrics_file.exists()
    assert "test_ctx_metrics" in custom_metrics_file.read_text(encoding="utf-8")


def test_file_archives_normalize_paths_robustness():
    from helpers.file_archives import normalize_paths, resolve_archive_path

    assert normalize_paths(None) == []
    assert normalize_paths("foo/bar") == ["/foo/bar"]
    assert normalize_paths(["/a", "/b", "/a"]) == ["/a", "/b"]

    with pytest.raises(ValueError, match="Archive path is required"):
        resolve_archive_path("")

    with pytest.raises(ValueError, match="Archive path is required"):
        resolve_archive_path(None)


def test_write_stream_atomic_fallback_to_replace(tmp_path, monkeypatch):
    import io
    import os
    from helpers.file_transfers import write_stream_atomic

    target = tmp_path / "target.txt"
    # Simulate filesystem that fails on os.link (e.g. cross-device or unsupported)
    def mock_link(src, dst):
        raise OSError("Operation not permitted")

    monkeypatch.setattr(os, "link", mock_link)

    receipt = write_stream_atomic(io.BytesIO(b"hello world"), target)
    assert receipt["size"] == 11
    assert target.exists()
    assert target.read_text() == "hello world"


def test_timed_input_catches_eof(monkeypatch):
    import helpers.timed_input as ti

    monkeypatch.setattr(ti, "inputimeout", MagicMock(side_effect=EOFError("End of file")))
    assert ti.timeout_input("prompt: ") == ""
