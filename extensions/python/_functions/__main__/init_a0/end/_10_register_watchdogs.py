import threading

from helpers.extension import Extension


class RegisterWatchDogs(Extension):

    def execute(self, **kwargs):
        from helpers.plugins import register_watchdogs as register_plugins_watchdogs
        from helpers.api import register_watchdogs as register_api_watchdogs

        # Watchdog registration starts an inotify observer and schedules every
        # plugin root recursively (~7k entries, plus watcher symlinks). Observed
        # twice as a boot stall: the thread dump sits here while :5000 never
        # binds, and the boot watchdog exits 70 after 180 s. Nothing needs the
        # watchers to be live before HTTP, so register them off the boot path.
        def _register() -> None:
            try:
                register_plugins_watchdogs()
                register_api_watchdogs()
            except Exception as error:  # hot-reload is a convenience, never a boot gate
                from helpers.print_style import PrintStyle

                PrintStyle.warning(f"Watchdog registration failed: {error}")

        threading.Thread(
            target=_register,
            name="a0-register-watchdogs",
            daemon=True,
        ).start()
