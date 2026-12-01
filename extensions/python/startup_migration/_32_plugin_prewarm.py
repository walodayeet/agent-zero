"""Warm plugin imports for the prompt path (see helpers/plugin_prewarm.py)."""

from helpers.extension import Extension


class PluginPrewarm(Extension):
    def execute(self, **kwargs):
        try:
            from helpers import plugin_prewarm

            plugin_prewarm.start()
        except Exception:
            return None
