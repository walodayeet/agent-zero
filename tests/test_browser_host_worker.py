import asyncio
import hashlib
from pathlib import Path
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from plugins._browser.helpers import sandbox as browser_sandbox
from plugins._browser.sandbox import runtime as browser_runtime


def test_native_chromium_discovery_uses_installed_browser_or_newest_usable_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(browser_sandbox.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "chromium" else None)
    assert browser_sandbox._local_chromium_executable() == "/usr/bin/chromium"

    monkeypatch.setattr(browser_sandbox.shutil, "which", lambda _name: None)
    for revision, mode in ((99, 0o700), (100, 0o700), (101, 0o600)):
        executable = tmp_path / f"chromium-{revision}" / "chrome-linux64" / "chrome"
        executable.parent.mkdir(parents=True)
        executable.touch(mode=mode)
    assert browser_sandbox._local_chromium_executable() == str(tmp_path / "chromium-100/chrome-linux64/chrome")

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "0")
    with pytest.raises(browser_sandbox.RepairableException, match="Native Browser requires Chromium"):
        browser_sandbox._local_chromium_executable()


@pytest.mark.asyncio
async def test_host_runtime_uses_existing_profile_and_executable_without_profile_mutations(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    prefs = profile / "Default" / "Preferences"
    prefs.parent.mkdir()
    prefs.write_text('{"download":{"default_directory":"keep"}}')
    before = (prefs.stat().st_size, prefs.stat().st_mtime_ns, hashlib.sha256(prefs.read_bytes()).digest())
    executable = tmp_path / "chromium"
    executable.write_text("fake executable")
    core = browser_runtime._BrowserRuntimeCore("host-test", profile=str(profile),
        downloads=str(tmp_path / "downloads"), host_mode=True, executable_path=str(executable),
        launch_config={"args": [], "proxy": None}, config={"xvfb_display": True})
    monkeypatch.setattr(core, "_has_restorable_tabs", lambda: False)
    captured = {}

    class FakeContext:
        pages = []
        def on(self, *_args):
            pass
        async def close(self):
            pass

    async def launch(path, args, *, env, proxy):
        captured.update(path=path, args=args, env=env, proxy=proxy)
        return FakeContext()

    monkeypatch.setattr(browser_runtime.CDPContext, "launch", launch)
    monkeypatch.setattr(core.interactive_view, "ensure_display", lambda: pytest.fail("host mode must not start Xvfb"))
    monkeypatch.setattr(core, "_register_page", lambda *_args: None)
    monkeypatch.setattr(core, "_fit_browser_window", lambda *_args: None)
    await core._start()
    assert captured["path"] == str(executable)
    assert captured["env"] is None
    assert f"--user-data-dir={profile}" in captured["args"]
    after = (prefs.stat().st_size, prefs.stat().st_mtime_ns, hashlib.sha256(prefs.read_bytes()).digest())
    assert after == before
    await core.close()


def test_connection_overrides_isolate_profile_and_download_paths(tmp_path):
    profile, downloads = tmp_path / "profile", tmp_path / "downloads"
    connection = browser_sandbox.BrowserConnection("host-test", profile_override=profile,
                                                   downloads_override=downloads)
    assert connection.profile == profile
    assert connection.downloads == downloads


def test_close_delete_profile_preserves_overridden_profile(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    marker = profile / "keep"
    marker.write_text("preserve")
    connection = browser_sandbox.BrowserConnection("host-test", profile_override=profile,
                                                   downloads_override=tmp_path / "downloads")
    asyncio.run(connection.close(delete_profile=True))
    assert marker.read_text() == "preserve"


@pytest.mark.asyncio
async def test_local_worker_stop_terminates_and_reaps_async_process():
    worker = browser_sandbox.LocalBrowserWorker()

    class FakeProcess:
        returncode = None
        terminated = False
        async def wait(self):
            self.returncode = 0
            return 0
        def terminate(self):
            self.terminated = True
        def kill(self):
            raise AssertionError("unexpected kill")

    process = worker.process = FakeProcess()
    await worker.stop()
    assert process.terminated
    assert process.returncode == 0
    assert worker.process is None
    assert worker.status()["state"] == "idle"


@pytest.mark.asyncio
async def test_local_worker_stop_kills_after_wait_timeout():
    worker = browser_sandbox.LocalBrowserWorker()

    class FakeProcess:
        returncode = None
        killed = False
        async def wait(self):
            if not self.killed:
                await asyncio.Future()
            self.returncode = -9
            return -9
        def terminate(self):
            pass
        def kill(self):
            self.killed = True

    process = worker.process = FakeProcess()
    await worker.stop()
    assert process.killed
    assert process.returncode == -9
    assert worker.process is None
