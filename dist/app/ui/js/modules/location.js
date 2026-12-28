// @ts-check
import { state } from "./state.js";
import {
  getChapterModel,
  collectBlockTextNodes,
  isIgnoredBlockTextNode,
  getPaintedUnitElement,
} from "./chapter-model.js";
import { isHorizontalMode, getSpreadIndex, getElementSpreadIndex, revealInSpread } from "./horizontal.js";
import { alignElementToReaderTop, getReaderScroller, getRenderSeq, scheduleCameraLog } from "./camera.js";
import { escapeCssAttr } from "./toc.js";

/**
 * Stable logical anchor & DOM-Range location engine.
 *
 * Canonical persisted/synced coordinate shape:
 *   `{ href, blockId, start, end }`
 *
 * - `href` (spine path) survives empty-page compaction (`commitFullBook`).
 * - `blockId` (`s_42`) + plain-text character offsets `[start, end)` inside that
 *   block survive `<br>` toggles, sentence-splitting changes, font/theme changes,
 *   search/user highlight `<mark>` wrappers, and vertical <-> horizontal switches.
 * - `(pageIndex, unitIndex)` is derived at runtime from this anchor whenever a
 *   chapter renders. Future `highlights.js`, `bookmarks.js`, or `sync.js` plug in
 *   through this module + `lr-page-rendered` / `lr-reading-position-changed` events
 *   without editing `library.js` or `tts.js`.
 */

/**
 * @typedef {Object} CompactAnchor
 * @property {string | null} href
 * @property {string | null} blockId
 * @property {number} start
 * @property {number} end
 */

/**
 * @typedef {Object} LocationAnchor
 * @property {string | null} href
 * @property {string | null} blockId
 * @property {number} start
 * @property {number} end
 * @property {string | null} [endBlockId]
 * @property {number} [endOffset]
 * @property {number} [pageIndex]
 * @property {number} [unitIndex]
 * @property {string | null} [sentenceId]
 * @property {string | null} [origId]
 * @property {string} [quote]
 */

/** @type {{ ensureViewPagesReady: ((pageIdx: number) => Promise<boolean>) | null, ensureChapterModel: ((pageIdx: number) => Promise<any>) | null, renderPage: (() => Promise<void>) | null }} */
const locationHooks = {
  ensureViewPagesReady: null,
  ensureChapterModel: null,
  renderPage: null,
};

/**
 * Register reader lifecycle hooks so `location.js` stays acyclic with `library.js`.
 * @param {{ ensureViewPagesReady?: (pageIdx: number) => Promise<boolean>, ensureChapterModel?: (pageIdx: number) => Promise<any>, renderPage?: () => Promise<void> }} hooks
 */
export function bindLocationReaderHooks({ ensureViewPagesReady, ensureChapterModel, renderPage } = {}) {
  if (typeof ensureViewPagesReady === "function") locationHooks.ensureViewPagesReady = ensureViewPagesReady;
  if (typeof ensureChapterModel === "function") locationHooks.ensureChapterModel = ensureChapterModel;
  if (typeof renderPage === "function") locationHooks.renderPage = renderPage;
}

/**
 * Strip runtime hints down to the minimal `{ href, blockId, start, end }` anchor
 * suitable for highlights, bookmarks, or cross-device sync payloads.
 * @param {LocationAnchor | null | undefined} anchor
 * @returns {CompactAnchor | null}
 */
export function toCompactAnchor(anchor) {
  if (!anchor) return null;
  return {
    href: anchor.href ?? null,
    blockId: anchor.blockId ?? null,
    start: Number.isFinite(anchor.start) ? Math.max(0, Math.floor(anchor.start)) : 0,
    end: Number.isFinite(anchor.end) ? Math.max(0, Math.floor(anchor.end)) : 0,
  };
}

/**
 * @param {number} pageIndex
 * @returns {string | null}
 */
export function getSpineHrefForPage(pageIndex) {
  const spine = /** @type {any} */ (state.metadata)?.spine;
  if (!Array.isArray(spine) || !Number.isInteger(pageIndex) || pageIndex < 0 || pageIndex >= spine.length) {
    return null;
  }
  return typeof spine[pageIndex] === "string" ? spine[pageIndex] : null;
}

/**
 * @param {string} path
 * @returns {string}
 */
function pathBasename(path) {
  const clean = String(path || "").split(/[?#]/)[0];
  const parts = clean.split("/");
  return parts[parts.length - 1] || "";
}

/**
 * Resolve an anchor's `href` (or fallback `pageIndex`) to a current spine page index.
 * @param {Partial<LocationAnchor> | null | undefined} anchor
 * @returns {number | null}
 */
export function resolveAnchorToPageIndex(anchor) {
  if (!anchor) return null;
  const pages = state.currentPages || [];
  const spine = /** @type {any} */ (state.metadata)?.spine;

  if (anchor.href && Array.isArray(spine) && spine.length > 0) {
    const exact = spine.indexOf(anchor.href);
    if (exact !== -1) return exact;

    let decoded = anchor.href;
    try {
      decoded = decodeURIComponent(anchor.href);
    } catch (_) {}
    const byDecoded = spine.findIndex((entry) => {
      if (entry === decoded) return true;
      try {
        return decodeURIComponent(entry) === decoded;
      } catch (_) {
        return false;
      }
    });
    if (byDecoded !== -1) return byDecoded;

    const targetBase = pathBasename(decoded);
    if (targetBase) {
      const baseMatches = [];
      for (let i = 0; i < spine.length; i++) {
        if (pathBasename(spine[i]) === targetBase) baseMatches.push(i);
      }
      if (baseMatches.length === 1) return baseMatches[0];
    }
  }

  if (Number.isInteger(anchor.pageIndex)) {
    const idx = /** @type {number} */ (anchor.pageIndex);
    if (pages.length > 0) return Math.max(0, Math.min(idx, pages.length - 1));
    if (idx >= 0) return idx;
  }
  return null;
}

/**
 * Find the canonical block host element (`[id^="s_"]` / `[data-sentence-id]` / heading / scene)
 * containing `node` inside `root`.
 * @param {Node | null} node
 * @param {ParentNode | null} [root]
 * @returns {HTMLElement | null}
 */
export function findCanonicalBlock(node, root = document.getElementById("textContent")) {
  if (!node || !root) return null;
  let el = node.nodeType === Node.ELEMENT_NODE ? /** @type {Element} */ (node) : node.parentElement;
  if (!el || !root.contains(el)) return null;

  const sentenceN = el.closest("n[data-block-id]");
  if (sentenceN && root.contains(sentenceN)) {
    const blockId = sentenceN.getAttribute("data-block-id");
    const parentHost = sentenceN.parentElement?.closest('[id^="s_"], [data-sentence-id]');
    if (parentHost && root.contains(parentHost)) return /** @type {HTMLElement} */ (parentHost);
    if (blockId) {
      const found = findBlockElementInRoot(root, blockId);
      if (found) return found;
    }
  }

  const block = el.closest('[id^="s_"]:not(n), [data-sentence-id]:not(n), h1, h2, h3, h4, h5, h6, s, img.epub-image');
  if (block && root.contains(block)) return /** @type {HTMLElement} */ (block);

  const fallbackSentence = el.closest(".sentence");
  if (fallbackSentence && root.contains(fallbackSentence)) return /** @type {HTMLElement} */ (fallbackSentence);
  return null;
}

/**
 * Locate a block element by `blockId` inside `root` (optionally scoped to a specific spread slot).
 * @param {ParentNode | null} root
 * @param {string | null | undefined} blockId
 * @param {number | null} [pageIndex=null]
 * @returns {HTMLElement | null}
 */
export function findBlockElementInRoot(root, blockId, pageIndex = null) {
  if (!root || !blockId) return null;
  /** @type {ParentNode} */
  let searchRoot = root;
  if (Number.isInteger(pageIndex) && "querySelector" in root) {
    const slot = root.querySelector(`.spread-slot[data-page-index="${pageIndex}"]`);
    if (slot) searchRoot = slot;
  }

  const escaped = escapeCssAttr(blockId);
  const direct =
    searchRoot.querySelector(`[id="${escaped}"]:not(n)`) ||
    searchRoot.querySelector(`[data-sentence-id="${escaped}"]:not(n)`) ||
    searchRoot.querySelector(`[id="${escaped}"]`);
  if (direct) return /** @type {HTMLElement} */ (direct);

  // Fallback: first `<n data-block-id="...">` whose parent holds the block.
  const nested = searchRoot.querySelector(`n[data-block-id="${escaped}"]`);
  if (nested?.parentElement && searchRoot.contains(nested.parentElement)) {
    return /** @type {HTMLElement} */ (nested.parentElement);
  }
  return null;
}

/**
 * Canonical plain text of a block (matching `collectBlockTextNodes` offsets).
 * @param {Element} blockEl
 * @returns {string}
 */
export function getBlockPlainText(blockEl) {
  return collectBlockTextNodes(blockEl)
    .map((entry) => entry.node.nodeValue || "")
    .join("");
}

/**
 * Convert a DOM boundary `(container, offset)` inside `blockEl` into a block-local character offset.
 * Handles both Text containers and Element containers cleanly.
 *
 * @param {Element} blockEl
 * @param {Node} container
 * @param {number} offset
 * @returns {number}
 */
export function domPointToBlockOffset(blockEl, container, offset) {
  const entries = collectBlockTextNodes(blockEl);
  if (!entries.length) return 0;

  if (container.nodeType === Node.TEXT_NODE) {
    for (const entry of entries) {
      if (entry.node === container) {
        const maxLen = (entry.node.nodeValue || "").length;
        return entry.start + Math.max(0, Math.min(offset, maxLen));
      }
    }
  }

  // Fallback for Element containers or ignored nodes (e.g. click right beside ruby/tooltip):
  // compare document position against every text entry using a collapsed Range.
  const targetRange = document.createRange();
  try {
    targetRange.setStart(container, offset);
    targetRange.collapse(true);
  } catch (_) {
    return 0;
  }

  for (const entry of entries) {
    const nodeRange = document.createRange();
    nodeRange.selectNodeContents(entry.node);
    const cmpStart = targetRange.compareBoundaryPoints(Range.START_TO_START, nodeRange);
    if (cmpStart <= 0) return entry.start;
    const cmpEnd = targetRange.compareBoundaryPoints(Range.START_TO_END, nodeRange);
    if (cmpEnd <= 0) return entry.end;
  }

  return entries[entries.length - 1].end;
}

/**
 * Convert a block-local character offset back into a DOM `(Text, offset)` point.
 *
 * @param {Element} blockEl
 * @param {number} charOffset
 * @param {boolean} [preferNext=false]
 * @returns {{ node: Text, offset: number } | null}
 */
export function blockOffsetToDomPoint(blockEl, charOffset, preferNext = false) {
  const entries = collectBlockTextNodes(blockEl);
  if (!entries.length) return null;

  const total = entries[entries.length - 1].end;
  const clamped = Math.max(0, Math.min(charOffset, total));

  for (let i = 0; i < entries.length; i++) {
    const entry = entries[i];
    if (clamped < entry.end) {
      return { node: entry.node, offset: clamped - entry.start };
    }
    if (clamped === entry.end) {
      const next = entries[i + 1];
      if (preferNext && next && next.start === clamped) {
        return { node: next.node, offset: 0 };
      }
      return { node: entry.node, offset: (entry.node.nodeValue || "").length };
    }
  }

  const last = entries[entries.length - 1];
  return { node: last.node, offset: (last.node.nodeValue || "").length };
}

/**
 * Capture the logical anchor for a specific `(pageIndex, unitIndex)` from the ChapterModel.
 *
 * @param {number} [pageIndex=state.readingPageIndex]
 * @param {number} [unitIndex=state.currentSentenceIndex]
 * @returns {LocationAnchor | null}
 */
export function captureReadingAnchor(pageIndex = state.readingPageIndex, unitIndex = state.currentSentenceIndex) {
  const model = getChapterModel(pageIndex);
  const unit = model?.units?.[unitIndex];
  if (!unit) return null;
  return {
    href: getSpineHrefForPage(pageIndex),
    blockId: unit.blockId,
    start: unit.blockCharStart,
    end: unit.blockCharEnd,
    pageIndex,
    unitIndex,
    sentenceId: unit.sentenceId,
    origId: unit.origId,
    quote: unit.plainText.slice(0, 120),
  };
}

/**
 * Capture the logical anchor for the first unit currently visible in the reader viewport
 * (works in both vertical scroll and horizontal multi-column spread modes).
 * Useful for preserving a silent reader's scroll spot across Tier 2 hydration or layout changes.
 *
 * @returns {LocationAnchor | null}
 */
export function captureViewportAnchor() {
  const textContent = document.getElementById("textContent");
  if (!textContent) return null;

  const units = Array.from(
    textContent.querySelectorAll(`.sentence[data-page-index="${state.viewPageIndex}"][data-unit-idx]`)
  );
  if (!units.length) return captureReadingAnchor(state.viewPageIndex, 0);

  /** @type {HTMLElement | null} */
  let chosen = null;

  if (isHorizontalMode()) {
    const currentSpread = getSpreadIndex();
    for (const node of units) {
      const el = /** @type {HTMLElement} */ (node);
      const spread = getElementSpreadIndex(el);
      if (spread != null && spread >= currentSpread) {
        chosen = el;
        break;
      }
    }
  } else {
    const scroller = getReaderScroller();
    if (scroller) {
      const containerRect = scroller.getBoundingClientRect();
      const stickyHeader = /** @type {HTMLElement | null} */ (scroller.querySelector(":scope > header"));
      const topEdge = containerRect.top + (stickyHeader ? stickyHeader.offsetHeight : 0);
      for (const node of units) {
        const el = /** @type {HTMLElement} */ (node);
        const rect = el.getBoundingClientRect();
        if (rect.bottom > topEdge + 2) {
          chosen = el;
          break;
        }
      }
    }
  }

  const target = chosen || /** @type {HTMLElement} */ (units[0]);
  const pageIdx = Number(target.dataset.pageIndex ?? state.viewPageIndex);
  const unitIdx = Number(target.dataset.unitIdx ?? 0);
  return captureReadingAnchor(pageIdx, unitIdx);
}

/**
 * Compute normalized scroll ratio [0, 1] inside the active reader viewport.
 * @returns {number}
 */
function computeViewportScrollRatio() {
  if (isHorizontalMode()) {
    const scroller = document.getElementById("textContent");
    if (!scroller) return 0;
    const max = scroller.scrollWidth - scroller.clientWidth;
    if (max <= 0) return 0;
    return Math.min(1, Math.max(0, scroller.scrollLeft / max));
  }
  const scroller = getReaderScroller();
  if (!scroller) return 0;
  const max = scroller.scrollHeight - scroller.clientHeight;
  if (max <= 0) return 0;
  return Math.min(1, Math.max(0, scroller.scrollTop / max));
}

/**
 * Capture the logical anchor for the sentence nearest `anchorRatio` (default 40%)
 * of the reader viewport, plus `scrollRatio` as a fallback for empty-unit / PDF pages.
 *
 * @param {number} [anchorRatio=0.40]
 * @returns {(LocationAnchor & { scrollRatio: number }) | null}
 */
export function captureCameraAnchor(anchorRatio = 0.40) {
  const ratio = Number.isFinite(anchorRatio) ? Math.min(0.85, Math.max(0.05, anchorRatio)) : 0.40;
  const textContent = document.getElementById("textContent");
  const scrollRatio = computeViewportScrollRatio();
  const viewPage = Number.isInteger(state.viewPageIndex) ? state.viewPageIndex : 0;

  if (!textContent) {
    return {
      href: getSpineHrefForPage(viewPage),
      blockId: null,
      start: 0,
      end: 0,
      pageIndex: viewPage,
      unitIndex: 0,
      sentenceId: null,
      scrollRatio,
    };
  }

  const units = Array.from(
    textContent.querySelectorAll(`.sentence[data-page-index="${viewPage}"][data-unit-idx]`)
  );
  if (!units.length) {
    const fallback = captureReadingAnchor(viewPage, 0);
    return fallback
      ? { ...fallback, scrollRatio }
      : {
          href: getSpineHrefForPage(viewPage),
          blockId: null,
          start: 0,
          end: 0,
          pageIndex: viewPage,
          unitIndex: 0,
          sentenceId: null,
          scrollRatio,
        };
  }

  /** @type {HTMLElement | null} */
  let chosen = null;

  if (isHorizontalMode()) {
    const currentSpread = getSpreadIndex();
    /** @type {HTMLElement[]} */
    const spreadUnits = [];
    /** @type {HTMLElement | null} */
    let firstAtOrAfter = null;
    for (const node of units) {
      const el = /** @type {HTMLElement} */ (node);
      const spread = getElementSpreadIndex(el);
      if (spread === currentSpread) {
        spreadUnits.push(el);
      }
      if (!firstAtOrAfter && spread != null && spread >= currentSpread) {
        firstAtOrAfter = el;
      }
    }
    if (spreadUnits.length > 0) {
      const pickIdx = Math.min(spreadUnits.length - 1, Math.floor(spreadUnits.length * ratio));
      chosen = spreadUnits[pickIdx];
    } else {
      chosen = firstAtOrAfter;
    }
  } else {
    const scroller = getReaderScroller();
    if (scroller) {
      const containerRect = scroller.getBoundingClientRect();
      const stickyHeader = /** @type {HTMLElement | null} */ (scroller.querySelector(":scope > header"));
      const topEdge = containerRect.top + (stickyHeader ? stickyHeader.offsetHeight : 0);
      const probeY = Math.max(topEdge + 4, containerRect.top + containerRect.height * ratio);

      if (scroller.scrollTop <= 4) {
        for (const node of units) {
          const el = /** @type {HTMLElement} */ (node);
          const rect = el.getBoundingClientRect();
          if (rect.bottom > topEdge + 2) {
            chosen = el;
            break;
          }
        }
      } else {
        let bestDist = Infinity;
        for (const node of units) {
          const el = /** @type {HTMLElement} */ (node);
          const rect = el.getBoundingClientRect();
          if (rect.height === 0 && rect.width === 0) continue;
          if (rect.bottom <= topEdge || rect.top >= containerRect.bottom) continue;
          if (rect.top <= probeY && rect.bottom >= probeY) {
            chosen = el;
            break;
          }
          const dist = probeY < rect.top ? rect.top - probeY : rect.bottom < probeY ? probeY - rect.bottom : 0;
          if (dist < bestDist) {
            bestDist = dist;
            chosen = el;
          }
        }
      }
    }
  }

  const target = chosen || /** @type {HTMLElement} */ (units[0]);
  const pageIdx = Number(target.dataset.pageIndex ?? viewPage);
  const unitIdx = Number(target.dataset.unitIdx ?? 0);
  const base = captureReadingAnchor(pageIdx, unitIdx);
  if (base) return { ...base, scrollRatio };
  return {
    href: getSpineHrefForPage(pageIdx),
    blockId: null,
    start: 0,
    end: 0,
    pageIndex: pageIdx,
    unitIndex: unitIdx,
    sentenceId: null,
    scrollRatio,
  };
}

/**
 * Capture a logical anchor from a live DOM `Selection` inside `#textContent`.
 * Returns `null` when the selection is collapsed or outside `#textContent`.
 *
 * @param {Selection | null} [selection]
 * @returns {LocationAnchor | null}
 */
export function captureSelectionAnchor(selection = typeof window !== "undefined" ? window.getSelection() : null) {
  const textContent = document.getElementById("textContent");
  if (!textContent || !selection || selection.rangeCount === 0 || selection.isCollapsed) {
    return null;
  }

  const range = selection.getRangeAt(0);
  if (!textContent.contains(range.startContainer) || !textContent.contains(range.endContainer)) {
    return null;
  }

  const startBlock = findCanonicalBlock(range.startContainer, textContent);
  const endBlock = findCanonicalBlock(range.endContainer, textContent);
  if (!startBlock || !endBlock) return null;

  const startSlotEl = /** @type {HTMLElement | null} */ (startBlock.closest("[data-page-index]"));
  const pageIndex = Number(startSlotEl?.dataset.pageIndex ?? state.viewPageIndex);
  const startBlockId = startBlock.getAttribute("id") || startBlock.dataset.sentenceId || null;
  const endBlockId = endBlock.getAttribute("id") || endBlock.dataset.sentenceId || null;
  if (!startBlockId) return null;

  const start = domPointToBlockOffset(startBlock, range.startContainer, range.startOffset);
  const sameBlock = startBlock === endBlock;
  const end = sameBlock
    ? domPointToBlockOffset(startBlock, range.endContainer, range.endOffset)
    : getBlockPlainText(startBlock).length;
  const endOffset = sameBlock ? end : domPointToBlockOffset(endBlock, range.endContainer, range.endOffset);

  const startSentenceEl = /** @type {HTMLElement | null} */ (
    (range.startContainer.nodeType === Node.ELEMENT_NODE
      ? /** @type {Element} */ (range.startContainer)
      : range.startContainer.parentElement
    )?.closest(".sentence[data-unit-idx]")
  );
  const unitIndex = startSentenceEl ? Number(startSentenceEl.dataset.unitIdx) : undefined;
  const sentenceId = startSentenceEl?.getAttribute("id") || startBlockId;

  // Build clean selected quote excluding ruby annotations and footnote tooltips.
  const frag = range.cloneContents();
  frag.querySelectorAll("rt, rp, .footnote-tooltip").forEach((node) => node.remove());
  const quote = (frag.textContent || "").replace(/\s+/g, " ").trim().slice(0, 240);

  /** @type {LocationAnchor} */
  const anchor = {
    href: getSpineHrefForPage(pageIndex),
    blockId: startBlockId,
    start: Math.min(start, end),
    end: Math.max(start, end),
    pageIndex,
    sentenceId,
    origId: startBlock.getAttribute("data-orig-id") || null,
    quote,
  };
  if (Number.isInteger(unitIndex)) anchor.unitIndex = unitIndex;
  if (!sameBlock && endBlockId) {
    anchor.endBlockId = endBlockId;
    anchor.endOffset = endOffset;
  }
  return anchor;
}

/**
 * Resolve a logical anchor back to a unit index inside a `ChapterModel`.
 * Prioritizes `blockId` + `[start, end)` overlap so sentence-splitting changes
 * still land on the exact sentence containing that offset.
 *
 * @param {Partial<LocationAnchor> | null | undefined} anchor
 * @param {import("./chapter-model.js").ChapterModel | null} model
 * @returns {number | null}
 */
export function resolveAnchorToUnit(anchor, model) {
  if (!anchor || !model || !model.units.length) return null;

  if (anchor.blockId) {
    const blockUnits = model.units.filter((u) => u.blockId === anchor.blockId);
    if (blockUnits.length === 1) return blockUnits[0].index;
    if (blockUnits.length > 1) {
      if (typeof anchor.start === "number") {
        const targetStart = anchor.start;
        const targetEnd = typeof anchor.end === "number" && anchor.end > targetStart ? anchor.end : targetStart + 1;
        const containing = blockUnits.find(
          (u) => targetStart >= u.blockCharStart && targetStart < Math.max(u.blockCharEnd, u.blockCharStart + 1)
        );
        if (containing) return containing.index;
        const overlapping = blockUnits.find((u) => u.blockCharStart < targetEnd && u.blockCharEnd > targetStart);
        if (overlapping) return overlapping.index;
      }
      if (anchor.sentenceId) {
        const bySentence = blockUnits.find((u) => u.sentenceId === anchor.sentenceId);
        if (bySentence) return bySentence.index;
      }
      return blockUnits[0].index;
    }
  }

  if (anchor.sentenceId) {
    const exact = model.units.findIndex((u) => u.sentenceId === anchor.sentenceId);
    if (exact !== -1) return exact;
  }

  if (anchor.origId) {
    const byOrig = model.units.findIndex((u) => u.origId === anchor.origId);
    if (byOrig !== -1) return byOrig;
  }

  if (typeof anchor.unitIndex === "number" && anchor.unitIndex >= 0 && anchor.unitIndex < model.units.length) {
    return anchor.unitIndex;
  }

  return null;
}

/**
 * Resolve a logical anchor (`{ blockId, start, end }`) to a live DOM `Range`
 * inside `#textContent`. Falls back to `anchor.quote` nearest to `anchor.start`
 * if the block's text shifted slightly.
 *
 * @param {Partial<LocationAnchor> | null | undefined} anchor
 * @param {ParentNode | null} [root]
 * @returns {Range | null}
 */
export function resolveAnchorToDomRange(anchor, root = document.getElementById("textContent")) {
  if (!anchor || !root || !anchor.blockId) return null;

  const pageIndex = resolveAnchorToPageIndex(anchor);
  const startBlock = findBlockElementInRoot(root, anchor.blockId, pageIndex);
  if (!startBlock) return null;

  const endBlock =
    anchor.endBlockId && anchor.endBlockId !== anchor.blockId
      ? findBlockElementInRoot(root, anchor.endBlockId, pageIndex)
      : startBlock;
  if (!endBlock) return null;

  let startOff = typeof anchor.start === "number" ? anchor.start : 0;
  let endOff =
    endBlock === startBlock
      ? typeof anchor.end === "number"
        ? anchor.end
        : startOff
      : typeof anchor.endOffset === "number"
        ? anchor.endOffset
        : getBlockPlainText(endBlock).length;

  // Quote-assisted recovery when exact offsets no longer match the saved excerpt (same block).
  if (endBlock === startBlock && anchor.quote && anchor.quote.length >= 4) {
    const blockText = getBlockPlainText(startBlock);
    const slice = blockText.slice(startOff, endOff).replace(/\s+/g, " ").trim();
    const expected = anchor.quote.replace(/\s+/g, " ").trim();
    if (slice !== expected) {
      let bestIdx = -1;
      let bestDist = Infinity;
      let pos = 0;
      while ((pos = blockText.indexOf(anchor.quote, pos)) !== -1) {
        const dist = Math.abs(pos - startOff);
        if (dist < bestDist) {
          bestDist = dist;
          bestIdx = pos;
        }
        pos += 1;
      }
      if (bestIdx !== -1) {
        startOff = bestIdx;
        endOff = bestIdx + anchor.quote.length;
      }
    }
  }

  const startPoint = blockOffsetToDomPoint(startBlock, startOff, true);
  const endPoint = blockOffsetToDomPoint(endBlock, endOff, false);
  if (!startPoint || !endPoint) return null;

  const range = document.createRange();
  try {
    range.setStart(startPoint.node, startPoint.offset);
    range.setEnd(endPoint.node, endPoint.offset);
    // Guard against inverted ranges when endBlock precedes startBlock.
    if (range.collapsed && endOff > startOff && endBlock === startBlock) {
      return null;
    }
    return range;
  } catch (_) {
    return null;
  }
}

/**
 * @param {Element} target
 */
function flashTarget(target) {
  const classes = ["bg-blue-600/40", "rounded", "px-1", "transition-colors", "duration-500"];
  const added = classes.filter((name) => !target.classList.contains(name));
  target.classList.add(...added);
  setTimeout(() => target.classList.remove(...added), 1500);
}

/**
 * Navigate the reader viewport (and optionally the reading pointer) to any logical anchor.
 * Works across chapters (fetching peeked pages when needed) and in both vertical & horizontal modes.
 *
 * @param {Partial<LocationAnchor> | null | undefined} anchor
 * @param {{ moveReading?: boolean, flash?: boolean }} [options]
 * @returns {Promise<{ pageIndex: number, unitIndex: number | null } | null>}
 */
export async function navigateToAnchor(anchor, { moveReading = false, flash = false } = {}) {
  const pageIndex = resolveAnchorToPageIndex(anchor);
  if (pageIndex === null) return null;

  if (locationHooks.ensureViewPagesReady) {
    await locationHooks.ensureViewPagesReady(pageIndex);
  }
  const model = locationHooks.ensureChapterModel
    ? await locationHooks.ensureChapterModel(pageIndex)
    : getChapterModel(pageIndex);
  const unitIndex = resolveAnchorToUnit(anchor, model);

  state.viewPageIndex = pageIndex;
  if (moveReading && unitIndex !== null && model) {
    state.readingPageIndex = pageIndex;
    state.currentSentenceIndex = unitIndex;
    state.readingSentences = [...model.ttsValues];
    state.autoScrollEnabled = true;
  } else {
    state.autoScrollEnabled = false;
  }

  if (locationHooks.renderPage) {
    await locationHooks.renderPage();
  }

  const seq = getRenderSeq();
  requestAnimationFrame(() => {
    if (getRenderSeq() !== seq) return;
    const targetEl =
      (unitIndex !== null ? getPaintedUnitElement(pageIndex, unitIndex) : null) ||
      findBlockElementInRoot(document.getElementById("textContent"), anchor?.blockId, pageIndex);
    if (targetEl) {
      if (isHorizontalMode()) {
        revealInSpread(targetEl);
      } else {
        alignElementToReaderTop(targetEl);
      }
      if (flash) flashTarget(targetEl);
    }
    scheduleCameraLog({ immediate: Boolean(moveReading) });
  });

  return { pageIndex, unitIndex };
}

export { isIgnoredBlockTextNode };
