(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const el = {
    app: $("app"), panel: $("panel"),
    btnFile: $("btnFile"), btnDir: $("btnDir"),
    fileInput: $("fileInput"), dirInput: $("dirInput"),
    sourceName: $("sourceName"), diffSelect: $("diffSelect"), diffHint: $("diffHint"),
    stats: $("stats"), scrollInput: $("scrollInput"), fpsSelect: $("fpsSelect"),
    startInput: $("startInput"), durInput: $("durInput"),
    chkAll: $("chkAll"), chkMusic: $("chkMusic"), chkBg: $("chkBg"), chkSv: $("chkSv"),
    dimRow: $("dimRow"), dimInput: $("dimInput"), dimVal: $("dimVal"),
    outPath: $("outPath"), btnImage: $("btnImage"), btnVideo: $("btnVideo"), btnCancel: $("btnCancel"),
    canvas: $("canvas"), placeholder: $("placeholder"), btnPlay: $("btnPlay"),
    seek: $("seek"), timeLabel: $("timeLabel"),
    bar: $("bar"), pct: $("pct"), status: $("status"), jobText: $("jobText"),
    audio: $("audio"), dropzone: $("dropzone"),
  };
  const ctx = el.canvas.getContext("2d", { alpha: false });
  const PREVIEW_SCALE = 0.5; // 960x540

  const state = {
    bundle: null,
    charts: [],
    key: "",
    meta: null,
    scroll: 29,
    fps: 60,
    start: 0,
    dur: 30,
    renderAll: false,
    music: true,
    bg: true,
    sv: true,
    dim: 0.4,
    previewMs: 0,
    duration: 0,
    playing: false,
    seeking: false,
    busy: null,
    job: null,
    jobT0: 0,
    audioAvailable: false,
  };

  /* ------------------------------------------------------------ 工具 */

  const errMsg = (e) => (e && e.message ? e.message : String(e));
  const clamp = (v, a, b) => Math.min(b, Math.max(a, v));

  function fmtClock(ms) {
    const tenths = Math.floor(Math.max(0, ms) / 100);
    const m = Math.floor(tenths / 600);
    const s = (tenths % 600) / 10;
    return m + ":" + s.toFixed(1).padStart(4, "0");
  }

  function fmtSec(ms) {
    return (ms / 1000).toFixed(3).replace(/\.?0+$/, "");
  }

  function setStatus(text, tone) {
    el.status.textContent = text;
    el.status.className = "status" + (tone ? " " + tone : "");
  }

  function setProgress(v) {
    const p = clamp(v, 0, 1);
    el.bar.style.width = (Math.round(p * 1000) / 10) + "%";
    el.pct.textContent = Math.round(p * 100) + "%";
  }

  function setJobText(text) {
    el.jobText.textContent = text || "";
  }

  async function api(url, opts) {
    const r = await fetch(url, opts);
    let data = null;
    try { data = await r.json(); } catch (e) { /* ignore */ }
    if (!r.ok) throw new Error((data && data.error) || ("HTTP " + r.status));
    return data;
  }

  function postJSON(url, body) {
    return api(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  function download(url, name) {
    const a = document.createElement("a");
    a.href = url;
    if (name) a.download = name;
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function clearFrameCache() {
    drawnT = -1;
    wantT = null;
  }

  /* ------------------------------------------------------------ 预览帧 */

  let inflight = 0;
  let wantT = null;
  let drawnT = -1;
  const MAX_INFLIGHT = 2;

  function frameURL(t) {
    const q = new URLSearchParams({
      id: state.bundle,
      key: state.key,
      t: String(Math.round(t)),
      scroll: String(state.scroll),
      sv: state.sv ? "1" : "0",
      bg: state.bg ? "1" : "0",
      dim: String(state.dim),
      scale: String(PREVIEW_SCALE),
    });
    return "/api/frame?" + q.toString();
  }

  function drawFrame(img) {
    ctx.drawImage(img, 0, 0, el.canvas.width, el.canvas.height);
    el.placeholder.classList.add("hidden");
  }

  function requestFrame(t, force) {
    if (!state.bundle || !state.key || !state.meta || !state.meta.usable) return;
    const q = Math.round(t / 33) * 33;
    if (!force && q === wantT) return;
    if (inflight >= MAX_INFLIGHT) return;
    wantT = q;
    inflight++;
    const img = new Image();
    img.onload = () => {
      inflight--;
      if (force || q > drawnT) {
        drawFrame(img);
        drawnT = q;
      }
    };
    img.onerror = () => { inflight--; };
    img.src = frameURL(q);
  }

  /* ------------------------------------------------------------ 播放时钟 */

  let baseMedia = 0;
  let basePerf = 0;
  let lastAudioAt = -1;
  let raf = 0;
  let lastUi = 0;

  function audioReady() {
    const a = el.audio;
    return state.audioAvailable && a && !a.error && a.readyState >= 2 && a.currentTime >= 0;
  }

  function syncTransport() {
    el.btnPlay.textContent = state.playing ? "❚❚" : "▶";
    el.btnPlay.setAttribute("aria-label", state.playing ? "暂停" : "播放");
    if (!state.seeking) el.seek.value = String(Math.round(state.previewMs));
    el.timeLabel.textContent = fmtClock(state.previewMs) + " / " + fmtClock(state.duration);
  }

  function tick() {
    if (!state.playing) return;
    const now = performance.now();
    if (audioReady() && !el.audio.paused && !el.audio.seeking) {
      const at = el.audio.currentTime * 1000;
      if (at !== lastAudioAt) {
        lastAudioAt = at;
        baseMedia = at;
        basePerf = now;
      }
    }
    let t = baseMedia + (now - basePerf);
    if (t >= state.duration) t = state.duration;
    requestFrame(t, false);
    if (now - lastUi > 90) {
      lastUi = now;
      state.previewMs = t;
      syncTransport();
    }
    if (t >= state.duration) {
      stopPlayback();
      return;
    }
    raf = requestAnimationFrame(tick);
  }

  function startPlayback() {
    if (!state.meta || !state.meta.usable || state.busy) return;
    if (state.previewMs >= state.duration - 50) {
      state.previewMs = 0;
      seekTo(0);
    }
    state.playing = true;
    baseMedia = state.previewMs;
    basePerf = performance.now();
    lastAudioAt = -1;
    if (state.audioAvailable) {
      el.audio.muted = !state.music;
      try { el.audio.currentTime = state.previewMs / 1000; } catch (e) { /* ignore */ }
      const p = el.audio.play();
      if (p && p.catch) p.catch(() => {});
    }
    syncTransport();
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(tick);
  }

  function stopPlayback() {
    state.playing = false;
    cancelAnimationFrame(raf);
    if (state.audioAvailable) {
      try { el.audio.pause(); } catch (e) { /* ignore */ }
    }
    const t = clamp(state.previewMs, 0, state.duration);
    state.previewMs = t;
    syncTransport();
  }

  function seekTo(ms) {
    const t = clamp(ms, 0, state.duration);
    state.previewMs = t;
    if (state.audioAvailable) {
      try { el.audio.currentTime = t / 1000; } catch (e) { /* ignore */ }
    }
    if (state.playing) {
      // 播放中跳转：以新位置为基准继续走时钟
      baseMedia = t;
      basePerf = performance.now();
      lastAudioAt = -1;
    }
    syncTransport();
    requestFrame(t, true);
  }

  /* ------------------------------------------------------------ 控件状态 */

  function refreshControls() {
    const locked = state.busy !== null;
    const hasChart = !!(state.meta && state.meta.usable);
    el.btnFile.disabled = locked;
    el.btnDir.disabled = locked;
    el.diffSelect.disabled = locked || !state.charts.length;
    el.scrollInput.disabled = locked;
    el.fpsSelect.disabled = locked;
    el.startInput.disabled = locked || state.renderAll;
    el.durInput.disabled = locked || state.renderAll;
    el.chkAll.disabled = locked;
    el.chkMusic.disabled = locked || (hasChart && !state.meta.hasAudio);
    el.chkBg.disabled = locked || (hasChart && !state.meta.hasImage);
    el.chkSv.disabled = locked;
    el.dimInput.disabled = locked;
    el.btnImage.disabled = !hasChart || locked;
    el.btnVideo.disabled = !hasChart || locked;
    el.btnPlay.disabled = !hasChart || locked;
    el.seek.disabled = !hasChart || locked;
    el.btnCancel.classList.toggle("hidden", state.busy !== "video");
    el.btnVideo.textContent = state.busy === "video" ? "导出中…" : "导出视频";
  }

  function setBusy(kind) {
    state.busy = kind;
    refreshControls();
  }

  /* ------------------------------------------------------------ 导入 */

  function readFiles(input) {
    const out = [];
    for (const f of Array.from(input.files || [])) {
      out.push({ file: f, path: f.webkitRelativePath || f.name });
    }
    return out;
  }

  async function filesFromDrop(dt) {
    const items = Array.from(dt.items || []);
    const entries = [];
    for (const it of items) {
      if (it.kind === "file" && it.webkitGetAsEntry) {
        const e = it.webkitGetAsEntry();
        if (e) entries.push(e);
      }
    }
    const plain = Array.from(dt.files || []).map((f) => ({ file: f, path: f.name }));
    if (!entries.length) return plain;

    const out = [];
    async function walk(entry) {
      if (entry.isFile) {
        const file = await new Promise((res, rej) => entry.file(res, rej));
        const path = (entry.fullPath || "").replace(/^\/+/, "") || file.name;
        out.push({ file, path });
      } else if (entry.isDirectory) {
        const reader = entry.createReader();
        for (;;) {
          const batch = await new Promise((res, rej) => reader.readEntries(res, rej));
          if (!batch.length) break;
          for (const e of batch) await walk(e);
        }
      }
    }
    for (const e of entries) await walk(e);
    return out.length ? out : plain;
  }

  async function doImport(items) {
    if (!items.length || state.busy) return;
    stopPlayback();
    setBusy("load");
    setStatus("正在读取…", "busy");
    setProgress(0);
    setJobText("");
    try {
      const fd = new FormData();
      fd.append("paths", JSON.stringify(items.map((i) => i.path)));
      for (const it of items) fd.append("files", it.file, it.file.name);
      const res = await api("/api/import", { method: "POST", body: fd });
      state.bundle = res.id;
      state.charts = res.charts;
      state.meta = null;
      state.key = "";
      state.audioAvailable = false;
      el.audio.removeAttribute("src");
      el.audio.load();
      el.sourceName.textContent = res.source;
      el.sourceName.title = res.source;

      el.diffSelect.innerHTML = "";
      for (const c of res.charts) {
        const opt = document.createElement("option");
        opt.value = c.key;
        opt.textContent = c.label;
        opt.disabled = !c.usable;
        el.diffSelect.appendChild(opt);
      }

      const usable = res.charts.filter((c) => c.usable);
      if (!usable.length) {
        setStatus("已读取 " + res.source + "，但没有可用的 4K mania 难度", "err");
        el.placeholder.classList.remove("hidden");
        el.placeholder.textContent = "没有可用的 4K mania 难度";
        refreshControls();
        return;
      }
      setStatus(
        "已导入 " + res.source + " · " + usable.length + " 个 4K 难度" +
        (res.hasAudio ? "" : "（未包含音频：如需背景音乐 / 背景图，请导入 osz 或整个铺面文件夹）"),
        "ok"
      );
      await selectChart(usable[0].key);
    } catch (e) {
      setStatus("导入失败：" + errMsg(e), "err");
    } finally {
      setBusy(null);
    }
  }

  async function selectChart(key) {
    if (!state.bundle || !key) return;
    stopPlayback();
    state.key = key;
    el.diffSelect.value = key;
    clearFrameCache();
    try {
      const q = new URLSearchParams({ id: state.bundle, key: key });
      const meta = await api("/api/chart?" + q.toString());
      state.meta = meta;
      state.duration = Math.max(meta.duration, 0);
      state.audioAvailable = !!meta.hasAudio;
      state.previewMs = clamp(meta.peakTime || 0, 0, state.duration);

      if (meta.hasAudio) {
        const aq = new URLSearchParams({ id: state.bundle, key: key });
        el.audio.src = "/api/audio?" + aq.toString();
        el.audio.muted = !state.music;
        el.audio.load();
      } else {
        el.audio.removeAttribute("src");
        el.audio.load();
      }

      if (!meta.usable) {
        el.diffHint.classList.remove("hidden");
        el.stats.classList.add("hidden");
        el.placeholder.classList.remove("hidden");
        el.placeholder.textContent = "该难度不是 4K mania，无法渲染";
      } else {
        el.diffHint.classList.add("hidden");
        el.placeholder.classList.add("hidden");
        renderStats(meta);
        seekTo(state.previewMs);
      }
      updateSeekBounds();
      refreshControls();
    } catch (e) {
      setStatus("读取难度失败：" + errMsg(e), "err");
    }
  }

  function renderStats(m) {
    let bpm = String(Math.round(m.bpmMain));
    if (Math.abs(m.bpmMax - m.bpmMin) >= 0.01) {
      bpm = Math.round(m.bpmMain) + "（" + Math.round(m.bpmMin) + "–" + Math.round(m.bpmMax) + "）";
    }
    el.stats.innerHTML = "";
    const l1 = document.createElement("div");
    l1.textContent = m.notes + " 物件（LN " + m.lns + "）· BPM " + bpm + " · SV " + m.svPoints;
    const l2 = document.createElement("div");
    l2.className = "line";
    l2.textContent = "音频 " + (m.hasAudio ? "✓" : "×") + " · 背景 " + (m.hasImage ? "✓" : "×") + " · " + m.fileName;
    el.stats.appendChild(l1);
    el.stats.appendChild(l2);
    el.stats.classList.remove("hidden");
  }

  function updateSeekBounds() {
    const max = Math.max(1, Math.round(state.duration));
    el.seek.max = String(max);
    el.seek.value = String(Math.round(state.previewMs));
    syncTransport();
  }

  /* ------------------------------------------------------------ 导出 */

  function readScroll() {
    const v = parseFloat(el.scrollInput.value);
    const ok = Number.isFinite(v) && v >= 1 && v <= 40;
    el.scrollInput.classList.toggle("invalid", !ok);
    return ok ? v : null;
  }

  function computeRange() {
    if (!state.meta) return null;
    if (state.renderAll) {
      return { start: 0, dur: state.meta.lastTime + 1500, label: "full" };
    }
    const s = parseFloat(el.startInput.value);
    const d = parseFloat(el.durInput.value);
    if (!Number.isFinite(s) || s < 0 || !Number.isFinite(d) || d <= 0) {
      setStatus("渲染区间无效：起始秒 ≥ 0，渲染秒数 > 0", "err");
      return null;
    }
    return {
      start: s * 1000,
      dur: d * 1000,
      label: fmtSec(s * 1000) + "s-" + fmtSec((s + d) * 1000) + "s",
    };
  }

  function exportParams() {
    return {
      id: state.bundle,
      key: state.key,
      scroll: state.scroll,
      sv: state.sv,
      bg: state.bg,
      dim: state.dim,
      music: state.music && state.audioAvailable,
      fps: state.fps,
    };
  }

  async function onExportImage() {
    if (!state.meta || state.busy) return;
    stopPlayback();
    setBusy("image");
    setProgress(0.2);
    setStatus("正在导出图片…", "busy");
    setJobText("");
    const t = Math.round(state.previewMs);
    try {
      const res = await postJSON("/api/export/image", Object.assign(exportParams(), { t: t }));
      setProgress(1);
      download(res.url, res.name);
      setStatus("✓ 图片已导出：" + res.path + "（" + fmtClock(t) + " 处画面）", "ok");
    } catch (e) {
      setProgress(0);
      setStatus("导出图片失败：" + errMsg(e), "err");
    } finally {
      setBusy(null);
    }
  }

  async function onExportVideo() {
    if (!state.meta || state.busy) return;
    const scroll = readScroll();
    if (scroll === null) {
      setStatus("下落速度无效（1 ~ 40）", "err");
      return;
    }
    const range = computeRange();
    if (!range) return;
    stopPlayback();
    setBusy("video");
    setProgress(0);
    setStatus("正在导出视频…", "busy");
    setJobText("准备中…");
    state.jobT0 = performance.now();
    try {
      const res = await postJSON("/api/export/video", Object.assign(exportParams(), {
        start: range.start,
        dur: range.dur,
        label: range.label,
        scroll: scroll,
      }));
      state.job = res.job;
      pollJob();
    } catch (e) {
      setBusy(null);
      setProgress(0);
      setStatus("导出失败：" + errMsg(e), "err");
      setJobText("");
    }
  }

  async function pollJob() {
    if (!state.job) return;
    const id = state.job;
    try {
      const j = await api("/api/job?id=" + encodeURIComponent(id));
      if (j.state === "running") {
        const p = j.total ? j.done / j.total : 0;
        setProgress(p);
        const rate = j.fps || 0;
        const remain = rate > 0.5 ? Math.ceil((j.total - j.done) / rate) : 0;
        setJobText(j.done + "/" + j.total + " 帧 · " + rate.toFixed(0) + " fps · 剩余 " + remain + "s");
        setTimeout(pollJob, 400);
      } else if (j.state === "done") {
        setProgress(1);
        setJobText(j.total + " 帧");
        download(j.url, j.name);
        const secs = ((performance.now() - state.jobT0) / 1000).toFixed(1);
        setStatus("✓ 视频已导出：" + j.path + "（" + (j.size / 1048576).toFixed(1) + " MB · 用时 " + secs + " 秒）", "ok");
        state.job = null;
        setBusy(null);
      } else if (j.state === "cancelled") {
        setProgress(0);
        setJobText("");
        setStatus("已取消导出", "info");
        state.job = null;
        setBusy(null);
      } else {
        setProgress(0);
        setJobText("");
        setStatus("导出失败：" + (j.error || "未知错误"), "err");
        state.job = null;
        setBusy(null);
      }
    } catch (e) {
      setStatus("导出失败：" + errMsg(e), "err");
      state.job = null;
      setBusy(null);
    }
  }

  /* ------------------------------------------------------------ 事件绑定 */

  el.btnFile.addEventListener("click", () => el.fileInput.click());
  el.btnDir.addEventListener("click", () => el.dirInput.click());

  el.fileInput.addEventListener("change", (e) => {
    const items = readFiles(e.target);
    e.target.value = "";
    doImport(items);
  });
  el.dirInput.addEventListener("change", (e) => {
    const items = readFiles(e.target);
    e.target.value = "";
    doImport(items);
  });

  el.diffSelect.addEventListener("change", (e) => {
    selectChart(e.target.value);
  });

  el.scrollInput.addEventListener("input", () => {
    const v = readScroll();
    if (v === null) return;
    state.scroll = v;
    clearFrameCache();
    if (!state.playing) requestFrame(state.previewMs, true);
  });

  el.fpsSelect.addEventListener("change", (e) => {
    state.fps = Number(e.target.value) === 30 ? 30 : 60;
  });

  el.startInput.addEventListener("input", () => { state.start = parseFloat(el.startInput.value) || 0; });
  el.durInput.addEventListener("input", () => { state.dur = parseFloat(el.durInput.value) || 0; });

  el.chkAll.addEventListener("change", (e) => {
    state.renderAll = e.target.checked;
    refreshControls();
  });

  el.chkMusic.addEventListener("change", (e) => {
    state.music = e.target.checked;
    if (state.audioAvailable) el.audio.muted = !state.music;
  });

  el.chkBg.addEventListener("change", (e) => {
    state.bg = e.target.checked;
    el.dimRow.classList.toggle("hidden", !state.bg);
    clearFrameCache();
    if (!state.playing) requestFrame(state.previewMs, true);
  });

  el.chkSv.addEventListener("change", (e) => {
    state.sv = e.target.checked;
    clearFrameCache();
    if (!state.playing) requestFrame(state.previewMs, true);
  });

  el.dimInput.addEventListener("input", (e) => {
    state.dim = Number(e.target.value);
    el.dimVal.textContent = Math.round(state.dim * 100) + "%";
    if (!state.playing) requestFrame(state.previewMs, true);
  });

  el.btnPlay.addEventListener("click", () => {
    if (state.playing) stopPlayback();
    else startPlayback();
  });

  el.seek.addEventListener("pointerdown", () => {
    state.seeking = true;
  });

  el.seek.addEventListener("input", (e) => {
    state.seeking = true;
    seekTo(Number(e.target.value));
  });

  el.seek.addEventListener("pointerup", () => {
    if (state.seeking) {
      state.seeking = false;
      syncTransport();
    }
  });

  el.seek.addEventListener("change", () => {
    state.seeking = false;
    if (state.playing) {
      baseMedia = state.previewMs;
      basePerf = performance.now();
      lastAudioAt = -1;
      if (state.audioAvailable) {
        const p = el.audio.play();
        if (p && p.catch) p.catch(() => {});
      }
    }
    syncTransport();
  });

  el.btnImage.addEventListener("click", onExportImage);
  el.btnVideo.addEventListener("click", onExportVideo);
  el.btnCancel.addEventListener("click", async () => {
    if (!state.job) return;
    try {
      await postJSON("/api/job/cancel", { id: state.job });
      setJobText("正在取消…");
    } catch (e) {
      setStatus("取消失败：" + errMsg(e), "err");
    }
  });

  el.audio.addEventListener("loadedmetadata", () => {
    const d = el.audio.duration;
    if (Number.isFinite(d) && d > 0 && state.meta) {
      state.duration = Math.max(state.meta.duration, d * 1000);
      updateSeekBounds();
    }
  });

  window.addEventListener("keydown", (e) => {
    if (e.code !== "Space") return;
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || tag === "BUTTON") return;
    if (!state.meta || !state.meta.usable) return;
    e.preventDefault();
    if (state.playing) stopPlayback();
    else startPlayback();
  });

  /* ------------------------------------------------------------ 拖放 */

  let dragDepth = 0;
  window.addEventListener("dragenter", (e) => {
    e.preventDefault();
    dragDepth++;
    if (dragDepth === 1 && !state.busy) el.dropzone.classList.remove("hidden");
  });
  window.addEventListener("dragover", (e) => {
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
  });
  window.addEventListener("dragleave", (e) => {
    e.preventDefault();
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) el.dropzone.classList.add("hidden");
  });
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    dragDepth = 0;
    el.dropzone.classList.add("hidden");
    if (state.busy) return;
    const pending = filesFromDrop(e.dataTransfer); // 必须在事件同步阶段读取
    pending
      .then((items) => doImport(items))
      .catch((err) => setStatus("导入失败：" + errMsg(err), "err"));
  });

  /* ------------------------------------------------------------ 初始化 */

  ctx.fillStyle = "#000";
  ctx.fillRect(0, 0, el.canvas.width, el.canvas.height);
  el.outPath.textContent = "output/（导出后自动下载）";
  setProgress(0);
  syncTransport();
  refreshControls();

  fetch("/api/health")
    .then((res) => res.json())
    .then((info) => {
      if (info && info.output) {
        el.outPath.textContent = info.output;
        el.outPath.title = "导出文件保存在此目录，同时触发浏览器下载";
      }
    })
    .catch(() => {});
})();
