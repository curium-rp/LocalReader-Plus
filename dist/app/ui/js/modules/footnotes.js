// @ts-check
import { state } from "./state.js";
import { fetchJSON } from "./api.js";
import { showToast, showFootnoteModal } from "./ui.js";
import { isHorizontalMode, revealInSpread } from "./horizontal.js";
import { getRenderSeq, scheduleCameraLog } from "./camera.js";
import { escapeCssAttr } from "./toc.js";

/**
 * Footnote alias indexing, callout popup lookup, backlink jump-back,
 * and sequence-guarded scroll/highlight animations.
 */

const FOOTNOTE_SELECTOR =
  'a[epub\\:type~="noteref"], a[role~="doc-noteref"], a[epub\\:type~="backlink"], a[role~="doc-backlink"], [epub\\:type~="footnote"], [epub\\:type~="endnote"], [role~="doc-footnote"], [role~="doc-endnote"], a.epub-noteref, a.epub-backlink, .epub-footnote';

/** @type {{ ensurePeekedPage: ((pageIdx: number) => Promise<boolean>) | null, renderPage: (() => Promise<void>) | null }} */
const footnoteHooks = {
  ensurePeekedPage: null,
  renderPage: null,
};

/**
 * Register reader callbacks so `footnotes.js` stays acyclic with `library.js`.
 * @param {{ ensurePeekedPage?: (pageIdx: number) => Promise<boolean>, renderPage?: () => Promise<void> }} hooks
 */
export function bindFootnoteReaderHooks({ ensurePeekedPage, renderPage } = {}) {
  if (typeof ensurePeekedPage === "function") footnoteHooks.ensurePeekedPage = ensurePeekedPage;
  if (typeof renderPage === "function") footnoteHooks.renderPage = renderPage;
}

/**
 * @param {Record<string, any> | null | undefined} item
 * @returns {boolean}
 */
function hasBookPath(item) {
  return Boolean(item && (item.source_path || item.path));
}

/**
 * @param {string} pageHtml
 * @param {string} anchorId
 * @returns {boolean}
 */
function pageHasAnchorId(pageHtml, anchorId) {
  if (!pageHtml || !anchorId) return false;
  const id = String(anchorId);
  return (
    pageHtml.includes(`id="${id}"`) ||
    pageHtml.includes(`id='${id}'`) ||
    pageHtml.includes(`name="${id}"`) ||
    pageHtml.includes(`name='${id}'`)
  );
}

/**
 * @param {string} pageHtml
 * @param {string} anchorId
 * @returns {boolean}
 */
function pageHasOrigAnchor(pageHtml, anchorId) {
  if (!pageHtml || !anchorId) return false;
  const id = String(anchorId);
  return pageHtml.includes(`data-orig-id="${id}"`) || pageHtml.includes(`data-orig-id='${id}'`);
}

/**
 * @param {string} anchorId
 * @param {boolean} peeked
 * @returns {string}
 */
function footnotePointerSelector(anchorId, peeked) {
  const escaped = escapeCssAttr(anchorId);
  if (peeked) {
    return `[data-orig-id="${escaped}"], [id="${escaped}"], [name="${escaped}"]`;
  }
  return `[id="${escaped}"], [name="${escaped}"]`;
}

/**
 * @param {Document | Element | null} root
 * @param {string} anchorId
 * @param {boolean} peeked
 * @returns {Element | null}
 */
function findAnchorElement(root, anchorId, peeked) {
  if (!root || !anchorId) return null;
  const escaped = escapeCssAttr(anchorId);
  const byId = "getElementById" in root && typeof root.getElementById === "function" ? root.getElementById(anchorId) : null;
  if (peeked) {
    return (
      root.querySelector(`[data-orig-id="${escaped}"]`) ||
      byId ||
      root.querySelector(`[id="${escaped}"]`) ||
      root.querySelector(`[name="${escaped}"]`)
    );
  }
  return byId || root.querySelector(`[id="${escaped}"]`) || root.querySelector(`[name="${escaped}"]`);
}

/**
 * @param {Element | null} targetEl
 * @returns {string | null}
 */
function extractFootnoteHtml(targetEl) {
  if (!targetEl) return null;
  const container =
    targetEl.closest('aside, li, p[epub\\:type~="footnote"], div[epub\\:type~="footnote"], .epub-footnote') ||
    targetEl.closest("p") ||
    targetEl.parentElement;
  return container ? container.innerHTML : targetEl.innerHTML;
}

/**
 * @param {string} cleanId
 * @param {boolean} peeked
 * @returns {{ html: string | null, pageIdx: number }}
 */
function findFootnoteInRamPages(cleanId, peeked) {
  if (!state.currentPages || !cleanId) return { html: null, pageIdx: -1 };
  const searchOrder = [state.viewPageIndex];
  for (let i = state.viewPageIndex + 1; i < state.currentPages.length; i++) searchOrder.push(i);
  for (let i = state.viewPageIndex - 1; i >= 0; i--) searchOrder.push(i);

  for (const idx of searchOrder) {
    const pageHtml = state.currentPages[idx];
    if (!pageHtml) continue;
    const hit = peeked
      ? pageHasOrigAnchor(pageHtml, cleanId) || pageHasAnchorId(pageHtml, cleanId)
      : pageHasAnchorId(pageHtml, cleanId);
    if (!hit) continue;

    const parser = new DOMParser();
    const doc = parser.parseFromString(pageHtml, "text/html");
    const targetEl = findAnchorElement(doc, cleanId, peeked);
    if (!targetEl) continue;
    return { html: extractFootnoteHtml(targetEl), pageIdx: idx };
  }
  return { html: null, pageIdx: -1 };
}

/**
 * @param {string} path
 * @returns {string}
 */
function footnoteBasename(path) {
  if (!path) return "";
  const noQuery = String(path).split("?")[0];
  const parts = noQuery.split("/");
  return parts[parts.length - 1] || "";
}

/**
 * `info.json` stores notes as ids + page indexes only (`{page, ids, refs: [[page, id]]}`).
 * Aliases are rebuilt here: `"doc#id"`, unique `"basename#id"`, unique bare `"id"`.
 * @param {Record<string, any> | null | undefined} footnotes
 * @param {string[] | null | undefined} spine
 * @returns {Map<string, any>}
 */
export function buildFootnoteIndex(footnotes, spine) {
  /** @type {Map<string, any>} */
  const index = new Map();
  const notes = footnotes?.notes || [];
  const pages = spine || [];
  /** @type {Map<string, number>} */
  const baseCount = new Map();
  for (const doc of pages) {
    const base = footnoteBasename(doc);
    baseCount.set(base, (baseCount.get(base) || 0) + 1);
  }
  /** @type {Map<string, Set<any>>} */
  const bare = new Map();
  for (const note of notes) {
    const aliases = [...(note.ids || []).map((/** @type {string} */ id) => [note.page, id]), ...(note.refs || [])];
    for (const [page, frag] of aliases) {
      const doc = pages[page] || "";
      if (doc) {
        index.set(`${doc}#${frag}`, note);
        const base = footnoteBasename(doc);
        if (baseCount.get(base) === 1) index.set(`${base}#${frag}`, note);
      }
      if (!bare.has(frag)) bare.set(frag, new Set());
      bare.get(frag)?.add(note);
    }
  }
  for (const [frag, owners] of bare) {
    if (owners.size === 1 && !index.has(frag)) index.set(frag, [...owners][0]);
  }
  return index;
}

/**
 * @param {Record<string, any> | null | undefined} footnotes
 * @param {string[] | null | undefined} spine
 */
export function setFootnotes(footnotes, spine) {
  /** @type {any} */ (state).footnoteIndex = buildFootnoteIndex(footnotes, spine);
}

/**
 * @param {number} pageIdx
 * @param {string} anchorId
 * @param {boolean} peeked
 * @returns {string | null}
 */
function footnoteHtmlFromPage(pageIdx, anchorId, peeked) {
  const pageHtml = state.currentPages?.[pageIdx];
  if (!pageHtml || !anchorId) return null;
  const doc = new DOMParser().parseFromString(pageHtml, "text/html");
  return extractFootnoteHtml(findAnchorElement(doc, anchorId, peeked));
}

/**
 * @param {string} href
 * @param {number} [sourcePageIndex]
 * @returns {{ file: string, anchor: string } | null}
 */
function footnoteLinkTarget(href, sourcePageIndex = state.viewPageIndex) {
  const spine = /** @type {any} */ (state.metadata)?.spine;
  const current = spine?.[sourcePageIndex] || "";
  try {
    const parsed = new URL(href || "#", `https://epub.invalid/${current}`);
    if (parsed.origin !== "https://epub.invalid") return null;
    return {
      file: decodeURIComponent(parsed.pathname.slice(1)),
      anchor: decodeURIComponent(parsed.hash.slice(1)),
    };
  } catch (_) {
    return null;
  }
}

/**
 * @param {string} cleanId
 * @param {string} targetId
 * @param {string} chBase
 * @param {number} [sourcePageIndex]
 * @returns {Record<string, any> | null}
 */
function lookupFootnote(cleanId, targetId, chBase, sourcePageIndex = state.viewPageIndex) {
  const footnoteIndex = /** @type {Map<string, any> | null} */ (/** @type {any} */ (state).footnoteIndex);
  if (!footnoteIndex?.size) return null;
  const target = footnoteLinkTarget(targetId, sourcePageIndex);
  const spine = /** @type {any} */ (state.metadata)?.spine;
  const current = spine?.[sourcePageIndex] || "";
  const keys = [
    target?.file && target.anchor ? `${target.file}#${target.anchor}` : "",
    current && cleanId ? `${current}#${cleanId}` : "",
    chBase && cleanId ? `${chBase}#${cleanId}` : "",
    target?.file && target.anchor ? `${footnoteBasename(target.file)}#${target.anchor}` : "",
    targetId,
    cleanId,
  ].filter(Boolean);
  for (const key of keys) {
    const note = footnoteIndex.get(key);
    if (note) return note;
  }
  return null;
}

/**
 * @param {Element} target
 */
function flashFootnoteTarget(target) {
  const classes = ["bg-blue-600/40", "rounded", "px-1", "transition-colors", "duration-500"];
  const added = classes.filter((name) => !target.classList.contains(name));
  target.classList.add(...added);
  setTimeout(() => target.classList.remove(...added), 1500);
}

/**
 * @param {Element | null} targetEl
 * @returns {Element | null}
 */
function resolveFootnoteScrollTarget(targetEl) {
  if (!targetEl) return null;
  const inSentence = targetEl.closest(".sentence");
  if (inSentence) return inSentence;
  if (!(targetEl.textContent || "").trim()) {
    let sib = targetEl.nextElementSibling;
    while (sib) {
      if (sib.matches?.(".sentence")) return sib;
      sib = sib.nextElementSibling;
    }
    sib = targetEl.previousElementSibling;
    while (sib) {
      if (sib.matches?.(".sentence")) return sib;
      sib = sib.previousElementSibling;
    }
    const parentSentence = targetEl.parentElement?.querySelector(".sentence");
    if (parentSentence) return parentSentence;
  }
  return targetEl;
}

/**
 * @param {Element | null} scrollTarget
 */
function scrollToFootnoteElement(scrollTarget) {
  if (!scrollTarget) return;
  if (isHorizontalMode()) {
    revealInSpread(scrollTarget);
  } else {
    scrollTarget.scrollIntoView({ behavior: "smooth", block: "center" });
  }
  flashFootnoteTarget(scrollTarget);
}

/**
 * @param {string} cleanId
 * @param {boolean} peeked
 */
function highlightFootnoteTarget(cleanId, peeked) {
  const targetEl = findAnchorElement(document.getElementById("textContent"), cleanId, peeked);
  if (!targetEl) return;
  scrollToFootnoteElement(resolveFootnoteScrollTarget(targetEl));
}

/**
 * Open a footnote modal and bind its jump-to-note callback with a render-sequence guard.
 * @param {string} targetId
 * @param {number} [sourcePageIndex]
 */
export async function openFootnote(targetId, sourcePageIndex = state.viewPageIndex) {
  if (!targetId) return;

  const doc = /** @type {any} */ (state.currentDoc);
  const parts = targetId.split("#");
  const targetFile = parts.length > 1 ? parts[0] : "";
  const cleanId = parts.pop() || "";
  const chBase = targetFile ? footnoteBasename(targetFile) : "";
  const peeked = hasBookPath(doc);
  /** @type {string | null} */
  let footnoteHTML = null;
  let foundPageIdx = -1;
  let jumpAnchor = cleanId;

  // The map holds ids only: read the definition from its (peeked) page.
  const note = lookupFootnote(cleanId, targetId, chBase, sourcePageIndex);
  if (note && note.page >= 0) {
    if (peeked && footnoteHooks.ensurePeekedPage) await footnoteHooks.ensurePeekedPage(note.page);
    jumpAnchor = note.ids?.[0] || cleanId;
    footnoteHTML = footnoteHtmlFromPage(note.page, jumpAnchor, peeked);
    if (footnoteHTML) foundPageIdx = note.page;
  }
  if (!footnoteHTML) {
    const ramHit = findFootnoteInRamPages(cleanId, peeked);
    footnoteHTML = ramHit.html;
    foundPageIdx = ramHit.pageIdx;
    jumpAnchor = cleanId;
  }
  if (!footnoteHTML && peeked && doc?.id) {
    try {
      const fnRes = await fetchJSON(
        `/api/books/${doc.id}/footnote?file=${encodeURIComponent(targetFile)}&anchor=${encodeURIComponent(cleanId)}`
      );
      if (fnRes && fnRes.html) {
        footnoteHTML = fnRes.html;
        if (Number.isInteger(fnRes.page_index) && fnRes.page_index >= 0) {
          foundPageIdx = fnRes.page_index;
        } else if (note) {
          foundPageIdx = note.page;
        }
      }
    } catch (err) {}
  }

  if (footnoteHTML) {
    showFootnoteModal(footnoteHTML, async () => {
      if (foundPageIdx >= 0) {
        if (peeked && footnoteHooks.ensurePeekedPage) await footnoteHooks.ensurePeekedPage(foundPageIdx);
        state.viewPageIndex = foundPageIdx;
        state.autoScrollEnabled = false;
        if (footnoteHooks.renderPage) await footnoteHooks.renderPage();
        const seq = getRenderSeq();
        setTimeout(() => {
          if (getRenderSeq() !== seq) return;
          highlightFootnoteTarget(jumpAnchor || cleanId, peeked);
          scheduleCameraLog();
        }, 100);
      }
    });
  } else {
    showToast("Footnote content not found.");
  }
}

/**
 * Decorate and wire all footnote callout and backlink elements inside `#textContent`.
 * @param {HTMLElement | null} textContent
 */
export function bindFootnoteElements(textContent) {
  if (!textContent) return;

  const footnoteElements = textContent.querySelectorAll(FOOTNOTE_SELECTOR);
  footnoteElements.forEach((node) => {
    const ref = /** @type {HTMLElement} */ (node);
    const href = ref.getAttribute("href") || "";
    const id = ref.getAttribute("id") || "";
    const epubType = (ref.getAttribute("epub:type") || "").toLowerCase();
    const types = new Set(epubType.split(/\s+/).filter(Boolean));
    const roles = new Set((ref.getAttribute("role") || "").split(/\s+/).filter(Boolean));
    const isDefinition =
      !types.has("noteref") &&
      !roles.has("doc-noteref") &&
      (types.has("footnote") ||
        types.has("endnote") ||
        types.has("backlink") ||
        roles.has("doc-footnote") ||
        roles.has("doc-endnote") ||
        roles.has("doc-backlink") ||
        ref.classList.contains("epub-footnote"));

    if (!isDefinition) {
      // --- 1. CALLOUT / IN-TEXT NOTE (POPUP TRIGGER) ---
      ref.classList.add(
        "relative",
        "group",
        "cursor-pointer",
        "text-blue-400",
        "hover:text-blue-300",
        "transition-colors",
        "font-bold"
      );
      ref.style.display = "inline";
      ref.style.margin = "0 2px";
      ref.style.padding = "0";

      if (!ref.querySelector(".footnote-tooltip")) {
        const tooltip = document.createElement("span");
        tooltip.className =
          "footnote-tooltip absolute bottom-full left-1/2 -translate-x-1/2 mb-1.5 w-max whitespace-nowrap px-2.5 py-1.5 bg-[#27272a] text-zinc-100 text-[11px] font-bold rounded-md opacity-0 group-hover:opacity-100 transition-opacity pointer-events-none z-50 shadow-xl border border-zinc-600";
        tooltip.style.textIndent = "0px";
        tooltip.style.lineHeight = "1";
        tooltip.textContent = "View Footnote";
        ref.appendChild(tooltip);
      }

      ref.onclick = async (e) => {
        e.preventDefault();
        e.stopPropagation();
        const origId = ref.getAttribute("data-orig-id") || "";
        const target = href || (origId ? `#${origId}` : "");
        const slotEl = /** @type {HTMLElement | null} */ (ref.closest("[data-page-index]"));
        const refPageIdx = Number(slotEl?.dataset.pageIndex ?? state.viewPageIndex);
        if (target) void openFootnote(target, refPageIdx);
      };
      return;
    }

    // --- 2. DEFINITION / ENDNOTE (JUMP-BACK TRIGGER) ---
    if (ref.tagName === "A") {
      ref.classList.add(
        "cursor-pointer",
        "text-zinc-900",
        "bg-blue-500",
        "hover:bg-blue-400",
        "font-bold",
        "inline-flex",
        "items-center",
        "px-1.5",
        "py-0.5",
        "rounded",
        "text-[10px]",
        "uppercase",
        "mx-1"
      );
      const label = (ref.textContent || "").trim();
      const isArrowOnly = !/\d/.test(label) && (/[↩↑⇤←]/.test(label) || /^(back|return)$/i.test(label));
      if (isArrowOnly) {
        ref.textContent = "↩ Back";
      }
    } else if (ref.tagName === "LI") {
      ref.classList.add("cursor-pointer", "hover:bg-blue-900/20", "rounded", "transition-colors");
    } else {
      ref.classList.add("cursor-pointer", "hover:bg-blue-900/20", "rounded", "transition-colors", "block", "p-1");
    }

    ref.onclick = async (e) => {
      e.preventDefault();
      e.stopPropagation();

      const origId = ref.getAttribute("data-orig-id") || "";
      const cleanHref = href.includes("#") ? href.split("#").pop() || "" : "";
      const cleanId = origId || id;
      if (!cleanHref && !cleanId) return;

      const slotEl = /** @type {HTMLElement | null} */ (ref.closest("[data-page-index]"));
      const refPageIdx = Number(slotEl?.dataset.pageIndex ?? state.viewPageIndex);
      const peeked = hasBookPath(/** @type {any} */ (state.currentDoc));
      let targetPageIdx = -1;
      let foundSelector = "";

      if (peeked) {
        const note = lookupFootnote(cleanId, href, "", refPageIdx) || lookupFootnote(cleanHref, href, "", refPageIdx);
        const destination = footnoteLinkTarget(href, refPageIdx);
        const spine = /** @type {any} */ (state.metadata)?.spine || [];
        const refs = note?.refs || [];
        const explicit = refs.find(
          (/** @type {[number, string]} */ [page, refId]) =>
            refId === destination?.anchor && spine[page] === destination?.file
        );
        const [calloutPage, calloutRef] = explicit || refs[0] || [-1, ""];
        const calloutId = calloutRef || cleanHref;
        if (calloutPage >= 0) {
          if (footnoteHooks.ensurePeekedPage) await footnoteHooks.ensurePeekedPage(calloutPage);
          targetPageIdx = calloutPage;
          foundSelector = footnotePointerSelector(calloutId, true);
          if (calloutId) {
            foundSelector += `, [href="#${escapeCssAttr(calloutId)}"]`;
          }
        }
      }

      if (targetPageIdx < 0) {
        const searchOrder = [];
        for (let i = refPageIdx - 1; i >= 0; i--) searchOrder.push(i);
        searchOrder.push(refPageIdx);
        for (let i = refPageIdx + 1; i < state.currentPages.length; i++) searchOrder.push(i);

        for (const idx of searchOrder) {
          const pageHtml = state.currentPages[idx];
          if (!pageHtml) continue;

          if (peeked) {
            if (cleanHref && (pageHasOrigAnchor(pageHtml, cleanHref) || pageHasAnchorId(pageHtml, cleanHref))) {
              targetPageIdx = idx;
              foundSelector = footnotePointerSelector(cleanHref, true);
              break;
            }
            if (cleanId && (pageHtml.includes(`href="#${cleanId}"`) || pageHtml.includes(`href='#${cleanId}'`))) {
              targetPageIdx = idx;
              foundSelector = `[href="#${escapeCssAttr(cleanId)}"]`;
              break;
            }
          } else if (cleanHref && pageHasAnchorId(pageHtml, cleanHref)) {
            targetPageIdx = idx;
            foundSelector = footnotePointerSelector(cleanHref, false);
            break;
          } else if (cleanId && (pageHtml.includes(`href="#${cleanId}"`) || pageHtml.includes(`href='#${cleanId}'`))) {
            targetPageIdx = idx;
            foundSelector = `[href="#${escapeCssAttr(cleanId)}"]`;
            break;
          } else if (cleanHref && (pageHtml.includes(`href="#${cleanHref}"`) || pageHtml.includes(`href='#${cleanHref}'`))) {
            targetPageIdx = idx;
            foundSelector = `[href="#${escapeCssAttr(cleanHref)}"]`;
            break;
          }
        }
      }

      if (targetPageIdx !== -1) {
        if (peeked && footnoteHooks.ensurePeekedPage) await footnoteHooks.ensurePeekedPage(targetPageIdx);
        state.viewPageIndex = targetPageIdx;
        state.autoScrollEnabled = false;
        if (footnoteHooks.renderPage) await footnoteHooks.renderPage();

        const seq = getRenderSeq();
        setTimeout(() => {
          if (getRenderSeq() !== seq) return;
          const targetEl = document.getElementById("textContent")?.querySelector(foundSelector) || null;
          if (targetEl) {
            scrollToFootnoteElement(resolveFootnoteScrollTarget(targetEl));
          }
          scheduleCameraLog();
        }, 100);
      } else {
        showToast("Original note position not found.");
      }
    };
  });
}
