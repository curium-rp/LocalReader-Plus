// @ts-check
import { state } from "./state.js";
import { isHorizontalMode, getSpreadIndex, getElementSpreadIndex } from "./horizontal.js";
import { alignElementToReaderTop, waitForElementImages, getRenderSeq, scheduleCameraLog } from "./camera.js";
import { saveReadingProgress } from "./progress.js";

/**
 * Table of Contents rendering, sequence-guarded TOC jumps, and
 * active TOC highlighting for both vertical and horizontal spread modes.
 */

/** @type {{ ensureViewPagesReady: ((pageIdx: number) => Promise<boolean>) | null, renderPage: (() => Promise<void>) | null }} */
const tocHooks = {
  ensureViewPagesReady: null,
  renderPage: null,
};

/**
 * Register reader callbacks so `toc.js` stays acyclic with `library.js`.
 * @param {{ ensureViewPagesReady?: (pageIdx: number) => Promise<boolean>, renderPage?: () => Promise<void> }} hooks
 */
export function bindTocReaderHooks({ ensureViewPagesReady, renderPage } = {}) {
  if (typeof ensureViewPagesReady === "function") tocHooks.ensureViewPagesReady = ensureViewPagesReady;
  if (typeof renderPage === "function") tocHooks.renderPage = renderPage;
}

/**
 * @param {unknown} str
 * @returns {string}
 */
function escapeHtml(str) {
  return String(str ?? "").replace(/[&<>'"]/g, (ch) =>
    ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      "'": "&#39;",
      '"': "&quot;",
    }[ch] || ch)
  );
}

/**
 * @param {string} value
 * @returns {string}
 */
export function escapeCssAttr(value) {
  if (typeof CSS !== "undefined" && typeof CSS.escape === "function") {
    return CSS.escape(value);
  }
  return String(value).replace(/["\\]/g, "\\$&");
}

/**
 * @param {Element | null} el
 * @returns {Element | null}
 */
export function preferTocCameraElement(el) {
  if (!el) return null;
  if (/^H[1-6]$/i.test(el.tagName)) return el;
  const parentHeading = el.closest("h1, h2, h3, h4, h5, h6");
  if (parentHeading) return parentHeading;
  if (el.matches("s, img.epub-image")) return el;
  const nestedHeading = el.querySelector("h1, h2, h3, h4, h5, h6");
  if (nestedHeading) return nestedHeading;
  if (el.matches("n")) return el;
  const nestedBlock = el.querySelector("n[data-block-id], n");
  if (nestedBlock) return nestedBlock;
  return el;
}

/**
 * @param {ParentNode | null} root
 * @param {string} attrName
 * @param {string} value
 * @returns {Element | null}
 */
export function findExactAttrInRoot(root, attrName, value) {
  if (!root || !value) return null;
  try {
    if (attrName === "id") {
      const byId = root.querySelector(`#${escapeCssAttr(value)}`);
      if (byId && byId.getAttribute("id") === value) return byId;
    }
  } catch (error) {}
  const matches = root.querySelectorAll(`[${attrName}]`);
  for (const node of matches) {
    if (node.getAttribute(attrName) === value) return node;
  }
  return null;
}

/**
 * @param {Record<string, any> | null | undefined} tocItem
 * @returns {Element | null}
 */
export function resolveTocTargetElement(tocItem) {
  const root = document.getElementById("textContent");
  if (!root) return null;

  const targetId = tocItem && tocItem.target_tts_id;
  if (!targetId) return null;

  const byId = findExactAttrInRoot(root, "id", targetId);
  if (byId) return preferTocCameraElement(byId);

  const byBlock = findExactAttrInRoot(root, "data-block-id", targetId);
  if (byBlock) return preferTocCameraElement(byBlock);

  return null;
}

export function renderTOC() {
  const tocList = document.getElementById("tocList");
  if (!tocList) return;
  tocList.innerHTML = "";
  const meta = /** @type {any} */ (state.metadata);
  if ((!state.tocMap || state.tocMap.length === 0) && meta?.toc_map) {
    state.tocMap = meta.toc_map;
  }
  if (!state.tocMap || state.tocMap.length === 0) {
    tocList.innerHTML = '<div class="p-4 text-xs text-zinc-500 italic">No Table of Contents available.</div>';
    return;
  }
  const fragment = document.createDocumentFragment();

  /** @type {Array<Record<string, any>>} */ (state.tocMap).forEach((item) => {
    const div = document.createElement("div");
    const paddingLeft = item.level === 1 ? "0.5rem" : item.level === 2 ? "1.5rem" : "2.5rem";
    div.className =
      "cursor-pointer py-2 px-2 hover:bg-zinc-800 text-sm transition-colors border-l-2 border-transparent hover:border-blue-500";
    div.style.paddingLeft = paddingLeft;
    div.innerHTML = `<div class="flex justify-between items-center opacity-80 hover:opacity-100 gap-2 min-w-0"><span class="truncate flex-1 ${
      item.level === 1 ? "font-bold text-zinc-200" : "text-zinc-400"
    }">${escapeHtml(item.title)}</span><span class="text-[10px] text-zinc-500 shrink-0 whitespace-nowrap">Pg ${
      item.page_index + 1
    }</span></div>`;

    div.onclick = async () => {
      const tocModal = document.getElementById("tocModal");
      if (tocModal) tocModal.classList.add("hidden");

      await saveReadingProgress({ flush: true });

      // Camera-only: open this entry's page, then pin its target_tts_id.
      // Playback stays on its own page. IDs are unique only within a page.
      state.viewPageIndex = Number(item.page_index);
      state.autoScrollEnabled = false;
      if (tocHooks.ensureViewPagesReady) await tocHooks.ensureViewPagesReady(state.viewPageIndex);
      if (tocHooks.renderPage) await tocHooks.renderPage();

      const seq = getRenderSeq();
      const targetEl = resolveTocTargetElement(item);
      if (!targetEl) {
        scheduleCameraLog();
        return;
      }

      requestAnimationFrame(() => {
        if (getRenderSeq() !== seq) return;
        alignElementToReaderTop(targetEl);
        scheduleCameraLog();
        waitForElementImages(targetEl).then(() => {
          if (getRenderSeq() !== seq) return;
          requestAnimationFrame(() => {
            if (getRenderSeq() !== seq) return;
            alignElementToReaderTop(targetEl);
            scheduleCameraLog();
          });
        });
        setTimeout(() => {
          if (getRenderSeq() !== seq) return;
          alignElementToReaderTop(targetEl);
          scheduleCameraLog();
        }, 450);
      });
    };
    fragment.appendChild(div);
  });
  tocList.appendChild(fragment);
  updateActiveTOC();
}

/**
 * Compare two DOM elements in document order (exact reading order in multi-column horizontal mode).
 * @param {Element} a
 * @param {Element} b
 * @returns {number}
 */
function compareDomOrder(a, b) {
  if (a === b) return 0;
  const pos = a.compareDocumentPosition(b);
  if (pos & Node.DOCUMENT_POSITION_FOLLOWING) return -1;
  if (pos & Node.DOCUMENT_POSITION_PRECEDING) return 1;
  return 0;
}

/**
 * Highlight the active Table of Contents entry for the current viewport
 * (supports both vertical scroll and horizontal multi-column spreads).
 */
export function updateActiveTOC() {
  const tocList = document.getElementById("tocList");
  const tocMap = /** @type {Array<Record<string, any>>} */ (state.tocMap || []);
  if (!tocList || tocMap.length === 0) return;

  const items = tocList.children;
  if (!items || items.length === 0 || items[0].classList.contains("italic")) return;

  let lastPrevIdx = -1;
  for (let i = 0; i < tocMap.length; i++) {
    if (tocMap[i].page_index < state.viewPageIndex) lastPrevIdx = i;
  }

  /** @type {Array<{ index: number, item: Record<string, any> }>} */
  const currentPageTOC = [];
  for (let i = 0; i < tocMap.length; i++) {
    if (tocMap[i].page_index === state.viewPageIndex) {
      currentPageTOC.push({ index: i, item: tocMap[i] });
    }
  }

  let activeIdx = lastPrevIdx;

  if (currentPageTOC.length > 0) {
    let matchedIdx = -1;
    const textContent = document.getElementById("textContent");
    const scrollContainer = document.querySelector(".content-area");

    const querySelectors = [
      "h1",
      "h2",
      "h3",
      "h4",
      "h5",
      "h6",
      ".book-heading",
    ];
    currentPageTOC.forEach((t) => {
      const mappedIds = [t.item.target_tts_id, t.item.anchor_id, t.item.id].filter(Boolean);
      mappedIds.forEach((mappedId) => {
        const escaped = escapeCssAttr(String(mappedId));
        querySelectors.push(`[id="${escaped}"]`);
        querySelectors.push(`[data-block-id="${escaped}"]`);
        querySelectors.push(`[data-orig-id="${escaped}"]`);
      });
    });

    // When showing a 2-page spread, scope headings to the slot matching viewPageIndex.
    const viewSlot = textContent?.querySelector(`.spread-slot[data-page-index="${state.viewPageIndex}"]`);
    const searchRoot = viewSlot || textContent;
    const rawHeadings = searchRoot ? Array.from(searchRoot.querySelectorAll(querySelectors.join(", "))) : [];
    const horizontal = isHorizontalMode();

    const renderedHeadings = [...new Set(rawHeadings)].sort((a, b) =>
      horizontal
        ? compareDomOrder(a, b)
        : a.getBoundingClientRect().top - b.getBoundingClientRect().top
    );

    if (renderedHeadings.length > 0 && (horizontal || scrollContainer)) {
      let activeDomIndex = -1;
      if (horizontal) {
        const currentSpread = getSpreadIndex();
        for (let i = renderedHeadings.length - 1; i >= 0; i--) {
          const elSpread = getElementSpreadIndex(renderedHeadings[i]);
          if (elSpread != null && elSpread <= currentSpread) {
            activeDomIndex = i;
            break;
          }
        }
      } else if (scrollContainer) {
        const containerTop = scrollContainer.getBoundingClientRect().top;
        const triggerPoint =
          scrollContainer.scrollTop < 10 ? scrollContainer.clientHeight : scrollContainer.clientHeight * 0.6;
        for (let i = renderedHeadings.length - 1; i >= 0; i--) {
          const rect = renderedHeadings[i].getBoundingClientRect();
          const relativeTop = rect.top - containerTop;
          if (relativeTop <= triggerPoint) {
            activeDomIndex = i;
            break;
          }
        }
      }

      if (activeDomIndex !== -1) {
        const activeEl = renderedHeadings[activeDomIndex];
        const activeId = activeEl.getAttribute("id");
        const origId = activeEl.getAttribute("data-orig-id");
        const blockId = activeEl.getAttribute("data-block-id");

        let foundMatch = false;
        for (let i = currentPageTOC.length - 1; i >= 0; i--) {
          const tocItem = currentPageTOC[i].item;
          const mappedIds = [tocItem.target_tts_id, tocItem.anchor_id, tocItem.id].filter(Boolean);
          if (mappedIds.some((mappedId) => activeId === mappedId || origId === mappedId || blockId === mappedId)) {
            matchedIdx = currentPageTOC[i].index;
            foundMatch = true;
            break;
          }
        }

        if (!foundMatch) {
          const fallbackIndex = Math.min(activeDomIndex, currentPageTOC.length - 1);
          matchedIdx = currentPageTOC[fallbackIndex].index;
        }
      } else if (lastPrevIdx === -1) {
        matchedIdx = currentPageTOC[0].index;
      }
    } else {
      matchedIdx = currentPageTOC[0].index;
    }

    if (matchedIdx !== -1) activeIdx = matchedIdx;
  }

  if (activeIdx === -1) activeIdx = 0;

  for (let i = 0; i < items.length; i++) {
    const div = items[i];
    const titleSpan = div.querySelector("span.truncate");
    const isMatch = i === activeIdx;

    div.classList.toggle("bg-blue-600/20", isMatch);
    div.classList.toggle("border-blue-500", isMatch);
    div.classList.toggle("border-transparent", !isMatch);

    if (titleSpan) {
      titleSpan.classList.toggle("text-blue-400", isMatch);
      titleSpan.classList.toggle("brightness-125", isMatch);
    }
  }
}
