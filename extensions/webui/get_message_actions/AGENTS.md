# Get Message Actions Extensions DOX

## Purpose

- Own frontend extensions that contribute action buttons to rendered chat messages and process steps.

## Ownership

- Files in this folder own action button contributions for chat messages.

## Local Contracts

- JavaScript modules must export a default function.
- The default function receives `{ message, type, id, element, container, actionButtons, createActionButton }`.
- Modules may push or splice action buttons into `actionButtons` using `createActionButton(icon, text, handler)`.
- Standard action buttons follow the canonical order: Detail (`open_in_full`), Copy (`content_copy`), then Speak (`volume_up`). Custom buttons should be appended or inserted maintaining standard order.
- Action handlers must handle errors internally or allow them to be caught by the action button error feedback.

## Work Guidance

- Keep action handlers lightweight and asynchronous.
- Reconciled buttons are updated in-place via `syncActionButtons` across stream updates.

## Verification

- Smoke-test message action rendering on user, agent response, and process step messages.
