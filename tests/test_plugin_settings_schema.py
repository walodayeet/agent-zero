"""Tests for ``helpers.plugin_settings_schema``."""

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import plugin_settings_schema as pss


SCHEMA = [
    {"id": "api_key", "title": "API key", "type": "secret"},
    {"id": "enabled", "title": "Enabled", "type": "boolean", "default": False},
    {"id": "mode", "title": "Mode", "type": "select", "options": ["fast", "thorough"]},
    {"id": "timeout", "title": "Timeout", "type": "number", "min": 1, "max": 120, "default": 30},
    {"id": "note", "title": "Note", "type": "textarea"},
    {"id": "label", "title": "Label", "type": "text", "required": True},
]


# ---------------------------------------------------------------- validate


def test_validate_accepts_well_formed_schema():
    assert pss.validate(SCHEMA) == []


def test_validate_rejects_non_list_schema():
    assert pss.validate({"id": "x"}) == ["settings_schema must be a list of field definitions"]
    assert pss.validate("nope") == ["settings_schema must be a list of field definitions"]


def test_validate_reports_non_dict_entries():
    errors = pss.validate(["api_key"])
    assert any("must be a dict" in error for error in errors)


def test_validate_reports_missing_id_and_type():
    errors = pss.validate([{}, {"id": "x"}, {"type": "text"}])
    assert "field 0: missing id" in errors
    assert "field 0: missing type" in errors
    assert any("missing type" in error for error in errors)
    assert any("missing id" in error for error in errors)


def test_validate_reports_unknown_type():
    errors = pss.validate([{"id": "x", "type": "date"}])
    assert len(errors) == 1
    assert "unknown type 'date'" in errors[0]


def test_validate_reports_duplicate_ids():
    errors = pss.validate(
        [{"id": "x", "type": "text"}, {"id": "x", "type": "number"}]
    )
    assert errors == ["duplicate id: x"]


def test_validate_requires_options_for_select():
    assert pss.validate([{"id": "m", "type": "select"}])[0].endswith(
        "select requires non-empty options"
    )
    assert pss.validate([{"id": "m", "type": "select", "options": []}])[0].endswith(
        "select requires non-empty options"
    )
    assert pss.validate(
        [{"id": "m", "type": "select", "options": [{"value": "a", "label": "A"}]}]
    ) == []


def test_validate_reports_invalid_default():
    errors = pss.validate([{"id": "age", "type": "number", "default": "old"}])
    assert errors and "invalid default" in errors[0]


def test_validate_reports_bad_bounds():
    errors = pss.validate([{"id": "n", "type": "number", "min": 10, "max": 1}])
    assert errors == ["field n: min is greater than max"]

    errors = pss.validate([{"id": "n", "type": "number", "min": "1"}])
    assert errors == ["field n: min must be a number"]


# ---------------------------------------------------------------- coerce


def test_coerce_parses_booleans_from_web_payloads():
    schema = [{"id": "enabled", "type": "boolean"}]
    for raw in (True, "true", "TRUE", "1", "yes", "on", 1):
        assert pss.coerce(schema, {"enabled": raw}) == ({"enabled": True}, [])
    for raw in (False, "false", "0", "no", "off", 0):
        assert pss.coerce(schema, {"enabled": raw}) == ({"enabled": False}, [])


def test_coerce_rejects_invalid_boolean():
    values, errors = pss.coerce([{"id": "enabled", "type": "boolean"}], {"enabled": "maybe"})
    assert values == {}
    assert errors == ["enabled: must be a boolean"]


def test_coerce_numbers_and_clamps_to_bounds():
    schema = [{"id": "timeout", "type": "number", "min": 1, "max": 120}]
    assert pss.coerce(schema, {"timeout": "42"}) == ({"timeout": 42}, [])
    assert pss.coerce(schema, {"timeout": "7.5"}) == ({"timeout": 7.5}, [])
    assert pss.coerce(schema, {"timeout": 0}) == ({"timeout": 1}, [])
    assert pss.coerce(schema, {"timeout": 999}) == ({"timeout": 120}, [])


def test_coerce_rejects_invalid_number():
    values, errors = pss.coerce([{"id": "timeout", "type": "number"}], {"timeout": "soon"})
    assert values == {}
    assert errors == ["timeout: must be a number"]


def test_coerce_stringifies_text_fields():
    schema = [{"id": "label", "type": "text"}]
    assert pss.coerce(schema, {"label": 42}) == ({"label": "42"}, [])


def test_coerce_applies_defaults_and_flags_required():
    values, errors = pss.coerce(
        [
            {"id": "mode", "type": "select", "options": ["fast", "slow"], "default": "fast"},
            {"id": "label", "type": "text", "required": True},
        ],
        {},
    )
    assert values == {"mode": "fast"}
    assert errors == ["label is required"]


def test_coerce_validates_select_options():
    schema = [{"id": "mode", "type": "select", "options": ["fast", "slow"]}]
    assert pss.coerce(schema, {"mode": "slow"}) == ({"mode": "slow"}, [])
    values, errors = pss.coerce(schema, {"mode": "turbo"})
    assert values == {}
    assert errors == ["mode: must be one of: fast, slow"]


def test_coerce_keeps_unknown_keys_and_does_not_mutate_input():
    schema = [{"id": "label", "type": "text"}]
    provided = {"label": "a", "legacy": {"nested": 1}}
    values, errors = pss.coerce(schema, provided)
    assert values == {"label": "a", "legacy": {"nested": 1}}
    assert errors == []
    assert provided == {"label": "a", "legacy": {"nested": 1}}


# ---------------------------------------------------------------- masking


def test_mask_values_hides_secrets():
    values = {"api_key": "sk-live-123", "token": "", "label": "visible"}
    masked = pss.mask_values(
        SCHEMA + [{"id": "token", "type": "secret"}], values
    )
    assert masked["api_key"] == "***"
    assert masked["token"] == ""
    assert masked["label"] == "visible"
    assert "sk-live-123" not in str(masked)


def test_mask_values_keeps_undeclared_keys():
    masked = pss.mask_values([{"id": "api_key", "type": "secret"}], {"other": 1})
    assert masked == {"other": 1}


# ---------------------------------------------------------------- render


def test_render_config_html_contract():
    document = pss.render_config_html(SCHEMA, "demo_plugin")

    assert '<script type="module">' in document
    assert 'import { store } from "/components/plugins/plugin-settings-store.js";' in document
    assert "<title>Demo Plugin</title>" in document

    assert 'type="text" x-model="config.label"' in document
    assert 'type="password"' in document
    assert 'x-model="config.api_key"' in document
    assert 'type="checkbox" x-model="config.enabled"' in document
    assert '<label class="toggle">' in document
    assert '<textarea rows="4" x-model="config.note"></textarea>' in document
    assert '<select x-model="config.mode">' in document
    assert '<option value="fast">fast</option>' in document
    assert '<option value="thorough">thorough</option>' in document
    assert 'min="1"' in document and 'max="120"' in document


def test_render_config_html_uses_field_classes():
    document = pss.render_config_html(SCHEMA, "demo_plugin")
    for css_class in ("field", "field-label", "field-title", "field-description", "field-control"):
        assert f'class="{css_class}"' in document


def test_render_config_html_escapes_untrusted_text():
    document = pss.render_config_html(
        [
            {
                "id": "label",
                "title": '<script>alert("x")</script>',
                "type": "text",
                "description": "<b>hi</b>",
            }
        ],
        "demo",
    )
    assert "<script>alert" not in document
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in document
    assert "&lt;b&gt;hi&lt;/b&gt;" in document


def test_render_config_html_with_empty_schema():
    document = pss.render_config_html([], "demo")
    assert "<div x-data>" in document
    assert "no configurable settings" in document


# ---------------------------------------------------------------- write


def test_write_config_html_creates_webui_file(tmp_path):
    plugin_dir = tmp_path / "demo_plugin"
    path = pss.write_config_html(plugin_dir, SCHEMA, overwrite=False)

    written = Path(path)
    assert written == plugin_dir / "webui" / "config.html"
    assert written.is_file()
    assert 'x-model="config.api_key"' in written.read_text(encoding="utf-8")


def test_write_config_html_refuses_to_overwrite(tmp_path):
    plugin_dir = tmp_path / "demo_plugin"
    pss.write_config_html(plugin_dir, SCHEMA)

    with pytest.raises(FileExistsError):
        pss.write_config_html(plugin_dir, SCHEMA)


def test_write_config_html_overwrites_when_allowed(tmp_path):
    plugin_dir = tmp_path / "demo_plugin"
    target = Path(pss.write_config_html(plugin_dir, SCHEMA))

    replacement = [{"id": "label2", "title": "Label 2", "type": "text"}]
    path = pss.write_config_html(plugin_dir, replacement, overwrite=True)

    assert Path(path) == target
    assert 'x-model="config.label2"' in target.read_text(encoding="utf-8")


def test_write_config_html_rejects_invalid_schema(tmp_path):
    plugin_dir = tmp_path / "demo_plugin"
    with pytest.raises(ValueError):
        pss.write_config_html(plugin_dir, [{"id": "x", "type": "bogus"}])
    assert not (plugin_dir / "webui" / "config.html").exists()
