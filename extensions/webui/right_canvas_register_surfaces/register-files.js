// Registration runs before the workspace paints; the file browser store is
// ~80 KB plus ace/file-tree. Load it on first use only.
let fileBrowserStorePromise = null;
function fileBrowserStore() {
  fileBrowserStorePromise ||= import("/components/modals/file-browser/file-browser-store.js").then((m) => m.store);
  return fileBrowserStorePromise;
}

function waitForElement(selector, timeoutMs = 3000) {
  const found = document.querySelector(selector);
  if (found) return Promise.resolve(found);
  return new Promise((resolve) => {
    const timeout = globalThis.setTimeout(() => {
      observer.disconnect();
      resolve(document.querySelector(selector));
    }, timeoutMs);
    const observer = new MutationObserver(() => {
      const element = document.querySelector(selector);
      if (!element) return;
      globalThis.clearTimeout(timeout);
      observer.disconnect();
      resolve(element);
    });
    observer.observe(document.body, { childList: true, subtree: true });
  });
}

export default async function registerFilesSurface(surfaces) {
  surfaces.registerSurface({
    id: "files",
    title: "Files",
    icon: "folder",
    order: 5,
    modalPath: "modals/file-browser/file-browser.html",
    async beginDockHandoff() {
      (await fileBrowserStore()).beginSurfaceHandoff?.();
    },
    async finishDockHandoff(payload = {}) {
      (await fileBrowserStore()).finishSurfaceHandoff?.(payload);
    },
    async cancelDockHandoff() {
      (await fileBrowserStore()).cancelSurfaceHandoff?.();
    },
    async open(payload = {}) {
      const panel = await waitForElement('[data-surface-id="files"] .file-browser-root');
      if (!panel) throw new Error("Files surface panel did not mount.");
      const store = await fileBrowserStore();
      await store.openSurface(payload.path || payload.filePath || payload.directory || "", payload.options);
    },
    async canClose() {
      const store = await fileBrowserStore();
      return !store.isBulkBusy && !store.isRenaming;
    },
  });
}
