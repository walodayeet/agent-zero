import base64
from pathlib import Path
import re
import shutil
import subprocess

import pytest
from plugins._model_config.helpers import model_config


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read(*parts: str) -> str:
    return PROJECT_ROOT.joinpath(*parts).read_text(encoding="utf-8")


def test_preset_editor_exposes_extension_seams_and_styles():
    main_html = read("plugins", "_model_config", "webui", "main.html")

    # Extension breakpoints for utility-specific routing and general preset options
    assert '<x-extension id="model-preset-editor-utility-end"></x-extension>' in main_html
    assert '<x-extension id="model-preset-editor-options"></x-extension>' in main_html
    assert '<x-extension id="model-preset-editor-body-end"></x-extension>' in main_html

    # Layout styling allows extension and component wrappers to participate in grid/flex
    assert ".preset-editor-body > x-extension:empty" in main_html
    assert ".preset-model-section > x-extension:empty" in main_html
    assert "display: contents;" in main_html


def test_preset_store_exposes_selected_preset_context():
    store_js = read("plugins", "_model_config", "webui", "model-config-store.js")

    # Explicit store-level active preset context
    assert "presetEditor: null" in store_js
    assert "get selectedPreset()" in store_js
    assert "get activePreset()" in store_js
    assert "store.presetEditor = editor;" in store_js


def test_backend_save_presets_preserves_new_modifications_to_extras(tmp_path, monkeypatch):
    """Verify concrete save path: save_presets -> validate_presets -> _clean_preset_for_file
    preserves new modifications to utility_models, roles, and fallback, unlike
    update_preset_from_config which restores target[extra].
    """
    presets_file = tmp_path / "presets.yaml"
    monkeypatch.setattr(model_config, "_get_presets_path", lambda _proj=None: str(presets_file))
    monkeypatch.setattr(model_config, "PRESETS_CACHE_AREA", "test_cache_area")

    preset = {
        "name": "Default",
        "chat": {"provider": "openai", "name": "gpt-4o"},
        "utility": {"provider": "openai", "name": "gpt-4o-mini"},
        "embedding": {"provider": "openai", "name": "text-embedding-3-small"},
        "fallback": [{"provider": "anthropic", "name": "claude-3-5-sonnet"}],
        "roles": {"vision": {"provider": "openai", "name": "gpt-4o"}},
        "utility_models": {
            "judge": {"provider": "anthropic", "name": "claude-3-haiku"},
            "turn_digest": "Default",
        },
    }

    # Save modified presets
    model_config.save_presets([preset])
    loaded = model_config.get_presets()
    assert len(loaded) == 1
    assert loaded[0]["utility_models"]["judge"]["name"] == "claude-3-haiku"
    assert loaded[0]["utility_models"]["turn_digest"] == "Default"
    assert loaded[0]["roles"]["vision"]["name"] == "gpt-4o"
    assert loaded[0]["fallback"][0]["name"] == "claude-3-5-sonnet"


@pytest.mark.skipif(not shutil.which("node"), reason="node is required")
def test_preset_editor_lifecycle_and_additive_preservation_in_store():
    source = (PROJECT_ROOT / "plugins/_model_config/webui/model-config-store.js").read_text()
    source = re.sub(r"^import .*?;\n", "", source, flags=re.MULTILINE)
    source = """
const createStore = (_name, value) => value;
const apiKeysState = {}, apiKeysMethods = {}, switcherState = {}, switcherMethods = {};
""" + source
    module_url = "data:text/javascript;base64," + base64.b64encode(source.encode()).decode()

    script = r'''
import assert from 'node:assert/strict';
const { store } = await import(MODULE_URL);

let savedPresets = null;
let keySaves = 0;
store.persistAllDirtyApiKeys = async () => { keySaves++; };
store.saveGlobalPresets = async presets => {
  savedPresets = presets;
  return true;
};

// Seed store presets with existing additive fields
store.globalPresets = [
  {
    name: 'Default',
    chat: { provider: 'test', name: 'main-model' },
    utility: { provider: 'test', name: 'util-model' },
    embedding: { provider: 'test', name: 'embed-model' },
    fallback: [{ provider: 'test', name: 'fallback-model', api_key: 'custom-key', empty_str: '' }],
    roles: { custom_role: { provider: 'test', name: 'role-model', empty_obj: {} } },
    utility_models: { judge: { provider: 'test', name: 'judge-model' } },
  },
  {
    name: 'Research',
    chat: { provider: 'test', name: 'research-chat' },
    utility: { provider: 'test', name: 'research-util' },
  }
];

// 1. Editor creation and store.selectedPreset exposure
const editor = store.createPresetEditor('Default');
assert.equal(store.selectedPreset?.name, 'Default');
assert.equal(store.activePreset?.name, 'Default');
assert.equal(store.presetEditor, editor);

// 2. Existing additive fields are deep-equal preserved without destructive normalization
assert.deepEqual(store.selectedPreset.fallback, store.globalPresets[0].fallback);
assert.deepEqual(store.selectedPreset.roles, store.globalPresets[0].roles);
assert.deepEqual(store.selectedPreset.utility_models, store.globalPresets[0].utility_models);

// 3. Modifying utility_models on selected preset in editor
store.selectedPreset.utility_models = {
  judge: { provider: 'anthropic', name: 'claude-3-haiku' },
  compaction: 'Default',
};

// 4. Save presets preserves new modifications
const ok = await editor.savePresets();
assert.equal(ok, true);
assert.ok(savedPresets);

const defaultSaved = savedPresets.find(p => p.name === 'Default');
assert.deepEqual(defaultSaved.utility_models, {
  judge: { provider: 'anthropic', name: 'claude-3-haiku' },
  compaction: 'Default',
});
// Fallback and roles untouched and deep-equal preserved
assert.deepEqual(defaultSaved.fallback, store.globalPresets[0].fallback);
assert.deepEqual(defaultSaved.roles, store.globalPresets[0].roles);
'''.replace("MODULE_URL", repr(module_url))

    subprocess.run(["node", "--input-type=module"], input=script, check=True, text=True)
