# helpers/status_step.py

## Purpose
`helpers/status_step.py` provides a stable, plugin-facing status step lifecycle API for Agent Zero. It allows plugins, background tools, advisory checks, and maintenance procedures to record collapsible process steps (using existing log types such as `util`, `progress`, or `info`) that render cleanly in the WebUI and translate faithfully across the mobile connector event bridge without breaking WebSocket protocols or triggering unintended model round-trips.

## Key Concepts
- **`StatusStep`**: Represents an active or completed process step. Holds reference to `context`, `log`, and `LogItem`.
- **Context Manager Support**: Supports both synchronous (`with agent.status_step(...) as step:`) and asynchronous (`async with agent.status_step(...) as step:`) workflows.
- **Turn-Scoped Binding**: When created for an active agent turn, captures `agent._turn_started` and `agent.loop_data`. If the turn completes and a new turn begins, late asynchronous updates or completions targeting the prior turn are safely suppressed so background tasks cannot corrupt subsequent turns.
- **Context Removal & Isolation**: Checks `AgentContext.get(context.id) is context` and log GUID invariance (`_initial_guid == context.log.guid`). If a chat context is removed or reset, subsequent mutations cleanly no-op.
- **Immutable Terminal State**: Terminal flags (`finished=True`, `status="completed"|"failed"|"cancelled"`) cannot be reversed or overridden by caller-supplied `kvps` or `kwargs`. In-flight `update()` calls enforce `finished=False`.
- **Cancellation Safety**: When cancelled via `asyncio.CancelledError`, automatically marks the step as cancelled (`finished=True`, `status="cancelled"`) without suppressing the cancellation exception.
- **Process Group vs Standalone Classification**: By WebUI `message-window` design, `util` records join a turn's process group while active; after a root response completes, `util` records remain standalone to avoid reopening or corrupting completed groups. Callers requiring standalone status after turn completion can pass `type="info"` or `type="progress"`.

## End-of-Turn Steps: `emit_step`

- `emit_step(context, heading, content="", kvps=None, type="info")` writes one **already-finished** log item and returns it, or `None` when the context/log is gone or logging raises.
- Use it from `monologue_end` hooks (memory distill, LCM turn node, turn digest, skill evidence) and any other post-answer work.
- Do **not** use `StatusStep` there: at `monologue_end` the turn is already finished, so `_is_active()` returns `False` before the turn-binding check even runs and `complete()`/`fail()` silently discard the terminal state. Measured: `complete(content="done", kvps={"rows": 3})` left `content="x"` and `kvps={'finished': False}`. `bind_to_turn=False` does not help — the context and turn guards run first.
- `type` defaults to `info` because post-response `util` items are deliberately kept standalone by the WebUI message window and never join a process group; `info` renders as a visible step.
- Callers must still wrap the call in `try/except` (or rely on the internal guard) so bookkeeping can never break a turn.
- Regression coverage: `tests/test_status_step_emit.py`.

## Public Classes and Methods
- `StatusStep(agent=None, context=None, heading="", content="", type="util", kvps=None, step_id=None, bind_to_turn=True)`: Constructs and registers the initial log item.
- `update(heading=None, content=None, kvps=None, **kwargs)`: Updates in-flight step details while preserving `finished=False`.
- `complete(heading=None, content=None, kvps=None, status="completed", **kwargs)`: Finalizes step with `finished=True` and status.
- `fail(error=None, heading=None, content=None, kvps=None, **kwargs)`: Marks step failed with `finished=True` and error details.
- `cancel(heading=None)`: Finalizes step on task or context cancellation.

## Dependencies & Cross-Module Contracts
- `agent.Agent.status_step` and `agent.AgentContext.status_step`: Extensible convenience factories.
- `helpers.log.LogItem`: Underlying storage and update engine.
- `plugins._a0_connector.helpers.event_bridge`: Consumes log items directly via existing log types (`util`, `info`, `progress`).
- WebUI `process-group`: Groups `util` steps as collapsible items within the active turn.
