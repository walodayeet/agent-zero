import { createStore } from "/js/AlpineStore.js";
import {
    getMessageWindowState,
    loadAdjacentMessageWindow,
    scrollMessageWindowToEdge,
} from "/js/messages.js";

// A single giant turn can span many pages with zero user rows between the
// current viewport and the target. Navigation therefore pages until the target
// is actually mounted instead of requesting one page and giving up.
const MAX_NAVIGATION_PAGES = 64;

const model = {
    // Configuration
    scrollMargin: 60,
    prevTolerance: 35,
    nextTolerance: 5,
    _navEpoch: 0,
    _userIntentAt: 0,

    init() {
        const scroller = this._getChatHistoryEl();
        if (scroller) this._bindUserIntent(scroller);
    },

    async scrollToTop() {
        this._navEpoch++;
        await scrollMessageWindowToEdge("start");
    },

    async scrollToBottom() {
        this._navEpoch++;
        await this._scrollToBottomInternal();
    },

    async _scrollToBottomInternal() {
        await scrollMessageWindowToEdge("end");
    },

    async scrollToPrevUserMessage() {
        const scroller = this._getChatHistoryEl();
        if (!scroller) return;
        this._bindUserIntent(scroller);
        const navEpoch = ++this._navEpoch;
        const fence = this._readNavigationFence();
        if (!fence) return;
        const intentAt = this._userIntentAt;

        const threshold = this.scrollMargin - this.prevTolerance; // 25px
        const positions = this._getUserMessagePositions(scroller);
        const currentIndex = positions.findIndex(
            (position) => this._relativeTop(position.el, scroller) >= threshold,
        );

        if (currentIndex > 0) {
            positions[currentIndex - 1].el.scrollIntoView({ block: "start", behavior: "smooth" });
            return;
        }
        if (currentIndex === -1 && positions.length > 0) {
            // All rendered user rows are above the fold: the nearest one is the
            // previous message.
            positions[positions.length - 1].el.scrollIntoView({ block: "start", behavior: "smooth" });
            return;
        }

        // The current user is the first mounted one (or the window starts inside
        // an oversize run with no user at all). Seek a user STRICTLY earlier in
        // document order; "a user is mounted" is not enough, or Prev at the first
        // visible user repeats the same row forever.
        const origin = currentIndex >= 0
            ? positions[currentIndex]
            : positions[positions.length - 1] || null;
        const originKey = origin ? this._userKey(origin.el) : "";
        const found = await this._pageUntil(
            "older",
            fence,
            navEpoch,
            () => {
                const now = this._getUserMessagePositions(scroller);
                if (!originKey) return now.length > 0;
                const index = now.findIndex((position) => this._userKey(position.el) === originKey);
                if (index > 0) return true;
                if (index === -1) return now.length > 0;
                return false;
            },
        );
        if (!this._navigationStillValid(fence, navEpoch, intentAt)) return;
        if (found) {
            const now = this._getUserMessagePositions(scroller);
            const index = originKey
                ? now.findIndex((position) => this._userKey(position.el) === originKey)
                : -1;
            const target = index > 0
                ? now[index - 1]
                : index === -1
                ? this._lastUserAboveThreshold(scroller, threshold) || now[0]
                : null;
            target?.el.scrollIntoView({ block: "start", behavior: "smooth" });
            return;
        }
        if (!getMessageWindowState().hasOlder) {
            scroller.scrollTo({ top: 0, behavior: "instant" });
        }
    },

    async scrollToNextUserMessage() {
        const scroller = this._getChatHistoryEl();
        if (!scroller) return;
        this._bindUserIntent(scroller);
        const navEpoch = ++this._navEpoch;
        const fence = this._readNavigationFence();
        if (!fence) return;
        const intentAt = this._userIntentAt;

        const threshold = this.scrollMargin + this.nextTolerance; // 65px
        const positions = this._getUserMessagePositions(scroller);
        const immediate = positions.find(
            (position) => this._relativeTop(position.el, scroller) > threshold,
        );
        if (immediate) {
            immediate.el.scrollIntoView({ block: "start", behavior: "smooth" });
            return;
        }

        // The current turn's user is the last one at/above the viewport; the next
        // user must come strictly after it in document order, not merely below
        // some post-swap geometry.
        const above = positions.filter(
            (position) => this._relativeTop(position.el, scroller) <= threshold,
        );
        const originKey = above.length ? this._userKey(above[above.length - 1].el) : "";
        const found = await this._pageUntil(
            "newer",
            fence,
            navEpoch,
            () => {
                const now = this._getUserMessagePositions(scroller);
                const isBelow = (position) =>
                    this._relativeTop(position.el, scroller) > threshold;
                if (!originKey) return now.some(isBelow);
                const index = now.findIndex((position) => this._userKey(position.el) === originKey);
                if (index >= 0) return now.slice(index + 1).some(isBelow);
                return now.some(isBelow);
            },
        );
        if (!this._navigationStillValid(fence, navEpoch, intentAt)) return;
        const now = this._getUserMessagePositions(scroller);
        let target = null;
        if (originKey) {
            const index = now.findIndex((position) => this._userKey(position.el) === originKey);
            if (index >= 0) {
                target = now.slice(index + 1).find(
                    (position) => this._relativeTop(position.el, scroller) > threshold,
                ) || now[index + 1] || null;
            }
        }
        if (!target) {
            target = now.find(
                (position) => this._relativeTop(position.el, scroller) > threshold,
            ) || null;
        }
        if (target) {
            target.el.scrollIntoView({ block: "start", behavior: "smooth" });
        } else if (found) {
            this._scrollToFirstUserBelowThreshold(scroller, threshold);
        } else {
            await this._scrollToBottomInternal();
        }
    },

    /**
     * Page in one direction until `predicate()` is true, no page can make
     * progress, or the safety cap is reached. Every request is fenced by the
     * chat identity, a navigation epoch, and the user's own scroll intent so an
     * A->B->A switch, a guid reset, a Top/Bottom click, or a wheel while a page
     * is loading cannot merge or override stale content.
     */
    async _pageUntil(direction, fence, navEpoch, predicate) {
        const intentAt = this._userIntentAt;
        for (let page = 0; page < MAX_NAVIGATION_PAGES; page++) {
            if (!this._navigationStillValid(fence, navEpoch, intentAt)) return false;
            if (predicate()) return true;
            const state = getMessageWindowState();
            const canPage = direction === "older" ? state.hasOlder : state.hasNewer;
            if (!canPage) return false;
            const before = { total: state.total, start: state.start, end: state.end };
            const loaded = await loadAdjacentMessageWindow(direction);
            if (!this._navigationStillValid(fence, navEpoch, intentAt)) return false;
            const after = getMessageWindowState();
            const progressed = loaded || after.total !== before.total ||
                after.start !== before.start || after.end !== before.end;
            if (!progressed) return false;
        }
        return false;
    },

    _navigationStillValid(fence, navEpoch, intentAt) {
        return navEpoch === this._navEpoch &&
            this._fenceCurrent(fence) &&
            this._userIntentAt === intentAt;
    },

    _readNavigationFence() {
        const scroller = this._getChatHistoryEl();
        if (!scroller) return null;
        return {
            scroller,
            context: scroller.dataset?.chatContext || "",
            epoch: scroller.dataset?.chatSyncEpoch || "",
        };
    },

    _fenceCurrent(fence) {
        const scroller = this._getChatHistoryEl();
        return Boolean(
            scroller &&
            scroller === fence.scroller &&
            (scroller.dataset?.chatContext || "") === fence.context &&
            (scroller.dataset?.chatSyncEpoch || "") === fence.epoch
        );
    },

    _bindUserIntent(scroller) {
        if (!scroller || scroller.dataset?.chatNavIntentBound === "1") return;
        scroller.dataset.chatNavIntentBound = "1";
        const note = () => {
            this._userIntentAt = Date.now();
        };
        for (const eventName of ["wheel", "touchstart", "pointerdown"]) {
            scroller.addEventListener(eventName, note, { passive: true });
        }
    },

    _userKey(element) {
        return element?.dataset?.messageKey || element?.id || "";
    },

    _relativeTop(element, scroller) {
        return element.getBoundingClientRect().top -
            scroller.getBoundingClientRect().top;
    },

    _lastUserAboveThreshold(scroller, threshold) {
        const candidates = this._getUserMessagePositions(scroller).filter(
            (position) => this._relativeTop(position.el, scroller) < threshold,
        );
        return candidates.at(-1) || null;
    },

    _scrollToLastUserAboveThreshold(scroller, threshold) {
        this._lastUserAboveThreshold(scroller, threshold)?.el.scrollIntoView({
            block: "start",
            behavior: "smooth",
        });
    },

    _scrollToFirstUserBelowThreshold(scroller, threshold) {
        const target = this._getUserMessagePositions(scroller).find(
            (position) => this._relativeTop(position.el, scroller) > threshold,
        );
        target?.el.scrollIntoView({ block: "start", behavior: "smooth" });
    },

    // Helpers
    _getChatHistoryEl() {
        return document.getElementById("chat-history");
    },

    _getUserMessagePositions(scroller) {
        const userMessageEls = Array.from(
            scroller.querySelectorAll(".message-container.user-container"),
        );
        const getTop = (element) => {
            const elementRect = element.getBoundingClientRect();
            const scrollerRect = scroller.getBoundingClientRect();
            return elementRect.top - scrollerRect.top + scroller.scrollTop;
        };

        return userMessageEls
            .map((el) => ({ el, top: getTop(el) }))
            .sort((a, b) => a.top - b.top);
    }
};

const store = createStore("chatNavigation", model);
export { store };
