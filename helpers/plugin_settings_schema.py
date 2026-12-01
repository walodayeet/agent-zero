"""Declarative plugin settings: validate, coerce and render ``webui/config.html``.

A plugin manifest may describe its settings as a list of field dicts::

    settings_schema:
      - id: api_key
        title: API key
        type: secret
        description: Stored in the plugin config; never shown in clear.
      - id: mode
        title: Mode
        type: select
        options: [fast, thorough]
        default: fast
      - id: timeout
        title: Timeout (s)
        type: number
        min: 1
        max: 120
        default: 30

Supported types: ``text``, ``textarea``, ``number``, ``boolean``, ``select`` and
``secret``. This module is the single source of truth for three questions:

* :func:`validate` — is the schema structurally sound?
* :func:`coerce` — turn whatever the WebUI posted into typed values, applying
  defaults, clamping ranges and reporting missing/invalid values.
* :func:`render_config_html` — generate the ``webui/config.html`` document the
  plugin settings modal loads, so a plugin author only writes the schema.

``webui/config.html`` is rendered inside ``webui/components/plugins/plugin-settings.html``,
where ``config`` is an Alpine getter over the store's settings object, hence the
``x-model="config.<id>"`` bindings.
"""

from __future__ import annotations

import copy
import html
from pathlib import Path
from typing import Any, Sequence

FIELD_TYPES: tuple[str, ...] = (
    "text",
    "textarea",
    "number",
    "boolean",
    "select",
    "secret",
)
SECRET_MASK = "***"

_TRUE_STRINGS = {"true", "1", "yes", "on"}
_FALSE_STRINGS = {"false", "0", "no", "off", ""}

_INPUT_TYPES = {"text": "text", "secret": "password", "number": "number"}


def _is_scalar(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool))


def _option_pairs(field: dict[str, Any]) -> list[tuple[Any, str]]:
    """Normalise ``options`` to ``(value, label)`` pairs.

    Scalars are their own label; dicts may use ``value`` with ``label``/``title``.
    """
    pairs: list[tuple[Any, str]] = []
    for option in field.get("options") or []:
        if isinstance(option, dict):
            value = option.get("value", option.get("id"))
            label = option.get("label", option.get("title", value))
            pairs.append((value, str(label)))
        else:
            pairs.append((option, str(option)))
    return pairs


def validate(schema: Any) -> list[str]:
    """Return structural errors for ``schema``; an empty list means valid."""
    errors: list[str] = []
    if not isinstance(schema, Sequence) or isinstance(schema, (str, bytes, dict)):
        return ["settings_schema must be a list of field definitions"]

    seen: set[str] = set()
    for index, field in enumerate(schema):
        if not isinstance(field, dict):
            errors.append(f"field {index}: must be a dict")
            continue
        field_id = field.get("id")
        if not isinstance(field_id, str) or not field_id.strip():
            errors.append(f"field {index}: missing id")
            field_id = ""
        elif field_id in seen:
            errors.append(f"duplicate id: {field_id}")
        if field_id:
            seen.add(field_id)
            if any(char.isspace() for char in field_id):
                errors.append(f"id {field_id!r}: must not contain whitespace")

        field_type = field.get("type")
        if field_type is None:
            errors.append(f"field {field_id or index}: missing type")
            continue
        if field_type not in FIELD_TYPES:
            errors.append(
                f"field {field_id or index}: unknown type {field_type!r} "
                f"(expected one of {', '.join(FIELD_TYPES)})"
            )
            continue

        if "title" in field and not isinstance(field["title"], str):
            errors.append(f"field {field_id or index}: title must be a string")

        if field_type == "select":
            pairs = _option_pairs(field)
            if not pairs:
                errors.append(f"field {field_id or index}: select requires non-empty options")
            elif any(value is None for value, _label in pairs):
                errors.append(f"field {field_id or index}: every option needs a value")

        if field_type == "number":
            errors.extend(_validate_number_bounds(field, field_id or str(index)))

        if "default" in field:
            try:
                _coerce_value(field, field["default"])
            except ValueError as exc:
                errors.append(f"field {field_id or index}: invalid default ({exc})")

    return errors


def _validate_number_bounds(field: dict[str, Any], name: str) -> list[str]:
    errors: list[str] = []
    low = field.get("min")
    high = field.get("max")
    for key, value in (("min", low), ("max", high)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            errors.append(f"field {name}: {key} must be a number")
    if (
        isinstance(low, (int, float))
        and not isinstance(low, bool)
        and isinstance(high, (int, float))
        and not isinstance(high, bool)
        and low > high
    ):
        errors.append(f"field {name}: min is greater than max")
    return errors


def _coerce_value(field: dict[str, Any], value: Any) -> Any:
    field_type = field.get("type")
    field_id = field.get("id", "?")

    if field_type in {"text", "textarea", "secret"}:
        if not _is_scalar(value):
            raise ValueError("must be text")
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    if field_type == "number":
        number = _parse_number(value)
        low = field.get("min")
        high = field.get("max")
        if isinstance(low, (int, float)) and not isinstance(low, bool):
            number = max(number, low)
        if isinstance(high, (int, float)) and not isinstance(high, bool):
            number = min(number, high)
        return number

    if field_type == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            token = value.strip().lower()
            if token in _TRUE_STRINGS:
                return True
            if token in _FALSE_STRINGS:
                return False
        raise ValueError("must be a boolean")

    if field_type == "select":
        for option_value, _label in _option_pairs(field):
            if value == option_value:
                return option_value
            if isinstance(value, str) and str(option_value) == value:
                return option_value
        allowed = ", ".join(str(value) for value, _label in _option_pairs(field))
        raise ValueError(f"must be one of: {allowed}")

    raise ValueError(f"unknown type {field_type!r} (field {field_id})")


def _parse_number(value: Any) -> int | float:
    if isinstance(value, bool):
        raise ValueError("must be a number")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, str):
        token = value.strip()
        if not token:
            raise ValueError("must be a number")
        try:
            return int(token)
        except ValueError:
            pass
        try:
            return float(token)
        except ValueError:
            pass
    raise ValueError("must be a number")


def coerce(
    schema: Sequence[dict[str, Any]], values: dict[str, Any] | None
) -> tuple[dict[str, Any], list[str]]:
    """Return ``(typed_values, errors)`` for the posted ``values``.

    Declared fields get defaults applied, types coerced and ranges clamped.
    Keys the schema does not declare are copied through untouched, so a plugin
    can keep settings that are not (or not yet) exposed in the UI. Secret values
    are coerced but never echoed in error messages.
    """
    provided = dict(values or {})
    out: dict[str, Any] = {}
    errors: list[str] = []
    declared: set[str] = set()

    for field in schema or []:
        if not isinstance(field, dict):
            continue
        field_id = field.get("id")
        if not isinstance(field_id, str) or not field_id:
            continue
        declared.add(field_id)

        value = provided.get(field_id)
        if value is not None:
            try:
                out[field_id] = _coerce_value(field, value)
            except ValueError as exc:
                errors.append(f"{field_id}: {exc}")
        elif "default" in field:
            out[field_id] = copy.deepcopy(field["default"])
        elif field.get("required"):
            errors.append(f"{field_id} is required")

    for key, value in provided.items():
        if key not in declared:
            out[key] = value

    return out, errors


def mask_values(
    schema: Sequence[dict[str, Any]], values: dict[str, Any] | None
) -> dict[str, Any]:
    """Copy ``values`` with secret fields replaced by ``***``.

    Empty secrets stay empty so the UI can tell "unset" from "set". Non-secret
    and undeclared keys are returned unchanged.
    """
    secret_ids = {
        field["id"]
        for field in schema or []
        if isinstance(field, dict)
        and field.get("type") == "secret"
        and isinstance(field.get("id"), str)
    }
    masked: dict[str, Any] = {}
    for key, value in dict(values or {}).items():
        if key in secret_ids and value not in (None, ""):
            masked[key] = SECRET_MASK
        else:
            masked[key] = value
    return masked


def _escaped(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _field_label(field: dict[str, Any]) -> str:
    title = field.get("title") or field.get("id") or ""
    return str(title)


def _render_control(field: dict[str, Any]) -> str:
    """Return the control markup for one field."""
    field_id = field["id"]
    field_type = field["type"]
    binding = _escaped(f"config.{field_id}")

    if field_type == "boolean":
        return (
            '<label class="toggle">'
            f'<input type="checkbox" x-model="{binding}" />'
            '<span class="toggler"></span>'
            "</label>"
        )

    if field_type == "textarea":
        return f'<textarea rows="4" x-model="{binding}"></textarea>'

    if field_type == "select":
        options = "".join(
            f'<option value="{_escaped(value)}">{_escaped(label)}</option>'
            for value, label in _option_pairs(field)
        )
        return f'<select x-model="{binding}">{options}</select>'

    input_type = _INPUT_TYPES.get(field_type)
    if input_type is None:
        raise ValueError(f"unsupported field type: {field_type!r}")
    attrs = [f'type="{input_type}"']
    if field_type == "secret":
        attrs.append('autocomplete="off"')
    if field_type == "number":
        for bound in ("min", "max"):
            bound_value = field.get(bound)
            if isinstance(bound_value, (int, float)) and not isinstance(bound_value, bool):
                attrs.append(f'{bound}="{_escaped(bound_value)}"')
        step = field.get("step")
        if isinstance(step, (int, float)) and not isinstance(step, bool):
            attrs.append(f'step="{_escaped(step)}"')
    attrs.append(f'x-model="{binding}"')
    return "<input " + " ".join(attrs) + " />"


def _render_field(field: dict[str, Any]) -> str:
    label = _field_label(field)
    description = field.get("description")
    control = _render_control(field)

    label_parts = [f'<div class="field-title">{_escaped(label)}</div>']
    if description:
        label_parts.append(
            f'<div class="field-description">{_escaped(description)}</div>'
        )

    return (
        '<div class="field">'
        '<div class="field-label">'
        + "".join(label_parts)
        + "</div>"
        '<div class="field-control">'
        + control
        + "</div>"
        "</div>"
    )


def render_config_html(schema: Sequence[dict[str, Any]], plugin_name: str) -> str:
    """Render a complete ``webui/config.html`` document for ``schema``.

    The document follows the plugin settings contract: the modal already
    provides the ``config`` object, so fields only bind ``x-model``. Structural
    errors are not raised here — call :func:`validate` first if the schema comes
    from an untrusted manifest.
    """
    title = str(plugin_name or "plugin").replace("_", " ").strip().title() or "Plugin"
    fields = [field for field in schema or [] if isinstance(field, dict) and field.get("id")]

    if fields:
        body = "\n".join("    " + _render_field(field) for field in fields)
    else:
        body = (
            '    <div class="field-description">'
            "This plugin has no configurable settings."
            "</div>"
        )

    return f"""<html>
<head>
  <title>{_escaped(title)}</title>
  <script type="module">
    import {{ store }} from "/components/plugins/plugin-settings-store.js";
  </script>
</head>
<body>
  <div x-data>
    <div class="section-title">{_escaped(title)}</div>
    <div class="field-description">
      Settings apply to the {_escaped(plugin_name)} plugin in the selected scope.
    </div>
{body}
  </div>
</body>
</html>
"""


def write_config_html(
    plugin_dir: str | Path,
    schema: Sequence[dict[str, Any]],
    *,
    overwrite: bool = False,
) -> str:
    """Write ``<plugin_dir>/webui/config.html`` and return its path.

    Raises :class:`ValueError` when the schema is invalid and
    :class:`FileExistsError` when the file exists and ``overwrite`` is false.
    """
    errors = validate(schema)
    if errors:
        raise ValueError("invalid settings schema: " + "; ".join(errors))

    plugin_path = Path(plugin_dir)
    target = plugin_path / "webui" / "config.html"
    if target.exists() and not overwrite:
        raise FileExistsError(f"config.html already exists: {target}")

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_config_html(schema, plugin_path.name), encoding="utf-8")
    return str(target)
