Terminal still running — no output for {{timeout}}s.
session {{session}} · command: {{command}} · captured so far: {{bytes}} bytes.

Next step: poll before assuming anything — send a no-op like `echo` (or `true`) to the same session, or `reset` to drop it. Do not re-run the command blindly; it may still be working.
