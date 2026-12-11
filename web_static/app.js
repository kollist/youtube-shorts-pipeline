const statusEl = document.getElementById("status");
const terminalEl = document.getElementById("terminal");
const runBtn = document.getElementById("run-btn");
const stopRunBtn = document.getElementById("stop-run-btn");
const dailyQueueBtn = document.getElementById("daily-queue-btn");
const dailyUploadEl = document.getElementById("daily-upload");
const dailyUploadFields = document.getElementById("daily-upload-fields");
const clipsEl = document.getElementById("clips");
const clipCountEl = document.getElementById("clip-count");

// Both "start a run" buttons share one lock (the server enforces this too -
// run_lock - but disabling both client-side avoids a pointless round trip
// just to be told a run is already in progress).
function setRunningUI(isRunning) {
  runBtn.disabled = isRunning;
  dailyQueueBtn.disabled = isRunning;
  stopRunBtn.style.display = isRunning ? "" : "none";
  stopRunBtn.disabled = false;
  stopRunBtn.textContent = "Stop";
}

stopRunBtn.addEventListener("click", async () => {
  stopRunBtn.disabled = true;
  stopRunBtn.textContent = "Stopping...";
  try {
    const res = await fetch("/api/stop-run", { method: "POST" });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      logLine(`[web] ${err.detail || "Could not stop the run."}`, "err");
      stopRunBtn.disabled = false;
      stopRunBtn.textContent = "Stop";
    }
    // On success, leave it disabled/"Stopping..." until the "stopped" message
    // arrives and setRunningUI(false) resets it - the run can take a moment
    // to reach its next safe checkpoint.
  } catch (e) {
    logLine("[web] Could not reach the server to stop the run.", "err");
    stopRunBtn.disabled = false;
    stopRunBtn.textContent = "Stop";
  }
});

dailyUploadEl.addEventListener("change", () => {
  dailyUploadFields.style.display = dailyUploadEl.checked ? "" : "none";
});

const runModeEl = document.getElementById("run-mode");
const streamerFieldEl = document.getElementById("streamer-field");
const streamModeHintEl = document.getElementById("stream-mode-hint");
runModeEl.addEventListener("change", () => {
  const isStream = runModeEl.value === "stream";
  streamerFieldEl.style.display = isStream ? "" : "none";
  streamModeHintEl.style.display = isStream ? "" : "none";
});

function streamSettings() {
  return {
    mode: runModeEl.value,
    streamer: document.getElementById("streamer-name").value.trim() || null,
  };
}

dailyQueueBtn.addEventListener("click", () => {
  const config = {
    ...streamSettings(),
    action: "daily_queue",
    target: parseInt(document.getElementById("daily-target").value, 10) || 20,
    whisper_model: document.getElementById("whisper-model").value,
    min_duration: parseFloat(document.getElementById("min-duration").value),
    max_duration: parseFloat(document.getElementById("max-duration").value),
    burn_captions: document.getElementById("burn-captions").checked,
    add_voiceover: document.getElementById("add-voiceover").checked,
    upload: dailyUploadEl.checked,
    platforms: selectedPlatforms(),
    privacy: document.getElementById("daily-privacy").value,
    spacing_minutes: parseFloat(document.getElementById("daily-spacing").value) || 20,
  };

  resetOutput();
  clipsEl.innerHTML = "";
  clipCount = 0;
  clipCountEl.textContent = "";
  autoUploadHalted = false;
  setRunningUI(true);
  setStatus("running", "running");

  openRunSocket(config, false);
});

const urlInput = document.getElementById("url-input");
const fileInput = document.getElementById("file-input");
const tabs = document.querySelectorAll(".tab");
const autoUploadEl = document.getElementById("auto-upload");
const autoPrivacyEl = document.getElementById("auto-privacy");
const autoPrivacyField = document.getElementById("auto-privacy-field");

// --- Page routing (hash-based, client-side only - the live run's WebSocket
// and in-progress state need to survive switching tabs, so this is plain
// show/hide rather than separate server-rendered pages). ---
const pageTabs = document.querySelectorAll(".page-tab");
const pages = document.querySelectorAll(".page");
const VALID_PAGES = new Set(["run", "discover", "input", "filler", "clips", "series", "analytics", "daily", "accounts"]);
let discoverLoadedOnce = false;
let inputLoadedOnce = false;
let fillerLoadedOnce = false;

function showPage(name) {
  if (!VALID_PAGES.has(name)) name = "run";
  pages.forEach((p) => p.classList.toggle("active", p.id === `page-${name}`));
  pageTabs.forEach((t) => t.classList.toggle("active", t.dataset.page === name));
  if (name === "discover" && !discoverLoadedOnce) loadDiscover();
  if (name === "input" && !inputLoadedOnce) loadInputFiles();
  if (name === "filler" && !fillerLoadedOnce) {
    loadFillerFiles();
    loadFillerDiscover();
  }
  if (name === "analytics") { loadAnalytics(); }
  if (name === "series" && typeof loadSeries === "function") loadSeries();
  if (name === "daily" && typeof loadDaily === "function") loadDaily();
  if (name === "accounts" && typeof loadAccounts === "function") loadAccounts();
}

window.addEventListener("hashchange", () => showPage(location.hash.slice(1)));
// The initial showPage() call is deferred to the end of this file (not here)
// - a loader like loadDiscover() touches its content element synchronously
// (before its first await), so calling it this early would hit the element
// reference's temporal dead zone if the page loads directly on that tab's hash.

let source = "url";
// A file already on the server (from input/), picked via the Input tab's
// "Use" button - browsers won't let JS set a real <input type=file>'s value
// for security reasons, so this bypasses the file picker/upload entirely and
// tells the run to use this existing server-side path directly. Cleared
// whenever the user actually interacts with the native file picker instead.
let selectedInputPath = null;
let clipCount = 0;
let uploadQueue = Promise.resolve();
const allClipEntries = []; // {card, uploadBtn, privacySelect, clip} for every not-yet-uploaded clip currently shown
// YouTube's daily upload cap is account-wide, so once one auto-upload hits it,
// every remaining clip in this run would fail the same way - stop trying
// instead of showing a wall of identical failures.
let autoUploadHalted = false;

const tokenBudgetEl = document.getElementById("token-budget");
const budgetToggle = document.getElementById("budget-toggle");
const budgetSummaryDot = document.getElementById("budget-summary-dot");
const budgetSummaryText = document.getElementById("budget-summary-text");

budgetToggle.addEventListener("click", (e) => {
  e.stopPropagation();
  tokenBudgetEl.classList.toggle("open");
});
document.addEventListener("click", (e) => {
  if (!tokenBudgetEl.contains(e.target) && e.target !== budgetToggle) {
    tokenBudgetEl.classList.remove("open");
  }
});

// Each Groq model has its own daily budget - the first model in the list is
// the one actually in use; the rest are what the pipeline falls back to once
// an earlier one runs out, so a single exhausted model doesn't stop the day.
// The header just shows a compact summary (worst state + how many models
// still have room); click it for the full per-model breakdown.
async function refreshTokenBudget() {
  try {
    const res = await fetch("/api/token-budget");
    if (!res.ok) return;
    const { models } = await res.json();

    tokenBudgetEl.innerHTML = "";
    let available = 0;
    let worstState = "good"; // good -> low -> critical, worst wins
    models.forEach(({ model, used, cap, remaining }) => {
      const exhausted = remaining <= 0;
      if (!exhausted) available += 1;
      const usedPct = Math.min(100, (used / cap) * 100);

      let state = "good";
      if (remaining < cap * 0.05) state = "critical";
      else if (remaining < cap * 0.2) state = "low";
      if (state === "critical") worstState = "critical";
      else if (state === "low" && worstState !== "critical") worstState = "low";

      const row = document.createElement("div");
      row.className = `token-budget-row${exhausted ? " exhausted" : ""}`;
      row.innerHTML = `
        <div class="token-budget-label">
          <span class="model-name">${escapeHtml(model)}</span>
          <span class="figures">${used.toLocaleString()} / ${cap.toLocaleString()}</span>
        </div>
        <div class="token-budget-bar"><div class="token-budget-fill" style="width:${usedPct}%"></div></div>
      `;
      row.querySelector(".token-budget-fill").classList.toggle("critical", state === "critical");
      row.querySelector(".token-budget-fill").classList.toggle("low", state === "low");
      tokenBudgetEl.appendChild(row);
    });

    budgetSummaryDot.className = `budget-dot${worstState !== "good" ? ` ${worstState}` : ""}`;
    budgetSummaryText.textContent = `${available}/${models.length} models`;
  } catch (e) {
    // Non-critical - budget display just stays at its last known value.
  }
}

refreshTokenBudget();

const discoverContentEl = document.getElementById("discover-content");
const discoverRefreshBtn = document.getElementById("discover-refresh-btn");

function useDiscoveredVideo(video) {
  source = "url";
  tabs.forEach((t) => t.classList.toggle("active", t.dataset.source === "url"));
  urlInput.style.display = "";
  fileInput.style.display = "none";
  urlInput.value = video.url;
  location.hash = "#run";
  urlInput.focus();
}

// Fetches the video straight into input/ (same "download" run action the
// Input tab's own URL field uses) without running the pipeline on it yet -
// for queuing up something discovered here to process later from Input.
function downloadDiscoveredVideo(url) {
  resetOutput();
  clipsEl.innerHTML = "";
  clipCount = 0;
  clipCountEl.textContent = "";
  autoUploadHalted = false;
  setRunningUI(true);
  setStatus("running", "running");
  location.hash = "#run";
  openRunSocket({ action: "download", url }, false);
}

function buildDiscoverCard(video) {
  const card = document.createElement("div");
  card.className = "discover-card";
  const score = video.shorts_potential;
  card.innerHTML = `
    <img src="${video.thumbnail}" alt="">
    <div class="discover-body">
      <div class="discover-title">${escapeHtml(video.title)}</div>
      <div class="discover-meta">
        <span>${escapeHtml(video.channel)}</span>
        <span>${video.view_velocity.toLocaleString()} views/day</span>
        ${score != null ? `<span class="discover-score">${score}/10</span>` : ""}
      </div>
      ${video.reason ? `<div class="discover-reason">${escapeHtml(video.reason)}</div>` : ""}
      <div class="input-card-actions">
        <button class="discover-use-btn">Use</button>
        <button class="pill-btn discover-download-btn">Download</button>
      </div>
    </div>
  `;
  card.querySelector(".discover-use-btn").addEventListener("click", () => useDiscoveredVideo(video));
  card.querySelector(".discover-download-btn").addEventListener("click", () => downloadDiscoveredVideo(video.url));
  return card;
}

// --- Discover: long streams from IShowSpeed and Kai Cenat ---
const discoverStreamersEl = document.getElementById("discover-streamers");
const discoverSortEl = document.getElementById("discover-sort");
let discoverStreamer = "GTA 6";
let discoverVideos = [];

function formatStreamLength(sec) {
  const h = Math.floor(sec / 3600), m = Math.round((sec % 3600) / 60);
  return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}m`;
}
function timeAgo(iso) {
  const days = (Date.now() - new Date(iso).getTime()) / 86400000;
  return days < 1 ? "today" : days < 2 ? "yesterday" : `${Math.floor(days)} days ago`;
}

// Loads the stream into the Run tab ready to clip: Livestream mode, the streamer's name filled in.
function clipStream(video) {
  useDiscoveredVideo(video);
  const mode = document.getElementById("run-mode");
  mode.value = "stream";
  mode.dispatchEvent(new Event("change"));
  document.getElementById("streamer-name").value = video.streamer;
}

function buildStreamCard(v) {
  const card = document.createElement("div");
  card.className = "discover-card stream-card";
  card.innerHTML = `
    <div class="stream-thumb">
      <img src="${escapeHtml(v.thumbnail)}" alt="" loading="lazy">
      <span class="stream-badge">${v.live ? `<span class="live-dot"></span>LIVE · ${formatStreamLength(v.duration_sec)} so far` : formatStreamLength(v.duration_sec)}</span>
      <span class="stream-who">${escapeHtml(v.streamer)}</span>
      ${v.allowed ? `<span class="stream-ok" title="This channel is on your permission list (data/clip_channels.json)">permission ✓</span>` : ""}
    </div>
    <div class="discover-body">
      <div class="discover-title">${escapeHtml(v.title)}</div>
      <div class="discover-meta">
        <span>${v.live ? `${(v.live_viewers || 0).toLocaleString()} watching` : timeAgo(v.published_at)}</span>
        ${v.channel && v.streamer === "GTA 6" ? `<span>${escapeHtml(v.channel)}</span>` : ""}
        <span>${v.view_count.toLocaleString()} views</span>
        <span>${v.view_velocity.toLocaleString()}/day</span>
      </div>
      ${v.live ? `<div class="live-pick">Take the last <select class="live-min"><option>30</option><option selected>60</option><option>120</option><option>180</option></select> minutes</div>` : ""}
      <div class="input-card-actions">
        <button class="discover-use-btn primary-cta">${v.live ? "Clip the last minutes" : "Clip it"}</button>
        <button class="pill-btn discover-download-btn">${v.live ? "Download that part" : "Download"}</button>
      </div>
    </div>`;
  const liveUrl = () => v.live ? `${v.url}#live=${card.querySelector(".live-min").value}` : v.url;
  card.querySelector(".discover-use-btn").addEventListener("click", () => clipStream(v.live ? { ...v, url: liveUrl() } : v));
  card.querySelector(".discover-download-btn").addEventListener("click", () => downloadDiscoveredVideo(liveUrl()));
  return card;
}

function renderDiscoverStreams() {
  const sorts = {
    new: (a, b) => new Date(b.published_at) - new Date(a.published_at),
    hot: (a, b) => b.view_velocity - a.view_velocity,
    long: (a, b) => b.duration_sec - a.duration_sec,
  };
  const list = [...discoverVideos].sort(sorts[discoverSortEl.value] || sorts.new);
  discoverContentEl.innerHTML = "";
  if (!list.length) {
    discoverContentEl.innerHTML = `<div class="discover-empty">No long streams found for this filter.</div>`;
    return;
  }
  list.forEach((v) => discoverContentEl.appendChild(buildStreamCard(v)));
}

async function loadDiscover(force = false) {
  discoverLoadedOnce = true;
  discoverContentEl.innerHTML = `<div class="discover-loading">Loading streams...</div>`;
  try {
    const res = await fetch(`/api/discover?streamer=${encodeURIComponent(discoverStreamer)}${force === true ? "&refresh=true" : ""}`);
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      discoverContentEl.innerHTML = `<div class="discover-empty">${escapeHtml(err.detail || "Could not load streams.")}</div>`;
      return;
    }
    const data = await res.json();
    discoverVideos = data.videos;
    discoverStreamersEl.innerHTML = ["all", ...data.streamers].map((s) =>
      `<button class="discover-pill ${s === discoverStreamer ? "on" : ""}" data-streamer="${escapeHtml(s)}">${s === "all" ? "All" : escapeHtml(s)}</button>`).join("");
    renderDiscoverStreams();
  } catch (e) {
    discoverContentEl.innerHTML = `<div class="discover-empty">Could not load streams.</div>`;
  }
}

discoverStreamersEl.addEventListener("click", (e) => {
  const pill = e.target.closest("[data-streamer]");
  if (!pill) return;
  discoverStreamer = pill.dataset.streamer;
  loadDiscover();
});
discoverSortEl.addEventListener("change", renderDiscoverStreams);
discoverRefreshBtn.addEventListener("click", () => loadDiscover(true));

const selectedInputLabelEl = document.getElementById("selected-input-label");

function clearSelectedInput() {
  selectedInputPath = null;
  selectedInputLabelEl.style.display = "none";
  selectedInputLabelEl.innerHTML = "";
}

function useInputFile(file) {
  source = "file";
  tabs.forEach((t) => t.classList.toggle("active", t.dataset.source === "file"));
  urlInput.style.display = "none";
  fileInput.style.display = "none"; // hidden while a server-side file is selected instead
  fileInput.value = "";
  selectedInputPath = file.path;
  if (/_live_last|stream|gameplay|speed|kai/i.test(file.filename) && runModeEl.value !== "stream") {   // a stream recording: loud-moment mode, not "talking" (which transcribes everything and picks in-game dialogue)
    runModeEl.value = "stream";
    runModeEl.dispatchEvent(new Event("change"));
  }
  selectedInputLabelEl.innerHTML = `Using <strong>${escapeHtml(file.filename)}</strong> from input/ - <a href="#" id="clear-selected-input">choose a different file</a>`;
  selectedInputLabelEl.style.display = "";
  document.getElementById("clear-selected-input").addEventListener("click", (e) => {
    e.preventDefault();
    clearSelectedInput();
    fileInput.style.display = "";
  });
  location.hash = "#run";
}

function buildInputCard(file) {
  const card = document.createElement("div");
  card.className = "discover-card";
  const statusBits = [
    file.has_transcript ? "Transcribed" : "Not transcribed",
    file.plan_clip_count != null ? `${file.plan_clip_count} clip(s) planned` : "No plan yet",
  ];
  card.innerHTML = `
    ${file.thumbnail ? `<img src="${file.thumbnail}" alt="">` : `<div class="discover-card-noimg"></div>`}
    <div class="discover-body">
      <div class="discover-title">${escapeHtml(file.filename)}</div>
      <div class="discover-meta"><span>${file.size_mb} MB</span></div>
      <div class="discover-meta">${statusBits.map(escapeHtml).join(" &middot; ")}</div>
      <div class="input-card-actions">
        <button class="discover-use-btn">Use</button>
        <button class="pill-btn input-manage-btn">Manage</button>
        <button class="pill-btn input-delete-btn">Delete</button>
      </div>
    </div>
  `;
  card.querySelector(".discover-use-btn").addEventListener("click", () => useInputFile(file));
  card.querySelector(".input-manage-btn").addEventListener("click", () => openInputDetail(file));
  card.querySelector(".input-delete-btn").addEventListener("click", async () => {
    if (!confirm(`Delete ${file.filename} from input/? Its transcript and clip plan (if any) go with it. This can't be undone.`)) return;
    try {
      const res = await fetch(`/api/input-files/${encodeURIComponent(file.filename)}`, { method: "DELETE" });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        logLine(`[web] ${err.detail || "Could not delete this file."}`, "err");
        return;
      }
      card.remove();
      if (!inputContentEl.querySelector(".discover-card")) {
        inputContentEl.innerHTML = `<div class="discover-empty">No video files in input/ yet.</div>`;
      }
    } catch (e) {
      logLine("[web] Could not reach the server to delete this file.", "err");
    }
  });
  return card;
}

const inputContentEl = document.getElementById("input-content");
const inputRefreshBtn = document.getElementById("input-refresh-btn");

async function loadInputFiles() {
  inputLoadedOnce = true;
  inputContentEl.innerHTML = `<div class="discover-loading">Loading...</div>`;
  try {
    const res = await fetch("/api/input-files");
    if (!res.ok) {
      inputContentEl.innerHTML = `<div class="discover-empty">Could not load input files.</div>`;
      return;
    }
    const { files } = await res.json();
    if (!files.length) {
      inputContentEl.innerHTML = `<div class="discover-empty">No video files in input/ yet.</div>`;
      return;
    }
    inputContentEl.innerHTML = "";
    files.forEach((f) => inputContentEl.appendChild(buildInputCard(f)));
  } catch (e) {
    inputContentEl.innerHTML = `<div class="discover-empty">Could not load input files.</div>`;
  }
}

inputRefreshBtn.addEventListener("click", loadInputFiles);

document.getElementById("input-delete-all-btn").addEventListener("click", async () => {
  const count = inputContentEl.querySelectorAll(".discover-card").length;
  if (!count) return;
  if (!confirm(`Delete all ${count} video(s) from input/, plus their transcripts and clip plans? This can't be undone.`)) return;
  try {
    const res = await fetch("/api/input-files", { method: "DELETE" });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      logLine(`[web] ${err.detail || "Could not delete input files."}`, "err");
      return;
    }
    inputContentEl.innerHTML = `<div class="discover-empty">No video files in input/ yet.</div>`;
  } catch (e) {
    logLine("[web] Could not reach the server to delete input files.", "err");
  }
});

const inputDownloadUrlEl = document.getElementById("input-download-url");
const inputDownloadBtn = document.getElementById("input-download-btn");
const inputProgressWrap = document.getElementById("input-progress-wrap");
const inputProgressFill = document.getElementById("input-progress-fill");
const inputProgressStatus = document.getElementById("input-progress-status");

// Which of the Input/Filler tabs' progress bars a "download" run's messages
// should update - both share the same download action/run_lock, so only one
// can ever be active, but the UI still needs to know which bar to drive.
let activeDownloadTarget = null; // 'input' | 'filler'

// Shared by the Input tab's own downloader, its search results' "Download"
// button, and the Filler tab's downloader/search - keeps the download running
// in-place on whichever tab started it (no navigating to Run) with a visible
// progress bar, same run_lock/cancel machinery as any other run.
function startDownload(url, target) {
  if (runBtn.disabled) {
    logLine("[web] A run is already in progress - wait for it to finish first.", "err");
    return;
  }
  activeDownloadTarget = target;
  const wrap = target === "filler" ? fillerProgressWrap : inputProgressWrap;
  const fill = target === "filler" ? fillerProgressFill : inputProgressFill;
  const status = target === "filler" ? fillerProgressStatus : inputProgressStatus;
  wrap.style.display = "";
  fill.style.width = "0%";
  status.textContent = "Starting download...";
  setRunningUI(true);
  setStatus("running", "running");
  openRunSocket({ action: "download", url, target }, false);
}

inputDownloadBtn.addEventListener("click", () => {
  const url = inputDownloadUrlEl.value.trim();
  if (!url) {
    logLine("[web] Paste a YouTube URL first.", "err");
    return;
  }
  const part = document.getElementById("input-download-part").value;       // "" = everything; else only the last N minutes (download.py: "...#live=N")
  startDownload(part && !/#live=/.test(url) ? `${url}#live=${part}` : url, "input");
  inputDownloadUrlEl.value = "";
});

// --- Input tab search: a keyword search (same underlying YouTube search as
// the Filler tab's Discover, not the rights-verified curated Discover tab) -
// each result offers "Use" (send straight to the Run tab, no download needed)
// or "Download" (fetch into input/ with the progress bar above). ---
const inputDiscoverContentEl = document.getElementById("input-discover-content");
const inputDiscoverSearchBtn = document.getElementById("input-discover-search-btn");
const inputDiscoverQueryEl = document.getElementById("input-discover-query");

function buildInputDiscoverCard(video) {
  const card = document.createElement("div");
  card.className = "discover-card";
  card.innerHTML = `
    <img src="${video.thumbnail}" alt="">
    <div class="discover-body">
      <div class="discover-title">${escapeHtml(video.title)}</div>
      <div class="discover-meta">
        <span>${escapeHtml(video.channel)}</span>
        <span>${video.view_count.toLocaleString()} views</span>
      </div>
      <div class="input-card-actions">
        <button class="discover-use-btn">Use</button>
        <button class="pill-btn input-discover-download-btn">Download</button>
      </div>
    </div>
  `;
  card.querySelector(".discover-use-btn").addEventListener("click", () => useDiscoveredVideo(video));
  card.querySelector(".input-discover-download-btn").addEventListener("click", () => startDownload(video.url, "input"));
  return card;
}

async function loadInputDiscover() {
  const q = inputDiscoverQueryEl.value.trim();
  if (!q) {
    inputDiscoverContentEl.innerHTML = `<div class="discover-empty">Type something to search for.</div>`;
    return;
  }
  inputDiscoverContentEl.innerHTML = `<div class="discover-loading">Loading...</div>`;
  try {
    const res = await fetch(`/api/discover-input?q=${encodeURIComponent(q)}`);
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      inputDiscoverContentEl.innerHTML = `<div class="discover-empty">${escapeHtml(err.detail || "Could not load results.")}</div>`;
      return;
    }
    const { videos } = await res.json();
    if (!videos.length) {
      inputDiscoverContentEl.innerHTML = `<div class="discover-empty">No videos found.</div>`;
      return;
    }
    inputDiscoverContentEl.innerHTML = "";
    videos.forEach((v) => inputDiscoverContentEl.appendChild(buildInputDiscoverCard(v)));
  } catch (e) {
    inputDiscoverContentEl.innerHTML = `<div class="discover-empty">Could not load results.</div>`;
  }
}

inputDiscoverSearchBtn.addEventListener("click", loadInputDiscover);
inputDiscoverQueryEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter") loadInputDiscover();
});

const inputDiscoverPanel = document.getElementById("input-discover-panel");
const inputDiscoverCollapseBtn = document.getElementById("input-discover-collapse-btn");
inputDiscoverCollapseBtn.addEventListener("click", () => {
  const collapsed = inputDiscoverPanel.classList.toggle("collapsed");
  inputDiscoverCollapseBtn.setAttribute("aria-expanded", String(!collapsed));
});

// --- Filler tab: your own gameplay/background footage for the split-screen
// clip layout - a keyword-search "Discover" (not rights-verified like the
// main Discover tab's curated channels), a URL downloader with a visible
// progress bar, a manual upload, and delete. ---
const fillerContentEl = document.getElementById("filler-content");
const fillerRefreshBtn = document.getElementById("filler-refresh-btn");
const fillerDiscoverContentEl = document.getElementById("filler-discover-content");
const fillerDiscoverRefreshBtn = document.getElementById("filler-discover-refresh-btn");
const fillerDiscoverQueryEl = document.getElementById("filler-discover-query");
const fillerDownloadUrlEl = document.getElementById("filler-download-url");
const fillerDownloadBtn = document.getElementById("filler-download-btn");
const fillerFileInputEl = document.getElementById("filler-file-input");
const fillerProgressWrap = document.getElementById("filler-progress-wrap");
const fillerProgressFill = document.getElementById("filler-progress-fill");
const fillerProgressStatus = document.getElementById("filler-progress-status");

function buildFillerCard(file) {
  const card = document.createElement("div");
  card.className = "discover-card";
  card.innerHTML = `
    ${file.thumbnail ? `<img src="${file.thumbnail}" alt="">` : `<div class="discover-card-noimg"></div>`}
    <div class="discover-body">
      <div class="discover-title">${escapeHtml(file.filename)}</div>
      <div class="discover-meta"><span>${file.size_mb} MB</span></div>
      <button class="pill-btn filler-delete-btn">Delete</button>
    </div>
  `;
  card.querySelector(".filler-delete-btn").addEventListener("click", async () => {
    if (!confirm(`Delete ${file.filename} from filler/? This can't be undone.`)) return;
    try {
      const res = await fetch(`/api/filler-files/${encodeURIComponent(file.filename)}`, { method: "DELETE" });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        logLine(`[web] ${err.detail || "Could not delete this file."}`, "err");
        return;
      }
      card.remove();
    } catch (e) {
      logLine("[web] Could not reach the server to delete this file.", "err");
    }
  });
  return card;
}

async function loadFillerFiles() {
  fillerLoadedOnce = true;
  fillerContentEl.innerHTML = `<div class="discover-loading">Loading...</div>`;
  try {
    const res = await fetch("/api/filler-files");
    if (!res.ok) {
      fillerContentEl.innerHTML = `<div class="discover-empty">Could not load filler files.</div>`;
      return;
    }
    const { files } = await res.json();
    if (!files.length) {
      fillerContentEl.innerHTML = `<div class="discover-empty">No filler footage in filler/ yet - download or upload some above.</div>`;
      return;
    }
    fillerContentEl.innerHTML = "";
    files.forEach((f) => fillerContentEl.appendChild(buildFillerCard(f)));
  } catch (e) {
    fillerContentEl.innerHTML = `<div class="discover-empty">Could not load filler files.</div>`;
  }
}

fillerRefreshBtn.addEventListener("click", loadFillerFiles);

function buildFillerDiscoverCard(video) {
  const card = document.createElement("div");
  card.className = "discover-card";
  card.innerHTML = `
    <img src="${video.thumbnail}" alt="">
    <div class="discover-body">
      <div class="discover-title">${escapeHtml(video.title)}</div>
      <div class="discover-meta">
        <span>${escapeHtml(video.channel)}</span>
        <span>${video.view_count.toLocaleString()} views</span>
      </div>
      <button class="discover-use-btn">Download</button>
    </div>
  `;
  card.querySelector(".discover-use-btn").addEventListener("click", () => startDownload(video.url, "filler"));
  return card;
}

async function loadFillerDiscover() {
  fillerDiscoverContentEl.innerHTML = `<div class="discover-loading">Loading...</div>`;
  try {
    const q = fillerDiscoverQueryEl.value.trim() || "minecraft parkour gameplay no copyright";
    const res = await fetch(`/api/discover-filler?q=${encodeURIComponent(q)}`);
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      fillerDiscoverContentEl.innerHTML = `<div class="discover-empty">${escapeHtml(err.detail || "Could not load suggestions.")}</div>`;
      return;
    }
    const { videos } = await res.json();
    if (!videos.length) {
      fillerDiscoverContentEl.innerHTML = `<div class="discover-empty">No videos found.</div>`;
      return;
    }
    fillerDiscoverContentEl.innerHTML = "";
    videos.forEach((v) => fillerDiscoverContentEl.appendChild(buildFillerDiscoverCard(v)));
  } catch (e) {
    fillerDiscoverContentEl.innerHTML = `<div class="discover-empty">Could not load suggestions.</div>`;
  }
}

fillerDiscoverRefreshBtn.addEventListener("click", loadFillerDiscover);
fillerDiscoverQueryEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter") loadFillerDiscover();
});

const fillerDiscoverPanel = document.getElementById("filler-discover-panel");
const fillerDiscoverCollapseBtn = document.getElementById("filler-discover-collapse-btn");
fillerDiscoverCollapseBtn.addEventListener("click", () => {
  const collapsed = fillerDiscoverPanel.classList.toggle("collapsed");
  fillerDiscoverCollapseBtn.setAttribute("aria-expanded", String(!collapsed));
});

fillerDownloadBtn.addEventListener("click", () => {
  const url = fillerDownloadUrlEl.value.trim();
  if (!url) {
    logLine("[web] Paste a YouTube URL first.", "err");
    return;
  }
  startDownload(url, "filler");
  fillerDownloadUrlEl.value = "";
});

fillerFileInputEl.addEventListener("change", async () => {
  const file = fillerFileInputEl.files[0];
  if (!file) return;
  fillerProgressWrap.style.display = "";
  fillerProgressFill.style.width = "100%";
  fillerProgressStatus.textContent = `Uploading ${file.name}...`;
  try {
    const form = new FormData();
    form.append("file", file);
    const res = await fetch("/api/upload-filler", { method: "POST", body: form });
    if (!res.ok) throw new Error("Upload failed");
    fillerProgressStatus.textContent = "Uploaded.";
    loadFillerFiles();
  } catch (e) {
    fillerProgressStatus.textContent = "";
    fillerProgressWrap.style.display = "none";
    logLine(`[web] ${e.message}`, "err");
  }
  fillerFileInputEl.value = "";
});

// --- Per-input detail view: transcribe on demand, copy the prompt for an
// outside model, paste its JSON result back as a real validated plan, cut
// clips straight from an existing plan, and see/upload just this file's
// clips - all without needing to run the whole pipeline over again. ---
const inputDetailOverlay = document.getElementById("input-detail-overlay");
const inputDetailTitle = document.getElementById("input-detail-title");
const inputDetailClose = document.getElementById("input-detail-close");
const detailTranscriptArea = document.getElementById("detail-transcript-area");
const detailMaxClipsEl = document.getElementById("detail-max-clips");
const detailPromptArea = document.getElementById("detail-prompt-area");
const detailPasteJson = document.getElementById("detail-paste-json");
const detailSavePlanBtn = document.getElementById("detail-save-plan-btn");
const detailPasteStatus = document.getElementById("detail-paste-status");
const detailPlanArea = document.getElementById("detail-plan-area");
const detailClipsArea = document.getElementById("detail-clips-area");

let currentDetailFile = null;

function closeInputDetail() {
  inputDetailOverlay.style.display = "none";
  currentDetailFile = null;
}
inputDetailClose.addEventListener("click", closeInputDetail);
inputDetailOverlay.addEventListener("click", (e) => {
  if (e.target === inputDetailOverlay) closeInputDetail();
});

// `source` is the text, or a promise of it. Pass the promise (not an awaited
// result): browsers only allow clipboard writes right after a click, and Safari
// rejects one that comes after a slow fetch. Handing the clipboard a promise
// keeps the click's permission alive while the text loads. If copying still
// fails, the text is shown in a box to copy by hand - the Run tab's terminal
// (where logLine writes) is hidden behind this modal, so an error logged only
// there looks like the button did nothing.
async function copyToClipboard(source, btn) {
  const original = btn.dataset.originalLabel || btn.textContent;
  btn.dataset.originalLabel = original;
  const flash = (label) => {
    btn.textContent = label;
    setTimeout(() => { btn.textContent = original; }, 1800);
  };
  try {
    if (navigator.clipboard && window.ClipboardItem) {
      const blob = Promise.resolve(source).then((t) => new Blob([t], { type: "text/plain" }));
      await navigator.clipboard.write([new ClipboardItem({ "text/plain": blob })]);
    } else if (navigator.clipboard) {
      await navigator.clipboard.writeText(await source);
    } else {
      throw new Error("clipboard access needs http://localhost (or https)");
    }
    flash("Copied!");
  } catch (e) {
    let text;
    try { text = await source; } catch (loadErr) {
      flash("Couldn't load");
      logLine(`[web] ${loadErr.message}`, "err");
      return;
    }
    // The browser said no - the server runs on this same machine, so ask it
    // to put the text on the system clipboard instead.
    try {
      const res = await fetch("/api/copy-to-clipboard", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      if (res.ok) {
        flash("Copied!");
        return;
      }
    } catch (serverErr) {
      // fall through to the manual box below
    }
    let box = btn.parentElement.querySelector(".copy-fallback");
    if (!box) {
      box = document.createElement("textarea");
      box.className = "copy-fallback";
      box.readOnly = true;
      box.rows = 4;
      box.style.cssText = "display:block;width:100%;margin-top:8px";
      btn.parentElement.appendChild(box);
    }
    box.value = text;
    box.focus();
    box.select();
    flash("Select & copy below");
    logLine(`[web] Could not copy to clipboard automatically: ${e.message}`, "err");
  }
}

// Reuses the exact same run pipeline (Run tab's terminal, RunState replay,
// model fallback, etc.) for transcribing or cutting from a plan - these are
// just different "actions" on the same worker, not a separate mini-workflow.
function startInputAction(action, file, extra) {
  closeInputDetail();
  resetOutput();
  clipsEl.innerHTML = "";
  clipCount = 0;
  clipCountEl.textContent = "";
  autoUploadHalted = false;
  setRunningUI(true);
  setStatus("running", "running");
  location.hash = "#run";
  openRunSocket({ action, video_path: file.path, ...extra }, false);
}

// Clones the Run tab's Whisper model <select> (same options, single source
// of truth) so the Manage modal can pick a model for this one file without
// touching - or being silently overridden by - whatever's chosen on Run.
function buildWhisperModelSelect(id) {
  const source = document.getElementById("whisper-model");
  const clone = source.cloneNode(true);
  clone.id = id;
  clone.value = source.value; // cloneNode only copies the HTML-default selection, not the live one
  return clone;
}

async function openInputDetail(file) {
  currentDetailFile = file;
  inputDetailTitle.textContent = file.filename;
  inputDetailOverlay.style.display = "flex";
  detailPasteJson.style.display = "none";
  detailSavePlanBtn.style.display = "none";
  detailPasteStatus.textContent = "";

  if (file.has_transcript) {
    detailTranscriptArea.innerHTML = `
      <button class="pill-btn" id="detail-copy-transcript-btn">Copy transcript</button>
      <div class="field-row" style="margin-top:10px;align-items:flex-end">
        <div class="field" style="flex:0 0 auto;min-width:140px">
          <label for="detail-whisper-model">Re-transcribe with a different model</label>
          <span id="detail-whisper-model-slot"></span>
        </div>
        <button class="pill-btn" id="detail-retranscribe-btn">Re-transcribe</button>
      </div>
    `;
    document.getElementById("detail-copy-transcript-btn").addEventListener("click", (e) => {
      copyToClipboard(
        fetch(`/api/input-file/${encodeURIComponent(file.stem)}/transcript`)
          .then((res) => res.json())
          .then((data) => {
            if (typeof data.text !== "string") throw new Error(data.detail || "Could not load transcript.");
            return data.text;
          }),
        e.currentTarget,
      );
    });
    const modelSelect = buildWhisperModelSelect("detail-whisper-model");
    document.getElementById("detail-whisper-model-slot").replaceWith(modelSelect);
    document.getElementById("detail-retranscribe-btn").addEventListener("click", () => {
      startInputAction("transcribe", file, { whisper_model: modelSelect.value });
    });
  } else {
    detailTranscriptArea.innerHTML = `
      <div class="field" style="max-width:200px">
        <label for="detail-whisper-model">Transcription model</label>
        <span id="detail-whisper-model-slot"></span>
      </div>
      <button class="upload-btn" id="detail-transcribe-btn" style="margin-top:10px">Transcribe</button>
    `;
    const modelSelect = buildWhisperModelSelect("detail-whisper-model");
    document.getElementById("detail-whisper-model-slot").replaceWith(modelSelect);
    document.getElementById("detail-transcribe-btn").addEventListener("click", () => {
      startInputAction("transcribe", file, { whisper_model: modelSelect.value });
    });
  }

  if (file.has_transcript) {
    detailMaxClipsEl.style.display = "";
    detailPromptArea.innerHTML = `
      <label for="detail-prompt-mode" style="margin-right:6px">Prompt for</label>
      <select id="detail-prompt-mode" style="margin-right:10px">
        <option value="auto">Automatic (how it was transcribed)</option>
        <option value="stream">Livestream (loud moments, reactions)</option>
        <option value="talk">Podcast / talking</option>
      </select>
      <button class="pill-btn" id="detail-copy-system-btn">Copy system prompt</button>
      <button class="pill-btn" id="detail-copy-user-btn">Copy user prompt (transcript)</button>
    `;
    // Seeded from the Run tab's Max clips field so it starts at whatever
    // you'd get from a full pipeline run, but it's a real, visible, editable
    // field here - not a silently-inherited value the prompt just happens
    // to bake in without you ever having set it for this file.
    detailMaxClipsEl.value = document.getElementById("max-clips").value || "8";
    const minDur = parseFloat(document.getElementById("min-duration").value) || 30;
    const maxDur = parseFloat(document.getElementById("max-duration").value) || 45;
    let cachedPrompt = null;
    const getPrompt = async () => {
      if (cachedPrompt) return cachedPrompt;
      const maxClips = parseInt(detailMaxClipsEl.value, 10) || 8;
      const promptUrl = `/api/input-file/${encodeURIComponent(file.stem)}/prompt?max_clips=${maxClips}&min_duration=${minDur}&max_duration=${maxDur}&mode=${document.getElementById("detail-prompt-mode").value}`;
      const res = await fetch(promptUrl);
      const data = await res.json().catch(() => ({}));
      if (!res.ok || typeof data.system !== "string" || typeof data.user !== "string") {
        throw new Error(data.detail || "Could not build the prompt for this file.");
      }
      cachedPrompt = data;
      return cachedPrompt;
    };
    detailMaxClipsEl.oninput = () => { cachedPrompt = null; };
    document.getElementById("detail-prompt-mode").onchange = () => { cachedPrompt = null; };
    document.getElementById("detail-copy-system-btn").addEventListener("click", (e) => {
      copyToClipboard(getPrompt().then((p) => p.system), e.currentTarget);
    });
    document.getElementById("detail-copy-user-btn").addEventListener("click", (e) => {
      copyToClipboard(getPrompt().then((p) => p.user), e.currentTarget);
    });
    detailPasteJson.style.display = "";
    detailSavePlanBtn.style.display = "";
    detailPasteJson.value = "";
  } else {
    detailMaxClipsEl.style.display = "none";
    detailPromptArea.innerHTML = `<div class="analytics-empty">Transcribe this file first - the prompt needs the transcript.</div>`;
  }

  if (file.plan_clip_count != null) {
    const staleTranscriptWarning = file.has_transcript && !file.has_word_level_transcript
      ? `<div class="field-hint">This file's transcript predates word-by-word captions, and "Cut clips from plan" never re-transcribes - captions will burn in as full sentences until you hit Re-transcribe above.</div>`
      : "";
    detailPlanArea.innerHTML = `
      <div class="field-hint">${file.plan_clip_count} clip(s) planned.</div>
      <div class="field checkbox-field">
        <label><input id="detail-burn-captions" type="checkbox" /> Burn in captions (word-by-word karaoke style)</label>
      </div>
      ${staleTranscriptWarning}
      <div class="field checkbox-field">
        <label><input id="detail-add-voiceover" type="checkbox" /> Add AI voiceover intro</label>
      </div>
      <button class="upload-btn" id="detail-cut-btn">Cut clips from plan</button>
    `;
    // Seeded from the Run tab's checkboxes so this starts at whatever a full
    // pipeline run would use, but it's a real, editable toggle here - not a
    // silently-inherited value this one file is stuck with.
    const detailBurnCaptionsEl = document.getElementById("detail-burn-captions");
    const detailAddVoiceoverEl = document.getElementById("detail-add-voiceover");
    detailBurnCaptionsEl.checked = document.getElementById("burn-captions").checked;
    detailAddVoiceoverEl.checked = document.getElementById("add-voiceover").checked;
    document.getElementById("detail-cut-btn").addEventListener("click", () => {
      startInputAction("cut_plan", file, {
        plan_path: `clips/${file.stem}_plan.json`,
        transcript_path: file.has_transcript ? `transcripts/${file.stem}.json` : null,
        burn_captions: detailBurnCaptionsEl.checked,
        add_voiceover: detailAddVoiceoverEl.checked,
      });
    });
  } else {
    detailPlanArea.innerHTML = `<div class="analytics-empty">No plan yet - paste a model's JSON response above, or run the full pipeline on this file from the Run tab.</div>`;
  }

  detailClipsArea.innerHTML = `<div class="analytics-empty">Loading...</div>`;
  try {
    const res = await fetch(`/api/existing-clips?stem=${encodeURIComponent(file.stem)}`);
    const { clips } = await res.json();
    detailClipsArea.innerHTML = clips.length ? "" : `<div class="analytics-empty">No clips cut for this file yet.</div>`;
    clips.forEach((clip) => detailClipsArea.appendChild(buildClipCard(clip, { track: false })));
  } catch (e) {
    detailClipsArea.innerHTML = `<div class="analytics-empty">Could not load clips.</div>`;
  }
}

detailSavePlanBtn.addEventListener("click", async () => {
  if (!currentDetailFile) return;
  const raw = detailPasteJson.value;
  if (!raw.trim()) {
    detailPasteStatus.textContent = "Paste the model's JSON response first.";
    return;
  }
  detailPasteStatus.textContent = "Validating...";
  try {
    const res = await fetch(`/api/input-file/${encodeURIComponent(currentDetailFile.stem)}/plan`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ raw, streamer: document.getElementById("streamer-name").value.trim() || null }),
    });
    const data = await res.json();
    if (!res.ok) {
      detailPasteStatus.textContent = data.detail || "Could not validate the pasted plan.";
      return;
    }
    detailPasteStatus.textContent = `Saved - ${data.clips.length} clip(s) validated.`;
    currentDetailFile.plan_clip_count = data.clips.length;
    openInputDetail(currentDetailFile); // refresh the plan/clips sections in place
    loadInputFiles(); // refresh this file's card status badge in the background
  } catch (e) {
    detailPasteStatus.textContent = "Could not reach the server.";
  }
});

autoUploadEl.addEventListener("change", () => {
  autoPrivacyField.style.display = autoUploadEl.checked ? "" : "none";
});

fileInput.addEventListener("change", () => {
  // The user picked a real file through the native picker - that takes over
  // from whatever was selected via the Input tab's "Use" button, if anything.
  if (fileInput.files[0]) clearSelectedInput();
});

tabs.forEach((tab) => {
  tab.addEventListener("click", () => {
    source = tab.dataset.source;
    tabs.forEach((t) => t.classList.toggle("active", t === tab));
    urlInput.style.display = source === "url" ? "" : "none";
    fileInput.style.display = source === "file" ? "" : "none";
    clearSelectedInput();
  });
});

function setStatus(text, cls) {
  statusEl.textContent = text;
  statusEl.className = `status ${cls}`;
}

// A new job starts: clear the raw log and restart the Activity card.
function resetOutput() {
  terminalEl.innerHTML = "";
  Activity.reset();
}

function showCaptionPopup(title, caption) {          // a TikTok draft carries no caption: show it ready to copy
  const wrap = document.createElement("div");
  wrap.style.cssText = "position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:9999;display:flex;align-items:center;justify-content:center;padding:16px";
  const box = document.createElement("div");
  box.style.cssText = "background:#1b1b1f;color:#eee;border-radius:12px;padding:20px;max-width:520px;width:100%;box-shadow:0 10px 40px rgba(0,0,0,.5)";
  const h = document.createElement("div");
  h.style.cssText = "font-weight:600;margin-bottom:10px";
  h.textContent = "Paste this caption in the TikTok draft";
  const sub = document.createElement("div");
  sub.style.cssText = "font-size:12px;opacity:.7;margin-bottom:10px";
  sub.textContent = title;
  const ta = document.createElement("textarea");
  ta.value = caption; ta.rows = 7; ta.readOnly = true;
  ta.style.cssText = "width:100%;box-sizing:border-box;background:#101013;color:#eee;border:1px solid #333;border-radius:8px;padding:10px;font:inherit";
  const row = document.createElement("div");
  row.style.cssText = "display:flex;gap:8px;margin-top:12px;justify-content:flex-end";
  const copy = document.createElement("button");
  copy.textContent = "Copy caption";
  copy.onclick = async () => {
    try { await navigator.clipboard.writeText(caption); copy.textContent = "Copied"; } catch (e) { ta.select(); document.execCommand("copy"); copy.textContent = "Copied"; }
  };
  const close = document.createElement("button");
  close.textContent = "Close";
  close.onclick = () => wrap.remove();
  row.append(copy, close);
  box.append(h, sub, ta, row);
  wrap.append(box);
  wrap.addEventListener("click", (e) => { if (e.target === wrap) wrap.remove(); });
  document.body.appendChild(wrap);
}

function logLine(text, cls) {
  const line = document.createElement("div");
  if (cls) line.className = cls;
  line.textContent = text;
  terminalEl.appendChild(line);
  terminalEl.scrollTop = terminalEl.scrollHeight;
  Activity.feed(text, cls);        // the readable version: a headline, a progress bar, steps
}

function buildClipCard(clip, { track = true } = {}) {
  const card = document.createElement("div");
  card.className = "clip-card";

  const durationSec = Math.round(clip.end - clip.start);
  const posted = { ...(clip.posted || {}) };
  if (clip.youtube_video_id && !posted.youtube) posted.youtube = { id: clip.youtube_video_id };
  const wanted = selectedPlatforms();
  const missingPlatforms = wanted.filter((p) => !posted[p]);              // chosen platforms that this clip is not on yet
  const alreadyUploaded = Boolean(Object.keys(posted).length) && missingPlatforms.length === 0;
  const partlyUploaded = Boolean(Object.keys(posted).length) && missingPlatforms.length > 0;
  const PLAT = { youtube: "YouTube", tiktok: "TikTok", facebook: "Facebook", instagram: "Instagram" };
  const META_MAX = { instagram: 900 };                      // Meta's real Reels limits (seconds) through the API
  const tooLongFor = (p) => META_MAX[p] && durationSec > META_MAX[p];
  const tooLongForMeta = Object.keys(META_MAX).some(tooLongFor);
  const chips = Object.keys(PLAT).filter((p) => posted[p] || (clip.failed || {})[p] || wanted.includes(p)).map((p) => {
    const ok = Boolean(posted[p]);
    const why = ok ? (p === "tiktok" ? "draft in your TikTok inbox" : "posted") : ((clip.failed || {})[p] || (tooLongFor(p) ? `clip is over ${META_MAX[p]} s - ${PLAT[p]} reels take ${META_MAX[p]} s max` : "not posted yet"));
    return `<span title="${escapeHtml(why)}" style="display:inline-block;margin:2px 6px 0 0;padding:2px 8px;border-radius:10px;font-size:11px;background:${ok ? "#1d3b2a" : "#3d2326"};color:${ok ? "#7be0a0" : "#ff9a9a"}">${ok ? "&#10003;" : "&#10007;"} ${PLAT[p]}</span>`;
  }).join("");
  const overFor = wanted.filter((p) => tooLongFor(p) && !posted[p]);
  const metaWarn = overFor.length
    ? `<div class="clip-meta" style="color:#ff9a9a">${durationSec}s is over ${overFor.map((p) => PLAT[p] + "'s " + META_MAX[p] + " s").join(" and ")} reel limit - ${overFor.length > 1 ? "they" : "it"} will refuse it. Trim it or untick ${overFor.length > 1 ? "them" : "it"}.</div>` : "";
  const failedNote = Object.entries(clip.failed || {}).filter(([p]) => !posted[p]).map(([p, e]) => `<div class="clip-meta" style="color:#ff9a9a">${PLAT[p] || p} failed: ${escapeHtml(e)}</div>`).join("");
  const isSplitScreen = clip.format === "split_screen";
  card.innerHTML = `
    <video src="${clip.url}" controls preload="metadata"></video>
    <div class="clip-body">
      <div class="clip-title">${escapeHtml(clip.title)}</div>
      <div class="clip-meta">${durationSec}s &middot; ${escapeHtml(clip.video_path.split("/").pop())}${isSplitScreen ? " &middot; Split-screen" : ""}</div>
      <div class="clip-status">${chips}</div>${failedNote}${metaWarn}
      <div class="clip-actions">
        <select class="privacy-select" ${alreadyUploaded || partlyUploaded ? "disabled" : ""}>
          <option value="public" selected>public</option>
          <option value="unlisted">unlisted</option>
          <option value="private">private</option>
        </select>
        <a class="pill-btn download-btn" href="${clip.url}" download="${escapeHtml(clip.video_path.split("/").pop())}" title="Save this clip to your computer" style="text-decoration:none;display:inline-block">Download</a>
        <button class="upload-btn${alreadyUploaded ? " uploaded" : ""}">${alreadyUploaded ? "Uploaded (view)" : partlyUploaded ? "Post to " + missingPlatforms.map((p) => PLAT[p]).join(" + ") : "Upload"}</button>
      </div>
      ${!isSplitScreen && !alreadyUploaded && !partlyUploaded
        ? `<div class="split-screen-row" style="margin-top:8px">
             <select class="filler-select"><option value="">Loading filler clips...</option></select>
             <button class="pill-btn split-screen-btn">Make split-screen version</button>
           </div>`
        : ""}
    </div>
  `;

  const uploadBtn = card.querySelector(".upload-btn");
  const privacySelect = card.querySelector(".privacy-select");

  if (alreadyUploaded) {
    const firstUrl = Object.values(posted).map((r) => r.url).find(Boolean) || (clip.youtube_video_id ? `https://www.youtube.com/watch?v=${clip.youtube_video_id}` : "#");
    uploadBtn.onclick = () => {
      // Decide at click time, not at render time: the platform ticks may have changed (or loaded) since this card was drawn.
      const missingNow = selectedPlatforms().filter((p) => !posted[p]);
      if (missingNow.length) {
        uploadBtn.onclick = null;
        enqueueUpload(card, uploadBtn, privacySelect, clip);
      } else {
        window.open(firstUrl, "_blank");
      }
    };
    uploadBtn.title = "Posted. Tick another platform above and click again to post there too; otherwise this opens the post.";
  } else {
    uploadBtn.addEventListener("click", () => {
      enqueueUpload(card, uploadBtn, privacySelect, clip);
    });
    // Tracked so "Upload all" (on the main Clips tab) can queue every
    // not-yet-uploaded clip currently shown there, without needing to
    // re-derive clip data from the DOM. A per-input detail view shows the
    // same underlying clips too, but opts out (track: false) - otherwise
    // the same clip would be queued twice, and the second attempt would
    // fail (the file/meta are deleted after the first upload succeeds).
    if (track) allClipEntries.push({ card, uploadBtn, privacySelect, clip });
  }

  // Split-tests the Minecraft-style split-screen layout against the normal
  // one on just this clip, instead of committing the whole channel to it -
  // the filler clip itself is chosen from the dropdown, but the start point
  // within it is always random, so reusing the same filler clip still gives
  // a different background each time.
  const splitBtn = card.querySelector(".split-screen-btn");
  const fillerSelect = card.querySelector(".filler-select");
  if (fillerSelect) {
    fetch("/api/filler-files")
      .then((r) => r.json())
      .then(({ files }) => {
        if (!files || !files.length) {
          fillerSelect.innerHTML = `<option value="">No filler clips - add some in the Filler tab</option>`;
          fillerSelect.disabled = true;
          splitBtn.disabled = true;
          return;
        }
        fillerSelect.innerHTML = files
          .map((f) => `<option value="${escapeHtml(f.filename)}">${escapeHtml(f.filename)}</option>`)
          .join("");
      })
      .catch(() => {
        fillerSelect.innerHTML = `<option value="">Could not load filler clips</option>`;
        fillerSelect.disabled = true;
        splitBtn.disabled = true;
      });
  }
  if (splitBtn) {
    splitBtn.addEventListener("click", () => makeSplitScreenVersion(card, splitBtn, fillerSelect, clip, track));
  }

  return card;
}

// Shared by a single card's "Make split-screen version" button and the
// Clips tab's "Split-screen all" bulk button, so the two can't drift -
// returns true/false so a bulk caller can tell success from failure without
// needing to inspect button state itself.
async function makeSplitScreenVersion(card, splitBtn, fillerSelect, clip, track) {
  splitBtn.disabled = true;
  splitBtn.textContent = "Making split-screen version...";
  try {
    const res = await fetch("/api/clips/split-screen", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ meta_path: clip.meta_path, filler_filename: fillerSelect.value }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "Could not make a split-screen version.");
    const newCard = buildClipCard(data, { track });
    if (data.deleted_original) {
      card.replaceWith(newCard);            // the split version replaces the original - one version, not two
    } else {
      card.querySelector(".split-screen-row").remove();
      card.insertAdjacentElement("afterend", newCard);
      if (track) { clipCount += 1; clipCountEl.textContent = `(${clipCount})`; }
    }
    return true;
  } catch (e) {
    logLine(`[web] ${e.message}`, "err");
    splitBtn.disabled = false;
    splitBtn.textContent = "Make split-screen version";
    return false;
  }
}

document.getElementById("split-all-btn").addEventListener("click", async () => {
  // A fixed snapshot taken now - newly-created split-screen variants get
  // pushed into allClipEntries too (for their own "Upload all" tracking),
  // but iterating a snapshot instead of the live array means this loop
  // never picks up its own output and tries to split it again.
  const targets = allClipEntries.filter(
    ({ clip, uploadBtn }) => clip.format !== "split_screen" && !uploadBtn.classList.contains("uploaded")
  );
  if (!targets.length) {
    logLine("[web] No clips available to split-screen (already split-screen, or already uploaded).", "err");
    return;
  }

  const splitAllBtn = document.getElementById("split-all-btn");
  splitAllBtn.disabled = true;
  let done = 0;
  for (const { card, clip } of targets) {
    splitAllBtn.textContent = `Split-screen all (${done}/${targets.length})...`;
    const splitBtn = card.querySelector(".split-screen-btn");
    const fillerSelect = card.querySelector(".filler-select");
    if (splitBtn && !splitBtn.disabled && fillerSelect && fillerSelect.value) {
      // One at a time, not all at once - the same reasoning as uploadQueue:
      // several ffmpeg encodes running concurrently would hit CPU much
      // harder than doing them in sequence.
      await makeSplitScreenVersion(card, splitBtn, fillerSelect, clip, true);
    } else if (fillerSelect && !fillerSelect.value) {
      logLine(`[web] Skipped "${clip.title}" - no filler clip selected/available yet.`, "err");
    }
    done += 1;
  }
  splitAllBtn.disabled = false;
  splitAllBtn.textContent = "Split-screen all";
});

function addClipCard(clip) {
  clipCount += 1;
  clipCountEl.textContent = `(${clipCount})`;

  const card = buildClipCard(clip);
  clipsEl.appendChild(card);

  if (autoUploadEl.checked && !autoUploadHalted) {
    const uploadBtn = card.querySelector(".upload-btn");
    const privacySelect = card.querySelector(".privacy-select");
    privacySelect.value = autoPrivacyEl.value;
    enqueueUpload(card, uploadBtn, privacySelect, clip);
  }
}

// Clips already sitting in output/ from before this page was opened (a past
// CLI run, or clips left over from before a server restart) - shown on load
// so they don't need a fresh pipeline run just to be reviewed or uploaded.
async function loadExistingClips() {
  try {
    const res = await fetch("/api/existing-clips");
    if (!res.ok) return;
    const { clips } = await res.json();
    clips.forEach((clip) => {
      clipCount += 1;
      clipsEl.appendChild(buildClipCard(clip));
    });
    if (clipCount > 0) clipCountEl.textContent = `(${clipCount})`;
  } catch (e) {
    // Non-critical - existing clips just won't show until a run adds new ones.
  }
}

loadExistingClips();

const shortFileEl = document.getElementById("short-file");
const shortTitleEl = document.getElementById("short-title");
const shortAddBtn = document.getElementById("short-add-btn");
const shortStatusEl = document.getElementById("short-status");
shortAddBtn.addEventListener("click", async () => {
  const file = shortFileEl.files[0];
  const link = document.getElementById("short-url").value.trim();
  if (!file && !link) { shortStatusEl.textContent = "Choose a video file or paste a link first."; return; }
  shortAddBtn.disabled = true;
  shortStatusEl.textContent = "Getting the video and building the clip (download, transcribe, captions, template) - a minute or two...";
  try {
    const form = new FormData();
    if (file) form.append("file", file);
    if (link) form.append("url", link);
    form.append("title", shortTitleEl.value.trim());
    form.append("captions", document.getElementById("short-captions").checked ? "1" : "0");
    form.append("gta_tag", document.getElementById("short-gta").checked ? "1" : "0");
    form.append("layout", document.getElementById("short-split").checked ? "split" : "normal");
    const res = await fetch("/api/upload-short", { method: "POST", body: form });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || "Could not build the clip");
    const clip = await res.json();
    addClipCard(clip);
    shortStatusEl.textContent = `Added: ${clip.title}`;
    shortFileEl.value = ""; shortTitleEl.value = ""; document.getElementById("short-url").value = "";
  } catch (e) {
    shortStatusEl.textContent = `Failed: ${e.message}`;
  } finally {
    shortAddBtn.disabled = false;
  }
});

// ---------------------------------------------------------------- Analytics: every episode, every platform (analytics_pull.py -> /api/analytics-data)
const AN_PLATFORMS = [
  { key: "youtube", label: "YouTube", color: "#ff5a5a" },
  { key: "instagram", label: "Instagram", color: "#c86bff" },
  { key: "facebook", label: "Facebook", color: "#4d8dff" },
  { key: "tiktok", label: "TikTok", color: "#2ee6d0" },
];

function anNiceMax(v) {
  if (v <= 10) return 10;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  return Math.ceil(v / p) * p;
}

function anLineChart(rows) {
  const W = 900, H = 320, L = 46, R = 14, T = 16, B = 34;
  const max = anNiceMax(Math.max(1, ...rows.flatMap((r) => AN_PLATFORMS.map((p) => r.views[p.key] || 0))));
  const x = (i) => L + (rows.length === 1 ? 0 : (i * (W - L - R)) / (rows.length - 1));
  const y = (v) => T + (H - T - B) * (1 - v / max);
  let svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block" role="img" aria-label="Views per episode and platform">`;
  rows.forEach((r, i) => {                                       // the calm-style episodes get a faint band
    if (r.style === "calm") svg += `<rect x="${x(i) - 11}" y="${T}" width="22" height="${H - T - B}" fill="rgba(255,255,255,.07)"/>`;
  });
  for (let g = 0; g <= 4; g++) {
    const v = (max * g) / 4;
    svg += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="rgba(255,255,255,.08)"/><text x="${L - 8}" y="${y(v) + 4}" text-anchor="end" fill="rgba(255,255,255,.5)" font-size="11">${v}</text>`;
  }
  rows.forEach((r, i) => {
    if (i % 2 === 0 || i === rows.length - 1) svg += `<text x="${x(i)}" y="${H - 12}" text-anchor="middle" fill="rgba(255,255,255,.5)" font-size="11">${r.n}</text>`;
  });
  AN_PLATFORMS.forEach((p) => {
    let d = "", open = false;
    rows.forEach((r, i) => {
      const v = r.views[p.key];
      if (v === undefined) { open = false; return; }
      d += `${open ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)} `; open = true;
    });
    if (d) svg += `<path d="${d}" fill="none" stroke="${p.color}" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>`;
    rows.forEach((r, i) => {
      const v = r.views[p.key];
      if (v !== undefined) svg += `<circle cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}" r="3.6" fill="${p.color}"><title>Episode ${r.n} (SCP-${r.scp}) - ${p.label}: ${v} views</title></circle>`;
    });
  });
  return svg + `</svg>`;
}

function anStackChart(rows) {
  const W = 900, H = 260, L = 46, R = 14, T = 12, B = 34;
  const totals = rows.map((r) => AN_PLATFORMS.reduce((a, p) => a + (r.views[p.key] || 0), 0));
  const max = anNiceMax(Math.max(1, ...totals));
  const bw = Math.max(6, ((W - L - R) / rows.length) * 0.66);
  const x = (i) => L + ((i + 0.5) * (W - L - R)) / rows.length;
  const y = (v) => T + (H - T - B) * (1 - v / max);
  let svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block" role="img" aria-label="Total views per episode">`;
  for (let g = 0; g <= 4; g++) {
    const v = (max * g) / 4;
    svg += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="rgba(255,255,255,.08)"/><text x="${L - 8}" y="${y(v) + 4}" text-anchor="end" fill="rgba(255,255,255,.5)" font-size="11">${v}</text>`;
  }
  rows.forEach((r, i) => {
    let acc = 0;
    AN_PLATFORMS.forEach((p) => {
      const v = r.views[p.key] || 0;
      if (!v) return;
      svg += `<rect x="${(x(i) - bw / 2).toFixed(1)}" y="${y(acc + v).toFixed(1)}" width="${bw.toFixed(1)}" height="${(y(acc) - y(acc + v)).toFixed(1)}" fill="${p.color}"><title>Episode ${r.n} - ${p.label}: ${v}</title></rect>`;
      acc += v;
    });
    if (i % 2 === 0 || i === rows.length - 1) svg += `<text x="${x(i)}" y="${H - 12}" text-anchor="middle" fill="rgba(255,255,255,.5)" font-size="11">${r.n}</text>`;
  });
  return svg + `</svg>`;
}

function anDailyChart(allDays) {
  if (!allDays.length) return "";
  const lastT = new Date(allDays[allDays.length - 1].date).getTime();
  const days = allDays.filter((x) => lastT - new Date(x.date).getTime() <= 60 * 864e5);           // the last 60 days: an old stray day must not stretch the axis
  const W = 900, H = 220, L = 46, R = 14, T = 12, B = 30;
  const t0 = new Date(days[0].date).getTime(), span = Math.max(1, (lastT - t0) / 864e5);
  const max = anNiceMax(Math.max(1, ...days.map((x) => x.views)));
  const x = (dt) => L + (((new Date(dt).getTime() - t0) / 864e5) * (W - L - R)) / span;
  const y = (v) => T + (H - T - B) * (1 - v / max);
  const bw = Math.max(4, ((W - L - R) / (span + 1)) * 0.7);
  let svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block" role="img" aria-label="TikTok views per day">`;
  for (let g = 0; g <= 4; g++) { const v = (max * g) / 4; svg += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="rgba(255,255,255,.08)"/><text x="${L - 8}" y="${y(v) + 4}" text-anchor="end" fill="rgba(255,255,255,.5)" font-size="11">${v}</text>`; }
  days.forEach((dd) => { svg += `<rect x="${(x(dd.date) - bw / 2).toFixed(1)}" y="${y(dd.views).toFixed(1)}" width="${bw.toFixed(1)}" height="${(y(0) - y(dd.views)).toFixed(1)}" fill="#2ee6d0"><title>${dd.date}: ${dd.views} views, ${dd.likes} likes</title></rect>`; });
  for (let k = 0; k <= span; k += 7) {                                                           // a date label every week
    const dt = new Date(t0 + k * 864e5).toISOString().slice(0, 10);
    svg += `<text x="${x(dt)}" y="${H - 8}" text-anchor="middle" fill="rgba(255,255,255,.5)" font-size="11">${dt.slice(5)}</text>`;
  }
  return svg + `</svg>`;
}

async function loadAnalytics(refresh = false) {
  const body = document.getElementById("an-body");
  const note = document.getElementById("an-note");
  const btn = document.getElementById("an-refresh");
  btn.disabled = true;
  note.textContent = refresh ? "Pulling the latest numbers from YouTube, Instagram and Facebook (about a minute)..." : "Loading...";
  try {
    const res = await fetch(`/api/analytics-data${refresh ? "?refresh=true" : ""}`);
    if (!res.ok) throw new Error("could not load the numbers");
    const d = await res.json();
    const rows = d.rows;
    const sums = {}, counts = {};
    AN_PLATFORMS.forEach((p) => {
      const vals = rows.map((r) => r.views[p.key]).filter((v) => v !== undefined);
      sums[p.key] = vals.reduce((a, b) => a + b, 0); counts[p.key] = vals.length;
    });
    const td = d.tiktok_daily;
    if (td) { sums.tiktok = Math.max(sums.tiktok, td.total_views); }
    const grand = Object.values(sums).reduce((a, b) => a + b, 0);
    const cards = AN_PLATFORMS.map((p) => `
      <div class="an-card" style="border-top:3px solid ${p.color}">
        <div class="an-card-label">${p.label}</div>
        <div class="an-card-num">${sums[p.key].toLocaleString()}</div>
        <div class="an-card-sub">${p.key === "tiktok" && td ? `whole account, ${td.from.slice(5)} to ${td.to.slice(5)} &middot; ${td.total_likes} likes` : counts[p.key] ? `${counts[p.key]} episodes &middot; avg ${Math.round(sums[p.key] / counts[p.key])}` : "no data yet"}</div>
      </div>`).join("");
    const legend = AN_PLATFORMS.map((p) => `<span class="an-legend"><i style="background:${p.color}"></i>${p.label}</span>`).join("");
    const tr = [...rows].reverse().map((r) => {
      const tot = AN_PLATFORMS.reduce((a, p) => a + (r.views[p.key] || 0), 0);
      const c = (k) => (r.views[k] === undefined ? `<td class="an-miss">-</td>` : `<td>${r.views[k]}</td>`);
      const tt = `<td><input class="an-tt" data-ep="${r.ep}" type="number" min="0" value="${r.views.tiktok ?? ""}" placeholder="type" title="TikTok views for episode ${r.n} - from TikTok Studio, Content tab"></td>`;
      return `<tr${r.style === "calm" ? ' class="an-calm"' : ""}><td>${r.n}</td><td>SCP-${escapeHtml(r.scp)}</td><td>${r.style === "calm" ? "calm" : "old"}</td>${c("youtube")}${c("instagram")}${c("facebook")}${tt}<td><b>${tot}</b></td></tr>`;
    }).join("");
    body.innerHTML = `
      <div class="an-cards">${cards}<div class="an-card"><div class="an-card-label">All platforms</div><div class="an-card-num">${grand.toLocaleString()}</div><div class="an-card-sub">${rows.length} episodes</div></div></div>
      <h3 class="an-h">Views per episode <span class="an-legends">${legend}</span></h3>
      <div class="field-hint">Episode number along the bottom. A lighter band marks the calm-style episodes. A gap in a line means no number for that episode.</div>
      ${anLineChart(rows)}
      <h3 class="an-h">All platforms together, per episode</h3>
      ${anStackChart(rows)}
      ${td ? `<h3 class="an-h">TikTok views per day <span class="an-legends">whole account, from TikTok Studio's overview export</span></h3>${anDailyChart(td.days)}` : ""}
      <h3 class="an-h">The numbers</h3>
      <div class="an-table-wrap"><table class="an-table"><thead><tr><th>#</th><th>SCP</th><th>style</th><th>YouTube</th><th>Instagram</th><th>Facebook</th><th>TikTok (type it)</th><th>total</th></tr></thead><tbody>${tr}</tbody></table></div>`;
    body.querySelectorAll(".an-tt").forEach((inp) => {
      inp.addEventListener("change", async () => {
        inp.style.opacity = ".5";
        try {
          const res = await fetch("/api/analytics-manual", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ep: inp.dataset.ep, platform: "tiktok", views: inp.value }) });
          if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || "not saved");
          loadAnalytics(false);
        } catch (e) { inp.style.opacity = "1"; inp.style.outline = "2px solid #ff5a5a"; note.textContent = `Could not save: ${e.message}`; }
      });
    });
    const when = new Date(d.at).toLocaleString();
    note.textContent = `Pulled ${when}. YouTube, Instagram and Facebook are read live; TikTok comes from the overview export you download from TikTok Studio (tiktok_import.py), so it is the whole account per day; the per-episode TikTok numbers are older hand-typed ones.`;
  } catch (e) {
    note.textContent = `Could not load the numbers: ${e.message}`;
  } finally {
    btn.disabled = false;
  }
}
document.getElementById("an-refresh").onclick = () => loadAnalytics(true);


// Uploads run one at a time (queued) so auto-upload doesn't fire off several
// large resumable uploads in parallel and starve each other's bandwidth.
function enqueueUpload(card, uploadBtn, privacySelect, clip) {
  if (uploadBtn.disabled) return;
  uploadBtn.disabled = true;
  uploadBtn.textContent = "Queued...";
  uploadQueue = uploadQueue.then(() => startUpload(card, uploadBtn, privacySelect, clip));
}

document.getElementById("upload-all-btn").addEventListener("click", () => {
  // Same halt-on-quota-limit behavior as auto-upload: if one hits YouTube's
  // daily cap mid-batch, stop queuing the rest instead of repeating the same
  // failure for every remaining clip.
  for (const { uploadBtn, privacySelect, clip, card } of allClipEntries) {
    if (autoUploadHalted) break;
    // Skip anything already queued/uploading (disabled) or already uploaded
    // successfully - that button goes back to enabled afterward (it becomes
    // a "view on YouTube" link), so disabled alone can't tell the two apart.
    // "Failed - retry" ones are NOT skipped, they get a fresh attempt.
    if (uploadBtn.disabled || uploadBtn.classList.contains("uploaded")) continue;
    enqueueUpload(card, uploadBtn, privacySelect, clip);
  }
});

document.getElementById("clear-uploaded-btn").addEventListener("click", () => {
  // Just a view cleanup, nothing to delete - the local file/meta are already
  // gone from disk (server deletes them right after a successful upload), so
  // this only removes cards that are already marked "Uploaded" on screen.
  const uploadedCards = [...clipsEl.querySelectorAll(".clip-card")].filter(
    (card) => card.querySelector(".upload-btn")?.classList.contains("uploaded")
  );
  uploadedCards.forEach((card) => card.remove());

  clipCount -= uploadedCards.length;
  clipCountEl.textContent = clipCount > 0 ? `(${clipCount})` : "";

  for (let i = allClipEntries.length - 1; i >= 0; i--) {
    if (uploadedCards.includes(allClipEntries[i].card)) allClipEntries.splice(i, 1);
  }
});

document.getElementById("clear-all-btn").addEventListener("click", async () => {
  // Unlike "Clear uploaded" (a view-only cleanup - those files are already
  // gone from disk), this one actually deletes the not-yet-uploaded clips
  // sitting in output/ - the source video and clip plan are untouched, so
  // they can still be re-cut later, but the cut .mp4 itself is gone for real.
  const pendingCount = allClipEntries.filter(
    (e) => !e.uploadBtn.disabled && !e.uploadBtn.classList.contains("uploaded")
  ).length;
  const uploadInFlight = allClipEntries.some(
    (e) => e.uploadBtn.textContent === "Uploading..." || e.uploadBtn.textContent === "Queued..."
  );
  if (uploadInFlight) {
    logLine("[web] An upload is in progress - wait for it to finish before deleting all clips.", "err");
    return;
  }
  if (!confirm(
    `Delete ${pendingCount} not-yet-uploaded clip(s) from disk? This can't be undone - `
    + `you'd need to re-cut them from the plan to get them back.`
  )) {
    return;
  }

  try {
    const res = await fetch("/api/clips", { method: "DELETE" });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      logLine(`[web] ${err.detail || "Could not delete clips."}`, "err");
      return;
    }
    const { deleted } = await res.json();
    clipsEl.innerHTML = "";
    clipCount = 0;
    clipCountEl.textContent = "";
    allClipEntries.length = 0;
    logLine(`[web] Deleted ${deleted} clip(s) from disk.`, "sys");
  } catch (e) {
    logLine("[web] Could not reach the server to delete clips.", "err");
  }
});

// --- Where to post: YouTube plus any connected platform. Choices are remembered
// in the browser; platforms with missing keys are shown greyed out with what's missing.
const postTargetsListEl = document.getElementById("post-targets-list");
const postTargetsNoteEl = document.getElementById("post-targets-note");
let socialPlatforms = [];

function selectedPlatforms() {
  const picked = [...postTargetsListEl.querySelectorAll("input:checked")].map((el) => el.value);
  return picked.length ? picked : ["youtube"];
}

let clipAcct = "";                         // the account the KadClipper template posts to ("" = the main account)
async function loadPostTargets() {
  try {
    const tpl = await (await fetch("/api/clip-template")).json();
    clipAcct = tpl.enabled && tpl.account && tpl.account !== "default" ? tpl.account : "";
  } catch (e) { clipAcct = ""; }
  try {
    const res = await fetch("/api/social/status" + (clipAcct ? `?account=${encodeURIComponent(clipAcct)}` : ""));
    if (!res.ok) return;
    socialPlatforms = (await res.json()).platforms;
  } catch (e) { return; }
  let saved = ["youtube"];
  try { saved = JSON.parse(localStorage.getItem("postTargets") || '["youtube"]'); } catch (e) {}
  postTargetsListEl.innerHTML = socialPlatforms.map((p) => `
    <label class="${p.configured ? "" : "unavailable"}" title="${p.configured ? "" : escapeHtml("Missing: " + p.missing.join(", "))}">
      <input type="checkbox" value="${p.name}" ${p.configured ? "" : "disabled"} ${p.configured && saved.includes(p.name) ? "checked" : ""}>
      ${escapeHtml(p.label)}
    </label>`).join("");
  postTargetsListEl.querySelectorAll("input").forEach((el) => el.addEventListener("change", () => {
    try { localStorage.setItem("postTargets", JSON.stringify(selectedPlatforms())); } catch (e) {}
  }));
  const off = socialPlatforms.filter((p) => !p.configured && p.name !== "youtube");
  const who = clipAcct ? `Posting as ${clipAcct} (KadClipper template). ` : "";
  postTargetsNoteEl.textContent = who + (off.length
    ? `Not connected: ${off.map((p) => p.label).join(", ")} - add their keys to .env (see .env.example), then reload. Hover a greyed name to see what's missing.`
    : "");
}

// --- Post dialog: used by Series episodes. Pick the platforms right where you post.
// NOTHING is ticked by default, the Post button stays off until you tick something, the captions are written for you
// (and editable) per platform, and a platform that already posted is locked so a retry can't double-post.
async function openPostDialog({ title, send, privacy = true, captionReq = null, cleanupLabel = "", exportUrl = "", account = "" }) {
  let platforms = [], acctLabel = "";
  try {
    const st = await (await fetch("/api/social/status" + (account && account !== "default" ? `?account=${encodeURIComponent(account)}` : ""))).json();
    platforms = st.platforms; acctLabel = account && account !== "default" ? st.account_label : "";          // the main account needs no label: nothing changes for it
  } catch (e) { alert("Could not reach the server."); return; }
  const root = document.createElement("div");
  root.className = "pd-bg";
  root.innerHTML = `<div class="pd" role="dialog" aria-label="Post">
    <button class="pd-x" aria-label="Close">✕</button>
    <h3>Post “${escapeHtml(title)}”</h3>
    ${acctLabel ? `<p class="pd-acct">Posting as <b>${escapeHtml(acctLabel)}</b> - its own YouTube, Facebook, Instagram and TikTok (Accounts tab).</p>` : ""}
    <p class="pd-note">Choose where it goes. Nothing is ticked for you - posting everywhere at once on a new account can trigger spam limits.</p>
    <div class="pd-list">${platforms.map((p) => `
      <label class="pd-row ${p.configured ? "" : "off"}" title="${p.configured ? "" : escapeHtml("Not connected - missing: " + p.missing.join(", "))}">
        <input type="checkbox" value="${p.name}" ${p.configured ? "" : "disabled"}>
        <span class="pd-name">${escapeHtml(p.label)}</span>
        <span class="pd-state" data-state="${p.name}">${p.configured ? "" : "not connected"}</span>
      </label>`).join("")}</div>
    <div class="pd-quick"><button type="button" data-q="all">All connected</button><button type="button" data-q="none">None</button></div>
    ${captionReq ? `<div class="pd-capshead"><b>Captions</b> <span class="pd-note pd-capstatus">writing…</span>
      <button type="button" class="pd-regen" hidden>↻ Rewrite</button></div><div class="pd-caps"></div>` : ""}
    ${privacy ? `<label class="pd-privacy">Visibility
      <select><option value="public">public</option><option value="unlisted">unlisted</option><option value="private">private</option></select></label>
    <p class="pd-note">Visibility is applied by YouTube. Facebook and Instagram post publicly. TikTok keeps posts private until TikTok approves the app.</p>` : ""}
    ${cleanupLabel ? `<label class="pd-clean"><input type="checkbox" class="pd-cleanup"> ${escapeHtml(cleanupLabel)}</label>` : ""}
    <div class="pd-result"></div>
    <div class="pd-actions">${exportUrl ? `<button type="button" class="pd-export" title="No accounts needed: saves the video and every caption in a folder, for posting by hand">Save for manual posting</button>` : ""}<button type="button" class="pd-cancel">Cancel</button><button type="button" class="pd-go" disabled>Post</button></div>
  </div>`;
  document.body.appendChild(root);
  const boxes = () => [...root.querySelectorAll(".pd-list input")];
  const go = root.querySelector(".pd-go"), result = root.querySelector(".pd-result");
  const capsEl = root.querySelector(".pd-caps"), capStatus = root.querySelector(".pd-capstatus"), regen = root.querySelector(".pd-regen");
  let caps = null;                                   // {instagram, facebook, tiktok, youtube_title, youtube}
  const close = () => root.remove();
  const label = (n) => (platforms.find((p) => p.name === n) || { label: n }).label;

  const renderCaps = () => {
    if (!capsEl) return;
    const picked = boxes().filter((b) => b.checked && !b.disabled).map((b) => b.value);
    if (!caps) { capsEl.innerHTML = ""; return; }
    capsEl.innerHTML = picked.map((n) => n === "youtube"
      ? `<div class="pd-cap"><div class="pd-capname">${label(n)} - title</div><input data-cap="youtube_title" maxlength="100" value="${escapeHtml(caps.youtube_title || "")}">
         <div class="pd-capname">description</div><textarea data-cap="youtube" rows="4">${escapeHtml(caps.youtube || "")}</textarea></div>`
      : `<div class="pd-cap"><div class="pd-capname">${label(n)} <span class="pd-count" data-count="${n}"></span></div>
         <textarea data-cap="${n}" rows="${n === "instagram" ? 7 : 5}">${escapeHtml(caps[n] || "")}</textarea></div>`).join("");
    capsEl.querySelectorAll("[data-count]").forEach((c) => {
      const ta = capsEl.querySelector(`[data-cap="${c.dataset.count}"]`);
      const upd = () => { const first = ta.value.split("\n")[0].length; c.textContent = `${ta.value.length} chars · first line ${first}${c.dataset.count === "instagram" && first > 125 ? " (cut off after 125)" : ""}`; };
      ta.addEventListener("input", upd); upd();
    });
  };
  capsEl && capsEl.addEventListener("input", (e) => { const k = e.target.dataset.cap; if (k && caps) caps[k] = e.target.value; });
  const loadCaps = async () => {
    if (!captionReq) return;
    capStatus.textContent = "writing…"; regen.hidden = true; caps = null; renderCaps();
    try {
      const res = await fetch("/api/caption", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(captionReq) });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || "failed");
      caps = data.captions; capStatus.textContent = "edit freely - these are exactly what gets posted";
    } catch (err) { capStatus.textContent = "couldn't write captions (" + err.message + ") - a plain caption will be used"; }
    regen.hidden = false; renderCaps();
  };
  const refresh = () => {
    const picked = boxes().filter((b) => b.checked && !b.disabled);
    go.disabled = !picked.length;
    go.textContent = picked.length ? `Post to ${picked.map((b) => label(b.value)).join(", ")}` : "Tick a platform to post";
    renderCaps();
  };
  root.addEventListener("change", (e) => { if (e.target.closest(".pd-list")) refresh(); });
  root.querySelector(".pd-x").onclick = root.querySelector(".pd-cancel").onclick = close;
  const exportBtn = root.querySelector(".pd-export");
  if (exportBtn) exportBtn.onclick = async () => {                                  // MANUAL MODE: nothing is posted; the video + captions are saved for you
    exportBtn.disabled = true; exportBtn.textContent = "Saving…"; result.textContent = "";
    try {
      const res = await fetch(exportUrl, { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || "failed");
      result.innerHTML = `<div class="pd-note">Saved to <b>${escapeHtml(data.folder)}</b> (video + one text file per platform). Upload the video in each app and paste the caption:</div>
        <div class="pd-copyrow">${Object.keys(data.captions).map((k) => `<button type="button" class="pd-copy" data-k="${k}">Copy ${escapeHtml(k)} caption</button>`).join("")}</div>`;
      result.querySelectorAll(".pd-copy").forEach((b) => b.onclick = async () => {
        try { await navigator.clipboard.writeText(data.captions[b.dataset.k]); b.textContent = "Copied ✓"; } catch (e) { b.textContent = "Copy failed - open the text file"; }
      });
    } catch (err) { result.textContent = "Could not save: " + err.message; }
    exportBtn.disabled = false; exportBtn.textContent = "Save for manual posting";
  };
  root.addEventListener("mousedown", (e) => { if (e.target === root) close(); });
  if (regen) regen.onclick = loadCaps;
  root.querySelectorAll("[data-q]").forEach((b) => b.onclick = () => {
    boxes().forEach((x) => { if (!x.disabled) x.checked = b.dataset.q === "all"; });
    refresh();
  });
  go.onclick = async () => {
    const picked = boxes().filter((b) => b.checked && !b.disabled).map((b) => b.value);
    go.disabled = true; go.textContent = "Posting…"; result.textContent = "";
    let data;
    try { data = await send(picked, root.querySelector(".pd-privacy select")?.value || "public", caps, !!root.querySelector(".pd-cleanup")?.checked); }
    catch (err) { result.textContent = err.message || "Could not post."; refresh(); return; }
    let failed = 0;
    for (const [name, r] of Object.entries(data.results || {})) {
      const state = root.querySelector(`[data-state="${name}"]`), box = root.querySelector(`.pd-list input[value="${name}"]`);
      if (r.ok) { state.innerHTML = r.url ? `<a href="${r.url}" target="_blank" rel="noopener">posted ✓</a>` : "posted ✓"; box.checked = false; box.disabled = true; }
      else { failed++; state.textContent = "failed"; state.title = r.error || ""; result.textContent += `${name}: ${r.error}\n`; }
    }
    refresh();
    if (!failed) {
      result.style.color = "#9be26b";
      result.textContent = (data.cleaned && data.cleaned.length) ? "Posted. Its files were deleted to save space (the script is kept)." : "Posted.";
      go.disabled = false; go.textContent = "Done"; go.onclick = () => { close(); if (typeof loadSeries === "function") loadSeries(); };
    }
  };
  refresh();
  loadCaps();
}

document.getElementById("post-targets-test").addEventListener("click", async (e) => {
  e.currentTarget.disabled = true;
  const lines = [];
  for (const p of socialPlatforms.filter((p) => p.configured && p.name !== "youtube")) {
    try {
      const r = await (await fetch(`/api/social/test/${p.name}` + (clipAcct ? `?account=${encodeURIComponent(clipAcct)}` : ""), { method: "POST" })).json();
      lines.push(`${p.label}: ${r.ok ? r.message : "FAILED - " + r.error}`);
    } catch (err) { lines.push(`${p.label}: could not reach the server`); }
  }
  postTargetsNoteEl.textContent = lines.length ? lines.join("  |  ") : "No other platform is connected yet.";
  e.currentTarget.disabled = false;
});
loadPostTargets();

async function startUpload(card, uploadBtn, privacySelect, clip) {
  uploadBtn.textContent = "Uploading...";
  const platforms = selectedPlatforms();
  try {
    const res = await fetch("/api/upload-clip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ meta_path: clip.meta_path, privacy: privacySelect.value, platforms }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      if (res.status === 429) {
        autoUploadHalted = true;
        logLine(`[web] YouTube's daily upload limit was hit - skipping auto-upload for `
          + `any remaining clips in this run (you can still upload manually once it resets).`, "err");
      }
      throw new Error(err.detail || res.statusText);
    }
    let result = await res.json();
    if (result.results) {
      // Several platforms: report each one. If any failed, keep the clip so a
      // retry redoes only the failures (the ones that worked are remembered).
      const entries = Object.entries(result.results);
      entries.forEach(([name, r]) => logLine(
        r.ok ? `[upload] ${clip.title}: ${name} OK ${r.url || r.id || ""} ${r.note || ""}` : `[upload] ${clip.title}: ${name} FAILED - ${r.error}`,
        r.ok ? "sys" : "err"));
      entries.filter(([, r]) => r.ok && r.caption).forEach(([name, r]) => showCaptionPopup(`${clip.title} - ${name} draft`, r.caption));
      const failed = entries.filter(([, r]) => !r.ok);
      if (failed.length) {
        uploadBtn.textContent = `Retry (${failed.map(([n]) => n).join(", ")} failed)`;
        uploadBtn.classList.add("failed");
        uploadBtn.disabled = false;
        return;
      }
      const first = entries.map(([, r]) => r).find((r) => r.url);
      result = { url: first ? first.url : "https://studio.youtube.com" };
    }
    uploadBtn.textContent = "Uploaded";
    uploadBtn.classList.add("uploaded");
    uploadBtn.onclick = () => window.open(result.url, "_blank");
    uploadBtn.disabled = false;
    privacySelect.disabled = true;
    // Server deletes the local file once it's live on YouTube.
    const video = card.querySelector("video");
    video.removeAttribute("src");
    video.load();
    const notice = document.createElement("div");
    notice.className = "clip-meta";
    notice.textContent = "Local file deleted (uploaded to YouTube)";
    card.querySelector(".clip-body").insertBefore(notice, card.querySelector(".clip-actions"));
    loadAnalytics();
  } catch (e) {
    uploadBtn.textContent = "Failed - retry";
    uploadBtn.classList.add("failed");
    uploadBtn.disabled = false;
    logLine(`[upload] ${clip.title}: ${e.message}`, "err");
  }
}

function escapeHtml(s) {
  const div = document.createElement("div");
  div.textContent = s;
  return div.innerHTML;
}

async function uploadSourceFile(file) {
  logLine(`[web] Uploading ${file.name}...`, "sys");
  const form = new FormData();
  form.append("file", file);
  const res = await fetch("/api/upload-video", { method: "POST", body: form });
  if (!res.ok) throw new Error("File upload failed");
  const data = await res.json();
  logLine(`[web] Upload complete -> ${data.path}`, "sys");
  return data.path;
}

// Shared by both a freshly-started run and a "watch" reconnect that's
// replaying/following an already-active one, so the two paths can't drift.
function handleRunMessage(msg) {
  if (msg.type === "log") {
    logLine(msg.line);
  } else if (msg.type === "clip") {
    addClipCard(msg.clip);
  } else if (msg.type === "download_progress") {
    if (activeDownloadTarget === "filler" && fillerProgressWrap.style.display !== "none") {
      fillerProgressFill.style.width = `${msg.percent != null ? msg.percent : 0}%`;
      fillerProgressStatus.textContent = msg.percent != null ? `Downloading... ${msg.percent}%` : "Downloading...";
    } else if (activeDownloadTarget === "input" && inputProgressWrap.style.display !== "none") {
      inputProgressFill.style.width = `${msg.percent != null ? msg.percent : 0}%`;
      inputProgressStatus.textContent = msg.percent != null ? `Downloading... ${msg.percent}%` : "Downloading...";
    }
  } else if (msg.type === "done") {
    if (msg.video_path) {
      logLine(`[web] Downloaded -> ${msg.video_path}`, "sys");
    } else {
      logLine(`[web] Done. ${msg.count} clip(s) produced.`, "sys");
    }
    setStatus("done", "done");
    setRunningUI(false);
    Activity.finish(false);
    // A Series job (write/pictures/render) finished: go back to the Series tab to see the result.
    if (window.seriesReturnPending) {
      window.seriesReturnPending = false;
      location.hash = "#series";
    }
    refreshTokenBudget();
    loadAnalytics();
    // A transcribe/cut_plan action (or a full run) can change a file's
    // transcript/plan status - refresh the Input tab's cards so reopening
    // "Manage" on that file doesn't show stale has_transcript/plan info.
    if (inputLoadedOnce) loadInputFiles();
    if (fillerLoadedOnce && activeDownloadTarget === "filler" && fillerProgressWrap.style.display !== "none") {
      fillerProgressStatus.textContent = "Done.";
      fillerProgressWrap.style.display = "none";
      loadFillerFiles();
    }
    if (activeDownloadTarget === "input" && inputProgressWrap.style.display !== "none") {
      inputProgressStatus.textContent = "Done.";
      inputProgressWrap.style.display = "none";
      loadInputFiles();
    }
    activeDownloadTarget = null;
  } else if (msg.type === "stopped") {
    logLine("[web] Run stopped.", "sys");
    Activity.finish(true);
    setStatus("stopped", "idle");
    setRunningUI(false);
    refreshTokenBudget();
    loadAnalytics();
    if (inputLoadedOnce) loadInputFiles();
    fillerProgressWrap.style.display = "none";
    inputProgressWrap.style.display = "none";
    activeDownloadTarget = null;
  } else if (msg.type === "error") {
    logLine(`[web] Error: ${msg.message}`, "err");
    Activity.finish(true);
    setStatus("error", "error");
    setRunningUI(false);
    refreshTokenBudget();
    loadAnalytics();
    fillerProgressWrap.style.display = "none";
    inputProgressWrap.style.display = "none";
    activeDownloadTarget = null;
  }
}

function openRunSocket(config, watch) {
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${window.location.host}/ws/run`);

  ws.addEventListener("open", () => ws.send(JSON.stringify(watch ? { watch: true } : config)));
  ws.addEventListener("message", (event) => {
    const msg = JSON.parse(event.data);
    if (msg.type === "idle") return; // watched, but nothing turned out to be running
    handleRunMessage(msg);
  });
  ws.addEventListener("close", () => {
    if (statusEl.classList.contains("running")) { setStatus("idle", "idle"); Activity.finish(true); }
    setRunningUI(false);
  });
  ws.addEventListener("error", () => {
    logLine("[web] WebSocket connection error.", "err");
  });
}

runBtn.addEventListener("click", async () => {
  let videoPath;
  if (source === "url") {
    videoPath = urlInput.value.trim();
    if (!videoPath) {
      logLine("[web] Enter a YouTube URL first.", "err");
      return;
    }
  } else if (selectedInputPath) {
    // Already on the server (picked via the Input tab) - use it directly,
    // no browser upload needed.
    videoPath = selectedInputPath;
  } else {
    const file = fileInput.files[0];
    if (!file) {
      logLine("[web] Choose a file first.", "err");
      return;
    }
    setRunningUI(true);
    try {
      videoPath = await uploadSourceFile(file);
    } catch (e) {
      logLine(`[web] ${e.message}`, "err");
      setRunningUI(false);
      return;
    }
  }

  const config = {
    ...streamSettings(),
    video_path: videoPath,
    max_clips: parseInt(document.getElementById("max-clips").value, 10),
    whisper_model: document.getElementById("whisper-model").value,
    min_duration: parseFloat(document.getElementById("min-duration").value),
    max_duration: parseFloat(document.getElementById("max-duration").value),
    burn_captions: document.getElementById("burn-captions").checked,
    add_voiceover: document.getElementById("add-voiceover").checked,
  };

  resetOutput();
  clipsEl.innerHTML = "";
  clipCount = 0;
  clipCountEl.textContent = "";
  autoUploadHalted = false;
  setRunningUI(true);
  setStatus("running", "running");

  openRunSocket(config, false);
});

// A run started before this page loaded (an earlier reload, or another tab)
// has no way to tell a brand-new page load about itself unless something
// asks - so ask: replay whatever it's logged so far, then keep watching it
// live, instead of just showing idle while the terminal quietly disagrees.
async function resumeActiveRunIfAny() {
  try {
    const res = await fetch("/api/run-status");
    if (!res.ok) return;
    const { active, log } = await res.json();
    if (!active) return;

    resetOutput();
    clipsEl.innerHTML = "";
    clipCount = 0;
    clipCountEl.textContent = "";
    autoUploadHalted = false;
    setRunningUI(true);
    setStatus("running", "running");

    log.forEach(handleRunMessage);
    openRunSocket(null, true);
  } catch (e) {
    // Non-critical - worst case this page just shows idle until the next run.
  }
}
resumeActiveRunIfAny();

// Now that every element reference and loader function above is initialized,
// it's safe to show whichever page the URL hash points to (or "run" if none).
showPage(location.hash.slice(1) || "run");


// --- KadClipper clip template switch (data/clip_template.json) ---
(async function initClipTemplate() {
  const on = document.getElementById("clip-template-on"), handle = document.getElementById("clip-template-handle"), gta = document.getElementById("clip-template-gta"), layout = document.getElementById("clip-template-layout");
  if (!on || !handle) return;
  try {
    const t = await (await fetch("/api/clip-template")).json(); on.checked = !!t.enabled; handle.value = t.handle || "kadclipper";
    gta.checked = t.gta_tag !== false; if (layout) layout.value = t.layout || "normal"; const sg = document.getElementById("short-gta"); if (sg) sg.checked = gta.checked; const ss = document.getElementById("short-split"); if (ss) ss.checked = layout && layout.value === "split";
  } catch (e) {}
  const save = async () => {
    try {
      await fetch("/api/clip-template", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled: on.checked, handle: handle.value.trim() || "kadclipper", gta_tag: gta.checked, layout: layout ? layout.value : undefined }) });
      if (typeof loadPostTargets === "function") loadPostTargets();
    } catch (e) {}
  };
  if (layout) layout.addEventListener("change", save);
  on.addEventListener("change", save);
  handle.addEventListener("change", save);
  gta.addEventListener("change", () => { const sg = document.getElementById("short-gta"); if (sg) sg.checked = gta.checked; save(); });
})();
