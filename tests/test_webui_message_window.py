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
const _postFinalHousekeepingKeys = new Set();
const _messageTurnInfosByKey = new Map([["u", { current: false }]]);
const isTurnStatusLive = () => false;
const getMessageCacheKey = m => m.id;
''' + pager + r'''
const group = {key: "group", turnKey: "u"};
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
  assert.ok(units.slice(1).every(unit => unit.group === units[1].group && unit.isStep),
    `${{type}} must keep memory search inside the substantive group`);

  const prefixed = classify([{{ type: "util" }}, {{ type }}]);
  assert.ok(prefixed[0].group && prefixed[0].group === prefixed[1].group);
  const completed = classify([
    {{ type }}, {{ type: "response", agentno: 0, kvps: {{ response_completed_at: 5 }} }},
    {{ type: "util" }},
  ]);
  assert.ok(completed[0].group);
  assert.equal(completed[1].group, null, "a root response is standalone");
  assert.equal(completed[2].group, null, "post-final rows are standalone");
  assert.equal(completed[2].afterFinal, true);
  const sequence = classify([
    {{ id: "first", type }}, {{ id: "answer", type: "response" }},
    {{ id: "second", type }}, {{ id: "answer2", type: "response" }},
    {{ id: "answer3", type: "response" }},
  ]);
  assert.ok(sequence[0].group);
  assert.notEqual(sequence[0].group, sequence[2].group,
    "every root response cuts the run");
  assert.equal(sequence[1].group, null);
  assert.equal(sequence[3].group, null);
  assert.equal(sequence[4].group, null);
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
assert.equal(segmented[1].turn.state, "completed");
assert.equal(segmented[3].turn.state, "completed");
assert.equal(segmented[6].turn.state, "completed");
assert.equal(segmented[6].turn.steps, 2);
assert.equal(segmented[6].turn.start, 100);
assert.equal(segmented[6].turn.end, 120, "completion time includes final stream duration");
const legacy = classifyMessageRenderUnits([
  {{ type: "user", timestamp: 100 }},
  {{ id: "g", type: "agent", timestamp: 101 }},
  {{ id: "r", type: "response", timestamp: 110 }},
]);
assert.equal(legacy[1].turn.end, 110, "legacy replay uses response creation timestamp");
const replay = new MessageWindow({{ getUnitKeys: rows => classifyMessageRenderUnits(rows).map(unit => unit.key) }});
replay.reset([
  {{ no: 0, type: "user", timestamp: 100 }},
  {{ no: 1, id: "g", type: "agent", timestamp: 101 }},
  {{ no: 2, id: "r", type: "response", timestamp: 110, kvps: {{ response_completed_at: 120 }} }},
]);
assert.equal(classifyMessageRenderUnits(replay.visibleMessages())[1].turn.end, 120,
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
const pluginSteps = pluginBackedUnits.filter((unit) => unit.isStep);
assert(
  pluginSteps.every((unit) => unit.group === pluginSteps[0].group),
  "code execution records must remain inside their surrounding process group",
);
assert(pluginBackedUnits.at(-1).group === null,
  "the root response is standalone");
assert(
  pluginSteps.length === 5,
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
  prefixedUtilityUnits[0].group &&
    prefixedUtilityUnits[0].group === prefixedUtilityUnits[1].group,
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
assert(groupedWindow.visibleStart === 180 && groupedWindow.visibleEnd === 300,
  "a boundary page keeps the requested slice and stays tail-anchored");
assert(groupedWindow.renderedCount <= 120,
  "an oversize run cannot expand the window past its bound");
groupedWindow.shiftOlder();
assert(groupedWindow.visibleStart === 120 && groupedWindow.visibleEnd === 240,
  "older paging must progress through an oversize run");
groupedWindow.shiftNewer();
assert(groupedWindow.visibleStart === 180 && groupedWindow.visibleEnd === 300,
  "newer paging must reverse exactly one bounded page");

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
    assert 'group.classList.toggle("utility-only"' not in messages
    assert "allowCompletedGroup: false" in messages
    assert ".process-group.utility-only {" in group_css
    assert ".show-utility-messages .process-group.utility-only" in group_css
    assert ".process-group.utility-only[hidden]" not in group_css
    # One turn status per user; runs are headerless disclosures and root answers
    # are standalone rows, so the embedded answer class must be gone entirely.
    assert "process-group-response" not in messages
    assert 'group.classList.toggle("trailing-only"' in messages
    assert "process-group-disclosure-compact" in messages
    assert "return messages.map(" in messages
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
    # Navigation pages until the target row is mounted; the direction is a
    # variable, not a per-literal call pair.
    assert "loadAdjacentMessageWindow(direction)" in navigation
    assert "_pageUntil" in navigation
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


def test_root_answers_are_standalone_rows_never_inside_process_groups():
    """Every root answer is its own row; a run never co-owns an answer."""
    if not shutil.which("node"):
        pytest.skip("Node.js is required")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    helpers = source[
        source.index("function normalizeComparableText("):
        source.index("export function drawMessageResponse(")
    ]
    draw_response = source[
        source.index("export function drawMessageResponse("):
        source.index("\nexport function drawMessageModelSetupGate(")
    ].replace("export function", "function", 1)

    assert 'classList.add("process-group-response")' not in draw_response
    assert "getOrCreateProcessGroup" not in draw_response
    assert 'getOrCreateMessageContainer(id, "left")' in draw_response
    assert "completeLastProcessGroup({ force: true })" in draw_response

    harness = r"""
import assert from "node:assert/strict";

const containers = new Map();
const created = [];
let completed = 0;

function El(tag = "div") {
  this.tagName = tag.toUpperCase();
  this.children = [];
  this.dataset = {};
  this.id = "";
  this.textContent = "";
  this._classes = new Set();
  this.classList = {
    add: (...names) => names.forEach((name) => this._classes.add(name)),
    remove: (...names) => names.forEach((name) => this._classes.delete(name)),
    contains: (name) => this._classes.has(name),
    toggle: (name, force) => {
      const next = force === undefined ? !this._classes.has(name) : Boolean(force);
      if (next) this._classes.add(name);
      else this._classes.delete(name);
      return next;
    },
  };
}
El.prototype.appendChild = function (child) {
  this.children.push(child);
  child.parentNode = this;
  return child;
};
El.prototype.querySelector = function (selector) {
  if (selector === ":scope > .message") return this.children.find((c) => c.classList.contains("message")) || null;
  if (selector.startsWith(".")) {
    const name = selector.slice(1);
    return this.children.find((c) => c.classList.contains(name)) || null;
  }
  return null;
};
El.prototype.querySelectorAll = function () { return []; };

function getChatHistoryEl() {
  return { querySelectorAll: () => [], querySelector: () => null };
}
function getChatHistoryElementById(id) { return containers.get(id) || null; }
function getOrCreateMessageContainer(id, position) {
  const existing = containers.get(`message-${id}`);
  if (existing) return existing;
  const container = new El("div");
  container.id = `message-${id}`;
  container.classList.add("message-container", position === "left" ? "ai-container" : "user-container");
  containers.set(container.id, container);
  created.push({ id, position, container });
  return container;
}
function _drawMessage({ messageContainer, mainClass, content }) {
  let message = messageContainer.querySelector(":scope > .message");
  if (!message) {
    message = new El("div");
    message.classList.add("message", mainClass);
    messageContainer.appendChild(message);
  }
  message.textContent = String(content ?? "");
  return message;
}
function setupCollapsible() {}
function completeLastProcessGroup() { completed += 1; }
function createActionButton() { return null; }
function copyToClipboard() {}
function isMassRender() { return false; }
const ttsService = { speak() {} };
"""

    scenarios = r"""
const first = drawMessageResponse({
  id: "A", type: "response", content: "first answer",
  kvps: { finished: true }, agentno: 0,
});
assert.equal(completed, 1, "a new root answer closes the run before it");
assert.equal(first.element.id, "message-A");
assert.equal(created.length, 1);
assert.equal(created[0].position, "left");
assert.ok(first.element.querySelector(":scope > .message").classList.contains("message-agent-response"));
assert.equal(first.element.querySelector(".process-group-response"), null);

// Updating the same answer must not re-close runs or mint a second row.
containers.set("message-A", first.element);
drawMessageResponse({
  id: "A", type: "response", content: "first answer, finished",
  kvps: { finished: true }, agentno: 0,
});
assert.equal(completed, 1, "an in-place update does not close another run");
assert.equal(created.length, 1, "an in-place update reuses its row");
assert.equal(first.element.children.filter((c) => c.classList.contains("message")).length, 1);

// Commentary then final: consecutive root answers stay distinct and ordered.
const commentary = drawMessageResponse({
  id: "B", type: "response", content: "commentary",
  kvps: { finished: false }, agentno: 0,
});
const final = drawMessageResponse({
  id: "C", type: "response", content: "final",
  kvps: { finished: true, response_completed_at: 2000 }, agentno: 0,
});
assert.notEqual(commentary.element, final.element);
assert.deepEqual(created.map((entry) => entry.id), ["A", "B", "C"]);
assert.equal(completed, 3, "each new root answer closes the run before it");
"""

    script = harness + helpers + "\n" + draw_response + "\n" + scenarios
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)


def test_structural_turn_metadata_is_consumed_without_reaggregation():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    adapter = source[
        source.index("function isRenderableAgentContent("):
        source.index("function getMessageRenderUnitKeys(")
    ]
    script = r'''
import assert from "node:assert/strict";
''' + adapter + r'''
const getKey = (m) => `id:${m.id}:type:${m.type}`;
const user = { no: 0, id: "u9", type: "user", timestamp: 10, kvps: {} };
const tool = { no: 1, id: "t9", type: "code_exe", timestamp: 11 };
const turn = {
  key: "id:u9:type:user", userNo: 3, current: true, start: 10, end: 20,
  last: 15, steps: 7, warningSteps: 1, infoSteps: 2, partial: false,
  stepsExact: true, final: true, completed: true, stopped: false,
  state: "completed",
};
const units = [{ group: null, isStep: false, turn }, { group: null, isStep: true, turn }];
const { infos } = collectTurnInfos([user, tool], units, getKey);
const info = infos.get("id:u9:type:user");
assert.equal(info.steps, 7, "classifier steps are used verbatim");
assert.equal(info.completed, true);
assert.equal(info.stopped, false);
assert.equal(info.warningCount, 1);
assert.equal(info.infoCount, 2);
assert.equal(info.partial, false);
assert.equal(info.serverExact, true);

// Server projection is the classifier's job; the renderer never re-applies it.
user.kvps.turn_summary = { steps: 12, state: "completed", end: 99 };
const projected = collectTurnInfos([user, tool], units, getKey)
  .infos.get("id:u9:type:user");
assert.equal(projected.steps, 7, "structural summary stays authoritative");

// State/drafts without boolean flags still map to the status terminal states.
const stoppedTurn = { key: "id:u9:type:user", current: true, steps: 2, state: "stopped" };
const stopped = collectTurnInfos([user], [{ group: null, isStep: false, turn: stoppedTurn }], getKey);
assert.equal(stopped.infos.get("id:u9:type:user").stopped, true);
const partialTurn = { key: "id:u9:type:user", steps: 2, stepsExact: false };
const partial = collectTurnInfos([user], [{ group: null, isStep: false, turn: partialTurn }], getKey);
assert.equal(partial.infos.get("id:u9:type:user").partial, true);
assert.equal(partial.infos.get("id:u9:type:user").serverExact, false);

// A cached final marker is decisive when the liveness summary still says
// running: the status must settle Completed, not flicker through Ended.
const staleRunning = {
  key: "id:u9:type:user", current: true, steps: 3, state: "running", final: true,
};
const settled = collectTurnInfos([user], [{ group: null, isStep: false, turn: staleRunning }], getKey)
  .infos.get("id:u9:type:user");
assert.equal(settled.completed, true);
assert.equal(settled.stopped, false);
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)


def test_turn_status_state_rules_and_elapsed_format():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    helpers = source[
        source.index("function formatTurnElapsed("):
        source.index("function createTurnStatus(")
    ]
    script = r'''
import assert from "node:assert/strict";
let active = "1";
function getChatHistoryEl() {
  return { dataset: active ? { turnActive: active } : {} };
}
''' + helpers + r'''
const now = { key: "u", current: true, stopped: false, completed: true };
assert.equal(resolveTurnStatusState(now), "running",
  "turn_active trumps an encountered final until the authoritative end");
assert.equal(resolveTurnStatusState({ ...now, stopped: true }), "stopped",
  "only an explicit stop overrides a live authoritative turn");
active = "";
assert.equal(resolveTurnStatusState(now), "completed");
assert.equal(resolveTurnStatusState({ ...now, completed: false }), "ended");
active = "1";
assert.equal(resolveTurnStatusState({ ...now, current: false }), "completed",
  "an older turn is never live");
assert.equal(formatTurnElapsed(0), "0:00");
assert.equal(formatTurnElapsed(42000), "0:42");
assert.equal(formatTurnElapsed(3723000), "1:02:03");
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)


def test_process_group_disclosure_is_arrow_only_and_accessible():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    factory = source[
        source.index("function createProcessGroup("):
        source.index("/**\n * Create or get nested container")
    ]
    script = r'''
import assert from "node:assert/strict";

class El {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.attrs = new Map();
    this.dataset = {};
    this.id = "";
    this.innerHTML = "";
    this.textContent = "";
    this.inert = false;
    this._classes = new Set();
    this.classList = {
      add: (...names) => names.forEach((name) => this._classes.add(name)),
      remove: (...names) => names.forEach((name) => this._classes.delete(name)),
      contains: (name) => this._classes.has(name),
      toggle: (name, force) => {
        const next = force === undefined ? !this._classes.has(name) : Boolean(force);
        if (next) this._classes.add(name);
        else this._classes.delete(name);
        return next;
      },
    };
  }
  setAttribute(name, value) { this.attrs.set(name, String(value)); }
  getAttribute(name) { return this.attrs.has(name) ? this.attrs.get(name) : null; }
  appendChild(child) { this.children.push(child); return child; }
  insertBefore(child) { this.children.push(child); return child; }
  addEventListener() {}
  remove() { this._removed = true; }
  querySelectorAll() { return []; }
}
globalThis.document = { createElement: (tag) => new El(tag) };
const preferencesStore = { detailMode: "collapsed" };
''' + factory + r'''
const group = createProcessGroup("g1", {});
const header = group.children[0];
const content = group.children[1];
assert.equal(header.getAttribute("role"), "button");
assert.equal(header.getAttribute("tabindex"), "0");
assert.equal(header.getAttribute("aria-expanded"), "false");
assert.equal(header.getAttribute("aria-label"), "Show process steps");
assert.equal(content.id, "process-group-content-g1");
assert.equal(header.getAttribute("aria-controls"), content.id);
assert.equal(content.inert, true, "collapsed content is inert");
assert.ok(header.classList.contains("process-group-disclosure-compact"));
assert.ok(!/GEN|END|metric|Processing|step-badge|group-title|Steps/.test(header.innerHTML),
  "the disclosure carries no visible label or status chrome");
group.__setExpanded(true);
assert.equal(header.getAttribute("aria-expanded"), "true");
assert.equal(content.inert, false);
assert.ok(group.classList.contains("expanded"));
group.__setExpanded(false);
assert.equal(header.getAttribute("aria-expanded"), "false");
assert.equal(content.inert, true);
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)


def test_duplicate_generation_titles_are_regularized():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    helpers = source[
        source.index("function normalizeComparableText("):
        source.index("function regularizeDuplicateGenerationStep(")
    ]
    script = r'''
import assert from "node:assert/strict";
''' + helpers + r'''
assert.equal(isDuplicateGenerationTitle("THIRD COMMENTARY BEFORE ANSWER.",
  "THIRD COMMENTARY BEFORE ANSWER."), true);
const long = "the same streamed commentary text with many words";
assert.equal(isDuplicateGenerationTitle(`${long.slice(0, 30)}...`, `${long.slice(0, 30)} and more`), true,
  "a truncated step heading still duplicates its answer");
assert.equal(isDuplicateGenerationTitle("Done", "Done and more"), false,
  "short incidental matches are not treated as duplicates");
assert.equal(isDuplicateGenerationTitle("Ran the tests", "The answer text"), false);
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)


def test_empty_generated_runs_and_labels_stay_out_of_the_transcript():
    messages = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    group_css = (
        PROJECT_ROOT
        / "webui"
        / "components"
        / "messages"
        / "process-group"
        / "process-group.css"
    ).read_text()

    assert "function agentRowHasPayload(" in messages
    assert "group.emptyRun = true" in messages
    assert 'group.classList.toggle("empty-run"' in messages
    assert ".process-group.empty-run" in group_css
    assert "trailing-only" in group_css
    # Zero visible run labels: the caret is the control, aria-label is the name.
    assert "process-group-disclosure-label" not in messages
    assert "process-group-disclosure-label" not in group_css
    assert "group.dataset.firstRun" not in messages
    assert 'header.setAttribute("aria-label", "Show process steps")' in messages
    # One status per user row, keyed by that row's identity.
    assert "renderTurnStatus(messageContainer, turn)" in messages
    assert "turn-status-count" in messages
    assert "turn-status-elapsed" in messages
    assert "statusEl.dataset.turnState" in messages
    assert "_messageRenderQueue = Promise.resolve()" in messages
    assert "stopTurnStatusTicker()" in messages
    assert "staging.removeAttribute(\"id\")" in messages
    assert "staging.style.setProperty(" in messages
    assert "`padding-${side}`" in messages
    assert '"important"' in messages


def test_post_final_content_is_preserved_and_housekeeping_stays_narrow():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    css = (PROJECT_ROOT / "webui" / "css" / "messages.css").read_text()
    helpers = source[
        source.index("function isRenderableAgentContent("):
        source.index("function collectTurnInfos(")
    ]
    script = r'''
import assert from "node:assert/strict";
''' + helpers + r'''
const housekeeping = [
  { type: "info" },
  { type: "info", content: "Agent process stopped.", kvps: { finished: true } },
  { type: "agent" },
  { type: "agent", kvps: {} },
];
for (const message of housekeeping) {
  assert.equal(isPostFinalHousekeeping(message), true, `${message.type} bookkeeping`);
}
const meaningful = [
  { type: "info", content: "Safety warning: lab mode disables network egress" },
  { type: "info", content: "Turn completed." },
  { type: "info", content: "Processing finished." },
  { type: "util", content: "Searching memories..." },
  { type: "warning", content: "Rate limit reached" },
  { type: "warning", content: "Agent process stopped.", kvps: { finished: true } },
  { type: "error", content: "Tool failed" },
  { type: "error", content: "Agent process stopped.", kvps: { finished: true } },
  { type: "code_exe", content: "late terminal output" },
  { type: "custom_plugin_step", content: "plugin result" },
  { type: "agent", kvps: { reasoning: "late thought" } },
  { type: "agent", content: "substantive agent output", kvps: {} },
  { type: "response", content: "late answer" },
];
for (const message of meaningful) {
  assert.equal(isPostFinalHousekeeping(message), false, `${message.type} content must stay visible`);
}
assert.equal(agentRowHasPayload({ type: "agent", content: "real output" }), true,
  "agent content is substantive even without kvps");
assert.equal(agentRowHasPayload({ type: "agent", heading: "Responding" }), false,
  "a payload-free placeholder stays empty");
assert.equal(agentRowHasPayload({ type: "agent", content: '{"tool_name":"code_execution_tool","tool_args":{"a":1}}' }), false,
  "a canonical tool envelope is not renderable prose");
assert.equal(agentRowHasPayload({ type: "agent", content: '{"tool_args":{"a":1}}' }), true,
  "tool_args alone is content-only JSON");
assert.equal(agentRowHasPayload({ type: "agent", content: '{"arguments":{"a":1}}' }), true,
  "arguments alone is content-only JSON");
assert.equal(isRenderableAgentContent('{"note":"ordinary json"}'), true,
  "object JSON without tool fields is still prose");
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)

    # Meaningful post-final rows render as their own plain row, never a run
    # disclosure or a status; the housekeeping filter is keyed by role/marker.
    assert "_postFinalStandaloneMessages" in source
    assert "renderPostFinalMessage(handlerArgs)" in source
    assert "message-post-final" in source
    assert "message-post-final" in css
    assert "Agent process stopped." in source
    assert '_postFinalHousekeepingKeys.has(getMessageCacheKey(message))' in source
    assert 'if (type === "util" || type === "info") return true;' not in source
    assert "t65" not in source
    assert "classifier landing" not in source


def test_content_only_agent_step_renders_its_prose():
    messages = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    predicate = messages[
        messages.index("function isRenderableAgentContent("):
        messages.index("function agentRowHasPayload(")
    ]
    start = messages.index("export function agentStepContent(")
    end = messages.index("export function drawMessageAgent(")
    helper = messages[start:end].replace("export function", "function", 1)
    script = (
        'import assert from "node:assert/strict";\n'
        + predicate
        + helper
        + """
assert.equal(agentStepContent({ content: "unique prose marker" }), "unique prose marker");
assert.equal(agentStepContent({ content: "   " }), undefined);
assert.equal(agentStepContent({ content: "echo", title: "echo" }), undefined);
assert.equal(agentStepContent({ content: "text", kvps: { thoughts: "t" } }), undefined);
assert.equal(agentStepContent({ content: "text", reasoningText: "r" }), undefined);
assert.equal(agentStepContent({ content: "text", kvps: { tool_name: "response" } }), undefined);
assert.equal(agentStepContent({ content: '{"tool_name":"code_execution_tool","tool_args":{"a":1}}' }), undefined);
assert.equal(agentStepContent({ content: '{"tool_args":{"a":1}}' }), '{"tool_args":{"a":1}}');
assert.equal(agentStepContent({ content: '{"arguments":{"a":1}}' }), '{"arguments":{"a":1}}');
assert.equal(agentStepContent({ content: '{"note":"ordinary json"}' }), '{"note":"ordinary json"}');
assert.equal(agentStepContent({ content: "not closed { json" }), "not closed { json");
"""
    )
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)
    assert (
        "content: agentStepContent({ content, kvps, reasoningText, title })"
        in messages
    ), "the agent step body must route through the duplicate-safe gate"


def test_envelope_only_generation_run_is_not_substantive():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    helpers = source[
        source.index("function isRenderableAgentContent("):
        source.index("function isPostFinalHousekeeping(")
    ]
    script = (
        'import assert from "node:assert/strict";\n'
        + helpers
        + """
// A run whose only agent row is a native JSON envelope has nothing to render:
// it must not count as substantive (the renderer then marks it empty-run and
// never mints a phantom disclosure).
assert.equal(agentRowHasPayload({ type: "agent", content: '{"tool_name":"parallel_tool_calls","tool_args":{"calls":[]}}' }), false);
assert.equal(agentRowHasPayload({ type: "agent", content: '{"tool_name":"response","tool_args":{}}' }), false);
assert.equal(agentRowHasPayload({ type: "agent", content: '{"tool_args":{}}' }), true);
assert.equal(agentRowHasPayload({ type: "agent", content: '{"arguments":{"x":1}}' }), true);
assert.equal(agentRowHasPayload({ type: "agent", content: '{"tool_name":"response"}' }), true);
assert.equal(agentRowHasPayload({ type: "agent", content: '{"plain":1}' }), true);
assert.equal(agentRowHasPayload({ type: "agent", content: "actual prose marker" }), true);
assert.equal(agentRowHasPayload({ type: "agent", kvps: { reasoning: "think" } }), true);
assert.equal(agentRowHasPayload({ type: "agent", kvps: { tool_name: "code_execution_tool" } }), true);
"""
    )
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)
    assert (
        "if (agentRowHasPayload(message)) state.substantive = true;"
        in source
    ), "run substantiveness must consume the renderable predicate"
    assert (
        "if (state.hasAgent && !state.substantive) group.emptyRun = true;"
        in source
    ), "an envelope-only run must stay empty-run (no phantom disclosure)"


def test_staged_detail_mode_never_overwrites_a_racing_preference():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")

    source = (PROJECT_ROOT / "webui" / "js" / "messages.js").read_text()
    helper = source[
        source.index("function stagedDetailModeRaced("):
        source.index("function getMessageWindowAnchorCandidates(")
    ]
    script = (
        'import assert from "node:assert/strict";\n'
        + helper
        + """
// Normal rebuild: same mode -> no second detail apply, manual expansion kept.
assert.equal(stagedDetailModeRaced("collapsed", "collapsed"), false);
assert.equal(stagedDetailModeRaced("expanded", "expanded"), false);
// A preference click raced the staged render -> re-apply before the swap.
assert.equal(stagedDetailModeRaced("expanded", "collapsed"), true);
assert.equal(stagedDetailModeRaced("collapsed", "expanded"), true);
assert.equal(stagedDetailModeRaced(undefined, "collapsed"), true);

// Consumer-level commit: the live dataset ends at the preference store's value,
// never the clone's stale snapshot.
let liveDataset = "collapsed";
let stagedDataset = "collapsed";
const storeMode = "expanded";
const raced = stagedDetailModeRaced(storeMode, stagedDataset);
if (raced) stagedDataset = storeMode; // applyCurrentDetailMode(staging)
// stagedWindowState no longer carries detailMode; only the authoritative value
// is written after the swap.
if (raced) liveDataset = storeMode;
assert.equal(liveDataset, "expanded", "live detail mode follows the store");
assert.equal(stagedDataset, "expanded", "staged nodes were re-applied");
"""
    )
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)

    assert (
        "detailMode: stagingHistory.dataset.detailMode" not in source
    ), "the clone snapshot must not overwrite the live detail mode"
    assert "stagedDetailModeRaced(" in source
    assert "preferencesStore.applyCurrentDetailMode(stagingHistory)" in source
    assert "history.dataset.detailMode = liveDetailMode" in source
    race = source[
        source.index("const stagedDetailRaced"):
        source.index("const stagedChildren = Array.from")
    ]
    assert "generation !== _messageRenderGeneration" in race
    assert "_messageWindowIntentEpoch" in race


def test_content_only_json_renders_while_native_envelopes_stay_hidden():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")
    source = (PROJECT_ROOT / "webui/js/messages.js").read_text()
    helpers = source[
        source.index("function isRenderableAgentContent("):
        source.index("\nfunction collectTurnInfos(")
    ]
    script = r'''
import assert from "node:assert/strict";
''' + helpers + r'''
const envelope = '{"tool_name":"code_execution_tool","tool_args":{"code":"echo hi"}}';
const parallel = '{"tool_name":"parallel_tool_calls","tool_args":{"calls":[]}}';
const response = '{"tool_name":"response","tool_args":{"text":"done"}}';
assert.equal(isRenderableAgentContent(envelope), false);
assert.equal(isRenderableAgentContent(parallel), false);
assert.equal(isRenderableAgentContent(response), false);
for (const content of [
  '{"arguments":"value"}',
  '{"args":[1]}',
  '{"tool_name":"field"}',
  '{"tool_args":{"code":"echo hi"}}',
  '{"arguments":"value","other":1}',
  '{"tool_name":"field","tool_args":[1]}',
]) {
  assert.equal(isRenderableAgentContent(content), true, content);
}
assert.equal(agentRowHasPayload({content: envelope}), false);
assert.equal(agentRowHasPayload({content: '{"arguments":"value"}'}), true);
assert.equal(agentRowHasPayload({content: "", kvps: {reasoning: "hidden"}}), true);
assert.equal(agentRowHasPayload({content: "", kvps: {thoughts: "hidden"}}), true);
assert.equal(isPostFinalHousekeeping({type: "agent", content: envelope}), true);
assert.equal(
  isPostFinalHousekeeping({type: "agent", content: '{"arguments":"value"}'}),
  false,
  "content-only JSON must stay visible as a standalone row",
);
'''
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True)
