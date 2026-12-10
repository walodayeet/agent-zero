# Get Message Handler Extensions DOX

## Purpose

- Own frontend extensions that provide or modify message rendering handlers.

## Ownership

- Files in this folder own handler registration behavior for rendered chat messages.

## Local Contracts

- JavaScript modules must export a default function when present.
- Preserve mutable context contracts used by `/js/messages.js`.
- The default function receives `{ type, defaultHandler, handler }` and may assign a custom handler or decorator returning `{ element, ... }`. Built-in message types (`user`, `agent`, `response`, `tool`, `progress`, etc.) can be overridden or decorated via `defaultHandler(args)`. If an extension handler throws or returns an invalid result, the renderer automatically isolates the failure, falls back to `defaultHandler`, and if that also fails, falls back to client-side plain-text rendering (`drawClientTextFallback`). Register custom process-step types through the sibling `get_process_step_types` hook; standalone types are omitted.
- Pass the original handler argument as `log` to `drawProcessStep`. Keep each type's process/standalone role consistent when replacing a handler.
- The skills handler keeps the load description or a short match list in chat. The vision handler uses the tool's loaded-image summary for full paths and avoids repeating them in the fields above it.
- Do not render unsanitized model or user content.

## Work Guidance

- Coordinate handler changes with message components and plugin message extensions.

## Verification

- Smoke-test message rendering for affected message types after changes.

## Child DOX Index

No child DOX files.
