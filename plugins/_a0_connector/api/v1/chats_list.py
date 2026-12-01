"""POST /api/plugins/_a0_connector/v1/chats_list."""
from __future__ import annotations

import asyncio
from datetime import datetime

from helpers.api import Request, Response
from helpers.dotenv import env_flag
import plugins._a0_connector.api.v1.base as connector_base


def _project_metadata(context, data: dict[str, object]) -> object:
    from helpers import projects

    project_key = getattr(projects, "CONTEXT_DATA_KEY_PROJECT", "project")
    return (
        data.get(project_key)
        or context.get_output_data(project_key)
        or context.get_data(project_key)
    )


def _agent_profile(context) -> str:
    agent0 = getattr(context, "agent0", None)
    config = getattr(agent0, "config", None)
    profile = getattr(config, "profile", "") if config is not None else ""
    return str(profile or "default")


class ChatsList(connector_base.ProtectedConnectorApiHandler):
    async def process(self, input: dict, request: Request) -> dict | Response:
        import os as _os

        from agent import AgentContext

        if not isinstance(input, dict):
            return Response("Chat list request must be an object.", status=400)
        if "query" in input:
            from plugins._sidebar_folders.helpers.search import search_contexts

            query = input["query"]
            if not isinstance(query, str) or len(query) > 200:
                return Response("Query must be text of at most 200 characters.", status=400)
            query = query.strip()
            matches = await asyncio.to_thread(search_contexts, AgentContext.all(), query, {}) if query else []
            return {"matches": matches}

        contexts: list[dict[str, object]] = []
        resident: set[str] = set()
        for context in AgentContext.all():
            data = context.output()
            project = _project_metadata(context, data)
            contexts.append(
                {
                    "id": context.id,
                    "name": data.get("name") or "",
                    "no": data.get("no", getattr(context, "no", None)),
                    "created_at": data.get("created_at"),
                    "last_message": data.get("last_message"),
                    "running": data.get("running", False),
                    "project": project,
                    "project_name": context.get_data("project") or "",
                    # A context is registered in AgentContext._contexts before its
                    # agent0 is constructed (agent.py __init__), so a list request
                    # racing startup/hydration can see a half-built context.
                    "agent_profile": _agent_profile(context),
                    "log_length": data.get("log_length"),
                    "type": data.get("type"),
                }
            )
            resident.add(context.id)

        if env_flag("A0_LAZY_CHATS"):
            # Saved chats are not resident after a restart; without this the app
            # saw an empty chat list until the WebUI hydrated something.
            from helpers import persist_chat

            for row in persist_chat.indexed_chat_outputs():
                row_id = str(row.get("id") or "")
                if not row_id or row_id in resident:
                    continue
                resident.add(row_id)
                contexts.append(
                    {
                        "id": row_id,
                        "name": row.get("name") or "",
                        "no": row.get("no"),
                        "created_at": row.get("created_at"),
                        "last_message": row.get("last_message"),
                        "running": bool(row.get("running", False)),
                        "project": None,
                        "project_name": "",
                        "agent_profile": row.get("agent_profile") or "default",
                        "log_length": row.get("log_length"),
                        "type": row.get("type"),
                    }
                )

        # ISO strings carry the offset of the moment each chat was created, and real
        # data mixes "+00:00" with "+07:00", so a string sort orders them wrong.
        # Sort on the parsed instant.
        def _created_key(row: dict[str, object]) -> float:
            value = row.get("created_at")
            if isinstance(value, (int, float)):
                return float(value)
            try:
                return datetime.fromisoformat(str(value)).timestamp()
            except (TypeError, ValueError):
                return 0.0

        contexts.sort(key=_created_key, reverse=True)

        return {
            "contexts": contexts,
            "chats": contexts,
        }
