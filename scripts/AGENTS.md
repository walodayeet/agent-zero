# Scripts DOX

## Purpose

- Own maintainer and automation scripts that live outside GitHub workflow directories.
- Keep scripts deterministic, documented by nearby callers, and safe to run in clean checkouts.

## Ownership

- `openrouter_release_notes_system_prompt.md` is consumed by `.github/scripts/docker_release_plan.py`.
- Additional repository maintenance scripts belong here when they are not runtime application code.
- `bench/scale_probe.py` measures saved-chat hydration cost; `bench/hot_path_bench.py` measures the stream tool-request gate (`helpers.extract_tools.ToolRequestScanner`) and the Responses replay snapshot cost that Chat-Completions turns skip. Both are read-only, print JSON, and take no credentials.

## Local Contracts

- Do not commit secrets, generated credentials, private release notes, or local machine paths.
- Scripts used by CI must have stable inputs and fail with actionable errors.
- Keep script behavior synchronized with `.github/AGENTS.md`, workflow YAML, and tests.

## Work Guidance

- Prefer standard library Python or simple shell-compatible assets unless a dependency already exists for the script's runtime.
- Keep prompts and automation inputs concise and version-controlled.
- Update callers when renaming or moving scripts.

## Verification

- Run targeted tests for any automation script with coverage.
- For release-note prompt changes, inspect generated output format expectations in `.github/scripts/docker_release_plan.py`.
- Re-run `python scripts/bench/hot_path_bench.py` before/after changing stream parsing or prompt-replay bookkeeping; report the JSON deltas rather than restating the old numbers.

## Child DOX Index

No child DOX files.
