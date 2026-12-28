import { state, normalizeBcp47, langFromHtmlMarkup, guessLangFromText } from "./state.js";
import { fetchJSON } from "./api.js";
import { showToast, highlightSearchTerm, setMonitorPreview, syncBackToReadingButton } from "./ui.js";
import { applyReaderTypography, getRenderState } from "./typography.js";
import {
    isHorizontalMode,
    layoutSpreads,
    revealInSpread,
    updateHorizontalSpreadFocus,
    wantsSpreadTwoPage,
    isStandaloneIllustrationPage,
    getActiveSpreadPages,
    bindHorizontalCallbacks,
} from "./horizontal.js";
import {
    indexDocument,
    updateProgressDisplay,
    setRamIndexReady,
    isRamIndexReady,
    saveReadingProgress,
    cancelScheduledProgressSave,
    syncSavedProgressBaseline,
    remapSavedProgressPage,
} from "./progress.js";
import {
    validTags,
    getChapterModel,
    clearChapterModelCache,
    bumpTocVersion,
    resolveUnitSpeech,
    findTocEntryForPage,
    findSavedUnitIndex,
    findUnitIndexForCharOffset,
    getPaintedUnitElement,
    readerUnitKind,
    isReaderFigure,
    isReaderTextBlank,
    readerChapterScopes,
    captureUnitAnchor,
    resolveAnchorToUnitIndex,
} from "./chapter-model.js";
import {
    FOCUS_TOP,
    FOCUS_BOTTOM,
    CAMERA_ANCHOR_RATIO,
    getRenderSeq,
    nextRenderSeq,
    getReaderScroller,
    isInFocusZone,
    keepInFocus,
    alignElementToReaderTop,
    beginCameraJump,
    isCameraJumping,
    checkFocusAfterUserMove,
    initFocusTracking,
    realignVerticalReadingFocus,
    setupPageImageLoading,
    bindCameraHooks,
    beginCameraRestore,
    isCameraRestorePending,
    initCameraLogForDoc,
    remapSavedCameraPage,
    cancelScheduledCameraLog,
    scheduleCameraLog,
    flushCameraLog,
    restoreCameraLocation,
} from "./camera.js";
import {
    isPeekShelfBook,
    peekShelfStatus,
    isLibrarySidebarBook,
    setBookShelfStatus,
    hideShelfStatusMenu,
    openShelfStatusMenu,
    resolveLibraryProgress,
    renderLibraryCard,
    loadLibrary,
} from "./shelf.js";
import { renderTOC, updateActiveTOC, bindTocReaderHooks } from "./toc.js";
import { setFootnotes, bindFootnoteElements, bindFootnoteReaderHooks } from "./footnotes.js";
import {
    bindLocationReaderHooks,
    captureReadingAnchor,
    captureViewportAnchor,
    captureCameraAnchor,
    captureSelectionAnchor,
    findBlockElementInRoot,
    resolveAnchorToPageIndex,
    resolveAnchorToUnit,
    resolveAnchorToDomRange,
    toCompactAnchor,
    navigateToAnchor,
} from "./location.js";
import { isSyncActive, syncState, retireSyncSelection } from "../falco_api/falcotype-sync-state.js";
import { hideSidebarForBook } from "./sidebar.js";

// Re-export extracted module APIs so existing callers keep working unchanged.
export {
    validTags,
    findTocEntryForPage,
    readerUnitKind,
    isReaderFigure,
    isReaderTextBlank,
    readerChapterScopes,
    getPaintedUnitElement,
    getChapterModel,
    captureUnitAnchor,
    resolveAnchorToUnitIndex,
    FOCUS_TOP,
    FOCUS_BOTTOM,
    getRenderSeq,
    getReaderScroller,
    isInFocusZone,
    keepInFocus,
    checkFocusAfterUserMove,
    initFocusTracking,
    isPeekShelfBook,
    peekShelfStatus,
    isLibrarySidebarBook,
    setBookShelfStatus,
    hideShelfStatusMenu,
    openShelfStatusMenu,
    resolveLibraryProgress,
    renderLibraryCard,
    loadLibrary,
    updateActiveTOC,
    captureReadingAnchor,
    captureViewportAnchor,
    captureSelectionAnchor,
    resolveAnchorToPageIndex,
    resolveAnchorToUnit,
    resolveAnchorToDomRange,
    toCompactAnchor,
    navigateToAnchor,
};

// Registered by tts.js to break the library.js <-> tts.js circular dependency.
let playbackStopper = null;
export function bindPlaybackStopper(fn) {
    playbackStopper = typeof fn === "function" ? fn : null;
}

export function hasBookPath(item) {
    return Boolean(item && (item.source_path || item.path));
}

function isMissingBookError(err) {
    const msg = String(err?.message || err || "").toLowerCase();
    return msg.includes("book missing from path") || msg.includes("source epub file missing");
}

function markPeekEpub(item) {
    if (!item) return item;
    if (item.source_path || item.path || item.is_peek) {
        item.bookType = "epub";
        item.is_peek = true;
    }
    return item;
}

const _peekInflight = new Map();

export async function ensurePeekedPage(pageIdx) {
    if (!Number.isInteger(pageIdx) || pageIdx < 0) return false;
    if (!state.currentPages) return false;
    if (state.currentPages[pageIdx]) return true;
    if (!state.currentDoc?.id) return false;
    const doc = state.currentDoc, pages = state.currentPages;

    const key = `${doc.id}:${pageIdx}`;
    const pending = _peekInflight.get(key);
    if (pending) return pending;

    const request = (async () => {
        try {
            const chapter = await fetchJSON(`/api/books/${doc.id}/chapter/${pageIdx}`);
            if (typeof chapter?.html === "string") {
                if (doc !== state.currentDoc || pages !== state.currentPages) return false;
                while (state.currentPages.length <= pageIdx) state.currentPages.push("");
                state.currentPages[pageIdx] = chapter.html;
                if (isRamIndexReady()) indexDocument(state.currentPages);
                return true;
            }
        } catch (e) {}
        return false;
    })();

    _peekInflight.set(key, request);
    try {
        return await request;
    } finally {
        _peekInflight.delete(key);
    }
}

async function ensureViewPagesReady(pageIdx) {
    if (!hasBookPath(state.currentDoc)) return Boolean(state.currentPages?.[pageIdx]);
    const targets = new Set([pageIdx]);
    try {
        if (isHorizontalMode() && wantsSpreadTwoPage()) {
            for (const idx of getActiveSpreadPages(pageIdx)) {
                if (Number.isInteger(idx) && idx >= 0) targets.add(idx);
            }
        }
    } catch (e) {}
    await Promise.all([...targets].map((idx) => ensurePeekedPage(idx)));
    return Boolean(state.currentPages?.[pageIdx]);
}

export async function processJsonData(pagesText, fileName, explicitDocId = null, imageMap = null, tocMap = null, language = null, bookType = null, request = beginBookOpen()) {
    try {
        const docId = explicitDocId || crypto.randomUUID();
        const bookLang = normalizeBcp47(language);
        const kind = String(bookType || "").toLowerCase() === "pdf" ? "pdf" : "epub";
        const newDoc = {
            id: docId, fileName: fileName, totalPages: pagesText.length,
            currentPage: 0, lastSentenceId: null, lastSentenceIndex: 0, lastAccessed: Date.now(),
            bookType: kind,
        };
        if (bookLang) newDoc.language = bookLang;

        await fetchJSON("/api/library", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(newDoc) });

        const contentPayload = { id: docId, pages: pagesText };
        if (imageMap) contentPayload.image_map = imageMap;
        if (tocMap) contentPayload.toc_map = tocMap;
        if (bookLang) contentPayload.language = bookLang;

        await fetch("/api/library/content", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(contentPayload) });

        selectDocument(newDoc, request);
        showToast("Book added to library");
    } catch (err) {
        showToast("Failed to process document: " + err.message);
    }
}

export async function processPdfBlob(blob, fileName, request = beginBookOpen()) {
    showToast("Processing PDF with native backend engine...");

    // Generate the unique ID upfront so we can send it to the backend route
    const docId = crypto.randomUUID();

    const formData = new FormData();
    formData.append("file", blob, fileName);

    try {
        // Send to our PyMuPDF backend route
        const response = await fetch(`/api/convert/pdf?id=${docId}`, {
            method: "POST",
            body: formData,
        });

        if (!response.ok) {
            const errorData = await response.json().catch(() => ({}));
            throw new Error(errorData.detail || `Server error: ${response.status}`);
        }

        const data = await response.json();

        // Feed the extracted pages, image map, and TOC directly into the unified JSON processor
        await processJsonData(
            data.pages,
            fileName.replace(/\.pdf$/i, ""),
            docId,
            data.image_map,
            data.toc_map,
            data.language,
            data.bookType || "pdf",
            request
        );
    } catch (err) {
        console.error("PDF Conversion Error:", err);
        showToast("Failed to process PDF: " + err.message);
    }
}

export async function flushReadingProgress() {
    await saveReadingProgress({ flush: true });
}

// Each open owns the Reader's book state until a newer one replaces it.
let openBookSeq = 0;
// The user's open actions, in their order. One can take a while to reach selectDocument (a
// shelf add, a PDF), and by then a later one may have opened. A later one that never
// opened takes nothing from it.
let openRequests = 0, openedRequest = 0;
export const beginBookOpen = () => ++openRequests;

function syncBrToggleUI(item) {
    const brBtn = document.getElementById("brToggleBtn");
    const brLabel = document.getElementById("brToggleLabel");
    const active = !!item.disable_br;
    if (brBtn) {
        brBtn.classList.toggle("on", active);
        brBtn.setAttribute("aria-checked", active ? "true" : "false");
    }
    if (brLabel) brLabel.classList.toggle("br-active", active);

    if (!window._brToggleWired) {
        window._brToggleWired = true;
        if (brBtn) {
            brBtn.addEventListener("click", async () => {
                if (!state.currentDoc) return;
                state.currentDoc.disable_br = !state.currentDoc.disable_br;
                const next = !!state.currentDoc.disable_br;
                brBtn.classList.toggle("on", next);
                brBtn.setAttribute("aria-checked", next ? "true" : "false");
                if (brLabel) brLabel.classList.toggle("br-active", next);
                const tc = document.getElementById("textContent");
                if (tc) tc.classList.toggle("disable-br", next);
                try {
                    if (hasBookPath(state.currentDoc)) {
                        await saveReadingProgress({
                            flush: false,
                            extra: { disable_br: next },
                            allowBeforePlaceReady: true,
                        });
                    } else {
                        await fetchJSON("/api/library", {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify(state.currentDoc),
                        });
                    }
                } catch (e) {}
            });
        }
    }
}

// False when a later action has already opened a book.
export async function selectDocument(item, request = beginBookOpen()) {
    if (request < openedRequest) return false;
    openedRequest = request;
    const open = ++openBookSeq;
    const superseded = () => open !== openBookSeq;
    // Flush the active book's reading progress and camera BEFORE stopping sync/changing state
    // so switching (or reopening) a book while playing never drops or races the checkpoint.
    const prevDoc = state.currentDoc;
    const prevDocId = prevDoc?.id || null;
    if (state.isPlaying || state.currentAudioSource || isSyncActive()) {
        playbackStopper?.({ save: false });
    }
    if (prevDoc) {
        await Promise.all([flushCameraLog(), flushReadingProgress()]);
        if (superseded()) return;
        if (prevDocId === item.id && prevDoc !== item) {
            // Carry forward freshly flushed progress & camera if caller passed a stale snapshot.
            item = {
                ...item,
                currentPage: prevDoc.currentPage,
                lastSentenceId: prevDoc.lastSentenceId,
                lastSentenceIndex: prevDoc.lastSentenceIndex,
                current_page: prevDoc.current_page,
                total_pages: prevDoc.total_pages,
                progress_percent: prevDoc.progress_percent,
                disable_br: prevDoc.disable_br,
                lastAccessed: prevDoc.lastAccessed,
                camera: prevDoc.camera ? { ...prevDoc.camera } : prevDoc.camera,
            };
        }
        if (prevDocId !== item.id) {
            clearChapterModelCache(prevDocId);
        }
        cancelScheduledCameraLog();
        cancelScheduledProgressSave();
    }
    retireSyncSelection();
    syncState.book = "loading";

    const useCamera =
        !syncState.managed &&
        !isSyncActive() &&
        Boolean(item.camera && item.camera.focused === false);

    const releaseOpenRestore = beginCameraRestore();

    markPeekEpub(item);
    state.currentDoc = item;
    state.currentPages = [];
    state.metadata = null;
    state.tocMap = [];
    state.readingSentences = [];
    state.viewSentences = [];
    state.sentenceElements = [];
    syncBrToggleUI(item);

    state.pageLanguage = null;
    state.bookLanguage = normalizeBcp47(item.language) || null;
    const textContent = document.getElementById("textContent");
    if (textContent) {
        textContent.classList.toggle("disable-br", !!item.disable_br);
        textContent.classList.remove("hidden");
    }

    // Set once the content is in: from then on finishOpeningBook alone says ready or failed.
    let finishing = false;
    try {
        const isNewBook = hasBookPath(item);
        let data = null;
        let peekWaitingOnRam = false;
        let fullBook = null;
        setFootnotes(null, null);

        if (isNewBook) {
            // --- NEW CODE PIPELINE (Tier 1 peek, then background fill) ---
            try {
                const meta = await fetchJSON(`/api/books/${item.id}/meta`);
                if (superseded()) return;
                if (meta) {
                    state.metadata = meta;
                    state.tocMap = meta.toc_map || [];
                    bumpTocVersion();
                    setFootnotes(meta.footnotes, meta.spine);
                    markPeekEpub(item);
                    if (meta.source_path && !item.source_path) item.source_path = meta.source_path;
                    if (meta.path && !item.path) item.path = meta.path;
                    item.bookType = "epub";
                    item.is_peek = true;
                }
            } catch (err) {
                console.warn("[Library] New pipeline: metadata fetch bypass:", err);
            }

            const spineLen = (state.metadata?.spine && state.metadata.spine.length)
                || state.metadata?.total_pages
                || state.metadata?.totalPages
                || 0;
            let readingStartIndex = item.currentPage || 0;
            if (spineLen && (readingStartIndex < 0 || readingStartIndex >= spineLen)) readingStartIndex = 0;

            let viewStartIndex = readingStartIndex;
            if (useCamera) {
                const resolvedCam = resolveAnchorToPageIndex(item.camera);
                if (Number.isInteger(resolvedCam)) {
                    viewStartIndex = resolvedCam;
                    if (spineLen && (viewStartIndex < 0 || viewStartIndex >= spineLen)) {
                        viewStartIndex = Math.max(0, Math.min(viewStartIndex, spineLen - 1));
                    }
                }
            }

            try {
                const [chapter, readingChapter] = await Promise.all([
                    fetchJSON(`/api/books/${item.id}/chapter/${viewStartIndex}`),
                    viewStartIndex !== readingStartIndex
                        ? fetchJSON(`/api/books/${item.id}/chapter/${readingStartIndex}`).catch(() => null)
                        : Promise.resolve(null),
                ]);
                if (superseded()) return;
                const total = chapter.total_chapters || spineLen || 1;
                const pages = new Array(total).fill("");
                const idx = (typeof chapter.chapter_index === "number") ? chapter.chapter_index : viewStartIndex;
                pages[idx] = chapter.html || "";
                if (readingChapter && typeof readingChapter.html === "string") {
                    const rIdx = (typeof readingChapter.chapter_index === "number") ? readingChapter.chapter_index : readingStartIndex;
                    if (rIdx >= 0 && rIdx < pages.length) pages[rIdx] = readingChapter.html;
                }
                state.currentPages = pages;
                state.smartStartPage = 0;
                data = {
                    pages,
                    toc_map: state.tocMap || [],
                    bookType: "epub",
                    language: state.metadata?.language,
                    smart_start_page: 0,
                    is_peek: true,
                };
                fullBook = fetchJSON(`/api/library/content/${item.id}`).catch((err) => {
                    console.warn("[Library] Background content fill failed:", err);
                    return null;
                });
                peekWaitingOnRam = true;
            } catch (err) {
                if (isMissingBookError(err)) throw err;
                console.warn("[Library] Chapter peek failed, falling back to full content:", err);
                data = await fetchJSON(`/api/library/content/${item.id}`);
                if (superseded()) return;
                state.currentPages = data.pages;
                state.smartStartPage = data.smart_start_page || 0;
                if (!state.tocMap || state.tocMap.length === 0) {
                    state.tocMap = data.toc_map || [];
                    bumpTocVersion();
                }
                if (data.metadata) {
                    state.metadata = data.metadata;
                    setFootnotes(data.metadata.footnotes, data.metadata.spine);
                }
            }
        } else {
            // --- LEGACY CODE PIPELINE (Disk-based unzipped book, no source path) ---
            state.metadata = null;
            data = await fetchJSON(`/api/library/content/${item.id}`);
            if (superseded()) return;
            state.currentPages = data.pages;
            state.smartStartPage = data.smart_start_page || 0;
            state.tocMap = data.toc_map || [];
            bumpTocVersion();
            setFootnotes(null, null);
        }

        resolveBookLanguage(data, item);
        if (hasBookPath(item)) item.bookType = "epub";
        else if (!item.bookType) item.bookType = data.bookType;
        setRamIndexReady(!peekWaitingOnRam);
        if (!peekWaitingOnRam) indexDocument(state.currentPages);
        else updateProgressDisplay();

        if (!useCamera && (item.currentPage || 0) === 0 && state.smartStartPage > 0) {
            state.readingPageIndex = state.smartStartPage;
            state.viewPageIndex = state.smartStartPage;
            state.currentSentenceIndex = 0;
        } else {
            state.readingPageIndex = item.currentPage || 0;
            state.currentSentenceIndex = item.lastSentenceIndex || 0;
            if (useCamera) {
                const resolvedCam = resolveAnchorToPageIndex(item.camera);
                state.viewPageIndex = Number.isInteger(resolvedCam) ? resolvedCam : state.readingPageIndex;
            } else {
                state.viewPageIndex = state.readingPageIndex;
            }
        }

        const pageCount = (state.currentPages || []).length;
        if (pageCount > 0) {
            if (state.readingPageIndex < 0 || state.readingPageIndex >= pageCount) {
                state.readingPageIndex = 0;
            }
            if (state.viewPageIndex < 0 || state.viewPageIndex >= pageCount) {
                state.viewPageIndex = state.readingPageIndex;
            }
            if (!state.currentPages[state.viewPageIndex]) {
                const filled = state.currentPages.findIndex((page) => page);
                if (filled >= 0) {
                    state.viewPageIndex = filled;
                    if (!useCamera) state.readingPageIndex = filled;
                }
            }
        }

        const openingSentences = await getSentencesForPage(state.readingPageIndex);
        if (superseded()) return;
        state.readingSentences = openingSentences;
        state.placeDoc = item;
        syncSavedProgressBaseline(item);
        initCameraLogForDoc(item);

        const docTitle = document.getElementById("docTitle");
        const pageNav = document.getElementById("pageNav");
        const controls = document.getElementById("controls");
        const emptyState = document.getElementById("emptyState");
        const prevPage = document.getElementById("prevPage");
        const nextPage = document.getElementById("nextPage");
        const pageInput = document.getElementById("pageInput");
        const searchBtn = document.getElementById("searchBtn");
        const exportArea = document.getElementById("exportArea");

        if (docTitle) {
            docTitle.textContent = item.fileName;
            docTitle.removeAttribute("title");
            docTitle.classList.remove("hidden");
        }
        if (pageNav) { pageNav.classList.remove("opacity-50", "pointer-events-none"); pageNav.removeAttribute("data-inactive"); }
        if (prevPage) prevPage.disabled = false;
        if (nextPage) nextPage.disabled = false;
        if (pageInput) pageInput.disabled = false;
        if (controls) controls.classList.remove("hidden");
        if (emptyState) emptyState.classList.add("hidden");
        if (searchBtn) searchBtn.classList.remove("hidden");

        if (exportArea && window.isEngineReady) exportArea.style.display = "block";

        state.autoScrollEnabled = !useCamera;

        item.lastAccessed = Date.now();
        if (!hasBookPath(item)) {
            try {
                await fetchJSON("/api/library", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(item),
                });
            } catch (e) {}
        } else if (!syncState.managed && !isSyncActive()) {
            // Lightweight touch-only write (never touches current_page_idx or lastSentenceId,
            // so it cannot race Tier 2 compaction or overwrite finalized sentence IDs).
            await fetchJSON(`/api/library/touch/${encodeURIComponent(item.id)}`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ lastAccessed: item.lastAccessed }),
            }).catch(() => {});
        }

        if (superseded()) return;
        const openCtx = { useCamera, cameraRestored: !useCamera };
        // Not after renderPage: layout can wait for a frame that a minimized window never paints.
        finishing = true;
        void finishOpeningBook(open, item, fullBook, openCtx);
        await renderPage();
        if (superseded()) return;
        if (useCamera) {
            await new Promise((resolve) => requestAnimationFrame(() => resolve(undefined)));
            if (superseded()) return;
            await restoreCameraLocation(item.camera);
            if (superseded()) return;
            openCtx.cameraRestored = true;
            updateActiveTOC();
        }
        renderTOC();
        await loadLibrary();

        if (getRenderState().sidebar_auto_collapse !== "show") hideSidebarForBook();
    } catch (e) {
        if (superseded()) return;
        // A failure in showing the book (the library list, say) doesn't unload it.
        if (!finishing) {
            syncState.book = "failed";
            state.currentDoc = null;
            state.currentPages = [];
            state.tocMap = [];
            bumpTocVersion();
            state.metadata = null;
            state.readingSentences = [];
            state.viewSentences = [];
            state.sentenceElements = [];
            state.bookLanguage = null;
            state.pageLanguage = null;
            setFootnotes(null, null);
            clearChapterModelCache();
            if (textContent) textContent.innerHTML = "";
        }
        console.error("Select document error:", e);
        if (isMissingBookError(e)) {
            showToast("Book missing from path", "warning");
        } else {
            showToast("Failed to load document content");
        }
    } finally {
        releaseOpenRestore();
    }
}

// The one point where an opened book becomes ready. The full book's passes rewrite the
// peeked chapter's markup (classes, scene breaks), so its sentence list and saved place
// are taken again from the new pages before anything is published.
async function finishOpeningBook(open, item, fullBook, openCtx = null) {
    try {
        const full = fullBook && await fullBook;
        if (open !== openBookSeq) return;
        const preReadingAnchor = full?.pages?.length ? captureReadingAnchor() : null;
        let preViewAnchor = null;
        if (full?.pages?.length) {
            if (openCtx?.useCamera && !openCtx.cameraRestored && item.camera) {
                // Camera restore hasn't painted yet — keep saved camera anchor instead of reading scrollTop=0.
                preViewAnchor = { ...item.camera };
            } else if (!state.autoScrollEnabled || state.viewPageIndex !== state.readingPageIndex) {
                preViewAnchor = captureCameraAnchor(CAMERA_ANCHOR_RATIO);
            }
        }

        const repaint = full?.pages?.length ? commitFullBook(full, item) : false;
        if (fullBook && !full?.pages?.length) {
            setRamIndexReady(true);
            indexDocument(state.currentPages || []);
        }
        const model = await ensureChapterModel(state.readingPageIndex);
        if (open !== openBookSeq) return;
        state.readingSentences = model ? [...model.ttsValues] : [];
        if (!state.isPlaying && state.readingPageIndex === (item.currentPage || 0)) {
            const saved = findSavedUnitIndex(model, item);
            if (Number.isInteger(saved)) state.currentSentenceIndex = saved;
        } else if (preReadingAnchor) {
            const resolved = resolveAnchorToUnit(preReadingAnchor, model);
            if (Number.isInteger(resolved)) state.currentSentenceIndex = resolved;
        }
        syncState.book = "ready";
        document.dispatchEvent(
            new CustomEvent("lr-book-opened", {
                detail: {
                    docId: String(item.id),
                    bookType: item.bookType || "epub",
                    pageCount: (state.currentPages || []).length,
                },
            })
        );
        if (repaint) {
            const releaseRepaintRestore = beginCameraRestore();
            const repaintJumpLock = beginCameraJump();
            void renderPage({ preserveSpread: Boolean(preViewAnchor) })
                .then(() => {
                    if (open !== openBookSeq) {
                        repaintJumpLock.release(0);
                        releaseRepaintRestore();
                        return;
                    }
                    if (!preViewAnchor) {
                        repaintJumpLock.release(150);
                        releaseRepaintRestore();
                        return;
                    }
                    const seq = getRenderSeq();
                    requestAnimationFrame(async () => {
                        try {
                            if (open !== openBookSeq || getRenderSeq() !== seq) {
                                repaintJumpLock.release(0);
                                return;
                            }
                            repaintJumpLock.release(0);
                            await restoreCameraLocation(preViewAnchor);
                            if (open !== openBookSeq) return;
                            if (openCtx?.useCamera) openCtx.cameraRestored = true;
                            updateActiveTOC();
                        } finally {
                            releaseRepaintRestore();
                        }
                    });
                })
                .catch(() => {
                    repaintJumpLock.release(0);
                    releaseRepaintRestore();
                });
        }
    } catch (err) {
        if (open !== openBookSeq) return;
        syncState.book = "failed";
        console.error("[Library] Could not finish opening the book:", err);
    }
}

// Mirrors backend _remap_page_index: preserves href or advances to next kept page.
function buildCompactionRemap(oldSpine, newSpine) {
    if (!Array.isArray(oldSpine) || !Array.isArray(newSpine) || !oldSpine.length || !newSpine.length) {
        return null;
    }
    if (oldSpine.length === newSpine.length && oldSpine.every((href, i) => href === newSpine[i])) {
        return null;
    }
    const spineToPage = new Map();
    const kept = [];
    let searchFrom = 0;
    for (let newIdx = 0; newIdx < newSpine.length; newIdx++) {
        const href = newSpine[newIdx];
        let oldIdx = oldSpine.indexOf(href, searchFrom);
        if (oldIdx === -1) oldIdx = oldSpine.indexOf(href);
        if (oldIdx !== -1 && !spineToPage.has(oldIdx)) {
            spineToPage.set(oldIdx, newIdx);
            kept.push(oldIdx);
            searchFrom = oldIdx + 1;
        }
    }
    if (!kept.length) return null;
    kept.sort((a, b) => a - b);
    return (oldIdx) => {
        if (!Number.isInteger(oldIdx) || oldIdx < 0) return 0;
        if (spineToPage.has(oldIdx)) return spineToPage.get(oldIdx);
        for (const k of kept) {
            if (k >= oldIdx) return spineToPage.get(k);
        }
        return spineToPage.get(kept[kept.length - 1]);
    };
}

// Replaces the peeked pages with the full book. True when a page on screen changed.
function commitFullBook(full, item) {
    const oldPages = state.currentPages || [];
    const oldSpine = state.metadata?.spine;
    const newSpine = full.metadata?.spine;
    const viewIdx = state.viewPageIndex;

    let spreadIdxs = [viewIdx];
    try {
        if (isHorizontalMode() && wantsSpreadTwoPage()) {
            spreadIdxs = getActiveSpreadPages(viewIdx);
        }
    } catch (e) {}

    const remapIdx = buildCompactionRemap(oldSpine, newSpine);

    if (oldPages.length !== full.pages.length) {
        clearChapterModelCache(item?.id ?? null);
    }
    state.currentPages = full.pages;
    if (Array.isArray(full.toc_map)) {
        state.tocMap = full.toc_map;
        bumpTocVersion();
    }
    if (full.metadata) {
        // Empty-page compaction can shift the spine; page indexes follow it.
        state.metadata = full.metadata;
        setFootnotes(full.metadata.footnotes, full.metadata.spine);
    }
    if (full.bookType && !item.bookType) item.bookType = full.bookType;
    resolveBookLanguage(full, item);
    setRamIndexReady(true);
    indexDocument(state.currentPages);
    const last = full.pages.length - 1;
    const clampIdx = (idx) => (Number.isInteger(idx) && idx >= 0 ? Math.min(idx, last) : 0);
    const mapPageIdx = (idx) => clampIdx(remapIdx ? remapIdx(idx) : idx);
    state.viewPageIndex = mapPageIdx(viewIdx);
    state.readingPageIndex = mapPageIdx(state.readingPageIndex);
    if (item && item === state.currentDoc && typeof item.currentPage === "number") {
        const prevItemPage = item.currentPage;
        const mappedItemPage = mapPageIdx(prevItemPage);
        item.currentPage = mappedItemPage;
        if (mappedItemPage !== prevItemPage) {
            remapSavedProgressPage(String(item.id), prevItemPage, mappedItemPage);
        }
    }
    if (item && item === state.currentDoc && item.camera && Number.isInteger(item.camera.pageIndex)) {
        const prevCamPage = item.camera.pageIndex;
        const mappedCamPage = mapPageIdx(prevCamPage);
        item.camera.pageIndex = mappedCamPage;
        if (mappedCamPage !== prevCamPage) {
            remapSavedCameraPage(String(item.id), prevCamPage, mappedCamPage);
        }
    }
    renderTOC();
    return state.viewPageIndex !== viewIdx ||
        oldPages.length !== full.pages.length ||
        spreadIdxs.some((idx) => !oldPages[idx] || oldPages[idx] !== full.pages[mapPageIdx(idx)]);
}

function resolveBookLanguage(data, item) {
    const stored = normalizeBcp47(data?.language || item?.language);
    if (stored) {
        state.bookLanguage = stored;
        if (item && item.language !== stored) persistBookLanguage(stored);
        return;
    }
    let found = null;
    const pages = state.currentPages || [];
    for (const page of pages.slice(0, 8)) {
        found = langFromHtmlMarkup(page);
        if (found) break;
    }
    if (!found) {
        const sample = pages.slice(0, 3).map((page) => String(page || "").replace(/<[^>]+>/g, " ")).join(" ");
        found = guessLangFromText(sample);
    }
    state.bookLanguage = found || null;
    if (found) persistBookLanguage(found);
}

async function persistBookLanguage(lang) {
    if (!state.currentDoc || !lang) return;
    state.currentDoc.language = lang;
    if (hasBookPath(state.currentDoc)) return;
    try {
        await fetchJSON("/api/library", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(state.currentDoc),
        });
    } catch (e) {}
}

export function clearActiveSentenceHighlights() {
    const textContent = document.getElementById("textContent");
    if (!textContent) return;
    textContent.querySelectorAll(".active-sentence").forEach((el) => {
        el.classList.remove("active-sentence");
    });
}

export async function ensureChapterModel(pageIndex, { requireLoaded = false } = {}) {
    if (!state.currentPages) return null;
    if (!state.currentPages[pageIndex] && hasBookPath(state.currentDoc)) {
        const loaded = await ensurePeekedPage(pageIndex);
        if (!loaded && requireLoaded) {
            throw new Error(`Reader chapter ${pageIndex + 1} could not be loaded. Retry to continue.`);
        }
    }
    return getChapterModel(pageIndex);
}

export async function getReaderSpeechPage(pageIndex, { requireLoaded = false } = {}) {
    const doc = state.currentDoc;
    const model = await ensureChapterModel(pageIndex, { requireLoaded });
    if (doc !== state.currentDoc) throw new Error("Book changed while mapping audio.");
    if (!model || !model.elements.length || !model.ttsValues.length) return null;
    return { elements: model.elements, sentences: model.ttsValues, units: model.units, model };
}

export function getReaderPageContent(pageIndex = state.readingPageIndex) {
    const model = getChapterModel(pageIndex);
    if (!model || !model.elements.length) return null;
    return model;
}

export function getCurrentReaderElement() {
    const page = getReaderPageContent();
    const element = page?.elements?.[state.currentSentenceIndex];
    if (!element) return null;
    if (state.readingSentences?.[state.currentSentenceIndex] !== page.ttsValues[state.currentSentenceIndex]) {
        return null;
    }
    return element;
}

export function getSyncPageContent() {
    if (syncState.book !== "ready") return null;
    const page = getReaderPageContent();
    if (!page || page.elements.length !== state.readingSentences?.length || !getCurrentReaderElement()) return null;
    if (!page.chapters) page.chapters = readerChapterScopes(page.elements, page.pageIndex);
    if (!page.payload) {
        page.payload = {
            book_id: String(page.bookId),
            page_index: page.pageIndex,
            page_revision: page.revision,
            html: page.html,
            units: page.units.map((u) => ({ index: u.index, kind: u.kind, figure: u.figure })),
            chapters: page.chapters,
        };
    }
    return page.payload;
}

export async function getSentencesForPage(pageIndex, { requireLoaded = false } = {}) {
    const model = await ensureChapterModel(pageIndex, { requireLoaded });
    return model ? [...model.ttsValues] : [];
}

export function scrollToCharOffsetInView(pageIndex, charOffsetInPage, pageChars = 0) {
    if (!Number.isInteger(pageIndex) || pageIndex < 0 || charOffsetInPage <= 0) return;
    const model = getChapterModel(pageIndex);
    if (!model || !model.units.length) return;
    const unitIdx = findUnitIndexForCharOffset(model, charOffsetInPage, pageChars);
    const targetEl = getPaintedUnitElement(pageIndex, unitIdx);
    if (!targetEl) return;
    const seq = getRenderSeq();
    requestAnimationFrame(() => {
        if (getRenderSeq() !== seq) return;
        alignElementToReaderTop(targetEl);
        updateProgressDisplay();
        updateActiveTOC();
    });
}

function ensureReaderClickDelegation(textContent) {
    if (!textContent || textContent.dataset.lrClickDelegated === "1") return;
    textContent.dataset.lrClickDelegated = "1";
    textContent.addEventListener("click", (e) => {
        if (e.defaultPrevented) return;
        const target = e.target instanceof Element ? e.target : e.target?.parentElement;
        if (!target) return;
        if (target.closest('a.external-link, a.epub-noteref, a.epub-backlink, .epub-footnote, a[epub\\:type~="noteref"], a[role~="doc-noteref"], a[epub\\:type~="backlink"], a[role~="doc-backlink"]')) {
            return;
        }
        const unitEl = target.closest(".sentence[data-unit-idx]");
        if (!unitEl || !textContent.contains(unitEl)) return;

        const slotPageIndex = Number(unitEl.dataset.pageIndex ?? state.viewPageIndex);
        const slotLocalIndex = Number(unitEl.dataset.unitIdx);
        if (!Number.isInteger(slotPageIndex) || !Number.isInteger(slotLocalIndex) || slotLocalIndex < 0) return;

        e.stopPropagation();

        const isImg = target.tagName.toLowerCase() === "img" &&
            target.classList.contains("epub-image") &&
            !target.closest("s");

        const triggerJump = async () => {
            if (syncState.managed || isSyncActive()) {
                window.dispatchEvent(new CustomEvent("jump-to-sentence", {
                    detail: { page_index: slotPageIndex, sentence_index: slotLocalIndex },
                }));
                return;
            }
            if (slotPageIndex !== state.viewPageIndex) {
                const slotModel = await ensureChapterModel(slotPageIndex);
                const slotSentences = slotModel ? [...slotModel.ttsValues] : [];
                state.viewPageIndex = slotPageIndex;
                state.viewSentences = [...slotSentences];
                state.readingPageIndex = slotPageIndex;
                state.readingSentences = slotSentences;
                state.sentenceElements = Array.from(
                    textContent.querySelectorAll(`.sentence[data-page-index="${slotPageIndex}"]`)
                );
                state.autoScrollEnabled = true;
                window.dispatchEvent(new CustomEvent("jump-to-sentence", { detail: slotLocalIndex }));
                return;
            }
            state.readingPageIndex = slotPageIndex;
            state.readingSentences = [...state.viewSentences];
            state.autoScrollEnabled = true;
            window.dispatchEvent(new CustomEvent("jump-to-sentence", { detail: slotLocalIndex }));
        };

        if (isImg) {
            if (e.detail === 1) window._imgClickTimer = setTimeout(triggerJump, 250);
            else if (e.detail === 2) clearTimeout(window._imgClickTimer);
        } else {
            void triggerJump();
        }
    });
}

function bindExternalLinks(textContent) {
    if (!textContent) return;
    textContent.querySelectorAll("a.external-link").forEach((link) => {
        link.classList.add(
            "text-sky-400",
            "hover:text-sky-300",
            "underline",
            "underline-offset-2",
            "decoration-sky-400/50",
            "hover:decoration-sky-300",
            "cursor-pointer",
            "transition-colors"
        );

        link.addEventListener("click", (e) => {
            e.preventDefault();
            e.stopPropagation();
            const url = link.getAttribute("href");
            if (!url) return;

            const ok = window.confirm(
                `Open external link in browser?\n\n${url}\n\nCaution: External links may be unsafe.`
            );
            if (!ok) return;

            if (window.pywebview && window.pywebview.api && window.pywebview.api.open_external) {
                window.pywebview.api.open_external(url);
            } else {
                window.open(url, "_blank", "noopener,noreferrer");
            }
        });
    });
}

// waitForLayout false resolves once the page's content is in, before it is laid out.
export async function renderPage({ waitForLayout = true, preserveSpread = false } = {}) {
    const textContent = document.getElementById("textContent");
    const scrollContainer = getReaderScroller();
    const currentSentencePreview = document.getElementById("currentSentencePreview");
    const seq = nextRenderSeq();
    const pageIdx = state.viewPageIndex;

    if (!state.currentPages) {
        if (textContent) textContent.innerHTML = '<div class="text-zinc-500 p-4">Error: Page not found</div>';
        return;
    }

    if (hasBookPath(state.currentDoc) && Number.isInteger(pageIdx) && pageIdx >= 0) {
        if (!state.currentPages[pageIdx] && textContent) {
            textContent.innerHTML = '<div class="text-zinc-500 p-4 animate-pulse">Loading page...</div>';
        }
        await ensureViewPagesReady(pageIdx);
        if (seq !== getRenderSeq()) return;
    }

    if (!state.currentPages[pageIdx]) {
        if (textContent) textContent.innerHTML = '<div class="text-zinc-500 p-4">Error: Page not found</div>';
        return;
    }

    if (state.viewPageIndex !== state.readingPageIndex) {
        state.autoScrollEnabled = false;
    }
    syncBackToReadingButton();

    const viewModel = await ensureChapterModel(pageIdx);
    if (seq !== getRenderSeq()) return;
    state.viewSentences = viewModel ? [...viewModel.ttsValues] : [];
    const pageText = state.currentPages[pageIdx];
    state.pageLanguage = langFromHtmlMarkup(pageText);
    const isReadingCurrentPage = state.viewPageIndex === state.readingPageIndex;
    const isOnSavedPage = state.currentDoc && state.readingPageIndex === (state.currentDoc.currentPage || 0);
    let renderedSpreadPages = [pageIdx];

    if (textContent) {
        ensureReaderClickDelegation(textContent);
        textContent.innerHTML = "";

        const spreadPages = (isHorizontalMode() && wantsSpreadTwoPage())
            ? getActiveSpreadPages(state.viewPageIndex)
            : [state.viewPageIndex];
        renderedSpreadPages = spreadPages;
        const hasMultiSlotSpread = spreadPages.length === 2;

        if (hasMultiSlotSpread) {
            const modelA = getChapterModel(spreadPages[0]);
            const modelB = getChapterModel(spreadPages[1]);
            const htmlA = modelA?.mode === "html" ? modelA.html : (state.currentPages[spreadPages[0]] || "");
            const htmlB = modelB?.mode === "html" ? modelB.html : (state.currentPages[spreadPages[1]] || "");
            textContent.innerHTML = `<div class="spread-slot spread-slot-left" data-page-index="${spreadPages[0]}">${htmlA}</div><div class="spread-slot spread-slot-right" data-page-index="${spreadPages[1]}">${htmlB}</div>`;

            if (spreadPages.includes(state.readingPageIndex) && state.currentDoc && isOnSavedPage) {
                const readingModel = getChapterModel(state.readingPageIndex);
                const saved = findSavedUnitIndex(readingModel, state.currentDoc);
                if (saved !== null) state.currentSentenceIndex = saved;
            }

            clearActiveSentenceHighlights();
            const activeSlotPage = spreadPages.includes(state.readingPageIndex)
                ? state.readingPageIndex
                : state.viewPageIndex;
            let activeSlotElements = [];
            textContent.querySelectorAll(".spread-slot").forEach((slot) => {
                const slotPageIdx = Number(slot.dataset.pageIndex);
                const slotUnits = Array.from(slot.querySelectorAll("[data-falco-unit]"));
                slotUnits.forEach((tag, localIdx) => {
                    tag.classList.add("sentence");
                    tag.dataset.pageIndex = String(slotPageIdx);
                    tag.dataset.unitIdx = String(localIdx);
                    if (slotPageIdx === state.readingPageIndex && localIdx === state.currentSentenceIndex) {
                        tag.classList.add("active-sentence");
                    }
                });
                if (slotPageIdx === activeSlotPage) activeSlotElements = slotUnits;
            });
            state.sentenceElements = activeSlotElements;
        } else if (viewModel?.mode === "html" && viewModel.units.length > 0) {
            const isolated = isHorizontalMode() && wantsSpreadTwoPage() && isStandaloneIllustrationPage(state.viewPageIndex);
            textContent.innerHTML = isolated
                ? `<div class="spread-slot spread-slot-isolated" data-page-index="${state.viewPageIndex}">${viewModel.html}</div>`
                : viewModel.html;

            if (isReadingCurrentPage && state.currentDoc && isOnSavedPage) {
                const saved = findSavedUnitIndex(viewModel, state.currentDoc);
                if (saved !== null) state.currentSentenceIndex = saved;
            }

            clearActiveSentenceHighlights();
            const painted = Array.from(textContent.querySelectorAll("[data-falco-unit]"));
            painted.forEach((tag, i) => {
                tag.classList.add("sentence");
                tag.dataset.pageIndex = String(pageIdx);
                tag.dataset.unitIdx = String(i);
                if (isReadingCurrentPage && i === state.currentSentenceIndex) {
                    tag.classList.add("active-sentence");
                }
            });
            state.sentenceElements = painted;
        } else {
            if (isReadingCurrentPage && state.currentDoc && isOnSavedPage && viewModel) {
                const saved = findSavedUnitIndex(viewModel, state.currentDoc);
                if (saved !== null) state.currentSentenceIndex = saved;
            }
            const fragment = document.createDocumentFragment();
            state.viewSentences.forEach((s, i) => {
                const span = document.createElement("span");
                span.className = `sentence ${(isReadingCurrentPage && i === state.currentSentenceIndex) ? "active-sentence" : ""}`;
                span.dataset.pageIndex = String(pageIdx);
                span.dataset.unitIdx = String(i);
                const hMatch = s.match(/\[(H[1-6])\](.*?)\[\/\1\]/);
                const imgMatch = s.match(/\[IMAGE_(\d+)\]/);

                const fallbackImgLoading = state.viewSentences.length === 1 ? "lazy" : "eager";
                if (hMatch) span.innerHTML = `<${hMatch[1].toLowerCase()} class="book-heading ${hMatch[1].toLowerCase()}">${hMatch[2]}</${hMatch[1].toLowerCase()}>`;
                else if (imgMatch) span.innerHTML = `<img src="/api/library/image/${state.currentDoc?.id}/${imgMatch[1]}" class="epub-image" onload="if(this.naturalWidth < 150 && this.naturalHeight < 150) { this.classList.add('epub-icon'); }" loading="${fallbackImgLoading}" alt="Illustration" />`;
                else if (s.includes("[SCENE_BREAK]")) span.innerHTML = `<div class="scene-break">♦ ♦ ♦</div>`;
                else {
                    if (s.includes("[DIM]")) span.innerHTML = s.replace(/\[DIM\](.*?)\[\/DIM\]/g, '<span class="dimmed-text">$1</span>');
                    else span.textContent = s;
                }
                fragment.appendChild(span);
            });
            textContent.appendChild(fragment);
            state.sentenceElements = Array.from(textContent.querySelectorAll(".sentence"));
        }
    }

    applyReaderTypography({ skipLayout: isHorizontalMode() });
    updateProgressDisplay();

    if (isHorizontalMode()) {
        const shouldResetSpread = !preserveSpread && (!isReadingCurrentPage || !state.autoScrollEnabled);
        const laidOut = layoutSpreads({ reset: shouldResetSpread }).then(() => {
            if (seq !== getRenderSeq()) return;
            const activeEl = document.querySelector("#textContent .active-sentence");
            if (activeEl && isReadingCurrentPage && state.autoScrollEnabled) {
                revealInSpread(activeEl);
            }
            updateActiveTOC();
            updateProgressDisplay();
            if (preserveSpread) {
                syncBackToReadingButton();
            } else {
                updateHorizontalSpreadFocus();
            }
        });
        if (waitForLayout) await laidOut;
    } else if (scrollContainer) {
        if (!isReadingCurrentPage) {
            scrollContainer.scrollTop = 0;
        } else if (state.autoScrollEnabled) {
            requestAnimationFrame(() => {
                if (seq !== getRenderSeq() || !state.autoScrollEnabled) return;
                setTimeout(() => {
                    if (seq !== getRenderSeq() || !state.autoScrollEnabled) return;
                    const activeEl = document.querySelector("#textContent .active-sentence");
                    if (activeEl) keepInFocus(activeEl, { behavior: "auto", force: true });
                    updateProgressDisplay();
                    updateActiveTOC();
                }, 20);
            });
        }
    }

    if (currentSentencePreview) {
        const readingModel = getChapterModel(state.readingPageIndex);
        const readingUnit = readingModel?.units?.[state.currentSentenceIndex] || null;
        if (readingUnit) {
            const { bType, displayChars } = resolveUnitSpeech(readingUnit, state.tocMap);
            setMonitorPreview(displayChars, { center: bType === "Img" || bType === "S" });
        }
    }

    setupPageImageLoading(textContent, { seq, onTocSync: updateActiveTOC });

    if (state.currentSearchQuery && typeof highlightSearchTerm === "function") {
        highlightSearchTerm(state.currentSearchQuery, state.searchMatchCase, state.searchWholeWord);
    }

    bindFootnoteElements(textContent);
    bindExternalLinks(textContent);

    document.dispatchEvent(
        new CustomEvent("lr-page-rendered", {
            detail: {
                docId: state.currentDoc?.id ? String(state.currentDoc.id) : null,
                pageIndex: pageIdx,
                spreadPages: renderedSpreadPages,
                seq,
                textContent,
            },
        })
    );

    try { updateActiveTOC(); } catch (e) { console.error("TOC Sync Error:", e); }
}

// Wire extracted submodules to library's page lifecycle without circular imports.
bindTocReaderHooks({ ensureViewPagesReady, renderPage });
bindFootnoteReaderHooks({ ensurePeekedPage, renderPage });
bindLocationReaderHooks({ ensureViewPagesReady, ensureChapterModel, renderPage });
bindCameraHooks({
    captureCameraAnchor,
    resolveAnchorToUnit,
    getPaintedUnitElement,
    findBlockElementInRoot,
    getChapterModel,
});
bindHorizontalCallbacks({
    onVerticalRealign: () => realignVerticalReadingFocus({ onTocSync: updateActiveTOC }),
    onSpreadChange: updateActiveTOC,
    onSpreadFocusChanged: () => scheduleCameraLog(),
    shouldSuppressFocusCheck: () => isCameraRestorePending() || isCameraJumping(),
});
