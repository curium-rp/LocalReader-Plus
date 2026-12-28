// @ts-check
import { state } from "./state.js";
import { fetchJSON } from "./api.js";
import { syncBackToReadingButton } from "./ui.js";
import {
  isHorizontalMode,
  layoutSpreads,
  revealInSpread,
  updateHorizontalSpreadFocus,
  syncHorizontalFocusBaseline,
} from "./horizontal.js";
import { updateProgressDisplay } from "./progress.js";
import { isSyncActive, syncState } from "../falco_api/falcotype-sync-state.js";

/**
 * Reader viewport camera, vertical 20%/20% focus zone, render-sequence guard,
 * camera-jump lock, focus-aware 2s-idle camera fallback logging, and unified
 * single-owner image-load realignment.
 */

export const FOCUS_TOP = 0.20;
export const FOCUS_BOTTOM = 0.20;
export const CAMERA_ANCHOR_RATIO = 0.40;
export const CAMERA_IDLE_SAVE_MS = 2000;
const CAMERA_FOCUS_DEBOUNCE_MS = 500;

const USER_INTENT_MS = 700;
// Keys that natively scroll the reader. PageUp/PageDown turn pages and Space plays
// (shortcuts.js); counting them made a page turn's own scroll look like the user's.
const NAV_KEYS = new Set(["ArrowUp", "ArrowDown", "Home", "End"]);

/**
 * @type {{
 *   captureCameraAnchor: ((ratio?: number) => any) | null,
 *   resolveAnchorToUnit: ((anchor: any, model: any) => number | null) | null,
 *   getPaintedUnitElement: ((pageIndex: number, unitIndex: number) => HTMLElement | null) | null,
 *   findBlockElementInRoot: ((root: ParentNode | null, blockId: string | null | undefined, pageIndex?: number | null) => HTMLElement | null) | null,
 *   getChapterModel: ((pageIndex: number) => any) | null,
 * }}
 */
const cameraHooks = {
  captureCameraAnchor: null,
  resolveAnchorToUnit: null,
  getPaintedUnitElement: null,
  findBlockElementInRoot: null,
  getChapterModel: null,
};

/**
 * Register location/model helpers so `camera.js` stays acyclic with `location.js` and `library.js`.
 * @param {{
 *   captureCameraAnchor?: (ratio?: number) => any,
 *   resolveAnchorToUnit?: (anchor: any, model: any) => number | null,
 *   getPaintedUnitElement?: (pageIndex: number, unitIndex: number) => HTMLElement | null,
 *   findBlockElementInRoot?: (root: ParentNode | null, blockId: string | null | undefined, pageIndex?: number | null) => HTMLElement | null,
 *   getChapterModel?: (pageIndex: number) => any,
 * }} hooks
 */
export function bindCameraHooks({
  captureCameraAnchor,
  resolveAnchorToUnit,
  getPaintedUnitElement,
  findBlockElementInRoot,
  getChapterModel,
} = {}) {
  if (typeof captureCameraAnchor === "function") cameraHooks.captureCameraAnchor = captureCameraAnchor;
  if (typeof resolveAnchorToUnit === "function") cameraHooks.resolveAnchorToUnit = resolveAnchorToUnit;
  if (typeof getPaintedUnitElement === "function") cameraHooks.getPaintedUnitElement = getPaintedUnitElement;
  if (typeof findBlockElementInRoot === "function") cameraHooks.findBlockElementInRoot = findBlockElementInRoot;
  if (typeof getChapterModel === "function") cameraHooks.getChapterModel = getChapterModel;
}

let renderPageSeq = 0;
let userIntentUntil = 0;
let checkQueued = false;
let focusTrackingBound = false;

let cameraJumpSeq = 0;
let cameraJumping = false;
/** @type {ReturnType<typeof setTimeout> | null} */
let cameraJumpTimer = null;

let cameraRestoreDepth = 0;
/** @type {ReturnType<typeof setTimeout> | null} */
let cameraIdleTimer = null;
/** @type {string | null} */
let cameraPendingDocId = null;
/** @type {string | null} */
let lastSavedCameraKey = null;
/** @type {boolean | null} */
let lastSavedCameraFocused = null;
let cameraWriteSeq = 0;

/** @type {IntersectionObserver | null} */
let activeImgObserver = null;

/**
 * Current render sequence number; increments on every `renderPage()` call.
 * Delayed timers (TOC, footnotes, search, images) check this to cancel cleanly.
 * @returns {number}
 */
export function getRenderSeq() {
  return renderPageSeq;
}

/**
 * Advance the render sequence number and disconnect any prior page image observer.
 * @returns {number}
 */
export function nextRenderSeq() {
  renderPageSeq += 1;
  disconnectPageImageObserver();
  userIntentUntil = 0;
  return renderPageSeq;
}

export function disconnectPageImageObserver() {
  if (activeImgObserver) {
    activeImgObserver.disconnect();
    activeImgObserver = null;
  }
}

export function resetUserScrollIntent() {
  userIntentUntil = 0;
}

/**
 * @returns {boolean}
 */
export function isCameraJumping() {
  return cameraJumping || Boolean(/** @type {any} */ (window).isJumpingCamera);
}

/**
 * Acquire a sequence-guarded camera-jump lock (prevents rapid clicks from
 * letting an earlier timeout release the lock prematurely).
 * Returns a release helper `{ release(delayMs?) }`.
 *
 * @returns {{ seq: number, release: (delayMs?: number) => void }}
 */
export function beginCameraJump() {
  const seq = ++cameraJumpSeq;
  if (cameraJumpTimer) {
    clearTimeout(cameraJumpTimer);
    cameraJumpTimer = null;
  }
  cameraJumping = true;
  /** @type {any} */ (window).isJumpingCamera = true;
  return {
    seq,
    release(delayMs = 0) {
      const unlock = () => {
        if (seq !== cameraJumpSeq) return;
        cameraJumpTimer = null;
        cameraJumping = false;
        /** @type {any} */ (window).isJumpingCamera = false;
      };
      if (delayMs > 0) {
        if (cameraJumpTimer) clearTimeout(cameraJumpTimer);
        cameraJumpTimer = setTimeout(unlock, delayMs);
      } else {
        unlock();
      }
    },
  };
}

/**
 * @returns {HTMLElement | null}
 */
export function getReaderScroller() {
  return /** @type {HTMLElement | null} */ (document.querySelector(".content-area"));
}

/**
 * @param {Element} scroller
 * @returns {{ rect: DOMRect, top: number, bottom: number }}
 */
function focusZone(scroller) {
  const rect = scroller.getBoundingClientRect();
  return {
    rect,
    top: rect.top + rect.height * FOCUS_TOP,
    bottom: rect.bottom - rect.height * FOCUS_BOTTOM,
  };
}

/**
 * Loose test used for user scrolls: any part of the block still in the zone.
 * @param {Element | null} el
 * @param {Element | null} [scroller]
 * @returns {boolean}
 */
export function isInFocusZone(el, scroller = getReaderScroller()) {
  if (!el || !scroller) return false;
  const r = el.getBoundingClientRect();
  const z = focusZone(scroller);
  return r.bottom > z.top && r.top < z.bottom;
}

/**
 * Strict test used for auto-scroll: block fully inside the zone, or (for
 * blocks taller than the zone) its top is at/above the zone top and it still
 * covers the zone.
 * @param {DOMRect} r
 * @param {{ rect: DOMRect, top: number, bottom: number }} z
 * @returns {boolean}
 */
function sitsInFocusZone(r, z) {
  const zoneH = z.bottom - z.top;
  if (r.height <= zoneH) return r.top >= z.top && r.bottom <= z.bottom;
  return r.top >= z.rect.top && r.top <= z.top + 1 && r.bottom >= z.bottom;
}

/**
 * Keep an element within the vertical 20%/20% focus zone.
 * @param {Element | null} el
 * @param {{ behavior?: ScrollBehavior, force?: boolean }} [options]
 * @returns {boolean}
 */
export function keepInFocus(el, { behavior = "smooth", force = false } = {}) {
  const scroller = getReaderScroller();
  if (!el || !scroller) return false;
  const r = el.getBoundingClientRect();
  if (r.height === 0 && r.width === 0) return false; // not laid out yet
  const z = focusZone(scroller);
  if (!force && sitsInFocusZone(r, z)) return false;

  const zoneOffset = z.top - z.rect.top;
  const elTop = r.top - z.rect.top + scroller.scrollTop;
  const maxScroll = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
  const target = Math.min(maxScroll, Math.max(0, elTop - zoneOffset));
  if (Math.abs(target - scroller.scrollTop) < 2) return false;
  scroller.scrollTo({ top: target, behavior });
  return true;
}

/**
 * Align an element to the top of the reader viewport (or reveal its spread in horizontal mode).
 * @param {Element | null} targetEl
 */
export function alignElementToReaderTop(targetEl) {
  if (!targetEl) return;
  if (isHorizontalMode()) {
    revealInSpread(targetEl);
    return;
  }

  const scrollContainer = getReaderScroller();
  if (!scrollContainer) return;

  const stickyHeader = /** @type {HTMLElement | null} */ (scrollContainer.querySelector(":scope > header"));
  const headerHeight = stickyHeader ? stickyHeader.offsetHeight : 0;
  const elRect = targetEl.getBoundingClientRect();
  const containerRect = scrollContainer.getBoundingClientRect();
  const relativeTop = elRect.top - containerRect.top + scrollContainer.scrollTop;
  scrollContainer.scrollTop = Math.max(0, relativeTop - headerHeight);
}

/**
 * Align an element so its vertical anchor aligns to `ratio` (default 40%) of the
 * reader viewport (or reveal its spread in horizontal mode).
 * Capturing at 40% and restoring at 40% prevents drift across close/reopen cycles.
 *
 * @param {Element | null} targetEl
 * @param {number} [ratio=CAMERA_ANCHOR_RATIO]
 */
export function alignElementToViewportRatio(targetEl, ratio = CAMERA_ANCHOR_RATIO) {
  if (!targetEl) return;
  if (isHorizontalMode()) {
    revealInSpread(targetEl);
    return;
  }

  const scrollContainer = getReaderScroller();
  if (!scrollContainer) return;

  const stickyHeader = /** @type {HTMLElement | null} */ (scrollContainer.querySelector(":scope > header"));
  const headerHeight = stickyHeader ? stickyHeader.offsetHeight : 0;
  const elRect = targetEl.getBoundingClientRect();
  const containerRect = scrollContainer.getBoundingClientRect();
  const elTop = elRect.top - containerRect.top + scrollContainer.scrollTop;
  const anchorPoint = elRect.height > containerRect.height * 0.6 ? elTop : elTop + elRect.height / 2;
  const desiredOffset = Math.max(headerHeight, containerRect.height * ratio);
  const maxScroll = Math.max(0, scrollContainer.scrollHeight - scrollContainer.clientHeight);
  scrollContainer.scrollTop = Math.min(maxScroll, Math.max(0, anchorPoint - desiredOffset));
}

/**
 * True when the reader viewport is locked onto the active reading highlight
 * (the exact inverse of the "Back to Reading" button condition).
 * @returns {boolean}
 */
export function isFocusedOnProgress() {
  return state.viewPageIndex === state.readingPageIndex && Boolean(state.autoScrollEnabled);
}

/**
 * True while any book open or Tier 2 repaint restore is in flight.
 * @returns {boolean}
 */
export function isCameraRestorePending() {
  return cameraRestoreDepth > 0;
}

/**
 * Ref-counted restore guard so concurrent open/Tier-2 restore steps never
 * clear each other's suppression early.
 * @returns {() => void}
 */
export function beginCameraRestore() {
  cameraRestoreDepth++;
  let released = false;
  return () => {
    if (released) return;
    released = true;
    cameraRestoreDepth = Math.max(0, cameraRestoreDepth - 1);
  };
}

/**
 * Suppress camera logging while a book is opening/restoring so initial `scrollTop = 0`
 * never overwrites a saved camera location before it finishes restoring.
 * @param {boolean} pending
 */
export function setCameraRestorePending(pending) {
  cameraRestoreDepth = pending ? Math.max(1, cameraRestoreDepth) : 0;
}

/**
 * Cancel any pending debounced camera log write.
 */
export function cancelScheduledCameraLog() {
  if (cameraIdleTimer) {
    clearTimeout(cameraIdleTimer);
    cameraIdleTimer = null;
  }
  cameraPendingDocId = null;
}

/**
 * @param {string} docId
 * @param {Record<string, any> | null | undefined} cam
 * @returns {string}
 */
function cameraPayloadKey(docId, cam) {
  if (!cam || cam.focused !== false) return `${docId}|1`;
  const pageIdx = Number(cam.pageIndex) || 0;
  const blockId = cam.blockId == null ? "" : String(cam.blockId);
  const start = Number(cam.start) || 0;
  const unitIdx = Number(cam.unitIndex) || 0;
  const ratioKey = Math.round((Number(cam.scrollRatio) || 0) * 1000);
  return `${docId}|0|${pageIdx}|${blockId}|${start}|${unitIdx}|${ratioKey}`;
}

/**
 * Seed camera dirty-check baselines from a freshly opened book.
 * @param {Record<string, any> | null | undefined} doc
 */
export function initCameraLogForDoc(doc) {
  cancelScheduledCameraLog();
  cameraWriteSeq++;
  if (!doc || !doc.id) {
    lastSavedCameraKey = null;
    lastSavedCameraFocused = null;
    return;
  }
  const docId = String(doc.id);
  const cam = doc.camera || null;
  const focused = cam ? cam.focused !== false : true;
  lastSavedCameraFocused = focused;
  lastSavedCameraKey = cameraPayloadKey(docId, cam);
}

/**
 * Keep the camera dirty-check baseline aligned when Tier 2 empty-page compaction
 * remaps `camera.pageIndex` on both backend SQLite and frontend state.
 * @param {string} docId
 * @param {number} oldPageIdx
 * @param {number} newPageIdx
 */
export function remapSavedCameraPage(docId, oldPageIdx, newPageIdx) {
  const cleanId = String(docId || "");
  if (!cleanId || oldPageIdx === newPageIdx) return;
  const oldPrefix = `${cleanId}|0|${oldPageIdx}|`;
  if (lastSavedCameraKey && lastSavedCameraKey.startsWith(oldPrefix)) {
    lastSavedCameraKey = `${cleanId}|0|${newPageIdx}|${lastSavedCameraKey.slice(oldPrefix.length)}`;
  }
}

/**
 * @returns {{ docId: string, key: string, payload: Record<string, any> } | null}
 */
function buildCameraPayload() {
  const doc = /** @type {any} */ (state.currentDoc);
  if (!doc || !doc.id) return null;
  if (state.placeDoc !== doc) return null;
  if (isCameraRestorePending()) return null;
  if (syncState.managed || isSyncActive()) return null;

  const docId = String(doc.id);
  if (isFocusedOnProgress()) {
    const payload = { focused: true, lastAccessed: Date.now() };
    return { docId, key: `${docId}|1`, payload };
  }

  const anchor = cameraHooks.captureCameraAnchor ? cameraHooks.captureCameraAnchor(CAMERA_ANCHOR_RATIO) : null;
  const pageIndex = Number.isInteger(anchor?.pageIndex) ? anchor.pageIndex : (state.viewPageIndex || 0);
  const payload = {
    focused: false,
    pageIndex,
    href: anchor?.href ?? null,
    blockId: anchor?.blockId ?? null,
    start: Number.isFinite(anchor?.start) ? Math.max(0, Math.floor(anchor.start)) : 0,
    end: Number.isFinite(anchor?.end) ? Math.max(0, Math.floor(anchor.end)) : 0,
    sentenceId: anchor?.sentenceId ?? null,
    unitIndex: Number.isInteger(anchor?.unitIndex) ? anchor.unitIndex : 0,
    scrollRatio: Number.isFinite(anchor?.scrollRatio) ? Math.min(1, Math.max(0, anchor.scrollRatio)) : 0,
    lastAccessed: Date.now(),
  };
  return { docId, key: cameraPayloadKey(docId, payload), payload };
}

/**
 * @param {string} docId
 * @param {string} key
 * @param {Record<string, any>} payload
 * @returns {Promise<boolean>}
 */
async function sendCameraPayload(docId, key, payload) {
  const reqSeq = ++cameraWriteSeq;
  try {
    await fetchJSON(`/api/library/camera/${encodeURIComponent(docId)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (reqSeq === cameraWriteSeq && String(state.currentDoc?.id || "") === docId) {
      lastSavedCameraKey = key;
      lastSavedCameraFocused = Boolean(payload.focused);
      const doc = /** @type {any} */ (state.currentDoc);
      if (doc && String(doc.id) === docId) {
        doc.camera = payload.focused
          ? { ...(doc.camera || {}), focused: true }
          : { ...payload };
      }
    }
    return true;
  } catch (e) {
    console.error("[Camera] Save camera location failed:", e);
    return false;
  }
}

/**
 * Schedule (or immediately send) a focus/camera update:
 * - In focus: flips `focused = true` once (500ms debounce on scroll-back, or immediate on Back-to-Reading/click).
 * - Out of focus: resets a 2-second scroll-idle timer, then locks the 40% viewport sentence anchor.
 *
 * @param {{ immediate?: boolean }} [options]
 */
export function scheduleCameraLog({ immediate = false } = {}) {
  const doc = /** @type {any} */ (state.currentDoc);
  if (!doc || !doc.id) return;
  if (state.placeDoc !== doc || isCameraRestorePending()) return;
  if (syncState.managed || isSyncActive()) return;

  const docId = String(doc.id);
  cancelScheduledCameraLog();

  if (isFocusedOnProgress()) {
    if (lastSavedCameraFocused === true) return;
    if (immediate) {
      const built = buildCameraPayload();
      if (built && built.key !== lastSavedCameraKey) {
        void sendCameraPayload(built.docId, built.key, built.payload);
      }
      return;
    }
    cameraPendingDocId = docId;
    cameraIdleTimer = setTimeout(() => {
      const sameDoc = cameraPendingDocId === docId && String(state.currentDoc?.id || "") === docId;
      cameraIdleTimer = null;
      cameraPendingDocId = null;
      if (!sameDoc || isCameraRestorePending() || !isFocusedOnProgress()) return;
      if (lastSavedCameraFocused === true) return;
      const built = buildCameraPayload();
      if (built && built.key !== lastSavedCameraKey) {
        void sendCameraPayload(built.docId, built.key, built.payload);
      }
    }, CAMERA_FOCUS_DEBOUNCE_MS);
    return;
  }

  if (immediate) {
    const built = buildCameraPayload();
    if (built && built.key !== lastSavedCameraKey) {
      void sendCameraPayload(built.docId, built.key, built.payload);
    }
    return;
  }

  cameraPendingDocId = docId;
  cameraIdleTimer = setTimeout(() => {
    const sameDoc = cameraPendingDocId === docId && String(state.currentDoc?.id || "") === docId;
    cameraIdleTimer = null;
    cameraPendingDocId = null;
    if (!sameDoc || isCameraRestorePending() || isFocusedOnProgress()) return;
    const built = buildCameraPayload();
    if (built && built.key !== lastSavedCameraKey) {
      void sendCameraPayload(built.docId, built.key, built.payload);
    }
  }, CAMERA_IDLE_SAVE_MS);
}

/**
 * Flush current camera/focus state immediately (awaited before switching books).
 * @returns {Promise<boolean>}
 */
export async function flushCameraLog() {
  cancelScheduledCameraLog();
  const built = buildCameraPayload();
  if (!built) return false;
  if (built.payload.focused && lastSavedCameraFocused === true) return true;
  if (built.key === lastSavedCameraKey) return true;
  return sendCameraPayload(built.docId, built.key, built.payload);
}

/**
 * Unload-safe flush (`beforeunload` / `pagehide` / `visibilitychange`) for camera fallback.
 */
export function flushCameraLogBeacon() {
  cancelScheduledCameraLog();
  const built = buildCameraPayload();
  if (!built) return;
  if (built.payload.focused && lastSavedCameraFocused === true) return;
  if (built.key === lastSavedCameraKey) return;
  const reqSeq = ++cameraWriteSeq;
  const applyMemoryCommit = () => {
    if (reqSeq !== cameraWriteSeq || String(state.currentDoc?.id || "") !== built.docId) return;
    lastSavedCameraKey = built.key;
    lastSavedCameraFocused = Boolean(built.payload.focused);
    const doc = /** @type {any} */ (state.currentDoc);
    if (doc && String(doc.id) === built.docId) {
      doc.camera = built.payload.focused
        ? { ...(doc.camera || {}), focused: true }
        : { ...built.payload };
    }
  };
  const body = JSON.stringify(built.payload);
  const url = `/api/library/camera/${encodeURIComponent(built.docId)}`;
  let sent = false;
  if (typeof navigator !== "undefined" && typeof navigator.sendBeacon === "function") {
    try {
      sent = navigator.sendBeacon(url, new Blob([body], { type: "application/json" }));
    } catch (_) {
      sent = false;
    }
  }
  if (sent) {
    applyMemoryCommit();
    return;
  }
  fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
    keepalive: true,
  })
    .then((res) => {
      if (res.ok) applyMemoryCommit();
    })
    .catch(() => {});
}

/**
 * Restore the viewport to a saved camera anchor (40% viewport height in vertical mode,
 * or spread reveal in horizontal mode), falling back to `scrollRatio` when no DOM unit matches.
 *
 * @param {Record<string, any> | null | undefined} camera
 * @returns {Promise<void>}
 */
export async function restoreCameraLocation(camera) {
  if (!camera) return;
  const jumpLock = beginCameraJump();
  state.autoScrollEnabled = false;
  const viewPage = state.viewPageIndex;
  const model = cameraHooks.getChapterModel ? cameraHooks.getChapterModel(viewPage) : null;
  const unitIdx = cameraHooks.resolveAnchorToUnit ? cameraHooks.resolveAnchorToUnit(camera, model) : null;
  const targetEl =
    (unitIdx !== null && cameraHooks.getPaintedUnitElement
      ? cameraHooks.getPaintedUnitElement(viewPage, unitIdx)
      : null) ||
    (cameraHooks.findBlockElementInRoot
      ? cameraHooks.findBlockElementInRoot(document.getElementById("textContent"), camera.blockId, viewPage)
      : null);

  if (targetEl) {
    if (isHorizontalMode()) {
      await new Promise((resolve) => {
        const started = revealInSpread(targetEl, {
          suppressFocus: true,
          onDone: () => resolve(undefined),
        });
        if (!started) resolve(undefined);
      });
      state.autoScrollEnabled = false;
      syncHorizontalFocusBaseline();
    } else {
      alignElementToViewportRatio(targetEl, CAMERA_ANCHOR_RATIO);
    }
  } else if (typeof camera.scrollRatio === "number" && camera.scrollRatio >= 0) {
    const ratio = Math.min(1, Math.max(0, camera.scrollRatio));
    if (isHorizontalMode()) {
      const text = document.getElementById("textContent");
      if (text) {
        const max = Math.max(0, text.scrollWidth - text.clientWidth);
        text.scrollLeft = Math.round(max * ratio);
      }
      state.autoScrollEnabled = false;
      syncHorizontalFocusBaseline();
    } else {
      const scroller = getReaderScroller();
      if (scroller) {
        const max = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
        scroller.scrollTop = Math.round(max * ratio);
      }
    }
  }

  state.autoScrollEnabled = false;
  updateProgressDisplay();
  syncBackToReadingButton();
  jumpLock.release(300);
}

/**
 * Wait until all `<img>` elements inside (or equal to) `targetEl` have finished loading.
 * @param {Element | null} targetEl
 * @returns {Promise<void>}
 */
export function waitForElementImages(targetEl) {
  if (!targetEl) return Promise.resolve();
  /** @type {HTMLImageElement[]} */
  const images = [];
  if (targetEl.tagName === "IMG") images.push(/** @type {HTMLImageElement} */ (targetEl));
  targetEl.querySelectorAll("img").forEach((img) => images.push(img));
  const pending = [...new Set(images)]
    .filter((image) => !image.complete)
    .map(
      (image) =>
        new Promise((resolve) => {
          image.addEventListener("load", () => resolve(undefined), { once: true });
          image.addEventListener("error", () => resolve(undefined), { once: true });
        })
    );
  return pending.length ? Promise.all(pending).then(() => undefined) : Promise.resolve();
}

/**
 * @returns {Element | null}
 */
function activeSentenceEl() {
  return document.querySelector("#textContent .active-sentence");
}

function checkUserFocus() {
  checkQueued = false;
  if (isCameraJumping() || isHorizontalMode()) return;
  if (state.viewPageIndex !== state.readingPageIndex) return;

  const active = activeSentenceEl();
  if (!active) return;
  const inZone = isInFocusZone(active);

  // Regain needs no "lost by scroll" flag: a wheel flip off the page (sentence near
  // the page edge) drops focus with no scroll at all, and must still regain on return.
  if (state.autoScrollEnabled && !inZone) {
    state.autoScrollEnabled = false;
    syncBackToReadingButton();
    scheduleCameraLog();
  } else if (!state.autoScrollEnabled && inZone) {
    state.autoScrollEnabled = true;
    syncBackToReadingButton();
    scheduleCameraLog();
  }
}

/**
 * The user moved the view without a scroll event we count (wheel page flip):
 * check focus once the new page has its scroll position.
 */
export function checkFocusAfterUserMove() {
  if (checkQueued) return;
  checkQueued = true;
  requestAnimationFrame(checkUserFocus);
}

function markUserIntent() {
  userIntentUntil = performance.now() + USER_INTENT_MS;
}

export function initFocusTracking() {
  const scroller = getReaderScroller();
  if (!scroller || focusTrackingBound) return;
  focusTrackingBound = true;

  scroller.addEventListener("wheel", markUserIntent, { passive: true });
  scroller.addEventListener("touchmove", markUserIntent, { passive: true });
  // Scrollbar drag: mousedown lands on the scroller itself, right of its content box.
  scroller.addEventListener("mousedown", (e) => {
    if (e.target === scroller && e.offsetX >= scroller.clientWidth) markUserIntent();
  });
  window.addEventListener("keydown", (e) => {
    if (!NAV_KEYS.has(e.key)) return;
    const t = /** @type {HTMLElement | null} */ (e.target);
    if (e.altKey || e.ctrlKey || e.metaKey) return; // Alt+Home etc. are app shortcuts
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    markUserIntent();
  });

  scroller.addEventListener(
    "scroll",
    () => {
      if (!isCameraJumping() && !isHorizontalMode() && !isFocusedOnProgress()) {
        scheduleCameraLog();
      }
      if (performance.now() > userIntentUntil || checkQueued) return;
      checkQueued = true;
      requestAnimationFrame(checkUserFocus);
    },
    { passive: true }
  );
}

/**
 * Re-lock vertical camera onto the active sentence using the 20% focus zone
 * (used when switching from horizontal mode back to vertical mode).
 *
 * @param {{ onTocSync?: () => void }} [options]
 */
export function realignVerticalReadingFocus({ onTocSync } = {}) {
  if (!state.currentDoc || !state.autoScrollEnabled || state.viewPageIndex !== state.readingPageIndex) {
    syncBackToReadingButton();
    return;
  }
  if (isHorizontalMode()) return;
  const active = activeSentenceEl();
  if (active) {
    keepInFocus(active, { behavior: "auto", force: true });
    if (typeof onTocSync === "function") onTocSync();
  }
  syncBackToReadingButton();
}

const MIXED_PARENT_TAGS = new Set(["P", "DIV", "SPAN", "N", "S"]);
const EMPTY_WRAPPER_TAGS = new Set(["SPAN", "A", "PICTURE", "FIGURE"]);

/**
 * @param {Element | null} parent
 * @returns {boolean}
 */
function parentHasLeftoverText(parent) {
  if (!parent) return false;
  const clone = /** @type {Element} */ (parent.cloneNode(true));
  clone.querySelectorAll("img, svg, picture").forEach((node) => node.remove());
  return (clone.textContent || "").trim().length > 0;
}

/**
 * @param {Element} img
 * @param {Element | null} parent
 * @returns {boolean}
 */
function hasSentenceSiblings(img, parent) {
  if (!parent) return false;
  return Array.from(parent.childNodes).some((sibling) => {
    if (sibling === img || (sibling.contains && sibling.contains(img))) return false;
    if (sibling.nodeType === Node.TEXT_NODE) return (sibling.textContent || "").trim().length > 0;
    if (sibling.nodeType !== Node.ELEMENT_NODE) return false;
    const el = /** @type {Element} */ (sibling);
    const tag = el.tagName.toLowerCase();
    return (tag === "n" || tag === "s") && (el.textContent || "").trim().length > 0;
  });
}

/**
 * @param {Element} img
 * @returns {boolean}
 */
function isMixedInlineImage(img) {
  let parent = img.parentElement;
  while (parent && parent.id !== "textContent") {
    if (hasSentenceSiblings(img, parent) || (MIXED_PARENT_TAGS.has(parent.tagName) && parentHasLeftoverText(parent))) {
      return true;
    }
    if (!EMPTY_WRAPPER_TAGS.has(parent.tagName) || parentHasLeftoverText(parent)) {
      return false;
    }
    parent = parent.parentElement;
  }
  return false;
}

/**
 * @param {HTMLImageElement} img
 */
function markIconIfSmall(img) {
  if (img.naturalWidth > 0 && img.naturalWidth < 150 && img.naturalHeight < 150) {
    img.classList.add("epub-icon");
  }
}

/**
 * Single owner for page image lazy-reveal, icon marking, and coalesced layout/camera
 * realignment once images finish loading. Replaces the 4 competing image listeners
 * across `app.js`, `horizontal.js`, and `library.js`.
 *
 * @param {HTMLElement | null} textContent
 * @param {{ seq: number, onTocSync?: () => void }} options
 */
export function setupPageImageLoading(textContent, { seq, onTocSync }) {
  disconnectPageImageObserver();
  if (!textContent) return;

  const pageImages = /** @type {NodeListOf<HTMLImageElement>} */ (
    textContent.querySelectorAll("img.epub-image:not(s img.epub-image)")
  );
  const otherImages = Array.from(textContent.querySelectorAll("img")).filter(
    (img) => !img.classList.contains("epub-image") || Boolean(img.closest("s"))
  );

  let realignScheduled = false;
  const scheduleRealign = () => {
    if (realignScheduled || seq !== renderPageSeq) return;
    realignScheduled = true;
    requestAnimationFrame(() => {
      realignScheduled = false;
      if (seq !== renderPageSeq) return;
      if (isHorizontalMode()) {
        void layoutSpreads({ reset: false }).then(() => {
          if (seq !== renderPageSeq) return;
          if (!isCameraRestorePending() && !isCameraJumping()) {
            const activeEl = activeSentenceEl();
            if (activeEl && state.viewPageIndex === state.readingPageIndex && state.autoScrollEnabled) {
              revealInSpread(activeEl);
            }
            updateHorizontalSpreadFocus();
          }
          updateProgressDisplay();
          if (typeof onTocSync === "function") onTocSync();
        });
        return;
      }
      if (!isCameraRestorePending() && !isCameraJumping() && state.autoScrollEnabled && state.viewPageIndex === state.readingPageIndex) {
        const activeEl = activeSentenceEl();
        if (activeEl) keepInFocus(activeEl, { behavior: "auto" });
      }
      updateProgressDisplay();
      if (typeof onTocSync === "function") onTocSync();
    });
  };

  // Non-.epub-image pictures (icons, scene-break ornaments, raw <img>) still coalesce here.
  for (const img of otherImages) {
    if (!img.complete) {
      img.addEventListener("load", scheduleRealign, { once: true });
      img.addEventListener("error", scheduleRealign, { once: true });
    }
  }

  if (pageImages.length === 0) return;

  const pageClone = /** @type {HTMLElement} */ (textContent.cloneNode(true));
  pageClone.querySelectorAll("img, svg, picture").forEach((node) => node.remove());
  const pageHasNarrative = (pageClone.textContent || "").trim().length > 0;
  const parentMixed = Array.from(pageImages).some(isMixedInlineImage);
  const htmlEager = Array.from(pageImages).some((img) => (img.loading || "").toLowerCase() === "eager");
  const isSpreadSlot = Boolean(textContent.querySelector(".spread-slot"));
  const isMultiImage = pageImages.length > 1 && !isSpreadSlot;
  const hasInlineImages = pageHasNarrative || parentMixed || htmlEager || isMultiImage;

  if (hasInlineImages) {
    /** @type {Array<Promise<void>>} */
    const pending = [];
    pageImages.forEach((img) => {
      img.loading = "eager";
      img.decoding = "async";
      img.classList.remove("lazy-prep");
      img.classList.add("lazy-loaded");
      markIconIfSmall(img);
      if (!img.complete) {
        pending.push(
          new Promise((resolve) => {
            const done = () => {
              markIconIfSmall(img);
              resolve();
            };
            img.addEventListener("load", done, { once: true });
            img.addEventListener("error", () => resolve(), { once: true });
          })
        );
      }
    });
    if (pending.length > 0) Promise.all(pending).then(scheduleRealign);
    else scheduleRealign();
    return;
  }

  // Standalone full-page illustration(s): lazy reveal with IntersectionObserver.
  const onIllustrationSettled = () => {
    if (seq !== renderPageSeq) return;
    if (isHorizontalMode()) scheduleRealign();
  };

  const imgObserver = new IntersectionObserver(
    (entries, observer) => {
      if (seq !== renderPageSeq) {
        observer.disconnect();
        return;
      }
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        const img = /** @type {HTMLImageElement} */ (entry.target);
        const reveal = () => {
          if (seq !== renderPageSeq) return;
          markIconIfSmall(img);
          img.classList.remove("lazy-prep");
          img.classList.add("lazy-loaded");
          onIllustrationSettled();
        };
        if (img.complete) {
          reveal();
        } else {
          img.addEventListener("load", reveal, { once: true });
          img.addEventListener("error", reveal, { once: true });
        }
        observer.unobserve(img);
      });
    },
    { root: null, rootMargin: "800px 800px" }
  );
  activeImgObserver = imgObserver;

  pageImages.forEach((img) => {
    markIconIfSmall(img);
    if (isHorizontalMode()) {
      img.loading = "eager";
      img.decoding = "async";
    }
    if (img.complete) {
      img.classList.add("lazy-loaded");
      onIllustrationSettled();
    } else {
      img.classList.add("lazy-prep");
      imgObserver.observe(img);
      img.addEventListener(
        "load",
        () => {
          if (seq !== renderPageSeq) return;
          markIconIfSmall(img);
          img.classList.remove("lazy-prep");
          img.classList.add("lazy-loaded");
          onIllustrationSettled();
        },
        { once: true }
      );
    }
  });
}
