import base64
from pathlib import Path
import shutil
import subprocess

import pytest


def test_replay_terminal_paging_keeps_active_and_protected_rows():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")
    source = (Path(__file__).resolve().parents[1] / "webui/js/messages.js").read_text()
    pager = source[source.index("function getProcessGroupPageState("):source.index("\nfunction hasOutOfOrderRender(")]
    script = r'''
import assert from "node:assert/strict";
const PROCESS_GROUP_STEP_PAGE_SIZE = 50;
const _messageProcessGroups = new WeakMap(), _messageIsProcessStep = new WeakSet();
const _processGroupStepLimits = new Map(), _replayHiddenSteps = new Map();
let _renderedProcessGroupPages = new Map();
const getMessageCacheKey = m => m.id;
''' + pager + r'''
const group = {key: "group"};
const steps = Array.from({length: 35}, (_, i) => ({id: `s${i}`, type: "code_exe", heading: "terminal icon://done_all", kvps: {}}));
const pending = {id: "pending", type: "code_exe", heading: "running", kvps: {wait: false}};
const warning = {id: "warning", type: "warning"};
const error = {id: "error", type: "error"};
const response = {id: "answer", type: "response", kvps: {finished: true}};
const rows = [pending, ...steps.slice(0, 10), warning, error, ...steps.slice(10), response];
for (const row of rows) { _messageProcessGroups.set(row, group); if (row !== response) _messageIsProcessStep.add(row); }
initializeReplayPages(rows, 600);
let visible = getProcessGroupRenderMessages(rows);
assert.equal(_renderedProcessGroupPages.get("group").hidden, 21);
assert.ok([pending, warning, error, response].every(row => visible.includes(row)));
assert.deepEqual(visible.filter(x => x.type === "code_exe" && x !== pending).map(x => x.id), steps.slice(21).map(x => x.id));
const hidden = _replayHiddenSteps.get("group");
for (const row of _renderedProcessGroupPages.get("group").hiddenSteps.slice(-5)) hidden.delete(row.id);
const previouslyVisible = getProcessGroupRenderMessages(rows);
const late = {id: "late", type: "code_exe", heading: "terminal icon://done_all", kvps: {}};
_messageProcessGroups.set(late, group); _messageIsProcessStep.add(late); rows.splice(rows.length - 1, 0, late);
visible = getProcessGroupRenderMessages(rows);
assert.ok(previouslyVisible.every(row => visible.includes(row)), "stream insertion must never re-hide disclosed rows");
assert.ok(visible.includes(late));
steps[0].heading = "running";
visible = getProcessGroupRenderMessages(rows);
assert.ok(visible.includes(steps[0]), "newly active row must become visible");
steps[0].heading = "terminal icon://done_all";
assert.ok(getProcessGroupRenderMessages(rows).includes(steps[0]), "active row stays disclosed after completion");
const unready = {id:"unready",type:"code_exe",heading:"terminal icon://done_all",kvps:{background:"YES"}};
assert.equal(isReplayPageableTerminal(unready), false);
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)


def test_replay_disclosure_skips_only_filled_overscan():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")
    source = (Path(__file__).resolve().parents[1] / "webui/js/messages.js").read_text()
    fill = source[source.index("function scheduleTailFill("):source.index("\nexport function loadAdjacentMessageWindow(")]
    script = r'''
import assert from "node:assert/strict";
let _messageRenderGeneration = 1, _messageWindowIntentEpoch = 1;
let _messageWindowFollowTail = true, _messageRenderQueue = Promise.resolve();
let _messageWindow = {isAtTail:()=>true, hasOlder:true, baseRenderedCount:1, initialLimit:60};
const _renderedProcessGroupPages = new Map(), _replayHiddenSteps = new Map();
globalThis.CSS = {escape:s=>s};
globalThis.requestAnimationFrame = cb => cb();
''' + fill + r'''
async function scenario(height, mounted, replay) {
  _renderedProcessGroupPages.clear(); _replayHiddenSteps.clear();
  if (replay) { _renderedProcessGroupPages.set("g", {hidden:1}); _replayHiddenSteps.set("g", new Set(["x"])); }
  let firstChecked = false;
  const history = {clientHeight:600, scrollHeight:height, querySelector(selector) {
    if (selector.startsWith(".process-group")) return mounted ? {} : null;
    firstChecked = true; return null;
  }};
  scheduleTailFill(history, 1, 1); await _messageRenderQueue;
  return firstChecked;
}
assert.equal(await scenario(601,true,true), false, "filled mounted replay skips overscan");
assert.equal(await scenario(600,true,true), true, "genuine underfill keeps refill path");
assert.equal(await scenario(601,false,true), true, "off-window state cannot suppress refill");
assert.equal(await scenario(601,false,false), true, "ordinary path remains unchanged");
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MESSAGE_WINDOW_JS = PROJECT_ROOT / "webui" / "js" / "message-window.js"
SCROLLER_JS = PROJECT_ROOT / "webui" / "js" / "scroller.js"
PROCESS_GROUP_DOM_JS = (
    PROJECT_ROOT
    / "webui"
    / "components"
    / "messages"
    / "process-group"
    / "process-group-dom.js"
)
MESSAGE_COLLAPSE_JS = PROJECT_ROOT / "webui" / "js" / "message-collapse.js"


def test_response_updates_leave_scrolling_to_the_chat_viewport():
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the message-render regression.")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    draw_message = source[
        source.index("export function _drawMessage("):
        source.index("\nfunction renderStandaloneMessageContent(")
    ].replace("export function", "function", 1)
    script = f"""
import assert from "node:assert/strict";
let measurements = 0, scrolls = 0, renders = 0;
class Scroller {{
  constructor(body) {{ measurements++; void body.scrollHeight; }}
  reApplyScroll() {{ scrolls++; }}
}}
const renderStandaloneMessageContent = () => renders++;
const isMassRender = () => false;
const _windowedRender = false;
{draw_message}

function update(mainClass, expanded) {{
  const body = {{ dataset: {{}}, scrollTop: 8,
    get scrollHeight() {{
      assert.notEqual(mainClass, "message-agent-response",
        "response updates must not force layout for an inner scroll viewport");
      return 100;
    }},
  }};
  const message = {{
    classList: {{ contains: name => name === "expanded" && expanded, remove() {{}} }},
    querySelector: selector => selector === ".message-body" ? body : null,
  }};
  _drawMessage({{
    messageContainer: {{ querySelector: () => message }},
    mainClass, content: "streaming content", markdown: true,
  }});
  return body;
}}

update("message-agent-response", true);
update("message-agent-response", false);
assert.equal(measurements, 0);
assert.equal(scrolls, 0);
update("message-default", true);
assert.equal(scrolls, 1, "other standalone messages must retain auto-scroll");
assert.equal(update("message-default", false).scrollTop, 0);
assert.equal(measurements, 2);
assert.equal(renders, 4, "scroll changes must not skip content rendering");
"""
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)


def test_text_editor_and_code_execution_keep_memory_search_in_the_process_group():
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the message-window regression.")

    module_url = "data:text/javascript;base64," + base64.b64encode(
        MESSAGE_WINDOW_JS.read_bytes()
    ).decode("ascii")
    script = f"""
import assert from "node:assert/strict";
import {{ MessageWindow, PROCESS_STEP_TYPES, classifyMessageRenderUnits }} from {module_url!r};

for (const type of ["code_exe", "text_editor", "custom_plugin_step"]) {{
  const classify = messages => classifyMessageRenderUnits(messages, new Set([...PROCESS_STEP_TYPES, type]));
  const logs = [{{ no: 0, type: "user" }}, {{ no: 1, type: "agent" }},
    ...Array.from({{ length: 65 }}, (_, i) => ({{ no: i + 2, type }}))];
  const windowed = new MessageWindow({{
    getUnitKeys: messages => classify(messages).map(unit => unit.key),
  }});
  windowed.reset(logs);
  windowed.merge([{{ no: 67, type: "util", heading: "Searching memories..." }}]);
  const units = classify(windowed.visibleMessages());
  assert.equal(units.length, 67, `${{type}} must retain the whole process group`);
  assert.ok(units.every(unit => unit.group === units[0].group && unit.isStep),
    `${{type}} must keep memory search inside the substantive group`);

  const prefixed = classify([{{ type: "util" }}, {{ type }}]);
  assert.ok(prefixed[0].group && prefixed[0].group === prefixed[1].group);
  const completed = classify([
    {{ type }}, {{ type: "response", agentno: 0 }}, {{ type: "util" }},
  ]);
  assert.equal(completed[0].group, completed[1].group);
  assert.equal(completed[2].group, null, "post-response utilities must stay separate");
  const sequence = classify([
    {{ id: "first", type }}, {{ id: "answer", type: "response" }},
    {{ id: "second", type }}, {{ id: "answer2", type: "response" }},
    {{ id: "answer3", type: "response" }},
  ]);
  assert.equal(sequence[0].group, sequence[1].group);
  assert.notEqual(sequence[1].group, sequence[2].group);
  assert.equal(sequence[2].group, sequence[3].group);
  assert.notEqual(sequence[4].group, sequence[3].group, "consecutive answers must use distinct groups");
assert.equal(sequence[3].group.turnFinal, false);
assert.equal(sequence[4].group.turnFinal, true);
}}
const segmented = classifyMessageRenderUnits([
  {{ type: "user", timestamp: 100 }},
  {{ id: "g1", type: "agent", timestamp: 101 }},
  {{ id: "r1", type: "response", timestamp: 102 }},
  {{ id: "tool1", type: "code_exe", timestamp: 103 }},
  {{ id: "g2", type: "agent", timestamp: 104 }},
  {{ id: "r2", type: "response", timestamp: 105 }},
  {{ id: "tool2", type: "code_exe", timestamp: 106 }},
  {{ id: "g3", type: "agent", timestamp: 107 }},
  {{ id: "r3", type: "response", timestamp: 110, kvps: {{ response_completed_at: 120 }} }},
], new Set([...PROCESS_STEP_TYPES, "code_exe"]));
assert.equal(segmented[1].group.turnFinal, false);
assert.equal(segmented[3].group.turnFinal, false);
assert.equal(segmented[6].group.turnFinal, true);
assert.equal(segmented[6].group.turnSteps, 2);
assert.equal(segmented[6].group.turnStart, 100);
assert.equal(segmented[6].group.turnEnd, 120, "completion time includes final stream duration");
const legacy = classifyMessageRenderUnits([
  {{ type: "user", timestamp: 100 }},
  {{ id: "g", type: "agent", timestamp: 101 }},
  {{ id: "r", type: "response", timestamp: 110 }},
]);
assert.equal(legacy[1].group.turnEnd, 110, "legacy replay uses response creation timestamp");
const replay = new MessageWindow({{ getUnitKeys: rows => classifyMessageRenderUnits(rows).map(unit => unit.key) }});
replay.reset([
  {{ no: 0, type: "user", timestamp: 100 }},
  {{ no: 1, id: "g", type: "agent", timestamp: 101 }},
  {{ no: 2, id: "r", type: "response", timestamp: 110, kvps: {{ response_completed_at: 120 }} }},
]);
assert.equal(classifyMessageRenderUnits(replay.visibleMessages())[1].group.turnEnd, 120,
  "replayed final stream retains its completion time");
"""
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)


def test_message_window_keeps_tail_and_pages_bidirectionally():
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the message-window regression.")

    source = MESSAGE_WINDOW_JS.read_bytes()
    module_url = "data:text/javascript;base64," + base64.b64encode(source).decode("ascii")
    script = f"""
import {{ MessageWindow, PROCESS_STEP_TYPES, classifyMessageRenderUnits }} from {module_url!r};

function assert(condition, message) {{
  if (!condition) throw new Error(message);
}}

const pluginBackedGroup = [
  {{ no: 1, id: "step-1", type: "info" }},
  {{ no: 2, id: "step-2", type: "agent" }},
  {{ no: 3, id: "step-3", type: "code_exe" }},
  {{ no: 4, id: "step-4", type: "agent" }},
  {{ no: 5, id: "step-5", type: "code_exe" }},
  {{ no: 6, id: "response-1", type: "response", agentno: 0 }},
];
const pluginBackedUnits = classifyMessageRenderUnits(pluginBackedGroup, new Set([...PROCESS_STEP_TYPES, "code_exe"]));
assert(
  pluginBackedUnits.every((unit) => unit.key === pluginBackedUnits[0].key),
  "code execution records must remain inside their surrounding process group",
);
assert(
  pluginBackedUnits.filter((unit) => unit.isStep).length === 5,
  "the root response must close the group without becoming a process step",
);

const prefixedUtilityGroup = [
  {{ no: 20, type: "util" }},
  {{ no: 21, type: "util" }},
  {{ no: 22, type: "agent", id: "agent-with-prefix" }},
  {{ no: 23, type: "response", id: "agent-with-prefix", agentno: 0 }},
];
const prefixedUtilityUnits = classifyMessageRenderUnits(prefixedUtilityGroup);
assert(
  prefixedUtilityUnits.every((unit) => unit.key === prefixedUtilityUnits[0].key),
  "utilities immediately before a real process step must stay in that group",
);

const utilityOnlyResponse = [
  {{ no: 30, type: "util" }},
  {{ no: 31, type: "util" }},
  {{ no: 32, type: "response", id: "response-without-step", agentno: 0 }},
  {{ no: 33, type: "util" }},
  {{ no: 34, type: "user", id: "next-user" }},
];
const utilityOnlyUnits = classifyMessageRenderUnits(utilityOnlyResponse);
assert(
  utilityOnlyUnits.every((unit) => unit.group === null && !unit.isStep),
  "orphan utilities must not create or reopen a process group around a response",
);

const sharedIdGroup = new MessageWindow({{ initialLimit: 60 }});
const sharedIdKeys = sharedIdGroup.merge([
  {{ no: 1, id: "shared-run-id", type: "agent", content: "final generation" }},
  {{ no: 2, id: "shared-run-id", type: "response", content: "final response" }},
]);
assert(
  sharedIdKeys.has("id:shared-run-id:type:response"),
  "merge must report a newly added step",
);
const updatedSharedIdKeys = sharedIdGroup.merge([
  {{ no: 2, id: "shared-run-id", type: "response", content: "updated response" }},
]);
assert(
  updatedSharedIdKeys.size === 0,
  "merge must not report an existing record update as newly added",
);
assert(sharedIdGroup.size === 2, "a shared id must not merge GEN and response records");
assert(
  sharedIdGroup.visibleMessages().map((entry) => entry.type).join(",") ===
    "agent,response",
  "replay must retain the final GEN immediately before its response",
);
sharedIdGroup.merge([
  {{ no: 2, id: "shared-run-id", type: "response", content: "updated response" }},
]);
assert(sharedIdGroup.size === 2, "updates to one typed record must not duplicate it");
assert(
  sharedIdGroup.visibleMessages().at(-1).content === "updated response",
  "typed cache keys must still replace updates to the same message",
);

const logs = Array.from({{ length: 1000 }}, (_, no) => ({{
  no,
  type: no % 20 === 0 ? "user" : "tool",
  content: `log-${{no}}`,
}}));
const windowed = new MessageWindow({{ initialLimit: 60, pageSize: 60, maxWindow: 120 }});
windowed.reset(logs);

assert(windowed.start === 940 && windowed.end === 1000, "initial render must start at the tail");
assert(windowed.visibleMessages()[0].no === 940, "tail slice must be ordered");
assert(windowed.olderCount === 940 && windowed.newerCount === 0, "tail counts must be accurate");
windowed.showTail(15);
assert(windowed.start === 985 && windowed.end === 1000, "adaptive tail retains all cached records");
assert(windowed.olderCount === 985 && windowed.hasOlder, "adaptive tail exposes older cached records");
windowed.shiftOlder();
assert(windowed.visibleStart < 985 && windowed.visibleEnd === 1000, "older paging reaches records outside adaptive tail");
windowed.showTail();

const unordered = new MessageWindow({{ initialLimit: 3, pageSize: 2, maxWindow: 4 }});
unordered.reset([logs[2], logs[0], logs[1]]);
assert(unordered.visibleMessages().map((entry) => entry.no).join(",") === "0,1,2", "out-of-order records must be sorted once");

const groupedLogs = Array.from({{ length: 300 }}, (_, no) => ({{
  no,
  unit: no >= 135 && no < 195 ? "large-process-group" : `entry-${{no}}`,
}}));
const groupedWindow = new MessageWindow({{
  initialLimit: 60,
  pageSize: 60,
  maxWindow: 120,
  getUnitKeys: (messages) => messages.map((message) => message.unit),
}});
groupedWindow.reset(groupedLogs);
groupedWindow.shiftOlder();
assert(groupedWindow.visibleStart === 135 && groupedWindow.visibleEnd === 300, "a page boundary must expand to the complete process group");
assert(groupedWindow.visibleMessages().filter((message) => message.unit === "large-process-group").length === 60, "a process group must never be split across the window");
groupedWindow.shiftOlder();
assert(groupedWindow.visibleStart === 120 && groupedWindow.visibleEnd === 240, "older paging must retain the whole intersecting group");
groupedWindow.shiftNewer();
assert(groupedWindow.visibleStart === 135 && groupedWindow.visibleEnd === 300, "newer paging must restore the whole-group tail range");

windowed.shiftOlder();
assert(windowed.start === 880 && windowed.end === 1000, "first older page should retain the tail overlap");
windowed.shiftOlder();
assert(windowed.start === 820 && windowed.end === 940, "older paging must retain exactly the adjacent page");
assert(windowed.hasOlder && windowed.hasNewer, "a historical window must page in both directions");

windowed.shiftNewer();
assert(windowed.start === 880 && windowed.end === 1000, "newer paging must reverse the older-page swap exactly");
assert(windowed.renderedCount === 120, "a shifted window must contain exactly two pages");

windowed.showHead();
assert(windowed.start === 0 && windowed.end === 60, "the initial head view must contain one page");
windowed.shiftNewer();
assert(windowed.start === 0 && windowed.end === 120, "the first forward shift must retain page A and append page B");
windowed.shiftNewer();
assert(windowed.start === 60 && windowed.end === 180, "the second forward shift must retain B and append C");
windowed.shiftNewer();
assert(windowed.start === 120 && windowed.end === 240, "the third forward shift must retain C and append D");
windowed.shiftOlder();
assert(windowed.start === 60 && windowed.end === 180, "a reverse shift must restore B beside C");
windowed.shiftOlder();
assert(windowed.start === 0 && windowed.end === 120, "a second reverse shift must restore A beside B");

windowed.showTail();
windowed.shiftOlder();
assert(windowed.start === 880 && windowed.end === 1000, "tail paging must restore a two-page live window");

windowed.merge(Array.from({{ length: 20 }}, (_, offset) => ({{
  no: 1000 + offset,
  type: "tool",
  content: `new-${{offset}}`,
}})));
assert(windowed.end === 1020, "live tail appends must remain visible");
assert(windowed.compactTailIfNeeded(), "an oversized live window must compact");
assert(windowed.start === 900 && windowed.end === 1020, "compaction must retain two complete tail pages");
assert(windowed.renderedCount === 120, "tail compaction must use the same two-page bound");

windowed.merge([{{ no: 1019, type: "response", content: "updated" }}]);
const updated = windowed.visibleMessages().at(-1);
assert(updated.type === "response" && updated.content === "updated", "existing log updates must replace cached data");

windowed.reset(logs);
windowed.merge([{{ no: 1000, type: "tool", content: "unread" }}], {{ followTail: false }});
assert(windowed.end === 1000, "an unfollowed live append must not move the visible window");
assert(windowed.newerCount === 1, "an unfollowed live append must remain available as a newer page");
"""
    subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        text=True,
    )


def test_warning_replay_prefers_classified_process_group():
    messages = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text(
        encoding="utf-8"
    )
    warning_handler = messages.split(
        "export function drawMessageWarning", maxsplit=1
    )[1].split("export function drawMessageError", maxsplit=1)[0]

    assert "arguments[0][PROCESS_GROUP_RENDER_INFO]" in warning_handler
    assert "getLastProcessGroup(false)" in warning_handler


def test_collapsed_process_details_are_deferred_and_discarded():
    messages = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text(
        encoding="utf-8"
    )
    process_group_dom = (
        PROJECT_ROOT
        / "webui"
        / "components"
        / "messages"
        / "process-group"
        / "process-group-dom.js"
    ).read_text(encoding="utf-8")

    assert "detailPending: !shouldRenderDetail" in messages
    assert "discardProcessStepDetail(step)" in messages
    assert 'step.__renderDetail !== "function"' in messages
    assert "estimateKvpTextSize(kvps)" in messages
    assert "kvps: expanded ? kvps : null" in messages
    assert "await Promise.allSettled(pending)" in process_group_dom
    assert "step.__setExpanded(shouldExpandStep)" in process_group_dom


def test_user_messages_share_collapse_behavior_without_clipping_attachments():
    messages = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text(
        encoding="utf-8"
    )
    message_css = (PROJECT_ROOT / "webui" / "css" / "messages.css").read_text(
        encoding="utf-8"
    )
    action_button_css = (
        PROJECT_ROOT
        / "webui"
        / "components"
        / "messages"
        / "action-buttons"
        / "simple-action-buttons.css"
    ).read_text(encoding="utf-8")

    assert 'contentSelector = ":scope > .message-body"' in messages
    assert 'collapseContent?.classList.add("message-collapse-content")' in messages
    assert 'refreshCollapsibleMessageOverflow(history)' in messages
    assert 'refreshCollapsibleMessageOverflow(entry.target)' in messages
    assert 'measureMessageCollapseOverflow(collapseContent' in messages
    assert '":scope > .message-text",\n  );' in messages
    assert "attachmentsContainer.classList.add(\"attachments-container\")" in messages
    assert ".message.message-collapsible .message-collapse-content" in message_css
    assert ".message.message-agent-response.message-collapsible" in message_css
    assert ".attachments-container.message-collapse-content" not in message_css
    assert ".message-user .step-action-buttons .expand-btn" in action_button_css
    assert "order: 1" in action_button_css


def test_message_collapse_ignores_hidden_replay_geometry_and_real_short_text():
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the collapse regression.")

    source = MESSAGE_COLLAPSE_JS.read_bytes()
    module_url = "data:text/javascript;base64," + base64.b64encode(source).decode(
        "ascii"
    )
    script = f"""
import {{ measureMessageCollapseOverflow }} from {module_url!r};

function assert(condition, message) {{
  if (!condition) throw new Error(message);
}}

let historyWidth = 0;
const history = {{
  get clientWidth() {{ return historyWidth || 24; }},
}};
const content = {{
  isConnected: true,
  clientWidth: 210,
  clientHeight: 34,
  scrollHeight: 280,
  getBoundingClientRect: () => ({{ width: 210 }}),
  closest: (selector) => selector === "#chat-history" ? history : null,
}};
globalThis.getComputedStyle = (element) => ({{
  fontSize: "16px",
  paddingLeft: element === history ? "12px" : "0px",
  paddingRight: element === history ? "12px" : "0px",
}});

assert(
  measureMessageCollapseOverflow(content) === null,
  "zero-width replay staging must not mark short text as overflowing",
);

historyWidth = 800;
content.scrollHeight = 34;
assert(
  measureMessageCollapseOverflow(content) === false,
  "a laid-out one-line message must not expose Show More",
);

content.clientHeight = 240;
content.scrollHeight = 420;
assert(
  measureMessageCollapseOverflow(content) === true,
  "a body taller than the collapsed preview must expose Show More",
);
assert(
  measureMessageCollapseOverflow(content, {{ expanded: true }}) === true,
  "expanded long bodies must retain their Show Less control",
);
"""
    subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        text=True,
    )


def test_process_groups_are_atomic_and_page_steps_in_fifties():
    messages = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text(
        encoding="utf-8"
    )
    group_css = (
        PROJECT_ROOT
        / "webui"
        / "components"
        / "messages"
        / "process-group"
        / "process-group.css"
    ).read_text(encoding="utf-8")

    assert "const PROCESS_GROUP_STEP_PAGE_SIZE = 50" in messages
    assert 'classifyMessageRenderUnits(messages, _processStepTypes)' in messages
    assert "getUnitKeys: getMessageRenderUnitKeys" in messages
    assert "getProcessGroupRenderMessages(windowMessages)" in messages
    assert "const addedMessageKeys = _messageWindow.merge" in messages
    assert "addedMessageKeys.has(getMessageCacheKey(message))" in messages
    assert 'button.className = "process-group-show-more"' in messages
    assert "current + PROCESS_GROUP_STEP_PAGE_SIZE" in messages
    assert "group.dataset.fullStartTimestamp" in messages
    assert 'else if (log.type === "util")' in messages
    assert 'group?.classList.contains("utility-only")' in messages
    assert "allowCompletedGroup: false" in messages
    assert ".process-group.utility-only {" in group_css
    assert ".show-utility-messages .process-group.utility-only" in group_css
    assert ".process-group.utility-only[hidden]" not in group_css
    assert ".process-group-show-more" in group_css
    show_more_css = group_css.split(".process-group-show-more {", 1)[1].split(
        "}", 1
    )[0]
    assert "text-decoration: none" in show_more_css
    assert "opacity: 0.7" in show_more_css
    assert "text-decoration: underline" not in show_more_css


def test_detail_preferences_await_materialization_and_select_current_step():
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the detail-mode regression.")

    source = PROCESS_GROUP_DOM_JS.read_text(encoding="utf-8").replace(
        'import { store as preferencesStore } from '
        '"/components/sidebar/bottom/preferences/preferences-store.js";\n',
        'const preferencesStore = { detailMode: "current", showUtils: false };\n',
    )
    module_url = "data:text/javascript;base64," + base64.b64encode(
        source.encode("utf-8")
    ).decode("ascii")
    script = f"""
import {{ applyModeSteps }} from {module_url!r};

function assert(condition, message) {{
  if (!condition) throw new Error(message);
}}

function makeClasses(initial = []) {{
  const values = new Set(initial);
  return {{
    contains: (name) => values.has(name),
    toggle(name, force) {{
      if (force) values.add(name);
      else values.delete(name);
    }},
  }};
}}

function makeStep(name, util = false) {{
  const step = {{
    name,
    classList: makeClasses(util ? ["message-util"] : []),
    detailReady: false,
  }};
  step.__setExpanded = (expanded) => new Promise((resolve) => {{
    queueMicrotask(() => {{
      step.classList.toggle("expanded", expanded);
      step.detailReady = expanded;
      resolve();
    }});
  }});
  return step;
}}

function makeGroup(steps, complete = false) {{
  const group = {{
    steps,
    complete,
    classList: makeClasses(),
    hasAttribute: (name) => complete && name === "data-group-complete",
    querySelector: (selector) =>
      selector === ".process-group-response" ? group.response || null : null,
    querySelectorAll: (selector) => selector === ".process-step" ? steps : [],
  }};
  group.__setExpanded = async (expanded) => {{
    group.classList.toggle("expanded", expanded);
  }};
  return group;
}}

const completedSteps = [makeStep("old")];
const currentSteps = [makeStep("first"), makeStep("current"), makeStep("util", true)];
const groups = [makeGroup(completedSteps, true), makeGroup(currentSteps)];
const history = {{
  dataset: {{ messageWindowEnd: "100", messageWindowTotal: "100" }},
  querySelectorAll: (selector) => selector === ".process-group" ? groups : [],
}};
globalThis.document = {{
  getElementById: (id) => id === "chat-history" ? history : null,
}};

await applyModeSteps("expanded", false);
assert(
  [...completedSteps, ...currentSteps].every((step) => step.detailReady),
  "ALL must await every visible step detail",
);

await applyModeSteps("collapsed", false);
assert(
  [...completedSteps, ...currentSteps].every((step) => !step.detailReady),
  "NO must collapse every visible step",
);

// A streaming answer does not close its group for detail selection.
groups[1].response = {{ getAttribute: (name) => name === "data-response-pending" ? "1" : null }};

await applyModeSteps("current", false);
assert(!completedSteps[0].detailReady, "STEP must not open completed history");
assert(!currentSteps[0].detailReady, "STEP must collapse older active steps");
assert(currentSteps[1].detailReady, "STEP must materialize the current visible step");
assert(!currentSteps[2].detailReady, "hidden utility steps must not become current");

history.dataset.messageWindowEnd = "50";
await applyModeSteps("current", false);
assert(
  currentSteps.every((step) => !step.detailReady),
  "STEP must not treat a historical window boundary as the live current step",
);
"""
    subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        text=True,
    )


def test_virtual_rebuild_cancels_stale_scroller_effects():
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the scroller regression.")

    source = SCROLLER_JS.read_bytes()
    module_url = "data:text/javascript;base64," + base64.b64encode(source).decode(
        "ascii"
    )
    script = f"""
import {{ cancelPendingScroll }} from {module_url!r};

function assert(condition, message) {{
  if (!condition) throw new Error(message);
}}

let delayedScrollRan = false;
const timeoutId = setTimeout(() => {{ delayedScrollRan = true; }}, 30);
const element = {{
  dataset: {{
    scrollerTimeout: String(Number(timeoutId)),
    scrollerReapplySnapshot: "200",
    scrollingTo: "900",
  }},
  scrollTop: 240,
  scrollCalls: [],
  scrollTo(options) {{ this.scrollCalls.push(options); }},
}};

cancelPendingScroll(element);
await new Promise((resolve) => setTimeout(resolve, 60));

assert(!delayedScrollRan, "a stale delayed auto-scroll must be canceled");
assert(element.scrollCalls.length === 1, "an in-flight smooth scroll must be stopped");
assert(element.scrollCalls[0].top === 240, "canceling must retain the current offset");
assert(!("scrollerTimeout" in element.dataset), "timeout state must be cleared");
assert(!("scrollingTo" in element.dataset), "smooth-scroll state must be cleared");
"""
    subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        text=True,
    )


def test_virtual_window_preserves_live_and_navigation_contracts():
    messages = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text(
        encoding="utf-8"
    )
    message_css = (PROJECT_ROOT / "webui" / "css" / "messages.css").read_text(
        encoding="utf-8"
    )
    navigation = (
        PROJECT_ROOT
        / "webui"
        / "components"
        / "chat"
        / "navigation"
        / "chat-navigation-store.js"
    ).read_text(encoding="utf-8")

    assert "_messageRenderGeneration" in messages
    assert "result: { element: null, virtualized: true, dontScroll: true }" in messages
    assert 'scrollMessageWindowToEdge("start")' in navigation
    assert 'scrollMessageWindowToEdge("end")' in navigation
    assert 'loadAdjacentMessageWindow("older")' in navigation
    assert 'loadAdjacentMessageWindow("newer")' in navigation
    assert "_messageWindowFollowTail" in messages
    assert "hasUserScrollIntent" in messages
    assert "cancelPendingScroll(history)" in messages
    assert "createMessageWindowStagingHistory(history)" in messages
    assert "history.replaceChildren(...stagedChildren)" in messages
    assert 'element.classList.add("message-window-restored")' in messages
    assert "createMessageWindowIndicator" in messages
    assert 'document.createElement("div")' in messages
    assert "Loading ${label} messages" in messages
    assert "Load ${Math.min" not in messages
    assert "overflow-anchor: auto" in message_css
    # A transition on the scrolling container is a style-recalc/jank source and
    # nothing uses it; the window swap disables anchoring inline instead.
    assert "transition: all 0.3s ease" not in message_css
    assert "history.style.overflowAnchor" in messages
    assert ".message-container.message-window-restored" in message_css


def test_an_older_row_is_never_appended_below_newer_steps():
    """A re-created earlier row must not land under the current turn's steps.

    `appendToMessageGroup` only appends, so a pruned/re-sent earlier message (the
    previous turn's answer) was re-appended after the live process steps and read
    as if the new turn had already answered. The batch path must detect that case
    and rebuild the window in log order instead.
    """
    messages = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text(
        encoding="utf-8"
    )

    assert "function hasOutOfOrderRender(" in messages
    # Compares against the newest row already on screen, per message key.
    assert 'querySelectorAll("[data-log-no]")' in messages
    assert "const newestRendered = Math.max(...renderedNos);" in messages
    # The guard runs before the incremental batch and forces the ordered rebuild.
    guard_at = messages.index("hasOutOfOrderRender(renderMessages, history)")
    batch_at = messages.index("await renderMessageBatch(renderMessages")
    assert guard_at < batch_at, "out-of-order guard must run before the batch render"
    assert messages.index('preserveScroll: !followTail,', guard_at) < batch_at
    # Filtered/visible rows only: paged-away steps never get DOM nodes.
    assert "_messageWindow.isKeyVisible(key)" in messages


def test_a_new_turn_answer_never_reuses_the_previous_turns_bubble():
    """A new response id must not overwrite the previous turn's answer.

    `drawMessageResponse` reused `:scope > .process-group-response` regardless of
    its id and then renamed it to the new message id: a new answer replaced the
    old bubble above it and never appeared below. The log number alone cannot
    separate a trailing step from a new turn's first step; the rendered user
    message's own message-group is the real divider.
    """
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the answer-takeover regression.")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    draw_response = source[
        source.index("export function drawMessageResponse("):
        source.index("\nexport function drawMessageModelSetupGate(")
    ].replace("export function", "function", 1)
    group_resolver = source[
        source.index("function getLastProcessGroup("):
        source.index("\nfunction getOrCreateProcessGroup(")
    ]
    group_factory = source[
        source.index("function getOrCreateProcessGroup("):
        source.index("\nexport function buildDetailPayload(")
    ]

    harness = r"""
import assert from "node:assert/strict";

const idIndex = new Map();
const createdGroups = [];
const appended = [];
let lastMessageGroup = null;

function matchesSpec(element, spec) {
  if (!spec.startsWith(".")) return false;
  return spec.slice(1).split(".").every((name) => element.classes.has(name));
}

class El {
  constructor(tagName = "div") {
    this.tagName = tagName.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attrs = new Map();
    this.classes = new Set();
    this.dataset = {};
    this.style = {};
    this.textContent = "";
    this._id = "";
    this.__order = 0;
  }
  get id() { return this._id; }
  set id(value) { this._id = String(value); idIndex.set(this._id, this); }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  get classList() {
    const classes = this.classes;
    return {
      add: (...names) => names.forEach((name) => classes.add(name)),
      remove: (...names) => names.forEach((name) => classes.delete(name)),
      contains: (name) => classes.has(name),
      toggle(name, force) {
        const next = force === undefined ? !classes.has(name) : Boolean(force);
        if (next) classes.add(name); else classes.delete(name);
        return next;
      },
    };
  }
  appendChild(child) { this.children.push(child); child.parentNode = this; return child; }
  insertBefore(child, before) {
    const index = before ? this.children.indexOf(before) : -1;
    if (index < 0) this.children.push(child);
    else this.children.splice(index, 0, child);
    child.parentNode = this;
    return child;
  }
  getAttribute(name) { return this.attrs.has(name) ? this.attrs.get(name) : null; }
  setAttribute(name, value) { this.attrs.set(name, String(value)); }
  hasAttribute(name) { return this.attrs.has(name); }
  removeAttribute(name) { this.attrs.delete(name); }
  descendants() {
    return this.children.flatMap((child) => [child, ...child.descendants()]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  querySelectorAll(selector) {
    if (selector === "[data-log-no]") {
      return this.descendants().filter((el) => el.dataset.logNo !== undefined);
    }
    const scoped = selector.match(/^:scope > (.+)$/);
    if (scoped) {
      return this.children.filter((child) => matchesSpec(child, scoped[1]));
    }
    if (selector.startsWith(".")) {
      return this.descendants().filter((el) => matchesSpec(el, selector));
    }
    return [];
  }
}

const history = new El("div");
history.id = "chat-history";

const preferencesStore = { detailMode: "expanded" };
const PROCESS_GROUP_RENDER_INFO = Symbol("render-info");
let _scrollOnNextProcessGroup = null;

globalThis.document = {
  createElement: (tagName) => new El(tagName),
  getElementById(id) { return id === "chat-history" ? history : null; },
};

function getChatHistoryEl() { return history; }
function getChatHistoryElementById(id) { return idIndex.get(id) || null; }
function getLastMessageGroup() { return lastMessageGroup; }
function isProcessGroupComplete(group) {
  if (group.hasAttribute("data-group-complete")) return true;
  if (history.dataset.turnActive === "1") return false;
  const response = group.querySelector(".process-group-response");
  if (!response) return false;
  if (response.getAttribute("data-response-pending") === "1") return false;
  return true;
}
function createProcessGroup(id) {
  const group = new El("div");
  group.id = "process-group-" + id;
  group.classList.add("process-group");
  createdGroups.push(group);
  return group;
}
function appendToMessageGroup(container, position = "left", forceNewGroup = false) {
  appended.push(container);
  if (forceNewGroup || !lastMessageGroup) {
    const messageGroup = new El("div");
    messageGroup.classList.add("message-group", `message-group-${position}`);
    messageGroup.setAttribute("data-group-type", position);
    messageGroup.appendChild(container);
    history.appendChild(messageGroup);
    lastMessageGroup = messageGroup;
  } else {
    lastMessageGroup.appendChild(container);
  }
}
function updateProcessGroupHeader() {}
function scheduleStepCollapse() {}
function _drawMessage() { return new El("div"); }
function setupCollapsible() {}
function isMassRender() { return false; }
function createActionButton() { return null; }
function copyToClipboard() {}
function getStepTitle() { return ""; }
function drawProcessStep() { return { element: null }; }
const ttsService = { speak() {} };

function makeGroup({ id, complete = false, responses = [], steps = [] }) {
  const group = new El("div");
  group.id = "process-group-" + id;
  group.classList.add("process-group");
  if (complete) group.setAttribute("data-group-complete", "true");
  responses.forEach((response) => group.appendChild(response));
  steps.forEach((step) => group.appendChild(step));
  return group;
}
function makeResponse(id, text) {
  const element = new El("div");
  element.classList.add("process-group-response");
  element.id = "message-" + id;
  element.textContent = text;
  return element;
}
function makeStep(no) {
  const step = new El("div");
  step.classList.add("process-step");
  step.dataset.logNo = String(no);
  return step;
}
function mountAsLast(container) {
  const messageGroup = new El("div");
  messageGroup.appendChild(container);
  lastMessageGroup = messageGroup;
  return messageGroup;
}
"""

    scenarios = r"""
// --- Turn A is finished; its answer bubble lives in a completed group. ---
const responseA = makeResponse("A", "old answer");
const groupA = makeGroup({
  id: "a", complete: true, responses: [responseA], steps: [makeStep(40)],
});
const aiA = new El("div");
aiA.classList.add("ai-container", "has-process-group");
aiA.appendChild(groupA);
mountAsLast(aiA);

// The next turn's answer arrives with a new id while its group has no DOM yet.
// The classifier assigns a root response to the preceding process unit, so even a
// new turn's answer can name the PREVIOUS (completed) group in its render info.
drawMessageResponse({
  id: "B", type: "response", content: "new answer",
  kvps: { finished: true }, agentno: 0,
  [PROCESS_GROUP_RENDER_INFO]: { id: "a", key: "process:a" },
});

assert.equal(responseA.id, "message-A", "the previous answer kept its identity");
assert.equal(responseA.textContent, "old answer", "the previous answer text is untouched");
assert.equal(groupA.querySelectorAll(".process-group-response").length, 1,
  "the completed group still holds only its own answer");
assert.equal(createdGroups.length, 1, "the new answer gets its own group");
// The fresh group must NOT inherit the escaped group's render identity: that
// would duplicate `process-group-a` in the DOM and reuse its anchor key.
assert.equal(createdGroups[0].id, "process-group-B",
  "fresh group takes the new response id");
assert.notEqual(createdGroups[0].id, groupA.id,
  "fresh group id is unique against the group it escaped");
assert.equal(createdGroups[0].dataset.renderGroupKey, undefined,
  "fresh group does not reuse the escaped group's anchor key");
assert.equal(createdGroups[0].hasAttribute("data-group-complete"), false,
  "the new answer's group is not a completed one");
const responseB = createdGroups[0].querySelector(".process-group-response");
assert.ok(responseB, "the new answer is rendered in the new group");
assert.equal(responseB.id, "message-B");
assert.notEqual(responseB, responseA, "the new answer is a separate element");

// --- Completed group with no answer yet: the late answer still joins it. ---
createdGroups.length = 0;
const groupLate = makeGroup({ id: "late", complete: true, steps: [makeStep(60)] });
const aiLate = new El("div");
aiLate.classList.add("ai-container", "has-process-group");
aiLate.appendChild(groupLate);
mountAsLast(aiLate);

drawMessageResponse({
  id: "late-answer", type: "response", content: "late answer",
  kvps: { finished: true }, agentno: 0,
  [PROCESS_GROUP_RENDER_INFO]: { id: "late", key: "process:late" },
});

assert.equal(createdGroups.length, 0, "a late answer of the same turn stays in its group");
assert.equal(
  groupLate.querySelector(".process-group-response")?.id,
  "message-late-answer",
);

// --- A live turn's open group already holds a different answer item. ---
createdGroups.length = 0;
appended.length = 0;
history.dataset.turnActive = "1";
const responseOld = makeResponse("old", "open answer");
const groupOpen = makeGroup({ id: "open", complete: false, responses: [responseOld] });
const aiOpen = new El("div");
aiOpen.classList.add("ai-container", "has-process-group");
aiOpen.appendChild(groupOpen);
mountAsLast(aiOpen);

const appendedBeforeNext = appended.length;
drawMessageResponse({
  id: "next", type: "response", content: "next answer",
  kvps: { finished: true }, agentno: 0,
});

assert.equal(responseOld.id, "message-old", "the open answer must not be renamed");
assert.equal(responseOld.textContent, "open answer", "the old answer text is unchanged");
assert.equal(groupOpen.querySelectorAll(".process-group-response").length, 1,
  "the prior active group keeps exactly its original response");
assert.equal(createdGroups.length, 1, "a different response id forces a fresh process group");
const groupNext = createdGroups[0];
assert.notEqual(groupNext, groupOpen);
assert.equal(groupNext.id, "process-group-next");
const responseNext = groupNext.querySelector(".process-group-response");
assert.ok(responseNext, "the new answer is inside its own group");
assert.equal(responseNext.id, "message-next");
assert.equal(responseNext.textContent, "");
assert.equal(appended.length - appendedBeforeNext, 1,
  "the fresh group is appended as a new left message-group");
const oldLeftGroup = aiOpen.parentNode;
const newLeftGroup = appended.at(-1).parentNode;
assert.notEqual(newLeftGroup, oldLeftGroup, "new answer has a separate left message-group");
assert.equal(newLeftGroup.getAttribute("data-group-type"), "left");
assert.equal(responseNext.parentNode, groupNext, "new answer is contained by its own process group");
assert.notEqual(responseNext.parentNode, groupOpen, "new answer is outside the old process group");

// --- Group reuse: a trailing step stays; a rendered user row is the divider. ---
history.dataset.turnActive = "";
createdGroups.length = 0;
appended.length = 0;
const responseA2 = makeResponse("A2", "old answer 2");
const groupA2 = makeGroup({
  id: "a2", complete: true, responses: [responseA2], steps: [makeStep(40)],
});
groupA2.__order = 0;
const aiA2 = new El("div");
aiA2.classList.add("ai-container", "has-process-group");
aiA2.appendChild(groupA2);
mountAsLast(aiA2);

// Same turn, no user row since: a trailing status step still joins its group.
const reused = getOrCreateProcessGroup("step-41", false, null, 41);
assert.equal(reused, groupA2, "a trailing status step still joins its own group");
assert.equal(createdGroups.length, 0, "no new group for a trailing status step");

// Classified steps after an answer must use their own contiguous unit, even
// while the whole turn is live and the preceding group has not reached END.
history.dataset.turnActive = "1";
const separated = getOrCreateProcessGroup("step-42", false,
  { id: "step-42", key: "process:step-42" }, 42);
assert.notEqual(separated, groupA2, "a response delimits the next process group");
assert.equal(separated.id, "process-group-step-42");
assert.equal(separated.dataset.renderGroupKey, "process:step-42");
history.dataset.turnActive = "";

// A rendered user message forces its own message-group, so the last process
// group is no longer visible and the next turn's first step starts a new one.
createdGroups.length = 0;
const userContainer = new El("div");
userContainer.classList.add("message-container", "user-container");
userContainer.id = "message-user-2";
const userMessageGroup = new El("div");
userMessageGroup.classList.add("message-group", "message-group-right");
userMessageGroup.appendChild(userContainer);
lastMessageGroup = userMessageGroup;
const nextTurnGroup = getOrCreateProcessGroup("step-43", false, null, 43);
assert.equal(createdGroups.length, 1, "a new turn's first step starts a new group");
assert.equal(nextTurnGroup.id, "process-group-step-43");
assert.notEqual(nextTurnGroup, groupA2);
assert.equal(responseA2.id, "message-A2", "the finished answer is untouched");
"""

    script = harness + draw_response + "\n" + group_resolver + "\n" + group_factory + "\n" + scenarios
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)
