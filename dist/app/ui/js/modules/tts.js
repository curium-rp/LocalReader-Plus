import { state } from "./state.js";
import { fetchJSON, API_URL } from "./api.js";
import { showToast, renderIcons, setMonitorPreview, syncBackToReadingButton } from "./ui.js";
import {
  renderPage,
  getSentencesForPage,
  clearActiveSentenceHighlights,
  getCurrentReaderElement,
  getReaderSpeechPage,
  bindPlaybackStopper,
} from "./library.js";
import { keepInFocus, scheduleCameraLog } from "./camera.js";
import { captureReadingAnchor } from "./location.js";
import {
  getChapterModel,
  resolveUnitSpeech,
  resolveRawSpeechFallback,
  isReaderTextBlank,
  getPaintedUnitElement,
} from "./chapter-model.js";
import { isSyncActive, syncState, recordSyncAudio, suppressSyncAudio, clearTimeCutAudio } from "../falco_api/falcotype-sync-state.js";
import { SyncSpeechCache } from "../falco_api/sync-speech-cache.js";
import { revealInSpread } from "./horizontal.js";
import { updateProgressDisplay, saveReadingProgress } from "./progress.js";
import { updateWakeLock } from "./wakelock.js";
import { VOICE_BENCHMARKS } from "./blending.js";

let currentSynthesisId = 0; // 🌟 ADDED: Bulletproof lock to prevent voice overlap
let preparedSyncAudio = null;
let pausedSyncSource = null;
let standaloneCacheOwner = "";
const liveSpeechKey = () => JSON.stringify([getEffectiveVoice(), document.getElementById("speedRange")?.value,
  state.rules, state.ignoreList, state.pauseSettings, state.behaviorSettings]);
// A started FalcoType run speaks with the voice, speed and rules it began with.
// Changes made meanwhile are kept and used from the next run; reading on its own
// always uses the current ones. A run lets go when it finishes, when another run
// starts, or when the Reader moves it on (Esc, Restart, Continue, a time cut:
// releaseSpeechHold), and a run let go never holds again.
let heldSpeech = null;
let retiredRun = "";

function startedRun() {
  const practice = isSyncActive() ? syncState.practiceStatus : null;
  if (!practice?.run_id || !practice.run_start || practice.run_state === "finished") return "";
  return `${practice.session_id}:${practice.run_id}`;
}

function letGo(run) {
  const held = heldSpeech;
  heldSpeech = null;
  if (run) retiredRun = run;
  if (held && held.key !== liveSpeechKey()) showToast("New voice settings in use");
}

export function releaseSpeechHold() {
  letGo(startedRun() || heldSpeech?.run || "");
}

function syncSpeechKey() {
  const run = startedRun();
  if (heldSpeech && heldSpeech.run !== run) letGo(heldSpeech.run);
  if (!run || run === retiredRun) return liveSpeechKey();
  if (!heldSpeech) heldSpeech = { run, key: liveSpeechKey(), noted: false };
  // One notice per run, however many changes follow it.
  if (!heldSpeech.noted && liveSpeechKey() !== heldSpeech.key) {
    heldSpeech.noted = true;
    showToast("Voice changes apply when the next lesson starts");
  }
  return heldSpeech.key;
}
let syncPrecacheGeneration = 0;
const syncAudioCache = new SyncSpeechCache(async (unit, signal) => {
  const res = await fetch(`${API_URL}/api/synthesize?audio_format=pcm_f32le`, {
    method: "POST", signal, headers: { "Content-Type": "application/json" },
    body: JSON.stringify(unit.payload),
  });
  if (!res.ok) {
    const error = await res.json().catch(() => null);
    throw new Error(typeof error?.detail === "string" ? error.detail : "Synthesis failed");
  }
  const data = await res.arrayBuffer();
  if (signal.aborted) throw new DOMException("Audio preparation cancelled.", "AbortError");
  const buffer = pcmAudioBuffer(res, data, state.audioContext);
  if (signal.aborted) throw new DOMException("Audio preparation cancelled.", "AbortError");
  return buffer;
});

export function clearSyncPrecache() {
  syncPrecacheGeneration++;
  syncAudioCache.clear();
}

function syncCacheUnit(speech, pageIndex, index, speechKey) {
  const [voice, speed, rules, ignore, pauses, behaviors] = JSON.parse(speechKey);
  return {
    key: JSON.stringify([syncState.sessionId, state.currentDoc.id, pageIndex, index,
      speech.cleanText, speech.bType, speechKey]),
    payload: { text: speech.cleanText, behavior_type: speech.bType, voice, speed: Number(speed),
      rules, ignore_list: ignore, pause_settings: pauses, behavior_settings: behaviors },
  };
}

async function preCacheSyncSentences() {
  if (!isSyncActive() || !syncState.audioEnabled || !state.audioContext) return;
  const owner = ++syncPrecacheGeneration, doc = state.currentDoc, session = syncState.sessionId;
  const selectionGeneration = syncState.generation;
  const pageIndex = state.readingPageIndex, index = state.currentSentenceIndex, speechKey = syncSpeechKey();
  const valid = () => owner === syncPrecacheGeneration && doc === state.currentDoc &&
    session === syncState.sessionId && selectionGeneration === syncState.generation &&
    syncState.audioEnabled && speechKey === syncSpeechKey();
  const retained = [], forward = [];
  try {
    for (let previous = pageIndex - 1; index + retained.length < 2 && previous >= 0; previous--) {
      const mapped = await getReaderSpeechPage(previous);
      if (!valid()) return;
      if (!mapped) continue;
      const needed = 2 - index - retained.length;
      const units = mapped.sentences.slice(-needed).map((text, offset) => {
        const cursor = Math.max(0, mapped.sentences.length - needed) + offset;
        return syncCacheUnit(readerSpeechUnit(text, mapped.elements[cursor], previous, mapped.units?.[cursor]), previous, cursor, speechKey);
      });
      retained.unshift(...units);
    }
    let page = pageIndex, cursor = Math.max(0, index - 2);
    while (forward.length < 6 && page < state.currentPages.length) {
      const mapped = await getReaderSpeechPage(page);
      if (!valid()) return;
      if (mapped) for (; cursor < mapped.sentences.length; cursor++) {
        const speech = readerSpeechUnit(mapped.sentences[cursor], mapped.elements[cursor], page, mapped.units?.[cursor]);
        const unit = syncCacheUnit(speech, page, cursor, speechKey);
        retained.push(unit);
        if (page > pageIndex || cursor > index) forward.push(unit);
        if (forward.length === 6) break;
      }
      page++; cursor = 0;
    }
    if (!valid()) return;
    syncAudioCache.retain(retained);
    // Blank transitions and local media pauses do not need synthesis requests.
    await syncAudioCache.preload(forward.filter(unit => !isReaderTextBlank(unit.payload.text) && unit.payload.behavior_type !== "Img" &&
      !(unit.payload.behavior_type === "S" && !/[\p{L}\p{N}]/u.test(unit.payload.text))), valid);
  } catch { /* Lookahead failures are retried as explicit foreground preparation. */ }
}

// Create a silent audio element to force the OS to recognize the media session
const osMediaAnchor = new Audio('data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA');
osMediaAnchor.loop = true;

export function initAudioContext() {
  if (!state.audioContext) {
    state.audioContext = new (window.AudioContext || window.webkitAudioContext)();
    console.log("[WebAudio] AudioContext initialized");
  }
  if (state.audioContext.state === "suspended" && !syncState.userPaused) {
    state.audioContext.resume();
  }
}

// Keep buffers at the source rate; Web Audio converts to the device rate on playback.
function pcmAudioBuffer(response, data, context) {
  const sampleRate = Number(response.headers.get("X-Audio-Sample-Rate"));
  const channels = Number(response.headers.get("X-Audio-Channels"));
  const frames = Number(response.headers.get("X-Audio-Frames"));
  if (response.headers.get("X-Audio-Format") !== "pcm_f32le" || channels !== 1 ||
      !Number.isFinite(sampleRate) || sampleRate <= 0 ||
      !Number.isSafeInteger(frames) || frames <= 0 || data.byteLength !== frames * 4) {
    throw new Error("Invalid PCM audio response.");
  }
  const buffer = context.createBuffer(channels, frames, sampleRate);
  buffer.copyToChannel(new Float32Array(data), 0);
  return buffer;
}

export function getEffectiveVoice() {
  if (state.blendEnabled && state.blendExpression) {
    return state.blendExpression;
  }
  const voiceSelect = document.getElementById("voiceSelect");
  return (voiceSelect && voiceSelect.value) ? voiceSelect.value : (state.voice || "af_heart");
}

function playAudioBuffer(audioBuffer, bType = "N", displayChars = "") {
  const synthesisId = currentSynthesisId;
  const doc = state.currentDoc;
  const pageIndex = state.readingPageIndex, sentenceIndex = state.currentSentenceIndex;
  if (state.currentAudioSource) {
    try {
      state.currentAudioSource.onended = null;
      state.currentAudioSource.stop();
      state.currentAudioSource.disconnect();
    } catch (e) {}
  }
  // Clear the orphaned gain node from the previous sentence
  if (state.currentGainNode) {
    try { state.currentGainNode.disconnect(); } catch (e) {}
  }

  const source = state.audioContext.createBufferSource();
  source.buffer = audioBuffer;
  
  // 🌟 THE BRILLIANT FIX: Use a GainNode to mute pure pauses locally.
  const gainNode = state.audioContext.createGain();
  const hasNarrativeText = /[a-zA-Z0-9\u3000-\u303F\u3040-\u309F\u30A0-\u30FF\uFF00-\uFF9F\u4E00-\u9FAF\u3400-\u4DBF]/.test(displayChars);
  
  if ((bType === "Img" || bType === "S") && !hasNarrativeText) {
      gainNode.gain.value = 0.001; // Effectively muted
  } else {
      gainNode.gain.value = 1.0;
  }

  state.currentGainNode = gainNode;
  source.connect(gainNode);
  gainNode.connect(state.audioContext.destination);

  // Trigger the silent audio and update the OS media controller
  const playPromise = osMediaAnchor.play();
  if (playPromise !== undefined) {
    playPromise.catch((error) => {
      console.log("OS Media Anchor waiting for user interaction:", error);
    });
  }
  
  if ('mediaSession' in navigator) {
    navigator.mediaSession.playbackState = 'playing';
    
    // SVG Book Icon and name for notification
    //Can't show name and image yet but it working  it will show apps notification
    // for signal to OS and OS will auto prioritize Media keys.
    const bookIconSvg = 'data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="512" height="512"><rect width="24" height="24" fill="%2318181b"/><path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20" fill="none" stroke="%233b82f6" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';

    navigator.mediaSession.metadata = new MediaMetadata({
      title: displayChars ? displayChars : "Reading...",
      artist: "Kokoro TTS",
      album: "Audiobook Player",
      artwork: [
        { src: bookIconSvg, sizes: '512x512', type: 'image/svg+xml' }
      ]
    });
  }
  source.onended = async () => {
    if (source !== state.currentAudioSource || synthesisId !== currentSynthesisId ||
        doc !== state.currentDoc || pageIndex !== state.readingPageIndex || sentenceIndex !== state.currentSentenceIndex) return;
    state.currentAudioSource = null;
    if (state.currentGainNode) {
      try { state.currentGainNode.disconnect(); } catch (e) {}
      state.currentGainNode = null;
    }
    
    if (state.jumpTimer) {
        clearInterval(state.jumpTimer);
        state.jumpTimer = null;
    }
    
    // Clean up UI instantly when audio finishes
    setMonitorPreview(displayChars, { center: bType === "Img" || bType === "S" });

    if (isSyncActive()) {
      state.isPlaying = false;
      syncState.playback = "ended";
      syncState.audioEnded = true;
      syncState.onAudioEnded?.();
      osMediaAnchor.pause();
      if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'paused';
      syncPlayPauseIcons("play");
      updateWakeLock();
      saveProgress();
      return;
    }

    state.currentSentenceIndex++;
    console.log(`Sentence ended, moving to ${state.currentSentenceIndex}`);
    await playNext();  
    preCacheNextSentences();
  };

  state.currentAudioSource = source;
  if (isSyncActive()) syncState.playback = "playing";
  source.start(0);
  recordSyncAudio();

  // --- DYNAMIC AUDIO-SYNCED VISUAL TIMER ---
  const centerStatus = bType === "Img" || bType === "S";
  if (centerStatus) {
      const durationMs = audioBuffer.duration * 1000;
      const endTime = state.audioContext.currentTime + audioBuffer.duration;
      
      if (state.jumpTimer) clearInterval(state.jumpTimer);
      
      state.jumpTimer = setInterval(() => {
          if (!state.isPlaying) return;
          const remaining = (endTime - state.audioContext.currentTime) * 1000;
          
          if (remaining > 0) {
              setMonitorPreview(`${displayChars} (${Math.ceil(remaining / 1000)}s)`, { center: true });
          } else {
              clearInterval(state.jumpTimer);
              setMonitorPreview(displayChars, { center: true });
          }
      }, 100);
      
      setMonitorPreview(`${displayChars} (${Math.ceil(durationMs / 1000)}s)`, { center: true });
  } else {
      setMonitorPreview(displayChars, { center: false });
  }

  console.log(`[WebAudio] Playing buffer: ${audioBuffer.duration.toFixed(2)}s | Type: ${bType} | Muted: ${gainNode.gain.value < 1}`);
}

function syncPlayPauseIcons(icon) {
  ["playIcon", "sidebarMiniPlayIcon"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.setAttribute("data-lucide", icon);
  });
  renderIcons();
}

export function stopPlayback({ save = true } = {}) {
  pausedSyncSource = null;
  state.isPlaying = false;
  syncState.playbackGeneration++;
  preparedSyncAudio = null;
  syncPrecacheGeneration++;
  syncAudioCache.cancelPending();
  currentSynthesisId++; // 🌟 Instantly invalidate any pending server downloads
  if (isSyncActive() && syncState.playback !== "ended" && syncState.playback !== "error") syncState.playback = "paused";

  // Pause the silent audio and tell the OS we stopped
  osMediaAnchor.pause();
  if ('mediaSession' in navigator) {
    navigator.mediaSession.playbackState = 'paused';
  }

  syncPlayPauseIcons("play");

  if (state.jumpTimer) {
    clearInterval(state.jumpTimer); 
    state.jumpTimer = null;
  }

  if (state.currentAudioSource) {
    try {
      state.currentAudioSource.onended = null; 
      state.currentAudioSource.stop();
      state.currentAudioSource.disconnect();
    } catch (e) {}
    state.currentAudioSource = null;
  }
  
  if (state.currentGainNode) {
    try { state.currentGainNode.disconnect(); } catch (e) {}
    state.currentGainNode = null;
  }
  updateWakeLock();
  if (save) saveProgress(true); // 🌟 Session buffer: flush checkpoint on pause/stop
}

bindPlaybackStopper(stopPlayback);

export async function pauseSyncPlayback() {
  if (!isSyncActive() || syncState.advancement !== "status") return stopPlayback();
  syncState.sleepPending = false;
  if (syncState.userPaused) return;
  syncState.userPaused = true;
  if (!state.currentAudioSource) {
    stopPlayback();
    syncState.playback = "paused";
    return;
  }
  pausedSyncSource = { source: state.currentAudioSource, doc: state.currentDoc, session: syncState.sessionId,
    revision: syncState.selectionRevision, speech: syncSpeechKey() };
  state.isPlaying = false;
  syncState.playbackGeneration++;
  syncState.playback = "paused";
  osMediaAnchor.pause();
  if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'paused';
  syncPlayPauseIcons("play");
  updateWakeLock();
  await state.audioContext.suspend();
  saveProgress(true);
}

export async function resumeSyncPlayback() {
  if (!isSyncActive() || syncState.transitioning) return;
  const practice = syncState.practiceStatus;
  if (syncState.advancement === "status" && (!practice || practice.selection_revision !== syncState.selectionRevision ||
      (!["preparing", "running"].includes(practice.run_state) && !(syncState.userPaused && practice.run_state === "paused" && practice.user_paused)) ||
      (practice.run_state === "running" && (practice.clock_paused || performance.now() >= syncState.practiceDeadline)))) {
    throw new Error("Practice must be ready before resuming audio.");
  }
  const paused = pausedSyncSource;
  syncState.userPaused = false;
  syncState.sleepPending = false;
  if (!syncState.audioEnabled || syncState.audioEnded) return;
  if (paused && paused.source === state.currentAudioSource && paused.doc === state.currentDoc &&
      paused.session === syncState.sessionId && paused.revision === syncState.selectionRevision && paused.speech === syncSpeechKey()) {
    state.isPlaying = true;
    await state.audioContext.resume();
    if (paused !== pausedSyncSource || !state.isPlaying) return;
    pausedSyncSource = null;
    syncState.playback = "playing";
    osMediaAnchor.play()?.catch(() => {});
    if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'playing';
    syncPlayPauseIcons("pause");
    updateWakeLock();
    preCacheNextSentences();
    return;
  }
  // No speech can be made yet: FalcoType starts it when the voice is ready.
  if (syncState.managed && syncState.engine === "loading") return;
  startPlayback();
}

function readerSpeechUnit(text, currentEl, pageIndex, unit = null) {
  if (unit) return resolveUnitSpeech(unit);
  return resolveRawSpeechFallback(text, currentEl, pageIndex);
}

// The reading sentence on screen: its highlight, the view kept on it, and progress.
function showReadingPosition() {
  const active = getPaintedUnitElement(state.readingPageIndex, state.currentSentenceIndex);
  if (active) {
    clearActiveSentenceHighlights();
    active.classList.add("sentence", "active-sentence");

    // Horizontal spreads reveal the spread; vertical keeps the block in the focus zone
    // (images included: top-anchored, so a header image + its title don't double-jump).
    if (state.autoScrollEnabled && !revealInSpread(active)) {
      keepInFocus(active);
    }
  } else if (state.viewPageIndex === state.readingPageIndex) {
    clearActiveSentenceHighlights();
  }
  updateProgressDisplay();
  if (state.currentDoc?.id) {
    document.dispatchEvent(
      new CustomEvent("lr-reading-position-changed", {
        detail: {
          docId: String(state.currentDoc.id),
          pageIndex: state.readingPageIndex,
          unitIndex: state.currentSentenceIndex,
          anchor: captureReadingAnchor(state.readingPageIndex, state.currentSentenceIndex),
        },
      })
    );
  }
}

// A Book sync selection (FalcoType's run or the user's pick) on screen at once, the
// monitor included, as playback shows a spoken sentence. Speech that starts after
// replaces the monitor text with its own.
export function showSyncPosition() {
  showReadingPosition();
  const text = state.readingSentences?.[state.currentSentenceIndex];
  if (typeof text !== "string") return;
  const unit = getChapterModel(state.readingPageIndex)?.units?.[state.currentSentenceIndex] || null;
  const { bType, displayChars } = readerSpeechUnit(text, unit?.element || getCurrentReaderElement(), state.readingPageIndex, unit);
  setMonitorPreview(displayChars, { center: bType === "Img" || bType === "S" });
}

export async function playNext({ prepareOnly = false } = {}) {
  if (suppressSyncAudio()) return true;
  currentSynthesisId++; // 🌟 Generate unique lock ID for this synthesis request
  const mySynthesisId = currentSynthesisId;
  const doc = state.currentDoc, session = syncState.sessionId, revision = syncState.selectionRevision;
  let requestedSpeech = null;
  const valid = () => mySynthesisId === currentSynthesisId && doc === state.currentDoc &&
    (!prepareOnly ? state.isPlaying : isSyncActive() && session === syncState.sessionId && revision === syncState.selectionRevision);
  const ready = (buffer, type, display) => {
    if (!valid()) return false;
    if (prepareOnly) {
      if (requestedSpeech && requestedSpeech !== syncSpeechKey()) throw new Error("Reader voice settings changed during preparation.");
      preparedSyncAudio = { buffer, type, display, doc, session, revision,
        speech: requestedSpeech || syncSpeechKey() };
      syncState.playback = "ready";
    } else {
      playAudioBuffer(buffer, type, display);
      if (isSyncActive()) preCacheNextSentences();
    }
    return true;
  };

  // 🌟 SELF-RECOVERING ONE-TIME CHECK (Session Memory)
  // Ensures the language switcher isn't interrupted on subsequent plays or jumps
  if (!window.hasCheckedVoiceMismatch) {
    window.hasCheckedVoiceMismatch = true;
    
    // 50ms micro-delay to align with the first payload timing
    await new Promise(resolve => setTimeout(resolve, 50)); 
    
    try {
      const currentSettings = await fetchJSON(`/api/settings`);
      const vs = document.getElementById("voiceSelect");
      
      // If a mismatch exists between the DOM and the saved truth, snap it back (only if option exists)
      if (vs && currentSettings.voice_id && vs.value !== currentSettings.voice_id) {
        const optionExists = Array.from(vs.options).some(o => o.value === currentSettings.voice_id);
        if (optionExists) {
          vs.value = currentSettings.voice_id;
        }
      }
    } catch (err) {
      console.error("Voice mismatch recovery failed", err);
    }
  }

  const targetIndex = state.currentSentenceIndex;
  if (mySynthesisId !== currentSynthesisId) return;
  if ((!prepareOnly && !state.isPlaying) || !window.isEngineReady) {
    stopPlayback();
    return;
  }

  const text = state.readingSentences[state.currentSentenceIndex];
  if (!text || typeof text !== "string") {
    if (isSyncActive()) {
      syncState.error = "No current sentence is ready.";
      syncState.playback = "error";
      stopPlayback();
      return;
    }
    if (state.readingPageIndex < state.currentPages.length - 1) {
      state.readingPageIndex++;
      state.currentSentenceIndex = 0;
      state.audioBufferCache.clear(); 
      state.readingSentences = await getSentencesForPage(state.readingPageIndex);

      if (state.autoScrollEnabled) {
        state.viewPageIndex = state.readingPageIndex;
        await renderPage();
      } else if (state.viewPageIndex === state.readingPageIndex) {
        await renderPage({ preserveSpread: true });
      }
      await playNext();
    } else {
      stopPlayback();
    }
    return;
  }
  const chapterModel = getChapterModel(state.readingPageIndex);
  const currentUnit = chapterModel?.units?.[state.currentSentenceIndex] || null;
  const currentEl = currentUnit?.element || getCurrentReaderElement();

  // 🌟 THE PHANTOM IMAGE AUTO-SKIP: a duplicate image inside a header/block is skipped
  // BEFORE highlight + camera, otherwise the view jumps to it and instantly jumps again.
  if (!isSyncActive()) {
    if (currentUnit?.isDuplicateNestedImg || (currentEl && currentEl.tagName.toLowerCase() === 'img' && currentEl.parentElement?.closest('h1, h2, h3, h4, h5, h6, [id^="s_"], n'))) {
      state.currentSentenceIndex++;
      return playNext();
    }
  }

  showReadingPosition();
  void saveReadingProgress({ lazy: state.isPlaying, pulseStatus: false });

  const { cleanText, bType, displayChars } = readerSpeechUnit(text, currentEl, state.readingPageIndex, currentUnit);

  setMonitorPreview("⏳ Loading...", { center: true });

  console.log(`Synthesizing sentence ${state.currentSentenceIndex}: "${cleanText.substring(0, 30)}..." | Type: ${bType}`);

  // 🌟  IMAGE BYPASS 
  // Generate a silent buffer locally for Images and empty Scene Breaks.
  // This prevents the TTS API from crashing on punctuation or "Image." strings
  // which previously caused `stopPlayback()` to trigger and permanently stick the player!
  if (bType === "Img" || (bType === "S" && (cleanText.trim() === "•••" || (isSyncActive() && !/[\p{L}\p{N}]/u.test(cleanText))))) {
      initAudioContext();
      
      // Dynamically fetch duration from UI settings (convert ms to seconds)
      let durationSeconds = 1.0;
      
      if (bType === "Img") {
          durationSeconds = (state.behaviorSettings && state.behaviorSettings.Img !== undefined) 
                              ? (state.behaviorSettings.Img / 1000.0) 
                              : 3.0; 
      } else if (bType === "S") {
          durationSeconds = (state.behaviorSettings && state.behaviorSettings.S !== undefined) 
                              ? (state.behaviorSettings.S / 1000.0) 
                              : 1.0;
      }
      
      // Engine Protection: Ensure minimum WebAudio buffer length (0ms crashes the context)
      if (durationSeconds <= 0) {
          durationSeconds = 0.1;
      }
      
      const sampleRate = state.audioContext.sampleRate || 44100;
      const silentBuffer = state.audioContext.createBuffer(1, Math.floor(sampleRate * durationSeconds), sampleRate);
      
      if (!valid()) return false;
      
      return ready(silentBuffer, bType, displayChars);
  }

  const effectiveVoice = getEffectiveVoice();
  const speedRange = document.getElementById("speedRange");
  const lookupKey = `${state.readingPageIndex}_${targetIndex}_${effectiveVoice}_${speedRange.value}`;
  requestedSpeech = syncSpeechKey();

  if (isSyncActive()) {
    try {
      const unit = syncCacheUnit({ cleanText, bType, displayChars }, state.readingPageIndex, targetIndex, requestedSpeech);
      const buffer = await syncAudioCache.get(unit);
      if (!valid()) return false;
      // Voice, speed or a rule changed meanwhile: speak with those of now.
      if (requestedSpeech !== syncSpeechKey()) return playNext({ prepareOnly });
      return ready(buffer, bType, displayChars);
    } catch (error) {
      if (!valid()) return false;
      // The cache drops a request whose settings are gone.
      if (requestedSpeech !== syncSpeechKey()) return playNext({ prepareOnly });
      // Every other cancel invalidates this request first, so what is left is the cache's timeout.
      const failure = error.name === "AbortError" ? new Error("Kokoro took too long to answer.") : error;
      syncState.playback = "error";
      syncState.audioEnded = false;
      syncState.error = failure.message;
      stopPlayback();
      if (prepareOnly) throw failure;
      showToast(failure.message);
      return false;
    }
  }
  
  const cacheOwner = JSON.stringify([doc.id, requestedSpeech]);
  if (standaloneCacheOwner !== cacheOwner) {
    state.audioBufferCache.clear();
    standaloneCacheOwner = cacheOwner;
  }
  if (!isSyncActive() && state.audioBufferCache.has(lookupKey)) {
    return ready(state.audioBufferCache.get(lookupKey), bType, displayChars);
  }

  try {
    const res = await fetch(`${API_URL}/api/synthesize?audio_format=pcm_f32le`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text: cleanText,
        voice: effectiveVoice,
        speed: parseFloat(speedRange.value),
        rules: state.rules,
        ignore_list: state.ignoreList,
        pause_settings: state.pauseSettings,
        behavior_settings: state.behaviorSettings,
        behavior_type: bType
      }),
    });

    if (!res.ok) {
      const error = await res.json().catch(() => null);
      throw new Error(typeof error?.detail === "string" ? error.detail : "Synthesis failed");
    }

    initAudioContext();
    const arrayBuffer = await res.arrayBuffer();

    // 🌟 THE BULLETPROOF CHECK: Abort if user jumped or paused while waiting for network
    if (!valid()) return false;
    if (requestedSpeech !== syncSpeechKey()) return playNext({ prepareOnly });

    const audioBuffer = pcmAudioBuffer(res, arrayBuffer, state.audioContext);
    if (!valid()) return false;
    if (!isSyncActive()) state.audioBufferCache.set(lookupKey, audioBuffer);
    
    return ready(audioBuffer, bType, displayChars);
  } catch (e) {
    if (currentSynthesisId !== mySynthesisId) return; 
    
    console.error("Synthesis error:", e);
    if (isSyncActive()) {
      syncState.playback = "error";
      syncState.audioEnded = false;
      syncState.error = e.message;
    }
    showToast(e.message);
    stopPlayback();
    if (prepareOnly) throw e;
  }
}

export async function prepareSyncPlayback() {
  stopPlayback();
  // An acknowledged silent preparation can resume an idle practice without Play.
  syncState.userPaused = false;
  syncState.playback = "loading";
  syncState.audioEnded = false;
  syncState.error = "";
  if (suppressSyncAudio()) return;
  initAudioContext();
  if (!await playNext({ prepareOnly: true })) throw new Error("Reader selection changed during audio preparation.");
  preCacheNextSentences();
}

// The user's Play. Launched by FalcoType there is no audiobook: a run starts speech,
// and Play only lifts the user's own pause.
export function requestPlayback() {
  if (!syncState.managed) return startPlayback();
  if (state.isPlaying) return;
  syncState.sleepPending = false;
  if (isSyncActive() && syncState.userPaused) {
    // With no speech to continue this only lifts the pause: FalcoType starts what the run
    // needs, which is none before the first input or while a picture shows.
    if (pausedSyncSource) void resumeSyncPlayback().catch(error => showToast(error.message));
    else syncState.userPaused = false;
    return;
  }
  showToast(isSyncActive() && !syncState.audioEnabled ? "Kokoro TTS is off in FalcoType" : "Standby: speech starts when you type in FalcoType");
}

export function togglePlayback() {
  if (state.isPlaying) {
    if (isSyncActive() && syncState.advancement === "status") void pauseSyncPlayback();
    else stopPlayback();
  } else {
    requestPlayback();
  }
}

export function startPlayback() {
  if (syncState.managed && !isSyncActive()) return;
  if (isSyncActive() && syncState.transitioning) return;
  if (isSyncActive() && !syncState.audioEnabled) return;
  if (state.isPlaying) return;
  if (isSyncActive() && syncState.sleepPending) { void pauseSyncPlayback(); return; }
  if (isSyncActive() && syncState.userPaused) { void resumeSyncPlayback().catch(error => showToast(error.message)); return; }
  if (suppressSyncAudio()) return;
  initAudioContext();
  state.isPlaying = true;
  if (isSyncActive()) {
    syncState.playback = "loading";
    syncState.audioEnded = false;
    syncState.bookEnded = false;
    syncState.error = "";
  }
  syncPlayPauseIcons("pause");
  updateWakeLock();
  const prepared = preparedSyncAudio;
  preparedSyncAudio = null;
  if (prepared && prepared.doc === state.currentDoc && prepared.session === syncState.sessionId &&
      prepared.revision === syncState.selectionRevision && prepared.speech === syncSpeechKey()) {
    currentSynthesisId++;
    playAudioBuffer(prepared.buffer, prepared.type, prepared.display);
  } else playNext();
}

export async function jumpToSentence(i) {
  if (isSyncActive()) clearTimeCutAudio();
  // Re-enable auto-scroll and restore reading focus
  state.autoScrollEnabled = true;

  syncBackToReadingButton();

  // 1. Stop current audio immediately and kill its listeners
  if (state.currentAudioSource) {
    try {
      state.currentAudioSource.onended = null;
      state.currentAudioSource.stop();
      state.currentAudioSource.disconnect();
    } catch (e) {}
    state.currentAudioSource = null;
  }

  // 🌟 FIX: Increment the synthesis ID to instantly orphan any pending slow server downloads
  currentSynthesisId++;

  // 2. Clear existing visual timers
  if (state.jumpTimer) {
    clearInterval(state.jumpTimer);
    state.jumpTimer = null;
  }

  const alreadyPainted = Boolean(getPaintedUnitElement(state.readingPageIndex, i));
  if (state.viewPageIndex !== state.readingPageIndex) {
    state.viewPageIndex = state.readingPageIndex;
    if (!alreadyPainted) {
      await renderPage(); // Update UI highlight and content when switching pages
    }
  }
  syncBackToReadingButton();
  scheduleCameraLog({ immediate: true });

  const chapterModel = getChapterModel(state.readingPageIndex);
  // 🌟 THE PHANTOM IMAGE ROUTER: Redirect clicks and arrow keys from duplicate images to their parent header/block
  const paintedEl = getPaintedUnitElement(state.readingPageIndex, i);
  if (paintedEl && paintedEl.tagName.toLowerCase() === 'img' && paintedEl.parentElement?.closest('h1, h2, h3, h4, h5, h6, [id^="s_"], n')) {
    const parentHost = paintedEl.parentElement.closest('h1, h2, h3, h4, h5, h6, [id^="s_"], n');
    const hostIdx = Number(parentHost?.dataset?.unitIdx);
    if (Number.isInteger(hostIdx) && hostIdx >= 0) {
      i = hostIdx;
    }
  }

  state.currentSentenceIndex = i;

  if (state.currentDoc) {
    state.currentDoc.lastSentenceIndex = i;
    const unit = chapterModel?.units?.[i] || null;
    state.currentDoc.lastSentenceId = unit ? (unit.sentenceId || null) : null;
  }

  // 🌟 UI FIX: Force the Play/Pause UI to update and sync the "Active/Blue" state unconditionally
  initAudioContext();
  state.isPlaying = true;
  const playIcon = document.getElementById("playIcon");
  if (playIcon) void playIcon.offsetWidth;
  syncPlayPauseIcons("pause");
  updateWakeLock();

  console.log(`[TTS] Instant jump to index ${i}...`);
  playNext();
}

export async function saveProgress(flushImmediately = false) {
  await saveReadingProgress({ flush: Boolean(flushImmediately), pulseStatus: true });
}

let isPreloading = false;

export async function preCacheNextSentences() {
  if (isSyncActive()) return preCacheSyncSentences();
  const MAX_FORWARD = 6; 

  if (!state.audioContext || isPreloading) return;
  isPreloading = true;

  try {
    const effectiveVoice = getEffectiveVoice();
    const speedRange = document.getElementById("speedRange");
    const doc = state.currentDoc, speechKey = syncSpeechKey();
    const valid = () => !isSyncActive() && doc === state.currentDoc && speechKey === syncSpeechKey();

    const currentPage = state.readingPageIndex;
    const currentIndex = state.currentSentenceIndex;
    
    // Dynamic sliding window: Keep exactly 4 behind and 6 ahead relative to current reading index
    for (const key of state.audioBufferCache.keys()) {
        const parts = key.split('_');
        const kPage = parseInt(parts[0]);
        const kIndex = parseInt(parts[1]);
        const kSpeed = parts[parts.length - 1];
        const kVoice = parts.slice(2, -1).join('_');
        
        if (kVoice !== effectiveVoice || kSpeed !== speedRange.value || Math.abs(kPage - currentPage) > 1) {
            state.audioBufferCache.delete(key);
            continue;
        }
        
        if (kPage === currentPage) {
            if (kIndex < currentIndex - 4 || kIndex > currentIndex + 6) {
                state.audioBufferCache.delete(key);
            }
        }
    }

    let targetPageIndex = state.readingPageIndex;
    let targetSentenceIndex = state.currentSentenceIndex;
    let targetSentences = state.readingSentences;

    for (let i = 1; i <= MAX_FORWARD; i++) {
      if (!valid()) return;
      targetSentenceIndex++; 

      if (targetSentenceIndex >= targetSentences.length) {
        if (targetPageIndex < state.currentPages.length - 1) {
          targetPageIndex++;
          targetSentenceIndex = 0; 
          try {
            targetSentences = await getSentencesForPage(targetPageIndex);
            if (!valid()) return;
            if (!targetSentences || targetSentences.length === 0) break;
          } catch (err) {
            break;
          }
        } else {
          break; 
        }
      }

      const nextText = targetSentences[targetSentenceIndex];
      if (!nextText || typeof nextText !== "string") continue;

      const targetModel = getChapterModel(targetPageIndex);
      const nextUnit = targetModel?.units?.[targetSentenceIndex] || null;
      const nextEl = nextUnit?.element || null;

      // 🌟 THE PHANTOM IMAGE CACHE-SKIP: Prevent downloading the duplicate image
      if (nextUnit?.isDuplicateNestedImg || (nextEl && nextEl.tagName.toLowerCase() === 'img' && nextEl.parentElement?.closest('h1, h2, h3, h4, h5, h6, [id^="s_"], n'))) {
          continue;
      }

      const { cleanText, bType } = readerSpeechUnit(nextText, nextEl, targetPageIndex, nextUnit);
      const hasNarrativeText = /[a-zA-Z0-9\u3000-\u303F\u3040-\u309F\u30A0-\u30FF\uFF00-\uFF9F\u4E00-\u9FAF\u3400-\u4DBF]/.test(cleanText);
      
      if (bType === "N" && cleanText.trim().length < 2 && !hasNarrativeText) continue;
      
      // 🌟 SKIP network preloading for local elements to prevent backend errors!
      if (bType === "Img" || (bType === "S" && cleanText.trim() === "•••")) continue;

      const cacheKey = `${targetPageIndex}_${targetSentenceIndex}_${effectiveVoice}_${speedRange.value}`;
      if (state.audioBufferCache.has(cacheKey)) continue;

      const res = await fetch(`${API_URL}/api/synthesize?audio_format=pcm_f32le`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: cleanText,
          voice: effectiveVoice,
          speed: parseFloat(speedRange.value),
          rules: state.rules,
          ignore_list: state.ignoreList,
          pause_settings: state.pauseSettings,
          behavior_settings: state.behaviorSettings,
          behavior_type: bType
        }),
      });

      if (res.ok) {
        const arrayBuffer = await res.arrayBuffer();
        if (!valid()) return;
        const audioBuffer = pcmAudioBuffer(res, arrayBuffer, state.audioContext);
        state.audioBufferCache.set(cacheKey, audioBuffer);
      }
    }
  } catch (error) {
    console.error("[Preloader] Error:", error);
  } finally {
    isPreloading = false; 
  }
}

export async function loadVoices() {
  const voiceSelect = document.getElementById("voiceSelect");
  if (!voiceSelect) return false;

  try {
    let targetVoice =
      voiceSelect.value && !voiceSelect.selectedOptions[0]?.disabled
        ? voiceSelect.value
        : state.voice || "";

    if (!targetVoice) {
      try {
        const settings = await fetchJSON(`/api/settings`);
        targetVoice = settings.voice_id || settings.voice || "";
      } catch (e) {}
    }

    const data = await fetchJSON(`/api/voices/available`);
    if (data.blend && typeof data.blend === "object") {
      state.blendEnabled = !!data.blend.enabled;
      state.blendExpression = data.blend.expression || "";
    }
    const categories = data.categories || {};

    voiceSelect.innerHTML = "";
    const sortedKeys = Object.keys(categories).sort((a, b) => {
      if (a.startsWith("en") && !b.startsWith("en")) return -1;
      if (!a.startsWith("en") && b.startsWith("en")) return 1;
      return a.localeCompare(b);
    });

    sortedKeys.forEach((langCode) => {
      const category = categories[langCode];
      const group = document.createElement("optgroup");
      group.label = state.translations?.languages?.[langCode] || category.label;
      category.voices.forEach((voice) => {
        const option = document.createElement("option");
        option.value = voice.id;

        let label = voice.name;
        const attrs = state.translations?.voice_attributes || {};

        const getAttrs = (vid) => {
          if (vid.startsWith("af_")) return [attrs.american, attrs.female];
          if (vid.startsWith("am_")) return [attrs.american, attrs.male];
          if (vid.startsWith("bf_")) return [attrs.british, attrs.female];
          if (vid.startsWith("bm_")) return [attrs.british, attrs.male];
          if (vid.startsWith("ff_")) return [attrs.french, attrs.female];
          if (vid.startsWith("jf_")) return [attrs.japanese, attrs.female];
          if (vid.startsWith("jm_")) return [attrs.japanese, attrs.male];
          if (vid.startsWith("ef_")) return [attrs.spanish, attrs.female];
          if (vid.startsWith("em_")) return [attrs.spanish, attrs.male];
          if (vid.startsWith("zf_")) return [attrs.chinese, attrs.female];
          if (vid.startsWith("zm_")) return [attrs.chinese, attrs.male];
          if (vid.startsWith("if_")) return [attrs.italian, attrs.female];
          if (vid.startsWith("im_")) return [attrs.italian, attrs.male];
          if (vid.startsWith("pf_")) return [attrs.portuguese, attrs.female];
          if (vid.startsWith("pm_")) return [attrs.portuguese, attrs.male];
          if (vid === "santa") return [attrs.spanish, attrs.male];
          return [];
        };

        const [region, gender] = getAttrs(voice.id);
        if (region && gender) {
          label = `${voice.name} (${region} ${gender})`;
        } else {
          label = state.translations?.voices?.[voice.id] || voice.name;
        }

        const bm = VOICE_BENCHMARKS?.[voice.id];
        if (bm && bm.grade && bm.dur) {
          label = `[${bm.grade}] [${bm.dur}] ${label}`;
        } else if (bm && bm.grade) {
          label = `[${bm.grade}] ${label}`;
        }

        option.textContent = label;
        group.appendChild(option);
      });
      voiceSelect.appendChild(group);
    });

    const validOptions = Array.from(voiceSelect.querySelectorAll("option:not([disabled])"));
    if (validOptions.length > 0) {
      const matched = validOptions.find((opt) => opt.value === targetVoice);
      const fallback = validOptions.find((opt) => opt.value === "af_heart") || validOptions[0];
      const selected = matched || fallback;
      voiceSelect.value = selected.value;
      state.voice = selected.value;
    } else {
      const option = document.createElement("option");
      option.textContent = "No voices found (Download Engine)";
      option.disabled = true;
      voiceSelect.appendChild(option);
    }
    return true;
  } catch (error) {
    console.error("Error loading voices:", error);
    voiceSelect.innerHTML = "<option disabled>Error loading voices</option>";
    return false;
  }
}
