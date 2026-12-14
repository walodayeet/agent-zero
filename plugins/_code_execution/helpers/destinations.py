from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Literal

from helpers.extension import call_extensions_async


DestinationKind = Literal["local", "sandbox", "host"]


@dataclass(frozen=True, slots=True)
class ExecutionDestination:
    id: str
    kind: DestinationKind
    label: str
    description: str
    target: str = ""
    status: str = "available"


def local_destination_disabled(agent: Any) -> bool:
    """True when a legacy SSH setting deliberately disables local execution."""
    from helpers import plugins, runtime, settings
    from helpers.tool import coerce_bool

    config = plugins.get_plugin_config("_code_execution", agent=agent) or {}
    legacy_mode = config.get("ssh_enabled")
    if legacy_mode is None:
        legacy_mode = settings.get_default_value("_code_execution__ssh_enabled", "")
    return coerce_bool(legacy_mode, False) or (
        str(legacy_mode).strip().lower() == "auto"
        and not runtime.is_dockerized()
        and not runtime.is_local_runtime()
    )


async def get_code_execution_destinations(agent: Any) -> list[ExecutionDestination]:
    destinations = [
        ExecutionDestination(
            id="local",
            kind="local",
            label="Agent Zero system",
            description=(
                "The operating system running Agent Zero. Direct host execution, "
                "not isolated; prefer a listed sandbox for ordinary work."
            ),
        )
    ]
    await call_extensions_async(
        "code_execution_destinations",
        agent=agent,
        destinations=destinations,
    )
    unique: dict[str, ExecutionDestination] = {}
    for destination in destinations:
        if destination.id and destination.id not in unique:
            unique[destination.id] = destination
    local = unique.get("local")
    if local is not None and local_destination_disabled(agent):
        unique["local"] = replace(
            local,
            status="unavailable",
            description=(
                "Direct execution on the Agent Zero host is disabled by the legacy SSH "
                "configuration; remove that setting to use it."
            ),
        )
    elif local is not None and not any(
        destination.kind == "sandbox" for destination in unique.values()
    ):
        unique["local"] = replace(
            local,
            description=(
                "Direct execution on the Agent Zero host. No sandbox is available in this "
                "runtime; it is not isolated, and availability does not grant permission."
            ),
        )
    return list(unique.values())


async def resolve_code_execution_destination(
    agent: Any, requested: str
) -> ExecutionDestination:
    requested = str(requested or "default").strip() or "default"
    destinations = await get_code_execution_destinations(agent)
    local = next(
        (
            destination
            for destination in destinations
            if destination.id == "local" and destination.status == "available"
        ),
        None,
    )
    for destination in destinations:
        if destination.id == requested:
            return destination

    if requested == "default":
        if local is not None:
            raise ValueError(
                'The default sandbox is not available. For ordinary authorized work on this host, '
                'explicitly pass destination="local"; it is not isolated.'
            )
        raise ValueError(
            "The default sandbox is not available and no usable local destination is listed. "
            "Choose a listed destination explicitly."
        )
    if requested in {"local", "host"}:
        raise ValueError(f"Code execution destination is not currently available: {requested}")

    # Named sandboxes are intentionally lazy: a supported host creates a missing
    # one when its first shell connects. Check the runtime capability directly,
    # not the current destination list, so this still works where no sandbox
    # exists yet and fails before dispatch where none can be created.
    try:
        from plugins._sandboxing.helpers.manager import SandboxError, validate_name

        sandbox_name = requested.split(":", 1)[1] if requested.startswith("sandbox:") else requested
        validate_name(sandbox_name)
    except (ImportError, IndexError, ValueError, RuntimeError) as exc:
        raise ValueError(f"Unknown code execution destination: {requested}") from exc

    try:
        from plugins._sandboxing.helpers.runtime import unavailable_reason
    except ImportError:
        reason = "the sandbox runtime is not installed"
    else:
        try:
            reason = unavailable_reason(agent=agent)
        except SandboxError as exc:
            reason = str(exc) or "the sandbox runtime is not available"
    if reason:
        hint = (
            ' For ordinary authorized work on this host, explicitly pass destination="local"; '
            "it is not isolated."
            if local is not None
            else " Choose a listed destination explicitly."
        )
        raise ValueError(
            f"Sandbox destination {requested!r} is not available: {reason}.{hint}"
        )
    return ExecutionDestination(
        id=requested,
        kind="sandbox",
        target=sandbox_name,
        label=f"Sandbox {sandbox_name}",
        description="A PRoot sandbox that will be created or woken on first use.",
        status="missing",
    )
