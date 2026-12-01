# Process Step Rendered Extensions DOX

## Purpose

- Own frontend extensions that decorate or observe rendered process step elements and headers.

## Ownership

- Files in this folder own process step decoration and metadata attachment.

## Local Contracts

- JavaScript modules must export a default function.
- The default function receives `{ message, type, id, step, header, detail, log }`.
- `step` is the `.process-step` container element; `header` is `.process-step-header`; `detail` is `.process-step-detail`.
- Extensions may attach visual badges, progress indicators, or status attributes without disrupting core collapse/expand mechanics.
- Do not render unsanitized content.

## Work Guidance

- Avoid adding heavy synchronous DOM structures; defer detailed inspection to step expansion when feasible.

## Verification

- Smoke-test process step rendering and collapse/expand behavior with registered decorators.
