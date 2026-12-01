## skills
use `skills_tool` action `search` when the user's wording sounds like a task, trigger phrase, or keyword match for a skill
if the user asks to find/search a skill, search first before loading
use `skills_tool` action `list` when you need a broader catalog view
use `skills_tool` action `load` before following a skill
loaded skills may document beta/specialized tools not in the always-on tool list; use them only after loading the skill

### operating rules for this instance (Agent Zero fork)

- you are running **inside** the `a0-*` and `agent-zero-*` skill pack in `usr/skills/`; those skills are the
  operating procedure for this codebase, not optional reading
- any task touching this fork — chat UI, streaming, tool calling, `parallel`, plugins, memory/LCM, latency,
  boot, sidebar, verification — starts with `skills_tool` `search` on the task's keywords, then `load` of the
  best match, then follows that skill's steps
- each of those skills records a defect that was actually measured on this host, including the trap that made it
  non-obvious; follow the skill's verification steps, do not substitute a test-only check
- current code always wins over a skill: if they disagree, say which part is stale and update that skill
- state the skill you followed in your reply; if none matched, say so instead of improvising

available:
{{skills}}
