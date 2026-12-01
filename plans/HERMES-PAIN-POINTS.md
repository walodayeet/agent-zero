# Hermes pain points → rules for Agent Zero

Mined from `~/.hermes/state.db` (814 sessions, 131,638 messages, read-only), last ~600
user messages. Quotes are verbatim.

## 1. The same instruction had to be repeated four times
> "get rid of the model glm 5.3 flash immediately, only use deepseek-v4.1-flash now on
> commandcode"  — appeared **4×** in recent messages
> "my dad wants the hestia back" — **2×**
> "okay for all the hermes gateways, use dns only on cloudflare and route them through
> .125" — **2×**

Failure: an instruction is obeyed in one session/agent and not persisted, so the next
session starts fresh. **Rule:** when the user states a standing rule, persist it (AGENTS.md
or a memory entry) *and read it back to confirm*, in the same turn. Never rely on chat
history for durable policy.

## 2. "Do the work, don't hand me files"
> "I already sent you the credentials here and everything, you just have to do the work
> without me intervening"
> "each time you update it I have to download the new one onto my computer, can you just
> update the web port (hermes version), run it for me and put the plugin inside it?"

**Rule:** apply changes to the *running* instance (install into `usr/plugins`, restart,
verify health) instead of delivering source files. Report the live result, not a diff.

## 3. Repeated UI complaints over multiple sessions
> "the rendering is still trash, also the UI blocks are too fucking big compared to the
> font size, fix that." (3× across sessions)
> "the font is stretched … the damped oscillator has lines that go above the graph"

**Rule:** UI fixes need visual proof in the same turn (screenshot / DOM measurement),
and the fix must persist in the code that actually serves the page. "Should work" is not
a fix.

## 4. Config edits corrupted the file
> "fix the config: Visual editor is unavailable because the configuration contains invalid
> YAML: Missing closing 'quote at line 270"

**Rule:** never hand-edit YAML/JSON with text tools when a parser is available. Load →
mutate → dump → re-parse to validate → keep a timestamped backup. Same for `.env`.

## 5. Wants autonomy, not approval prompts
> "you just have to do the work without me intervening" · "just wait?" · "now run it"

**Rule:** YOLO by default. Gates must *decide* (denylist + judge), never block on a human.
Only irreversible/destructive actions stop, and they stop with a clear message, not a
question.

## 6. Speed complaints that outlived their fix
> "he said it's still slow, what's slowing the web down?"
> "for the caches, you did some cron that would make the caches warm, is it still applied?"

**Rule:** every perf claim needs a measured before/after from the live process, and the
measurement must be reproducible later (numbers in a doc, not in chat).

## Mapping to Agent Zero work
- Persist standing rules → new backlog item **B15 (instruction persistence)**.
- Apply-to-running-instance + verify → part of **B9** (full-send skill) and **B3** (verify).
- YOLO gates → **B2** must auto-decide; no prompts.
- Config safety → **B6** rubric gets a "parsed and re-validated" check for config writes.
- Speed → **B8** (prompt/token breakdown) and the shipped log window.
- Do not repeat the "files instead of deployment" pattern in any of the plugins below.
