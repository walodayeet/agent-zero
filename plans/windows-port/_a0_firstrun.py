"""First-run installer for a copied-in plugin set.

A0 runs `hooks.install()` only when a plugin is installed from the Plugin Hub or
cloned: `plugins/_plugin_installer/helpers/install.py:129,210,270` are the only
callers. A directory copied into `usr/plugins/` therefore never gets its install
hook, so plugins that need a DB schema or pip deps fail at FIRST USE rather than
at load (`a0_lcm` re-raises from `bootstrap_db()`, `a0_mnemosyne` raises from
`install_dependencies()`).

This reproduces `run_install_hook` exactly (install.py:298-309):
    call_plugin_hook(name, "install")  ->  post_install(name)

Two details that matter:
  * No kwargs. `call_plugin_hook` ends in `functions.safe_call(..., default=...)`,
    which converts a TypeError from an unknown keyword into `default` -- so a
    bogus kwarg would report a silent success. Also `call_plugin_hook` already
    tolerates a plugin with no `hooks.py` / no `install` attribute (5 of the 11
    ship no hooks.py at all) and handles coroutine hooks.
  * `post_install` is required, not optional: it applies plugin data migrations
    and renders each plugin's settings page. Skipping it leaves the UI missing
    pages even though the hook succeeded.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PLUGINS = [
    "a2ui_zero",
    "a0_websearch",
    "a0_lcm",
    "a0_btw",
    "a0_task_dashboard",
    "a0_action_gate",
    "a0_patch",
    "a0_tool_output_limiter",
    "a0_subagents",
    "a0_repo_map",
    # last: the only heavy one (pip: mnemosyne-memory[embeddings] -> onnxruntime,
    # fastembed, ~200 MB). Gated so a mid-game install cannot saturate the box.
    "a0_mnemosyne",
]

HEAVY = {"a0_mnemosyne"}


def main() -> int:
    from helpers import plugins

    problems = []
    for name in PLUGINS:
        try:
            if not plugins.find_plugin_dir(name):
                print(f"SKIP {name}: not installed")
                continue
            if name in HEAVY and os.environ.get("A0_MNEMOSYNE_AUTO_INSTALL", "0") != "1":
                print(
                    f"SKIP {name}: set A0_MNEMOSYNE_AUTO_INSTALL=1 to install its "
                    "~200 MB embedding stack, or run it later from Settings"
                )
                continue
            result = plugins.call_plugin_hook(name, "install")
            report = plugins.post_install(name)
            errors = (report or {}).get("errors") or []
            print(f"OK   {name}: hook={result} migrations_errors={errors or 'none'}")
        except Exception as exc:  # fail-open: one plugin must not abort the sweep
            problems.append((name, f"{type(exc).__name__}: {exc}"))
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")

    if problems:
        print(f"\n{len(problems)} plugin(s) need attention: {problems}")
        return 1
    print("\ndone")
    return 0


if __name__ == "__main__":
    sys.exit(main())
