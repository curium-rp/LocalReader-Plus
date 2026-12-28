import { fetchJSON } from "./api.js";
import { showToast, renderIcons } from "./ui.js";
import { selectDocument, beginBookOpen, loadLibrary, peekShelfStatus } from "./library.js";

// ==================== LOGIC, STATE & API ====================

// --- Constants ---
const FOLDER_REFRESH_COOLDOWN_MS = 60_000;
const COL_STORAGE_KEY = "lr-fe-col-widths-v3";
const HANDLE_W = 5;
const COL_MIN = { name: 80, library: 60, type: 48, size: 48, status: 56 };
const COL_DEFAULT = { name: 280, library: 140, type: 88, size: 80, status: 88 };

// --- Module State ---
let allTreesData = null; // { active_id, paths, trees, total_books, flat_list }
let currentPath = "";
let historyStack = [];
let historyIndex = -1;
let currentViewMode = "details"; // 'details' (list) by default!
let activeFilterQuery = "";
let contentView = "directory"; // The latest search or folder action chooses the visible view.
let libraryCache = new Map(); // normalized path key -> book object
let expandedFolders = new Set();
let expandedRoots = new Set();
let envWorkingPaths = [];
let envSelectedIndex = -1;
let envSaving = false;
let envDiskMutated = false;
let sortKey = "name";
let sortDir = "asc";
const folderRefreshTimes = new Map(); // Successful refreshes in this running session only.
const treeRefreshTimes = new Map();
const pendingShelfPaths = new Set(); // In-flight add/open requests keyed by normalized path.
let folderRefreshTimer = null;
let folderRefreshTask = null;
let treeRefreshTask = null;
let pendingFolderRefresh = null;
let folderRefreshError = null;
let explorerOpenRevision = 0;
let treeLoadRevision = 0;
let colWidths = loadColWidths();

// --- Path & Formatting Helpers ---
function normalizePathKey(rawPath) {
  const trimmed = String(rawPath ?? "").trim();
  if (!trimmed) return "";
  const isWindowsPath = /^[a-zA-Z]:[\\/]/.test(trimmed) || trimmed.includes("\\");
  if (isWindowsPath) {
    let norm = trimmed.replace(/\//g, "\\").replace(/\\+$/, "");
    if (/^[a-zA-Z]:$/.test(norm)) norm += "\\";
    return norm.toLowerCase();
  }
  if (trimmed === "/") return "/";
  return trimmed.replace(/\/+$/, "");
}

function extractPathName(rawPath) {
  const trimmed = String(rawPath ?? "").trim();
  if (!trimmed) return "Folder";
  if (/^[a-zA-Z]:[\\/]?$/.test(trimmed)) return trimmed;
  if (trimmed === "/") return "/";
  const parts = trimmed.replace(/\\/g, "/").split("/").filter(Boolean);
  return parts[parts.length - 1] || trimmed;
}

function escapeHtml(str) {
  return String(str ?? "").replace(/[&<>'"]/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    "'": "&#39;",
    '"': "&quot;",
  }[ch] || ch));
}

function itemType(item, isFolder) {
  if (isFolder) return "File folder";
  return "EPUB";
}

function getCachedBook(epubPath) {
  const key = normalizePathKey(epubPath);
  if (key && libraryCache.has(key)) return libraryCache.get(key);
  return null;
}

function shelfStatusLabel(item) {
  const book = getCachedBook(item.path);
  if (!book) return "Add";
  const s = peekShelfStatus(book);
  if (s === "hold" || s === "on hold") return "on hold";
  if (s === "finished") return "finished";
  return "reading";
}

function statusLabelClass(label) {
  if (label === "Add") return "text-blue-400 hover:text-blue-300";
  return "text-emerald-400 hover:text-emerald-300";
}

function itemStatus(item, isFolder) {
  if (isFolder) return "";
  return shelfStatusLabel(item);
}

function sortExplorerItems(items, asFolders) {
  const mul = sortDir === "desc" ? -1 : 1;
  return [...items].sort((a, b) => {
    let av;
    let bv;
    if (sortKey === "size") {
      av = a.size_bytes || 0;
      bv = b.size_bytes || 0;
      if (av !== bv) return (av - bv) * mul;
    } else if (sortKey === "library") {
      av = (a.root_name || "").toLowerCase();
      bv = (b.root_name || "").toLowerCase();
    } else if (sortKey === "type") {
      av = itemType(a, asFolders).toLowerCase();
      bv = itemType(b, asFolders).toLowerCase();
    } else if (sortKey === "status") {
      av = itemStatus(a, asFolders).toLowerCase();
      bv = itemStatus(b, asFolders).toLowerCase();
    } else {
      av = (a.name || a.title || "").toLowerCase();
      bv = (b.name || b.title || "").toLowerCase();
    }
    if (typeof av === "string") {
      const cmp = av.localeCompare(bv, undefined, { numeric: true, sensitivity: "base" });
      if (cmp !== 0) return cmp * mul;
    }
    return (a.name || "").localeCompare(b.name || "", undefined, { numeric: true, sensitivity: "base" });
  });
}

function sortIndicator(key) {
  if (sortKey !== key) return "";
  return sortDir === "asc" ? " ▲" : " ▼";
}

// --- Column Width Persistence Logic ---
function loadColWidths() {
  try {
    const parsed = JSON.parse(localStorage.getItem(COL_STORAGE_KEY) || "null");
    if (!parsed || typeof parsed !== "object") return { ...COL_DEFAULT };
    return {
      name: Math.max(COL_MIN.name, Number(parsed.name) || COL_DEFAULT.name),
      library: Math.max(COL_MIN.library, Number(parsed.library) || COL_DEFAULT.library),
      type: Math.max(COL_MIN.type, Number(parsed.type) || COL_DEFAULT.type),
      size: Math.max(COL_MIN.size, Number(parsed.size) || COL_DEFAULT.size),
      status: Math.max(COL_MIN.status, Number(parsed.status) || COL_DEFAULT.status),
    };
  } catch {
    return { ...COL_DEFAULT };
  }
}

async function syncColWidthsFromStorage() {
  try {
    const data = await fetchJSON("/api/explorer/columepx");
    if (data && data.files_ui && typeof data.files_ui === "object") {
      const parsed = data.files_ui;
      colWidths = {
        name: Math.max(COL_MIN.name, Number(parsed.name) || COL_DEFAULT.name),
        library: Math.max(COL_MIN.library, Number(parsed.library) || COL_DEFAULT.library),
        type: Math.max(COL_MIN.type, Number(parsed.type) || COL_DEFAULT.type),
        size: Math.max(COL_MIN.size, Number(parsed.size) || COL_DEFAULT.size),
        status: Math.max(COL_MIN.status, Number(parsed.status) || COL_DEFAULT.status),
      };
      applyDetailsColWidths();
    }
  } catch {
    /* ignore network failure */
  }
}

function saveColWidths() {
  try {
    localStorage.setItem(COL_STORAGE_KEY, JSON.stringify(colWidths));
  } catch {
    /* ignore quota / private mode */
  }
  fetchJSON("/api/explorer/columepx", {
    method: "POST",
    body: JSON.stringify({ view: "files_ui", widths: colWidths }),
  }).catch(() => {});
}

function detailsColTemplate() {
  return `${colWidths.name}px ${HANDLE_W}px ${colWidths.library}px ${HANDLE_W}px ${colWidths.type}px ${HANDLE_W}px ${colWidths.size}px ${HANDLE_W}px ${colWidths.status}px`;
}

function detailsRowMinWidth() {
  return colWidths.name + colWidths.library + colWidths.type + colWidths.size + colWidths.status + HANDLE_W * 4;
}

// --- Tree Stamping & Single-Pass Lookup ---
function stampTreeNodes(node, pathId, rootName) {
  if (!node || typeof node !== "object") return;
  const pid = String(pathId ?? "");
  const rname = rootName || node.root_name || "";
  node.path_id = pid;
  node.root_name = rname;
  if (node.is_dir !== false) {
    node.is_dir = true;
    if (!node.type) node.type = "File folder";
  }
  for (const sub of node.subfolders || []) {
    stampTreeNodes(sub, pid, rname);
  }
  for (const book of node.files || []) {
    if (!book || typeof book !== "object") continue;
    book.path_id = pid;
    book.root_name = rname;
    book.is_dir = false;
    if (!book.type) book.type = "EPUB";
  }
}

function stampRootTree(root) {
  if (!root || typeof root !== "object") return;
  const pid = String(root.id ?? "");
  const rname = root.name || root.root_name || extractPathName(root.path);
  if (root.tree) stampTreeNodes(root.tree, pid, rname);
  if (Array.isArray(root.flat_list)) {
    root.flat_list = root.flat_list.map((book) => ({
      ...book,
      path_id: pid,
      root_name: rname,
      is_dir: false,
      type: book.type || "EPUB",
    }));
  }
}

function findNodePathInTree(node, targetKey, ancestors = []) {
  if (!node) return null;
  const trail = [...ancestors, node];
  if (normalizePathKey(node.path) === targetKey) {
    return { node, ancestors: trail };
  }
  for (const sub of node.subfolders || []) {
    const found = findNodePathInTree(sub, targetKey, trail);
    if (found) return found;
  }
  return null;
}

/**
 * Single-pass search across all loaded trees returning { root, node, ancestors }.
 */
function findNodeWithAncestors(targetPath) {
  if (!allTreesData || !Array.isArray(allTreesData.trees) || !targetPath) return null;
  const targetKey = normalizePathKey(targetPath);
  if (!targetKey) return null;
  for (const root of allTreesData.trees) {
    if (root.tree) {
      const found = findNodePathInTree(root.tree, targetKey);
      if (found) {
        return { root, node: found.node, ancestors: found.ancestors };
      }
    } else if (normalizePathKey(root.path) === targetKey) {
      const fallbackNode = {
        name: root.name,
        path: root.path,
        is_dir: true,
        subfolders: [],
        files: [],
        book_count: root.total_books || 0,
      };
      return { root, node: fallbackNode, ancestors: [fallbackNode] };
    }
  }
  return null;
}

/**
 * Searches across all loaded trees to find the node and its owning root.
 */
function findNodeAcrossTrees(targetPath) {
  const found = findNodeWithAncestors(targetPath);
  return found ? { node: found.node, root: found.root } : null;
}

// --- Library Cache Sync ---
/**
 * Sync the local cache of library books to know which EPUBs are already in the shelf.
 */
async function syncLibraryCache() {
  try {
    const items = await fetchJSON(`/api/library?t=${Date.now()}`);
    libraryCache.clear();
    if (Array.isArray(items)) {
      items.forEach((item) => {
        const srcKey = normalizePathKey(item.source_path);
        if (srcKey) libraryCache.set(srcKey, item);
        const pathKey = normalizePathKey(item.path);
        if (pathKey) libraryCache.set(pathKey, item);
      });
    }
  } catch (e) {
    console.warn("[files_UI] Failed to sync library cache:", e);
  }
}

// --- Refresh & Sync Coordinator ---
function folderRefreshKey(request) {
  return JSON.stringify([request.cacheSession, request.id, request.rootPath, request.path]);
}

function treeRefreshKey(request) {
  return JSON.stringify([request.cacheSession, request.id, request.rootPath]);
}

function pruneRemovedPathState(validIdSet) {
  for (const id of [...expandedRoots]) {
    if (!validIdSet.has(String(id))) expandedRoots.delete(id);
  }
  for (const key of [...folderRefreshTimes.keys()]) {
    try {
      const parsed = JSON.parse(key);
      if (!validIdSet.has(String(parsed[1]))) folderRefreshTimes.delete(key);
    } catch {
      folderRefreshTimes.delete(key);
    }
  }
  for (const key of [...treeRefreshTimes.keys()]) {
    try {
      const parsed = JSON.parse(key);
      if (!validIdSet.has(String(parsed[1]))) treeRefreshTimes.delete(key);
    } catch {
      treeRefreshTimes.delete(key);
    }
  }
}

function rebuildTreeTotals() {
  if (!allTreesData) return;
  allTreesData.total_books = 0;
  allTreesData.flat_list = [];
  for (const root of allTreesData.trees || []) {
    allTreesData.total_books += Number(root.total_books) || 0;
    for (const book of root.flat_list || []) {
      allTreesData.flat_list.push({ ...book, path_id: String(root.id), root_name: root.name });
    }
  }
}

function cancelScheduledFolderRefresh() {
  clearTimeout(folderRefreshTimer);
  folderRefreshTimer = null;
  pendingFolderRefresh = null;
}

function scheduleFolderRefresh() {
  cancelScheduledFolderRefresh();
  if (!isFilesUIOpen() || (contentView === "search" && activeFilterQuery)) return;
  folderRefreshTimer = setTimeout(() => {
    folderRefreshTimer = null;
    requestFolderRefresh();
  }, 250);
}

function requestFolderRefresh(force = false) {
  clearTimeout(folderRefreshTimer);
  folderRefreshTimer = null;
  if (!isFilesUIOpen()) return;
  const info = findNodeAcrossTrees(currentPath);
  if (!info || !info.root?.id) return;
  const request = {
    id: String(info.root.id),
    rootPath: info.root.path,
    path: currentPath,
    cacheSession: info.root.cache_session,
    force,
  };
  const lastRefresh = Math.max(
    folderRefreshTimes.get(folderRefreshKey(request)) ?? -Infinity,
    treeRefreshTimes.get(treeRefreshKey(request)) ?? -Infinity
  );
  if (!force && performance.now() - lastRefresh < FOLDER_REFRESH_COOLDOWN_MS) return;
  if (treeRefreshTask) {
    pendingFolderRefresh = request;
    updateFolderRefreshUI();
    return;
  }
  if (folderRefreshTask) {
    if (
      folderRefreshTask.id !== request.id ||
      folderRefreshTask.path !== request.path ||
      folderRefreshTask.rootPath !== request.rootPath ||
      folderRefreshTask.cacheSession !== request.cacheSession
    ) {
      pendingFolderRefresh = request;
      updateFolderRefreshUI();
    }
    return;
  }
  request.promise = runFolderRefresh(request);
}

function applyTreeRefresh(res, request) {
  if (!res?.data?.tree) throw new Error("Refresh returned no tree");
  const root = allTreesData?.trees?.find(
    (item) => String(item.id) === request.id && normalizePathKey(item.path) === normalizePathKey(request.rootPath)
  );
  const sameSession = root?.cache_session === res.data.cache_session;
  if (
    !root ||
    !(sameSession
      ? Number(res.data.revision || 0) >= Number(root.revision || 0)
      : root.cache_session === request.cacheSession)
  ) {
    return null;
  }
  Object.assign(root, {
    tree: res.data.tree,
    flat_list: res.data.flat_list || [],
    total_books: res.data.total_books || 0,
    revision: res.data.revision,
    cache_session: res.data.cache_session,
  });
  stampRootTree(root);
  allTreesData.last_scanned_at = Math.max(Number(allTreesData.last_scanned_at || 0), Number(res.last_scanned_at || 0));
  rebuildTreeTotals();
  if (!findNodeAcrossTrees(currentPath)) {
    currentPath = root.path;
    historyStack = [currentPath];
    historyIndex = 0;
  }
  return root;
}

function resumePendingFolderRefresh() {
  const next = pendingFolderRefresh;
  pendingFolderRefresh = null;
  updateFolderRefreshUI();
  if (
    next &&
    isFilesUIOpen() &&
    normalizePathKey(currentPath) === normalizePathKey(next.path) &&
    (next.force || contentView !== "search" || !activeFilterQuery)
  ) {
    requestFolderRefresh(next.force);
  }
}

async function runFolderRefresh(request) {
  folderRefreshTask = request;
  folderRefreshError = null;
  updateFolderRefreshUI();
  try {
    const res = await fetchJSON("/api/explorer/refresh-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: request.id, path: request.path }),
    });
    const root = applyTreeRefresh(res, request);
    if (root) {
      folderRefreshTimes.set(folderRefreshKey({ ...request, cacheSession: root.cache_session }), performance.now());
      // Keep the view chosen while this request was running, including search.
      if (isFilesUIOpen()) renderAll();
      if (request.force && isFilesUIOpen()) showToast("Folder refreshed", "success", 1200);
    }
  } catch (err) {
    folderRefreshError = { path: request.path, message: err.message };
    console.warn("[files_UI] Folder refresh failed:", err);
    if (request.force && isFilesUIOpen()) showToast("Folder refresh failed: " + err.message, "error");
  } finally {
    folderRefreshTask = null;
    resumePendingFolderRefresh();
  }
}

/**
 * Loads all registered trees from the backend.
 */
export async function reloadTree(notify = false) {
  const revision = ++treeLoadRevision;
  const startingSessions = new Map(
    (allTreesData?.trees || []).map((root) => [
      JSON.stringify([String(root.id), normalizePathKey(root.path)]),
      root.cache_session,
    ])
  );
  try {
    const res = await fetchJSON(`/api/explorer/trees?t=${Date.now()}`);
    if (revision !== treeLoadRevision) return;
    if (res && res.data) {
      // A delayed cache read must not replace a folder refresh that already finished.
      for (let index = 0; index < (res.data.trees || []).length; index++) {
        const root = res.data.trees[index];
        stampRootTree(root);
        const newer = allTreesData?.trees?.find(
          (item) => String(item.id) === String(root.id) && normalizePathKey(item.path) === normalizePathKey(root.path)
        );
        if (
          newer &&
          (newer.cache_session === root.cache_session
            ? Number(newer.revision || 0) > Number(root.revision || 0)
            : newer.cache_session !== startingSessions.get(JSON.stringify([String(root.id), normalizePathKey(root.path)])))
        ) {
          res.data.trees[index] = newer;
        }
      }
      res.data.last_scanned_at = Math.max(
        Number(res.data.last_scanned_at || 0),
        Number(allTreesData?.last_scanned_at || 0)
      );
      allTreesData = res.data;
      rebuildTreeTotals();

      // Initialize expanded state for roots based on master collapsed property
      if (Array.isArray(allTreesData.paths)) {
        const validIds = new Set(allTreesData.paths.map((p) => String(p.id)));
        pruneRemovedPathState(validIds);
        allTreesData.paths.forEach((p) => {
          const pid = String(p.id);
          if (!p.collapsed) {
            expandedRoots.add(pid);
          } else {
            expandedRoots.delete(pid);
          }
        });
      }

      // Default currentPath to first available tree root if empty or invalid
      if (!currentPath || !findNodeAcrossTrees(currentPath)) {
        const firstTree = allTreesData.trees?.find((t) => t.path);
        currentPath = firstTree ? firstTree.path : "";
        historyStack = currentPath ? [currentPath] : [];
        historyIndex = currentPath ? 0 : -1;
      }

      await syncLibraryCache();
      renderAll();
      if (notify) showToast("Trees refreshed", "info");
    } else {
      allTreesData = null;
      renderAll();
    }
  } catch (err) {
    console.error("[files_UI] Failed to load trees:", err);
    if (isFilesUIOpen()) showToast("Failed to load book folders: " + err.message, "error");
  }
}

// --- Navigation Logic ---
function navigateTo(path, recordHistory = true) {
  if (!path) return;
  const nextKey = normalizePathKey(path);
  const currKey = normalizePathKey(currentPath);
  const histKey = historyIndex >= 0 ? normalizePathKey(historyStack[historyIndex]) : "";
  if (recordHistory && (historyStack.length === 0 || (nextKey !== currKey && nextKey !== histKey))) {
    if (historyIndex < historyStack.length - 1) {
      historyStack = historyStack.slice(0, historyIndex + 1);
    }
    historyStack.push(path);
    historyIndex = historyStack.length - 1;
  }
  currentPath = path;
  contentView = "directory";

  // Auto-expand path ancestors in tree (single-pass lookup)
  const info = findNodeWithAncestors(path);
  if (info && info.root) {
    expandedRoots.add(String(info.root.id));
    for (const anc of info.ancestors) {
      if (anc?.path) expandedFolders.add(anc.path);
    }
  }

  renderAll();
  scheduleFolderRefresh();
}

function goBack() {
  if (historyIndex > 0) {
    historyIndex--;
    currentPath = historyStack[historyIndex];
    contentView = "directory";
    renderAll();
    scheduleFolderRefresh();
  }
}

function goForward() {
  if (historyIndex < historyStack.length - 1) {
    historyIndex++;
    currentPath = historyStack[historyIndex];
    contentView = "directory";
    renderAll();
    scheduleFolderRefresh();
  }
}

function goUp() {
  if (!currentPath) return;
  const info = findNodeWithAncestors(currentPath);
  if (!info || !info.ancestors || info.ancestors.length <= 1) return;
  const parentNode = info.ancestors[info.ancestors.length - 2];
  if (parentNode?.path) {
    navigateTo(parentNode.path);
  }
}

// --- API Actions ---
/**
 * Triggers the native OS folder picker via files_api.py.
 */
async function handlePickFolderNative() {
  try {
    showToast("Opening folder browser...", "info", 2000);
    const res = await fetchJSON("/api/explorer/pick-folder", { method: "POST" });
    if (res && res.path) {
      await scanAndLoadFolder(res.path);
    }
  } catch (err) {
    console.error("[files_UI] Native folder picker error:", err);
    showToast("Folder dialog error: " + err.message, "error");
  }
}

/**
 * Fallback prompt to manually paste or type a folder path.
 */
async function handlePromptFolderPath() {
  const input = window.prompt("Enter or paste book folder path:", currentPath || "");
  if (input && input.trim()) {
    await scanAndLoadFolder(input.trim());
  }
}

/**
 * Scans a given folder path via files_api.py, registers it, and renders multi-root tree.
 */
async function scanAndLoadFolder(folderPath, pathId = null) {
  cancelScheduledFolderRefresh();
  contentView = "directory";
  try {
    showToast("Scanning folder for EPUBs...", "info");
    const payload = { path: folderPath };
    if (pathId) payload.id = String(pathId);

    const res = await fetchJSON("/api/explorer/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    if (res) {
      if (res.all_trees) {
        ++treeLoadRevision;
        allTreesData = res.all_trees;
        for (const root of allTreesData.trees || []) stampRootTree(root);
        rebuildTreeTotals();
      } else {
        await reloadTree(false);
      }

      currentPath = res.data?.root_path || folderPath;
      historyStack = [currentPath];
      historyIndex = 0;
      if (res.id) expandedRoots.add(String(res.id));

      await syncLibraryCache();
      renderAll();
      showToast(`Scanned ${res.data?.total_books ?? 0} books in ${res.data?.root_name || "folder"}`, "success");
    }
  } catch (err) {
    console.error("[files_UI] Folder scan error:", err);
    showToast("Scan failed: " + err.message, "error");
  }
}

/**
 * Rescans one library path and its descendants without changing the visible view.
 */
async function handleRefreshRoot(pathId) {
  if (treeRefreshTask) return;
  const root = allTreesData?.trees?.find((item) => String(item.id) === String(pathId));
  if (!root) return;
  const request = { id: String(root.id), rootPath: root.path, name: root.name, cacheSession: root.cache_session };
  treeRefreshTask = request;
  cancelScheduledFolderRefresh();
  updateFolderRefreshUI();
  try {
    // Finish an ongoing shallow refresh before starting the full scan.
    await folderRefreshTask?.promise;
    if (
      !allTreesData?.trees?.some(
        (item) => String(item.id) === request.id && normalizePathKey(item.path) === normalizePathKey(request.rootPath)
      )
    ) {
      return;
    }
    const res = await fetchJSON(`/api/explorer/path/${encodeURIComponent(request.id)}/rescan`, { method: "POST" });
    const refreshed = applyTreeRefresh(res, request);
    if (refreshed) {
      treeRefreshTimes.set(treeRefreshKey({ ...request, cacheSession: refreshed.cache_session }), performance.now());
      folderRefreshError = null;
      if (isFilesUIOpen()) {
        renderAll();
        showToast(`Rescanned ${refreshed.name}: ${refreshed.total_books} books`, "success", 1800);
      }
    }
  } catch (err) {
    console.warn("[files_UI] Library path rescan failed:", err);
    if (isFilesUIOpen()) showToast("Library path rescan failed: " + err.message, "error");
  } finally {
    treeRefreshTask = null;
    resumePendingFolderRefresh();
  }
}

/**
 * Unregisters a root path from the library.
 */
async function handleDeleteRoot(pathId, rootName) {
  const confirmMsg = `Remove "${rootName}" from Book Explorer?\n\n(No files on your disk will be deleted)`;
  if (!window.confirm(confirmMsg)) return;

  cancelScheduledFolderRefresh();
  try {
    showToast(`Removing ${rootName}...`, "info", 1000);
    const res = await fetchJSON(`/api/explorer/path/${encodeURIComponent(pathId)}`, { method: "DELETE" });
    if (res && res.all_trees) {
      ++treeLoadRevision;
      allTreesData = res.all_trees;
      for (const root of allTreesData.trees || []) stampRootTree(root);
      rebuildTreeTotals();
      pruneRemovedPathState(new Set((allTreesData.trees || []).map((t) => String(t.id))));

      if (currentPath && !findNodeAcrossTrees(currentPath)) {
        currentPath = allTreesData.trees[0]?.path || "";
        historyStack = currentPath ? [currentPath] : [];
        historyIndex = currentPath ? 0 : -1;
      }

      await syncLibraryCache();
      renderAll();
      showToast(`Removed "${rootName}" from list`, "info");
    }
  } catch (err) {
    console.error("[files_UI] Delete path failed:", err);
    showToast("Failed to remove path: " + err.message, "error");
  }
}

/**
 * Opens a folder or file in the native operating system file explorer.
 */
async function handleOpenInOS(targetPath) {
  if (!targetPath) return;
  try {
    const res = await fetchJSON("/api/explorer/open-in-os", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: targetPath }),
    });
    if (res && res.status === "ok") {
      showToast("Opened in File Explorer", "info", 1200);
    }
  } catch (err) {
    console.warn("[files_UI] Open in OS failed:", err);
    showToast("Could not open in OS explorer: " + err.message, "error");
  }
}

/**
 * 1-Click adds book to shelf.
 */
async function handleAddBookToShelf(epubPath) {
  const key = normalizePathKey(epubPath);
  if (!key || pendingShelfPaths.has(key)) return;
  pendingShelfPaths.add(key);
  try {
    showToast("Adding book to shelf...", "info", 1500);
    const res = await fetchJSON("/api/explorer/add-to-shelf", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ epub_path: epubPath }),
    });

    if (res && res.book) {
      libraryCache.set(key, res.book);
      const srcKey = normalizePathKey(res.book.source_path);
      if (srcKey) libraryCache.set(srcKey, res.book);
      const pathKey = normalizePathKey(res.book.path);
      if (pathKey) libraryCache.set(pathKey, res.book);
      showToast("Added to library shelf!", "success");

      // loadLibrary() already dispatches lr-library-change
      await loadLibrary();

      // Refresh card badge
      renderActiveDirectory();
    }
  } catch (err) {
    console.error("[files_UI] Add to shelf failed:", err);
    showToast("Failed to add book: " + err.message, "error");
  } finally {
    pendingShelfPaths.delete(key);
  }
}

/**
 * Double click or Open button: adds to shelf and selects document to start reading immediately.
 */
async function handleOpenBookDirect(epubPath) {
  const key = normalizePathKey(epubPath);
  if (!key || pendingShelfPaths.has(key)) return;
  pendingShelfPaths.add(key);
  const request = beginBookOpen();
  try {
    let book = getCachedBook(epubPath);
    let wasNewlyAdded = false;
    if (!book) {
      showToast("Binding book to shelf...", "info", 1000);
      const res = await fetchJSON("/api/explorer/add-to-shelf", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ epub_path: epubPath }),
      });
      if (res && res.book) {
        book = res.book;
        wasNewlyAdded = true;
        libraryCache.set(key, book);
        const srcKey = normalizePathKey(book.source_path);
        if (srcKey) libraryCache.set(srcKey, book);
        const pathKey = normalizePathKey(book.path);
        if (pathKey) libraryCache.set(pathKey, book);
        // loadLibrary() already dispatches lr-library-change
        await loadLibrary();
      }
    }

    if (book) {
      closeFilesUI();
      if (typeof window !== "undefined" && typeof window.closeHistoryUI === "function") {
        window.closeHistoryUI();
      }
      if (!wasNewlyAdded && typeof window !== "undefined" && typeof window.selectDocById === "function") {
        await window.selectDocById(book.id, request);
      } else {
        await selectDocument(book, request);
      }
    }
  } catch (err) {
    console.error("[files_UI] Open book failed:", err);
    showToast("Failed to open book: " + err.message, "error");
  } finally {
    pendingShelfPaths.delete(key);
  }
}

// --- Path Management Working-List State & Save Logic ---
function handleEnvNew() {
  if (envSaving) return;
  envWorkingPaths.push({
    id: null,
    file: "",
    path: "",
    name: "New Folder",
    scanned_at: 0,
    total_books: 0,
    collapsed: false,
    originalPath: "",
    needsScan: true,
  });
  envSelectedIndex = envWorkingPaths.length - 1;
  renderEnvVarsList();
  handleEnvEdit();
}

async function handleEnvBrowse() {
  if (envSaving) return;
  try {
    showToast("Opening folder browser...", "info", 1500);
    const res = await fetchJSON("/api/explorer/pick-folder", { method: "POST" });
    if (res && res.path) {
      const selectedPath = res.path;
      const folderName = extractPathName(selectedPath);
      if (
        envSelectedIndex >= 0 &&
        envSelectedIndex < envWorkingPaths.length &&
        !envWorkingPaths[envSelectedIndex].path
      ) {
        const target = envWorkingPaths[envSelectedIndex];
        target.path = selectedPath;
        target.name = folderName;
        target.needsScan = !target.id || normalizePathKey(selectedPath) !== normalizePathKey(target.originalPath);
      } else {
        envWorkingPaths.push({
          id: null,
          file: "",
          path: selectedPath,
          name: folderName,
          scanned_at: 0,
          total_books: 0,
          collapsed: false,
          originalPath: "",
          needsScan: true,
        });
        envSelectedIndex = envWorkingPaths.length - 1;
      }
      renderEnvVarsList();
    }
  } catch (err) {
    console.error("[files_UI] Browse folder error:", err);
    showToast("Browse failed: " + err.message, "error");
  }
}

function handleEnvDelete() {
  if (envSaving) return;
  if (envSelectedIndex < 0 || envSelectedIndex >= envWorkingPaths.length) return;
  envWorkingPaths.splice(envSelectedIndex, 1);
  if (envSelectedIndex >= envWorkingPaths.length) {
    envSelectedIndex = envWorkingPaths.length - 1;
  }
  renderEnvVarsList();
}

function handleEnvMoveUp() {
  if (envSaving) return;
  if (envSelectedIndex <= 0 || envSelectedIndex >= envWorkingPaths.length) return;
  const temp = envWorkingPaths[envSelectedIndex];
  envWorkingPaths[envSelectedIndex] = envWorkingPaths[envSelectedIndex - 1];
  envWorkingPaths[envSelectedIndex - 1] = temp;
  envSelectedIndex--;
  renderEnvVarsList();
}

function handleEnvMoveDown() {
  if (envSaving) return;
  if (envSelectedIndex < 0 || envSelectedIndex >= envWorkingPaths.length - 1) return;
  const temp = envWorkingPaths[envSelectedIndex];
  envWorkingPaths[envSelectedIndex] = envWorkingPaths[envSelectedIndex + 1];
  envWorkingPaths[envSelectedIndex + 1] = temp;
  envSelectedIndex++;
  renderEnvVarsList();
}

function handleEnvSortAZ() {
  if (envSaving) return;
  const selectedItem = envWorkingPaths[envSelectedIndex];
  envWorkingPaths.sort((a, b) => {
    const nameA = (a.name || a.path || "").toLowerCase();
    const nameB = (b.name || b.path || "").toLowerCase();
    return nameA.localeCompare(nameB);
  });
  envSelectedIndex = selectedItem ? envWorkingPaths.indexOf(selectedItem) : -1;
  renderEnvVarsList();
  showToast("Sorted paths A-Z", "info", 1200);
}

async function handleEnvOk() {
  if (envSaving) return;
  envSaving = true;
  updateEnvButtons();

  try {
    showToast("Saving path settings...", "info");

    // Filter blank rows and deduplicate by normalized path (keep user's first occurrence)
    const seenPathKeys = new Set();
    const dedupedWorking = [];
    for (const p of envWorkingPaths) {
      const trimmed = String(p.path || "").trim();
      if (!trimmed) continue;
      const key = normalizePathKey(trimmed);
      if (!key || seenPathKeys.has(key)) continue;
      seenPathKeys.add(key);
      p.path = trimmed;
      dedupedWorking.push(p);
    }

    // Scan any newly added or edited paths; abort save on any scan failure so broken id:null rows are never saved
    for (const p of dedupedWorking) {
      const pathChanged = normalizePathKey(p.path) !== normalizePathKey(p.originalPath);
      if (!p.id || p.needsScan || pathChanged) {
        try {
          const payload = { path: p.path };
          if (p.id) payload.id = String(p.id);
          const scanRes = await fetchJSON("/api/explorer/scan", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          if (!scanRes || !scanRes.id) {
            throw new Error("Scan did not return a valid library ID");
          }
          p.id = String(scanRes.id);
          p.file = `tree_${p.id}.json`;
          p.path = scanRes.data?.root_path || p.path;
          p.total_books = scanRes.data?.total_books ?? 0;
          p.name = scanRes.data?.root_name || p.name || extractPathName(p.path);
          p.originalPath = p.path;
          p.needsScan = false;
          envDiskMutated = true;
        } catch (err) {
          console.warn("[files_UI] Scan failed while saving path:", p.path, err);
          showToast(`Scan failed for "${p.path}": ${err.message}`, "error");
          renderEnvVarsList();
          return;
        }
      }
    }

    // Deduplicate final entries by string ID and strip transient UI fields
    const seenIds = new Set();
    const cleanPaths = [];
    for (const p of dedupedWorking) {
      const pid = p.id != null ? String(p.id).trim() : "";
      if (!pid || seenIds.has(pid)) continue;
      seenIds.add(pid);
      cleanPaths.push({
        id: pid,
        file: p.file || `tree_${pid}.json`,
        path: p.path,
        name: p.name || extractPathName(p.path),
        scanned_at: p.scanned_at || 0,
        total_books: p.total_books || 0,
        collapsed: Boolean(p.collapsed),
      });
    }

    // Persist reordered/updated master paths (all trees stay visible; no active-path switch)
    await fetchJSON("/api/explorer/paths/save", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paths: cleanPaths }),
    });

    pruneRemovedPathState(seenIds);
    cancelScheduledFolderRefresh();
    envDiskMutated = false;
    closePathManagementModal(true);
    await reloadTree(true);
    showToast("Paths updated successfully", "success");
  } catch (err) {
    console.error("[files_UI] Failed to save paths:", err);
    showToast("Save paths failed: " + err.message, "error");
  } finally {
    envSaving = false;
    updateEnvButtons();
  }
}

// ==================== UI, RENDERING & EVENTS ====================

// --- Column Resize & Layout Helpers ---
function applyDetailsColWidths() {
  const template = detailsColTemplate();
  const minW = `${detailsRowMinWidth()}px`;
  document.querySelectorAll(".fe-details-row").forEach((el) => {
    el.style.gridTemplateColumns = template;
    el.style.minWidth = minW;
  });
}

function attachColResize(handle, key) {
  if (!handle || !COL_MIN[key]) return;
  handle.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    const startX = e.clientX;
    const startW = colWidths[key];
    let active = true;
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
    const onMove = (ev) => {
      if (!active) return;
      colWidths[key] = Math.max(COL_MIN[key], Math.round(startW + (ev.clientX - startX)));
      applyDetailsColWidths();
    };
    const finish = () => {
      if (!active) return;
      active = false;
      document.removeEventListener("pointermove", onMove);
      document.removeEventListener("pointerup", finish);
      document.removeEventListener("pointercancel", finish);
      window.removeEventListener("blur", finish);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
      saveColWidths();
    };
    document.addEventListener("pointermove", onMove);
    document.addEventListener("pointerup", finish);
    document.addEventListener("pointercancel", finish);
    window.addEventListener("blur", finish);
  });
}

function colDividerHtml(key) {
  return `<div data-col="${key}" class="fe-col-resize relative h-full cursor-col-resize group" title="Resize column">
    <span class="pointer-events-none absolute inset-y-0 left-1/2 -translate-x-1/2 w-px bg-zinc-500 group-hover:w-0.5 group-hover:bg-blue-400"></span>
  </div>`;
}

function colDividerCell() {
  return `<div class="relative h-full"><span class="absolute inset-y-0 left-1/2 -translate-x-1/2 w-px bg-zinc-800"></span></div>`;
}

// --- Modal Mounting & Event Wiring ---
/**
 * Mounts the Explorer modal overlay into the document body if not already present.
 */
export function mountFilesUI() {
  if (document.getElementById("filesExplorerModal")) return;

  const overlay = document.createElement("div");
  overlay.id = "filesExplorerModal";
  overlay.className = "fixed top-[32px] right-0 bottom-0 left-0 z-[9999] flex bg-black/80 backdrop-blur-sm hidden";
  overlay.innerHTML = `
    <div id="feExplorerPanel" class="flex flex-col w-full h-full bg-zinc-950 overflow-hidden font-sans text-zinc-200 relative">
      
      <!-- Top Titlebar -->
      <div class="flex items-center justify-between px-4 py-2.5 bg-zinc-900/90 border-b border-zinc-800/80 select-none">
        <div class="flex items-center gap-2.5">
          <i data-lucide="folder-search" class="w-4 h-4 text-blue-400"></i>
          <span class="text-xs font-semibold tracking-wide text-zinc-100">Book Explorer</span>
          <span id="feRootBadge" class="text-[10px] px-2 py-0.5 rounded bg-zinc-800 text-zinc-400 border border-zinc-700/50 truncate max-w-xs">All Libraries</span>
          
          <!-- Path Management Button -->
          <button id="fePathManagementBtn" class="flex items-center gap-1.5 px-2.5 py-1 bg-zinc-800 hover:bg-zinc-700 text-zinc-200 rounded text-xs font-medium border border-zinc-700/60 shadow-sm transition-colors ml-1" title="Manage book paths (Reorder, edit, sort)">
            <i data-lucide="sliders" class="w-3.5 h-3.5 text-blue-400"></i>
            <span>Path Management</span>
          </button>
        </div>
        <div class="flex items-center gap-1.5">
          <button id="feCloseBtn" class="p-1.5 rounded hover:bg-zinc-800 text-zinc-400 hover:text-white transition-colors" title="Close (Esc)">
            <i data-lucide="x" class="w-4 h-4"></i>
          </button>
        </div>
      </div>

      <!-- Command Bar / Navigation Toolbar -->
      <div class="flex flex-wrap items-center gap-2 p-2.5 bg-zinc-900/60 border-b border-zinc-800/60 text-xs">
        <!-- Navigation Arrows -->
        <div class="flex items-center gap-1">
          <button id="feBackBtn" class="p-1.5 rounded hover:bg-zinc-800 disabled:opacity-30 disabled:pointer-events-none text-zinc-300" title="Back (Alt+Left)">
            <i data-lucide="arrow-left" class="w-3.5 h-3.5"></i>
          </button>
          <button id="feForwardBtn" class="p-1.5 rounded hover:bg-zinc-800 disabled:opacity-30 disabled:pointer-events-none text-zinc-300" title="Forward (Alt+Right)">
            <i data-lucide="arrow-right" class="w-3.5 h-3.5"></i>
          </button>
          <button id="feUpBtn" class="p-1.5 rounded hover:bg-zinc-800 disabled:opacity-30 disabled:pointer-events-none text-zinc-300" title="Up to Parent (Alt+Up)">
            <i data-lucide="arrow-up" class="w-3.5 h-3.5"></i>
          </button>
        </div>

        <!-- Breadcrumb Address Bar -->
        <div id="feAddressBar" class="flex-1 min-w-[240px] flex items-center gap-1 px-2.5 py-1 bg-zinc-950 border border-zinc-800 rounded-md overflow-x-auto custom-scrollbar text-xs">
          <span class="text-zinc-500 shrink-0">📁</span>
          <div id="feBreadcrumbList" class="flex items-center gap-1 whitespace-nowrap overflow-hidden"></div>
          <div class="ml-auto flex items-center gap-1 pl-2 shrink-0">
            <button id="feCopyPathBtn" class="p-1 rounded hover:bg-zinc-800 text-zinc-500 hover:text-zinc-300 transition-colors" title="Copy Current Path">
              <i data-lucide="copy" class="w-3 h-3"></i>
            </button>
            <button id="feRevealInOSBtn" class="p-1 rounded hover:bg-zinc-800 text-zinc-500 hover:text-zinc-300 transition-colors" title="Reveal in File Explorer">
              <i data-lucide="external-link" class="w-3 h-3"></i>
            </button>
          </div>
        </div>

        <!-- Add Folder Buttons -->
        <div class="flex items-center gap-1.5">
          <button id="feAddFolderBtn" class="flex items-center gap-1 px-2.5 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded font-medium text-xs shadow transition-colors" title="Add another book folder to the tree">
            <i data-lucide="folder-plus" class="w-3.5 h-3.5"></i>
            <span>Add Folder</span>
          </button>
          <button id="fePastePathBtn" class="p-1.5 rounded hover:bg-zinc-800 text-zinc-400 hover:text-zinc-200 border border-zinc-800 transition-colors" title="Paste/Type Path Manually">
            <i data-lucide="edit-3" class="w-3.5 h-3.5"></i>
          </button>
        </div>

        <!-- Global Search Box -->
        <div class="relative w-48 sm:w-56">
          <i data-lucide="search" class="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 text-zinc-500 pointer-events-none"></i>
          <input id="feSearchInput" type="text" placeholder="Search all books..." class="w-full bg-zinc-950 border border-zinc-800 rounded px-8 py-1 text-xs text-zinc-200 placeholder-zinc-500 focus:outline-none focus:border-blue-500 transition-colors" />
          <button id="feSearchClearBtn" class="hidden absolute right-2 top-1/2 -translate-y-1/2 text-zinc-500 hover:text-zinc-300">
            <i data-lucide="x-circle" class="w-3 h-3"></i>
          </button>
        </div>

        <!-- View Switcher (Details List by default) -->
        <div class="flex items-center border border-zinc-800 rounded overflow-hidden">
          <button id="feViewGridBtn" class="p-1.5 hover:bg-zinc-800 text-zinc-400 transition-colors" title="Card Grid View">
            <i data-lucide="layout-grid" class="w-3.5 h-3.5"></i>
          </button>
          <button id="feViewDetailsBtn" class="p-1.5 bg-zinc-800 text-blue-400 transition-colors" title="Details List View">
            <i data-lucide="list" class="w-3.5 h-3.5"></i>
          </button>
        </div>
      </div>

      <!-- Main Body: Split View -->
      <div class="flex-1 min-h-0 flex overflow-hidden">
        
        <!-- Left Pane: Multi-Root Folder Tree -->
        <div id="feLeftPane" class="min-w-[220px] w-[22%] shrink-0 bg-zinc-950/80 border-r border-zinc-800/80 flex flex-col">
          <div class="px-3 py-2 bg-zinc-900/70 border-b border-zinc-800/80 flex items-center justify-between gap-2 select-none shrink-0 whitespace-nowrap">
            <div class="flex items-center gap-1.5 min-w-0 shrink-0">
              <i data-lucide="folders" class="w-3.5 h-3.5 text-blue-400 shrink-0"></i>
              <span class="text-xs font-semibold text-zinc-200 whitespace-nowrap">Library Folders</span>
              <span id="feTotalBooksCount" class="text-[10px] text-zinc-400 bg-zinc-800 px-1.5 py-0.5 rounded-full border border-zinc-700/50 whitespace-nowrap shrink-0 font-mono" title="0 books">0</span>
            </div>
            <div class="flex items-center gap-1 shrink-0">
              <button id="feTreeAddBtn" class="p-1 rounded hover:bg-zinc-800 text-zinc-400 hover:text-blue-400 transition-colors" title="Add Book Folder">
                <i data-lucide="plus" class="w-3.5 h-3.5"></i>
              </button>
              <button id="feTreeRefreshBtn" class="p-1 rounded hover:bg-zinc-800 text-zinc-400 hover:text-zinc-200 transition-colors disabled:opacity-30" title="Rescan current library path and all subfolders" aria-label="Rescan current library path and all subfolders">
                <i data-lucide="rotate-cw" class="w-3.5 h-3.5"></i>
              </button>
            </div>
          </div>
          <div id="feTreeView" class="flex-1 overflow-y-auto p-2 custom-scrollbar text-xs space-y-1">
            <!-- Rendered Multi-Root Folder Nodes -->
          </div>
        </div>

        <!-- Right Pane: Files Explorer Content Area -->
        <div class="flex-1 flex flex-col bg-zinc-900/30 overflow-hidden">
          <!-- Active Folder Header Banner -->
          <div id="feFolderBanner" class="px-4 py-2.5 bg-zinc-950/40 border-b border-zinc-800/60 flex items-center justify-between">
            <div class="flex items-center gap-2 min-w-0">
              <span id="feBannerIcon" class="text-lg shrink-0">📁</span>
              <div class="min-w-0">
                <h3 id="feBannerTitle" class="text-xs font-semibold text-zinc-100 truncate">No folder selected</h3>
                <p id="feBannerPath" class="text-[10px] text-zinc-500 truncate font-mono"></p>
              </div>
            </div>
            <div class="flex items-center gap-2 shrink-0">
              <button id="feRefreshBtn" type="button" class="flex items-center gap-1 px-2 py-1 text-[11px] font-medium bg-zinc-800 hover:bg-zinc-700 text-zinc-300 rounded border border-zinc-700/60 transition-colors disabled:opacity-30" title="Refresh current folder" aria-label="Refresh current folder">
                <i data-lucide="rotate-cw" class="w-3 h-3 text-zinc-400"></i>
                <span>Refresh</span>
              </button>
              <span id="feBannerStats" class="text-[11px] text-zinc-400 bg-zinc-900 border border-zinc-800 px-2 py-0.5 rounded">0 items</span>
              <button id="feBannerOpenOSBtn" class="flex items-center gap-1 px-2 py-1 text-[11px] font-medium bg-zinc-800 hover:bg-zinc-700 text-zinc-300 rounded border border-zinc-700/60 transition-colors" title="Open folder in File Explorer">
                <i data-lucide="external-link" class="w-3 h-3 text-zinc-400"></i>
                <span>Open in OS</span>
              </button>
            </div>
          </div>

          <div id="feContentArea" class="flex-1 min-h-0 flex flex-col overflow-hidden">
            <!-- Rendered Cards / Table -->
          </div>
        </div>
      </div>

      <!-- Bottom Status Bar -->
      <div class="flex items-center justify-between px-3 py-1.5 bg-zinc-950 border-t border-zinc-800/80 text-[11px] text-zinc-500 select-none">
        <div class="min-w-0">
          <div id="feStatusLeft">Ready</div>
          <div id="feLastScanned" class="text-[10px] truncate">Last scanned: never</div>
        </div>
        <div id="feStatusRight" class="truncate max-w-md font-mono text-[10px]"></div>
      </div>

      <!-- Windows Environment Variables Style Path Management Modal -->
      <div id="feEnvVarsModal" class="fixed top-[32px] right-0 bottom-0 left-0 z-[10000] flex items-center justify-center bg-black/80 backdrop-blur-xs p-4 hidden">
        <div id="feEnvVarsPanel" class="flex flex-col w-full max-w-2xl bg-zinc-900 border border-zinc-700 rounded-lg shadow-2xl overflow-hidden font-sans text-zinc-200">
          
          <!-- Titlebar -->
          <div class="flex items-center justify-between px-3.5 py-2.5 bg-zinc-800/90 border-b border-zinc-700/80 select-none">
            <div class="flex items-center gap-2">
              <i data-lucide="sliders" class="w-4 h-4 text-blue-400"></i>
              <span class="text-xs font-semibold tracking-wide text-zinc-100">Edit Book Folder Paths</span>
            </div>
            <button id="feEnvCloseBtn" class="p-1 rounded hover:bg-zinc-700 text-zinc-400 hover:text-white transition-colors" title="Close">
              <i data-lucide="x" class="w-3.5 h-3.5"></i>
            </button>
          </div>

          <!-- Body: List on Left, Action Buttons Stack on Right -->
          <div class="p-4 flex flex-col gap-2">
            <div class="text-xs text-zinc-300 font-medium">Book Folder Paths:</div>
            
            <div id="feEnvListRow" class="flex gap-3 h-72">
              <!-- Paths Listbox -->
              <div id="feEnvListBox" class="flex-1 bg-zinc-950 border border-zinc-700 rounded p-1 text-xs divide-y divide-zinc-900/60 overflow-y-auto custom-scrollbar select-none">
                <!-- Rendered Path Items -->
              </div>

              <!-- Right Button Stack (Windows style) -->
              <div class="flex flex-col gap-1.5 w-28 shrink-0 select-none">
                <button id="feEnvNewBtn" class="px-2.5 py-1 text-xs font-medium bg-zinc-800 hover:bg-zinc-700 border border-zinc-700 rounded text-zinc-200 transition-colors disabled:opacity-40 disabled:pointer-events-none">
                  New
                </button>
                <button id="feEnvEditBtn" class="px-2.5 py-1 text-xs font-medium bg-zinc-800 hover:bg-zinc-700 border border-zinc-700 rounded text-zinc-200 transition-colors disabled:opacity-40 disabled:pointer-events-none">
                  Edit
                </button>
                <button id="feEnvBrowseBtn" class="px-2.5 py-1 text-xs font-medium bg-zinc-800 hover:bg-zinc-700 border border-zinc-700 rounded text-zinc-200 transition-colors disabled:opacity-40 disabled:pointer-events-none">
                  Browse...
                </button>
                <button id="feEnvDeleteBtn" class="px-2.5 py-1 text-xs font-medium bg-red-900/30 hover:bg-red-800/50 border border-red-700/50 rounded text-red-300 transition-colors disabled:opacity-40 disabled:pointer-events-none">
                  Delete
                </button>
                <div class="my-1 border-t border-zinc-800"></div>
                <button id="feEnvMoveUpBtn" class="px-2.5 py-1 text-xs font-medium bg-zinc-800 hover:bg-zinc-700 border border-zinc-700 rounded text-zinc-200 transition-colors disabled:opacity-40 disabled:pointer-events-none">
                  Move Up
                </button>
                <button id="feEnvMoveDownBtn" class="px-2.5 py-1 text-xs font-medium bg-zinc-800 hover:bg-zinc-700 border border-zinc-700 rounded text-zinc-200 transition-colors disabled:opacity-40 disabled:pointer-events-none">
                  Move Down
                </button>
                <div class="my-1 border-t border-zinc-800"></div>
                <button id="feEnvSortBtn" class="px-2.5 py-1 text-xs font-medium bg-blue-900/30 hover:bg-blue-800/50 border border-blue-700/50 rounded text-blue-300 transition-colors disabled:opacity-40 disabled:pointer-events-none" title="Auto Sort Paths A-Z">
                  Sort A-Z
                </button>
              </div>
            </div>
          </div>

          <!-- Footer: OK and Cancel buttons -->
          <div class="flex items-center justify-end gap-2 px-4 py-3 bg-zinc-950/60 border-t border-zinc-800">
            <button id="feEnvOkBtn" class="px-5 py-1.5 text-xs font-semibold bg-blue-600 hover:bg-blue-500 text-white rounded shadow transition-colors disabled:opacity-40 disabled:pointer-events-none">
              OK
            </button>
            <button id="feEnvCancelBtn" class="px-4 py-1.5 text-xs font-medium bg-zinc-800 hover:bg-zinc-700 text-zinc-300 rounded border border-zinc-700 transition-colors disabled:opacity-40 disabled:pointer-events-none">
              Cancel
            </button>
          </div>

        </div>
      </div>

    </div>
  `;

  document.body.appendChild(overlay);

  // Wire Events
  wireExplorerEvents();
  if (typeof renderIcons === "function") renderIcons();
}

/**
 * Sets up button clicks and keyboard handlers for the Explorer modal.
 */
function wireExplorerEvents() {
  document.getElementById("feCloseBtn")?.addEventListener("click", closeFilesUI);
  document.getElementById("feBackBtn")?.addEventListener("click", goBack);
  document.getElementById("feForwardBtn")?.addEventListener("click", goForward);
  document.getElementById("feUpBtn")?.addEventListener("click", goUp);
  document.getElementById("feRefreshBtn")?.addEventListener("click", () => requestFolderRefresh(true));
  document.getElementById("feTreeRefreshBtn")?.addEventListener("click", () => {
    const info = findNodeAcrossTrees(currentPath);
    if (info?.root?.id) handleRefreshRoot(info.root.id);
  });

  document.getElementById("feAddFolderBtn")?.addEventListener("click", handlePickFolderNative);
  document.getElementById("feTreeAddBtn")?.addEventListener("click", handlePickFolderNative);
  document.getElementById("fePastePathBtn")?.addEventListener("click", handlePromptFolderPath);

  document.getElementById("feCopyPathBtn")?.addEventListener("click", () => {
    if (contentView === "search" && activeFilterQuery) return;
    if (currentPath && navigator.clipboard?.writeText) {
      navigator.clipboard
        .writeText(currentPath)
        .then(() => showToast("Path copied to clipboard", "success", 1200))
        .catch(() => showToast("Could not copy path", "error", 1500));
    }
  });

  document.getElementById("feRevealInOSBtn")?.addEventListener("click", () => {
    if (contentView === "search" && activeFilterQuery) return;
    if (currentPath) handleOpenInOS(currentPath);
  });
  document.getElementById("feBannerOpenOSBtn")?.addEventListener("click", () => {
    if (contentView === "search" && activeFilterQuery) return;
    if (currentPath) handleOpenInOS(currentPath);
  });

  const searchInput = document.getElementById("feSearchInput");
  const searchClear = document.getElementById("feSearchClearBtn");

  const activateSearch = () => {
    if (!activeFilterQuery || contentView === "search") return;
    contentView = "search";
    cancelScheduledFolderRefresh();
    renderActiveDirectory();
  };
  searchInput?.addEventListener("focus", activateSearch);
  searchInput?.addEventListener("click", activateSearch);

  searchInput?.addEventListener("input", (e) => {
    activeFilterQuery = e.target.value.trim().toLowerCase();
    contentView = activeFilterQuery ? "search" : "directory";
    if (activeFilterQuery) cancelScheduledFolderRefresh();
    searchClear?.classList.toggle("hidden", !activeFilterQuery);
    renderActiveDirectory();
    if (!activeFilterQuery) scheduleFolderRefresh();
  });

  searchClear?.addEventListener("click", () => {
    if (searchInput) searchInput.value = "";
    activeFilterQuery = "";
    contentView = "directory";
    searchClear?.classList.add("hidden");
    renderActiveDirectory();
    scheduleFolderRefresh();
  });

  document.getElementById("feViewGridBtn")?.addEventListener("click", () => {
    currentViewMode = "grid";
    updateViewButtons();
    renderActiveDirectory();
  });

  document.getElementById("feViewDetailsBtn")?.addEventListener("click", () => {
    currentViewMode = "details";
    updateViewButtons();
    renderActiveDirectory();
  });

  // Path management modal toggle
  document.getElementById("fePathManagementBtn")?.addEventListener("click", openPathManagementModal);
  document.getElementById("feEnvCloseBtn")?.addEventListener("click", () => closePathManagementModal());
  document.getElementById("feEnvCancelBtn")?.addEventListener("click", () => closePathManagementModal());

  // Path management actions
  document.getElementById("feEnvNewBtn")?.addEventListener("click", handleEnvNew);
  document.getElementById("feEnvEditBtn")?.addEventListener("click", handleEnvEdit);
  document.getElementById("feEnvBrowseBtn")?.addEventListener("click", handleEnvBrowse);
  document.getElementById("feEnvDeleteBtn")?.addEventListener("click", handleEnvDelete);
  document.getElementById("feEnvMoveUpBtn")?.addEventListener("click", handleEnvMoveUp);
  document.getElementById("feEnvMoveDownBtn")?.addEventListener("click", handleEnvMoveDown);
  document.getElementById("feEnvSortBtn")?.addEventListener("click", handleEnvSortAZ);
  document.getElementById("feEnvOkBtn")?.addEventListener("click", handleEnvOk);

  // Close on Escape or click outside
  const modal = document.getElementById("filesExplorerModal");
  modal?.addEventListener("click", (e) => {
    if (e.target === modal) closeFilesUI();
  });

  window.addEventListener("keydown", (e) => {
    if (!modal || modal.classList.contains("hidden")) return;
    const envModal = document.getElementById("feEnvVarsModal");
    if (envModal && !envModal.classList.contains("hidden")) {
      if (e.key === "Escape") closePathManagementModal();
      return;
    }
    if (e.key === "Escape") {
      closeFilesUI();
    } else if (e.altKey && e.key === "ArrowLeft") {
      e.preventDefault();
      goBack();
    } else if (e.altKey && e.key === "ArrowRight") {
      e.preventDefault();
      goForward();
    } else if (e.altKey && e.key === "ArrowUp") {
      e.preventDefault();
      goUp();
    }
  });

  document.addEventListener("lr-library-change", async () => {
    const explorer = document.getElementById("filesExplorerModal");
    if (!explorer || explorer.classList.contains("hidden")) return;
    await syncLibraryCache();
    renderActiveDirectory();
  });
}

// --- Open / Close Lifecycle & Global Bindings ---
/**
 * Checks whether the explorer modal is currently open.
 */
export function isFilesUIOpen() {
  const modal = document.getElementById("filesExplorerModal");
  return Boolean(modal && !modal.classList.contains("hidden"));
}

/**
 * Displays the explorer modal.
 */
export async function openFilesUI() {
  const revision = ++explorerOpenRevision;
  if (typeof window !== "undefined" && typeof window.closeHistoryUI === "function") {
    window.closeHistoryUI();
  } else {
    const hist = document.getElementById("historyModal");
    if (hist) hist.classList.add("hidden");
  }

  mountFilesUI();
  const modal = document.getElementById("filesExplorerModal");
  if (modal) modal.classList.remove("hidden");
  await Promise.all([syncColWidthsFromStorage(), reloadTree()]);
  if (revision === explorerOpenRevision && isFilesUIOpen()) scheduleFolderRefresh();
}

/**
 * Closes the explorer modal.
 */
export function closeFilesUI() {
  ++explorerOpenRevision;
  cancelScheduledFolderRefresh();
  const modal = document.getElementById("filesExplorerModal");
  if (modal) modal.classList.add("hidden");
}

// Make accessible globally
if (typeof window !== "undefined") {
  window.openFilesExplorer = openFilesUI;
  window.closeFilesUI = closeFilesUI;
  window.isFilesUIOpen = isFilesUIOpen;
}

// --- Path Management Modal UI ---
async function openPathManagementModal() {
  const modal = document.getElementById("feEnvVarsModal");
  if (!modal) return;
  envDiskMutated = false;
  modal.classList.remove("hidden");

  try {
    const res = await fetchJSON(`/api/explorer/paths?t=${Date.now()}`);
    envWorkingPaths = (res.paths || []).map((p) => ({
      ...p,
      originalPath: p.path || "",
      needsScan: false,
    }));
  } catch (err) {
    console.warn("[files_UI] Failed to load master paths:", err);
    envWorkingPaths = [];
  }

  envSelectedIndex = envWorkingPaths.length > 0 ? 0 : -1;
  renderEnvVarsList();
  if (typeof renderIcons === "function") renderIcons();
}

function closePathManagementModal(force = false) {
  if (envSaving && !force) return;
  const modal = document.getElementById("feEnvVarsModal");
  if (modal) modal.classList.add("hidden");
  if (envDiskMutated) {
    envDiskMutated = false;
    void reloadTree(false);
  }
}

function renderEnvVarsList() {
  const listBox = document.getElementById("feEnvListBox");
  if (!listBox) return;
  listBox.innerHTML = "";

  if (envWorkingPaths.length === 0) {
    listBox.innerHTML = `<div class="p-4 text-center text-zinc-500 text-xs italic">No book paths registered.<br/>Click <strong>New</strong> or <strong>Browse...</strong> to add a path.</div>`;
    updateEnvButtons();
    return;
  }

  envWorkingPaths.forEach((item, idx) => {
    const isSelected = idx === envSelectedIndex;

    const row = document.createElement("div");
    row.dataset.index = idx;
    row.className = `flex items-center gap-2 px-2.5 py-1.5 rounded cursor-pointer transition-colors ${
      isSelected
        ? "bg-blue-600/35 text-blue-100 border border-blue-500/60 font-medium"
        : "hover:bg-zinc-800/80 text-zinc-300 border border-transparent"
    }`;

    row.innerHTML = `
      <span class="text-xs shrink-0">📁</span>
      <div class="flex-1 min-w-0 flex items-center justify-between gap-2">
        <span class="truncate font-mono text-[11px]" title="${escapeHtml(item.path || "")}">${escapeHtml(item.path || "(Empty Path - click Edit)")}</span>
        ${item.total_books ? `<span class="text-[10px] text-zinc-500 bg-zinc-900 px-1 rounded shrink-0">${item.total_books} b.</span>` : ""}
      </div>
    `;

    row.addEventListener("click", () => {
      if (envSaving) return;
      envSelectedIndex = idx;
      renderEnvVarsList();
    });

    row.addEventListener("dblclick", () => {
      if (envSaving) return;
      envSelectedIndex = idx;
      handleEnvEdit();
    });

    listBox.appendChild(row);
  });

  updateEnvButtons();
}

function updateEnvButtons() {
  const newBtn = document.getElementById("feEnvNewBtn");
  const editBtn = document.getElementById("feEnvEditBtn");
  const browseBtn = document.getElementById("feEnvBrowseBtn");
  const deleteBtn = document.getElementById("feEnvDeleteBtn");
  const upBtn = document.getElementById("feEnvMoveUpBtn");
  const downBtn = document.getElementById("feEnvMoveDownBtn");
  const sortBtn = document.getElementById("feEnvSortBtn");
  const okBtn = document.getElementById("feEnvOkBtn");
  const cancelBtn = document.getElementById("feEnvCancelBtn");
  const closeBtn = document.getElementById("feEnvCloseBtn");

  const hasSelection = envSelectedIndex >= 0 && envSelectedIndex < envWorkingPaths.length;
  if (newBtn) newBtn.disabled = envSaving;
  if (editBtn) editBtn.disabled = envSaving || !hasSelection;
  if (browseBtn) browseBtn.disabled = envSaving;
  if (deleteBtn) deleteBtn.disabled = envSaving || !hasSelection;
  if (upBtn) upBtn.disabled = envSaving || !hasSelection || envSelectedIndex === 0;
  if (downBtn) downBtn.disabled = envSaving || !hasSelection || envSelectedIndex === envWorkingPaths.length - 1;
  if (sortBtn) sortBtn.disabled = envSaving;
  if (okBtn) okBtn.disabled = envSaving;
  if (cancelBtn) cancelBtn.disabled = envSaving;
  if (closeBtn) closeBtn.disabled = envSaving;
}

function handleEnvEdit() {
  if (envSaving) return;
  if (envSelectedIndex < 0 || envSelectedIndex >= envWorkingPaths.length) return;
  const listBox = document.getElementById("feEnvListBox");
  const editIdx = envSelectedIndex;
  const row = listBox?.children[editIdx];
  if (!row) return;

  const currentVal = envWorkingPaths[editIdx].path || "";
  row.textContent = "";

  const icon = document.createElement("span");
  icon.className = "text-xs shrink-0";
  icon.textContent = "📁";

  const input = document.createElement("input");
  input.type = "text";
  input.className =
    "flex-1 bg-zinc-900 border border-blue-500 rounded px-2 py-0.5 text-xs text-white font-mono focus:outline-none";
  input.placeholder = "e.g. D:\\Books\\LightNovels";
  input.value = currentVal;

  row.appendChild(icon);
  row.appendChild(input);

  input.focus();
  input.select();

  let settled = false;

  const commitChange = () => {
    if (settled) return;
    settled = true;
    const newVal = input.value.trim();
    const item = envWorkingPaths[editIdx];
    if (item) {
      item.path = newVal;
      item.name = extractPathName(newVal);
      item.needsScan = !item.id || normalizePathKey(newVal) !== normalizePathKey(item.originalPath);
    }
    renderEnvVarsList();
  };

  const cancelEdit = () => {
    if (settled) return;
    settled = true;
    const item = envWorkingPaths[editIdx];
    if (item && !item.id && !item.path) {
      envWorkingPaths.splice(editIdx, 1);
      if (envSelectedIndex >= envWorkingPaths.length) {
        envSelectedIndex = envWorkingPaths.length - 1;
      }
    }
    renderEnvVarsList();
  };

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      e.stopPropagation();
      commitChange();
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      cancelEdit();
    }
  });
  input.addEventListener("blur", commitChange, { once: true });
}

// --- Main Explorer Rendering ---
/**
 * Main render coordinator.
 */
function renderAll() {
  updateHeaderBadges();
  renderAddressBreadcrumbs();
  renderFolderTree({ skipIcons: true });
  renderActiveDirectory();
  updateNavButtons();
  if (typeof renderIcons === "function") renderIcons();
}

function updateHeaderBadges() {
  const badge = document.getElementById("feRootBadge");
  const countBadge = document.getElementById("feTotalBooksCount");

  if (allTreesData && Array.isArray(allTreesData.trees)) {
    const rootCount = allTreesData.trees.length;
    if (badge) {
      badge.textContent = `${rootCount} Librar${rootCount === 1 ? "y" : "ies"}`;
      badge.title = `${rootCount} registered folders`;
    }
    if (countBadge) {
      const total = allTreesData.total_books || 0;
      countBadge.textContent = total;
      countBadge.title = `${total} book${total === 1 ? "" : "s"} across all libraries`;
    }
  } else {
    if (badge) badge.textContent = "No folder loaded";
    if (countBadge) {
      countBadge.textContent = "0";
      countBadge.title = "0 books";
    }
  }
}

function updateViewButtons() {
  const gridBtn = document.getElementById("feViewGridBtn");
  const detailsBtn = document.getElementById("feViewDetailsBtn");
  if (!gridBtn || !detailsBtn) return;

  if (currentViewMode === "grid") {
    gridBtn.className = "p-1.5 bg-zinc-800 text-blue-400 transition-colors";
    detailsBtn.className = "p-1.5 hover:bg-zinc-800 text-zinc-400 transition-colors";
  } else {
    gridBtn.className = "p-1.5 hover:bg-zinc-800 text-zinc-400 transition-colors";
    detailsBtn.className = "p-1.5 bg-zinc-800 text-blue-400 transition-colors";
  }
}

function updateNavButtons() {
  const backBtn = document.getElementById("feBackBtn");
  const fwdBtn = document.getElementById("feForwardBtn");
  const upBtn = document.getElementById("feUpBtn");

  if (backBtn) backBtn.disabled = historyIndex <= 0;
  if (fwdBtn) fwdBtn.disabled = historyIndex >= historyStack.length - 1;

  if (upBtn) {
    const info = findNodeWithAncestors(currentPath);
    const isAtRoot = !info || !info.ancestors || info.ancestors.length <= 1;
    upBtn.disabled = isAtRoot;
  }
}

function setFolderActionButtonsEnabled(enabled) {
  for (const id of ["feBannerOpenOSBtn", "feRevealInOSBtn", "feCopyPathBtn"]) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    btn.disabled = !enabled;
    btn.classList.toggle("opacity-30", !enabled);
    btn.classList.toggle("pointer-events-none", !enabled);
  }
}

function updateFolderRefreshUI() {
  const info = findNodeAcrossTrees(currentPath);
  const label = document.getElementById("feLastScanned");
  if (label) {
    const timestamp = Number(allTreesData?.last_scanned_at || 0);
    label.textContent =
      timestamp > 0 ? `Last scanned: ${new Date(timestamp * 1000).toLocaleString()}` : "Last scanned: never";
    label.title = "Last successful explorer scan across library folders";
    if (treeRefreshTask) label.textContent += ` · Rescanning ${treeRefreshTask.name}…`;
    else if (folderRefreshTask && normalizePathKey(folderRefreshTask.path) === normalizePathKey(currentPath)) {
      label.textContent += " · Refreshing…";
    } else if (pendingFolderRefresh && normalizePathKey(pendingFolderRefresh.path) === normalizePathKey(currentPath)) {
      label.textContent += " · Waiting to refresh…";
    } else if (folderRefreshError && normalizePathKey(folderRefreshError.path) === normalizePathKey(currentPath)) {
      label.textContent += " · Refresh failed";
      label.title = folderRefreshError.message;
    }
  }
  const folderButton = document.getElementById("feRefreshBtn");
  if (folderButton) {
    const searching = contentView === "search" && Boolean(activeFilterQuery);
    folderButton.disabled = Boolean(folderRefreshTask || treeRefreshTask) || !info || searching;
    folderButton.title = searching ? "Open a folder to refresh its contents" : "Refresh current folder";
  }
  const treeButton = document.getElementById("feTreeRefreshBtn");
  if (treeButton) {
    treeButton.disabled = Boolean(treeRefreshTask) || !info;
    treeButton.title = info
      ? `Rescan ${info.root.name} and all subfolders`
      : "Rescan current library path and all subfolders";
  }
  for (const button of document.querySelectorAll("[data-rescan-root-id]")) {
    button.disabled = Boolean(treeRefreshTask);
  }
}

/**
 * Breadcrumb Address Bar (single-pass lookup)
 */
function renderAddressBreadcrumbs() {
  const container = document.getElementById("feBreadcrumbList");
  if (!container) return;
  container.innerHTML = "";

  if (!currentPath) {
    container.innerHTML = `<span class="text-zinc-500 italic text-xs">No folder selected</span>`;
    return;
  }

  const info = findNodeWithAncestors(currentPath);
  if (!info || !info.ancestors || info.ancestors.length === 0) {
    const btn = document.createElement("button");
    btn.className = "px-1.5 py-0.5 rounded hover:bg-zinc-800 text-zinc-300 font-mono text-[11px] truncate max-w-[320px]";
    btn.textContent = currentPath;
    btn.title = currentPath;
    container.appendChild(btn);
    return;
  }

  info.ancestors.forEach((seg, idx) => {
    const btn = document.createElement("button");
    btn.className = `px-1.5 py-0.5 rounded hover:bg-zinc-800 transition-colors truncate max-w-[140px] ${
      idx === 0 ? "font-semibold text-blue-400 hover:text-blue-300" : "text-zinc-300 hover:text-white"
    }`;
    btn.textContent = seg.name || "Root";
    btn.title = seg.path;
    btn.addEventListener("click", () => navigateTo(seg.path));
    container.appendChild(btn);

    if (idx < info.ancestors.length - 1) {
      const sep = document.createElement("span");
      sep.className = "text-zinc-600 text-[10px]";
      sep.textContent = "›";
      container.appendChild(sep);
    }
  });
}

/**
 * Renders the Multi-Root Left Folder Tree.
 * Every registered main path is listed as a top-level library root!
 */
function renderFolderTree({ skipIcons = false } = {}) {
  const container = document.getElementById("feTreeView");
  if (!container) return;

  if (!allTreesData || !Array.isArray(allTreesData.trees) || allTreesData.trees.length === 0) {
    container.innerHTML = `
      <div class="flex flex-col items-center justify-center p-5 text-center text-zinc-500 text-xs mt-4">
        <span class="text-2xl mb-2 opacity-50">📂</span>
        <span class="font-medium text-zinc-300 mb-1">No book paths added</span>
        <p class="text-[11px] text-zinc-500 mb-3 max-w-[160px]">Add your EPUB folders to build the virtual tree.</p>
        <button id="feTreeAddEmptyBtn" class="flex items-center gap-1.5 px-3 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded text-xs font-medium shadow transition-colors">
          <i data-lucide="folder-plus" class="w-3.5 h-3.5"></i>
          <span>Add Folder</span>
        </button>
      </div>
    `;
    container.querySelector("#feTreeAddEmptyBtn")?.addEventListener("click", handlePickFolderNative);
    updateFolderRefreshUI();
    if (!skipIcons && typeof renderIcons === "function") renderIcons();
    return;
  }

  container.innerHTML = "";

  allTreesData.trees.forEach((rootTree) => {
    const rootEl = createRootTreeSectionElement(rootTree);
    container.appendChild(rootEl);
  });

  updateFolderRefreshUI();
  if (!skipIcons && typeof renderIcons === "function") renderIcons();
}

/**
 * Creates a top-level Root Library Folder item with expand/collapse and hover controls.
 */
function createRootTreeSectionElement(rootTree) {
  const wrap = document.createElement("div");
  wrap.className = "flex flex-col mb-1 select-none";

  const rootId = String(rootTree.id);
  const isRootExpanded = expandedRoots.has(rootId);
  const isRootActive = normalizePathKey(currentPath) === normalizePathKey(rootTree.path);
  const hasTree = rootTree.tree != null;
  const hasSubfolders = hasTree && rootTree.tree.subfolders && rootTree.tree.subfolders.length > 0;

  // Root Row Header
  const rootRow = document.createElement("div");
  rootRow.className = `group flex items-center gap-1.5 px-2 py-1.5 rounded-lg cursor-pointer transition-all ${
    isRootActive
      ? "bg-blue-600/25 text-blue-300 font-semibold border border-blue-500/30"
      : "hover:bg-zinc-900/90 text-zinc-300 hover:text-white border border-transparent"
  }`;

  // Expand / Collapse Chevron
  const caret = document.createElement("button");
  caret.className =
    "w-4 h-4 flex items-center justify-center text-[10px] text-zinc-400 hover:text-white rounded hover:bg-zinc-800 shrink-0";
  caret.textContent = isRootExpanded ? "▾" : "▸";
  caret.title = isRootExpanded ? "Collapse library" : "Expand library";

  const toggleRootExpand = async () => {
    const willExpand = !expandedRoots.has(rootId);
    if (willExpand) {
      expandedRoots.add(rootId);
    } else {
      expandedRoots.delete(rootId);
    }
    renderFolderTree();

    try {
      await fetchJSON("/api/explorer/paths/collapse", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: rootId, collapsed: !willExpand }),
      });
    } catch (err) {
      console.warn("[files_UI] Failed to persist collapse state:", err);
    }
  };

  caret.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleRootExpand();
  });

  rootRow.appendChild(caret);

  // Library Icon
  const icon = document.createElement("span");
  icon.className = "text-sm shrink-0";
  icon.textContent = "📚";
  rootRow.appendChild(icon);

  // Root Name
  const name = document.createElement("span");
  name.className = "truncate flex-1 text-xs font-medium";
  name.textContent = rootTree.name || "Library";
  name.title = rootTree.path;
  rootRow.appendChild(name);

  // Book count badge
  if (rootTree.total_books != null) {
    const badge = document.createElement("span");
    badge.className =
      "text-[10px] text-zinc-400 bg-zinc-900/90 border border-zinc-800 px-1.5 py-0.2 rounded font-mono shrink-0";
    badge.textContent = rootTree.total_books;
    rootRow.appendChild(badge);
  }

  // Hover Action Buttons on Root Item (Refresh, Remove)
  const actions = document.createElement("div");
  actions.className = "hidden group-hover:flex items-center gap-0.5 shrink-0 ml-1";

  const rescanBtn = document.createElement("button");
  rescanBtn.className =
    "p-1 rounded hover:bg-zinc-800 text-zinc-400 hover:text-blue-400 transition-colors disabled:opacity-30";
  rescanBtn.title = "Rescan this library path and all subfolders";
  rescanBtn.setAttribute("aria-label", `Rescan ${rootTree.name || "library path"} and all subfolders`);
  rescanBtn.dataset.rescanRootId = rootId;
  rescanBtn.innerHTML = `<i data-lucide="rotate-cw" class="w-3 h-3"></i>`;
  rescanBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    handleRefreshRoot(rootId);
  });
  rescanBtn.addEventListener("dblclick", (e) => e.stopPropagation());
  actions.appendChild(rescanBtn);

  const deleteBtn = document.createElement("button");
  deleteBtn.className = "p-1 rounded hover:bg-zinc-800 text-zinc-400 hover:text-red-400 transition-colors";
  deleteBtn.title = "Remove from Book Explorer";
  deleteBtn.innerHTML = `<i data-lucide="trash-2" class="w-3 h-3"></i>`;
  deleteBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    handleDeleteRoot(rootId, rootTree.name || rootTree.path);
  });
  deleteBtn.addEventListener("dblclick", (e) => e.stopPropagation());
  actions.appendChild(deleteBtn);

  rootRow.appendChild(actions);

  rootRow.addEventListener("click", () => {
    if (rootTree.path) {
      navigateTo(rootTree.path);
    }
  });

  rootRow.addEventListener("dblclick", (e) => {
    e.stopPropagation();
    toggleRootExpand();
  });

  wrap.appendChild(rootRow);

  // Subfolders Children Container
  if (isRootExpanded && hasTree) {
    const childrenCont = document.createElement("div");
    childrenCont.className = "flex flex-col ml-3 pl-1.5 border-l border-zinc-800/80 mt-0.5 space-y-0.5";

    if (hasSubfolders) {
      rootTree.tree.subfolders.forEach((sub) => {
        childrenCont.appendChild(createTreeNodeElement(sub, 1, rootId));
      });
    } else if ((rootTree.tree.files && rootTree.tree.files.length > 0) || rootTree.total_books > 0) {
      const emptyNote = document.createElement("div");
      emptyNote.className = "text-[10px] text-zinc-500 italic py-1 px-2";
      emptyNote.textContent = `${rootTree.total_books || 0} books in root`;
      childrenCont.appendChild(emptyNote);
    } else {
      const emptyNote = document.createElement("div");
      emptyNote.className = "text-[10px] text-zinc-500 italic py-1 px-2";
      emptyNote.textContent = "No subfolders or books";
      childrenCont.appendChild(emptyNote);
    }

    wrap.appendChild(childrenCont);
  }

  return wrap;
}

/**
 * Creates hierarchical subfolder node element with interactive expand/collapse carets.
 */
function createTreeNodeElement(node, depth = 1, rootId = "") {
  const wrap = document.createElement("div");
  wrap.className = "flex flex-col select-none";

  const isActive = normalizePathKey(node.path) === normalizePathKey(currentPath);
  const hasSub = node.subfolders && node.subfolders.length > 0;
  const isExpanded = expandedFolders.has(node.path);

  const row = document.createElement("div");
  row.className = `flex items-center gap-1.5 px-2 py-1 rounded cursor-pointer transition-colors ${
    isActive
      ? "bg-blue-600/25 text-blue-300 font-semibold"
      : "hover:bg-zinc-900/80 text-zinc-400 hover:text-zinc-200"
  }`;
  row.style.paddingLeft = `${Math.max(4, (depth - 1) * 12 + 4)}px`;

  // Caret toggle
  const caret = document.createElement("span");
  caret.className = `w-3.5 h-3.5 flex items-center justify-center text-[9px] text-zinc-500 rounded shrink-0 ${
    hasSub ? "hover:bg-zinc-800 hover:text-zinc-200 cursor-pointer" : ""
  }`;
  caret.textContent = hasSub ? (isExpanded ? "▾" : "▸") : "•";

  const toggleSubExpand = () => {
    if (expandedFolders.has(node.path)) {
      expandedFolders.delete(node.path);
    } else {
      expandedFolders.add(node.path);
    }
    renderFolderTree();
  };

  if (hasSub) {
    caret.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleSubExpand();
    });
  }
  row.appendChild(caret);

  // Folder icon
  const icon = document.createElement("span");
  icon.className = "text-xs shrink-0";
  icon.textContent = isActive ? "📂" : isExpanded ? "📂" : "📁";
  row.appendChild(icon);

  // Name
  const name = document.createElement("span");
  name.className = "truncate flex-1 text-xs";
  name.textContent = node.name || "Folder";
  name.title = node.path;
  row.appendChild(name);

  // Book count badge
  if (node.book_count > 0) {
    const badge = document.createElement("span");
    badge.className = "text-[10px] text-zinc-500 bg-zinc-900 px-1 rounded font-mono shrink-0";
    badge.textContent = node.book_count;
    row.appendChild(badge);
  }

  row.addEventListener("click", () => navigateTo(node.path));

  if (hasSub) {
    row.addEventListener("dblclick", (e) => {
      e.stopPropagation();
      toggleSubExpand();
    });
  }

  wrap.appendChild(row);

  if (hasSub && isExpanded) {
    const childrenCont = document.createElement("div");
    childrenCont.className = "flex flex-col space-y-0.5";
    node.subfolders.forEach((sub) => {
      childrenCont.appendChild(createTreeNodeElement(sub, depth + 1, rootId));
    });
    wrap.appendChild(childrenCont);
  }

  return wrap;
}

/**
 * Right Pane: Files Explorer View (Folders & Books in currentPath)
 */
function renderActiveDirectory() {
  const container = document.getElementById("feContentArea");
  const statusLeft = document.getElementById("feStatusLeft");
  const statusRight = document.getElementById("feStatusRight");
  const bannerTitle = document.getElementById("feBannerTitle");
  const bannerPath = document.getElementById("feBannerPath");
  const bannerStats = document.getElementById("feBannerStats");
  const bannerIcon = document.getElementById("feBannerIcon");
  if (!container) return;
  updateFolderRefreshUI();

  if (typeof renderIcons === "function") {
    queueMicrotask(() => renderIcons());
  }

  // Preserve the query without letting it override a later folder selection.
  if (contentView === "search" && activeFilterQuery) {
    renderSearchResults(activeFilterQuery);
    return;
  }

  if (!allTreesData || !Array.isArray(allTreesData.trees) || allTreesData.trees.length === 0) {
    renderEmptyState();
    return;
  }

  const info = findNodeAcrossTrees(currentPath);
  if (!info) {
    setFolderActionButtonsEnabled(false);
    container.innerHTML = `
      <div class="flex-1 flex flex-col items-center justify-center text-center text-zinc-500 text-xs">
        <i data-lucide="folder-x" class="w-8 h-8 mb-2 opacity-40"></i>
        <span>Select a library path from the sidebar to preview contents.</span>
      </div>
    `;
    if (bannerTitle) bannerTitle.textContent = "No folder selected";
    if (bannerPath) bannerPath.textContent = "";
    if (bannerStats) bannerStats.textContent = "0 items";
    if (statusRight) statusRight.textContent = "";
    return;
  }

  setFolderActionButtonsEnabled(true);
  const node = info.node;
  const isRoot = info.root && normalizePathKey(info.root.path) === normalizePathKey(node.path);

  // Update Top Banner of Content Area
  if (bannerTitle) bannerTitle.textContent = node.name || (isRoot ? info.root.name : "Folder");
  if (bannerPath) {
    bannerPath.textContent = node.path || "";
    bannerPath.title = node.path || "";
  }
  if (bannerIcon) bannerIcon.textContent = isRoot ? "📚" : "📁";
  if (statusRight) statusRight.textContent = node.path || "";

  container.innerHTML = "";

  const subfolders = sortExplorerItems(node.subfolders || [], true);
  const files = sortExplorerItems(node.files || [], false);
  const hasSubfolders = subfolders.length > 0;
  const hasFiles = files.length > 0;

  const statsString = `${files.length} books, ${subfolders.length} folders`;
  if (bannerStats) bannerStats.textContent = statsString;
  if (statusLeft) statusLeft.textContent = statsString;

  if (!hasSubfolders && !hasFiles) {
    container.innerHTML = `
      <div class="flex-1 flex flex-col items-center justify-center text-center text-zinc-500 text-xs">
        <i data-lucide="folder-open" class="w-8 h-8 mb-2 opacity-40"></i>
        <span>This folder contains no .epub files or subfolders.</span>
      </div>
    `;
    return;
  }

  if (currentViewMode === "details") {
    container.appendChild(createExplorerDetailsList(subfolders, files));
    return;
  }

  const scroller = document.createElement("div");
  scroller.className = "flex-1 overflow-y-auto p-4 custom-scrollbar";

  if (hasSubfolders) {
    const subTitle = document.createElement("div");
    subTitle.className =
      "text-[11px] font-semibold text-zinc-400 uppercase tracking-wider mb-2 flex items-center gap-1.5";
    subTitle.innerHTML = `<i data-lucide="folder" class="w-3.5 h-3.5 text-blue-400"></i> Folders (${subfolders.length})`;
    scroller.appendChild(subTitle);

    const subGrid = document.createElement("div");
    subGrid.className = "grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 xl:grid-cols-5 2xl:grid-cols-6 gap-2.5 mb-5";
    subfolders.forEach((sub) => {
      subGrid.appendChild(createFolderTile(sub));
    });
    scroller.appendChild(subGrid);
  }

  if (hasFiles) {
    const booksTitle = document.createElement("div");
    booksTitle.className =
      "text-[11px] font-semibold text-zinc-400 uppercase tracking-wider mb-2 flex items-center gap-1.5";
    booksTitle.innerHTML = `<i data-lucide="book-open" class="w-3.5 h-3.5 text-blue-400"></i> Books (${files.length})`;
    scroller.appendChild(booksTitle);

    const bookGrid = document.createElement("div");
    bookGrid.className = "grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-3";
    files.forEach((file) => {
      bookGrid.appendChild(createBookCard(file));
    });
    scroller.appendChild(bookGrid);
  }

  container.appendChild(scroller);
}

/**
 * Creates clickable tile for a subfolder (Grid View).
 */
function createFolderTile(folderNode) {
  const el = document.createElement("div");
  el.className =
    "flex items-center gap-2.5 p-2.5 bg-zinc-950/80 hover:bg-zinc-800/80 border border-zinc-800/80 rounded-lg cursor-pointer transition-all hover:border-zinc-700";
  const safeName = escapeHtml(folderNode.name);
  el.innerHTML = `
    <span class="text-xl">📁</span>
    <div class="flex-1 min-w-0">
      <div class="text-xs font-medium text-zinc-200 truncate" title="${safeName}">${safeName}</div>
      <div class="text-[10px] text-zinc-500">${folderNode.book_count || 0} books</div>
    </div>
  `;
  el.addEventListener("click", () => navigateTo(folderNode.path));
  return el;
}

/**
 * Creates card for an EPUB book in Grid View.
 */
function createBookCard(file) {
  const card = document.createElement("div");
  card.className =
    "group relative flex flex-col bg-zinc-950 border border-zinc-800 rounded-lg p-3 hover:border-blue-500/50 hover:bg-zinc-900/60 transition-all select-none shadow-sm";

  const statusLabel = itemStatus(file, false);
  const inShelf = statusLabel !== "Add";

  card.innerHTML = `
    <!-- Card Header / Cover Mockup -->
    <div class="flex items-center gap-2.5 mb-2.5">
      <div class="w-10 h-14 rounded bg-gradient-to-br from-blue-900/40 to-purple-900/40 border border-blue-500/20 flex flex-col items-center justify-center text-blue-400 shrink-0 group-hover:scale-105 transition-transform">
        <i data-lucide="book" class="w-5 h-5 opacity-80"></i>
        <span class="text-[8px] font-bold mt-1 text-blue-300/80">EPUB</span>
      </div>
      <div class="flex-1 min-w-0">
        <h4 class="text-xs font-semibold text-zinc-100 group-hover:text-blue-400 line-clamp-2 transition-colors leading-tight">
          ${escapeHtml(file.title || file.name)}
        </h4>
        <div class="flex items-center gap-1.5 mt-1 text-[10px] text-zinc-500">
          <span>${escapeHtml(file.size_formatted || "")}</span>
          ${file.root_name ? `<span class="truncate max-w-[90px] text-blue-400/80 bg-blue-950/40 px-1 rounded">• ${escapeHtml(file.root_name)}</span>` : ""}
        </div>
      </div>
    </div>

    <!-- Card Action Footer -->
    <div class="mt-auto pt-2 border-t border-zinc-900 flex items-center justify-between gap-1">
      ${
        inShelf
          ? `
        <span class="inline-flex items-center gap-1 text-[10px] font-medium px-2 py-0.5 rounded bg-zinc-800/80 border border-zinc-700/60 ${statusLabelClass(statusLabel)}" title="${statusLabel}">
          <i data-lucide="check" class="w-3 h-3"></i> In library
        </span>
        <button class="fe-open-btn px-2 py-1 text-[10px] font-medium bg-zinc-800 hover:bg-zinc-700 text-zinc-200 rounded transition-colors">
          Open
        </button>
      `
          : `
        <button class="fe-add-btn w-full flex items-center justify-center gap-1 px-2.5 py-1 text-[11px] font-medium bg-blue-600/20 hover:bg-blue-600 text-blue-400 hover:text-white border border-blue-500/30 hover:border-transparent rounded transition-all">
          <i data-lucide="plus" class="w-3 h-3"></i> Add to Shelf
        </button>
      `
      }
    </div>
  `;

  const addBtn = card.querySelector(".fe-add-btn");
  addBtn?.addEventListener("click", async (e) => {
    e.stopPropagation();
    await handleAddBookToShelf(file.path);
  });
  addBtn?.addEventListener("dblclick", (e) => e.stopPropagation());

  const openBtn = card.querySelector(".fe-open-btn");
  openBtn?.addEventListener("click", async (e) => {
    e.stopPropagation();
    await handleOpenBookDirect(file.path);
  });
  openBtn?.addEventListener("dblclick", (e) => e.stopPropagation());

  card.addEventListener("dblclick", async () => {
    await handleOpenBookDirect(file.path);
  });

  return card;
}

/**
 * Unified Windows-style details list: Name | Library | Type | Size | Status.
 * All columns are px-sized; dragging one pushes the rest (can scroll off-screen).
 */
function createExplorerDetailsList(folders, files) {
  const wrap = document.createElement("div");
  wrap.className = "flex-1 min-h-0 overflow-auto custom-scrollbar text-xs";

  const header = document.createElement("div");
  header.className =
    "fe-details-row grid items-stretch bg-zinc-950 font-semibold text-zinc-400 border-b border-zinc-800 text-[11px] sticky top-0 z-10 select-none";
  header.style.gridTemplateColumns = detailsColTemplate();
  header.style.minWidth = `${detailsRowMinWidth()}px`;
  header.innerHTML = `
    <button type="button" data-sort="name" class="fe-sort-h flex items-center min-w-0 px-2 py-1.5 text-left hover:text-zinc-200 truncate">Name${sortIndicator("name")}</button>
    ${colDividerHtml("name")}
    <button type="button" data-sort="library" class="fe-sort-h flex items-center min-w-0 px-2 text-left hover:text-zinc-200 truncate">Library${sortIndicator("library")}</button>
    ${colDividerHtml("library")}
    <button type="button" data-sort="type" class="fe-sort-h flex items-center min-w-0 px-2 text-left hover:text-zinc-200 truncate">Type${sortIndicator("type")}</button>
    ${colDividerHtml("type")}
    <button type="button" data-sort="size" class="fe-sort-h flex items-center min-w-0 px-2 text-left hover:text-zinc-200 truncate">Size${sortIndicator("size")}</button>
    ${colDividerHtml("size")}
    <button type="button" data-sort="status" class="fe-sort-h flex items-center min-w-0 px-2 text-left hover:text-zinc-200 truncate">Status${sortIndicator("status")}</button>
  `;

  header.querySelectorAll(".fe-col-resize").forEach((handle) => {
    attachColResize(handle, handle.getAttribute("data-col"));
  });

  header.querySelectorAll(".fe-sort-h").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.getAttribute("data-sort");
      if (!key) return;
      if (sortKey === key) {
        sortDir = sortDir === "asc" ? "desc" : "asc";
      } else {
        sortKey = key;
        sortDir = "asc";
      }
      renderActiveDirectory();
    });
  });

  const scroller = document.createElement("div");
  scroller.className = "divide-y divide-zinc-900 bg-zinc-950/40";

  folders.forEach((folder) => {
    scroller.appendChild(createFolderDetailRow(folder));
  });
  files.forEach((file) => {
    scroller.appendChild(createBookDetailRow(file));
  });

  wrap.appendChild(header);
  wrap.appendChild(scroller);
  requestAnimationFrame(() => applyDetailsColWidths());
  return wrap;
}

function createFolderDetailRow(folder) {
  const row = document.createElement("div");
  row.className =
    "fe-details-row grid items-stretch hover:bg-zinc-900/80 transition-colors select-none cursor-pointer";
  row.style.gridTemplateColumns = detailsColTemplate();
  row.style.minWidth = `${detailsRowMinWidth()}px`;
  const lib = escapeHtml(folder.root_name || "");
  const safeFolderName = escapeHtml(folder.name);
  row.innerHTML = `
    <div class="flex items-center gap-2 min-w-0 px-2 py-1.5" title="${safeFolderName}">
      <span class="text-sm shrink-0">📁</span>
      <span class="truncate font-medium text-zinc-200">${safeFolderName}</span>
    </div>
    ${colDividerCell()}
    <div class="flex items-center px-2 text-zinc-500 text-[10px] truncate" title="${lib}">${lib}</div>
    ${colDividerCell()}
    <div class="flex items-center px-2 text-zinc-500 text-[10px] truncate">${itemType(folder, true)}</div>
    ${colDividerCell()}
    <div class="flex items-center px-2 text-zinc-500"></div>
    ${colDividerCell()}
    <div class="flex items-center px-2 text-zinc-500 text-[10px] truncate"></div>
  `;
  row.addEventListener("click", () => navigateTo(folder.path));
  return row;
}

function createBookDetailRow(file) {
  const statusLabel = itemStatus(file, false);
  const inShelf = statusLabel !== "Add";
  const row = document.createElement("div");
  row.className = "fe-details-row grid items-stretch hover:bg-zinc-900/80 transition-colors select-none";
  row.style.gridTemplateColumns = detailsColTemplate();
  row.style.minWidth = `${detailsRowMinWidth()}px`;
  const lib = escapeHtml(file.root_name || "");
  const safeFileName = escapeHtml(file.name);
  row.innerHTML = `
    <div class="flex items-center gap-2 min-w-0 px-2 py-1.5">
      <span class="text-sm shrink-0">📘</span>
      <span class="truncate font-medium text-zinc-200">${safeFileName}</span>
    </div>
    ${colDividerCell()}
    <div class="flex items-center px-2 text-zinc-500 text-[10px] truncate" title="${lib}">${lib}</div>
    ${colDividerCell()}
    <div class="flex items-center px-2 text-zinc-400 text-[10px] truncate">${itemType(file, false)}</div>
    ${colDividerCell()}
    <div class="flex items-center px-2 text-zinc-400 text-[10px] truncate">${escapeHtml(file.size_formatted || "")}</div>
    ${colDividerCell()}
    <div class="flex items-center px-2">
      ${
        inShelf
          ? `<button type="button" class="fe-open-btn text-[10px] truncate ${statusLabelClass(statusLabel)}" title="${statusLabel}">In library</button>`
          : `<button type="button" class="fe-add-btn text-[10px] truncate ${statusLabelClass(statusLabel)}">${statusLabel}</button>`
      }
    </div>
  `;
  const addBtn = row.querySelector(".fe-add-btn");
  addBtn?.addEventListener("click", (e) => {
    e.stopPropagation();
    handleAddBookToShelf(file.path);
  });
  addBtn?.addEventListener("dblclick", (e) => e.stopPropagation());

  const openBtn = row.querySelector(".fe-open-btn");
  openBtn?.addEventListener("click", (e) => {
    e.stopPropagation();
    handleOpenBookDirect(file.path);
  });
  openBtn?.addEventListener("dblclick", (e) => e.stopPropagation());

  row.addEventListener("dblclick", () => handleOpenBookDirect(file.path));
  return row;
}

/**
 * Searches across all books in all registered paths for instant live filtering.
 */
function renderSearchResults(query) {
  const container = document.getElementById("feContentArea");
  const statusLeft = document.getElementById("feStatusLeft");
  const statusRight = document.getElementById("feStatusRight");
  const bannerTitle = document.getElementById("feBannerTitle");
  const bannerPath = document.getElementById("feBannerPath");
  const bannerStats = document.getElementById("feBannerStats");
  const bannerIcon = document.getElementById("feBannerIcon");
  if (!container) return;

  setFolderActionButtonsEnabled(false);
  if (statusRight) statusRight.textContent = "All registered libraries";
  if (bannerIcon) bannerIcon.textContent = "🔎";

  const flatList = Array.isArray(allTreesData?.flat_list) ? allTreesData.flat_list : [];
  const matches = sortExplorerItems(
    flatList.filter(
      (b) =>
        String(b?.name || "").toLowerCase().includes(query) ||
        String(b?.title || "").toLowerCase().includes(query)
    ),
    false
  );

  if (bannerTitle) bannerTitle.textContent = `Search: "${query}"`;
  if (bannerPath) {
    bannerPath.textContent = "Searching across all library paths";
    bannerPath.title = "";
  }
  if (bannerStats) bannerStats.textContent = `${matches.length} matches`;

  container.innerHTML = "";

  if (matches.length === 0) {
    container.innerHTML = `
      <div class="flex-1 flex flex-col items-center justify-center p-8 text-center text-zinc-500 text-xs">
        No books matched "${escapeHtml(query)}".
      </div>
    `;
    if (statusLeft) statusLeft.textContent = "0 matches";
    return;
  }

  if (currentViewMode === "grid") {
    const scroller = document.createElement("div");
    scroller.className = "flex-1 overflow-y-auto p-4 custom-scrollbar";
    const label = document.createElement("div");
    label.className = "text-xs font-semibold text-zinc-400 mb-3 flex items-center gap-1.5";
    label.innerHTML = `<i data-lucide="search" class="w-3.5 h-3.5 text-blue-400"></i><span>Search Results across all libraries (${matches.length})</span>`;
    scroller.appendChild(label);
    const bookGrid = document.createElement("div");
    bookGrid.className = "grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-3";
    matches.forEach((file) => {
      bookGrid.appendChild(createBookCard(file));
    });
    scroller.appendChild(bookGrid);
    container.appendChild(scroller);
  } else {
    container.appendChild(createExplorerDetailsList([], matches));
  }

  if (statusLeft) statusLeft.textContent = `${matches.length} matching books`;
}

function renderEmptyState() {
  const container = document.getElementById("feContentArea");
  const statusLeft = document.getElementById("feStatusLeft");
  const statusRight = document.getElementById("feStatusRight");
  const bannerTitle = document.getElementById("feBannerTitle");
  const bannerPath = document.getElementById("feBannerPath");
  const bannerStats = document.getElementById("feBannerStats");
  if (!container) return;

  setFolderActionButtonsEnabled(false);
  if (bannerTitle) bannerTitle.textContent = "No Library Added";
  if (bannerPath) bannerPath.textContent = "Add a folder to begin";
  if (bannerStats) bannerStats.textContent = "0 items";
  if (statusLeft) statusLeft.textContent = "Ready";
  if (statusRight) statusRight.textContent = "";

  container.innerHTML = `
    <div class="flex-1 flex flex-col items-center justify-center text-center p-6">
      <div class="w-12 h-12 rounded-full bg-blue-600/10 border border-blue-500/20 flex items-center justify-center text-blue-400 mb-3">
        <i data-lucide="folder-plus" class="w-6 h-6"></i>
      </div>
      <h3 class="text-sm font-semibold text-zinc-200 mb-1">No Book Folders Registered</h3>
      <p class="text-xs text-zinc-400 max-w-sm mb-4">
        Choose a folder containing your EPUB files. The Book Explorer will index all folders and display them together in your sidebar tree.
      </p>
      <button id="feEmptyAddBtn" class="flex items-center justify-center gap-1.5 px-3.5 py-1.5 bg-blue-600 hover:bg-blue-500 text-white text-xs font-medium rounded-lg shadow-lg transition-all">
        <i data-lucide="folder-open" class="w-4 h-4"></i>
        <span>Select Book Folder</span>
      </button>
    </div>
  `;

  container.querySelector("#feEmptyAddBtn")?.addEventListener("click", handlePickFolderNative);
}
