from __future__ import annotations

import asyncio

from helpers.extension import Extension
from plugins._code_execution.helpers.destinations import ExecutionDestination
from plugins._sandboxing.helpers.runtime import defaults, get_manager


class IncludeSandboxDestinations(Extension):
    async def execute(
        self, destinations: list[ExecutionDestination], **kwargs
    ) -> None:
        # A sandbox destination is only honest when the PRoot CoW runtime that
        # backs it actually exists. Marketing one that cannot run makes the agent
        # pick it first on every command, fail with "Install the A0 PRoot CoW
        # runtime at /usr/local/bin/a0-proot", and then fall back to local -- one
        # wasted model call per turn plus a confusing error in the transcript.
        # `_sandboxing` is `always_enabled: true`, so this cannot be solved by a
        # plugin toggle; degrade at the hook that offers the destinations.
        try:
            from plugins._sandboxing.helpers import bootstrap

            # Use the module-level `get_manager` so callers can substitute it
            # (tests, alternate backends); a function-local import bypasses the
            # patch and silently uses the real manager.
            manager = get_manager(agent=self.agent)
            # Only skip when we can positively prove the PRoot runtime is missing.
            # A manager that does not model `config.proot` (test doubles, alternate
            # backends) must not disable the feature.
            config = getattr(manager, "config", None)
            proot = getattr(config, "proot", None) if config is not None else None
            if proot is not None and not bootstrap.ready(proot):
                return
        except ImportError:
            return

        default_name, _, _ = defaults(agent=self.agent)
        destinations.insert(
            0,
            ExecutionDestination(
                id="default",
                kind="sandbox",
                target=default_name,
                label=f"Default sandbox ({default_name})",
                description="Default isolated execution destination; created or woken automatically.",
                status="default",
            ),
        )
        try:
            manager = get_manager(agent=self.agent)
            sandboxes = await asyncio.to_thread(manager.list)
        except Exception:
            return
        reserved = {"default", "local", "host"}
        for sandbox in sandboxes:
            if sandbox.service:
                continue
            destination_id = (
                f"sandbox:{sandbox.name}" if sandbox.name in reserved else sandbox.name
            )
            if sandbox.name == default_name:
                continue
            destinations.append(
                ExecutionDestination(
                    id=destination_id,
                    kind="sandbox",
                    target=sandbox.name,
                    label=f"Sandbox {sandbox.name}",
                    description=(
                        f"{sandbox.sandbox_type} PRoot sandbox; network={sandbox.network}."
                    ),
                    status=sandbox.status,
                )
            )
