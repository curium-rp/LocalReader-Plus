// @ts-check
import { state } from "./state.js";
import { fetchJSON } from "./api.js";
import { getChapterModel } from "./chapter-model.js";
import { isHorizontalMode } from "./horizontal.js";
import { syncState } from "../falco_api/falcotype-sync-state.js";

/**
 * Unified reading-progress metrics and persistence.
 *
 * - Topbar / live viewport metrics read `target: "view"` (supporting both vertical
 *   `.content-area` scrolling and horizontal `#textContent` spread scrolling).
 * - Persisted checkpoints (`progress.json`) read `target: "reading"` from the
 *   canonical ChapterModel so `currentPage`, `lastSentenceId`, `lastSentenceIndex`,
 *   `current_page`, and `progress_percent` always stay consistent with each other.
 */

/**
 * @typedef {Object} ProgressMetrics
 * @property {"epub" | "pdf"} bookType
 * @property {number} currentPage
 * @property {number} totalPages
 * @property {number} percent
 * @property {number} hairline
 * @property {boolean} [pending]
 */

/**
 * @typedef {Object} DisplayedPageTarget
 * @property {number} pageIndex
 * @property {number} charOffsetInPage
 * @property {number} pageChars
 */

const CHARS_PER_PAGE = 1024;
const PROGRESS_LAZY_INTERVAL_MS = 60_000;
const PROGRESS_IDLE_DEBOUNCE_MS = 2_000;

const index = {
  /** @type {number[]} */
  charCounts: [],
  /** @type {number[]} */
  cumulative: [0],
  totalChars: 0,
};

let ramIndexReady = true;
/** @type {ReturnType<typeof setTimeout> | null} */
let lazyHeartbeatTimer = null;
/** @type {ReturnType<typeof setTimeout> | null} */
let idleDebounceTimer = null;
/** @type {string | null} */
let pendingSaveDocId = null;
/** @type {string | null} */
let lastSavedKey = null;
/** @type {string | null} */
let lastSavedPageKey = null;
let progressWriteSeq = 0;

/**
 * @param {boolean} ready
 */
export function setRamIndexReady(ready) {
  ramIndexReady = Boolean(ready);
}

/**
 * @returns {boolean}
 */
export function isRamIndexReady() {
  return ramIndexReady;
}

/**
 * @returns {boolean}
 */
function peekProgressPending() {
  return isPeekEpub() && !ramIndexReady;
}

/**
 * @param {unknown} html
 * @returns {string}
 */
function stripTags(html) {
  return String(html || "")
    .replace(/<script[\s\S]*?<\/script>/gi, " ")
    .replace(/<style[\s\S]*?<\/style>/gi, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

/**
 * @param {Record<string, any> | null} [doc]
 * @returns {boolean}
 */
function isPeekEpub(doc = /** @type {any} */ (state.currentDoc)) {
  const meta = /** @type {any} */ (state.metadata);
  // Library-folder peek pipeline is EPUB-only. PDF never has these fields.
  return Boolean(
    (doc && (doc.source_path || doc.path || doc.is_peek)) ||
    (meta && (meta.source_path || meta.path || meta.is_peek))
  );
}

/**
 * @returns {"epub" | "pdf"}
 */
export function getBookType() {
  if (isPeekEpub()) return "epub";
  const doc = /** @type {any} */ (state.currentDoc);
  const meta = /** @type {any} */ (state.metadata);
  const stored = String(doc?.bookType || meta?.bookType || "").toLowerCase();
  if (stored === "epub") return "epub";
  const pages = state.currentPages || [];
  if (pages.some((page) => page && String(page).includes("pdf-page"))) return "pdf";
  const name = String(doc?.fileName || doc?.path || doc?.source_path || "").toLowerCase();
  if (name.endsWith(".pdf") || stored === "pdf") return "pdf";
  if (name.endsWith(".epub")) return "epub";
  // Library books are EPUB. Do not fall back to HTML-file (spine) paging.
  return "epub";
}

/**
 * Index total character counts across all loaded chapter pages.
 * @param {string[]} pages
 */
export function indexDocument(pages) {
  const list = Array.isArray(pages) ? pages : [];
  index.charCounts = list.map((page) => stripTags(page).length);
  index.cumulative = [0];
  let running = 0;
  for (const count of index.charCounts) {
    running += count;
    index.cumulative.push(running);
  }
  index.totalChars = running;
  const doc = /** @type {any} */ (state.currentDoc);
  if (doc) {
    const kind = getBookType();
    doc.bookType = kind;
    if (kind === "epub" && isPeekEpub()) doc.is_peek = true;
  }
  updateProgressDisplay();
}

/**
 * Scroll ratio [0, 1] inside the active reader viewport (vertical or horizontal).
 * @returns {number}
 */
function viewportScrollRatio() {
  if (isHorizontalMode()) {
    const scroller = document.getElementById("textContent");
    if (!scroller) return 0;
    const max = scroller.scrollWidth - scroller.clientWidth;
    if (max <= 0) return 0;
    return Math.min(1, Math.max(0, scroller.scrollLeft / max));
  }
  const scroller = document.querySelector(".content-area");
  if (!scroller) return 0;
  const max = scroller.scrollHeight - scroller.clientHeight;
  if (max <= 0) return 0;
  return Math.min(1, Math.max(0, scroller.scrollTop / max));
}

/**
 * O(1) character offset for `(pageIndex, unitIndex)` from the cached ChapterModel.
 * @param {number} pageIndex
 * @param {number} unitIndex
 * @returns {number}
 */
function unitCharOffset(pageIndex, unitIndex) {
  const pageChars = index.charCounts[pageIndex] || 0;
  if (pageChars <= 0) return 0;
  const model = getChapterModel(pageIndex);
  if (!model || !model.units.length || model.totalChars <= 0) return 0;
  const clamped = Math.max(0, Math.min(unitIndex || 0, model.units.length - 1));
  const unit = model.units[clamped];
  return (unit.charStart / model.totalChars) * pageChars;
}

/**
 * Intra-page character offset for either the reading bookmark or live viewport.
 * @param {number} pageIndex
 * @param {"view" | "reading"} target
 * @returns {number}
 */
function intraPageChars(pageIndex, target) {
  const pageChars = index.charCounts[pageIndex] || 0;
  if (pageChars <= 0) return 0;

  if (target === "reading") {
    return unitCharOffset(pageIndex, state.currentSentenceIndex || 0);
  }

  // When the viewport is locked onto the reading position, track the active unit in O(1).
  if (pageIndex === state.readingPageIndex && state.autoScrollEnabled) {
    const offset = unitCharOffset(pageIndex, state.currentSentenceIndex || 0);
    if (offset > 0 || viewportScrollRatio() === 0) return offset;
  }

  // Otherwise (manual vertical scroll, horizontal spread flip, or browsing another chapter),
  // follow the actual viewport scroll ratio.
  return viewportScrollRatio() * pageChars;
}

/**
 * Compute book progress metrics for either the live viewport (`"view"`)
 * or the canonical reading position (`"reading"`).
 *
 * @param {{ target?: "view" | "reading" }} [options]
 * @returns {ProgressMetrics}
 */
export function getProgressMetrics({ target = "view" } = {}) {
  const pages = state.currentPages || [];
  const rawPageIdx = target === "reading" ? (state.readingPageIndex || 0) : (state.viewPageIndex || 0);
  const pageIndex = Math.max(0, Math.min(rawPageIdx, Math.max(0, pages.length - 1)));
  const bookType = getBookType();
  const doc = /** @type {any} */ (state.currentDoc);

  // Wait for Tier 2 RAM before publishing EPUB char-page totals.
  // Spine length (HTML file count) must never be used as the page total.
  if (peekProgressPending()) {
    const savedTotal = Math.max(0, Number(doc?.total_pages) || 0);
    const savedCurrent = Math.max(0, Number(doc?.current_page) || 0);
    const savedPercent = Number(doc?.progress_percent);
    const hasSaved = savedTotal > 1;
    return {
      bookType: "epub",
      currentPage: hasSaved ? savedCurrent || 1 : 1,
      totalPages: hasSaved ? savedTotal : 1,
      percent: hasSaved && Number.isFinite(savedPercent) ? savedPercent : 0,
      hairline: hasSaved && Number.isFinite(savedPercent) ? savedPercent : 0,
      pending: true,
    };
  }

  if (bookType === "pdf" && !isPeekEpub()) {
    const total = Math.max(1, pages.length);
    const current = pages.length ? pageIndex + 1 : 1;
    const intra = target === "view" ? viewportScrollRatio() : 0;
    const ratio = (pageIndex + intra) / total;
    return {
      bookType,
      currentPage: current,
      totalPages: total,
      percent: total ? (current / total) * 100 : 0,
      hairline: Math.min(100, Math.max(0, ratio * 100)),
    };
  }

  const globalOffset = (index.cumulative[pageIndex] || 0) + intraPageChars(pageIndex, target);
  const totalChars = Math.max(1, index.totalChars);
  const clamped = Math.min(totalChars, Math.max(0, globalOffset));
  const totalPages = Math.max(1, Math.ceil(index.totalChars / CHARS_PER_PAGE) || 1);
  const currentPage = index.totalChars > 0 ? Math.min(totalPages, Math.floor(clamped / CHARS_PER_PAGE) + 1) : 1;
  const percent = index.totalChars > 0 ? (clamped / totalChars) * 100 : 0;
  return {
    bookType,
    currentPage,
    totalPages,
    percent,
    hairline: percent,
  };
}

/**
 * Refresh the topbar progress hairline, page counter, and percentage, then
 * sync in-memory doc metrics once (avoiding redundant per-frame recomputation).
 */
export function updateProgressDisplay() {
  const viewMetrics = getProgressMetrics({ target: "view" });
  const fill = document.getElementById("topbarProgressFill");
  if (fill) fill.style.width = `${viewMetrics.hairline.toFixed(2)}%`;

  const percentBtn = document.getElementById("progressPercentBtn");
  if (percentBtn) percentBtn.textContent = `${Math.round(viewMetrics.percent)}%`;

  const pageInput = /** @type {HTMLInputElement | null} */ (document.getElementById("pageInput"));
  const pageTotal = document.getElementById("pageTotal");
  if (pageTotal) pageTotal.textContent = viewMetrics.pending ? "…" : String(viewMetrics.totalPages);

  if (pageInput) {
    pageInput.disabled = Boolean(viewMetrics.pending) || viewMetrics.totalPages <= 1;
    pageInput.style.backgroundColor = "transparent";
    pageInput.style.border = "none";
    pageInput.style.outline = "none";
    pageInput.style.color = "#e4e4e7";

    if (document.activeElement !== pageInput) {
      pageInput.value = String(viewMetrics.currentPage);
      pageInput.min = "1";
      pageInput.max = String(viewMetrics.totalPages);
      pageInput.style.width = `${Math.max(2, String(viewMetrics.currentPage).length + 1)}ch`;
    }
  }

  writeProgressToDoc(viewMetrics);
}

/**
 * Sync persisted-reading metrics onto `state.currentDoc` and notify listeners.
 * @param {ProgressMetrics} viewMetrics
 */
function writeProgressToDoc(viewMetrics) {
  const doc = /** @type {any} */ (state.currentDoc);
  if (!doc || peekProgressPending()) return;
  const sameAsReading = state.viewPageIndex === state.readingPageIndex && state.autoScrollEnabled;
  const readingMetrics = sameAsReading ? viewMetrics : getProgressMetrics({ target: "reading" });
  doc.current_page = readingMetrics.currentPage;
  doc.total_pages = readingMetrics.totalPages;
  doc.progress_percent = Math.round(readingMetrics.percent);
  document.dispatchEvent(
    new CustomEvent("lr-progress-updated", {
      detail: { viewMetrics, readingMetrics },
    })
  );
}

/**
 * Resolve a displayed page number (1-indexed) to a chapter index and intra-chapter char offset.
 * @param {number} displayedPage
 * @returns {DisplayedPageTarget | null}
 */
export function getDisplayedPageTarget(displayedPage) {
  const pages = state.currentPages || [];
  if (!pages.length) return null;
  const metrics = getProgressMetrics({ target: "view" });
  if (metrics.pending) return null;
  const pageNum = Math.max(1, Math.min(metrics.totalPages, displayedPage));

  if (getBookType() === "pdf" && !isPeekEpub()) {
    return { pageIndex: pageNum - 1, charOffsetInPage: 0, pageChars: 0 };
  }

  const targetChar = (pageNum - 1) * CHARS_PER_PAGE;
  let block = pages.length - 1;
  for (let i = 0; i < pages.length; i++) {
    const end = index.cumulative[i + 1] || 0;
    if (targetChar < end || i === pages.length - 1) {
      block = i;
      break;
    }
  }
  const blockStart = index.cumulative[block] || 0;
  const pageChars = index.charCounts[block] || 0;
  return {
    pageIndex: block,
    charOffsetInPage: Math.max(0, targetChar - blockStart),
    pageChars,
  };
}

/**
 * Jump `state.viewPageIndex` to the chapter containing `displayedPage`.
 * @param {number} displayedPage
 * @returns {boolean}
 */
export function jumpToDisplayedPage(displayedPage) {
  const target = getDisplayedPageTarget(displayedPage);
  if (!target) return false;
  state.viewPageIndex = target.pageIndex;
  return true;
}

/**
 * Cancel any pending lazy heartbeat or idle debounce progress save timers.
 */
export function cancelScheduledProgressSave() {
  if (lazyHeartbeatTimer) {
    clearTimeout(lazyHeartbeatTimer);
    lazyHeartbeatTimer = null;
  }
  if (idleDebounceTimer) {
    clearTimeout(idleDebounceTimer);
    idleDebounceTimer = null;
  }
  pendingSaveDocId = null;
}

/**
 * Compute a stable dirty-check key for a progress checkpoint.
 * @param {string} docId
 * @param {Record<string, any>} payload
 * @param {Record<string, any> | null} [doc]
 * @returns {{ key: string, pageKey: string }}
 */
function progressCheckpointKeys(docId, payload, doc = null) {
  const pageIdx = Number(payload.currentPage) || 0;
  const sentIdx = Number(payload.lastSentenceIndex) || 0;
  const sentId = payload.lastSentenceId == null ? "" : String(payload.lastSentenceId);
  const disableBr = payload.disable_br !== undefined ? (payload.disable_br ? 1 : 0) : (doc?.disable_br ? 1 : 0);
  const curDisp = payload.current_page ?? doc?.current_page ?? "";
  const totDisp = payload.total_pages ?? doc?.total_pages ?? doc?.totalPages ?? "";
  const pctDisp = payload.progress_percent ?? doc?.progress_percent ?? "";
  return {
    key: `${docId}|${pageIdx}|${sentIdx}|${sentId}|${disableBr}|${curDisp}|${totDisp}|${pctDisp}`,
    pageKey: `${docId}|${pageIdx}`,
  };
}

/**
 * Seed the dirty-check baseline from a freshly opened book so opening at the
 * saved spot does not trigger redundant writes before the user moves.
 * @param {Record<string, any> | null | undefined} doc
 */
export function syncSavedProgressBaseline(doc) {
  cancelScheduledProgressSave();
  progressWriteSeq++;
  if (!doc || !doc.id) {
    lastSavedKey = null;
    lastSavedPageKey = null;
    return;
  }
  const docId = String(doc.id);
  const { key, pageKey } = progressCheckpointKeys(
    docId,
    {
      currentPage: doc.currentPage || 0,
      lastSentenceIndex: typeof doc.lastSentenceIndex === "number" ? doc.lastSentenceIndex : 0,
      lastSentenceId: doc.lastSentenceId ?? null,
      disable_br: Boolean(doc.disable_br),
      current_page: doc.current_page ?? null,
      total_pages: doc.total_pages ?? doc.totalPages ?? null,
      progress_percent: doc.progress_percent ?? null,
    },
    doc
  );
  lastSavedKey = key;
  lastSavedPageKey = pageKey;
}

/**
 * Keep the dirty-check page baseline aligned when Tier 2 empty-page compaction
 * remaps `currentPage` on both backend SQLite and frontend state.
 * @param {string} docId
 * @param {number} oldPageIdx
 * @param {number} newPageIdx
 */
export function remapSavedProgressPage(docId, oldPageIdx, newPageIdx) {
  const cleanId = String(docId || "");
  if (!cleanId || oldPageIdx === newPageIdx) return;
  if (lastSavedPageKey === `${cleanId}|${oldPageIdx}`) {
    lastSavedPageKey = `${cleanId}|${newPageIdx}`;
  }
  const oldPrefix = `${cleanId}|${oldPageIdx}|`;
  if (lastSavedKey && lastSavedKey.startsWith(oldPrefix)) {
    lastSavedKey = `${cleanId}|${newPageIdx}|${lastSavedKey.slice(oldPrefix.length)}`;
  }
}

/**
 * Build the canonical `/api/library/progress/{docId}` payload from the current
 * reading position and ChapterModel. Always keeps `currentPage`, `lastSentenceId`,
 * `lastSentenceIndex`, `current_page`, `total_pages`, and `progress_percent` consistent.
 *
 * @param {{ extra?: Record<string, any> | null, allowBeforePlaceReady?: boolean }} [options]
 * @returns {{ docId: string, payload: Record<string, any>, sentenceId: string | null, metrics: ProgressMetrics | null } | null}
 */
export function buildReadingProgressPayload({ extra = null, allowBeforePlaceReady = false } = {}) {
  const doc = /** @type {any} */ (state.currentDoc);
  if (!doc || !doc.id) return null;

  const isLivePlace = state.placeDoc === doc;
  if (!isLivePlace && !allowBeforePlaceReady) return null;
  if (syncState.managed && syncState.book !== "ready" && !allowBeforePlaceReady) return null;

  const readingPage = isLivePlace ? (state.readingPageIndex || 0) : (doc.currentPage || 0);
  const readingIndex = isLivePlace
    ? (typeof state.currentSentenceIndex === "number" ? state.currentSentenceIndex : 0)
    : (typeof doc.lastSentenceIndex === "number" ? doc.lastSentenceIndex : 0);

  /** @type {string | null} */
  let sentenceId = doc.lastSentenceId || null;
  if (isLivePlace) {
    const model = getChapterModel(readingPage);
    if (model && model.units.length > 0) {
      const unit = model.units[readingIndex];
      sentenceId = unit ? (unit.sentenceId || null) : null;
    }
  }

  /** @type {Record<string, any>} */
  const payload = {
    currentPage: readingPage,
    lastSentenceId: sentenceId,
    lastSentenceIndex: readingIndex,
    lastAccessed: Date.now(),
  };

  const metrics = isLivePlace ? getProgressMetrics({ target: "reading" }) : null;
  if (metrics && !metrics.pending) {
    payload.current_page = metrics.currentPage;
    payload.total_pages = metrics.totalPages;
    payload.progress_percent = Math.round(metrics.percent);
    doc.current_page = payload.current_page;
    doc.total_pages = payload.total_pages;
    doc.progress_percent = payload.progress_percent;
  } else {
    // Tier 1 peek pending or before place ready: preserve previously saved totals.
    if (doc.current_page != null) payload.current_page = doc.current_page;
    if (doc.total_pages != null) payload.total_pages = doc.total_pages;
    if (doc.progress_percent != null) payload.progress_percent = doc.progress_percent;
  }

  if (isLivePlace) {
    doc.currentPage = readingPage;
    doc.lastSentenceId = sentenceId;
    doc.lastSentenceIndex = readingIndex;
  }

  if (extra && typeof extra === "object") {
    Object.assign(payload, extra);
  }

  return { docId: String(doc.id), payload, sentenceId, metrics };
}

/**
 * Single unified persistence path for `/api/library/progress/{docId}`.
 *
 * Uses dirty-checking so unchanged checkpoints perform 0 I/O:
 * - `flush: true` (or chapter crossing / `extra` metadata change): writes immediately.
 * - `lazy: true` (sentence ticks while TTS plays): arms a 60s heartbeat without resetting it.
 * - default (paused / manual click or skip): 2s idle debounce.
 *
 * @param {{ flush?: boolean, lazy?: boolean, pulseStatus?: boolean, extra?: Record<string, any> | null, allowBeforePlaceReady?: boolean }} [options]
 * @returns {Promise<boolean>}
 */
export async function saveReadingProgress({
  flush = false,
  lazy = false,
  pulseStatus = false,
  extra = null,
  allowBeforePlaceReady = false,
} = {}) {
  const built = buildReadingProgressPayload({ extra, allowBeforePlaceReady });
  if (!built) return false;

  const { docId, payload, sentenceId, metrics } = built;
  const doc = /** @type {any} */ (state.currentDoc);

  if (metrics && !metrics.pending) {
    document.dispatchEvent(
      new CustomEvent("lr-progress-updated", { detail: { readingMetrics: metrics } })
    );
  }

  const { key, pageKey } = progressCheckpointKeys(docId, payload, doc);
  const isDirty = key !== lastSavedKey;
  const chapterChanged = Boolean(
    lastSavedPageKey &&
    pageKey !== lastSavedPageKey &&
    lastSavedPageKey.startsWith(`${docId}|`)
  );

  if (!isDirty && !extra) {
    if (flush) cancelScheduledProgressSave();
    return true;
  }

  const pulseBookmarkStatus = () => {
    if (!pulseStatus) return;
    const statusEl = document.getElementById("bookmarkStatus");
    if (statusEl) {
      statusEl.classList.remove("opacity-0", "animate-pulse");
      void statusEl.offsetWidth;
      statusEl.classList.add("animate-pulse");
      setTimeout(() => {
        statusEl.classList.remove("animate-pulse");
      }, 1000);
    }
  };

  /** @param {boolean} isFlush */
  const sendPayload = async (isFlush) => {
    const reqSeq = ++progressWriteSeq;
    try {
      const url = `/api/library/progress/${encodeURIComponent(docId)}${isFlush ? "?flush=true" : ""}`;
      await fetchJSON(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (reqSeq === progressWriteSeq && String(state.currentDoc?.id || "") === docId) {
        lastSavedKey = key;
        lastSavedPageKey = pageKey;
      }
      pulseBookmarkStatus();
      console.log(
        `[Checkpoint] ${isFlush ? "Flushed" : "Saved"} progress.db (${docId}). ID: ${sentenceId} | Index: ${payload.lastSentenceIndex}`
      );
      return true;
    } catch (e) {
      console.error("[Checkpoint] Save progress failed:", e);
      return false;
    }
  };

  if (flush || chapterChanged || extra) {
    cancelScheduledProgressSave();
    return sendPayload(true);
  }

  if (lazy) {
    // Playing sentence advance: arm a single 60s heartbeat without resetting it each sentence.
    if (lazyHeartbeatTimer && pendingSaveDocId === docId) {
      return true;
    }
    if (idleDebounceTimer) {
      clearTimeout(idleDebounceTimer);
      idleDebounceTimer = null;
    }
    if (lazyHeartbeatTimer) {
      clearTimeout(lazyHeartbeatTimer);
      lazyHeartbeatTimer = null;
    }
    pendingSaveDocId = docId;
    lazyHeartbeatTimer = setTimeout(() => {
      const stillSameDoc = pendingSaveDocId === docId && String(state.currentDoc?.id || "") === docId;
      lazyHeartbeatTimer = null;
      if (!stillSameDoc) return;
      pendingSaveDocId = null;
      void saveReadingProgress({ flush: true, pulseStatus });
    }, PROGRESS_LAZY_INTERVAL_MS);
    return true;
  }

  // Not playing (manual click / skip while paused): 2s idle debounce.
  if (idleDebounceTimer) {
    clearTimeout(idleDebounceTimer);
    idleDebounceTimer = null;
  }
  pendingSaveDocId = docId;
  idleDebounceTimer = setTimeout(() => {
    const stillSameDoc = pendingSaveDocId === docId && String(state.currentDoc?.id || "") === docId;
    idleDebounceTimer = null;
    if (!stillSameDoc) return;
    pendingSaveDocId = null;
    void saveReadingProgress({ flush: true, pulseStatus });
  }, PROGRESS_IDLE_DEBOUNCE_MS);
  return true;
}

/**
 * Unload-safe flush (`beforeunload` / `pagehide` / `visibilitychange`) using
 * `navigator.sendBeacon` with `fetch(..., { keepalive: true })` fallback.
 * Skips network I/O when nothing changed since the last checkpoint.
 */
export function flushReadingProgressBeacon() {
  cancelScheduledProgressSave();
  const built = buildReadingProgressPayload();
  if (!built) return;
  const doc = /** @type {any} */ (state.currentDoc);
  const { key, pageKey } = progressCheckpointKeys(built.docId, built.payload, doc);
  if (key === lastSavedKey) return;
  const reqSeq = ++progressWriteSeq;
  const body = JSON.stringify(built.payload);
  const url = `/api/library/progress/${encodeURIComponent(built.docId)}?flush=true`;
  let sent = false;
  if (typeof navigator !== "undefined" && typeof navigator.sendBeacon === "function") {
    try {
      sent = navigator.sendBeacon(url, new Blob([body], { type: "application/json" }));
    } catch (_) {
      sent = false;
    }
  }
  if (sent) {
    lastSavedKey = key;
    lastSavedPageKey = pageKey;
    return;
  }
  fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
    keepalive: true,
  })
    .then((res) => {
      if (res.ok && reqSeq === progressWriteSeq && String(state.currentDoc?.id || "") === built.docId) {
        lastSavedKey = key;
        lastSavedPageKey = pageKey;
      }
    })
    .catch(() => {});
}

let scrollRaf = 0;

function scheduleScrollUpdate() {
  if (scrollRaf) return;
  scrollRaf = requestAnimationFrame(() => {
    scrollRaf = 0;
    updateProgressDisplay();
  });
}

export function initProgress() {
  const scroller = document.querySelector(".content-area");
  scroller?.addEventListener("scroll", scheduleScrollUpdate, { passive: true });
  const textContent = document.getElementById("textContent");
  textContent?.addEventListener("scroll", scheduleScrollUpdate, { passive: true });
  window.addEventListener("jump-to-sentence", scheduleScrollUpdate);
  document.addEventListener("lr-progress-tick", updateProgressDisplay);
}
