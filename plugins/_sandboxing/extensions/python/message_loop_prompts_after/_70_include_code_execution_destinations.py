from __future__ import annotations

from agent import LoopData
from helpers.extension import Extension
from plugins._code_execution.helpers.destinations import (
    get_code_execution_destinations,
)


class IncludeCodeExecutionDestinations(Extension):
    async def execute(self, loop_data: LoopData = LoopData(), **kwargs) -> None:
        if self.agent is None:
            return
        destinations = await get_code_execution_destinations(self.agent)
        lines = [
            f"- `{item.id}` — {item.label} ({item.status}): {item.description}"
            for item in destinations
        ]
        default_available = any(item.id == "default" for item in destinations)
        local_available = any(
            item.id == "local" and item.status == "available" for item in destinations
        )
        if default_available:
            guidance = (
                "Omitting `destination` uses the default isolated sandbox. For ad hoc tasks, "
                "development, and testing, use a named temporary sandbox and reuse it throughout "
                "the task. A stopped sandbox wakes automatically."
            )
            if local_available:
                guidance += (
                    " `local` runs directly on the Agent Zero machine and is not isolated."
                )
        elif local_available:
            guidance = (
                "No sandbox is available on this host. For ordinary authorized work here, choose "
                'destination="local": it runs directly on THIS HOST and is not isolated. Do not '
                "create a sandbox or a new temporary copy for each task; use an authorized "
                "workspace, adding a fresh writable copy only when the task needs separation from "
                "live state or earlier staging was removed. Availability does not grant permission. "
                "If the task requires isolation, stop and report the blocker."
            )
        else:
            guidance = (
                "No sandbox or usable local destination is available in this runtime. Choose a "
                "listed destination explicitly, and stop if the task requires isolation."
            )
        loop_data.extras_temporary["code_execution_destinations"] = self.agent.read_prompt(
            "agent.extras.code_execution_destinations.md",
            destinations="\n".join(lines),
            destination_guidance=guidance,
        )
