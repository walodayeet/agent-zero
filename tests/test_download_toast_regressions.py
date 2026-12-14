from pathlib import Path
import shutil
import subprocess

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read(*parts: str) -> str:
    return PROJECT_ROOT.joinpath(*parts).read_text(encoding="utf-8")


def extract_js_function(source: str, name: str) -> str:
    start = source.find(f"function {name}(")
    if start < 0:
        raise AssertionError(f"Could not find JavaScript function: {name}")
    brace = source.find("{", start)
    if brace < 0:
        raise AssertionError(f"Could not find opening brace for JavaScript function: {name}")
    depth = 0
    quote = ""
    escape = False
    line_comment = False
    block_comment = False
    regex_literal = False
    regex_char_class = False
    index = brace

    while index < len(source):
        char = source[index]
        next_char = source[index + 1] if index + 1 < len(source) else ""

        if line_comment:
            line_comment = char != "\n"
        elif block_comment:
            if char == "*" and next_char == "/":
                block_comment = False
                index += 1
        elif regex_literal:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == "[":
                regex_char_class = True
            elif char == "]":
                regex_char_class = False
            elif char == "/" and not regex_char_class:
                regex_literal = False
        elif quote:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == quote:
                quote = ""
        elif char == "/" and next_char == "/":
            line_comment = True
            index += 1
        elif char == "/" and next_char == "*":
            block_comment = True
            index += 1
        elif char == "/" and previous_non_space(source, index) in {"=", "(", ",", ":"}:
            regex_literal = True
            regex_char_class = False
        elif char in {"'", '"', "`"}:
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]

        index += 1

    raise AssertionError(f"Could not find complete JavaScript function: {name}")


def previous_non_space(source: str, index: int) -> str:
    cursor = index - 1
    while cursor >= 0 and source[cursor].isspace():
        cursor -= 1
    return source[cursor] if cursor >= 0 else ""


def test_notification_store_supports_persistent_grouped_toasts():
    store = read("webui", "components", "notifications", "notification-store.js")
    toast_stack = read("webui", "components", "notifications", "notification-toast-stack.html")
    api = read("api", "notification_create.py")
    plugins = read("helpers", "plugins.py")
    update_check = read("extensions", "python", "user_message_ui", "_10_update_check.py")

    assert "isPersistentToast(toast)" in store
    assert "return this.getToastDisplayTime(toast) <= 0;" in store
    # The persistence guard must NOT live in `clearToastTimer`: returning early there
    # left a timer armed on a toast that had just become persistent, so it vanished
    # anyway. It belongs only where a NEW timer would be scheduled.
    assert store.count("if (this.isPersistentToast(toast)) return;") == 1
    assert "clearToastTimer(toastId) {" in store
    clear_body = store.split("clearToastTimer(toastId) {", 1)[1].split("\n  },", 1)[0]
    assert "isPersistentToast" not in clear_body, "clearing a timer is always safe"
    # ...and the persistent-toast survival path is still wired.
    restart_body = store.split("restartToastTimer(toastId) {", 1)[1].split("\n  },", 1)[0]
    assert "this.clearToastTimer(toastId);" in restart_body
    assert "if (this.isPersistentToast(toast)) return;" in restart_body
    assert "this.restartToastTimer(toast.toastId);" in store
    assert "this.removeFromToastStack(existingToast.toastId);" in store
    assert "if display_time < 0:" in api
    assert "if display_time <= 0:" not in api
    assert 'id="plugins_frontend_reload",' in plugins
    assert "$store.notificationStore.dismissToastAndReload(toast.toastId)" in plugins
    assert "onclick=\"window.location.reload()\"" not in plugins
    assert 'id=notif.get("id", "update_check_available"),' in update_check
    assert "display_time=0," in plugins
    assert "display_time=0," in update_check
    assert 'class="toast-action-row"' in plugins
    assert 'class="toast-action-row"' in update_check
    assert 'class="button confirm"' in update_check
    assert "$store.notificationStore.dismissToast(toast.toastId)" in update_check
    assert ".toast-action-row" in toast_stack
    assert "margin-top: var(--spacing-sm);" in toast_stack
    assert "async dismissToastAndReload(toastId)" in store
    assert 'await API.callJsonApi("notifications_mark_read"' in store
    # The reload must be unconditional: gating it on `response.success` meant a
    # `{success:true, marked_count:0}` (unknown id) or a thrown request left the user
    # with no reload at all. Persist first, then always reload.
    assert "window.location.reload();" in store
    assert "if (response?.success) window.location.reload();" not in store
    reload_body = store.split("async dismissToastAndReload(toastId) {", 1)[1].split("\n  },", 1)[0]
    assert "try {" in reload_body and "await API.callJsonApi" in reload_body
    assert reload_body.index("window.location.reload();") > reload_body.index("} catch")


def test_notification_action_buttons_work_in_notifications_modal():
    store = read("webui", "components", "notifications", "notification-store.js")
    modal = read("webui", "components", "notifications", "notification-modal.html")

    # Action buttons inside notification messages are authored against the
    # toast-stack scope (``toast.toastId``). The notifications modal renders the
    # same message HTML through x-html, so it must expose a toast-compatible
    # scope or the buttons silently fail there.
    # The requirement is a toast-compatible scope (so `toast.toastId` resolves), not
    # one particular inline expression. Building the id inline was a THIRD copy of the
    # scheme and produced `toast-undefined` for id-less items, so it now comes from the
    # store's `toastViewFor()`.
    assert "toast: $store.notificationStore?.toastViewFor(notification)" in modal
    assert "'toast-' + notification.id" not in modal
    assert "toastViewFor(notification)" in store

    # Reload actions must keep working when the notification is not in the
    # toast stack anymore (clicked from the notifications modal).
    assert "const notificationId = toast?.id || notificationIdFromToastId(toastId);" in store
    assert "toastId.startsWith(toastIdPrefix)" in store
    assert "toastId.slice(toastIdPrefix.length)" in store

    # Plain dismissal from the modal mirrors the toast behavior by marking the
    # notification as read instead of being a silent no-op.
    assert "const notificationId = notificationIdFromToastId(toastId);" in store
    assert "if (notificationId) this.markAsRead(notificationId);" in store


def test_backup_zip_downloads_emit_grouped_preparing_and_downloading_toasts():
    store = read("webui", "components", "settings", "backup", "backup-store.js")

    assert 'window.toastFrontendInfo?.("Preparing download...", "Download", 0, group, undefined, true);' in store
    assert 'window.toastFrontendInfo?.("Downloading...", "Download", 3, group, undefined, true);' in store
    assert 'window.toastFrontendError?.(message || "Download failed", "Download Error", 8, group, undefined, true);' in store
    assert 'this.createDownloadToastGroup("backup-create")' in store
    assert 'this.createDownloadToastGroup("backup-download")' in store

    create_start = store.index("async createBackup()")
    create_prepare = store.index("this.showDownloadPreparingToast(downloadToastGroup);", create_start)
    create_fetch = store.index("const response = await fetchApi('/backup_create'", create_start)
    assert create_prepare < create_fetch

    download_start = store.index("async downloadBackup")
    download_prepare = store.index("this.showDownloadPreparingToast(downloadToastGroup);", download_start)
    download_fetch = store.index("const response = await fetchApi('/backup_download'", download_start)
    assert download_prepare < download_fetch


def test_file_browser_zip_downloads_emit_grouped_preparing_and_downloading_toasts():
    store = read("webui", "components", "modals", "file-browser", "file-browser-store.js")

    assert 'window.toastFrontendInfo?.("Preparing download...", "Download", 0, group, undefined, true);' in store
    assert 'window.toastFrontendInfo?.("Downloading...", "Download", 3, group, undefined, true);' in store
    assert 'this.createDownloadToastGroup("file-browser-bulk-download")' in store
    assert 'this.createDownloadToastGroup("file-browser-directory-download")' in store
    assert "return this.downloadDirectory(file);" in store
    assert "link.download = result.name;" in store

    bulk_start = store.index("async bulkDownloadFiles()")
    bulk_prepare = store.index("this.showDownloadPreparingToast(downloadToastGroup);", bulk_start)
    bulk_fetch = store.index("await this.startDownload(selectedFiles);", bulk_start)
    assert bulk_prepare < bulk_fetch

    directory_start = store.index("async downloadDirectory(file)")
    directory_prepare = store.index("this.showDownloadPreparingToast(downloadToastGroup);", directory_start)
    directory_fetch = store.index("await this.startDownload([file]);", directory_start)
    assert directory_prepare < directory_fetch


def test_message_path_links_keep_spaces_in_file_names():
    # This regression executes convertPathsToLinks with Node.js to catch browser-path parsing drift.
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the message path-linking regression.")

    messages = read("webui", "js", "messages.js")
    function_source = extract_js_function(messages, "convertPathsToLinks")

    script = f"""
{function_source}

function assertIncludes(value, expected) {{
  if (!value.includes(expected)) {{
    throw new Error(`Expected ${{JSON.stringify(value)}} to include ${{JSON.stringify(expected)}}`);
  }}
}}

function assertNotIncludes(value, expected) {{
  if (value.includes(expected)) {{
    throw new Error(`Expected ${{JSON.stringify(value)}} not to include ${{JSON.stringify(expected)}}`);
  }}
}}

const spaced = convertPathsToLinks("Location: /a0/usr/workdir/New Document.md");
assertIncludes(spaced, 'data-path="/a0/usr/workdir/New Document.md"');
assertIncludes(spaced, '>New Document.md</a>');
assertNotIncludes(spaced, '>New</a> Document.md');

const sentence = convertPathsToLinks("Saved at /a0/usr/workdir/New Document.md and ready.");
assertIncludes(sentence, 'data-path="/a0/usr/workdir/New Document.md"');
assertNotIncludes(sentence, 'and ready</a>');

const directory = convertPathsToLinks("Directory: /a0/usr/workdir is ready");
assertIncludes(directory, 'data-path="/a0/usr/workdir"');

for (const prefix of ["file://", "/api/download_work_dir_file?path="]) {{
  const linked = convertPathsToLinks(`<code>${{prefix}}/a0/usr/workdir/web_os.html</code>`);
  assertIncludes(linked, 'data-path="/a0/usr/workdir/web_os.html"');
  assertNotIncludes(linked, prefix);
}}

for (const html of [
  '<a href="/api/download_work_dir_file?path=/a0/usr/workdir/web_os.html">/a0/usr/workdir/web_os.html</a>',
  '<pre><code>/api/download_work_dir_file?path=/a0/usr/workdir/web_os.html</code></pre>',
  '<img src="/a0/usr/workdir/image.png">',
]) {{
  if (convertPathsToLinks(html) !== html) throw new Error(`Changed protected HTML: ${{html}}`);
}}
"""
    subprocess.run(["node"], input=script, check=True, text=True)


def test_message_path_links_support_windows_drive_paths():
    # Bare-metal Windows reports real host paths (C:\...) in tool output and chat
    # text, so linkify must resolve them to the same clickable file links.
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the message path-linking regression.")

    function_source = extract_js_function(read("webui", "js", "messages.js"), "convertPathsToLinks")
    script = f"""
{function_source}

function assertIncludes(value, expected) {{
  if (!value.includes(expected)) {{
    throw new Error(`Expected ${{JSON.stringify(value)}} to include ${{JSON.stringify(expected)}}`);
  }}
}}

const file = convertPathsToLinks("Saved to C:\\\\Users\\\\example\\\\agent-zero\\\\usr\\\\workdir\\\\out.txt done");
assertIncludes(file, 'data-path="C:\\\\Users\\\\example\\\\agent-zero\\\\usr\\\\workdir\\\\out.txt"');
assertIncludes(file, '>out.txt</a>');

const spaced = convertPathsToLinks("See D:\\\\data\\\\my file.txt now");
assertIncludes(spaced, 'data-path="D:\\\\data\\\\my file.txt"');
assertIncludes(spaced, '>my file.txt</a>');

const folder = convertPathsToLinks("Directory C:\\\\Users\\\\example\\\\agent-zero\\\\usr\\\\workdir is ready");
assertIncludes(folder, 'data-path="C:\\\\Users\\\\example\\\\agent-zero\\\\usr\\\\workdir"');

// A colon outside a drive path must not become a link.
for (const text of ["ratio 3:4 is fine", "see https://example.com/a/b"]) {{
  if (convertPathsToLinks(text) !== text) throw new Error(`Linked non-path text: ${{text}}`);
}}
"""
    subprocess.run(["node"], input=script, check=True, text=True)


def test_message_path_links_support_forward_slash_drive_paths():
    # Windows accepts both C:\dir\file and C:/dir/file; tool output uses either.
    if not shutil.which("node"):
        pytest.skip("Node.js is required to execute the message path-linking regression.")

    function_source = extract_js_function(read("webui", "js", "messages.js"), "convertPathsToLinks")
    script = f"""
{function_source}

function assertIncludes(value, expected) {{
  if (!value.includes(expected)) {{
    throw new Error(`Expected ${{JSON.stringify(value)}} to include ${{JSON.stringify(expected)}}`);
  }}
}}

const slash = convertPathsToLinks("Saved to C:/Users/example/a0/out.txt done");
assertIncludes(slash, 'data-path="C:/Users/example/a0/out.txt"');
assertIncludes(slash, '>out.txt</a>');

const folder = convertPathsToLinks("Dir C:/Users/example is ready");
assertIncludes(folder, 'data-path="C:/Users/example"');
"""
    subprocess.run(["node"], input=script, check=True, text=True)
