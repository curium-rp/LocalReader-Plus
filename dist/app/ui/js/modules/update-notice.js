// Startup release notice fixed on .topbar-right (just left of #osClock).
// Appears briefly ("! v2.5") for 10 seconds and fades out while keeping the
// Updates indicator dot lit in Resources & Updates. Clicking opens the
// Resources modal directly on the Updates tab. Disabled automatically when
// LocalReader Plus runs as a FalcoType submodule.
import { fetchJSON } from "./api.js";
import { openModelManagerModal } from "./downloader.js";

const SHOW_MS = 10000;
const AFTER_HOVER_MS = 2000;
const FADE_MS = 400;
const ACTIVE_STATES = new Set(["checking", "downloading", "extracting", "syncing", "updating_deps"]);

let noticeWired = false;

export async function showUpdateNotice() {
  const chip = document.getElementById("updateNoticeBtn");
  const versionEl = document.getElementById("updateNoticeVersion");
  if (!chip || !versionEl || noticeWired) return;
  noticeWired = true;

  let timer = 0;
  let fadeTimer = 0;
  let latestNotice = null;
  let latestStatus = null;

  const isBusyOrReady = () => {
    const st = latestStatus?.state;
    return ACTIVE_STATES.has(st) || st === "ready_to_restart" || st === "restarting";
  };

  const isManagerUpdatesOpen = () => {
    const modal = document.getElementById("modelManagerModal");
    return Boolean(modal && !modal.classList.contains("hidden") && modal.dataset.activeTab === "updates");
  };

  const clearTimers = () => {
    clearTimeout(timer);
    clearTimeout(fadeTimer);
    timer = 0;
    fadeTimer = 0;
  };

  const revealChip = (label, title) => {
    clearTimers();
    versionEl.textContent = label;
    if (title) chip.title = title;
    chip.classList.remove("hidden", "leaving");
  };

  const hideChip = () => {
    if (isBusyOrReady() || isManagerUpdatesOpen()) return;
    clearTimers();
    chip.classList.add("leaving");
    fadeTimer = setTimeout(() => {
      chip.classList.add("hidden");
      chip.classList.remove("leaving");
    }, FADE_MS);
  };

  const hideAfter = (ms) => {
    clearTimeout(timer);
    if (isBusyOrReady() || isManagerUpdatesOpen()) return;
    timer = setTimeout(hideChip, ms);
  };

  const setDots = (on) => {
    document.getElementById("updatesTabDot")?.classList.toggle("hidden", !on);
    document.getElementById("topbarResourcesDot")?.classList.toggle("hidden", !on);
  };

  chip.addEventListener("click", () => {
    clearTimers();
    void openModelManagerModal("updates");
  });
  chip.addEventListener("mouseenter", () => clearTimers());
  chip.addEventListener("mouseleave", () => {
    if (!chip.classList.contains("hidden")) hideAfter(AFTER_HOVER_MS);
  });

  const modal = document.getElementById("modelManagerModal");
  if (modal) {
    new MutationObserver(() => {
      if (modal.classList.contains("hidden") && !chip.classList.contains("hidden") && !isBusyOrReady()) {
        hideAfter(AFTER_HOVER_MS);
      }
    }).observe(modal, { attributes: true, attributeFilter: ["class"] });
    modal.addEventListener("manager-tab-change", (e) => {
      if (e.detail?.tab !== "updates" && !chip.classList.contains("hidden") && !isBusyOrReady()) {
        hideAfter(AFTER_HOVER_MS);
      }
    });
  }

  const hasAttentionResult = (status) => {
    const res = status?.last_result;
    return Boolean(res && (res.deps_pending || res.status === "error" || res.status === "deps_failed" || res.status === "aborted"));
  };

  window.addEventListener("app-update-status", (e) => {
    const status = e.detail;
    if (!status) return;
    latestStatus = status;
    latestNotice = status.notice || null;
    if (status.disabled) {
      clearTimers();
      chip.classList.add("hidden");
      return;
    }

    const st = status.state || "idle";
    const pct = Math.max(0, Math.min(100, Number(status.progress || 0)));
    if (ACTIVE_STATES.has(st)) {
      revealChip(`${pct}%`, status.stage || "Updating... Click to view progress");
    } else if (st === "ready_to_restart") {
      revealChip("Restart", status.stage || "Update ready. Click to restart");
    } else if (st === "restarting") {
      revealChip("Restarting…", "Restarting application...");
    } else if (st === "error") {
      if (latestNotice?.version) {
        revealChip(latestNotice.version, "Update failed. Click to view details");
        hideAfter(SHOW_MS);
      } else {
        hideChip();
      }
    } else if (st === "idle") {
      if (!latestNotice && !hasAttentionResult(status)) {
        clearTimers();
        chip.classList.add("hidden");
        chip.classList.remove("leaving");
      }
    }
  });

  // Fast local status check: surface recovered staged updates or previous apply errors immediately.
  try {
    const status = await fetchJSON("/api/system/update/status");
    latestStatus = status;
    latestNotice = status?.notice || null;
    if (status?.disabled) return;
    if (status?.state === "ready_to_restart") {
      setDots(true);
      revealChip("Restart", status.stage || "Update ready. Click to restart");
    } else if (hasAttentionResult(status)) {
      const res = status.last_result;
      const isDeps = Boolean(res.deps_pending || res.status === "deps_failed");
      setDots(true);
      revealChip(isDeps ? "Fix deps" : "Update!", res.message || "Previous update needs attention. Click to view details");
      hideAfter(SHOW_MS);
    }
  } catch {
    // Ignore and continue to release notice check.
  }

  let notice = null;
  try {
    ({ notice } = await fetchJSON("/api/system/update-notice"));
  } catch {
    return;
  }
  if (!notice) return;

  latestNotice = notice;
  setDots(true);
  if (isBusyOrReady() || hasAttentionResult(latestStatus)) return;
  revealChip(notice.version, `New version ${notice.version} is out. Click to open Updates`);
  hideAfter(SHOW_MS);
}
