import { fetchJSON } from "./api.js";
import { renderIcons, showToast } from "./ui.js";

export const CUSTOM_FONT_PREFIX = "custom:";
export const CUSTOM_FONT_ACCEPT = ".ttf,.otf,.woff,.woff2";

let customFonts = [];
let fetchSerial = 0;
// id -> { revision, cssFamily, face, promise }
const loadedFaces = new Map();

export function isCustomFontValue(value) {
  return typeof value === "string" && value.startsWith(CUSTOM_FONT_PREFIX);
}

export function customFontFilename(value) {
  return isCustomFontValue(value) ? value.slice(CUSTOM_FONT_PREFIX.length) : "";
}

export function customFontFallbackLabel(value) {
  const filename = customFontFilename(value);
  if (!filename) return String(value || "");
  const dot = filename.lastIndexOf(".");
  const stem = dot > 0 ? filename.slice(0, dot) : filename;
  return stem.replace(/_/g, " ").replace(/\s+/g, " ").trim() || filename;
}

export function getCustomFonts() {
  return customFonts;
}

export function findCustomFont(value) {
  if (!isCustomFontValue(value)) return null;
  const direct = customFonts.find((item) => item.id === value);
  if (direct) return direct;
  const target = customFontFilename(value).toLowerCase();
  return customFonts.find((item) => item.filename.toLowerCase() === target) || null;
}

function customFallbackFamily(label) {
  const key = String(label || "").toLowerCase();
  if (key.includes("mono") || key.includes("code") || key.includes("console")) return "monospace";
  if (key.includes("sans") || key.includes("gothic") || key.includes("grotesk")) return "sans-serif";
  return '"Georgia", serif';
}

export function customFontStack(value) {
  const item = findCustomFont(value);
  if (!item) return '"Georgia", serif';
  return `"${item.css_family}", ${customFallbackFamily(item.label)}`;
}

function pruneFontFaces(nextList) {
  const byId = new Map(nextList.map((item) => [item.id, item]));
  for (const [id, entry] of loadedFaces.entries()) {
    const current = byId.get(id);
    if (!current || current.revision !== entry.revision) {
      if (entry.face && typeof document !== "undefined" && document.fonts?.delete) {
        try {
          document.fonts.delete(entry.face);
        } catch {
          // Ignore removal errors on detached/unsupported FontFaceSet implementations.
        }
      }
      loadedFaces.delete(id);
    }
  }
}

function setCachedFonts(list) {
  const next = Array.isArray(list) ? list : [];
  const prevKey = customFonts.map((f) => `${f.id}@${f.revision}`).join("|");
  const nextKey = next.map((f) => `${f.id}@${f.revision}`).join("|");
  customFonts = next;
  pruneFontFaces(next);
  return prevKey !== nextKey;
}

export async function refreshCustomFonts() {
  const serial = ++fetchSerial;
  try {
    const data = await fetchJSON(`/api/fonts?t=${Date.now()}`);
    if (serial !== fetchSerial) return { fonts: customFonts, changed: false };
    const changed = setCachedFonts(data?.fonts);
    return { fonts: customFonts, changed, folder: data?.folder || "" };
  } catch (err) {
    console.warn("[Fonts] Could not load custom fonts list:", err);
    return { fonts: customFonts, changed: false, error: err };
  }
}

export function ensureCustomFontLoaded(value, { retry = false } = {}) {
  if (!isCustomFontValue(value)) return Promise.resolve(null);
  const item = findCustomFont(value);
  if (!item) return Promise.resolve(null);

  const cached = loadedFaces.get(item.id);
  if (cached && cached.revision === item.revision) {
    if (cached.failed && !retry) return Promise.resolve(null);
    if (!cached.failed) return cached.promise;
    loadedFaces.delete(item.id);
  } else if (cached?.face && typeof document !== "undefined" && document.fonts?.delete) {
    try {
      document.fonts.delete(cached.face);
    } catch {
      // Ignore cleanup errors.
    }
    loadedFaces.delete(item.id);
  }

  if (typeof FontFace !== "function" || typeof document === "undefined" || !document.fonts?.add) {
    const resolved = Promise.resolve(item);
    loadedFaces.set(item.id, { revision: item.revision, cssFamily: item.css_family, face: null, failed: false, promise: resolved });
    return resolved;
  }

  const face = new FontFace(item.css_family, `url("${item.url}") format("${item.format}")`);
  const record = { revision: item.revision, cssFamily: item.css_family, face, failed: false, promise: null };
  // Add before load() so document.fonts fires loadingdone natively; remove on failure or staleness.
  document.fonts.add(face);
  record.promise = face.load().then(() => {
    if (loadedFaces.get(item.id) !== record) {
      try { document.fonts.delete(face); } catch {}
      return item;
    }
    document.dispatchEvent(new CustomEvent("custom-font-loaded", { detail: item }));
    return item;
  }).catch((err) => {
    try { document.fonts.delete(face); } catch {}
    if (loadedFaces.get(item.id) === record) {
      // Remember failed revision so passive repaints (e.g. slider drags) do not refetch in a loop.
      loadedFaces.set(item.id, { revision: item.revision, cssFamily: item.css_family, face: null, failed: true, promise: null });
    }
    throw err;
  });
  loadedFaces.set(item.id, record);
  return record.promise;
}

export async function uploadCustomFonts(fileList) {
  const files = Array.from(fileList || []).filter(Boolean);
  if (!files.length) return null;
  // Supersede any in-flight GET /api/fonts started before or during the file dialog.
  fetchSerial++;
  const form = new FormData();
  for (const file of files) {
    form.append("files", file, file.name);
  }
  const result = await fetchJSON("/api/fonts/upload", {
    method: "POST",
    body: form,
  });
  fetchSerial++;
  setCachedFonts(result?.fonts);
  return result;
}

export async function openFontsFolder() {
  return fetchJSON("/api/fonts/open", { method: "POST" });
}

function activeFontLabel(value) {
  if (!isCustomFontValue(value)) return value || "Georgia";
  const found = findCustomFont(value);
  return found ? found.label : customFontFallbackLabel(value);
}

/**
 * Shared UI controller for the Font Face section inside #typoFloatMenu.
 * Handles OS | Custom list switching without mutating the active font until
 * the user picks one, plus Add Fonts (OS file picker -> upload) and Open Folder.
 */
export function createFontPickerController({
  getFont,
  setFont,
  detectSystemFonts,
  fontStack,
  getContext = null,
  onFontsChanged = null,
}) {
  let sourceMode = isCustomFontValue(getFont()) ? "custom" : "os";
  let lastSyncedFont = getFont();
  let uploading = false;
  let picking = false;
  let selectionToken = 0;
  let focusRefreshTimer = null;

  const els = () => ({
    select: document.getElementById("fontFamilySelect"),
    osBtn: document.getElementById("fontSourceOsBtn"),
    customBtn: document.getElementById("fontSourceCustomBtn"),
    addBtn: document.getElementById("addCustomFontBtn"),
    emptyAddBtn: document.getElementById("customFontEmptyAddBtn"),
    folderBtn: document.getElementById("openFontsFolderBtn"),
    fileInput: document.getElementById("customFontFileInput"),
  });

  function snapSourceToActive() {
    selectionToken++;
    const active = getFont();
    sourceMode = isCustomFontValue(active) ? "custom" : "os";
    lastSyncedFont = active;
  }

  function renderSelect(active) {
    const { select, osBtn, customBtn, addBtn, emptyAddBtn, folderBtn } = els();
    const isCustomTab = sourceMode === "custom";
    const activeIsCustom = isCustomFontValue(active);

    if (osBtn) {
      osBtn.classList.toggle("active", !isCustomTab);
      osBtn.setAttribute("aria-selected", String(!isCustomTab));
    }
    if (customBtn) {
      customBtn.classList.toggle("active", isCustomTab);
      customBtn.setAttribute("aria-selected", String(isCustomTab));
    }

    const emptyCustom = isCustomTab && customFonts.length === 0;
    if (select) select.classList.toggle("hidden", emptyCustom);
    if (emptyAddBtn) {
      emptyAddBtn.classList.toggle("hidden", !emptyCustom);
      emptyAddBtn.disabled = uploading;
      const labelSpan = emptyAddBtn.querySelector("span");
      if (labelSpan) labelSpan.textContent = uploading ? "Adding…" : "Add fonts…";
    }
    if (addBtn) {
      addBtn.classList.toggle("hidden", emptyCustom);
      addBtn.disabled = uploading;
      addBtn.classList.toggle("is-loading", uploading);
    }
    if (folderBtn) {
      folderBtn.classList.toggle("hidden", !isCustomTab);
    }

    if (!select || emptyCustom) return;

    select.innerHTML = "";

    if (isCustomTab) {
      const matched = activeIsCustom ? findCustomFont(active) : null;
      if (!activeIsCustom) {
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.disabled = true;
        placeholder.textContent = `Pick custom… (using ${activeFontLabel(active)})`;
        select.appendChild(placeholder);
      } else if (!matched) {
        const missing = document.createElement("option");
        missing.value = active;
        missing.disabled = true;
        missing.textContent = `${customFontFallbackLabel(active)} (missing)`;
        select.appendChild(missing);
      }

      const group = document.createElement("optgroup");
      group.label = "Custom (userdata/fonts)";
      customFonts.forEach((font) => {
        const opt = document.createElement("option");
        opt.value = font.id;
        opt.textContent = font.label;
        opt.title = font.filename;
        group.appendChild(opt);
      });
      select.appendChild(group);

      select.value = activeIsCustom ? (matched ? matched.id : active) : "";
      return;
    }

    // OS tab
    const { os, detected, generics } = detectSystemFonts();
    if (activeIsCustom) {
      const placeholder = document.createElement("option");
      placeholder.value = "";
      placeholder.disabled = true;
      placeholder.textContent = `Pick OS… (using ${activeFontLabel(active)})`;
      select.appendChild(placeholder);
    }

    if (detected.length) {
      const detectedGroup = document.createElement("optgroup");
      detectedGroup.label = `System (${os})`;
      detected.forEach((name) => {
        const opt = document.createElement("option");
        opt.value = name;
        opt.textContent = name;
        opt.style.fontFamily = fontStack(name);
        detectedGroup.appendChild(opt);
      });
      select.appendChild(detectedGroup);
    }

    const genericGroup = document.createElement("optgroup");
    genericGroup.label = "Generic";
    generics.forEach((name) => {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name;
      genericGroup.appendChild(opt);
    });
    select.appendChild(genericGroup);

    if (!activeIsCustom) {
      const existingOptions = Array.from(select.options || select.querySelectorAll("option"));
      if (active && !existingOptions.some((option) => option.value === active)) {
        const opt = document.createElement("option");
        opt.value = active;
        opt.textContent = active;
        select.appendChild(opt);
      }
      select.value = active || "Georgia";
    } else {
      select.value = "";
    }
  }

  function sync({ snap = false } = {}) {
    const active = getFont();
    if (snap || active !== lastSyncedFont) {
      selectionToken++;
      sourceMode = isCustomFontValue(active) ? "custom" : "os";
      lastSyncedFont = active;
    }
    renderSelect(active);
  }

  async function refresh({ snap = false } = {}) {
    if (uploading) return { fonts: customFonts, changed: false };
    const res = await refreshCustomFonts();
    if (snap) snapSourceToActive();
    renderSelect(getFont());
    if (res.changed && typeof onFontsChanged === "function") {
      onFontsChanged();
    }
    return res;
  }

  async function handleSelectChange(value) {
    if (!value) return;
    const token = ++selectionToken;
    const targetContext = getContext ? getContext() : undefined;
    if (isCustomFontValue(value)) {
      try {
        await ensureCustomFontLoaded(value, { retry: true });
      } catch (err) {
        if (token === selectionToken) {
          const label = activeFontLabel(value);
          showToast(`Could not load "${label}": invalid or corrupted font file`, "error");
          renderSelect(getFont());
        }
        return;
      }
    }
    if (token !== selectionToken) return;
    if (getContext && getContext() !== targetContext) return;
    lastSyncedFont = value;
    setFont(value, targetContext);
  }

  async function handleFilesSelected(fileList) {
    picking = false;
    if (focusRefreshTimer) {
      clearTimeout(focusRefreshTimer);
      focusRefreshTimer = null;
    }
    const files = Array.from(fileList || []).filter(Boolean);
    if (!files.length || uploading) return;
    const token = ++selectionToken;
    const targetContext = getContext ? getContext() : undefined;
    uploading = true;
    renderSelect(getFont());
    try {
      const result = await uploadCustomFonts(files);
      if (!result) return;
      const imported = result.imported || [];
      const existing = result.existing || [];
      const skipped = result.skipped || [];
      const target = imported[0] || existing[0] || null;

      const stillCurrent = token === selectionToken && (!getContext || getContext() === targetContext);
      if (stillCurrent) sourceMode = "custom";
      let applied = false;
      if (target && stillCurrent) {
        try {
          await ensureCustomFontLoaded(target.id, { retry: true });
          if (token === selectionToken && (!getContext || getContext() === targetContext)) {
            lastSyncedFont = target.id;
            setFont(target.id, targetContext);
            applied = true;
          }
        } catch {
          showToast(`Copied "${target.label}", but the browser could not render this font file.`, "error");
        }
      }

      if (applied && target) {
        const skipNote = skipped.length ? ` · Skipped ${skipped.length}` : "";
        if (imported.length === 1) {
          showToast(`Added "${target.label}"${skipNote}`, "success");
        } else if (imported.length > 1) {
          showToast(`Added ${imported.length} fonts · Applied "${target.label}"${skipNote}`, "success");
        } else if (existing.length) {
          showToast(`"${target.label}" already added · Applied${skipNote}`, "info");
        }
      } else if (target && !stillCurrent && imported.length) {
        showToast(`Added ${imported.length} custom font${imported.length === 1 ? "" : "s"}`, "success");
      } else if (skipped.length && !target) {
        const first = skipped[0];
        showToast(`${first.filename}: ${first.reason}`, "error");
      }

      if (typeof onFontsChanged === "function") onFontsChanged();
    } catch (err) {
      showToast(err?.message || "Could not import font files", "error");
    } finally {
      uploading = false;
      renderSelect(getFont());
      renderIcons();
    }
  }

  function triggerFilePicker(event) {
    event?.preventDefault?.();
    event?.stopPropagation?.();
    if (uploading) return;
    const { fileInput } = els();
    if (!fileInput) return;
    picking = true;
    fileInput.value = "";
    fileInput.click();
  }

  let wired = false;

  function wire() {
    if (wired) return;
    wired = true;
    const { select, osBtn, customBtn, addBtn, emptyAddBtn, folderBtn, fileInput } = els();

    if (select) {
      select.addEventListener("change", () => {
        void handleSelectChange(select.value);
      });
    }

    if (osBtn) {
      osBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (sourceMode === "os") return;
        sourceMode = "os";
        renderSelect(getFont());
      });
    }

    if (customBtn) {
      customBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        const switching = sourceMode !== "custom";
        sourceMode = "custom";
        if (switching) {
          renderSelect(getFont());
          renderIcons();
        }
        void refresh();
      });
    }

    if (typeof window !== "undefined") {
      window.addEventListener("focus", () => {
        if (uploading) return;
        const menu = document.getElementById("typoFloatMenu");
        if (!menu?.classList.contains("open")) return;
        if (picking) {
          // Wait briefly so fileInput's change event can set uploading=true first.
          if (focusRefreshTimer) clearTimeout(focusRefreshTimer);
          focusRefreshTimer = setTimeout(() => {
            focusRefreshTimer = null;
            picking = false;
            if (!uploading && document.getElementById("typoFloatMenu")?.classList.contains("open")) {
              void refresh();
            }
          }, 250);
          return;
        }
        void refresh();
      });
    }

    if (addBtn) addBtn.addEventListener("click", triggerFilePicker);
    if (emptyAddBtn) emptyAddBtn.addEventListener("click", triggerFilePicker);

    if (fileInput) {
      fileInput.accept = CUSTOM_FONT_ACCEPT;
      fileInput.multiple = true;
      fileInput.addEventListener("click", (e) => e.stopPropagation());
      fileInput.addEventListener("change", () => {
        const picked = Array.from(fileInput.files || []);
        fileInput.value = "";
        if (picked.length) void handleFilesSelected(picked);
      });
    }

    if (folderBtn) {
      folderBtn.addEventListener("click", async (e) => {
        e.preventDefault();
        e.stopPropagation();
        try {
          await openFontsFolder();
          showToast("Fonts folder opened", "info", 1800);
        } catch (err) {
          showToast(err?.message || "Could not open fonts folder", "error");
        }
      });
    }
  }

  return {
    wire,
    sync,
    refresh,
    snapSourceToActive,
  };
}
