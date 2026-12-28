// @ts-check
import { state } from "./state.js";

/**
 * Canonical per-chapter Unit Model and cache.
 *
 * Parses and sentence-splits each chapter once, independently of `#textContent`,
 * producing structured unit records shared by library rendering, TTS, progress
 * tracking, and FalcoType sync.
 */

/**
 * @typedef {"text" | "heading" | "image" | "scene"} ReaderUnitKind
 */

/**
 * @typedef {Object} ChapterUnit
 * @property {number} index
 * @property {number} pageIndex
 * @property {ReaderUnitKind} kind
 * @property {boolean} figure
 * @property {string} bType
 * @property {string | null} blockId
 * @property {string | null} sentenceId
 * @property {string | null} origId
 * @property {string} plainText
 * @property {number} charStart
 * @property {number} charEnd
 * @property {number} blockCharStart
 * @property {number} blockCharEnd
 * @property {string} ttsHtml
 * @property {string} baseCleanText
 * @property {string} rawText
 * @property {boolean} isBlank
 * @property {boolean} isDuplicateNestedImg
 * @property {boolean} hasMedia
 * @property {boolean} isSceneMarkup
 * @property {number} pauseMs
 * @property {Element | null} element
 */

/**
 * @typedef {Object} ChapterScope
 * @property {string} id
 * @property {number} start
 * @property {number} end
 */

/**
 * @typedef {Object} ChapterModel
 * @property {string} bookId
 * @property {number} pageIndex
 * @property {string} markup
 * @property {"html" | "legacy"} mode
 * @property {number} revision
 * @property {string} language
 * @property {number} tocVersion
 * @property {HTMLDivElement | null} root
 * @property {string} html
 * @property {Element[]} elements
 * @property {ChapterUnit[]} units
 * @property {string[]} ttsValues
 * @property {number} totalChars
 * @property {ChapterScope[] | null} chapters
 * @property {Record<string, any> | null} payload
 */

/**
 * @typedef {Object} LogicalAnchor
 * @property {string | null} href
 * @property {number} pageIndex
 * @property {number} unitIndex
 * @property {string | null} blockId
 * @property {string | null} sentenceId
 * @property {string | null} origId
 * @property {number} start
 * @property {number} end
 * @property {number} charStart
 * @property {number} charEnd
 */

/**
 * @typedef {Object} ResolvedSpeechUnit
 * @property {string} cleanText
 * @property {string} bType
 * @property {string} displayChars
 * @property {string | null} rescuedTitle
 */

// Tags that survive EPUB/PDF restore; stripped when extracting spoken/preview text.
export const validTags = /<\/?(?:n|s|p|div|h[1-6]|span|font|a|b|i|u|em|strong|ins|del|strike|sub|sup|mark|small|big|abbr|cite|dfn|q|code|pre|ruby|rt|rp|figure|figcaption|blockquote|img|image|svg|picture|hr|br|li|ul|ol|table|caption|tr|td|th|tbody|thead|tfoot|section|article|aside|nav|main|header|footer|address|dd|dt|summary)\b[^>]*>/gi;

const READER_ELEMENT_SELECTOR = 'n, s, img.epub-image, h1, h2, h3, h4, h5, h6, [id^="s_"], [data-sentence-id]';
const NARRATIVE_CHAR_RE = /[a-zA-Z0-9\u3000-\u303F\u3040-\u309F\u30A0-\u30FF\uFF00-\uFF9F\u4E00-\u9FAF\u3400-\u4DBF]/;
const PROTECTED_PERIOD = "\uE000";
const SENTENCE_ABBREVIATIONS = [
    "Mr", "Mrs", "Ms", "Dr", "Prof", "Rev", "Hon", "Jr", "Sr", "Esq",
    "Messrs", "Mmes", "Fr", "Pres", "Gen", "Col", "Maj", "Capt", "Lt",
    "Sgt", "Cpl", "Pvt", "Adm", "Cmdr", "Brig", "Sen", "Rep", "Gov",
    "Amb", "Atty", "Cllr", "St", "Rd", "Ave", "Blvd", "Ln", "Ct", "Pl",
    "Sq", "Ter", "Pkwy", "Hwy", "Apt", "Ste", "Bldg", "Co", "Inc",
    "Ltd", "Corp", "LLC", "Mfg", "vs", "viz", "etc", "eg", "ie", "al",
    "ca", "cf", "ibid", "op", "Fig", "Figs", "No", "Nos", "Vol", "Vols",
    "ch", "sec", "ed", "eds", "pp", "p", "approx", "dept", "est", "Jan",
    "Feb", "Mar", "Apr", "Jun", "Jul", "Aug", "Sep", "Sept", "Oct",
    "Nov", "Dec", "e\\.g", "i\\.e",
];

const ABBREVIATION_RE = new RegExp(`\\b(?:${SENTENCE_ABBREVIATIONS.join("|")})\\.(?=\\s|$)`, "gi");
const PROTECTED_PERIOD_RE = new RegExp(PROTECTED_PERIOD, "g");

const MAX_CACHED_CHAPTERS = 24;

/** @type {Map<string, ChapterModel>} */
const chapterCache = new Map();
let modelRevision = 0;
let tocVersion = 1;
/** @type {unknown} */
let lastObservedTocRef = null;
let lastObservedTocLen = -1;

/**
 * Explicitly bump TOC revision when `state.tocMap` is replaced or mutated.
 * @returns {number}
 */
export function bumpTocVersion() {
    tocVersion += 1;
    const anyState = /** @type {any} */ (state);
    lastObservedTocRef = anyState.tocMap ?? null;
    lastObservedTocLen = Array.isArray(anyState.tocMap) ? anyState.tocMap.length : -1;
    return tocVersion;
}

/**
 * O(1) TOC version check (also catches direct `state.tocMap = ...` assignments).
 * @returns {number}
 */
export function getTocVersion() {
    const anyState = /** @type {any} */ (state);
    const ref = anyState.tocMap ?? null;
    const len = Array.isArray(ref) ? ref.length : -1;
    if (ref !== lastObservedTocRef || len !== lastObservedTocLen) {
        tocVersion += 1;
        lastObservedTocRef = ref;
        lastObservedTocLen = len;
    }
    return tocVersion;
}

/**
 * Clear all cached chapter models, or only entries for a specific bookId.
 * @param {string | null} [bookId=null]
 */
export function clearChapterModelCache(bookId = null) {
    if (bookId == null) {
        chapterCache.clear();
        return;
    }
    const target = String(bookId);
    for (const [key, entry] of chapterCache) {
        if (entry.bookId === target) chapterCache.delete(key);
    }
}

/**
 * @param {string} text
 * @returns {string}
 */
export function protectAbbreviationPeriods(text) {
    return text.replace(ABBREVIATION_RE, (match) => match.replace(/\./g, PROTECTED_PERIOD));
}

/**
 * @param {string} text
 * @returns {string}
 */
function protectEllipsisPeriods(text) {
    return text.replace(/\.(?:\s*\.)+/g, (match) => match.replace(/\./g, PROTECTED_PERIOD));
}

/**
 * @param {string} text
 * @returns {number}
 */
function countSentenceWords(text) {
    return (text.match(/[\p{L}\p{N}]+(?:['’\-][\p{L}\p{N}]+)*/gu) || []).length;
}

/**
 * @param {string} text
 * @returns {Array<{start: number, end: number}>}
 */
export function getSentenceOffsets(text) {
    if (!text || !text.trim()) return [];

    const protectedText = protectEllipsisPeriods(protectAbbreviationPeriods(text));
    /** @type {Array<{start: number, end: number}>} */
    const rawOffsets = [];
    const sentenceStop = /(?:\.(?:["'”’»])?|。(?:["'”’」』])?)(?=\s+(?:["'“‘«]*[A-Z0-9\u00C0-\u024F\u0400-\u04FF])|\s*["'“‘「『]*[\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF])/g;
    let start = 0;
    let match;

    while ((match = sentenceStop.exec(protectedText))) {
        rawOffsets.push({ start, end: match.index + match[0].length });
        start = match.index + match[0].length;
    }
    rawOffsets.push({ start, end: text.length });

    const trimmedOffsets = rawOffsets
        .map(({ start: s, end: e }) => {
            while (s < e && /\s/.test(text[s])) s++;
            while (e > s && /\s/.test(text[e - 1])) e--;
            return { start: s, end: e };
        })
        .filter(({ start: s, end: e }) => e > s && Boolean(text.slice(s, e).trim()));

    /** @type {Array<{start: number, end: number}>} */
    const mergedOffsets = [];
    /** @type {number | null} */
    let pendingStart = null;

    trimmedOffsets.forEach((offset, index) => {
        if (pendingStart === null) pendingStart = offset.start;
        const isLast = index === trimmedOffsets.length - 1;
        const pendingText = text.slice(pendingStart, offset.end);

        // Match the original splitter: do not create tiny sentence fragments.
        if (!isLast && countSentenceWords(pendingText) < 4) return;

        mergedOffsets.push({ start: pendingStart, end: offset.end });
        pendingStart = null;
    });

    for (let i = 1; i < mergedOffsets.length; i++) {
        if (mergedOffsets[i].start < mergedOffsets[i - 1].end) {
            mergedOffsets[i] = {
                start: mergedOffsets[i - 1].end,
                end: mergedOffsets[i].end,
            };
        }
    }

    return mergedOffsets.filter(({ start: s, end: e }) => e > s);
}

/**
 * True when a node sits inside ruby annotations (`<rt>/<rp>`) or injected UI chrome
 * (`.footnote-tooltip`) that should not count toward canonical block text offsets.
 * @param {Node} node
 * @returns {boolean}
 */
export function isIgnoredBlockTextNode(node) {
    const el = node.nodeType === Node.TEXT_NODE ? node.parentElement : /** @type {Element | null} */ (node);
    return !!(el && typeof el.closest === "function" && el.closest("rt, rp, .footnote-tooltip"));
}

/**
 * Collect canonical plain-text node entries with `[start, end)` character offsets
 * inside a block element. Shared by `chapter-model.js` and `location.js` so unit
 * offsets and live DOM Range coordinates stay 100% identical.
 *
 * @param {Element} blockEl
 * @returns {Array<{node: Text, start: number, end: number}>}
 */
export function collectBlockTextNodes(blockEl) {
    /** @type {Array<{node: Text, start: number, end: number}>} */
    const entries = [];
    if (!blockEl) return entries;
    const walker = document.createTreeWalker(blockEl, NodeFilter.SHOW_TEXT);
    let offset = 0;
    /** @type {Node | null} */
    let node;

    while ((node = walker.nextNode())) {
        if (isIgnoredBlockTextNode(node)) continue;
        const textNode = /** @type {Text} */ (node);
        const length = (textNode.nodeValue || "").length;
        entries.push({ node: textNode, start: offset, end: offset + length });
        offset += length;
    }
    return entries;
}

/**
 * @param {Element} paragraph
 * @returns {Array<{node: Text, start: number, end: number}>}
 */
function getTextNodeOffsets(paragraph) {
    return collectBlockTextNodes(paragraph);
}

/**
 * @param {Range} range
 * @param {Element} paragraph
 */
function expandRangeToRuby(range, paragraph) {
    const startEl = range.startContainer.nodeType === Node.TEXT_NODE
        ? range.startContainer.parentElement
        : /** @type {Element | null} */ (range.startContainer);
    const endEl = range.endContainer.nodeType === Node.TEXT_NODE
        ? range.endContainer.parentElement
        : /** @type {Element | null} */ (range.endContainer);
    const startRuby = startEl && typeof startEl.closest === "function" ? startEl.closest("ruby") : null;
    const endRuby = endEl && typeof endEl.closest === "function" ? endEl.closest("ruby") : null;
    if (startRuby && paragraph.contains(startRuby)) {
        range.setStartBefore(startRuby);
    }
    if (endRuby && paragraph.contains(endRuby)) {
        range.setEndAfter(endRuby);
    }
}

/**
 * @param {Array<{node: Text, start: number, end: number}>} entries
 * @param {number} offset
 * @param {boolean} preferNextNode
 * @returns {{node: Text, offset: number} | null}
 */
function resolveTextPosition(entries, offset, preferNextNode) {
    for (let index = 0; index < entries.length; index++) {
        const entry = entries[index];
        if (offset < entry.end) {
            return { node: entry.node, offset: offset - entry.start };
        }
        if (offset === entry.end) {
            const next = entries[index + 1];
            if (preferNextNode && next && next.start === offset) {
                return { node: next.node, offset: 0 };
            }
            return { node: entry.node, offset: (entry.node.nodeValue || "").length };
        }
    }

    const last = entries[entries.length - 1];
    return last
        ? { node: last.node, offset: (last.node.nodeValue || "").length }
        : null;
}

/**
 * @param {Range} range
 * @param {Element} paragraph
 * @returns {DocumentFragment}
 */
function cloneRangeWithInlineContext(range, paragraph) {
    let fragment = range.cloneContents();
    /** @type {Node | null} */
    let context = range.commonAncestorContainer;
    if (context.nodeType === Node.TEXT_NODE) {
        context = context.parentElement;
    }

    while (context && context !== paragraph) {
        const el = /** @type {Element} */ (context);
        if (el.tagName && /^(N)$/i.test(el.tagName)) {
            context = el.parentElement;
            continue;
        }
        const wrapper = el.cloneNode(false);
        wrapper.appendChild(fragment);
        fragment = document.createDocumentFragment();
        fragment.appendChild(wrapper);
        context = el.parentElement;
    }
    return fragment;
}

/**
 * @param {Element} paragraph
 */
function wrapWholeParagraph(paragraph) {
    if (!(paragraph.textContent || "").trim()) return;

    const sentence = document.createElement("n");
    sentence.id = `${paragraph.id}_1`;
    sentence.dataset.blockId = paragraph.id;
    while (paragraph.firstChild) {
        sentence.appendChild(paragraph.firstChild);
    }
    paragraph.appendChild(sentence);
}

/**
 * @param {Element | null} el
 * @returns {boolean}
 */
export function isEmptyAnchorCarrier(el) {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return false;
    if ((el.textContent || "").trim()) return false;
    if (el.querySelector("img, svg, picture, video, object")) return false;
    if (el.hasAttribute("data-footnote-anchor") && el.hasAttribute("id")) return true;
    const tag = el.tagName.toLowerCase();
    if (tag === "span" && el.hasAttribute("id")) return true;
    if (tag === "a" && (el.hasAttribute("id") || el.hasAttribute("name"))) return true;
    return false;
}

/**
 * @param {Element} paragraph
 * @param {Range} range
 * @param {{ includeBr?: boolean }} [options]
 * @returns {Node[]}
 */
function collectPreservedNodesInRange(paragraph, range, { includeBr = false } = {}) {
    if (!range || range.collapsed) return [];
    /** @type {Element[]} */
    const matched = [];
    const walker = document.createTreeWalker(paragraph, NodeFilter.SHOW_ELEMENT);
    /** @type {Node | null} */
    let node;
    while ((node = walker.nextNode())) {
        const el = /** @type {Element} */ (node);
        const isBr = includeBr && el.tagName.toLowerCase() === "br";
        const isAnchor = !isBr && isEmptyAnchorCarrier(el);
        if (!isBr && !isAnchor) continue;
        if (matched.some((prev) => prev.contains(el))) continue;
        const nodeRange = document.createRange();
        nodeRange.selectNode(el);
        if (
            range.compareBoundaryPoints(Range.START_TO_START, nodeRange) <= 0 &&
            range.compareBoundaryPoints(Range.END_TO_END, nodeRange) >= 0
        ) {
            matched.push(el);
        }
    }
    return matched.map((el) => el.cloneNode(true));
}

/**
 * @param {Element} el
 * @param {boolean} [excludeImg=false]
 * @returns {boolean}
 */
function hasNestedReaderUnit(el, excludeImg = false) {
    const selector = excludeImg
        ? '[id^="s_"]:not(img), [data-sentence-id]:not(img)'
        : '[id^="s_"], [data-sentence-id]';
    return Array.from(el.querySelectorAll(selector)).some((child) => !isEmptyAnchorCarrier(child));
}

/**
 * Split paragraph blocks into `<n id="s_X_Y" data-block-id="s_X">` sentence elements.
 * @param {ParentNode} root
 */
export function injectParagraphSentences(root) {
    const blocks = Array.from(
        root.querySelectorAll('[id^="s_"]:not(h1, h2, h3, h4, h5, h6), [data-sentence-id]:not(h1, h2, h3, h4, h5, h6)')
    );

    blocks.forEach((paragraph) => {
        // An <n> is already one sentence; splitting it again would nest it.
        if (paragraph.matches("s, img, n") || isEmptyAnchorCarrier(paragraph)) return;
        const htmlPara = /** @type {HTMLElement} */ (paragraph);
        if (htmlPara.id && !htmlPara.dataset.sentenceId) {
            htmlPara.dataset.sentenceId = htmlPara.id;
        }
        if (paragraph.querySelector("n")) return;
        // A wrapper (chapter <section id="s_...">) yields to the units inside it.
        if (hasNestedReaderUnit(paragraph)) return;
        if (paragraph.querySelector("img, svg, picture, figure, s")) return;

        try {
            const textNodes = getTextNodeOffsets(paragraph);
            const text = textNodes.map((entry) => entry.node.nodeValue || "").join("");
            const sentenceOffsets = getSentenceOffsets(text);
            if (!sentenceOffsets.length || !textNodes.length) {
                wrapWholeParagraph(paragraph);
                return;
            }

            const sentenceData = sentenceOffsets.map(({ start, end }) => {
                const startPosition = resolveTextPosition(textNodes, start, true);
                const endPosition = resolveTextPosition(textNodes, end, false);
                if (!startPosition || !endPosition) return null;

                const range = document.createRange();
                range.setStart(startPosition.node, startPosition.offset);
                range.setEnd(endPosition.node, endPosition.offset);
                expandRangeToRuby(range, paragraph);
                return { range, fragment: cloneRangeWithInlineContext(range, paragraph) };
            });

            if (sentenceData.some((item) => item === null)) {
                wrapWholeParagraph(paragraph);
                return;
            }

            const validData = /** @type {Array<{range: Range, fragment: DocumentFragment}>} */ (sentenceData);

            // Capture empty anchor carriers (leading, trailing, gap) and <br> elements in gaps
            // before replaceChildren() clears the paragraph DOM.
            const leadRange = document.createRange();
            leadRange.setStart(paragraph, 0);
            leadRange.setEnd(validData[0].range.startContainer, validData[0].range.startOffset);
            const leadNodes = collectPreservedNodesInRange(paragraph, leadRange);

            const gapNodesList = validData.map((item, index) => {
                if (index === 0) return [];
                const prevRange = validData[index - 1].range;
                const gapRange = document.createRange();
                gapRange.setStart(prevRange.endContainer, prevRange.endOffset);
                gapRange.setEnd(item.range.startContainer, item.range.startOffset);
                return collectPreservedNodesInRange(paragraph, gapRange, { includeBr: true });
            });

            const lastRange = validData[validData.length - 1].range;
            const trailRange = document.createRange();
            trailRange.setStart(lastRange.endContainer, lastRange.endOffset);
            trailRange.setEnd(paragraph, paragraph.childNodes.length);
            const trailNodes = collectPreservedNodesInRange(paragraph, trailRange);

            const blockId = paragraph.id;
            paragraph.replaceChildren();
            leadNodes.forEach((node) => paragraph.appendChild(node));
            validData.forEach(({ fragment }, index) => {
                if (index > 0) {
                    const gapNodes = gapNodesList[index];
                    gapNodes.forEach((node) => paragraph.appendChild(node));
                    const gap = text.slice(sentenceOffsets[index - 1].end, sentenceOffsets[index].start);
                    if (/\s/.test(gap)) {
                        paragraph.appendChild(document.createTextNode(" "));
                    }
                }
                const sentence = document.createElement("n");
                sentence.id = `${blockId}_${index + 1}`;
                sentence.dataset.blockId = blockId;
                sentence.appendChild(fragment);
                paragraph.appendChild(sentence);
            });
            trailNodes.forEach((node) => paragraph.appendChild(node));
        } catch (error) {
            console.warn("Sentence injection fallback:", error);
            wrapWholeParagraph(paragraph);
        }
    });
}

/**
 * Collect canonical reader unit elements in document order.
 * @param {ParentNode} root
 * @returns {Element[]}
 */
export function collectReaderElements(root) {
    return Array.from(root.querySelectorAll(READER_ELEMENT_SELECTOR)).filter((element) => {
        if (isEmptyAnchorCarrier(element)) {
            return false;
        }
        const tag = element.tagName.toLowerCase();
        // If an element contains child <n> or <s> elements, it is represented by those children
        if (element.querySelector("n, s")) {
            return false;
        }
        // If a container element wraps other content blocks with reader IDs, yield to the children
        if (hasNestedReaderUnit(element, true)) {
            return false;
        }
        // Filter out nested reader elements:
        // An element inside another reader element should only be kept if it is an <n> or <s>
        // inside a block that was split into sentences.
        const nesting = 's, n, h1, h2, h3, h4, h5, h6, [id^="s_"], [data-sentence-id]';
        let parentReader = element.parentElement ? element.parentElement.closest(nesting) : null;
        // A wrapper that yielded to its units (above) is not a nesting parent.
        while (
            parentReader &&
            !parentReader.matches("s, h1, h2, h3, h4, h5, h6") &&
            hasNestedReaderUnit(parentReader, true)
        ) {
            parentReader = parentReader.parentElement ? parentReader.parentElement.closest(nesting) : null;
        }
        if (parentReader) {
            if ((tag === "n" || tag === "s") && parentReader.querySelector(tag)) {
                return !(element.parentElement && element.parentElement.closest("s, n, h1, h2, h3, h4, h5, h6"));
            }
            return false;
        }
        return true;
    });
}

/**
 * Serialize one reader unit element into the TTS string format expected by Kokoro & FalcoType.
 * @param {Element} element
 * @returns {string}
 */
export function readerElementToTtsValue(element) {
    if (element.hasAttribute("data-falco-unit") || element.querySelector("[data-falco-unit]")) {
        const clean = /** @type {Element} */ (element.cloneNode(true));
        clean.removeAttribute("data-falco-unit");
        clean.querySelectorAll("[data-falco-unit]").forEach((node) => node.removeAttribute("data-falco-unit"));
        return readerElementToTtsValue(clean);
    }
    const tag = element.tagName.toLowerCase();
    if (tag === "s" || tag === "img") {
        return element.outerHTML;
    }

    const rawText = (element.textContent || "").trim();
    const hasNarrative = NARRATIVE_CHAR_RE.test(rawText);

    // If the element is purely a wrapper around media with no narrative text
    // (e.g. <p id="s_0"><img src="..." class="epub-image"></p>),
    // preserve the media tags so TTS and UI recognize it as an image block (bType = "Img")
    if (!hasNarrative && element.querySelector("img, svg, picture")) {
        const pause = parseInt(element.getAttribute("data-pause") || "0", 10) || 0;
        return `${pause > 0 ? `[PAUSE_${pause}] ` : ""}${element.outerHTML}`;
    }

    const clone = /** @type {Element} */ (element.cloneNode(true));
    // Remove img, svg, and picture nodes from the cloned node
    // so TTS receives pure speech text without mutating the visual DOM
    clone.querySelectorAll("img, svg, picture").forEach((img) => {
        if (
            img.previousSibling &&
            img.previousSibling.nodeType === 3 &&
            img.nextSibling &&
            img.nextSibling.nodeType === 3
        ) {
            const prevVal = img.previousSibling.nodeValue || "";
            const nextVal = (img.nextSibling.nodeValue || "").trim();
            if (/\s+$/.test(prevVal) && /^[,.:;!?]/.test(nextVal)) {
                img.previousSibling.nodeValue = prevVal.replace(/\s+$/, "");
            }
        }
        img.remove();
    });

    clone.querySelectorAll('a[epub\\:type~="noteref"], a[href*="#R_"], .epub-noteref').forEach((ref) => {
        const parentText = ref.parentElement ? (ref.parentElement.textContent || "").trim() : "";
        const refText = (ref.textContent || "").trim();
        const nextText =
            ref.nextSibling && ref.nextSibling.nodeType === 3
                ? (ref.nextSibling.textContent || "").trim()
                : "";
        const isDefinition = parentText.startsWith(refText) || nextText.startsWith(":");

        if (isDefinition) {
            const cleanNum = refText.replace(/[\[\]\(\)]/g, "");
            ref.textContent = `Footnote ${cleanNum}, `;
            if (ref.nextSibling && ref.nextSibling.nodeType === 3) {
                ref.nextSibling.textContent = (ref.nextSibling.textContent || "").replace(/^[\s:,\-]+/, " ");
            }
        } else {
            ref.remove();
        }
    });

    const pause = parseInt(element.getAttribute("data-pause") || "0", 10) || 0;
    return `${pause > 0 ? `[PAUSE_${pause}] ` : ""}${clone.outerHTML}`;
}

/**
 * @param {Element} element
 * @returns {ReaderUnitKind}
 */
export function readerUnitKind(element) {
    if (element.tagName.toLowerCase() === "s") return "scene";
    const clone = /** @type {Element} */ (element.cloneNode(true));
    clone.querySelectorAll("rt, rp").forEach((node) => node.remove());
    // A picture-only heading (<h1><img></h1>) is an image unit: Img delay, no
    // speech. Its TTS value is already the picture (readerElementToTtsValue).
    if (!(clone.textContent || "").trim() && (clone.matches("img") || clone.querySelector("img, svg, picture"))) {
        return "image";
    }
    if (/^H[1-6]$/.test(element.tagName)) return "heading";
    return "text";
}

/**
 * Small pictures inside running text (drop caps, symbols, icons) stay part of the text;
 * Book typing already leaves them out. Same rule as FalcoType's book-renderer.js.
 * @param {Element} picture
 * @param {Element} unit
 * @returns {boolean}
 */
function isInlinePicture(picture, unit) {
    const alt = (picture.getAttribute("alt") || "").trim();
    const size = Math.max(Number(picture.getAttribute("width")) || 0, Number(picture.getAttribute("height")) || 0);
    if (
        alt.length === 1 ||
        (size > 0 && size < 100) ||
        /drop|inline|initial|glyph|icon/i.test(picture.getAttribute("class") || "")
    ) {
        return true;
    }
    const before = document.createRange();
    before.setStart(unit, 0);
    before.setEndBefore(picture);
    return !!before.toString().trim();
}

/**
 * A text unit opened by a full-size picture: the EPUB's image + caption block.
 * @param {Element} element
 * @returns {boolean}
 */
export function isReaderFigure(element) {
    if (readerUnitKind(element) !== "text") return false;
    const picture = element.querySelector("img, svg, picture");
    return !!picture && !isInlinePicture(picture, element);
}

/**
 * Match Book's removal of invisible formatting and reader pause markers. This
 * does not discard ruby/footnote text: their existing speech gates stay intact.
 * @param {unknown} text
 * @returns {boolean}
 */
export function isReaderTextBlank(text) {
    return !String(text ?? "").replace(/\[PAUSE_\d+\]\s*/g, "").replace(/[\u200B-\u200D\uFEFF]/g, "").trim();
}

/**
 * @param {number} pageIndex
 * @param {string | null} [sentenceId=null]
 * @param {string | null} [origId=null]
 * @param {Array<Record<string, any>> | null} [tocMap=null]
 * @returns {Record<string, any> | null}
 */
export function findTocEntryForPage(pageIndex, sentenceId = null, origId = null, tocMap = null) {
    const list = Array.isArray(tocMap) ? tocMap : /** @type {any} */ (state).tocMap;
    if (!Array.isArray(list) || !Number.isInteger(pageIndex)) return null;

    const pageEntries = list.filter((item) => Number(item.page_index) === pageIndex);
    if (pageEntries.length === 0) return null;

    const candidateIds = [sentenceId, origId].filter(Boolean);
    const matched = pageEntries.find((item) =>
        candidateIds.some(
            (candidate) =>
                item.target_tts_id === candidate ||
                item.id === candidate ||
                item.anchor_id === candidate
        )
    );
    if (matched) return matched;

    // A page containing one mapped image heading is unambiguous even when
    // malformed publisher markup left the heading without a usable ID.
    return pageEntries.length === 1 ? pageEntries[0] : null;
}

/**
 * @param {Element} element
 * @returns {string}
 */
function visiblePlainText(element) {
    if (!element.querySelector("rt, rp")) {
        return (element.textContent || "").replace(/[\u200B-\u200D\uFEFF]/g, "").replace(/\s+/g, " ").trim();
    }
    const clone = /** @type {Element} */ (element.cloneNode(true));
    clone.querySelectorAll("rt, rp").forEach((node) => node.remove());
    return (clone.textContent || "").replace(/[\u200B-\u200D\uFEFF]/g, "").replace(/\s+/g, " ").trim();
}

/**
 * @param {string} ttsHtml
 * @returns {string}
 */
function cleanTtsMarkup(ttsHtml) {
    let clean = ttsHtml
        .replace(/<(?:rt|rp)\b[^>]*>[\s\S]*?<\/(?:rt|rp)>/gi, "")
        .replace(/<\/?br\s*\/?>/gi, " ")
        .replace(validTags, "")
        .replace(/[\u200B-\u200D\uFEFF]/g, "")
        .replace(/\s+/g, " ")
        .trim()
        .replace(/\s+([,.:;!?])/g, "$1");
    if (ttsHtml.endsWith("\n")) clean += "\n";
    return clean;
}

/**
 * Compute exact raw-text-node `[blockCharStart, blockCharEnd)` for `element` inside its block host.
 * @param {Element} element
 * @param {Element | null} blockHost
 * @param {Map<Element, Array<{node: Text, start: number, end: number}>>} blockTextCache
 * @returns {{ start: number, end: number }}
 */
function computeElementBlockSpan(element, blockHost, blockTextCache) {
    const host = blockHost || element;
    let entries = blockTextCache.get(host);
    if (!entries) {
        entries = collectBlockTextNodes(host);
        blockTextCache.set(host, entries);
    }
    if (!entries.length) return { start: 0, end: 0 };
    if (element === host) {
        return { start: 0, end: entries[entries.length - 1].end };
    }
    let start = -1;
    let end = 0;
    for (const entry of entries) {
        if (element.contains(entry.node)) {
            if (start === -1) start = entry.start;
            end = entry.end;
        }
    }
    if (start === -1) return { start: 0, end: 0 };
    return { start, end };
}

/**
 * @param {Element} element
 * @param {number} index
 * @param {number} pageIndex
 * @param {string} ttsHtml
 * @param {number} charStart
 * @param {Map<Element, Array<{node: Text, start: number, end: number}>>} blockTextCache
 * @returns {ChapterUnit}
 */
function buildHtmlUnit(element, index, pageIndex, ttsHtml, charStart, blockTextCache) {
    const htmlEl = /** @type {HTMLElement} */ (element);
    const tag = element.tagName.toLowerCase();
    const rawText = element.textContent || "";
    const plainText = visiblePlainText(element);
    const charEnd = charStart + plainText.length;

    const closestBlock = tag === "n"
        ? element.parentElement?.closest('[id^="s_"], [data-sentence-id]') || element.parentElement
        : element.closest('[id^="s_"]:not(n)');
    const sentenceId =
        htmlEl.dataset?.sentenceId ||
        element.getAttribute("id") ||
        closestBlock?.getAttribute("id") ||
        null;
    const blockId =
        htmlEl.dataset?.blockId ||
        closestBlock?.getAttribute("id") ||
        htmlEl.dataset?.sentenceId ||
        element.getAttribute("id") ||
        null;
    const origId =
        element.getAttribute("data-orig-id") ||
        closestBlock?.getAttribute("data-orig-id") ||
        null;

    const span = computeElementBlockSpan(element, closestBlock, blockTextCache);
    const blockCharStart = span.start;
    const blockCharEnd = span.end;

    const kind = readerUnitKind(element);
    const figure = isReaderFigure(element);

    const hasNarrative = NARRATIVE_CHAR_RE.test(rawText);
    const heading = element.closest("h1, h2, h3, h4, h5, h6");
    const hasMedia = Boolean(element.querySelector("img, svg") || /<img|<svg|\[IMAGE_/i.test(ttsHtml));
    const isSceneMarkup = Boolean(tag === "s" || element.closest("s, .scene-break") || /<s\b/i.test(ttsHtml) || /class="scene-break"/i.test(ttsHtml));

    let bType = "N";
    if (heading) bType = heading.tagName.toUpperCase();
    else if (isSceneMarkup) bType = "S";
    else if (tag === "img" || (!hasNarrative && hasMedia)) bType = "Img";

    const baseCleanText = cleanTtsMarkup(ttsHtml);
    const isDuplicateNestedImg = tag === "img" && Boolean(element.parentElement?.closest('h1, h2, h3, h4, h5, h6, [id^="s_"], n'));
    const pauseMs = parseInt(element.getAttribute("data-pause") || "0", 10) || 0;

    return {
        index,
        pageIndex,
        kind,
        figure,
        bType,
        blockId,
        sentenceId,
        origId,
        plainText,
        charStart,
        charEnd,
        blockCharStart,
        blockCharEnd,
        ttsHtml,
        baseCleanText,
        rawText,
        isBlank: isReaderTextBlank(rawText),
        isDuplicateNestedImg,
        hasMedia,
        isSceneMarkup,
        pauseMs,
        element,
    };
}

/**
 * Legacy plain-text/marker sentence splitter when a page has no HTML reader units.
 * @param {string} pageText
 * @param {number} pageIndex
 * @param {string} language
 * @returns {{ units: ChapterUnit[], ttsValues: string[], totalChars: number }}
 */
function buildLegacyUnits(pageText, pageIndex, language) {
    let text = pageText
        .replace(/(\[H[1-6]\].*?\[\/H[1-6]\])/g, "\n\n$1\n\n")
        .replace(/(\[SCENE_BREAK\])/g, "\n\n$1\n\n");
    text = text
        .replace(/\n\n+/g, "<!PARAGRAPH!>")
        .replace(/([^.!?:;。！？：；])\n/g, "$1 ")
        .replace(/<!PARAGRAPH!>/g, "\n\n")
        .replace(/  +/g, " ");

    const protectedText = protectAbbreviationPeriods(text).replace(PROTECTED_PERIOD_RE, "<DOT>");
    /** @type {string[]} */
    const sentences = [];
    const segmenter = new Intl.Segmenter(language || "en", { granularity: "sentence" });

    for (const segmentItem of segmenter.segment(protectedText)) {
        let s = segmentItem.segment
            .trim()
            .replace(/<DOT>/g, ".")
            .replace(/^["'\u201c\u2018\u201d\u2019]+(?=["'\u201c\u2018\u201d\u2019])/, "")
            .replace(/["'\u201c\u2018\u201d\u2019]+$/, (match) => (match.length > 1 ? match[0] : match));
        if (s) {
            if (s.includes("[DIM]") && !s.includes("[/DIM]")) s += "[/DIM]";
            if (!s.includes("[DIM]") && s.includes("[/DIM]")) s = "[DIM]" + s;
            const hStartMatch = s.match(/\[H[1-6]\]/);
            const hEndMatch = s.match(/\[\/H[1-6]\]/);
            if (hStartMatch && !hEndMatch) s += `[/${hStartMatch[0].replace("[", "").replace("]", "")}]`;
            if (!hStartMatch && hEndMatch) s = `[${hEndMatch[0].replace("[/", "").replace("]", "")}]` + s;
            if (segmentItem.segment.includes("\n")) s += "\n";
            sentences.push(s);
        }
    }

    let runningChars = 0;
    const units = sentences.map((s, index) => {
        const headingTag = s.match(/\[(H[1-6])\]/i) || s.match(/<(h[1-6])/i);
        const isScene = s.includes("[SCENE_BREAK]") || /<s\b/i.test(s) || /class="scene-break"/i.test(s);
        const hasMedia = /\[IMAGE_\d+\]|<img|<svg/i.test(s);
        const baseCleanText = cleanTtsMarkup(s).replace(/\[\/?(?:H[1-6]|DIM|SCENE_BREAK)\]/gi, "").replace(/\[IMAGE_\d+\]/gi, "").trim();
        const hasNarrative = NARRATIVE_CHAR_RE.test(baseCleanText);

        let bType = "N";
        /** @type {ReaderUnitKind} */
        let kind = "text";
        if (headingTag) {
            bType = headingTag[1].toUpperCase();
            kind = "heading";
        } else if (isScene) {
            bType = "S";
            kind = "scene";
        } else if (hasMedia && !hasNarrative) {
            bType = "Img";
            kind = "image";
        }

        const charStart = runningChars;
        const charEnd = charStart + baseCleanText.length;
        runningChars = charEnd;

        return {
            index,
            pageIndex,
            kind,
            figure: false,
            bType,
            blockId: null,
            sentenceId: null,
            origId: null,
            plainText: baseCleanText,
            charStart,
            charEnd,
            blockCharStart: 0,
            blockCharEnd: baseCleanText.length,
            ttsHtml: s,
            baseCleanText: cleanTtsMarkup(s),
            rawText: baseCleanText,
            isBlank: isReaderTextBlank(s),
            isDuplicateNestedImg: false,
            hasMedia,
            isSceneMarkup: isScene,
            pauseMs: 0,
            element: null,
        };
    });

    return { units, ttsValues: sentences, totalChars: runningChars };
}

/**
 * Resolve TOC chapter boundaries within a chapter's DOM elements.
 * @param {Element[]} elements
 * @param {Array<Record<string, any>>} entries
 * @returns {Array<{index: number, id: string}> | null}
 */
function resolveReaderChapterBoundaries(elements, entries) {
    if (!elements.length) return null;
    const root = /** @type {ParentNode} */ (elements[0].getRootNode());
    const anchors = [...root.querySelectorAll("[id], [data-block-id]")];
    /** @type {Array<{index: number, id: string}>} */
    const boundaries = [];
    for (const item of entries) {
        const target = String(item.target_tts_id || item.id || item.anchor_id || "");
        const anchor = target && anchors.find((node) => node.id === target || node.getAttribute("data-block-id") === target);
        // A TOC anchor can wrap several <n> units, sit inside one, or precede
        // the first unit. Resolve it in canonical DOM order without splitting N.
        let index = anchor
            ? elements.findIndex(
                  (element) =>
                      element === anchor ||
                      element.contains(anchor) ||
                      anchor.contains(element) ||
                      !!(anchor.compareDocumentPosition(element) & Node.DOCUMENT_POSITION_FOLLOWING)
              )
            : -1;
        if (index < 0 && entries.length === 1 && !target) index = 0;
        if (index < 0) return null;
        boundaries.push({ index, id: JSON.stringify([item.page_index, target.slice(0, 512)]) });
    }
    boundaries.sort((a, b) => a.index - b.index);
    return boundaries;
}

/**
 * Only resolved top-level TOC boundaries may carry Chapter identity across HTML
 * pages. Inspect the last relevant source page, without scanning the whole book.
 * @param {Element[]} elements
 * @param {number} pageIndex
 * @returns {ChapterScope[]}
 */
export function readerChapterScopes(elements, pageIndex) {
    if (!elements.length) return [];
    const rawToc = /** @type {any} */ (state).tocMap;
    const entries = (Array.isArray(rawToc) ? rawToc : []).filter(
        (item) =>
            item &&
            Number.isInteger(item.page_index) &&
            item.page_index >= 0 &&
            Number.isFinite(Number(item.level))
    );
    const level = entries.length ? Math.min(...entries.map((item) => Number(item.level))) : 0;
    const top = entries.filter((item) => Number(item.level) === level).sort((a, b) => a.page_index - b.page_index);
    const fallback = `page:${pageIndex}`;
    let currentId = fallback;
    /** @type {Record<string, any> | null} */
    let previous = null;
    for (const item of top) if (item.page_index < pageIndex) previous = item;
    if (previous) {
        const prevModel = getChapterModel(previous.page_index);
        if (prevModel && prevModel.elements.length) {
            const prior = resolveReaderChapterBoundaries(
                prevModel.elements,
                top.filter((item) => item.page_index === previous.page_index)
            );
            if (prior?.length) currentId = prior[prior.length - 1].id;
        }
    }
    const boundaries = resolveReaderChapterBoundaries(
        elements,
        top.filter((item) => item.page_index === pageIndex)
    );
    if (!boundaries) return [{ id: fallback, start: 0, end: elements.length }];
    /** @type {ChapterScope[]} */
    const scopes = [];
    let start = 0;
    for (const boundary of boundaries) {
        if (boundary.index > start) scopes.push({ id: currentId, start, end: boundary.index });
        start = boundary.index;
        currentId = boundary.id;
    }
    scopes.push({ id: currentId, start, end: elements.length });
    return scopes;
}

/**
 * Build a fresh ChapterModel from raw chapter markup.
 * @param {string} bookId
 * @param {number} pageIndex
 * @param {string} markup
 * @param {string} language
 * @param {number} currentTocVer
 * @returns {ChapterModel}
 */
function buildChapterModel(bookId, pageIndex, markup, language, currentTocVer) {
    const root = document.createElement("div");
    root.innerHTML = markup;
    // Strip any stale highlight/sync markers before splitting and stamping.
    root.querySelectorAll("[data-falco-unit]").forEach((node) => node.removeAttribute("data-falco-unit"));
    root.querySelectorAll(".sentence, .active-sentence").forEach((node) => {
        node.classList.remove("sentence", "active-sentence");
    });

    injectParagraphSentences(root);
    const elements = collectReaderElements(root);

    if (elements.length > 0) {
        /** @type {ChapterUnit[]} */
        const units = [];
        /** @type {string[]} */
        const ttsValues = [];
        /** @type {Map<Element, Array<{node: Text, start: number, end: number}>>} */
        const blockTextCache = new Map();
        let runningChars = 0;

        for (let i = 0; i < elements.length; i++) {
            const el = elements[i];
            // Compute TTS value BEFORE stamping data-falco-unit so no extra clone/strip is needed.
            const ttsHtml = readerElementToTtsValue(el);
            const unit = buildHtmlUnit(el, i, pageIndex, ttsHtml, runningChars, blockTextCache);
            runningChars = unit.charEnd;
            units.push(unit);
            ttsValues.push(ttsHtml);
            el.setAttribute("data-falco-unit", String(i));
        }

        return {
            bookId,
            pageIndex,
            markup,
            mode: "html",
            revision: ++modelRevision,
            language,
            tocVersion: currentTocVer,
            root,
            html: root.innerHTML,
            elements,
            units,
            ttsValues,
            totalChars: runningChars,
            chapters: null,
            payload: null,
        };
    }

    const legacy = buildLegacyUnits(markup, pageIndex, language);
    return {
        bookId,
        pageIndex,
        markup,
        mode: "legacy",
        revision: ++modelRevision,
        language,
        tocVersion: currentTocVer,
        root: null,
        html: "",
        elements: [],
        units: legacy.units,
        ttsValues: legacy.ttsValues,
        totalChars: legacy.totalChars,
        chapters: null,
        payload: null,
    };
}

/**
 * Get (or build and cache) the canonical ChapterModel for a loaded page.
 * Returns `null` if no book is open or the chapter markup isn't loaded yet.
 *
 * @param {number} [pageIndex=state.readingPageIndex]
 * @param {{ bookId?: string, markup?: string }} [overrides]
 * @returns {ChapterModel | null}
 */
export function getChapterModel(pageIndex = state.readingPageIndex, overrides = undefined) {
    const anyState = /** @type {any} */ (state);
    const rawBookId = overrides?.bookId ?? anyState.currentDoc?.id;
    const markup = overrides?.markup ?? anyState.currentPages?.[pageIndex];
    if (!rawBookId || typeof markup !== "string" || !markup) return null;

    const bookId = String(rawBookId);
    const language = String(state.uiLanguage || "en");
    const currentTocVer = getTocVersion();
    const key = `${bookId}:${pageIndex}`;

    const cached = chapterCache.get(key);
    if (cached && cached.bookId === bookId && cached.markup === markup) {
        // Refresh LRU position.
        chapterCache.delete(key);
        chapterCache.set(key, cached);

        if (cached.mode === "legacy" && cached.language !== language) {
            const rebuilt = buildChapterModel(bookId, pageIndex, markup, language, currentTocVer);
            chapterCache.set(key, rebuilt);
            return rebuilt;
        }
        if (cached.tocVersion !== currentTocVer || cached.language !== language) {
            cached.tocVersion = currentTocVer;
            cached.language = language;
            cached.chapters = null;
            cached.payload = null;
            cached.revision = ++modelRevision;
        }
        return cached;
    }

    const built = buildChapterModel(bookId, pageIndex, markup, language, currentTocVer);
    chapterCache.set(key, built);
    while (chapterCache.size > MAX_CACHED_CHAPTERS) {
        const oldestKey = chapterCache.keys().next().value;
        if (oldestKey !== undefined) chapterCache.delete(oldestKey);
        else break;
    }
    return built;
}

/**
 * Resolve spoken text, behavior type, and monitor preview text for one unit.
 * Single source of truth for both `tts.js` and `library.js` monitor preview.
 *
 * @param {ChapterUnit} unit
 * @param {Array<Record<string, any>> | null} [tocMap=null]
 * @returns {ResolvedSpeechUnit}
 */
export function resolveUnitSpeech(unit, tocMap = null) {
    let bType = unit.bType;
    let cleanText = unit.baseCleanText;
    /** @type {string | null} */
    let rescuedTitle = null;
    const textWithoutPause = cleanText.replace(/\[PAUSE_\d+\]\s*/g, "").trim();

    if (!textWithoutPause && bType.startsWith("H")) {
        const matched = findTocEntryForPage(unit.pageIndex, unit.sentenceId, unit.origId, tocMap);
        rescuedTitle = matched?.title || null;
        if (rescuedTitle) {
            cleanText = rescuedTitle;
        } else {
            bType = unit.isSceneMarkup ? "S" : unit.hasMedia ? "Img" : "S";
        }
    }

    const displayBase = cleanText.replace(/\[PAUSE_\d+\]\s*/g, "").trim();
    if (bType === "Img" && !displayBase) cleanText = "Image.";
    if (bType === "S" && !displayBase) cleanText = "•••";

    const displayChars = (
        rescuedTitle ||
        (bType === "Img"
            ? "🖼️ [Viewing Image]"
            : bType === "S"
              ? unit.rawText.trim() || displayBase || "•••"
              : displayBase)
    )
        .replace(/<[^>]+>/g, "")
        .trim();

    return { cleanText, bType, displayChars, rescuedTitle };
}

/**
 * Fallback resolver when only a raw sentence string is available (no ChapterModel).
 * @param {string} text
 * @param {Element | null} currentEl
 * @param {number} pageIndex
 * @returns {ResolvedSpeechUnit}
 */
export function resolveRawSpeechFallback(text, currentEl, pageIndex) {
    let bType = "N";
    const hasNarrative = NARRATIVE_CHAR_RE.test(currentEl ? currentEl.textContent || "" : text);
    const heading = currentEl?.closest("h1, h2, h3, h4, h5, h6");
    const headingTag = text.match(/<h([1-6])/i);
    if (heading) bType = heading.tagName.toUpperCase();
    else if (!currentEl && headingTag) bType = "H" + headingTag[1];
    else if (
        currentEl?.tagName.toLowerCase() === "s" ||
        currentEl?.closest("s, .scene-break") ||
        /<s\b/i.test(text) ||
        /class="scene-break"/i.test(text)
    ) {
        bType = "S";
    } else if (
        currentEl?.tagName.toLowerCase() === "img" ||
        (!hasNarrative && (currentEl?.querySelector("img, svg") || /<img|<svg|\[IMAGE_/i.test(text)))
    ) {
        bType = "Img";
    }

    let cleanText = cleanTtsMarkup(text);
    /** @type {string | null} */
    let rescuedTitle = null;
    if (!cleanText.trim() && bType.startsWith("H")) {
        const htmlEl = /** @type {HTMLElement | null} */ (currentEl);
        const sentenceId = currentEl
            ? htmlEl?.dataset?.sentenceId ||
              currentEl.getAttribute("id") ||
              currentEl.closest('[id^="s_"]')?.getAttribute("id") ||
              null
            : text.match(/id=['"]([^'"]+)['"]/)?.[1] || null;
        const origId = currentEl
            ? currentEl.getAttribute("data-orig-id") ||
              currentEl.closest('[id^="s_"]')?.getAttribute("data-orig-id") ||
              null
            : text.match(/data-orig-id=['"]([^'"]+)['"]/)?.[1] || null;
        rescuedTitle = findTocEntryForPage(pageIndex, sentenceId, origId)?.title || null;
        if (rescuedTitle) cleanText = rescuedTitle;
        else {
            bType =
                /<s\b/i.test(text) || currentEl?.closest("s, .scene-break")
                    ? "S"
                    : /<img|<svg/i.test(text) || currentEl?.querySelector("img, svg")
                      ? "Img"
                      : "S";
        }
    }
    if (bType === "Img" && !cleanText.trim()) cleanText = "Image.";
    if (bType === "S" && !cleanText.trim()) cleanText = "•••";
    const displayChars = (
        rescuedTitle ||
        (bType === "Img"
            ? "🖼️ [Viewing Image]"
            : bType === "S" && currentEl
              ? (currentEl.textContent || "").trim() || cleanText.trim() || "•••"
              : cleanText.trim())
    )
        .replace(/<[^>]+>/g, "")
        .trim();
    return { cleanText, bType, displayChars, rescuedTitle };
}

/**
 * Resolve the saved unit index inside a ChapterModel from persisted `lastSentenceId` / `lastSentenceIndex`.
 * Matches exact sentence ID first, then block ID / element ID, then falls back to numeric index.
 *
 * @param {ChapterModel | null} model
 * @param {{ lastSentenceId?: string | null, lastSentenceIndex?: number } | null} doc
 * @returns {number | null}
 */
export function findSavedUnitIndex(model, doc) {
    if (!model || !model.units.length || !doc) return null;
    const id = doc.lastSentenceId;
    if (id) {
        const exact = model.units.findIndex(
            (u) =>
                u.sentenceId === id ||
                u.element?.getAttribute("id") === id ||
                /** @type {HTMLElement | null} */ (u.element)?.dataset?.sentenceId === id
        );
        if (exact !== -1) return exact;

        const byBlock = model.units.findIndex(
            (u) =>
                u.blockId === id ||
                u.element?.getAttribute("data-block-id") === id ||
                u.element?.closest('p[id^="s_"]')?.getAttribute("id") === id
        );
        if (byBlock !== -1) return byBlock;
    }
    if (typeof doc.lastSentenceIndex !== "number") return null;
    return doc.lastSentenceIndex >= 0 && doc.lastSentenceIndex < model.units.length ? doc.lastSentenceIndex : 0;
}

/**
 * Capture a stable logical anchor for a chapter unit (ready for highlights, bookmarks, and sync).
 *
 * @param {number} [pageIndex=state.readingPageIndex]
 * @param {number} [unitIndex=state.currentSentenceIndex]
 * @returns {LogicalAnchor | null}
 */
export function captureUnitAnchor(pageIndex = state.readingPageIndex, unitIndex = state.currentSentenceIndex) {
    const model = getChapterModel(pageIndex);
    const unit = model?.units?.[unitIndex];
    if (!unit) return null;
    const spine = /** @type {any} */ (state).metadata?.spine;
    const href = Array.isArray(spine) && typeof spine[pageIndex] === "string" ? spine[pageIndex] : null;
    return {
        href,
        pageIndex,
        unitIndex,
        blockId: unit.blockId,
        sentenceId: unit.sentenceId,
        origId: unit.origId,
        start: unit.blockCharStart,
        end: unit.blockCharEnd,
        charStart: unit.charStart,
        charEnd: unit.charEnd,
    };
}

/**
 * Resolve a LogicalAnchor back to a unit index inside a ChapterModel.
 *
 * @param {ChapterModel | null} model
 * @param {Partial<LogicalAnchor> | null} anchor
 * @returns {number | null}
 */
export function resolveAnchorToUnitIndex(model, anchor) {
    if (!model || !model.units.length || !anchor) return null;
    if (anchor.sentenceId) {
        const bySentence = model.units.findIndex((u) => u.sentenceId === anchor.sentenceId);
        if (bySentence !== -1) return bySentence;
    }
    if (anchor.blockId) {
        const blockUnits = model.units.filter((u) => u.blockId === anchor.blockId);
        if (blockUnits.length === 1) return blockUnits[0].index;
        if (blockUnits.length > 1) {
            const targetStart = typeof anchor.start === "number" ? anchor.start : 0;
            const containing = blockUnits.find((u) => targetStart >= u.blockCharStart && targetStart < u.blockCharEnd);
            if (containing) return containing.index;
            return blockUnits[0].index;
        }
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
 * Find the unit index in a chapter closest to a given plain-text character offset.
 *
 * @param {ChapterModel | null} model
 * @param {number} charOffset
 * @param {number} [chapterTotalChars]
 * @returns {number}
 */
export function findUnitIndexForCharOffset(model, charOffset, chapterTotalChars = 0) {
    if (!model || !model.units.length || charOffset <= 0) return 0;
    const modelTotal = model.totalChars;
    if (modelTotal <= 0) return 0;
    const ratio = chapterTotalChars > 0 ? Math.min(1, Math.max(0, charOffset / chapterTotalChars)) : null;
    const target = ratio !== null ? ratio * modelTotal : charOffset;
    for (let i = 0; i < model.units.length; i++) {
        if (target < model.units[i].charEnd) return i;
    }
    return model.units.length - 1;
}

/**
 * Look up the currently painted unit element inside `#textContent` for a specific
 * `(pageIndex, unitIndex)` pair. Works identically on single pages and 2-page spreads.
 *
 * @param {number} pageIndex
 * @param {number} unitIndex
 * @returns {HTMLElement | null}
 */
export function getPaintedUnitElement(pageIndex, unitIndex) {
    const root = document.getElementById("textContent");
    if (!root || !Number.isInteger(pageIndex) || !Number.isInteger(unitIndex) || unitIndex < 0) {
        return null;
    }
    return /** @type {HTMLElement | null} */ (
        root.querySelector(`.sentence[data-page-index="${pageIndex}"][data-unit-idx="${unitIndex}"]`)
    );
}
