import json
import os
import time

from helpers.api import ApiHandler, Request, Response
from helpers import files

LOG_RELATIVE_PATH = ("usr", "logs", "ui-debug.log")
MAX_BYTES = 2 * 1024 * 1024


class UiDebugLog(ApiHandler):
    """Append WebUI debug events to usr/logs/ui-debug.log.

    The chat tree decides expand/collapse state in several places (event handlers,
    snapshot reconciliation, plugins), so "why is this dropdown open" is not
    answerable from the browser console alone. This endpoint gives the client a
    durable, greppable trace.

    Disabled unless A0_UI_DEBUG_LOG is truthy; accepts a batch so a burst of
    decisions is one request.
    """

    @classmethod
    def get_methods(cls) -> list[str]:
        return ["POST"]

    async def process(self, input: dict, request: Request) -> dict | Response:
        if os.environ.get("A0_UI_DEBUG_LOG", "0").strip().lower() not in {
            "1",
            "true",
            "yes",
            "on",
        }:
            return {"ok": False, "disabled": True}

        events = input.get("events")
        if not isinstance(events, list):
            return {"ok": False, "error": "events must be a list"}
        if not events:
            return {"ok": True, "written": 0}

        path = files.get_abs_path(*LOG_RELATIVE_PATH)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if os.path.exists(path) and os.path.getsize(path) > MAX_BYTES:
                os.replace(path, path + ".1")
        except OSError:
            pass

        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        lines: list[str] = []
        for event in events[:200]:
            if not isinstance(event, dict):
                continue
            record = {"ts": stamp, "client_ts": event.get("ts")}
            for key in ("source", "action", "id", "detail", "expanded", "count"):
                if key in event:
                    record[key] = event[key]
            try:
                lines.append(json.dumps(record, ensure_ascii=False))
            except (TypeError, ValueError):
                continue

        if not lines:
            return {"ok": True, "written": 0}

        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")

        return {"ok": True, "written": len(lines)}
