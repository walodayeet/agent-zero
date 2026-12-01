import html
import os
import sys
import time
from collections.abc import Mapping

import webcolors

from . import files  # Load before strings; helpers.files imports sanitize_string.
from .strings import sanitize_string

_runtime_module = None

# Under `StandardOutput=journal` systemd hands the service a *non-blocking*
# socket. A burst of output (A0_WS_DEBUG / dev mode) can fill journald's buffer,
# at which point print() raises BlockingIOError(errno.EAGAIN). That used to
# propagate out of logging and kill whatever async task was logging -- e.g. the
# state push that was reporting progress -- so the turn died on a log line.
#
# Written with os.write rather than print(): a buffered TextIOWrapper keeps its
# pending bytes after a failed flush, so retrying print() re-emits already
# attempted text (observed as duplicated log lines). os.write gives exact
# partial-write accounting. If the buffer stays full we drop the line:
# diagnostics must never take down real work.
#
# Fail-fast: this runs inside the event loop (state_monitor pushes log a line per
# push under A0_WS_DEBUG), so it must never sleep. One EAGAIN marks stdout as
# backed up and further lines are dropped until the window expires; retrying in
# the same window only adds syscalls and stalls the loop the drains would need.
#
# Suppression applies only to chatty output. `error`/`warning` always attempt a
# write: swallowing the one line that explains a failure is worse than paying a
# syscall, and a journald socket usually drains in a few milliseconds.
_SUPPRESS_SECONDS = 0.05
_suppress_until = 0.0
_dropped_writes = 0


def _stdout_needs_stream_write() -> bool:
    """True when stdout must be written through its stream object, not the fd.

    `os.write` is the right tool only for a POSIX pipe/socket that can EAGAIN.
    For a real console the object owns the encoding and translation:
    Windows is `io._WindowsConsoleIO` (UTF-16, emoji-safe), and a POSIX tty
    handled by a wrapper (macOS console, `sys.stdout` replaced by an encoder)
    would otherwise receive raw bytes.
    """
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        # A stream that cannot answer is not a plain POSIX pipe we may bypass.
        return True


def _emit_stdout(text, end, flush, critical=False):
    """Write to stdout, tolerating a full non-blocking pipe/socket."""
    global _dropped_writes, _suppress_until
    payload = (text + (end or ""))
    if not payload:
        return True
    try:
        fd = sys.stdout.fileno()
    except (AttributeError, ValueError, OSError):
        # No real descriptor (StringIO, pytest's capsys). Nothing can block, so
        # write through the object and keep captured output intact.
        try:
            sys.stdout.write(payload)
            if flush:
                sys.stdout.flush()
            return True
        except (OSError, ValueError):
            _dropped_writes += 1
            return False
    # `os.write` bypasses the stream object, which is wrong on Windows: stdout is
    # an `io._WindowsConsoleIO` that translates to UTF-16 for the console. Raw
    # bytes there give mojibake or UnicodeEncodeError for the box/emoji characters
    # this module prints. Windows console writes do not EAGAIN the way a
    # non-blocking journald socket does, so there is nothing to guard either.
    if os.name == "nt" or _stdout_needs_stream_write():
        try:
            sys.stdout.write(payload)
            if flush:
                sys.stdout.flush()
            return True
        except (OSError, ValueError):
            _dropped_writes += 1
            return False
    if not critical and time.monotonic() < _suppress_until:
        # Known backed up: drop without a syscall.
        _dropped_writes += 1
        return False
    data = payload.encode("utf-8", "replace")
    while data:
        try:
            written = os.write(fd, data)
        except BlockingIOError:
            _suppress_until = time.monotonic() + _SUPPRESS_SECONDS
            _dropped_writes += 1
            return False
        except (OSError, ValueError):
            # Broken pipe / closed stdout: nothing useful left to do.
            _dropped_writes += 1
            return False
        data = data[written:]
    return True


def _get_runtime():
    global _runtime_module
    if _runtime_module is None:
        from . import runtime as runtime_module  # Local import to avoid circular dependency

        _runtime_module = runtime_module
    return _runtime_module

class PrintStyle:
    last_endline = True

    def __init__(self, bold=False, italic=False, underline=False, font_color="default", background_color="default", padding=False, log_only=False):
        self.bold = bold
        self.italic = italic
        self.underline = underline
        self.font_color = font_color
        self.background_color = background_color
        self.padding = padding
        self.padding_added = False  # Flag to track if padding was added
        self.log_only = log_only
        # Error/warning output must not be swallowed by the stdout
        # back-pressure suppression window: it is the line that explains a fault.
        self.critical = False

    def _get_rgb_color_code(self, color, is_background=False):
        try:
            if color.startswith("#") and len(color) == 7:
                r = int(color[1:3], 16)
                g = int(color[3:5], 16)
                b = int(color[5:7], 16)
            else:
                rgb_color = webcolors.name_to_rgb(color)
                r, g, b = rgb_color.red, rgb_color.green, rgb_color.blue

            if is_background:
                return f"\033[48;2;{r};{g};{b}m", f"background-color: rgb({r}, {g}, {b});"
            else:
                return f"\033[38;2;{r};{g};{b}m", f"color: rgb({r}, {g}, {b});"
        except ValueError:
            return "", ""

    def _get_styled_text(self, text):
        start = ""
        end = "\033[0m"  # Reset ANSI code
        if self.bold:
            start += "\033[1m"
        if self.italic:
            start += "\033[3m"
        if self.underline:
            start += "\033[4m"
        font_color_code, _ = self._get_rgb_color_code(self.font_color)
        background_color_code, _ = self._get_rgb_color_code(self.background_color, True)
        start += font_color_code
        start += background_color_code
        return start + text + end

    def _get_html_styled_text(self, text):
        styles = []
        if self.bold:
            styles.append("font-weight: bold;")
        if self.italic:
            styles.append("font-style: italic;")
        if self.underline:
            styles.append("text-decoration: underline;")
        _, font_color_code = self._get_rgb_color_code(self.font_color)
        _, background_color_code = self._get_rgb_color_code(self.background_color, True)
        styles.append(font_color_code)
        styles.append(background_color_code)
        style_attr = " ".join(styles)
        escaped_text = html.escape(text).replace("\n", "<br>")  # Escape HTML special characters
        return f'<span style="{style_attr}">{escaped_text}</span>'

    def _add_padding_if_needed(self):
        if self.padding and not self.padding_added:
            if not self.log_only:
                _emit_stdout("", "\n", True)  # Blank line for padding
            self.padding_added = True

    @staticmethod
    def _format_args(args, sep):
        if not args:
            return ""

        head, *tail = args

        if isinstance(head, str) and tail and ("%" in head or "{" in head):
            is_mapping = len(tail) == 1 and isinstance(tail[0], Mapping)
            try:
                return head % (tail[0] if is_mapping else tuple(tail))
            except (TypeError, ValueError, KeyError):
                try:
                    return head.format(**tail[0]) if is_mapping else head.format(*tail)
                except (KeyError, IndexError, ValueError):
                    pass

        return sep.join(str(item) for item in args)

    @staticmethod
    def _prefixed_args(prefix: str, args: tuple) -> tuple:
        if not args:
            return (f"{prefix}:",)

        first, *rest = args
        if isinstance(first, str):
            return (f"{prefix}: {first}", *rest)

        return (f"{prefix}:", *args)

    def get(self, *args, sep=' ', **kwargs):
        text = self._format_args(args, sep)

        # Automatically mask secrets in all print output
        try:
            if not hasattr(self, "secrets_mgr"):
                from helpers.secrets import get_secrets_manager
                self.secrets_mgr = get_secrets_manager()
            text = self.secrets_mgr.mask_values(text)
        except Exception:
            # If masking fails, proceed without masking to avoid breaking functionality
            pass

        text = sanitize_string(text)

        return text, self._get_styled_text(text), self._get_html_styled_text(text)

    def print(self, *args, sep=' ', end='\n', flush=True):
        self._add_padding_if_needed()
        if not PrintStyle.last_endline:
            if not self.log_only:
                _emit_stdout("", "\n", flush, critical=self.critical)
        _, styled_text, _ = self.get(*args, sep=sep)
        if not self.log_only:
            _emit_stdout(styled_text, end, flush, critical=self.critical)
        PrintStyle.last_endline = end.endswith('\n')

    def stream(self, *args, sep=' ', flush=True):
        self._add_padding_if_needed()
        _, styled_text, _ = self.get(*args, sep=sep)
        if not self.log_only:
            _emit_stdout(styled_text, "", flush, critical=self.critical)
        PrintStyle.last_endline = False

    def is_last_line_empty(self):
        lines = sys.stdin.readlines()
        return bool(lines) and not lines[-1].strip()

    @staticmethod
    def standard(*args, sep=' ', end='\n', flush=True):
        PrintStyle().print(*args, sep=sep, end=end, flush=flush)

    @staticmethod
    def hint(*args, sep=' ', end='\n', flush=True):
        prefixed = PrintStyle._prefixed_args("Hint", args)
        PrintStyle(font_color="#6C3483", padding=True).print(*prefixed, sep=sep, end=end, flush=flush)

    @staticmethod
    def info(*args, sep=' ', end='\n', flush=True):
        prefixed = PrintStyle._prefixed_args("Info", args)
        PrintStyle(font_color="#0000FF", padding=True).print(*prefixed, sep=sep, end=end, flush=flush)

    @staticmethod
    def success(*args, sep=' ', end='\n', flush=True):
        prefixed = PrintStyle._prefixed_args("Success", args)
        PrintStyle(font_color="#008000", padding=True).print(*prefixed, sep=sep, end=end, flush=flush)

    @staticmethod
    def warning(*args, sep=' ', end='\n', flush=True):
        prefixed = PrintStyle._prefixed_args("Warning", args)
        style = PrintStyle(font_color="#FFA500", padding=True)
        style.critical = True
        style.print(*prefixed, sep=sep, end=end, flush=flush)

    @staticmethod
    def debug(*args, sep=' ', end='\n', flush=True):
        # Only emit debug output when running in development mode
        try:
            runtime_module = _get_runtime()
            if not runtime_module.is_development():
                return
        except Exception:
            # If runtime detection fails, default to emitting to avoid hiding logs during development setup
            pass
        prefixed = PrintStyle._prefixed_args("Debug", args)
        PrintStyle(font_color="#808080", padding=True).print(*prefixed, sep=sep, end=end, flush=flush)

    @staticmethod
    def error(*args, sep=' ', end='\n', flush=True):
        prefixed = PrintStyle._prefixed_args("Error", args)
        style = PrintStyle(font_color="red", padding=True)
        style.critical = True
        style.print(*prefixed, sep=sep, end=end, flush=flush)
