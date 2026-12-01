"""Static and functional tests for WebUI extension points, renderer overrides, and failure isolation."""

import re
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read(*parts: str) -> str:
    return (PROJECT_ROOT / Path(*parts)).read_text(encoding="utf-8")


def test_js_extension_loader_has_isolation_and_deduplication():
    extensions_js = read("webui", "js", "extensions.js")

    # Promise.allSettled ensures one failing extension does not discard others
    assert "Promise.allSettled(" in extensions_js
    assert "item.status === \"fulfilled\"" in extensions_js

    # In-flight map prevents redundant concurrent imports
    assert "_pendingJsImports" in extensions_js

    # Safe invocation checks module.default is a function
    assert 'typeof extension?.module?.default === "function"' in extensions_js

    # Fast-path check for empty/unregistered extension points
    assert "export function hasJsExtensions(" in extensions_js


def test_builtin_message_handlers_are_registered_and_overridable():
    messages_js = read("webui", "js", "messages.js")

    # Built-in handlers map exists and contains standard types
    assert "export const BUILTIN_MESSAGE_HANDLERS = Object.freeze({" in messages_js
    # v2.15 dropped the separate `progress` renderer (it had no handler); the
    # registry now covers these log types.
    for msg_type in (
        "user",
        "agent",
        "response",
        "tool",
        "mcp",
        "subagent",
        "error",
        "warning",
        "info",
        "util",
        "hint",
        "model_setup_gate",
    ):
        assert f"{msg_type}:" in messages_js

    # getMessageHandler delegates to get_message_handler extension point with defaultHandler
    assert 'await callJsExtensions("get_message_handler", extData);' in messages_js
    assert "defaultHandler: defaultHandler || drawMessageTool" in messages_js


def test_renderer_has_safe_fallback_isolation():
    messages_js = read("webui", "js", "messages.js")

    # createSafeHandler wrapper catches errors and falls back
    assert "function createSafeHandler(" in messages_js
    assert "drawClientTextFallback" in messages_js
    assert "export function drawClientTextFallback" in messages_js

    # Tool message handler normalizes bare Element returns to { element: res }
    assert 'res.element ? res : { element: res }' in messages_js

    # Tool message handler also catches errors with fallback to drawMessageToolSimple
    assert 'await callJsExtensions("get_tool_message_handler", extData);' in messages_js
    assert 'console.error(`[messages] Error in get_tool_message_handler for "${tool_name}":`' in messages_js


def test_streaming_response_preserves_whitespace():
    messages_js = read("webui", "js", "messages.js")

    # Streaming markdown node preserves newlines/whitespace
    assert 'streamDiv.style.whiteSpace = "pre-wrap";' in messages_js


def test_message_actions_contribution_slot_is_wired():
    messages_js = read("webui", "js", "messages.js")

    # setMessage guards execution with hasJsExtensions fast-path
    assert 'hasJsExtensions("get_message_actions")' in messages_js

    # setMessage dispatches get_message_actions extension hook
    assert 'await callJsExtensions("get_message_actions", actionCtx);' in messages_js
    assert "createActionButton" in messages_js
    assert "syncActionButtons(actionContainer, nextActions);" in messages_js

    # Finds both process step actions and message toolbars/action buttons
    assert 'handlerResult.element.querySelector(".step-detail-actions")' in messages_js
    assert 'handlerResult.element.querySelector(".step-action-buttons")' in messages_js
    assert 'handlerResult.element.querySelector(".message-actions")' in messages_js

    # Stable comparison against original snapshot so array mutations (push, splice, reorder) trigger reconciliation
    assert "originalSnapshot = Array.isArray(handlerResult.actionButtons)" in messages_js
    assert "actionButtonsMutable = [...originalSnapshot];" in messages_js
    assert "nextActions.length !== originalSnapshot.length" in messages_js
    assert "btn !== originalSnapshot[i]" in messages_js

    # Handlers return actionButtons for reconciliation
    assert "return { element: container, actionButtons: responseActionButtons };" in messages_js
    assert "return { element: messageContainer, actionButtons: userActionButtons };" in messages_js
    assert "return { element, actionButtons };" in messages_js


def test_process_step_rendered_contribution_slot_is_wired():
    messages_js = read("webui", "js", "messages.js")

    # setMessage guards execution with hasJsExtensions fast-path
    assert 'hasJsExtensions("process_step_rendered")' in messages_js

    # setMessage dispatches process_step_rendered extension hook
    assert 'await callJsExtensions("process_step_rendered", stepCtx);' in messages_js
    assert "step: handlerResult.step" in messages_js
    assert "header: handlerResult.step.querySelector(\".process-step-header\")" in messages_js


def test_composer_and_panel_extension_slots_exist():
    bottom_actions = read("webui", "components", "chat", "input", "bottom-actions.html")
    chat_bar_input = read("webui", "components", "chat", "input", "chat-bar-input.html")
    index_js = read("webui", "index.js")

    # Composer more actions dropdown has start and end contribution slots
    assert '<x-extension id="chat-more-actions-start"></x-extension>' in bottom_actions
    assert '<x-extension id="chat-more-actions-end"></x-extension>' in bottom_actions

    # Composer action buttons wrapper has start and end contribution slots
    assert '<x-extension id="chat-buttons-start"></x-extension>' in chat_bar_input
    assert '<x-extension id="chat-buttons-end"></x-extension>' in chat_bar_input

    # Agent status/progress updates notify extensions
    assert 'callJsExtensions("agent_progress_update"' in index_js
