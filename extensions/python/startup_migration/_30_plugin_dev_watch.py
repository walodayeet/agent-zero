"""Start the plugin dev watcher when ``A0_PLUGIN_DEV=1``.

Sync execute on purpose: ``startup_migration`` extensions are dispatched
synchronously, and starting a daemon thread does not need the loop.
"""

from helpers.extension import Extension


class PluginDevWatch(Extension):
    def execute(self, **kwargs):
        try:
            from helpers import plugin_dev

            plugin_dev.start_watcher()
        except Exception:
            return None
