// Registration runs before the workspace paints; desktop-store is ~100 KB of
// websocket/api surface code. Load it on first use only.
let desktopStorePromise = null;
function desktopStore() {
  desktopStorePromise ||= import("/plugins/_desktop/webui/desktop-store.js").then((m) => m.store);
  return desktopStorePromise;
}

function waitForElement(selector, timeoutMs = 10000) {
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

export default async function registerDesktopSurface(surfaces) {
  surfaces.registerSurface({
    id: "desktop",
    title: "Desktop",
    icon: "tuxee",
    order: 20,
    modalPath: "/plugins/_desktop/webui/main.html",
    async beginDockHandoff() {
      (await desktopStore()).beforeDesktopHostHandoff?.();
    },
    async finishDockHandoff(payload = {}) {
      if (payload.opened !== false) (await desktopStore()).afterDesktopHostShown?.({ source: "dock" });
    },
    async cancelDockHandoff() {
      (await desktopStore()).cancelDesktopHostHandoff?.();
    },
    async blurKeyboardTarget() {
      (await desktopStore()).blurKeyboardTarget?.();
    },
    async sendKeyboardInput(input) {
      return (await desktopStore()).sendKeyboardInput?.(input) || false;
    },
    async open(payload = {}) {
      const panel = await waitForElement('[data-surface-id="desktop"] .desktop-panel');
      if (!panel) throw new Error("Desktop surface panel did not mount.");
      const store = await desktopStore();
      await store.onMount?.(panel, { mode: "canvas" });
      await store.onOpen?.(payload);
      store.afterDesktopHostShown?.({ source: payload?.source || "canvas" });
    },
    async close(payload = {}) {
      (await desktopStore()).beforeHostHidden?.({ unloadDesktop: payload?.reason === "mobile" });
    },
  });
}
