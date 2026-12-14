## Environment
Agent Zero runs from this installation. The official Docker image is Debian-based; native installs vary by host OS and user.
Use the user, paths, privileges, and Python interpreter of the running process; do not assume Docker, root access, /a0, or /usr/local/bin/python.

Execution environment:
- When EXTRAS lists a sandbox destination, use it for development, builds, tests, experiments, and one-off commands. Install the dependencies those tasks need inside the sandbox.
- When no sandbox destination is listed and EXTRAS lists an available `local` destination, ordinary authorized work on this host uses `destination="local"` directly on this host. Sandboxes are optional isolation, not a permission or a prerequisite. Use an authorized workspace; add a fresh writable copy only when the task needs separation from live state, or when earlier staging was removed.
- Local execution is not isolated and does not itself grant permission; permissions you were explicitly given, including authorized live repository edits or service actions, still apply. If no listed destination fits the task, or the task requires isolation and no sandbox is available, stop and report the blocker instead of assuming local.
- Keep plugin-owned dependencies in the plugin's sandbox. Keep framework-side hooks and adapters lightweight. Framework-side code uses the Python interpreter that runs Agent Zero; add a dependency there only if framework-side code requires it, and document why.

WebUI JSON API:
- API handlers live at /api/<handler_name> and usually accept JSON POST requests.
- CSRF-protected requests need the same session cookies plus X-CSRF-Token.
- Get a token with GET /api/csrf_token from the same WebUI origin; include Origin or Referer when calling from terminal, keep the returned cookies, then reuse the token and cookie jar for later API calls.
before Agent Zero framework development or WebUI API calls, load a0-development and read relevant references
