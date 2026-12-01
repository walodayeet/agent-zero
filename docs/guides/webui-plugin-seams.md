# WebUI component seams (plugin UI extensions)

Two mechanisms let a plugin change the WebUI without touching core files.

## 1. JavaScript extension points

A plugin ships `<plugin>/extensions/webui/<point>/<file>.js` exporting a default
function. The component calls it with one mutable context object; mutate the
object (or the DOM it points at) and the UI reflects it.

| point | payload | called | can |
|---|---|---|---|
| `get_message_handler` | `{type, id, defaultHandler, handler}` | before rendering an entry | replace the renderer |
| `message_before_render` | `{message, args, cancel}` | before a message handler runs | rewrite `args.heading/content/kvps/type`; `cancel = true` drops the entry |
| `message_rendered` | `{message, type, id, element}` | after an entry is drawn | decorate the finished DOM |
| `get_message_actions` | `{message, type, id, element, container, actionButtons, createActionButton}` | after drawing | add/replace action buttons |
| `get_process_step_types` | `{types}` | once | register custom step types |
| `process_step_rendered` | `{message, type, id, step, header, detail, log}` | after a step is drawn | decorate one step |
| `process_group_rendered` | `{group, header, message, complete, event}` | created/updated/completed | react to group lifecycle |
| `process_group_actions` | `{group, header, actions, message, complete}` | after a group is drawn | append buttons to the group header |
| `chat_row_rendered` | `{element, context, id}` | per sidebar chat row | decorate one row |
| `set_messages_before_loop` / `set_messages_after_loop` | render context | per render batch | adjust messages before/after a batch |
| `get_tool_message_handler` | `{tool_name, ...}` | per tool entry | replace a tool renderer |
| `apply_snapshot_before` | `{snapshot, willUpdateMessages, skip}` | per state snapshot | mutate or skip the snapshot |
| `message_rendered` hooks run for every entry; keep them cheap (streaming path). |

### Examples (shipped in `usr/plugins/a0_ui_seams`)

* `chat_row_rendered` — adds a "copy chat id" button to every row.
* `process_group_actions` — adds a "copy item ids" button to every process group.
* `get_message_actions` — adds a `seam` action button to messages.
* `message_before_render` — appends ` (seam)` to `info` headings.

To build your own: create the folder named after the point, export a default
function, keep it fail-open (`try/catch` around optional DOM), and never block on
network calls in streaming hooks.

## 2. HTML slots

Components declare `<x-extension id="slot-name"></x-extension>`; a plugin adds
`<plugin>/extensions/webui/<slot-name>/<file>.html` and it renders in place.

Existing slots include:

```
chat-top-start|end            chat-input-start|end
chat-input-box-start|end      chat-input-progress-start|end
chat-input-bottom-actions-start|end
chat-buttons-start|end        chat-more-actions-start|end    chat-nav-after
sidebar-start|end             sidebar-top-wrapper-start|end
sidebar-chats-list-start|end  chats-header-controls
sidebar-row-actions-menu      sidebar-quick-actions-main-start|end
sidebar-quick-actions-dropdown-start|end
sidebar-bottom-wrapper-start|end  sidebar-preferences-end  sidebar-extensions
welcome-screen-start|end      welcome-banners-start|end   welcome-actions-start|end
right-canvas-shell|toolbar|tabs|panels|empty-state (start|end variants)
settings-panels               page-head
plugins-list-header-buttons   plugins-list-dropdown-start|end
notification-header-actions-start
file-browser-settings|actions-menu|connection-fields
voice-settings-start|main|end   sync-status-end
```

Example: `a0_ui_seams/extensions/webui/chat-input-bottom-actions-end/seam_composer.html`
adds a composer button that inserts a canned prompt.

Slots are plain HTML with Alpine available (`x-data`, `$store`), so a plugin can
bind to any store without importing core modules.
