// @ts-check
import { state } from "./state.js";
import { fetchJSON } from "./api.js";
import { showToast, renderIcons } from "./ui.js";
import { getProgressMetrics } from "./progress.js";

/**
 * Library sidebar cards, KOReader-style shelf status menu (Reading / On hold / Finished),
 * and live card badge progress updates.
 */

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
 * @param {Record<string, any> | null | undefined} item
 * @returns {boolean}
 */
export function isPeekShelfBook(item) {
  if (!item || item.is_peek === false) return false;
  if (String(item.bookType || "").toLowerCase() === "pdf") return false;
  return Boolean(item.source_path || item.path || item.is_peek);
}

/**
 * @param {Record<string, any> | null | undefined} item
 * @returns {"reading" | "hold" | "finished"}
 */
export function peekShelfStatus(item) {
  if (!isPeekShelfBook(item)) return "reading";
  const raw = String(item?.shelf_status || "").toLowerCase().replace(/_/g, " ");
  if (raw === "hold" || raw === "on hold") return "hold";
  if (raw === "finished") return "finished";
  return "reading";
}

/**
 * @param {Record<string, any> | null | undefined} item
 * @returns {boolean}
 */
export function isLibrarySidebarBook(item) {
  if (!isPeekShelfBook(item)) return true;
  return peekShelfStatus(item) === "reading";
}

/**
 * @param {string} docId
 * @param {string} status
 * @returns {Promise<any>}
 */
export async function setBookShelfStatus(docId, status) {
  const res = await fetchJSON(`/api/books/${encodeURIComponent(docId)}/shelf-status`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status }),
  });
  const doc = /** @type {any} */ (state.currentDoc);
  if (doc?.id === docId) {
    doc.shelf_status = (res && res.shelf_status) || status || "reading";
  }
  await loadLibrary();
  return res;
}

/** @type {HTMLDivElement | null} */
let shelfMenuEl = null;
/** @type {string | null} */
let shelfMenuDocId = null;

export function hideShelfStatusMenu() {
  if (shelfMenuEl) shelfMenuEl.classList.add("hidden");
  shelfMenuDocId = null;
}

/**
 * @returns {HTMLDivElement}
 */
function ensureShelfStatusMenu() {
  if (shelfMenuEl) return shelfMenuEl;
  shelfMenuEl = document.createElement("div");
  shelfMenuEl.id = "lrShelfStatusMenu";
  shelfMenuEl.className =
    "hidden fixed z-[10050] min-w-[148px] py-1 bg-zinc-900 border border-zinc-700 rounded-md shadow-2xl text-xs text-zinc-200";
  shelfMenuEl.innerHTML = `
    <button type="button" data-shelf="reading" class="w-full text-left px-3 py-1.5 hover:bg-zinc-800">Reading</button>
    <button type="button" data-shelf="hold" class="w-full text-left px-3 py-1.5 hover:bg-zinc-800">On hold</button>
    <button type="button" data-shelf="finished" class="w-full text-left px-3 py-1.5 hover:bg-zinc-800">Finished</button>
  `;
  document.body.appendChild(shelfMenuEl);
  shelfMenuEl.addEventListener("click", async (e) => {
    const target = e.target instanceof Element ? e.target : null;
    const btn = target?.closest("[data-shelf]");
    if (!btn || !shelfMenuDocId) return;
    const status = btn.getAttribute("data-shelf") || "reading";
    const id = shelfMenuDocId;
    hideShelfStatusMenu();
    try {
      await setBookShelfStatus(id, status);
    } catch (err) {
      console.error(err);
      showToast("Failed to update shelf status", "error");
    }
  });
  document.addEventListener("pointerdown", (e) => {
    const target = e.target instanceof Node ? e.target : null;
    if (shelfMenuEl && target && !shelfMenuEl.contains(target)) hideShelfStatusMenu();
  });
  window.addEventListener("blur", hideShelfStatusMenu);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") hideShelfStatusMenu();
  });
  return shelfMenuEl;
}

/**
 * @param {MouseEvent} ev
 * @param {Record<string, any> | null | undefined} item
 * @returns {boolean}
 */
export function openShelfStatusMenu(ev, item) {
  if (!item?.id || !isPeekShelfBook(item)) return false;
  ev.preventDefault();
  ev.stopPropagation();
  const menu = ensureShelfStatusMenu();
  shelfMenuDocId = String(item.id);
  const current = peekShelfStatus(item);
  menu.querySelectorAll("[data-shelf]").forEach((btn) => {
    const active = btn.getAttribute("data-shelf") === current;
    btn.classList.toggle("bg-zinc-800", active);
    btn.classList.toggle("text-blue-400", active);
  });
  menu.classList.remove("hidden");
  const pad = 8;
  const w = 148;
  const h = 108;
  const x = Math.min(Math.max(pad, ev.clientX), window.innerWidth - w - pad);
  const y = Math.min(Math.max(pad, ev.clientY), window.innerHeight - h - pad);
  menu.style.left = `${x}px`;
  menu.style.top = `${y}px`;
  return true;
}

/**
 * @param {Record<string, any> | null | undefined} item
 * @param {{ currentPage?: number, totalPages?: number, percent?: number } | null} [cachedMetrics=null]
 * @returns {{ current: number, total: number, percent: number }}
 */
export function resolveLibraryProgress(item, cachedMetrics = null) {
  if (!item) return { current: 0, total: 1, percent: 0 };
  const doc = /** @type {any} */ (state.currentDoc);
  if (doc?.id === item.id) {
    const metrics = cachedMetrics || getProgressMetrics({ target: "reading" });
    const total = Math.max(1, metrics.totalPages || item.totalPages || 1);
    return {
      current: metrics.currentPage || 0,
      total,
      percent: Math.round(metrics.percent || 0),
    };
  }

  const total = Math.max(1, Number(item.total_pages) || Number(item.totalPages) || 1);
  const hasLogged =
    item.current_page != null ||
    Number(item.progress_percent) > 0 ||
    Number(item.currentPage) > 0 ||
    Number(item.lastSentenceIndex) > 0;
  const current =
    item.current_page != null
      ? Number(item.current_page)
      : hasLogged
        ? Number(item.currentPage || 0) + 1
        : 0;
  const percent = hasLogged
    ? item.progress_percent != null
      ? Math.round(Number(item.progress_percent))
      : Math.round((current / total) * 100)
    : 0;
  return { current, total, percent };
}

/**
 * @param {Element} root
 * @param {Record<string, any>} item
 * @param {{ currentPage?: number, totalPages?: number, percent?: number } | null} [cachedMetrics=null]
 */
function paintCardBadge(root, item, cachedMetrics = null) {
  const { current, total, percent } = resolveLibraryProgress(item, cachedMetrics);
  const frac = root.querySelector(".card-badge-fraction");
  const pct = root.querySelector(".card-badge-percent");
  if (frac) frac.textContent = `${current}/${total} p.`;
  if (pct) pct.textContent = `${percent}%`;
}

/**
 * @param {Record<string, any>} item
 * @returns {HTMLDivElement}
 */
export function renderLibraryCard(item) {
  const doc = /** @type {any} */ (state.currentDoc);
  const isSelected = doc?.id === item.id;
  const { current, total, percent } = resolveLibraryProgress(item);
  const div = document.createElement("div");
  div.dataset.docId = String(item.id);
  div.dataset.id = String(item.id);
  div.dataset.action = "select-doc";
  div.title = String(item.fileName || "");
  const extracted = !isPeekShelfBook(item);
  div.className = `group select-none p-3 rounded-xl cursor-pointer border transition-all ${
    isSelected
      ? "bg-blue-600/10 border-blue-600/50 text-blue-400 hover:bg-blue-600/15"
      : "bg-zinc-900/50 border-zinc-800 text-zinc-400 hover:border-zinc-700 hover:bg-zinc-800/40"
  }${extracted ? " opacity-70" : ""}`;
  div.innerHTML = `
                <div class="flex items-start justify-between gap-2">
                    <div class="flex items-start gap-3 flex-1 min-w-0" data-action="select-doc" data-id="${escapeHtml(item.id)}">
                        <i data-lucide="file" class="w-4 h-4 mt-0.5 shrink-0"></i>
                        <div class="flex-1 min-w-0">
                            <p class="text-xs font-bold leading-tight truncate">${escapeHtml(item.fileName)}</p>
                            <p class="card-badge text-[10px] opacity-60 mt-1">
                              <span class="card-badge-fraction">${current}/${total} p.</span>
                              <span class="card-badge-sep">•</span>
                              <span class="card-badge-percent">${percent}%</span>
                            </p>
                        </div>
                    </div>
                    <button data-action="delete-doc" data-id="${escapeHtml(item.id)}" title="Delete book" class="p-1.5 hover:bg-red-500/20 hover:text-red-500 rounded-md transition-colors opacity-0 group-hover:opacity-100 shrink-0 relative z-10">
                        <i data-lucide="x" class="w-3.5 h-3.5"></i>
                    </button>
                </div>`;
  div.addEventListener("contextmenu", (e) => {
    const target = e.target instanceof Element ? e.target : null;
    if (target?.closest('[data-action="delete-doc"]')) return;
    e.preventDefault();
    openShelfStatusMenu(e, item);
  });
  return div;
}

/**
 * @param {Event} e
 */
function refreshOpenBookBadge(e) {
  const doc = /** @type {any} */ (state.currentDoc);
  if (!doc?.id) return;
  const card = document.querySelector(`[data-doc-id="${doc.id}"]`);
  const detail = /** @type {CustomEvent} */ (e)?.detail;
  if (card) paintCardBadge(card, doc, detail?.readingMetrics || null);
}

if (typeof document !== "undefined") {
  document.addEventListener("lr-progress-updated", refreshOpenBookBadge);
}

export async function loadLibrary() {
  const libraryPanel = document.getElementById("libraryPanel");
  if (!libraryPanel) return;
  try {
    const items = await fetchJSON(`/api/library?t=${Date.now()}`);
    libraryPanel.innerHTML = "";
    if (!Array.isArray(items) || items.length === 0) {
      libraryPanel.innerHTML = '<div class="p-4 text-xs text-zinc-500 italic">Library is empty. Upload a PDF to start.</div>';
      document.dispatchEvent(new CustomEvent("lr-library-change"));
      return;
    }
    const visible = items.filter(isLibrarySidebarBook);
    if (visible.length === 0) {
      libraryPanel.innerHTML = '<div class="p-4 text-xs text-zinc-500 italic">No books currently reading.</div>';
      document.dispatchEvent(new CustomEvent("lr-library-change"));
      return;
    }
    const fragment = document.createDocumentFragment();
    visible
      .sort((a, b) => (b.lastAccessed || 0) - (a.lastAccessed || 0))
      .forEach((item) => {
        fragment.appendChild(renderLibraryCard(item));
      });
    libraryPanel.appendChild(fragment);
    renderIcons();
    document.dispatchEvent(new CustomEvent("lr-library-change"));
  } catch (e) {
    libraryPanel.innerHTML = '<div class="p-4 text-xs text-red-500 italic">Failed to load library.</div>';
  }
}
