# Coding standards

Read by the **review** agent only. Never loaded into the implementer.

Reasoning: implementation is overloaded (explore + edit + debug), so standards
in that window get skipped or drown the task. Review is underloaded, so it can
hold a strict list. "Implement makes it work; code review makes it good."

Each rule below must be checkable by reading a diff. If a rule needs judgement
that a deterministic check could do instead, it belongs in `ruff.toml` or
`scripts/check_banned_patterns.py`, not here.

## Tests

1. **No tautological tests.** A test may not restate the implementation. If the
   assertion contains the same constant, literal, or expression as the code
   under test, rewrite it to assert observable behaviour. `expect(limit).toBe(280)`
   next to `limit = 280` is the canonical failure.
2. **No source-text assertions.** A test may not read a module's source and
   assert on ordering or formatting. Test the rendered or returned value.
3. **No test that cannot fail.** If every collaborator is stubbed to the point
   where no error path is reachable, the test proves nothing. Exercise at least
   one real failure mode, or mark the test `@pytest.mark.smoke` and say so.
4. One behaviour per test. A failing assertion should name one cause.

## Modules

5. **Prefer deep modules**: a large implementation behind a small interface.
   A diff that adds five new public functions to do one thing should be a
   finding. Vocabulary: *locality* (change stays local), *leverage* (caller gets
   a lot from a little), *seam* (an explicit boundary you can test at).
6. Never widen a public interface to make a test easier.

## Boundaries

7. `helpers/` must not import from `plugins/` or `extensions/`.
8. `tools/` may import `helpers/`; it must not import another plugin's tools.
9. Import `AgentContext` and `AgentContextType` from `agent`, never from
   `helpers.context`.

## Error handling

10. A bare `except:` or `except Exception: pass` needs an adjacent comment
    naming what is being deliberately swallowed.
11. Fail closed on anything that guards a destructive action; fail open only
    with an explicit comment saying why.

## Language and surface

12. No shouting in prompts or skill markdown: no exclamation-mark emphasis,
    no ALL-CAPS imperatives. On current models this increases tool calls and worsens results.
    State the rule once, plainly.
13. No new `AGENTS.md` line that merely restates what the code already shows.
    AGENTS.md holds contracts and non-obvious constraints only.

## Secrets

14. Never read, echo, or interpolate `.env`, SSH keys, or token files. Read
    secrets through the framework secret store using its placeholder
    indirection, never by opening the file.
