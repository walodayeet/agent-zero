import assert from "node:assert/strict";

import {
  createRenderCache,
  messageRenderSignature,
} from "../webui/js/message-render-cache.js";

const base = {
  id: "abc",
  no: 3,
  type: "tool",
  heading: "Calling tool: shell",
  content: "ls -la",
  kvps: { tool_name: "shell", tool_args: { command: "ls -la" } },
  timestamp: "1794141998.61",
  agentno: 0,
};

const sig = (overrides = {}, extra = {}) =>
  messageRenderSignature({ ...base, ...overrides }, extra);

// 1. Identical payload reuses.
{
  const cache = createRenderCache();
  const signature = sig();
  cache.remember("key", signature);
  assert.equal(cache.shouldReuse("key", sig()), true, "identical payload must reuse");
}

// 2. Content change (including SAME-LENGTH rewrites) must not reuse.
{
  const cache = createRenderCache();
  cache.remember("key", sig());
  assert.equal(
    cache.shouldReuse("key", sig({ content: "ls -lA" })),
    false,
    "same-length content rewrite must re-render",
  );
  assert.equal(
    cache.shouldReuse("key", sig({ content: "ls -la more" })),
    false,
    "grown content must re-render",
  );
}

// 3. kvps change must not reuse — a tool step is rewritten through kvps, and
//    `finished` flips on the streaming response.
{
  const cache = createRenderCache();
  cache.remember("key", sig());
  assert.equal(
    cache.shouldReuse("key", sig({ kvps: { tool_name: "shell", tool_args: { command: "pwd" } } })),
    false,
    "kvps change must re-render",
  );
  assert.equal(
    cache.shouldReuse("key", sig({ kvps: { ...base.kvps, finished: true } })),
    false,
    "kvps.finished flip must re-render",
  );
}

// 4. Process-group reclassification must not reuse: the classifier runs over the
//    whole window, so an unchanged message can be promoted into a substantive
//    unit when a later step arrives.
{
  const cache = createRenderCache();
  cache.remember("key", sig({}, { groupKey: "" }));
  assert.equal(
    cache.shouldReuse("key", sig({}, { groupKey: "process:abc" })),
    false,
    "standalone -> grouped must re-render",
  );
  const cache2 = createRenderCache();
  cache2.remember("key", sig({}, { groupKey: "process:abc", isStep: true }));
  assert.equal(
    cache2.shouldReuse("key", sig({}, { groupKey: "process:abc", isStep: false })),
    false,
    "step -> non-step must re-render",
  );
}

// 5. The "show tool args" preference changes the drawn kvps without touching the
//    log item, so it is part of the signature.
{
  const cache = createRenderCache();
  cache.remember("key", sig({}, { showToolArgs: false }));
  assert.equal(
    cache.shouldReuse("key", sig({}, { showToolArgs: true })),
    false,
    "showToolArgs toggle must re-render",
  );
  assert.equal(
    cache.shouldReuse("key", sig({}, { showToolArgs: false })),
    true,
    "unchanged showToolArgs reuses",
  );
}

// 6. heading / type / agentno changes re-render.
{
  const cache = createRenderCache();
  cache.remember("key", sig());
  for (const overrides of [{ heading: "Calling tool: python" }, { type: "info" }, { agentno: 1 }]) {
    assert.equal(cache.shouldReuse("key", sig(overrides)), false, `${JSON.stringify(overrides)} must re-render`);
  }
}

// 7. A missing DOM element falls back to rendering: forgetting a key makes the
//    next check miss (the caller re-renders when the query returns null).
{
  const cache = createRenderCache();
  cache.remember("key", sig());
  cache.forget("key");
  assert.equal(cache.shouldReuse("key", sig()), false, "forgotten key must re-render");
}

// 8. The cache is bounded, so paging older history cannot grow it without limit.
{
  const cache = createRenderCache({ limit: 3 });
  for (let i = 0; i < 10; i += 1) cache.remember(`k${i}`, "sig");
  assert.ok(cache.size <= 4, `cache must stay bounded, got ${cache.size}`);
}

// 9. clear() drops everything (resetMessageRenderState, chat switch).
{
  const cache = createRenderCache();
  cache.remember("key", sig());
  cache.clear();
  assert.equal(cache.shouldReuse("key", sig()), false, "clear must drop entries");
}

// 10. A message without a key never reuses, so anonymous entries cannot alias.
{
  const cache = createRenderCache();
  cache.remember("", sig());
  assert.equal(cache.shouldReuse("", sig()), false, "empty key must never reuse");
}

console.log("message-render-cache: all assertions passed");
