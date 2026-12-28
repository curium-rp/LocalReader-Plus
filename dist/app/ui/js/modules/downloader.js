import { state } from './state.js';
import { fetchJSON } from './api.js';
import { renderIcons, showToast } from './ui.js';

const embeddedReader = typeof window !== 'undefined' &&
    new URLSearchParams(window.location.search).get('embedded') === '1';
let modelManagementLocked = embeddedReader;
let updatesDisabled = embeddedReader;
let activeManagerTab = 'models';

const UPDATE_ACTIVE_STATES = new Set(['checking', 'downloading', 'extracting', 'syncing', 'updating_deps']);
let updatePollTimer = null;
let updatePollErrors = 0;
let latestUpdateStatus = null;
let isCheckingUpdate = false;
let lastUpdateStructureFingerprint = '';

function openExternalUrl(url) {
    if (!url) return;
    const api = window.pywebview?.api;
    if (api?.open_external) api.open_external(url);
    else window.open(url, '_blank', 'noopener');
}

function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (!n || n <= 0) return '';
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    return `${Math.max(1, Math.round(n / 1024))} KB`;
}

function escapeHtml(text) {
    return String(text ?? '').replace(/[&<>"']/g, (ch) => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
    }[ch] || ch));
}

function syncUpdatesVisibility(disabled) {
    updatesDisabled = Boolean(disabled || embeddedReader);
    const modal = document.getElementById('modelManagerModal');
    const updatesTabBtn = modal?.querySelector('[data-manager-tab="updates"]');
    if (updatesTabBtn) updatesTabBtn.classList.toggle('hidden', updatesDisabled);
    const menuLabel = document.getElementById('topbarResourcesLabel');
    if (menuLabel) {
        menuLabel.textContent = updatesDisabled ? 'Resources…' : 'Resources & Updates…';
    }
    if (updatesDisabled) {
        document.getElementById('updatesTabDot')?.classList.add('hidden');
        document.getElementById('topbarResourcesDot')?.classList.add('hidden');
        if (activeManagerTab === 'updates') setManagerTab('models');
    }
}

function hasAttentionUpdateResult(status) {
    const res = status?.last_result;
    if (!res) return false;
    return Boolean(res.deps_pending || res.status === 'error' || res.status === 'deps_failed' || res.status === 'aborted');
}

function syncUpdateIndicators(status) {
    const hasDot = Boolean(
        !updatesDisabled &&
        status &&
        !status.disabled &&
        (
            status.notice ||
            status.state === 'ready_to_restart' ||
            UPDATE_ACTIVE_STATES.has(status.state) ||
            hasAttentionUpdateResult(status)
        )
    );
    document.getElementById('updatesTabDot')?.classList.toggle('hidden', !hasDot);
    document.getElementById('topbarResourcesDot')?.classList.toggle('hidden', !hasDot);
    if (typeof window !== 'undefined' && status) {
        window.dispatchEvent(new CustomEvent('app-update-status', { detail: status }));
    }
}

function applyModelPolicy(status) {
    const wasLocked = modelManagementLocked;
    modelManagementLocked = embeddedReader || status.submodule_mode === true ||
        status.models_read_only === true || status.downloads_allowed === false;
    if (status.submodule_mode === true || embeddedReader) {
        syncUpdatesVisibility(true);
    }
    // The drawer's Manage button always opens the manager: a locked catalogue
    // is shown read-only there, and language packages are managed from it.
    for (const id of ['modelManagerBtn', 'setupBtn', 'engineMode']) {
        const control = document.getElementById(id);
        if (control) control.disabled = modelManagementLocked;
    }
    const managerButton = document.getElementById('modelManagerBtn');
    if (managerButton) {
        managerButton.hidden = modelManagementLocked;
        managerButton.style.display = modelManagementLocked ? 'none' : '';
    }
    if (modelManagementLocked) {
        for (const id of ['engineStatusPopup', 'kokoroDownloadPopup']) {
            const popup = document.getElementById(id);
            if (popup) {
                popup.classList.add('hidden');
                popup.style.display = 'none';
            }
        }
    } else if (wasLocked) {
        for (const id of ['engineStatusPopup', 'kokoroDownloadPopup']) {
            const popup = document.getElementById(id);
            if (popup) popup.style.display = '';
        }
    }
}

export function updateEngineStatusUI(status, selectedModelExists) {
    applyModelPolicy(status);
    const engineStatusDot = document.getElementById('engineStatusDot');
    const setupArea = document.getElementById('setupArea');
    const setupBtn = document.getElementById('setupBtn');
    const exportArea = document.getElementById('exportArea');
    const drawerActiveModelName = document.getElementById('drawerActiveModelName');
    const gpuStatusEl = document.getElementById('gpuStatus');
    const cpuStatusEl = document.getElementById('cpuStatus');

    const gpuReady = !!status.available_models?.['kokoro-v1.0'] || !!status.available_models?.gpu;
    const cpuReady = !!status.available_models?.['kokoro-v1.0-int8'] || !!status.available_models?.cpu;

    if (gpuStatusEl) {
        gpuStatusEl.innerHTML = `<span class="${gpuReady ? 'text-green-400 font-bold' : 'text-zinc-600'}">${gpuReady ? '✓' : '✗'}</span> fp32: Best quality`;
    }
    if (cpuStatusEl) {
        cpuStatusEl.innerHTML = `<span class="${cpuReady ? 'text-green-400 font-bold' : 'text-zinc-600'}">${cpuReady ? '✓' : '✗'}</span> int8: Faster, low RAM`;
    }

    const hasAnyModel = Object.values(status.available_models || {}).some(v => v === true);

    if (drawerActiveModelName && status.active_model) {
        const modelNames = {
            'kokoro-v1.1': 'Kokoro v1.1-zh (FP32)',
            'kokoro-v1.0': 'Kokoro v1.0 (FP32)',
            'kokoro-v1.0-int8': 'Kokoro v1.0 (INT8)'
        };
        drawerActiveModelName.textContent = modelNames[status.active_model] || status.active_model;
    }

    const setEngineDot = (className) => {
        if (engineStatusDot) engineStatusDot.className = `sidebar-status-dot ${className}`;
    };

    if (status.engine_owner === 'localreader') {
        setEngineDot("w-2.5 h-2.5 rounded-full bg-yellow-500");
        if (setupArea) setupArea.style.display = 'none';
        if (exportArea) exportArea.style.display = 'none';
        if (drawerActiveModelName) drawerActiveModelName.textContent = 'LocalReader';
    } else if (status.is_downloading) {
        setEngineDot("w-2.5 h-2.5 rounded-full bg-blue-500 animate-pulse");
        if (exportArea) exportArea.style.display = 'none';
        if (setupArea) setupArea.style.display = 'block';
        if (setupBtn) {
            setupBtn.disabled = true;
            const pct = status.download_progress ? ` (${status.download_progress}%)` : '';
            setupBtn.innerHTML = `<i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i><span class="text-xs font-bold">Downloading${pct}...</span>`;
        }
        renderIcons();
    } else if (status.is_loading && hasAnyModel) {
        setEngineDot("w-2.5 h-2.5 rounded-full bg-yellow-500 animate-pulse");
        if (setupArea) setupArea.style.display = 'none';
        if (exportArea) exportArea.style.display = 'none';
    } else if (status.model_loaded) {
        setEngineDot("w-2.5 h-2.5 rounded-full bg-green-500 shadow-[0_0_8px_rgba(34,197,94,0.6)]");
        if (setupArea) setupArea.style.display = 'none';
        if (state.currentDoc) {
            if (exportArea) exportArea.style.display = 'block';
        } else {
            if (exportArea) exportArea.style.display = 'none';
        }
    } else {
        setEngineDot("w-2.5 h-2.5 rounded-full bg-red-600");
        if (exportArea) exportArea.style.display = 'none';
        if (setupArea) setupArea.style.display = 'block';
        if (setupBtn) {
            setupBtn.disabled = false;
            setupBtn.innerHTML = '<i data-lucide="download-cloud" class="w-3.5 h-3.5"></i><span class="text-xs font-bold">Setup Voice Engine</span>';
        }
        renderIcons();
    }
    if (modelManagementLocked) {
        if (setupArea) setupArea.style.display = 'none';
        if (setupBtn) setupBtn.disabled = true;
        if (engineStatusDot) engineStatusDot.title = status.last_error ||
            (status.engine_owner === 'localreader' ? 'TTS assigned to LocalReader' : 'FalcoType shared model');
    } else if (engineStatusDot) {
        engineStatusDot.title = status.last_error || '';
    }
}

// --- Initial Setup / Legacy Popup Handling ---
export function showInt8WarningModal(onConfirm) {
    let modal = document.getElementById("int8WarningModal");
    if (!modal) {
        modal = document.createElement("div");
        modal.id = "int8WarningModal";
        modal.className = "fixed inset-0 z-[9999] flex items-center justify-center bg-black/70 backdrop-blur-sm p-4";
        document.body.appendChild(modal);
    }
    modal.innerHTML = `
      <div class="bg-zinc-900 border border-zinc-700 rounded-xl p-5 max-w-md w-full shadow-2xl space-y-4 text-white">
        <div class="flex items-center gap-2.5 text-amber-400 font-bold text-sm">
          <svg class="w-5 h-5 flex-shrink-0" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z"/>
          </svg>
          <span>Hardware Acceleration Notice</span>
        </div>
        <div class="text-xs text-zinc-300 leading-relaxed space-y-2">
          <p>Please try <strong class="text-green-400">FP32</strong> first!</p>
          <p>The <strong class="text-zinc-100">INT8</strong> model requires specialized CPU hardware acceleration (<code class="bg-zinc-800 px-1 py-0.5 rounded text-zinc-300 font-mono text-[11px]">AVX-512 VNNI</code>). Without it, INT8 is actually <span class="text-red-400 font-semibold">slower and uses more CPU</span> than FP32.</p>
        </div>
        <div class="flex items-center justify-end gap-2.5 pt-2 text-xs">
          <button id="int8CancelBtn" class="py-1.5 px-3.5 bg-zinc-800 hover:bg-zinc-700 text-zinc-300 rounded-lg transition-colors font-medium">
            Cancel
          </button>
          <button id="int8ConfirmBtn" class="py-1.5 px-3.5 bg-amber-600 hover:bg-amber-500 text-white rounded-lg transition-colors font-semibold shadow-md shadow-amber-900/20">
            Download INT8 Anyway
          </button>
        </div>
      </div>
    `;
    modal.classList.remove("hidden");

    const close = () => modal.classList.add("hidden");

    modal.querySelector("#int8ConfirmBtn").onclick = () => {
        close();
        if (onConfirm) onConfirm();
    };
    modal.querySelector("#int8CancelBtn").onclick = () => {
        close();
    };
    modal.onclick = (e) => {
        if (e.target === modal) close();
    };
}

export async function startKokoroDownload(modelType) {
    if (modelManagementLocked) {
        showToast('Models are managed by FalcoType');
        return;
    }
    if (modelType !== "gpu" && modelType !== "cpu") return;
    if (typeof navigator !== "undefined" && navigator.onLine === false) {
        showToast("No internet connection. Please check your network.");
        return;
    }
    try {
        await fetchJSON(`/api/system/setup?model_type=${modelType}`, { method: "POST" });
        showToast(modelType === "gpu" ? "Downloading FP32 model..." : "Downloading INT8 model...");
    } catch (e) {
        const errMsg = (typeof navigator !== "undefined" && !navigator.onLine)
            ? "No internet connection. Please check your network."
            : (e.message || "Download failed");
        showToast(errMsg);
    }
}

let engineDownloadWired = false;
export function wireEngineDownloadPopup() {
    if (engineDownloadWired) return;
    engineDownloadWired = true;
    const onPick = (e) => {
        e.stopPropagation();
        if (modelManagementLocked) return;
        const btn = e.target.closest("[data-download-model]");
        if (!btn || btn.disabled) return;
        const modelType = btn.dataset.downloadModel;
        const popup = e.currentTarget;
        if (popup) popup.classList.add("hidden");

        if (modelType === "cpu") {
            showInt8WarningModal(
                () => startKokoroDownload("cpu")
            );
        } else {
            startKokoroDownload("gpu");
        }
    };
    document.getElementById("engineStatusPopup")?.addEventListener("click", onPick);
    document.getElementById("kokoroDownloadPopup")?.addEventListener("click", onPick);
}

// --- Resources Manager Modal (Voice Models / Languages / Updates) ---
let modelManagerPollTimer = null;
let restartClosePrepared = false;
let isRequestingRestart = false;

function isManagerOpen() {
    const modal = document.getElementById('modelManagerModal');
    return Boolean(modal && !modal.classList.contains('hidden'));
}

function startModelManagerPoll() {
    stopModelManagerPoll();
    modelManagerPollTimer = setInterval(async () => {
        if (!isManagerOpen() || activeManagerTab !== 'models') {
            stopModelManagerPoll();
            return;
        }
        await refreshModelManagerData();
    }, 1000);
}

function stopModelManagerPoll() {
    if (modelManagerPollTimer) {
        clearInterval(modelManagerPollTimer);
        modelManagerPollTimer = null;
    }
}

function stopUpdatePoll() {
    if (updatePollTimer) {
        clearTimeout(updatePollTimer);
        updatePollTimer = null;
    }
}

function scheduleUpdatePoll(delayMs = 500) {
    stopUpdatePoll();
    updatePollTimer = setTimeout(async () => {
        updatePollTimer = null;
        const st = await refreshUpdatesPanel({ silentOnError: true });
        if (!st) {
            const wasActive = Boolean(latestUpdateStatus && (UPDATE_ACTIVE_STATES.has(latestUpdateStatus.state) || latestUpdateStatus.state === 'restarting'));
            if (wasActive && updatePollErrors < 5) {
                updatePollErrors += 1;
                scheduleUpdatePoll(1000);
            }
            return;
        }
        updatePollErrors = 0;
        if (st.disabled) return;
        const busy = UPDATE_ACTIVE_STATES.has(st.state);
        if (busy) {
            scheduleUpdatePoll(450);
        } else if (st.state === 'restarting') {
            scheduleUpdatePoll(1000);
        }
    }, delayMs);
}

export function setManagerTab(requestedTab = 'models') {
    const modal = document.getElementById('modelManagerModal');
    if (!modal) return 'models';

    let nextTab = typeof requestedTab === 'string' ? requestedTab : 'models';
    const requestedBtn = modal.querySelector(`[data-manager-tab="${nextTab}"]`);
    if (!requestedBtn || requestedBtn.classList.contains('hidden')) {
        nextTab = 'models';
    }
    if (nextTab === 'updates' && updatesDisabled) {
        nextTab = 'models';
    }

    activeManagerTab = nextTab;
    modal.dataset.activeTab = nextTab;

    modal.querySelectorAll('[data-manager-tab]').forEach((btn) => {
        const on = btn.dataset.managerTab === nextTab;
        btn.classList.toggle('is-on', on);
        btn.setAttribute('aria-selected', String(on));
    });

    modal.querySelectorAll('[data-manager-panel]').forEach((panel) => {
        panel.classList.toggle('hidden', panel.dataset.managerPanel !== nextTab);
    });

    modal.dispatchEvent(new CustomEvent('manager-tab-change', { detail: { tab: nextTab } }));

    if (isManagerOpen()) {
        if (nextTab === 'models') {
            refreshModelManagerData();
            startModelManagerPoll();
        } else {
            stopModelManagerPoll();
        }
        if (nextTab === 'updates') {
            refreshUpdatesPanel();
        }
    }
    return nextTab;
}

export async function openModelManagerModal(initialTab = 'models') {
    const modal = document.getElementById('modelManagerModal');
    if (!modal) return;
    const requested = typeof initialTab === 'string' ? initialTab : 'models';
    modal.classList.remove('hidden');
    if (latestUpdateStatus === null && !updatesDisabled && requested !== 'updates') {
        await refreshUpdatesPanel();
    }
    setManagerTab(requested);
    renderIcons();
}

export function closeModelManagerModal() {
    const modal = document.getElementById('modelManagerModal');
    if (modal) modal.classList.add('hidden');
    stopModelManagerPoll();
    // Keep polling in the background while an update job is active or restarting so the topbar chip stays live.
    if (!latestUpdateStatus || (!UPDATE_ACTIVE_STATES.has(latestUpdateStatus.state) && latestUpdateStatus.state !== 'restarting')) {
        stopUpdatePoll();
    }
}

export async function refreshUpdatesPanel({ silentOnError = false } = {}) {
    if (updatesDisabled) return null;
    try {
        const status = await fetchJSON('/api/system/update/status');
        latestUpdateStatus = status;
        if (restartClosePrepared && status?.state !== 'restarting') {
            restartClosePrepared = false;
            window.__falcoCancelClose?.();
        }
        if (status?.disabled) {
            syncUpdatesVisibility(true);
            return status;
        }
        syncUpdatesVisibility(false);
        syncUpdateIndicators(status);
        renderUpdatesPanel(status);
        if ((UPDATE_ACTIVE_STATES.has(status.state) || status.state === 'restarting') && !updatePollTimer) {
            scheduleUpdatePoll(status.state === 'restarting' ? 1000 : 450);
        }
        return status;
    } catch (e) {
        if (e?.status === 403 || e?.status === 404) {
            syncUpdatesVisibility(true);
            return null;
        }
        if (!silentOnError) {
            const panel = document.getElementById('managerPanelUpdates');
            if (panel) {
                panel.innerHTML = `<div class="updates-card"><p class="text-xs text-red-400">Could not load update status.</p></div>`;
                lastUpdateStructureFingerprint = '';
            }
        }
        return null;
    }
}

function getUpdateStructureFingerprint(status) {
    return JSON.stringify({
        state: status.state || 'idle',
        job: status.job || '',
        error: status.error || '',
        check_status: status.check_status || '',
        check_error: status.check_error || '',
        releases_url: status.releases_url || '',
        deferred_apply: Boolean(status.deferred_apply),
        disabled: Boolean(status.disabled),
        dev_checkout: Boolean(status.dev_checkout),
        installer_managed: Boolean(status.installer_managed),
        git_managed: Boolean(status.git_managed),
        update_mode: status.update_mode || '',
        app_name: status.app_name || '',
        current_version: status.current_version || '',
        notice: status.notice || null,
        last_result: status.last_result || null,
        isCheckingUpdate,
    });
}

function renderUpdatesPanel(status) {
    const panel = document.getElementById('managerPanelUpdates');
    if (!panel || !status) return;

    const st = status.state || 'idle';
    const job = status.job || '';
    const pct = Math.max(0, Math.min(100, Number(status.progress || 0)));
    const anyBusy = UPDATE_ACTIVE_STATES.has(st) || st === 'restarting';
    const appBusy = anyBusy && job === 'app';
    const depsBusy = anyBusy && job === 'deps';

    const structureFingerprint = getUpdateStructureFingerprint(status);
    if (structureFingerprint === lastUpdateStructureFingerprint && panel.childElementCount > 0) {
        // Only progress/stage changed while staying in the same active state: update in-place without wiping DOM/focus.
        if (appBusy) {
            const badge = panel.querySelector('[data-updates-app-badge]');
            if (badge) badge.textContent = st === 'restarting' ? 'Restarting…' : `Updating ${pct}%`;
            const desc = panel.querySelector('[data-updates-app-desc]');
            if (desc) desc.textContent = status.stage || 'Updating application...';
            const fill = panel.querySelector('[data-updates-app-fill]');
            if (fill) fill.style.width = `${pct}%`;
            const btnLabel = panel.querySelector('[data-updates-app-btn-label]');
            if (btnLabel) btnLabel.textContent = st === 'restarting' ? 'Restarting…' : `Updating (${pct}%)…`;
        } else if (depsBusy) {
            const badge = panel.querySelector('[data-updates-deps-badge]');
            if (badge) badge.textContent = st === 'restarting' ? 'Restarting…' : `Updating ${pct}%`;
            const desc = panel.querySelector('[data-updates-deps-desc]');
            if (desc) desc.textContent = status.stage || 'Upgrading Python dependencies...';
            const fill = panel.querySelector('[data-updates-deps-fill]');
            if (fill) fill.style.width = `${pct}%`;
        }
        return;
    }
    lastUpdateStructureFingerprint = structureFingerprint;

    const notice = status.notice || null;
    const appReady = st === 'ready_to_restart' && job === 'app';
    const depsReady = st === 'ready_to_restart' && job === 'deps';
    const appError = st === 'error' && job === 'app';
    const depsError = st === 'error' && job === 'deps';
    const deferred = Boolean(status.deferred_apply);

    const releaseUrl = notice?.url || status.releases_url || '';
    const appName = status.app_name || 'App';
    const currentVer = status.current_version || '';
    const installerManaged = Boolean(status.installer_managed);
    const gitManaged = Boolean(status.git_managed);

    // --- App Update Card status badge & copy ---
    let appBadgeHtml = `<span class="updates-badge updates-badge-muted" data-updates-app-badge>Current ${escapeHtml(currentVer)}</span>`;
    let appSummary = 'Check GitHub Releases for newer versions, or open the release page directly.';
    let appNote = '';

    if (appBusy) {
        appBadgeHtml = `<span class="updates-badge updates-badge-blue" data-updates-app-badge>${st === 'restarting' ? 'Restarting…' : `Updating ${pct}%`}</span>`;
        appSummary = status.stage || 'Updating application...';
    } else if (appReady) {
        appBadgeHtml = `<span class="updates-badge updates-badge-green" data-updates-app-badge>Restart Required</span>`;
        appSummary = status.stage || 'Update ready. Restart to finish.';
    } else if (appError) {
        appBadgeHtml = `<span class="updates-badge updates-badge-red" data-updates-app-badge>Update Failed</span>`;
        appSummary = 'The in-app update did not finish. You can retry or download from the Release Page.';
    } else if (notice) {
        appBadgeHtml = `<span class="updates-badge updates-badge-amber" data-updates-app-badge>${escapeHtml(notice.version)} Available</span>`;
        const sizeStr = formatBytes(notice.zip_size);
        appSummary = !installerManaged && !gitManaged && notice.zip_name
            ? `${currentVer} → ${notice.version} · ${notice.zip_name}${sizeStr ? ` (${sizeStr})` : ''}`
            : `${currentVer} → ${notice.version} is available on GitHub${gitManaged ? ' (Git checkout)' : ''}.`;
        if (installerManaged) {
            appNote = 'Installed via Windows installer (.exe). Download and run the latest installer from the Release Page to update — your .venv, models, and settings are preserved.';
        } else if (gitManaged) {
            appNote = 'Git repository detected — updates via git command (pinned to the release commit, fast-forward only) and upgrades dependencies on Restart. Settings, models, and .venv are preserved.';
        } else if (!notice.can_auto_update) {
            appNote = 'No .zip package is attached to this release. Download from the Release Page instead.';
        } else if (deferred) {
            appNote = 'Downloads now; files and dependencies apply when you click Restart. Settings, models, and .venv are preserved.';
        } else {
            appNote = 'Downloads and updates code & dependencies in place. Settings, models, and .venv are preserved.';
        }
    } else if (status.check_status === 'up_to_date') {
        appBadgeHtml = `<span class="updates-badge updates-badge-green" data-updates-app-badge>Up to Date</span>`;
        appSummary = `${appName} ${currentVer} is the latest release.`;
    } else if (status.check_status === 'rate_limited') {
        appBadgeHtml = `<span class="updates-badge updates-badge-amber" data-updates-app-badge>Rate Limited</span>`;
        appSummary = status.check_error || 'GitHub API rate limit reached. Try again later or open the Release Page.';
    } else if (status.check_status === 'not_found') {
        appBadgeHtml = `<span class="updates-badge updates-badge-muted" data-updates-app-badge>No Releases</span>`;
        appSummary = status.check_error || 'No releases published yet on GitHub.';
    } else if (status.check_status === 'offline') {
        appBadgeHtml = `<span class="updates-badge updates-badge-muted" data-updates-app-badge>Offline</span>`;
        appSummary = 'Could not reach GitHub Releases. Check your connection or open the Release Page.';
    }

    const canStartAppUpdate = Boolean(notice && (gitManaged || notice.can_auto_update) && !installerManaged && !anyBusy && !depsReady);
    let appPrimaryBtnHtml = '';
    if (appReady) {
        appPrimaryBtnHtml = `
            <button type="button" class="updates-btn updates-btn-success" data-update-action="restart">
                <i data-lucide="rotate-cw" class="w-3.5 h-3.5"></i>
                <span>${deferred ? 'Restart & Finish Update' : 'Restart Now'}</span>
            </button>
        `;
    } else if (appBusy) {
        appPrimaryBtnHtml = `
            <button type="button" class="updates-btn updates-btn-primary" disabled>
                <i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i>
                <span data-updates-app-btn-label>${st === 'restarting' ? 'Restarting…' : `Updating (${pct}%)…`}</span>
            </button>
        `;
    } else if (notice && installerManaged && releaseUrl) {
        appPrimaryBtnHtml = `
            <button type="button" class="updates-btn updates-btn-primary" data-update-action="release" data-release-url="${escapeHtml(releaseUrl)}">
                <i data-lucide="external-link" class="w-3.5 h-3.5"></i>
                <span>Download Installer (.exe)</span>
            </button>
        `;
    } else if (notice && gitManaged) {
        appPrimaryBtnHtml = `
            <button type="button" class="updates-btn updates-btn-primary" data-update-action="start-app" ${canStartAppUpdate ? '' : 'disabled'}>
                <i data-lucide="git-branch" class="w-3.5 h-3.5"></i>
                <span>${appError ? 'Retry Git Update' : 'Update via Git'}</span>
            </button>
        `;
    } else if (notice && notice.can_auto_update && !installerManaged) {
        appPrimaryBtnHtml = `
            <button type="button" class="updates-btn updates-btn-primary" data-update-action="start-app" ${canStartAppUpdate ? '' : 'disabled'}>
                <i data-lucide="download" class="w-3.5 h-3.5"></i>
                <span>${appError ? 'Retry Update' : 'Update in App'}</span>
            </button>
        `;
    }

    // --- Dependencies Card status badge & copy ---
    let depsBadgeHtml = `<span class="updates-badge updates-badge-muted" data-updates-deps-badge>uv</span>`;
    let depsSummary = deferred
        ? 'Upgrade Python packages in .venv from requirements.txt via uv. Checks uv now, then upgrades packages and relaunches on Restart.'
        : 'Upgrade Python packages in .venv from requirements.txt via uv without reinstalling the app.';

    if (depsBusy) {
        depsBadgeHtml = `<span class="updates-badge updates-badge-blue" data-updates-deps-badge>${st === 'restarting' ? 'Restarting…' : `Updating ${pct}%`}</span>`;
        depsSummary = status.stage || 'Upgrading Python dependencies...';
    } else if (depsReady) {
        depsBadgeHtml = `<span class="updates-badge updates-badge-green" data-updates-deps-badge>Restart Required</span>`;
        depsSummary = status.stage || 'Dependencies ready. Restart to finish.';
    } else if (depsError) {
        depsBadgeHtml = `<span class="updates-badge updates-badge-red" data-updates-deps-badge>Failed</span>`;
        depsSummary = 'Dependency upgrade did not finish. See error details below.';
    }

    const canStartDeps = Boolean(!anyBusy && !appReady);
    let depsActionBtnHtml = '';
    if (depsReady) {
        depsActionBtnHtml = `
            <button type="button" class="updates-btn updates-btn-success" data-update-action="restart">
                <i data-lucide="rotate-cw" class="w-3.5 h-3.5"></i>
                <span>${deferred ? 'Restart & Update' : 'Restart Now'}</span>
            </button>
        `;
    } else if (depsBusy) {
        depsActionBtnHtml = `
            <button type="button" class="updates-btn updates-btn-secondary" disabled>
                <i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i>
                <span>${st === 'restarting' ? 'Restarting…' : 'Updating…'}</span>
            </button>
        `;
    } else {
        depsActionBtnHtml = `
            <button type="button" class="updates-btn updates-btn-secondary" data-update-action="start-deps" ${canStartDeps ? '' : 'disabled'}>
                <i data-lucide="package-check" class="w-3.5 h-3.5"></i>
                <span>${depsError ? 'Retry Dependencies' : 'Update Dependencies'}</span>
            </button>
        `;
    }

    let lastResultCardHtml = '';
    const lastResult = status.last_result || null;
    if (lastResult && typeof lastResult === 'object') {
        const resStatus = lastResult.status || '';
        const isDepsPending = Boolean(lastResult.deps_pending || resStatus === 'deps_failed');
        const isOk = resStatus === 'ok' && !isDepsPending;
        let resBadgeClass = 'updates-badge-red';
        let resBadgeLabel = 'Update Not Applied';
        if (isOk) {
            resBadgeClass = 'updates-badge-green';
            resBadgeLabel = 'Updated';
        } else if (isDepsPending) {
            resBadgeClass = 'updates-badge-amber';
            resBadgeLabel = 'Dependencies Pending';
        } else if (lastResult.rolled_back) {
            resBadgeClass = 'updates-badge-red';
            resBadgeLabel = 'Update Rolled Back';
        }
        const resMsg = lastResult.message || (isOk ? 'Update completed successfully.' : 'Previous update did not complete.');
        const retryDepsBtn = isDepsPending
            ? `
                <button type="button" class="updates-btn updates-btn-primary" data-update-action="start-deps" ${canStartDeps ? '' : 'disabled'}>
                    <i data-lucide="package-check" class="w-3.5 h-3.5"></i>
                    <span>Retry Dependencies</span>
                </button>
            `
            : '';
        lastResultCardHtml = `
            <div class="updates-card ${isOk ? '' : 'updates-card-highlight'}">
                <div class="updates-card-head">
                    <div class="updates-card-title-row">
                        <span class="updates-card-title">Last Update Result</span>
                        <span class="updates-badge ${resBadgeClass}">${escapeHtml(resBadgeLabel)}</span>
                    </div>
                    <div class="updates-card-tools">
                        ${retryDepsBtn}
                        <button type="button" class="updates-btn updates-btn-ghost" data-update-action="dismiss-result">
                            <span>Dismiss</span>
                        </button>
                    </div>
                </div>
                <p class="updates-card-desc">${escapeHtml(resMsg)}</p>
                ${!isOk && lastResult.error ? `<pre class="updates-error-box">${escapeHtml(lastResult.error)}</pre>` : ''}
            </div>
        `;
    }

    panel.innerHTML = `
        ${lastResultCardHtml}
        <div class="updates-card ${notice || appReady ? 'updates-card-highlight' : ''}">
            <div class="updates-card-head">
                <div class="updates-card-title-row">
                    <span class="updates-card-title">${escapeHtml(appName)}</span>
                    <span class="updates-ver-tag">${escapeHtml(currentVer)}</span>
                    ${appBadgeHtml}
                </div>
                <div class="updates-card-tools">
                    ${releaseUrl ? `
                        <button type="button" class="updates-btn updates-btn-ghost" data-update-action="release" data-release-url="${escapeHtml(releaseUrl)}" title="Open GitHub Releases page">
                            <i data-lucide="external-link" class="w-3.5 h-3.5"></i>
                            <span>Release Page</span>
                        </button>
                    ` : ''}
                    <button type="button" class="updates-btn updates-btn-secondary" data-update-action="check" ${anyBusy || appReady || isCheckingUpdate ? 'disabled' : ''}>
                        <i data-lucide="${isCheckingUpdate ? 'loader-2' : 'refresh-cw'}" class="w-3.5 h-3.5 ${isCheckingUpdate ? 'animate-spin' : ''}"></i>
                        <span>${isCheckingUpdate ? 'Checking…' : 'Check for Updates'}</span>
                    </button>
                </div>
            </div>
            <p class="updates-card-desc" data-updates-app-desc>${escapeHtml(appSummary)}</p>
            ${appNote ? `<p class="updates-card-note">${escapeHtml(appNote)}</p>` : ''}
            ${appBusy || appReady ? `
                <div class="updates-progress-track">
                    <div class="updates-progress-fill" data-updates-app-fill style="width: ${appReady ? 100 : pct}%"></div>
                </div>
            ` : ''}
            ${appError && status.error ? `<pre class="updates-error-box">${escapeHtml(status.error)}</pre>` : ''}
            ${appPrimaryBtnHtml ? `<div class="updates-card-footer">${appPrimaryBtnHtml}</div>` : ''}
        </div>

        <div class="updates-card ${depsReady ? 'updates-card-highlight' : ''}">
            <div class="updates-card-head">
                <div class="updates-card-title-row">
                    <span class="updates-card-title">Python Dependencies</span>
                    ${depsBadgeHtml}
                </div>
                <div class="updates-card-tools">
                    ${depsActionBtnHtml}
                </div>
            </div>
            <p class="updates-card-desc" data-updates-deps-desc>${escapeHtml(depsSummary)}</p>
            ${depsBusy || depsReady ? `
                <div class="updates-progress-track">
                    <div class="updates-progress-fill" data-updates-deps-fill style="width: ${depsReady ? 100 : pct}%"></div>
                </div>
            ` : ''}
            ${depsError && status.error ? `<pre class="updates-error-box">${escapeHtml(status.error)}</pre>` : ''}
        </div>
    `;

    renderIcons();
    wireUpdatesPanelActions(panel);
}

function wireUpdatesPanelActions(panel) {
    panel.querySelectorAll('[data-update-action]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            const action = btn.dataset.updateAction;
            if (action === 'release') {
                openExternalUrl(btn.dataset.releaseUrl);
                return;
            }
            if (action === 'check') {
                if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                    showToast('No internet connection. Please check your network.');
                    return;
                }
                isCheckingUpdate = true;
                lastUpdateStructureFingerprint = '';
                renderUpdatesPanel(latestUpdateStatus || {});
                try {
                    const next = await fetchJSON('/api/system/update/check', { method: 'POST' });
                    latestUpdateStatus = next;
                    syncUpdateIndicators(next);
                } catch (err) {
                    showToast(err.message || 'Could not check for updates.');
                } finally {
                    isCheckingUpdate = false;
                    lastUpdateStructureFingerprint = '';
                    if (latestUpdateStatus) renderUpdatesPanel(latestUpdateStatus);
                }
                return;
            }
            if (action === 'start-app') {
                if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                    showToast('No internet connection. Please check your network.');
                    return;
                }
                try {
                    const next = await fetchJSON('/api/system/update/start', { method: 'POST' });
                    latestUpdateStatus = next;
                    lastUpdateStructureFingerprint = '';
                    updatePollErrors = 0;
                    syncUpdateIndicators(next);
                    renderUpdatesPanel(next);
                    scheduleUpdatePoll(450);
                } catch (err) {
                    showToast(err.message || 'Could not start update.');
                    await refreshUpdatesPanel();
                }
                return;
            }
            if (action === 'start-deps') {
                if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                    showToast('No internet connection. Please check your network.');
                    return;
                }
                try {
                    const next = await fetchJSON('/api/system/update/deps', { method: 'POST' });
                    latestUpdateStatus = next;
                    lastUpdateStructureFingerprint = '';
                    updatePollErrors = 0;
                    syncUpdateIndicators(next);
                    renderUpdatesPanel(next);
                    scheduleUpdatePoll(450);
                } catch (err) {
                    showToast(err.message || 'Could not start dependency update.');
                    await refreshUpdatesPanel();
                }
                return;
            }
            if (action === 'dismiss-result') {
                try {
                    const next = await fetchJSON('/api/system/update/dismiss-result', { method: 'POST' });
                    latestUpdateStatus = next;
                    lastUpdateStructureFingerprint = '';
                    syncUpdateIndicators(next);
                    renderUpdatesPanel(next);
                } catch (err) {
                    showToast(err.message || 'Could not dismiss update notice.');
                }
                return;
            }
            if (action === 'restart') {
                if (isRequestingRestart) return;
                isRequestingRestart = true;
                btn.disabled = true;
                const api = window.pywebview?.api;
                let preparedClose = false;
                try {
                    if (api?.close && typeof window.__falcoPrepareClose === 'function') {
                        const saved = await window.__falcoPrepareClose();
                        if (!saved) {
                            showToast('Could not save pending settings; restart cancelled.');
                            return;
                        }
                        preparedClose = true;
                        restartClosePrepared = true;
                    }
                    const next = await fetchJSON('/api/system/update/restart', { method: 'POST' });
                    latestUpdateStatus = next;
                    lastUpdateStructureFingerprint = '';
                    syncUpdateIndicators(next);
                    renderUpdatesPanel(next);
                    scheduleUpdatePoll(1000);
                    if (api?.close) {
                        setTimeout(() => {
                            Promise.resolve()
                                .then(() => api.close())
                                .catch(() => {
                                    if (restartClosePrepared) {
                                        restartClosePrepared = false;
                                        window.__falcoCancelClose?.();
                                    }
                                    showToast('Could not close window automatically. Close the app manually to finish applying.');
                                });
                        }, 150);
                    } else {
                        showToast('Update scheduled. Close the app window/process now to finish applying.');
                    }
                } catch (err) {
                    if (preparedClose) {
                        restartClosePrepared = false;
                        window.__falcoCancelClose?.();
                    }
                    showToast(err.message || 'Could not restart.');
                    await refreshUpdatesPanel();
                } finally {
                    isRequestingRestart = false;
                    if (btn.isConnected && latestUpdateStatus?.state !== 'restarting') {
                        btn.disabled = false;
                    }
                }
            }
        });
    });
}

export async function refreshModelManagerData() {
    try {
        const data = await fetchJSON('/api/system/models');
        renderModelManagerCatalog(data);
    } catch (e) {
        console.error('Failed to fetch model catalog:', e);
        const statusMsg = document.getElementById('modelManagerStatusMsg');
        if (statusMsg) statusMsg.textContent = 'Failed to load model catalog';
    }
}

let _lastModelCatalogFingerprint = null;
let _wasDownloading = false;
let _lastReportedError = null;

function getModelCatalogFingerprint(data) {
    // Captures everything that changes card structure: install state, active model, download target, error
    return JSON.stringify({
        readOnly: data.models_read_only,
        downloadsAllowed: data.downloads_allowed,
        active: data.active_model,
        models: (data.models || []).map((m) => ({
            id: m.id,
            installed: m.installed,
            is_active: m.is_active,
            disk_size_mb: m.disk_size_mb,
            download_size_mb: m.download_size_mb,
            voices_already_installed: m.voices_already_installed,
        })),
        is_loading: data.is_loading,
        is_downloading: data.is_downloading,
        downloading_model: data.downloading_model,
        last_error: data.last_error,
    });
}

function buildCardHtml(model, data) {
    // isActive requires the model to be both installed on disk AND the active engine.
    // On fresh/freeze start the backend returns is_active=false for all uninstalled models.
    const isActive = Boolean(model.installed && model.is_active);
    const isDownloading = data.is_downloading && data.downloading_model === model.id;

    const langBadges = (model.languages || [])
        .map((lang) => `<span class="px-1.5 py-0.5 rounded text-[10px] bg-zinc-800 text-zinc-400 font-medium">${lang}</span>`)
        .join(' ');

    let tagBadge = '';
    if (model.id === 'kokoro-v1.0') {
        tagBadge = `<span class="px-1.5 py-0.5 rounded text-[10px] font-bold bg-green-500/20 text-green-400 border border-green-500/40">Recommended</span>`;
    } else if (model.id === 'kokoro-v1.0-int8') {
        tagBadge = `<span class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-zinc-800 text-zinc-400 border border-zinc-700">Fast / Low RAM</span>`;
    } else if (model.id === 'kokoro-v1.1') {
        tagBadge = `<span class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-amber-500/15 text-amber-300 border border-amber-500/30">Optional (ZH/EN)</span>`;
    }

    const dlSize = model.download_size_mb ?? model.total_size_mb;
    const hasSharedVoicesReady = !model.installed && model.voices_already_installed;

    let actionHtml = '';
    if (data.models_read_only && !isActive) {
        actionHtml = `<span class="text-xs text-zinc-400">${model.installed ? 'Shared model' : 'Not installed'}</span>`;
    } else if (isActive) {
        // In Use: show badge only. No delete button — user must switch first.
        actionHtml = `
            <span class="px-3 py-1.5 rounded-lg text-xs font-bold bg-green-500/20 text-green-400 border border-green-500/40 flex items-center gap-1.5">
                <i data-lucide="check" class="w-3.5 h-3.5"></i>
                <span>In Use</span>
            </span>
        `;
    } else if (model.installed) {
        actionHtml = `
            <div class="flex items-center gap-2">
                <button
                    type="button"
                    class="btn-select-model px-3 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-xs font-semibold transition-colors flex items-center gap-1.5 shadow-md shadow-blue-900/20"
                    data-model-id="${model.id}"
                    ${data.is_loading || data.is_downloading ? 'disabled' : ''}
                >
                    <i data-lucide="check-circle" class="w-3.5 h-3.5"></i>
                    <span>Use Model</span>
                </button>
                <button
                    type="button"
                    class="btn-delete-model p-1.5 text-zinc-400 hover:text-red-400 hover:bg-red-500/10 rounded-lg transition-colors"
                    data-model-id="${model.id}"
                    title="Delete model files"
                    ${data.is_loading || data.is_downloading ? 'disabled' : ''}
                >
                    <i data-lucide="trash-2" class="w-4 h-4"></i>
                </button>
            </div>
        `;
    } else if (isDownloading) {
        const pctText = data.download_progress ? ` (${data.download_progress}%)` : '';
        actionHtml = `
            <span class="px-3 py-1.5 rounded-lg text-xs font-bold bg-blue-500/20 text-blue-400 border border-blue-500/40 flex items-center gap-1.5 animate-pulse">
                <i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i>
                <span>Downloading${pctText}...</span>
            </span>
        `;
    } else {
        const sharedVoiceNote = hasSharedVoicesReady ? ' <span class="text-[10px] text-zinc-400 font-normal">(voices ready)</span>' : '';
        actionHtml = `
            <button
                type="button"
                class="btn-download-model px-3 py-1.5 bg-zinc-800 hover:bg-zinc-700 text-zinc-200 border border-zinc-700 rounded-lg text-xs font-semibold transition-colors flex items-center gap-1.5"
                data-model-id="${model.id}"
                ${data.is_downloading ? 'disabled' : ''}
            >
                <i data-lucide="download" class="w-3.5 h-3.5"></i>
                <span>Download (${dlSize} MB)${sharedVoiceNote}</span>
            </button>
        `;
    }

    const sizeBadgeHtml = model.installed
        ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-emerald-950 text-emerald-400 border border-emerald-800">Installed (${model.disk_size_mb} MB)</span>`
        : hasSharedVoicesReady
        ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-zinc-800/80 text-zinc-400" title="Voice pack already downloaded, only ${dlSize} MB model weights needed">${dlSize} MB (voices shared)</span>`
        : `<span class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-zinc-800/80 text-zinc-500">${dlSize} MB</span>`;

    return {
        cardClass: `p-4 rounded-xl border transition-all ${
            isActive
                ? 'bg-zinc-900/90 border-blue-500/50 shadow-lg shadow-blue-500/5'
                : 'bg-zinc-900/40 border-zinc-800 hover:border-zinc-700'
        }`,
        innerHTML: `
            <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div class="space-y-1">
                    <div class="flex items-center gap-2">
                        <span class="font-bold text-sm text-zinc-100">${model.name}</span>
                        <span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-bold bg-zinc-800 text-blue-400 border border-zinc-700">
                            ${model.precision}
                        </span>
                        ${tagBadge}
                        ${sizeBadgeHtml}
                    </div>
                    <p class="text-xs text-zinc-400">${model.description}</p>
                    <div class="flex flex-wrap items-center gap-1.5 pt-1">
                        <span class="text-[10px] font-semibold text-zinc-500">${model.voice_count} voices:</span>
                        ${langBadges}
                    </div>
                </div>
                <div class="shrink-0 flex items-center sm:self-center">
                    ${actionHtml}
                </div>
            </div>
        `,
    };
}

function wireCardListHandlers(cardList, data) {
    cardList.querySelectorAll('.btn-select-model').forEach((btn) => {
        btn.onclick = async () => {
            const modelId = btn.dataset.modelId;
            btn.disabled = true;
            btn.innerHTML = '<i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i><span>Switching...</span>';
            renderIcons();
            try {
                showToast(`Switching to ${modelId}...`);
                state.audioBufferCache?.clear();
                await fetchJSON('/api/system/models/select', {
                    method: 'POST',
                    body: JSON.stringify({ model_id: modelId }),
                });

                // Poll until model switch completes in backend engine
                let attempts = 0;
                while (attempts < 30) {
                    await new Promise((r) => setTimeout(r, 400));
                    attempts++;
                    try {
                        const status = await fetchJSON(`/api/system/status?t=${Date.now()}`);
                        if (!status.is_loading && status.active_model === modelId && status.model_loaded) {
                            break;
                        }
                    } catch (_) {}
                }

                _lastModelCatalogFingerprint = null; // force full re-render
                await refreshModelManagerData();

                // Refresh main reader voices for the new model
                if (typeof window.loadVoices === 'function') {
                    await window.loadVoices();
                }

                // Refresh blending slots and voice choices for the new model
                if (typeof window.refreshBlendingVoices === 'function') {
                    await window.refreshBlendingVoices();
                }

                showToast(`Successfully switched to ${modelId}`);
            } catch (e) {
                showToast(e.message || 'Failed to switch model');
                _lastModelCatalogFingerprint = null;
                await refreshModelManagerData();
            }
        };
    });

    cardList.querySelectorAll('.btn-download-model').forEach((btn) => {
        btn.onclick = async () => {
            const modelId = btn.dataset.modelId;

            const executeDownload = async () => {
                if (typeof navigator !== "undefined" && navigator.onLine === false) {
                    showToast("No internet connection. Please check your network.");
                    return;
                }
                btn.disabled = true;
                btn.innerHTML = '<i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i><span>Starting...</span>';
                renderIcons();
                try {
                    showToast(`Download started for ${modelId}...`);
                    await fetchJSON('/api/system/models/download', {
                        method: 'POST',
                        body: JSON.stringify({ model_id: modelId }),
                    });
                    startModelManagerPoll();
                    _lastModelCatalogFingerprint = null;
                    await refreshModelManagerData();
                } catch (e) {
                    const errMsg = (typeof navigator !== "undefined" && !navigator.onLine)
                        ? "No internet connection. Please check your network."
                        : (e.message || 'Download failed');
                    showToast(errMsg);
                    _lastModelCatalogFingerprint = null;
                    await refreshModelManagerData();
                }
            };

            if (modelId === 'kokoro-v1.0-int8') {
                showInt8WarningModal(() => executeDownload());
            } else {
                await executeDownload();
            }
        };
    });

    cardList.querySelectorAll('.btn-delete-model').forEach((btn) => {
        btn.onclick = async () => {
            const modelId = btn.dataset.modelId;
            const targetModel = (data.models || []).find((m) => m.id === modelId);
            const name = targetModel ? targetModel.name : modelId;
            const size = targetModel ? targetModel.disk_size_mb : 0;
            if (!confirm(`Delete ${name} files from disk (${size} MB)?`)) return;

            btn.disabled = true;
            try {
                showToast(`Deleting ${name}...`);
                const res = await fetchJSON('/api/system/models/delete', {
                    method: 'POST',
                    body: JSON.stringify({ model_id: modelId }),
                });
                showToast(res.message || 'Deleted model files');
                state.audioBufferCache?.clear();
                _lastModelCatalogFingerprint = null;
                await refreshModelManagerData();
                if (typeof window.loadVoices === 'function') {
                    await window.loadVoices();
                }
            } catch (e) {
                showToast(e.message || 'Delete failed');
                _lastModelCatalogFingerprint = null;
                await refreshModelManagerData();
            }
        };
    });
}

function renderModelManagerCatalog(data) {
    applyModelPolicy(data);
    const cardList = document.getElementById('modelManagerCardList');
    const hwBadge = document.getElementById('modelManagerHardwareBadge');
    const statusMsg = document.getElementById('modelManagerStatusMsg');

    if (hwBadge) {
        const hwText = (data.active_hardware || 'CPU').toUpperCase();
        hwBadge.textContent = hwText === 'GPU' ? 'GPU (CUDA / DirectML)' : hwText;
        hwBadge.className = `px-2 py-0.5 rounded text-[11px] font-mono font-semibold ${
            hwText.includes('GPU') ? 'bg-emerald-950 text-emerald-400 border border-emerald-800' : 'bg-zinc-800 text-zinc-300'
        }`;
    }

    if (statusMsg) {
        if (data.is_downloading) {
            const pctText = data.download_progress ? ` (${data.download_progress}%)` : '';
            statusMsg.textContent = data.download_stage || `Downloading ${data.downloading_model || 'model'}${pctText}...`;
            statusMsg.className = 'text-xs text-zinc-400';
        } else if (data.last_error && !data.is_loading) {
            statusMsg.textContent = data.last_error;
            statusMsg.className = 'text-xs text-red-400 font-medium';
        } else if (data.is_loading) {
            statusMsg.textContent = 'Loading engine...';
            statusMsg.className = 'text-xs text-zinc-400';
        } else {
            statusMsg.textContent = '';
            statusMsg.className = 'text-xs text-zinc-400';
        }
    }

    // Trigger toast if background download failed with an error
    if (_wasDownloading && !data.is_downloading && data.last_error && data.last_error !== _lastReportedError) {
        _lastReportedError = data.last_error;
        showToast(data.last_error);
    } else if (data.is_downloading) {
        _lastReportedError = null;
    }
    _wasDownloading = Boolean(data.is_downloading);

    if (!cardList) return;

    const fingerprint = getModelCatalogFingerprint(data);
    if (fingerprint === _lastModelCatalogFingerprint) {
        // Only progress text changed — update downloading card's action area in-place, no DOM wipe
        if (data.is_downloading && data.downloading_model) {
            const pctText = data.download_progress ? ` (${data.download_progress}%)` : '';
            cardList.querySelectorAll('[data-model-card-id]').forEach((card) => {
                if (card.dataset.modelCardId === data.downloading_model) {
                    const actionEl = card.querySelector('.model-card-action');
                    if (actionEl) {
                        actionEl.innerHTML = `
                            <span class="px-3 py-1.5 rounded-lg text-xs font-bold bg-blue-500/20 text-blue-400 border border-blue-500/40 flex items-center gap-1.5 animate-pulse">
                                <i data-lucide="loader-2" class="w-3.5 h-3.5 animate-spin"></i>
                                <span>Downloading${pctText}...</span>
                            </span>
                        `;
                        renderIcons();
                    }
                }
            });
        }
        return;
    }
    _lastModelCatalogFingerprint = fingerprint;

    // Full re-render (structure changed)
    cardList.innerHTML = '';

    (data.models || []).forEach((model) => {
        const card = document.createElement('div');
        card.dataset.modelCardId = model.id;
        const { cardClass, innerHTML } = buildCardHtml(model, data);
        card.className = cardClass;

        const inner = document.createElement('div');
        inner.innerHTML = innerHTML;
        // Wrap action area so we can update it in-place
        const actionWrap = inner.querySelector('.shrink-0');
        if (actionWrap) actionWrap.classList.add('model-card-action');

        card.appendChild(inner.firstElementChild);
        cardList.appendChild(card);
    });

    renderIcons();
    wireCardListHandlers(cardList, data);
}

let modelManagerWired = false;
export function wireModelManagerModal() {
    if (modelManagerWired) return;
    modelManagerWired = true;

    const modal = document.getElementById('modelManagerModal');
    const closeBtn = document.getElementById('closeModelManagerModalBtn');
    const triggerBtn = document.getElementById('modelManagerBtn');
    const drawerBtn = document.getElementById('openModelManagerFromDrawerBtn');
    const setupBtn = document.getElementById('setupBtn');

    if (closeBtn) closeBtn.addEventListener('click', closeModelManagerModal);
    if (triggerBtn) triggerBtn.addEventListener('click', () => openModelManagerModal('models'));
    if (drawerBtn) drawerBtn.addEventListener('click', () => openModelManagerModal('models'));
    if (setupBtn) setupBtn.addEventListener('click', () => openModelManagerModal('models'));

    if (modal) {
        modal.querySelectorAll('[data-manager-tab]').forEach((btn) => {
            btn.addEventListener('click', () => {
                setManagerTab(btn.dataset.managerTab);
            });
        });
        modal.addEventListener('click', (e) => {
            if (e.target === modal) closeModelManagerModal();
        });
    }

    syncUpdatesVisibility(updatesDisabled);
}

export function initDownloader() {
    wireModelManagerModal();
    wireEngineDownloadPopup();
}

// Auto-wire listeners on module load
initDownloader();

