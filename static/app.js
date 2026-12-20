/* B站字幕提取与 AI 总结保存助手 — 前端交互逻辑 */

const state = {
  config: null,
  biliLogin: { is_login: false, uname: "" },
  video: null,
  tracks: [],
  selectedTrack: null,
  segments: [],
  source: "",
  subtitleView: "timed", // timed | plain
  summaryMarkdown: "",
  summaryModel: "",
  summaryView: "preview", // preview | edit
  isSummarizing: false,
  transcribeTaskId: null,
  transcribePollTimer: null,
  qrPollTimer: null,
  savedNotes: [],
  currentModalNoteContent: "",
  // UP 主批量模式状态
  activeView: "single", // single | upBatch
  upCandidates: [],
  selectedUp: null,
  upVideos: [],
  selectedBvids: new Set(),
  upFetchTaskId: null,
  upFetchTimer: null,
  batchJobId: null,
  batchTimer: null,
  batchStatusMap: {}, // bvid -> item status object
};

const $ = (id) => document.getElementById(id);

function showToast(msg, duration = 2600) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), duration);
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatTs(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return h > 0 ? `${h}小时${String(m).padStart(2, "0")}分${String(s).padStart(2, "0")}秒` : `${m}分${String(s).padStart(2, "0")}秒`;
}

function renderMarkdown(md) {
  if (!md || !md.trim()) return "";
  // 去掉可选 YAML frontmatter（预览保存记录时更美观）
  let text = md.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/, "");
  const codeBlocks = [];
  text = text.replace(/```([\w-]*)\r?\n([\s\S]*?)```/g, (_, _lang, code) => {
    const idx = codeBlocks.length;
    codeBlocks.push(`<pre><code>${escapeHtml(code.trimEnd())}</code></pre>`);
    return `@@CODEBLOCK_${idx}@@`;
  });

  const inlineFormat = (s) => {
    let out = escapeHtml(s);
    out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
    out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    out = out.replace(/\[(\d{1,2}:\d{2}(?::\d{2})?(?:\s*-\s*\d{1,2}:\d{2}(?::\d{2})?)?)\]/g, '<span class="ts-chip">$1</span>');
    return out;
  };

  const lines = text.split(/\r?\n/);
  const html = [];
  let listType = null;

  const closeList = () => {
    if (listType) {
      html.push(listType === "ul" ? "</ul>" : "</ol>");
      listType = null;
    }
  };

  for (const rawLine of lines) {
    const line = rawLine.trimEnd();
    if (/^@@CODEBLOCK_(\d+)@@$/.test(line.trim())) {
      closeList();
      const idx = Number(line.trim().match(/^@@CODEBLOCK_(\d+)@@$/)[1]);
      html.push(codeBlocks[idx]);
      continue;
    }
    if (!line.trim()) {
      closeList();
      continue;
    }
    if (/^---+$/.test(line.trim())) {
      closeList();
      html.push("<hr />");
      continue;
    }
    const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      closeList();
      const level = hMatch[1].length;
      html.push(`<h${level}>${inlineFormat(hMatch[2])}</h${level}>`);
      continue;
    }
    const bqMatch = line.match(/^>\s?(.*)$/);
    if (bqMatch) {
      closeList();
      html.push(`<blockquote>${inlineFormat(bqMatch[1])}</blockquote>`);
      continue;
    }
    const ulMatch = line.match(/^[-*+]\s+(.+)$/);
    if (ulMatch) {
      if (listType !== "ul") {
        closeList();
        html.push("<ul>");
        listType = "ul";
      }
      html.push(`<li>${inlineFormat(ulMatch[1])}</li>`);
      continue;
    }
    const olMatch = line.match(/^\d+\.\s+(.+)$/);
    if (olMatch) {
      if (listType !== "ol") {
        closeList();
        html.push("<ol>");
        listType = "ol";
      }
      html.push(`<li>${inlineFormat(olMatch[1])}</li>`);
      continue;
    }
    closeList();
    html.push(`<p>${inlineFormat(line)}</p>`);
  }
  closeList();
  return html.join("\n");
}

async function apiJson(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || `请求失败 (${resp.status})`);
  }
  return data;
}

/* ==================== 初始化 ==================== */

async function loadInitialState() {
  try {
    const [{ config }, bili, saved] = await Promise.all([
      apiJson("/api/config"),
      apiJson("/api/bili/status"),
      apiJson("/api/saved"),
    ]);
    state.config = config;
    state.biliLogin = bili;
    state.savedNotes = saved.notes || [];

    applyConfigToUi();
    updateTopBadges();
    renderHistoryList();
  } catch (err) {
    showToast(`初始化失败：${err.message}`, 4000);
  }
}

function applyConfigToUi() {
  const cfg = state.config;
  if (!cfg) return;
  $("templateSelect").value = cfg.summary_template || "detailed";
  $("customPromptInput").value = cfg.custom_prompt || "";
  $("customPromptWrap").classList.toggle("hidden", $("templateSelect").value !== "custom");
  $("chkIncludeTranscript").checked = cfg.include_transcript_in_md !== false;
  $("drawerSaveDir").textContent = cfg.save_dir || "";
}

function updateTopBadges() {
  const biliDot = $("biliDot");
  const biliText = $("biliStatusText");
  if (state.biliLogin && state.biliLogin.is_login) {
    biliDot.className = "dot ok";
    biliText.textContent = `B站已登录：${state.biliLogin.uname}`;
  } else {
    biliDot.className = "dot warn";
    biliText.textContent = "B站未登录（点此扫码）";
  }

  const cfg = state.config || {};
  const llmDot = $("llmDot");
  const llmText = $("llmStatusText");
  const isOllama = cfg.llm_provider === "ollama" || (cfg.llm_base_url || "").includes("localhost");
  if ((cfg.has_llm_api_key || isOllama) && cfg.llm_model) {
    llmDot.className = "dot ok";
    llmText.textContent = `模型：${cfg.llm_model}`;
  } else {
    llmDot.className = "dot warn";
    llmText.textContent = "AI 模型未配置";
  }

  $("savedCount").textContent = String(state.savedNotes.length);
}

/* ==================== 提示条与视频卡片 ==================== */

function showNotice(type, title, text, actions = []) {
  const banner = $("noticeBanner");
  banner.className = `notice-banner ${type || ""}`;
  $("noticeTitle").textContent = title;
  $("noticeText").textContent = text;
  const actionsWrap = $("noticeActions");
  actionsWrap.innerHTML = "";
  for (const act of actions) {
    const btn = document.createElement("button");
    btn.className = `btn ${act.cls || "btn-outline"} btn-sm`;
    btn.textContent = act.label;
    btn.addEventListener("click", act.onClick);
    actionsWrap.appendChild(btn);
  }
  banner.classList.remove("hidden");
}

function hideNotice() {
  $("noticeBanner").classList.add("hidden");
}

function renderVideoCard() {
  const v = state.video;
  const card = $("videoCard");
  if (!v) {
    card.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");
  $("videoCover").src = v.pic || "";
  $("videoTitle").textContent = v.title || v.bvid;
  $("videoTitle").href = v.url || `https://www.bilibili.com/video/${v.bvid}`;
  $("videoAuthor").textContent = `UP主：${v.owner_name || "未知"}`;
  $("videoBvid").textContent = v.bvid || "";
  $("videoDuration").textContent = `时长：${formatDuration(v.duration)}`;

  const srcChip = $("videoSource");
  if (state.source) {
    srcChip.textContent = state.source;
    srcChip.classList.remove("hidden");
  } else {
    srcChip.classList.add("hidden");
  }

  const pages = v.pages || [];
  const pageWrap = $("pageSelectorWrap");
  const pageSelect = $("pageSelect");
  if (pages.length > 1) {
    pageWrap.classList.remove("hidden");
    pageSelect.innerHTML = pages
      .map((p) => `<option value="${p.page}" ${p.page === v.page ? "selected" : ""}>P${p.page} · ${escapeHtml(p.part)} (${formatTs(p.duration)})</option>`)
      .join("");
  } else {
    pageWrap.classList.add("hidden");
  }
}

/* ==================== 字幕渲染与控制 ==================== */

function renderTrackSelector() {
  const sel = $("trackSelect");
  if (!state.tracks || state.tracks.length <= 1) {
    sel.classList.add("hidden");
    return;
  }
  sel.classList.remove("hidden");
  sel.innerHTML = state.tracks
    .map((t) => {
      const selected = state.selectedTrack && state.selectedTrack.lan === t.lan ? "selected" : "";
      return `<option value="${escapeHtml(t.lan)}" ${selected}>${escapeHtml(t.lan_doc)}</option>`;
    })
    .join("");
}

function renderSubtitles() {
  const body = $("subtitleBody");
  const segs = state.segments || [];
  const hasSegs = segs.length > 0;

  $("btnCopySubtitle").disabled = !hasSegs;
  $("btnExportSrt").disabled = !hasSegs;
  $("btnExportTxt").disabled = !hasSegs;
  $("btnSummarize").disabled = !hasSegs || state.isSummarizing;
  $("btnSummarizeSave").disabled = !hasSegs || state.isSummarizing;
  $("btnSaveOnly").disabled = !hasSegs && !state.summaryMarkdown.trim();

  if (!hasSegs) {
    $("subtitleStats").textContent = state.video ? "暂无字幕" : "等待提取";
    $("searchCount").classList.add("hidden");
    body.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon">&#128196;</div>
        <p>${state.video ? "该视频暂无已加载的字幕" : "输入 B 站视频 ID 后点击 <strong>提取字幕</strong>"}</p>
        <p class="empty-sub">${state.video ? "可尝试先在设置中扫码登录 B 站，或点击上方 <strong>下载转文字</strong> 按键识别音频" : "支持原生 CC/AI 字幕直取；若无字幕，点击 <strong>下载转文字</strong> 即可识别"}</p>
      </div>`;
    return;
  }

  const totalChars = segs.reduce((acc, s) => acc + (s.text || "").length, 0);
  $("subtitleStats").textContent = `共 ${segs.length} 条 · ${totalChars} 字`;

  const keyword = ($("subtitleSearch").value || "").trim().toLowerCase();
  const filtered = keyword
    ? segs.filter((s) => (s.text || "").toLowerCase().includes(keyword))
    : segs;

  const countEl = $("searchCount");
  if (keyword) {
    countEl.textContent = `${filtered.length}/${segs.length}`;
    countEl.classList.remove("hidden");
  } else {
    countEl.classList.add("hidden");
  }

  if (state.subtitleView === "plain") {
    const paragraphs = [];
    let buf = [];
    let prevEnd = null;
    for (const s of filtered) {
      if (prevEnd !== null && (s.start - prevEnd > 2.8 || buf.join("").length > 240)) {
        paragraphs.push(buf.join(" "));
        buf = [];
      }
      buf.push(s.text);
      prevEnd = s.end;
    }
    if (buf.length) paragraphs.push(buf.join(" "));
    let htmlText = escapeHtml(paragraphs.join("\n\n"));
    if (keyword) {
      const re = new RegExp(`(${keyword.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "gi");
      htmlText = htmlText.replace(re, "<mark>$1</mark>");
    }
    body.innerHTML = `<div class="plain-text-view">${htmlText}</div>`;
    return;
  }

  const baseUrl = (state.video && state.video.url) || "";
  const joinChar = baseUrl.includes("?") ? "&" : "?";
  const rows = filtered.map((s) => {
    const sec = Math.floor(s.start || 0);
    const jumpUrl = baseUrl ? `${baseUrl}${joinChar}t=${sec}` : "#";
    let safeText = escapeHtml(s.text);
    if (keyword) {
      const re = new RegExp(`(${keyword.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "gi");
      safeText = safeText.replace(re, "<mark>$1</mark>");
    }
    return `
      <div class="sub-item">
        <a class="sub-ts" href="${jumpUrl}" target="_blank" rel="noopener noreferrer" title="跳转到 B 站该时间点">${formatTs(s.start)}</a>
        <span class="sub-text">${safeText}</span>
      </div>`;
  });
  body.innerHTML = `<div class="subtitle-list">${rows.join("")}</div>`;
}

/* ==================== 1. 优先提取原生字幕 ==================== */

async function extractNativeSubtitles(overridePage = null, preferredLan = null) {
  const input = $("videoInput").value.trim();
  if (!input) {
    showToast("请先输入 B 站视频 BV 号、AV 号或链接");
    $("videoInput").focus();
    return;
  }

  hideNotice();
  $("savedToastBar").classList.add("hidden");
  setExtractLoading(true);

  try {
    const data = await apiJson("/api/extract", {
      method: "POST",
      body: JSON.stringify({
        input,
        page: overridePage,
        lan: preferredLan,
      }),
    });

    const prevBvid = state.video && state.video.bvid;
    const prevPage = state.video && state.video.page;
    state.video = data.video;
    state.tracks = data.tracks || [];
    state.selectedTrack = data.selected_track || null;
    state.segments = data.segments || [];
    state.source = data.source || "";
    if (typeof data.is_login === "boolean") {
      state.biliLogin.is_login = data.is_login;
    }
    if (prevBvid !== data.video.bvid || prevPage !== data.video.page) {
      state.summaryMarkdown = "";
      state.summaryModel = "";
      $("summaryStatus").textContent = "就绪";
      renderSummaryPanel();
    }

    renderVideoCard();
    renderTrackSelector();
    renderSubtitles();

    if (data.has_subtitles) {
      showToast(`已成功提取 ${state.segments.length} 条原生字幕`);
    } else if (data.need_login_hint) {
      showNotice(
        "warning",
        "未获取到 B 站原生字幕（当前未登录）",
        "B 站要求登录后才能获取 AI 字幕及部分 CC 字幕。你可以扫码登录 B 站后重试，或直接点击「下载转文字」离线识别。",
        [
          { label: "B站扫码登录", cls: "btn-primary", onClick: () => openSettings("tabBili") },
          { label: "直接下载转文字", cls: "btn-secondary", onClick: () => startTranscribeTask(state.video.page) },
        ]
      );
    } else {
      showNotice(
        "info",
        "该视频暂无 B 站原生 CC / AI 字幕",
        "你可以点击右侧按钮，直接下载该视频音频并通过语音识别转文字。",
        [
          { label: "立即下载音频并转文字", cls: "btn-secondary", onClick: () => startTranscribeTask(state.video.page) },
        ]
      );
    }
  } catch (err) {
    showNotice("error", "提取字幕失败", err.message);
  } finally {
    setExtractLoading(false);
  }
}

function setExtractLoading(loading) {
  const btn = $("btnExtract");
  btn.disabled = loading;
  btn.innerHTML = loading
    ? '<span class="btn-icon">&#8987;</span> 提取中...'
    : '<span class="btn-icon">&#9654;</span> 提取字幕';
}

/* ==================== 2. 按需「下载转文字」 ==================== */

async function startTranscribeTask(overridePage = null) {
  const input = $("videoInput").value.trim() || (state.video && state.video.bvid) || "";
  if (!input) {
    showToast("请先输入 B 站视频 BV 号、AV 号或链接");
    $("videoInput").focus();
    return;
  }

  hideNotice();
  $("savedToastBar").classList.add("hidden");
  clearInterval(state.transcribePollTimer);

  const page = overridePage || (state.video && state.video.pages && state.video.pages.length > 1 ? state.video.page : null);
  $("btnTranscribe").disabled = true;
  $("transcribePanel").classList.remove("hidden");
  $("transcribeStage").textContent = "启动中";
  $("transcribeMsg").textContent = "正在创建下载转文字任务...";
  $("transcribePct").textContent = "0%";
  $("transcribeBar").style.width = "0%";
  $("transcribeLiveBox").classList.add("hidden");
  $("transcribeLiveLines").innerHTML = "";

  try {
    const { task } = await apiJson("/api/transcribe/start", {
      method: "POST",
      body: JSON.stringify({ input, page }),
    });
    state.transcribeTaskId = task.task_id;
    pollTranscribeStatus();
    state.transcribePollTimer = setInterval(pollTranscribeStatus, 900);
  } catch (err) {
    $("btnTranscribe").disabled = false;
    $("transcribePanel").classList.add("hidden");
    showNotice("error", "启动下载转文字失败", err.message);
  }
}

async function pollTranscribeStatus() {
  if (!state.transcribeTaskId) return;
  try {
    const { task } = await apiJson(`/api/transcribe/status/${state.transcribeTaskId}`);
    const stageMap = {
      queued: "排队中",
      downloading: "下载音频",
      loading_model: "加载模型",
      transcribing: "语音转文字",
      done: "已完成",
      error: "失败",
      cancelled: "已取消",
    };

    $("transcribeStage").textContent = stageMap[task.status] || task.status;
    $("transcribeMsg").textContent = task.message || "";
    $("transcribePct").textContent = `${Math.round(task.progress || 0)}%`;
    $("transcribeBar").style.width = `${Math.min(100, Math.max(0, task.progress || 0))}%`;

    if (task.video && (!state.video || state.video.bvid !== task.video.bvid || state.video.page !== task.video.page)) {
      state.video = task.video;
      renderVideoCard();
    }

    if (task.live_segments && task.live_segments.length > 0) {
      $("transcribeLiveBox").classList.remove("hidden");
      $("transcribeLiveLines").innerHTML = task.live_segments
        .map((s) => `<div><span class="muted-text">[${formatTs(s.start)}]</span> ${escapeHtml(s.text)}</div>`)
        .join("");
      $("transcribeLiveLines").scrollTop = $("transcribeLiveLines").scrollHeight;
    }

    if (task.status === "done") {
      clearInterval(state.transcribePollTimer);
      state.transcribeTaskId = null;
      $("btnTranscribe").disabled = false;
      const prevBvid = state.video && state.video.bvid;
      const prevPage = state.video && state.video.page;
      state.video = task.video || state.video;
      state.tracks = [];
      state.selectedTrack = null;
      state.segments = task.segments || [];
      state.source = task.source || "音频转文字";
      if (state.video && (prevBvid !== state.video.bvid || prevPage !== state.video.page)) {
        state.summaryMarkdown = "";
        state.summaryModel = "";
        $("summaryStatus").textContent = "就绪";
        renderSummaryPanel();
      }
      renderVideoCard();
      renderTrackSelector();
      renderSubtitles();
      showToast(`转写完成，共识别 ${state.segments.length} 条字幕！`);
      setTimeout(() => $("transcribePanel").classList.add("hidden"), 2500);
    } else if (task.status === "error" || task.status === "cancelled") {
      clearInterval(state.transcribePollTimer);
      state.transcribeTaskId = null;
      $("btnTranscribe").disabled = false;
      if (task.status === "error") {
        showNotice("error", "音频下载或转文字失败", task.error || task.message);
      } else {
        showToast("已取消转文字任务");
      }
      setTimeout(() => $("transcribePanel").classList.add("hidden"), 1500);
    }
  } catch (err) {
    clearInterval(state.transcribePollTimer);
    $("btnTranscribe").disabled = false;
    showNotice("error", "查询转写进度失败", err.message);
  }
}

async function cancelTranscribeTask() {
  if (!state.transcribeTaskId) return;
  try {
    await apiJson(`/api/transcribe/cancel/${state.transcribeTaskId}`, { method: "POST" });
    showToast("正在取消任务...");
  } catch (err) {
    showToast(err.message);
  }
}

/* ==================== 3. AI 总结（流式 SSE）与保存 ==================== */

function renderSummaryPanel() {
  const md = state.summaryMarkdown || "";
  $("btnCopySummary").disabled = !md.trim();
  $("btnSaveOnly").disabled = !md.trim() && !(state.segments && state.segments.length);
  $("summaryEditor").value = md;

  if (!md.trim()) {
    $("summaryPreview").innerHTML = `
      <div class="empty-state">
        <div class="empty-icon">&#10024;</div>
        <p>获取字幕后，点击 <strong>AI 总结</strong> 或 <strong>总结并保存</strong></p>
        <p class="empty-sub">即使暂不总结，也可点击 <strong>保存笔记</strong> 将字幕整理为 Markdown 保存到本地</p>
      </div>`;
  } else {
    $("summaryPreview").innerHTML = renderMarkdown(md);
  }

  $("summaryPreview").classList.toggle("hidden", state.summaryView !== "preview");
  $("summaryEditor").classList.toggle("hidden", state.summaryView !== "edit");
}

async function runSummary(autoSaveAfter = false) {
  if (!state.segments || !state.segments.length) {
    showToast("请先提取字幕或下载转文字");
    return;
  }

  state.isSummarizing = true;
  state.summaryMarkdown = "";
  state.summaryModel = "";
  $("btnSummarize").disabled = true;
  $("btnSummarizeSave").disabled = true;
  $("savedToastBar").classList.add("hidden");
  $("summaryStatus").textContent = "正在连接 AI 模型...";
  renderSummaryPanel();

  const templateId = $("templateSelect").value;
  const customPrompt = $("customPromptInput").value;

  try {
    const resp = await fetch("/api/summarize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        video: state.video,
        segments: state.segments,
        template_id: templateId,
        custom_prompt: customPrompt,
      }),
    });

    if (!resp.ok) {
      const errData = await resp.json().catch(() => ({ error: `HTTP ${resp.status}` }));
      throw new Error(errData.error || "总结请求失败");
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";

      for (const part of parts) {
        const line = part.trim();
        if (!line.startsWith("data:")) continue;
        const jsonStr = line.slice(5).trim();
        if (!jsonStr) continue;
        const evt = JSON.parse(jsonStr);

        if (evt.type === "status") {
          $("summaryStatus").textContent = evt.message || "正在生成...";
        } else if (evt.type === "delta") {
          state.summaryMarkdown += evt.text || "";
          $("summaryStatus").textContent = "正在流式生成总结...";
          renderSummaryPanel();
          $("summaryBody").scrollTop = $("summaryBody").scrollHeight;
        } else if (evt.type === "done") {
          state.summaryMarkdown = evt.summary || state.summaryMarkdown;
          state.summaryModel = evt.model || "";
          $("summaryStatus").textContent = `总结完成（${state.summaryModel || "AI"}）`;
          renderSummaryPanel();
        } else if (evt.type === "error") {
          throw new Error(evt.error || "生成总结时出错");
        }
      }
    }

    const shouldAutoSave = autoSaveAfter || Boolean(state.config && state.config.auto_save_after_summary);
    if (shouldAutoSave && state.summaryMarkdown.trim()) {
      await saveCurrentNote();
    }
  } catch (err) {
    $("summaryStatus").textContent = "总结失败";
    showNotice("error", "AI 总结失败", err.message, [
      { label: "去配置 AI 模型", cls: "btn-primary", onClick: () => openSettings("tabLlm") },
    ]);
  } finally {
    state.isSummarizing = false;
    renderSubtitles();
  }
}

async function saveCurrentNote() {
  if (!state.video && !state.segments.length && !state.summaryMarkdown.trim()) {
    showToast("当前没有可保存的内容");
    return;
  }

  try {
    const { saved } = await apiJson("/api/save", {
      method: "POST",
      body: JSON.stringify({
        video: state.video || {},
        segments: state.segments || [],
        summary: state.summaryMarkdown || "",
        source: state.source || "",
        model: state.summaryModel || "",
        include_transcript: $("chkIncludeTranscript").checked,
        save_srt: $("chkSaveSrt").checked,
      }),
    });

    $("savedPathText").textContent = `已保存：${saved.path}${saved.srt_path ? " （含 .srt）" : ""}`;
    $("savedToastBar").classList.remove("hidden");
    showToast(`已保存至 ${saved.filename}`);
    await refreshSavedHistory();
  } catch (err) {
    showToast(`保存失败：${err.message}`, 3500);
  }
}

async function exportSubtitles(format) {
  if (!state.segments.length) return;
  try {
    const data = await apiJson("/api/export", {
      method: "POST",
      body: JSON.stringify({ format, segments: state.segments }),
    });
    const baseName = ((state.video && state.video.title) || "bilibili_subtitle").replace(/[<>:"/\\|?*]+/g, "_").slice(0, 50);
    const filename = `${baseName}.${data.ext}`;
    const blob = new Blob([data.content], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast(`已导出 ${filename}`);
  } catch (err) {
    showToast(`导出失败：${err.message}`);
  }
}

async function copyText(text, successMsg) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(successMsg);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    showToast(successMsg);
  }
}

/* ==================== 历史记录抽屉 ==================== */

async function refreshSavedHistory() {
  try {
    const data = await apiJson("/api/saved");
    state.savedNotes = data.notes || [];
    $("drawerSaveDir").textContent = data.save_dir || "";
    updateTopBadges();
    renderHistoryList();
  } catch (err) {
    showToast(`刷新历史失败：${err.message}`);
  }
}

function renderHistoryList() {
  const listEl = $("historyList");
  const kw = ($("historySearch").value || "").trim().toLowerCase();
  const items = kw
    ? state.savedNotes.filter((n) =>
        `${n.title} ${n.bvid} ${n.author} ${n.filename}`.toLowerCase().includes(kw)
      )
    : state.savedNotes;

  if (!items.length) {
    listEl.innerHTML = `<div class="empty-state"><p>${kw ? "未找到匹配的记录" : "暂无已保存的笔记"}</p></div>`;
    return;
  }

  listEl.innerHTML = items
    .map(
      (n) => `
      <div class="history-item">
        <div class="history-title" data-open="${escapeHtml(n.filename)}">${escapeHtml(n.title)}</div>
        <div class="history-meta">
          ${n.bvid ? `<span>${escapeHtml(n.bvid)}</span>` : ""}
          ${n.author ? `<span>UP：${escapeHtml(n.author)}</span>` : ""}
          <span>${escapeHtml(n.saved_at)}</span>
        </div>
        <div class="history-actions">
          <button class="btn btn-outline btn-xs" data-open="${escapeHtml(n.filename)}">预览</button>
          <button class="btn btn-danger-ghost btn-xs" data-del="${escapeHtml(n.filename)}">删除</button>
        </div>
      </div>`
    )
    .join("");

  listEl.querySelectorAll("[data-open]").forEach((el) => {
    el.addEventListener("click", () => openSavedNoteModal(el.dataset.open));
  });
  listEl.querySelectorAll("[data-del]").forEach((el) => {
    el.addEventListener("click", () => deleteSavedNote(el.dataset.del));
  });
}

async function openSavedNoteModal(filename) {
  try {
    const { note } = await apiJson(`/api/saved/${encodeURIComponent(filename)}`);
    state.currentModalNoteContent = note.content || "";
    $("noteModalTitle").textContent = (note.meta && note.meta.title) || note.filename;
    $("noteModalBody").innerHTML = renderMarkdown(note.content || "");
    $("noteModal").classList.remove("hidden");
  } catch (err) {
    showToast(`打开笔记失败：${err.message}`);
  }
}

async function deleteSavedNote(filename) {
  if (!confirm(`确定删除已保存文件 "${filename}" 吗？`)) return;
  try {
    await apiJson(`/api/saved/${encodeURIComponent(filename)}`, { method: "DELETE" });
    showToast("已删除");
    await refreshSavedHistory();
  } catch (err) {
    showToast(`删除失败：${err.message}`);
  }
}

async function openSaveFolder() {
  try {
    await apiJson("/api/open-folder", { method: "POST" });
  } catch (err) {
    showToast(err.message);
  }
}

/* ==================== 设置弹窗与 B站扫码登录 ==================== */

function openSettings(activeTab = "tabBili") {
  populateSettingsForm();
  switchSettingsTab(activeTab);
  $("settingsModal").classList.remove("hidden");
}

function closeSettings() {
  clearInterval(state.qrPollTimer);
  $("settingsModal").classList.add("hidden");
}

function switchSettingsTab(tabId) {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabId);
  });
  document.querySelectorAll(".tab-pane").forEach((pane) => {
    pane.classList.toggle("active", pane.id === tabId);
    pane.classList.toggle("hidden", pane.id !== tabId);
  });
}

function populateSettingsForm() {
  const cfg = state.config;
  if (!cfg) return;

  // B站状态
  const stEl = $("settingsBiliStatus");
  if (state.biliLogin && state.biliLogin.is_login) {
    stEl.textContent = `已登录：${state.biliLogin.uname} (UID: ${state.biliLogin.mid || "-"})`;
    stEl.style.color = "var(--success)";
    $("btnClearBiliCookie").classList.remove("hidden");
  } else {
    stEl.textContent = "未登录（未登录时无法获取 B 站 AI 字幕）";
    stEl.style.color = "var(--warning)";
    $("btnClearBiliCookie").classList.toggle("hidden", !cfg.has_bilibili_cookie);
  }
  $("inputBiliCookie").value = "";
  $("biliCookieHint").textContent = cfg.has_bilibili_cookie
    ? `当前已保存 Cookie：${cfg.bilibili_cookie_masked}`
    : "尚未配置 Cookie";
  $("qrBox").classList.add("hidden");

  // LLM 预设
  const llmSel = $("selectLlmProvider");
  llmSel.innerHTML = Object.entries(cfg.llm_presets || {})
    .map(([k, v]) => `<option value="${k}" ${cfg.llm_provider === k ? "selected" : ""}>${escapeHtml(v.name)}</option>`)
    .join("");
  $("inputLlmBaseUrl").value = cfg.llm_base_url || "";
  $("inputLlmModel").value = cfg.llm_model || "";
  $("inputLlmApiKey").value = "";
  $("llmKeyHint").textContent = cfg.has_llm_api_key
    ? `当前已保存 Key：${cfg.llm_api_key_masked}（留空保存将保持不变）`
    : "尚未配置 API Key";
  $("inputLlmTemp").value = String(cfg.llm_temperature ?? 0.3);
  $("llmTempVal").textContent = String(cfg.llm_temperature ?? 0.3);
  $("llmTestResult").classList.add("hidden");

  // ASR & 本机能力
  const caps = cfg.capabilities || {};
  $("capGrid").innerHTML = [
    ["ffmpeg", caps.ffmpeg],
    ["yt-dlp", caps.yt_dlp],
    ["faster-whisper", caps.faster_whisper],
    ["CUDA GPU 加速", caps.cuda_available],
  ]
    .map(([label, ok]) => `<span class="cap-badge ${ok ? "ok" : "no"}">${ok ? "&#10003;" : "&#10007;"} ${label}</span>`)
    .join("");

  $("selectAsrMode").value = cfg.asr_mode || "local";
  toggleAsrModeFields();
  $("selectWhisperModel").value = cfg.whisper_model || "small";
  $("selectWhisperDevice").value = cfg.whisper_device || "auto";
  $("selectWhisperLang").value = cfg.whisper_language || "zh";
  $("inputHfEndpoint").value = cfg.hf_endpoint || "";

  const asrCloudSel = $("selectAsrCloudProvider");
  asrCloudSel.innerHTML = Object.entries(cfg.asr_cloud_presets || {})
    .map(([k, v]) => `<option value="${k}" ${cfg.asr_cloud_provider === k ? "selected" : ""}>${escapeHtml(v.name)}</option>`)
    .join("");
  $("inputAsrCloudBaseUrl").value = cfg.asr_cloud_base_url || "";
  $("inputAsrCloudModel").value = cfg.asr_cloud_model || "";
  $("inputAsrCloudKey").value = "";
  $("asrCloudKeyHint").textContent = cfg.has_asr_cloud_api_key
    ? `当前已保存 Key：${cfg.asr_cloud_api_key_masked}`
    : "尚未配置云端 ASR API Key";

  $("inputSaveDir").value = cfg.save_dir || "";
  $("chkAutoSave").checked = Boolean(cfg.auto_save_after_summary);
}

function toggleAsrModeFields() {
  const mode = $("selectAsrMode").value;
  $("asrLocalFields").classList.toggle("hidden", mode !== "local");
  $("asrCloudFields").classList.toggle("hidden", mode !== "cloud");
}

async function generateBiliQr() {
  clearInterval(state.qrPollTimer);
  $("btnGenQr").disabled = true;
  try {
    const data = await apiJson("/api/bili/qr/generate", { method: "POST" });
    $("qrImage").src = data.qr_image;
    $("qrStatusMsg").textContent = "请打开手机 B 站客户端扫描二维码";
    $("qrBox").classList.remove("hidden");

    const qrKey = data.qrcode_key;
    state.qrPollTimer = setInterval(async () => {
      try {
        const res = await apiJson(`/api/bili/qr/poll?qrcode_key=${encodeURIComponent(qrKey)}`);
        $("qrStatusMsg").textContent = res.message || "";
        if (res.status === "success") {
          clearInterval(state.qrPollTimer);
          state.biliLogin = res.login || { is_login: true, uname: "已登录" };
          const { config } = await apiJson("/api/config");
          state.config = config;
          updateTopBadges();
          populateSettingsForm();
          showToast("B 站扫码登录成功！");
        } else if (res.status === "expired" || res.status === "error") {
          clearInterval(state.qrPollTimer);
        }
      } catch {
        clearInterval(state.qrPollTimer);
      }
    }, 2000);
  } catch (err) {
    showToast(err.message, 3500);
  } finally {
    $("btnGenQr").disabled = false;
  }
}

async function clearBiliCookie() {
  try {
    const { config } = await apiJson("/api/config", {
      method: "POST",
      body: JSON.stringify({ clear_bilibili_cookie: true }),
    });
    state.config = config;
    state.biliLogin = { is_login: false, uname: "" };
    updateTopBadges();
    populateSettingsForm();
    showToast("已清除 B 站登录态");
  } catch (err) {
    showToast(err.message);
  }
}

async function saveSettingsForm() {
  const payload = {
    bilibili_cookie: $("inputBiliCookie").value.trim(),
    llm_provider: $("selectLlmProvider").value,
    llm_base_url: $("inputLlmBaseUrl").value.trim(),
    llm_model: $("inputLlmModel").value.trim(),
    llm_api_key: $("inputLlmApiKey").value.trim(),
    llm_temperature: parseFloat($("inputLlmTemp").value),
    asr_mode: $("selectAsrMode").value,
    whisper_model: $("selectWhisperModel").value,
    whisper_device: $("selectWhisperDevice").value,
    whisper_language: $("selectWhisperLang").value,
    hf_endpoint: $("inputHfEndpoint").value.trim(),
    asr_cloud_provider: $("selectAsrCloudProvider").value,
    asr_cloud_base_url: $("inputAsrCloudBaseUrl").value.trim(),
    asr_cloud_model: $("inputAsrCloudModel").value.trim(),
    asr_cloud_api_key: $("inputAsrCloudKey").value.trim(),
    save_dir: $("inputSaveDir").value.trim(),
    auto_save_after_summary: $("chkAutoSave").checked,
  };

  try {
    const { config } = await apiJson("/api/config", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    state.config = config;
    if (payload.bilibili_cookie) {
      state.biliLogin = await apiJson("/api/bili/status");
    }
    applyConfigToUi();
    updateTopBadges();
    await refreshSavedHistory();
    closeSettings();
    showToast("设置已保存");
  } catch (err) {
    showToast(`保存设置失败：${err.message}`, 3500);
  }
}

async function testLlmFromModal() {
  const box = $("llmTestResult");
  box.className = "test-result";
  box.textContent = "正在测试模型连接...";
  box.classList.remove("hidden");
  $("btnTestLlm").disabled = true;

  try {
    const res = await apiJson("/api/llm/test", {
      method: "POST",
      body: JSON.stringify({
        llm_provider: $("selectLlmProvider").value,
        llm_base_url: $("inputLlmBaseUrl").value.trim(),
        llm_model: $("inputLlmModel").value.trim(),
        llm_api_key: $("inputLlmApiKey").value.trim(),
      }),
    });
    box.className = "test-result ok";
    box.textContent = `连接成功！模型 ${res.model} 回复：${res.reply}`;
  } catch (err) {
    box.className = "test-result err";
    box.textContent = err.message;
  } finally {
    $("btnTestLlm").disabled = false;
  }
}

/* ==================== 事件绑定 ==================== */

function bindEvents() {
  const input = $("videoInput");
  input.addEventListener("input", () => {
    $("btnClearInput").classList.toggle("hidden", !input.value);
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") extractNativeSubtitles();
  });
  $("btnClearInput").addEventListener("click", () => {
    input.value = "";
    $("btnClearInput").classList.add("hidden");
    input.focus();
  });

  $("btnExtract").addEventListener("click", () => extractNativeSubtitles());
  $("btnTranscribe").addEventListener("click", () => startTranscribeTask());
  $("btnCancelTranscribe").addEventListener("click", cancelTranscribeTask);

  $("pageSelect").addEventListener("change", (e) => {
    const newPage = Number(e.target.value);
    if (state.video) {
      extractNativeSubtitles(newPage);
    }
  });

  $("trackSelect").addEventListener("change", (e) => {
    if (state.video) {
      extractNativeSubtitles(state.video.page, e.target.value);
    }
  });

  $("btnViewTimed").addEventListener("click", () => {
    state.subtitleView = "timed";
    $("btnViewTimed").classList.add("active");
    $("btnViewPlain").classList.remove("active");
    renderSubtitles();
  });
  $("btnViewPlain").addEventListener("click", () => {
    state.subtitleView = "plain";
    $("btnViewPlain").classList.add("active");
    $("btnViewTimed").classList.remove("active");
    renderSubtitles();
  });

  $("subtitleSearch").addEventListener("input", renderSubtitles);

  $("btnCopySubtitle").addEventListener("click", () => {
    if (!state.segments.length) return;
    const text =
      state.subtitleView === "timed"
        ? state.segments.map((s) => `[${formatTs(s.start)}] ${s.text}`).join("\n")
        : state.segments.map((s) => s.text).join("\n");
    copyText(text, "已复制字幕到剪贴板");
  });
  $("btnExportSrt").addEventListener("click", () => exportSubtitles("srt"));
  $("btnExportTxt").addEventListener("click", () =>
    exportSubtitles(state.subtitleView === "timed" ? "timestamped" : "txt")
  );

  // 总结与保存
  $("templateSelect").addEventListener("change", (e) => {
    $("customPromptWrap").classList.toggle("hidden", e.target.value !== "custom");
  });

  $("btnSummarize").addEventListener("click", () => runSummary(false));
  $("btnSummarizeSave").addEventListener("click", () => runSummary(true));
  $("btnSaveOnly").addEventListener("click", saveCurrentNote);
  $("btnCopySummary").addEventListener("click", () => copyText(state.summaryMarkdown, "已复制总结 Markdown"));
  $("btnOpenSaveDirInline").addEventListener("click", openSaveFolder);

  $("btnSummaryPreview").addEventListener("click", () => {
    state.summaryView = "preview";
    $("btnSummaryPreview").classList.add("active");
    $("btnSummaryEdit").classList.remove("active");
    renderSummaryPanel();
  });
  $("btnSummaryEdit").addEventListener("click", () => {
    state.summaryView = "edit";
    $("btnSummaryEdit").classList.add("active");
    $("btnSummaryPreview").classList.remove("active");
    renderSummaryPanel();
  });
  $("summaryEditor").addEventListener("input", (e) => {
    state.summaryMarkdown = e.target.value;
    $("btnCopySummary").disabled = !state.summaryMarkdown.trim();
    $("btnSaveOnly").disabled = !state.summaryMarkdown.trim() && !state.segments.length;
  });

  // 顶部栏与抽屉
  $("btnBiliBadge").addEventListener("click", () => openSettings("tabBili"));
  $("btnLlmBadge").addEventListener("click", () => openSettings("tabLlm"));
  $("btnSettings").addEventListener("click", () => openSettings("tabBili"));

  const openHistory = () => {
    refreshSavedHistory();
    $("historyDrawerBackdrop").classList.remove("hidden");
    $("historyDrawer").classList.remove("hidden");
  };
  const closeHistory = () => {
    $("historyDrawerBackdrop").classList.add("hidden");
    $("historyDrawer").classList.add("hidden");
  };
  $("btnHistory").addEventListener("click", openHistory);
  $("btnCloseHistory").addEventListener("click", closeHistory);
  $("historyDrawerBackdrop").addEventListener("click", closeHistory);
  $("historySearch").addEventListener("input", renderHistoryList);
  $("btnOpenFolder").addEventListener("click", openSaveFolder);

  $("btnCloseNoteModal").addEventListener("click", () => $("noteModal").classList.add("hidden"));
  $("noteModal").addEventListener("click", (e) => {
    if (e.target === $("noteModal")) $("noteModal").classList.add("hidden");
  });
  $("btnCopyNoteContent").addEventListener("click", () =>
    copyText(state.currentModalNoteContent, "已复制笔记全文")
  );

  // 设置弹窗
  $("btnCloseSettings").addEventListener("click", closeSettings);
  $("btnCancelSettings").addEventListener("click", closeSettings);
  $("btnSaveSettings").addEventListener("click", saveSettingsForm);
  $("settingsModal").addEventListener("click", (e) => {
    if (e.target === $("settingsModal")) closeSettings();
  });
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchSettingsTab(btn.dataset.tab));
  });

  $("btnGenQr").addEventListener("click", generateBiliQr);
  $("btnClearBiliCookie").addEventListener("click", clearBiliCookie);

  $("selectLlmProvider").addEventListener("change", (e) => {
    const preset = (state.config && state.config.llm_presets && state.config.llm_presets[e.target.value]) || null;
    if (preset && e.target.value !== "custom") {
      $("inputLlmBaseUrl").value = preset.base_url || "";
      $("inputLlmModel").value = preset.model || "";
    }
  });
  $("inputLlmTemp").addEventListener("input", (e) => {
    $("llmTempVal").textContent = e.target.value;
  });
  $("btnTestLlm").addEventListener("click", testLlmFromModal);

  $("selectAsrMode").addEventListener("change", toggleAsrModeFields);
  $("selectAsrCloudProvider").addEventListener("change", (e) => {
    const preset = (state.config && state.config.asr_cloud_presets && state.config.asr_cloud_presets[e.target.value]) || null;
    if (preset && e.target.value !== "custom") {
      $("inputAsrCloudBaseUrl").value = preset.base_url || "";
      $("inputAsrCloudModel").value = preset.model || "";
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  bindUpBatchEvents();
  loadInitialState();
});

/* ==================== UP 主批量提取模块 ==================== */

function switchMainView(view) {
  state.activeView = view;
  const isSingle = view === "single";
  $("navSingle").classList.toggle("active", isSingle);
  $("navUpBatch").classList.toggle("active", !isSingle);
  $("viewSingle").classList.toggle("hidden", !isSingle);
  $("viewUpBatch").classList.toggle("hidden", isSingle);
}

function formatNumberCn(n) {
  const num = Number(n) || 0;
  if (num >= 100000000) return `${(num / 100000000).toFixed(1)}亿`;
  if (num >= 10000) return `${(num / 10000).toFixed(1)}万`;
  return String(num);
}

function formatDateFromUnix(ts) {
  const num = Number(ts) || 0;
  if (!num) return "-";
  const d = new Date(num * 1000);
  const pad = (v) => String(v).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function sanitizeDirSegment(name) {
  return String(name || "UP主").replace(/[<>:"/\\|?*]+/g, "_").trim().slice(0, 40) || "UP主";
}

function showUpNotice(type, title, text, actions = []) {
  const banner = $("upNoticeBanner");
  banner.className = `notice-banner ${type || ""}`;
  $("upNoticeTitle").textContent = title;
  $("upNoticeText").textContent = text;
  const wrap = $("upNoticeActions");
  wrap.innerHTML = "";
  for (const act of actions) {
    const btn = document.createElement("button");
    btn.className = `btn ${act.cls || "btn-outline"} btn-sm`;
    btn.textContent = act.label;
    btn.addEventListener("click", act.onClick);
    wrap.appendChild(btn);
  }
  banner.classList.remove("hidden");
}

function hideUpNotice() {
  $("upNoticeBanner").classList.add("hidden");
}

async function searchUpCreators() {
  const input = $("upInput").value.trim();
  if (!input) {
    showToast("请输入 UP 主昵称、UID 或主页链接");
    $("upInput").focus();
    return;
  }

  hideUpNotice();
  $("btnSearchUp").disabled = true;
  $("btnSearchUp").innerHTML = '<span class="btn-icon">&#8987;</span> 搜索中...';

  try {
    const data = await apiJson("/api/up/search", {
      method: "POST",
      body: JSON.stringify({ input }),
    });
    const users = data.users || [];
    state.upCandidates = users;

    if (!users.length) {
      $("upCandidatesCard").classList.add("hidden");
      showUpNotice("warning", "未找到匹配的 UP 主", "请检查昵称拼写，或直接粘贴 UP 主主页链接（space.bilibili.com/UID）。");
      return;
    }

    if (data.direct || users.length === 1) {
      $("upCandidatesCard").classList.add("hidden");
      selectUpCreator(users[0]);
    } else {
      renderUpCandidates(users);
    }
  } catch (err) {
    showUpNotice("error", "搜索 UP 主失败", err.message);
  } finally {
    $("btnSearchUp").disabled = false;
    $("btnSearchUp").innerHTML = '<span class="btn-icon">&#128269;</span> 搜索 UP 主';
  }
}

function renderUpCandidates(users) {
  $("upCandidatesCount").textContent = `找到 ${users.length} 位 UP 主，点击卡片拉取视频`;
  $("upCandidatesGrid").innerHTML = users
    .map(
      (u, idx) => `
      <div class="up-candidate" data-up-idx="${idx}">
        <img class="up-candidate-avatar" src="${escapeHtml(u.face)}" alt="" referrerpolicy="no-referrer" />
        <div class="up-candidate-body">
          <div class="up-candidate-name">${escapeHtml(u.uname)}</div>
          <div class="up-candidate-meta">UID: ${u.mid} · 粉丝 ${formatNumberCn(u.fans)} · 投稿 ${u.videos}</div>
          <div class="up-candidate-sign">${escapeHtml(u.sign || u.verify_desc || "暂无简介")}</div>
        </div>
      </div>`
    )
    .join("");

  $("upCandidatesGrid").querySelectorAll(".up-candidate").forEach((card) => {
    card.addEventListener("click", () => {
      const idx = Number(card.dataset.upIdx);
      const u = state.upCandidates[idx];
      if (u) {
        $("upCandidatesCard").classList.add("hidden");
        selectUpCreator(u);
      }
    });
  });

  $("upCandidatesCard").classList.remove("hidden");
}

function selectUpCreator(upInfo) {
  state.selectedUp = upInfo;
  state.upVideos = [];
  state.selectedBvids = new Set();
  state.batchStatusMap = {};

  $("selectedUpCard").classList.remove("hidden");
  $("upAvatar").src = upInfo.face || "";
  $("upNameLink").textContent = upInfo.uname || `UID_${upInfo.mid}`;
  $("upNameLink").href = upInfo.space_url || `https://space.bilibili.com/${upInfo.mid}`;
  $("upMidChip").textContent = `UID：${upInfo.mid}`;
  $("upFansChip").textContent = `粉丝：${formatNumberCn(upInfo.fans)}`;
  $("upTotalChip").textContent = `投稿：${upInfo.videos || 0}`;
  $("upSignText").textContent = upInfo.sign || "";

  // 默认自动填入该 UP 主专属保存子目录（用户可自由修改或点击浏览目录）
  const baseDir = (state.config && state.config.save_dir) || "";
  const sep = baseDir.includes("\\") ? "\\" : "/";
  const folderName = `${sanitizeDirSegment(upInfo.uname)}_${upInfo.mid}`;
  $("batchSaveDir").value = baseDir ? `${baseDir.replace(/[\\/]+$/, "")}${sep}${folderName}` : folderName;

  startFetchUpVideos();
}

async function startFetchUpVideos() {
  if (!state.selectedUp) return;
  hideUpNotice();
  clearInterval(state.upFetchTimer);

  const order = $("upOrder").value;
  const keyword = $("upVideoKeyword").value.trim();
  const maxCount = Number($("upMaxCount").value) || 0;

  $("btnRefetchUpVideos").disabled = true;
  $("btnCancelUpFetch").classList.remove("hidden");
  $("upFetchProgressWrap").classList.remove("hidden");
  $("upFetchMsg").textContent = "正在连接 B 站拉取 UP 主投稿列表...";
  $("upFetchPct").textContent = "0%";
  $("upFetchBar").style.width = "4%";

  try {
    const { task } = await apiJson("/api/up/videos/start", {
      method: "POST",
      body: JSON.stringify({
        mid: state.selectedUp.mid,
        order,
        keyword,
        max_count: maxCount,
      }),
    });
    state.upFetchTaskId = task.task_id;
    pollUpFetchStatus();
    state.upFetchTimer = setInterval(pollUpFetchStatus, 700);
  } catch (err) {
    $("btnRefetchUpVideos").disabled = false;
    $("btnCancelUpFetch").classList.add("hidden");
    $("upFetchProgressWrap").classList.add("hidden");
    showUpNotice("error", "拉取视频列表失败", err.message);
  }
}

async function pollUpFetchStatus() {
  if (!state.upFetchTaskId) return;
  try {
    const { task } = await apiJson(`/api/up/videos/status/${state.upFetchTaskId}`);
    if (task.up_info) {
      state.selectedUp = task.up_info;
      $("upTotalChip").textContent = `投稿：${task.up_info.videos || task.total || 0}`;
    }

    const denom = Number($("upMaxCount").value) > 0
      ? Math.min(Number($("upMaxCount").value), task.total || Number($("upMaxCount").value))
      : (task.total || 1);
    const pct = task.status === "done" ? 100 : Math.min(99, Math.round((task.fetched / Math.max(1, denom)) * 100));
    $("upFetchMsg").textContent = task.message || "";
    $("upFetchPct").textContent = `${pct}%`;
    $("upFetchBar").style.width = `${pct}%`;

    if (task.status === "done" || task.status === "cancelled") {
      clearInterval(state.upFetchTimer);
      state.upFetchTaskId = null;
      $("btnRefetchUpVideos").disabled = false;
      $("btnCancelUpFetch").classList.add("hidden");
      setTimeout(() => $("upFetchProgressWrap").classList.add("hidden"), 1800);

      state.upVideos = task.videos || [];
      state.selectedBvids = new Set(state.upVideos.map((v) => v.bvid));
      state.batchStatusMap = {};

      $("batchConfigCard").classList.remove("hidden");
      $("upVideosCard").classList.remove("hidden");
      renderUpVideosTable();
      showToast(`已加载 ${state.upVideos.length} 个视频`);
    } else if (task.status === "error") {
      clearInterval(state.upFetchTimer);
      state.upFetchTaskId = null;
      $("btnRefetchUpVideos").disabled = false;
      $("btnCancelUpFetch").classList.add("hidden");
      $("upFetchProgressWrap").classList.add("hidden");
      showUpNotice("error", "拉取视频列表失败", task.error || task.message);
    }
  } catch (err) {
    clearInterval(state.upFetchTimer);
    $("btnRefetchUpVideos").disabled = false;
    $("btnCancelUpFetch").classList.add("hidden");
    showUpNotice("error", "查询拉取状态失败", err.message);
  }
}

async function cancelUpFetch() {
  if (!state.upFetchTaskId) return;
  try {
    await apiJson(`/api/up/videos/cancel/${state.upFetchTaskId}`, { method: "POST" });
    showToast("正在停止拉取...");
  } catch (err) {
    showToast(err.message);
  }
}

function getFilteredUpVideos() {
  const kw = ($("upLocalFilter").value || "").trim().toLowerCase();
  if (!kw) return state.upVideos;
  return state.upVideos.filter((v) => `${v.title} ${v.bvid}`.toLowerCase().includes(kw));
}

function updateBatchSelectedCount() {
  const cnt = state.selectedBvids.size;
  $("batchSelectedBadge").textContent = `已选 ${cnt} / ${state.upVideos.length} 个视频`;
  const running = Boolean(state.batchJobId);
  $("btnStartBatch").disabled = running || cnt === 0;
  $("btnStartBatch").textContent = cnt > 0 ? `开始批量提取与保存（${cnt} 个）` : "开始批量提取与保存";
}

function renderUpVideosTable() {
  const filtered = getFilteredUpVideos();
  const kw = ($("upLocalFilter").value || "").trim();
  const cntEl = $("upFilterCount");
  if (kw) {
    cntEl.textContent = `${filtered.length}/${state.upVideos.length}`;
    cntEl.classList.remove("hidden");
  } else {
    cntEl.classList.add("hidden");
  }

  const statusTextMap = {
    pending: "等待处理",
    running: "处理中",
    done: "已完成",
    skipped_exists: "已存在跳过",
    skipped_no_sub: "无原生字幕",
    error: "失败",
    cancelled: "已取消",
  };

  const tbody = $("upVideosTbody");
  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="8" style="text-align:center; padding: 32px; color: var(--text-muted);">暂无视频数据</td></tr>`;
    updateBatchSelectedCount();
    return;
  }

  tbody.innerHTML = filtered
    .map((v, idx) => {
      const checked = state.selectedBvids.has(v.bvid) ? "checked" : "";
      const stObj = state.batchStatusMap[v.bvid];
      let statusHtml = '<span class="row-status-badge">待处理</span>';
      if (stObj) {
        const label = statusTextMap[stObj.status] || stObj.status;
        statusHtml = `
          <span class="row-status-badge ${escapeHtml(stObj.status)}">${escapeHtml(label)}</span>
          <div class="row-status-msg">${escapeHtml(stObj.source || stObj.message || "")}</div>`;
      }
      return `
        <tr>
          <td><input type="checkbox" class="row-chk" data-bvid="${escapeHtml(v.bvid)}" ${checked} /></td>
          <td class="mono-sm">${idx + 1}</td>
          <td>
            <div class="up-video-title-cell">
              <a class="up-video-title-link" href="${escapeHtml(v.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(v.title)}</a>
              <button class="up-open-single-btn" data-single-bvid="${escapeHtml(v.bvid)}" title="在单视频工作台打开">单视频</button>
            </div>
          </td>
          <td class="mono-sm">${escapeHtml(v.bvid)}</td>
          <td class="mono-sm">${formatDateFromUnix(v.created)}</td>
          <td class="mono-sm">${escapeHtml(v.length || formatTs(v.duration))}</td>
          <td class="mono-sm">${formatNumberCn(v.play)}</td>
          <td>${statusHtml}</td>
        </tr>`;
    })
    .join("");

  tbody.querySelectorAll(".row-chk").forEach((chk) => {
    chk.addEventListener("change", (e) => {
      const bv = e.target.dataset.bvid;
      if (e.target.checked) state.selectedBvids.add(bv);
      else state.selectedBvids.delete(bv);
      updateBatchSelectedCount();
    });
  });

  tbody.querySelectorAll(".up-open-single-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const bv = btn.dataset.singleBvid;
      switchMainView("single");
      $("videoInput").value = bv;
      $("btnClearInput").classList.remove("hidden");
      extractNativeSubtitles();
    });
  });

  const allChecked = filtered.length > 0 && filtered.every((v) => state.selectedBvids.has(v.bvid));
  $("chkTableMaster").checked = allChecked;
  updateBatchSelectedCount();
}

async function pickBatchDirectory() {
  $("btnPickBatchDir").disabled = true;
  try {
    const res = await apiJson("/api/pick-folder", {
      method: "POST",
      body: JSON.stringify({ initial_dir: $("batchSaveDir").value.trim() }),
    });
    if (res.path) {
      $("batchSaveDir").value = res.path;
      showToast(`已选择目录：${res.path}`);
    }
  } catch (err) {
    showToast(err.message, 3500);
  } finally {
    $("btnPickBatchDir").disabled = false;
  }
}

async function openSpecificFolder(pathStr) {
  try {
    await apiJson("/api/open-folder", {
      method: "POST",
      body: JSON.stringify({ path: (pathStr || "").trim() }),
    });
  } catch (err) {
    showToast(err.message);
  }
}

async function startBatchProcessing(customVideos = null, forcedMode = null) {
  const targetVideos = customVideos || state.upVideos.filter((v) => state.selectedBvids.has(v.bvid));
  if (!targetVideos.length) {
    showToast("请先勾选至少一个视频");
    return;
  }

  const modeRadio = document.querySelector('input[name="batchMode"]:checked');
  const mode = forcedMode || (modeRadio ? modeRadio.value : "subtitle_first_fallback");
  const saveDir = $("batchSaveDir").value.trim();

  if (mode !== "transcribe_all" && (!state.biliLogin || !state.biliLogin.is_login)) {
    const tip = mode === "subtitle_only"
      ? "当前未登录 B 站，B 站会隐藏 AI 字幕（可能导致大量视频显示无原生字幕）。\n\n点击「取消」去扫码登录，点击「确定」仍要继续未登录提取。"
      : "当前未登录 B 站，无法读取 AI 字幕，将导致大量本有字幕的视频被误判并下载音频转文字。\n\n点击「取消」去扫码登录，点击「确定」仍要继续。";
    if (!confirm(tip)) {
      openSettings("tabBili");
      return;
    }
  }

  hideUpNotice();
  clearInterval(state.batchTimer);

  // 初始化状态映射
  for (const v of targetVideos) {
    state.batchStatusMap[v.bvid] = { status: "pending", message: "等待处理" };
  }
  renderUpVideosTable();

  $("btnStartBatch").disabled = true;
  $("btnCancelBatch").classList.remove("hidden");
  $("btnRetryNoSubAsr").classList.add("hidden");
  $("batchProgressCard").classList.remove("hidden");
  $("batchStateTag").textContent = "启动中";
  $("batchOverallMsg").textContent = `正在启动批量任务（共 ${targetVideos.length} 个视频）...`;
  $("batchOverallPct").textContent = "0%";
  $("batchOverallBar").style.width = "0%";

  try {
    const { job } = await apiJson("/api/batch/start", {
      method: "POST",
      body: JSON.stringify({
        up_info: state.selectedUp || {},
        videos: targetVideos,
        save_dir: saveDir,
        mode,
        skip_existing: forcedMode === "transcribe_all" ? false : $("chkBatchSkipExisting").checked,
        do_summarize: $("chkBatchSummarize").checked,
        template_id: $("batchTemplateSelect").value,
        save_srt: $("chkBatchSaveSrt").checked,
        include_transcript: $("chkBatchIncludeTranscript").checked,
      }),
    });
    state.batchJobId = job.job_id;
    $("batchSaveDir").value = job.save_dir;
    pollBatchStatus();
    state.batchTimer = setInterval(pollBatchStatus, 1000);
  } catch (err) {
    $("btnStartBatch").disabled = false;
    $("btnCancelBatch").classList.add("hidden");
    showUpNotice("error", "启动批量任务失败", err.message);
  }
}

async function pollBatchStatus() {
  if (!state.batchJobId) return;
  try {
    const { job } = await apiJson(`/api/batch/status/${state.batchJobId}`);
    const tagMap = {
      running: "批量处理中",
      done: "已完成",
      cancelled: "已停止",
      error: "出错",
    };

    $("batchStateTag").textContent = tagMap[job.status] || job.status;
    $("batchOverallMsg").textContent = job.message || "";
    $("batchOverallPct").textContent = `${Math.round(job.overall_progress || 0)}%`;
    $("batchOverallBar").style.width = `${Math.min(100, Math.max(0, job.overall_progress || 0))}%`;

    if (job.warning) {
      showUpNotice("warning", "B站登录状态提醒", job.warning, [
        { label: "B站扫码登录", cls: "btn-primary", onClick: () => openSettings("tabBili") },
      ]);
    }

    const st = job.stats || {};
    $("batchStatsRow").innerHTML = `
      <span class="stat-pill">进度 ${st.finished || 0} / ${st.total || 0}</span>
      <span class="stat-pill ok">成功 ${st.done || 0}（原生 ${st.native_count || 0} / 转文字 ${st.asr_count || 0}）</span>
      <span class="stat-pill">已存在跳过 ${st.skipped_exists || 0}</span>
      <span class="stat-pill warn">无原生字幕 ${st.skipped_no_sub || 0}</span>
      <span class="stat-pill err">失败 ${st.failed || 0}</span>
    `;

    const cur = job.current || {};
    if (job.status === "running" && cur.bvid) {
      $("batchCurrentDetail").classList.remove("hidden");
      $("batchCurrentDetail").textContent = `当前视频：${cur.bvid} · ${cur.title} — [${cur.stage || "处理中"}] ${cur.message || ""}`;
    } else if (job.index_path) {
      $("batchCurrentDetail").classList.remove("hidden");
      $("batchCurrentDetail").textContent = `已生成汇总索引：${job.index_path}`;
    } else {
      $("batchCurrentDetail").classList.add("hidden");
    }

    for (const item of job.items || []) {
      state.batchStatusMap[item.bvid] = item;
    }
    renderUpVideosTable();

    if (job.status !== "running") {
      clearInterval(state.batchTimer);
      state.batchJobId = null;
      $("btnCancelBatch").classList.add("hidden");
      updateBatchSelectedCount();

      // 若存在无字幕跳过或失败项，展示一键转文字重试按钮
      const retryable = (job.items || []).filter((i) => i.status === "skipped_no_sub" || i.status === "error");
      if (retryable.length > 0) {
        $("btnRetryNoSubAsr").classList.remove("hidden");
        $("btnRetryNoSubAsr").textContent = `对 ${retryable.length} 个无字幕/失败项下载转文字`;
      }

      if (job.status === "done") {
        showToast("UP 主视频批量提取保存完成！");
      } else if (job.status === "cancelled") {
        showToast("已停止批量任务");
      }
      refreshSavedHistory();
    }
  } catch (err) {
    clearInterval(state.batchTimer);
    state.batchJobId = null;
    $("btnCancelBatch").classList.add("hidden");
    updateBatchSelectedCount();
    showUpNotice("error", "查询批量进度失败", err.message);
  }
}

async function cancelBatchJob() {
  if (!state.batchJobId) return;
  try {
    await apiJson(`/api/batch/cancel/${state.batchJobId}`, { method: "POST" });
    showToast("正在停止批量任务...");
  } catch (err) {
    showToast(err.message);
  }
}

function bindUpBatchEvents() {
  $("navSingle").addEventListener("click", () => switchMainView("single"));
  $("navUpBatch").addEventListener("click", () => switchMainView("upBatch"));

  const upInput = $("upInput");
  upInput.addEventListener("input", () => {
    $("btnClearUpInput").classList.toggle("hidden", !upInput.value);
  });
  upInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") searchUpCreators();
  });
  $("btnClearUpInput").addEventListener("click", () => {
    upInput.value = "";
    $("btnClearUpInput").classList.add("hidden");
    upInput.focus();
  });

  $("btnSearchUp").addEventListener("click", searchUpCreators);
  $("btnRefetchUpVideos").addEventListener("click", startFetchUpVideos);
  $("btnCancelUpFetch").addEventListener("click", cancelUpFetch);

  $("btnPickBatchDir").addEventListener("click", pickBatchDirectory);
  $("btnOpenBatchDir").addEventListener("click", () => openSpecificFolder($("batchSaveDir").value));
  $("btnOpenBatchResultDir").addEventListener("click", () => openSpecificFolder($("batchSaveDir").value));

  $("chkBatchSummarize").addEventListener("change", (e) => {
    $("batchTemplateSelect").classList.toggle("hidden", !e.target.checked);
  });

  $("btnStartBatch").addEventListener("click", () => startBatchProcessing());
  $("btnCancelBatch").addEventListener("click", cancelBatchJob);
  $("btnRetryNoSubAsr").addEventListener("click", () => {
    const retryBvids = new Set(
      Object.entries(state.batchStatusMap)
        .filter(([, st]) => st && (st.status === "skipped_no_sub" || st.status === "error"))
        .map(([bv]) => bv)
    );
    const retryVideos = state.upVideos.filter((v) => retryBvids.has(v.bvid));
    if (!retryVideos.length) {
      showToast("没有需要重试的无字幕或失败项");
      return;
    }
    startBatchProcessing(retryVideos, "transcribe_all");
  });

  $("upLocalFilter").addEventListener("input", renderUpVideosTable);

  $("btnSelectAllVideos").addEventListener("click", () => {
    for (const v of getFilteredUpVideos()) state.selectedBvids.add(v.bvid);
    renderUpVideosTable();
  });
  $("btnDeselectAllVideos").addEventListener("click", () => {
    for (const v of getFilteredUpVideos()) state.selectedBvids.delete(v.bvid);
    renderUpVideosTable();
  });
  $("btnInvertVideos").addEventListener("click", () => {
    for (const v of getFilteredUpVideos()) {
      if (state.selectedBvids.has(v.bvid)) state.selectedBvids.delete(v.bvid);
      else state.selectedBvids.add(v.bvid);
    }
    renderUpVideosTable();
  });
  $("chkTableMaster").addEventListener("change", (e) => {
    const filtered = getFilteredUpVideos();
    for (const v of filtered) {
      if (e.target.checked) state.selectedBvids.add(v.bvid);
      else state.selectedBvids.delete(v.bvid);
    }
    renderUpVideosTable();
  });
}
