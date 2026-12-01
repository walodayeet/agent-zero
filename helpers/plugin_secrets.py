"""Scoped secret access for plugins.

A plugin may only read the secret aliases its manifest declares:

```yaml
secrets:
  - alias: openai
    key: OPENAI_API_KEY
```

`resolve(plugin, alias)` looks the entry up, then asks the authority gate for
``secrets.read`` and finally reads the value through the framework secrets
manager. Undeclared aliases are refused even when the value exists, so a plugin
cannot enumerate the whole store by accident. This is a declaration fence, not a
sandbox: in-process code can still call the secrets manager directly, which is why
the gate audits `secrets.read` regardless.
"""

from __future__ import annotations

from typing import Any

CAPABILITY = "secrets.read"


def _manifest_secrets(plugin: str) -> dict[str, str]:
    from helpers import files, plugins

    plugin_dir = plugins.find_plugin_dir(plugin)
    if not plugin_dir:
        return {}
    try:
        manifest = files.read_file_yaml(files.get_abs_path(plugin_dir, "plugin.yaml")) or {}
    except Exception:
        return {}
    entries = manifest.get("secrets") or []
    mapping: dict[str, str] = {}
    for entry in entries:
        if isinstance(entry, str):
            alias, _, key = entry.partition("=")
            alias, key = alias.strip(), key.strip()
        elif isinstance(entry, dict):
            alias = str(entry.get("alias") or "").strip()
            key = str(entry.get("key") or alias).strip()
        else:
            continue
        if alias and key:
            mapping[alias] = key
    return mapping


def declared(plugin: str) -> dict[str, str]:
    """Alias -> secret key declared by the plugin manifest."""
    return dict(_manifest_secrets(plugin))


def available(plugin: str) -> list[str]:
    return sorted(_manifest_secrets(plugin))


def resolve(plugin: str, alias: str) -> str:
    from helpers import plugin_capabilities, secrets

    mapping = _manifest_secrets(plugin)
    if alias not in mapping:
        raise KeyError(f"Plugin '{plugin}' did not declare secret alias '{alias}'")
    plugin_capabilities.require(CAPABILITY, alias, plugin=plugin)
    manager = secrets.get_default_secrets_manager()
    values = manager.load_secrets() or {}
    value = values.get(mapping[alias])
    if value is None:
        raise KeyError(f"Secret '{mapping[alias]}' is not set")
    return str(value)


def masked(plugin: str) -> dict[str, Any]:
    """Alias list with set/unset state; never returns values."""
    from helpers import secrets

    values = secrets.get_default_secrets_manager().load_secrets() or {}
    mapping = _manifest_secrets(plugin)
    return {
        "plugin": plugin,
        "secrets": [
            {"alias": alias, "set": mapping[alias] in values}
            for alias in sorted(mapping)
        ],
    }
