"""Prompt Enhance must not intercept sends unless explicitly enabled."""
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_store_defaults_disabled_and_awaits_settings():
    js = (PROJECT_ROOT / "usr" / "plugins" / "a0_prompt_enhance" / "webui" / "enhance-store.js").read_text(encoding="utf-8")
    assert "enabled: false" in js
    before = js.split("async beforeSend", 1)[1].split("const draft", 1)[0]
    assert "await this.init()" in before
    assert "auto: true" in js


def test_server_refuses_automatic_enhance_when_disabled():
    source = (PROJECT_ROOT / "usr" / "plugins" / "a0_prompt_enhance" / "api" / "enhance.py").read_text(encoding="utf-8")
    assert 'if auto and not bool(settings.get("enabled"))' in source
    assert "status=409" in source
