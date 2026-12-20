const $ = (id) => document.getElementById(id);

const state = {
  voices: { kokoro: [], edge: [], qwen3: [] },
  currentPath: "",
  parsed: null,
  activeJobId: null,
  eventSource: null,
  captionStyle: "karaoke",
};

function updateUrlParams(updates) {
  const url = new URL(window.location.href);
  for (const [k, v] of Object.entries(updates)) {
    if (v === null || v === undefined || v === "") url.searchParams.delete(k);
    else url.searchParams.set(k, String(v));
  }
  window.history.replaceState({}, "", url.toString());
}

function setStatus(status, label) {
  const el = $("jobStatus");
  el.className = `status-pill status-${status}`;
  el.textContent = label;
}

function appendLog(line) {
  const logEl = $("consoleLog");
  logEl.textContent += (logEl.textContent ? "\n" : "") + line;
  logEl.scrollTop = logEl.scrollHeight;
}

function syncCaptionStyleUI() {
  const enabled = $("cfgBurnCaptions").checked;
  $("captionStyleWrap").classList.toggle("hidden", !enabled);
  document.querySelectorAll("#captionStyleWrap .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.style === state.captionStyle);
  });
}

function setEditorTab(tab) {
  const isYaml = tab === "yaml";
  $("tabVisual").classList.toggle("active", !isYaml);
  $("tabYaml").classList.toggle("active", isYaml);
  $("visualView").classList.toggle("hidden", isYaml);
  $("yamlEditor").classList.toggle("hidden", !isYaml);
  updateUrlParams({ tab: isYaml ? "yaml" : "visual" });
}

function populateVoices() {
  const provider = $("cfgProvider").value;
  const list = state.voices[provider] || [];
  const sel = $("cfgVoice");
  sel.innerHTML = "";
  for (const v of list) {
    const opt = document.createElement("option");
    opt.value = v.id;
    opt.textContent = `${v.id} — ${v.label}`;
    sel.appendChild(opt);
  }
}

function renderVisualScenes(parsed) {
  const container = $("visualView");
  container.innerHTML = "";
  if (!parsed || typeof parsed !== "object") {
    const empty = document.createElement("div");
    empty.className = "player-empty";
    empty.innerHTML = '<div class="empty-title">No storyboard loaded</div><div class="empty-sub">Choose a storyboard above or paste a URL to auto-draft one.</div>';
    container.appendChild(empty);
    return;
  }

  const brand = parsed.brand || {};
  const header = document.createElement("div");
  header.className = "brand-card";

  const left = document.createElement("div");
  left.className = "brand-card-left";

  const badge = document.createElement("div");
  badge.className = "brand-badge";
  badge.style.background = brand.accent_color || "#2563eb";
  badge.textContent = brand.logo_letter || (brand.name ? brand.name[0].toUpperCase() : "T");

  const meta = document.createElement("div");
  const title = document.createElement("div");
  title.className = "brand-card-title";
  title.textContent = brand.name || "Untitled Brand";
  const sub = document.createElement("div");
  sub.className = "brand-card-sub";
  sub.textContent = brand.tagline || parsed.base_url || "Local tutorial storyboard";
  meta.append(title, sub);
  left.append(badge, meta);

  const chip = document.createElement("span");
  chip.className = "mode-chip";
  chip.textContent = parsed.renderer === "hyperframes" ? "HyperFrames" : "Playwright";
  header.append(left, chip);
  container.appendChild(header);

  const cards = [];
  if (parsed.intro) {
    cards.push({ chapter_num: "IN", title: parsed.intro.title || "Intro", narration: parsed.intro.narration || "", steps: [], visual: parsed.intro.visual });
  }
  for (const sc of parsed.scenes || []) {
    cards.push(sc);
  }
  if (parsed.outro) {
    cards.push({ chapter_num: "OUT", title: parsed.outro.title || "Outro", narration: parsed.outro.narration || "", steps: [], visual: parsed.outro.visual });
  }

  for (const sc of cards) {
    const card = document.createElement("div");
    card.className = "scene-card";

    const top = document.createElement("div");
    top.className = "scene-top";

    const sBadge = document.createElement("div");
    sBadge.className = "scene-badge";

    const num = document.createElement("span");
    num.className = "scene-num";
    num.textContent = sc.chapter_num || "01";

    const sTitle = document.createElement("span");
    sTitle.textContent = sc.title || "Scene";
    sBadge.append(num, sTitle);

    const speakBtn = document.createElement("button");
    speakBtn.type = "button";
    speakBtn.className = "btn btn-outline btn-xs";
    speakBtn.textContent = "Speak";
    speakBtn.addEventListener("click", () => previewSpeech(sc.narration || ""));
    top.append(sBadge, speakBtn);

    const narr = document.createElement("p");
    narr.className = "scene-narration";
    narr.textContent = sc.narration || "";

    const metaRow = document.createElement("div");
    metaRow.className = "scene-meta-row";
    const stepCount = Array.isArray(sc.steps) ? sc.steps.length : 0;
    const modeLabel = sc.composition
      ? "Custom HTML"
      : sc.visual
        ? `Motion: ${sc.visual.type || "card"}`
        : stepCount > 0
          ? `${stepCount} browser step${stepCount === 1 ? "" : "s"}`
          : "Title Card";
    const modeChip = document.createElement("span");
    modeChip.className = "mode-chip";
    modeChip.textContent = modeLabel;
    metaRow.appendChild(modeChip);

    card.append(top, narr, metaRow);
    container.appendChild(card);
  }
}

async function previewSpeech(text) {
  if (!text.trim()) return;
  const btn = $("previewVoiceBtn");
  btn.disabled = true;
  try {
    const res = await fetch("/api/tts/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text,
        provider: $("cfgProvider").value,
        voice: $("cfgVoice").value,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "TTS preview failed");
    const audio = $("voiceAudio");
    audio.src = data.audio_url;
    audio.classList.remove("hidden");
    await audio.play().catch(() => {});
  } catch (err) {
    appendLog(`⚠️ TTS Preview: ${err.message}`);
  } finally {
    btn.disabled = false;
  }
}

function playVideoUrl(url) {
  const player = $("videoPlayer");
  $("playerEmpty").classList.add("hidden");
  player.classList.remove("hidden");
  player.src = url;
  player.load();
}

function renderArtifacts(artifacts) {
  const wrap = $("artifactLinks");
  wrap.innerHTML = "";
  let firstVideo = null;
  for (const art of artifacts || []) {
    const isVideo = art.kind.startsWith("video_");
    if (isVideo && !firstVideo) firstVideo = art.url;
    const chip = document.createElement(isVideo ? "button" : "a");
    chip.className = "artifact-chip";
    chip.textContent = isVideo ? `▶ ${art.name}` : `↓ ${art.name}`;
    if (isVideo) {
      chip.type = "button";
      chip.addEventListener("click", () => playVideoUrl(art.url));
    } else {
      chip.href = art.url;
      chip.download = art.name;
    }
    wrap.appendChild(chip);
  }
  if (firstVideo) playVideoUrl(firstVideo);
}

async function loadLibrary() {
  const res = await fetch("/api/storyboards");
  const data = await res.json();
  const sel = $("storyboardSelect");
  sel.innerHTML = '<option value="">Storyboards…</option>';
  for (const sb of data.storyboards || []) {
    const opt = document.createElement("option");
    opt.value = sb.path;
    opt.textContent = sb.name;
    sel.appendChild(opt);
  }

  const list = $("recentRenders");
  list.innerHTML = "";
  for (const r of data.renders || []) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "render-item";
    const nameSpan = document.createElement("span");
    nameSpan.className = "name";
    nameSpan.textContent = r.name;
    const metaSpan = document.createElement("span");
    metaSpan.className = "meta";
    metaSpan.textContent = `${r.size_mb} MB`;
    btn.append(nameSpan, metaSpan);
    btn.addEventListener("click", () => playVideoUrl(r.url));
    list.appendChild(btn);
  }
}

async function loadStoryboard(path) {
  const res = await fetch(`/api/storyboard?path=${encodeURIComponent(path)}`);
  const data = await res.json();
  if (!res.ok) {
    appendLog(`❌ ${data.error}`);
    return;
  }
  state.currentPath = data.path;
  state.parsed = data.parsed;
  $("yamlEditor").value = data.raw_yaml;
  $("currentPath").textContent = data.path.split("/").slice(-2).join("/");
  updateUrlParams({ sb: data.path });
  if (data.parsed?.renderer) $("cfgRenderer").value = data.parsed.renderer;
  if (data.parsed?.orientation) $("cfgOrientation").value = data.parsed.orientation;
  if (data.parsed?.audio?.provider) {
    $("cfgProvider").value = data.parsed.audio.provider;
    populateVoices();
  }
  if (data.parsed?.audio?.voice) {
    const voiceId = String(data.parsed.audio.voice);
    const sel = $("cfgVoice");
    if (!Array.from(sel.options).some((o) => o.value === voiceId)) {
      const opt = document.createElement("option");
      opt.value = voiceId;
      opt.textContent = `${voiceId} — Custom`;
      sel.appendChild(opt);
    }
    sel.value = voiceId;
  }
  if (data.parsed?.caption_style === "pill" || data.parsed?.caption_style === "karaoke") {
    state.captionStyle = data.parsed.caption_style;
    syncCaptionStyleUI();
  }
  renderVisualScenes(data.parsed);
}

$("draftForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = $("draftUrl").value.trim();
  if (!url) return;
  $("draftBtn").disabled = true;
  $("consoleLog").textContent = `🔎 Inspecting ${url}…`;
  try {
    const res = await fetch("/api/draft", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url,
        renderer: $("cfgRenderer").value,
        orientation: $("cfgOrientation").value,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Draft failed");
    state.currentPath = "";
    state.parsed = data.parsed;
    $("yamlEditor").value = data.raw_yaml;
    $("currentPath").textContent = `Draft (${data.parsed.slug}.yaml)`;
    renderVisualScenes(data.parsed);
    appendLog(`✅ Drafted ${data.parsed.scenes.length} scenes.`);
  } catch (err) {
    appendLog(`❌ ${err.message}`);
  } finally {
    $("draftBtn").disabled = false;
  }
});

$("saveBtn").addEventListener("click", async () => {
  const rawYaml = $("yamlEditor").value;
  if (!rawYaml.trim()) return;
  const slug = state.parsed?.slug || "custom_demo";
  const target = state.currentPath || `${slug}.yaml`;
  const res = await fetch("/api/storyboard/save", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path: target, raw_yaml: rawYaml }),
  });
  const data = await res.json();
  if (!res.ok) {
    appendLog(`❌ Save failed: ${data.error}`);
    return;
  }
  state.currentPath = data.path;
  state.parsed = data.parsed;
  $("currentPath").textContent = data.path.split("/").slice(-2).join("/");
  updateUrlParams({ sb: data.path });
  renderVisualScenes(data.parsed);
  appendLog(`💾 Saved ${data.path}`);
  loadLibrary();
});

$("renderBtn").addEventListener("click", async () => {
  const rawYaml = $("yamlEditor").value.trim();
  if (!rawYaml) return;
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  $("consoleLog").textContent = "";
  $("artifactLinks").innerHTML = "";
  $("renderBtn").disabled = true;
  $("cancelBtn").classList.remove("hidden");
  setStatus("running", "Rendering");

  try {
    const res = await fetch("/api/render", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        raw_yaml: rawYaml,
        renderer: $("cfgRenderer").value,
        orientation: $("cfgOrientation").value,
        provider: $("cfgProvider").value,
        voice: $("cfgVoice").value,
        burn_captions: $("cfgBurnCaptions").checked,
        caption_style: state.captionStyle,
        skip_qa: !$("cfgQaCheck").checked,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Render failed to start");

    state.activeJobId = data.job_id;
    const es = new EventSource(`/api/jobs/${data.job_id}/events`);
    state.eventSource = es;
    es.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "log") {
        appendLog(msg.line);
      } else if (msg.type === "status") {
        es.close();
        state.eventSource = null;
        $("renderBtn").disabled = false;
        $("cancelBtn").classList.add("hidden");
        const label = msg.status.charAt(0).toUpperCase() + msg.status.slice(1);
        setStatus(msg.status, label);
        renderArtifacts(msg.artifacts);
        loadLibrary();
      }
    };
  } catch (err) {
    $("renderBtn").disabled = false;
    $("cancelBtn").classList.add("hidden");
    setStatus("failed", "Failed");
    appendLog(`❌ ${err.message}`);
  }
});

$("cancelBtn").addEventListener("click", async () => {
  if (!state.activeJobId) return;
  await fetch(`/api/jobs/${state.activeJobId}/cancel`, { method: "POST" });
});

$("cfgProvider").addEventListener("change", populateVoices);
$("cfgBurnCaptions").addEventListener("change", syncCaptionStyleUI);
document.querySelectorAll("#captionStyleWrap .seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.captionStyle = btn.dataset.style;
    syncCaptionStyleUI();
  });
});

$("previewVoiceBtn").addEventListener("click", () => {
  const sample = state.parsed?.intro?.narration || state.parsed?.scenes?.[0]?.narration || "Welcome to Tutorial Studio.";
  previewSpeech(sample);
});
$("storyboardSelect").addEventListener("change", (e) => {
  if (e.target.value) loadStoryboard(e.target.value);
});
$("refreshLibraryBtn").addEventListener("click", loadLibrary);
$("tabVisual").addEventListener("click", () => setEditorTab("visual"));
$("tabYaml").addEventListener("click", () => setEditorTab("yaml"));

(async function init() {
  syncCaptionStyleUI();
  const params = new URLSearchParams(window.location.search);
  const initialTab = params.get("tab") === "yaml" ? "yaml" : "visual";
  setEditorTab(initialTab);

  const vRes = await fetch("/api/voices");
  state.voices = await vRes.json();
  populateVoices();
  await loadLibrary();

  const requestedSb = params.get("sb");
  const select = $("storyboardSelect");
  const hasRequested = requestedSb && Array.from(select.options).some((o) => o.value === requestedSb);
  const preferred = hasRequested ? requestedSb : (select.options[1]?.value || "");
  if (preferred) {
    select.value = preferred;
    await loadStoryboard(preferred);
  }
})();
