/* ASCII Studio front end. Talks to tools/studio/server.py on 127.0.0.1. */
(() => {
  "use strict";

  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const MIN_CLIP = 0.2;

  const S = {
    look: [],            // option specs from the server
    values: {},          // current look values
    source: null,        // {name, url, duration, fps, ...}
    dur: 0,
    fps: 30,
    in: 0,
    out: 0,
    view: [0, 1],        // visible timeline range (seconds)
    zoom: false,
    loop: false,
    tab: "video",
    preview: { busy: false, again: false, t: null, key: null },
    renderBusy: false,
    site: null,          // website folder name from config.json, or null
  };

  const player = $("#player");
  const timeline = $("#timeline");

  // ---------------------------------------------------------------- utils
  const clamp = (x, a, b) => Math.min(b, Math.max(a, x));
  const store = {
    get(k, d) { try { const v = localStorage.getItem("studio:" + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem("studio:" + k, JSON.stringify(v)); } catch { /* private mode */ } },
  };

  function fmt(t, digits = 2) {
    if (!isFinite(t)) t = 0;
    const neg = t < 0; t = Math.abs(t);
    const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60);
    const s = (t % 60).toFixed(digits).padStart(digits ? digits + 3 : 2, "0");
    return (neg ? "-" : "") + (h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`);
  }

  function parseTime(str) {
    str = String(str || "").trim();
    if (!str) return null;
    const parts = str.split(":").map(Number);
    if (parts.some(isNaN) || parts.length > 3) return NaN;
    return parts.reduce((acc, p) => acc * 60 + p, 0);
  }

  function slug(s) {
    return String(s || "").toLowerCase().replace(/\.mp4$/, "").replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 60) || "clip";
  }

  const mb = (n) => (n / 1e6).toFixed(n > 1e7 ? 0 : 1) + " MB";

  async function api(path, body) {
    const opt = body === undefined ? {} : {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    };
    const r = await fetch(path, opt);
    let j = {};
    try { j = await r.json(); } catch { /* empty */ }
    if (!r.ok) { const e = new Error(j.error || `Request failed (${r.status})`); e.status = r.status; e.data = j; throw e; }
    return j;
  }

  let toastTimer;
  function toast(msg, err = false) {
    const t = $("#toast");
    t.textContent = msg;
    t.classList.toggle("err", err);
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (t.hidden = true), err ? 6000 : 3200);
  }

  function status(msg) { $("#top-status").textContent = msg || ""; }

  // ---------------------------------------------------------------- jobs
  function trackJob(job, el, onDone) {
    el.hidden = false;
    el.classList.remove("done");
    const stage = $(".job-stage", el), bar = $(".bar", el), fill = $(".bar i", el);
    const errEl = $(".job-error", el), pct = $(".job-pct", el), pre = $(".log pre", el);
    errEl.hidden = true;
    const cancel = $("[data-cancel]", el);
    cancel.hidden = false;
    cancel.onclick = () => api(`/api/jobs/${job.id}/cancel`, {}).catch((e) => toast(e.message, true));

    return new Promise((resolve) => {
      const tick = async () => {
        let j;
        try { j = await api(`/api/jobs/${job.id}`); } catch (e) { setTimeout(tick, 1500); return; }
        stage.textContent = j.stage || "";
        const indet = j.progress == null && j.status === "running";
        bar.classList.toggle("indeterminate", indet);
        fill.style.width = indet ? "" : Math.round((j.progress || 0) * 100) + "%";
        if (pct) pct.textContent = j.progress != null && j.status === "running" ? Math.round(j.progress * 100) + "%" : "";
        if (pre && j.log) {
          const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 8;
          pre.textContent = j.log.join("\n");
          if (atBottom) pre.scrollTop = pre.scrollHeight;
        }
        if (j.status === "running") { setTimeout(tick, 700); return; }
        cancel.hidden = true;
        if (j.status === "done") { el.classList.add("done"); onDone && onDone(j); }
        if (j.status === "error") { errEl.textContent = j.error; errEl.hidden = false; }
        resolve(j);
      };
      tick();
    });
  }

  // ---------------------------------------------------------------- download
  $("#dl-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const start = parseTime($("#dl-start").value), end = parseTime($("#dl-end").value);
    if (Number.isNaN(start) || Number.isNaN(end)) return toast("Use times like 1:30 or 90.", true);
    const btn = $("#dl-btn");
    btn.disabled = true;
    try {
      const job = await api("/api/download", { url: $("#url").value, start, end });
      status("Downloading…");
      const j = await trackJob(job, $("#dl-job"), async (done) => {
        await refresh();
        $("#url").value = "";
        openSource(done.result.source, true);
      });
      status(j.status === "done" ? "" : j.status === "error" ? "Download failed" : "");
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $("#file-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#file-btn");
    btn.disabled = true;
    try {
      const job = await api("/api/import", { path: $("#file-path").value });
      status("Importing…");
      const j = await trackJob(job, $("#dl-job"), async (done) => {
        await refresh();
        $("#file-path").value = "";
        openSource(done.result.source, true);
      });
      status(j.status === "error" ? "Import failed" : "");
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  // ---------------------------------------------------------------- sources
  let sources = [];
  function fillSources(list) {
    sources = list;
    const sel = $("#source-select");
    const cur = S.source && S.source.name;
    sel.innerHTML = '<option value="">Choose…</option>' + list.map((s) =>
      `<option value="${encodeURIComponent(s.name)}">${s.name.replace(/\.mp4$/, "")}  (${fmt(s.duration || 0, 0)})</option>`).join("");
    if (cur) sel.value = encodeURIComponent(cur);
    $(".open-row").hidden = !list.length;
  }
  $("#source-select").addEventListener("change", (e) => {
    if (e.target.value) openSource(decodeURIComponent(e.target.value), true);
  });

  function openSource(name, fresh) {
    const src = sources.find((s) => s.name === name);
    if (!src) return;
    S.source = src;
    S.fps = src.fps || 30;
    $("#source-select").value = encodeURIComponent(name);
    $("#editor").hidden = false;
    $(".editor-grid").hidden = false;
    $("#result").hidden = true;
    $("#render-job").hidden = true;
    $("#render-btn").disabled = S.renderBusy;
    $("#render-btn").textContent = "Render clip";
    $("#strip").style.backgroundImage = "";
    resetPreview();
    store.set("source", name);
    player.src = src.url;
    player.load();
    player.addEventListener("loadedmetadata", () => {
      S.dur = player.duration || src.duration || 0;
      const saved = !fresh && store.get("clip:" + name, null);
      if (saved && saved[1] <= S.dur + 0.01) {
        [S.in, S.out] = saved;
      } else {
        S.in = 0;
        S.out = S.dur <= 30 ? S.dur : Math.min(S.dur, 10);
      }
      S.zoom = false;
      $("#zoom-btn").setAttribute("aria-pressed", "false");
      fitView();
      player.currentTime = S.in;
      $("#render-name").value = slug(name);
      draw();
      if (fresh) $("#editor").scrollIntoView({ behavior: "smooth", block: "start" });
    }, { once: true });
    api(`/api/filmstrip?source=${encodeURIComponent(name)}`)
      .then((r) => { if (S.source === src) { $("#strip").style.backgroundImage = `url("${r.url}")`; draw(); } })
      .catch(() => { /* filmstrip is optional */ });
  }

  // ---------------------------------------------------------------- timeline
  const viewLen = () => Math.max(0.001, S.view[1] - S.view[0]);
  const pct = (t) => ((t - S.view[0]) / viewLen()) * 100;

  function x2t(clientX) {
    const r = timeline.getBoundingClientRect();
    return clamp(S.view[0] + ((clientX - r.left) / r.width) * viewLen(), 0, S.dur);
  }

  function fitView() {
    if (S.zoom && S.dur) {
      const len = S.out - S.in, pad = Math.max(0.5, len * 0.3);
      S.view = [Math.max(0, S.in - pad), Math.min(S.dur, S.out + pad)];
    } else {
      S.view = [0, S.dur || 1];
    }
  }

  function setIn(t) {
    t = clamp(t, 0, S.dur);
    if (t > S.out - MIN_CLIP) S.out = Math.min(S.dur, t + Math.max(MIN_CLIP, S.out - S.in));
    S.in = Math.min(t, S.out - MIN_CLIP);
    clipChanged();
  }

  function setOut(t) {
    t = clamp(t, 0, S.dur);
    if (t < S.in + MIN_CLIP) S.in = Math.max(0, t - Math.max(MIN_CLIP, S.out - S.in));
    S.out = Math.max(t, S.in + MIN_CLIP);
    clipChanged();
  }

  function clipChanged() {
    if (S.source) store.set("clip:" + S.source.name, [S.in, S.out]);
    draw();
  }

  const NICE = [0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600];

  function draw() {
    if (!S.dur) return;
    const a = pct(S.in), b = pct(S.out);
    const sel = $("#sel");
    sel.style.left = a + "%";
    sel.style.width = Math.max(0, b - a) + "%";
    $("#shade-l").style.cssText = `left:0;width:${clamp(a, 0, 100)}%`;
    $("#shade-r").style.cssText = `left:${clamp(b, 0, 100)}%;right:0`;
    const w = timeline.clientWidth;
    const strip = $("#strip");
    strip.style.backgroundSize = `${(S.dur / viewLen()) * w}px 100%`;
    strip.style.backgroundPosition = `${(-S.view[0] / viewLen()) * w}px 0`;
    drawPlayhead();
    // ruler
    const target = Math.max(2, Math.floor(w / 90));
    const step = NICE.find((s) => viewLen() / s <= target) || 3600;
    const first = Math.ceil(S.view[0] / step) * step;
    let html = "";
    for (let t = first; t <= S.view[1] + 1e-6; t += step) {
      const p = pct(t);
      if (p < 2 || p > 98) continue;
      html += `<span style="left:${p}%">${fmt(t, step < 1 ? 1 : 0)}</span>`;
    }
    $("#ruler").innerHTML = html;
    // readouts
    if (document.activeElement !== $("#in-input")) $("#in-input").value = fmt(S.in);
    if (document.activeElement !== $("#out-input")) $("#out-input").value = fmt(S.out);
    $("#clip-len").textContent = (S.out - S.in).toFixed(2) + " s";
    $("#t-dur").textContent = fmt(S.dur);
    $("#h-in").setAttribute("aria-valuetext", fmt(S.in));
    $("#h-out").setAttribute("aria-valuetext", fmt(S.out));
  }

  function drawPlayhead() {
    const t = player.currentTime || 0;
    const p = pct(t);
    const ph = $("#playhead");
    ph.hidden = p < 0 || p > 100;
    ph.style.left = p + "%";
    $("#t-now").textContent = fmt(t);
    $("#play-btn").textContent = player.paused ? "▶" : "❚❚";
    $("#play-btn").setAttribute("aria-label", player.paused ? "Play" : "Pause");
  }

  // drag / scrub
  let drag = null;
  timeline.addEventListener("pointerdown", (e) => {
    if (!S.dur || e.button !== 0) return;
    const t = x2t(e.clientX);
    let mode = "scrub";
    if (e.target.id === "h-in") mode = "in";
    else if (e.target.id === "h-out") mode = "out";
    else if (e.target.id === "sel") mode = "move";
    drag = { mode, offset: t - S.in, startX: e.clientX, moved: false, wasPlaying: !player.paused };
    timeline.setPointerCapture(e.pointerId);
    if (mode === "scrub") { player.pause(); seek(t); }
    else if (mode !== "move") player.pause();
    e.preventDefault();
  });
  timeline.addEventListener("pointermove", (e) => {
    if (!drag) return;
    if (Math.abs(e.clientX - drag.startX) > 3) drag.moved = true;
    const t = x2t(e.clientX);
    if (drag.mode === "scrub") seek(t);
    else if (drag.mode === "in") { setIn(t); seek(S.in); }
    else if (drag.mode === "out") { setOut(t); seek(S.out); }
    else if (drag.mode === "move" && drag.moved) {
      const len = S.out - S.in;
      S.in = clamp(t - drag.offset, 0, S.dur - len);
      S.out = S.in + len;
      clipChanged();
      seek(S.in);
    }
  });
  const endDrag = (e) => {
    if (!drag) return;
    if (drag.mode === "move" && !drag.moved) seek(x2t(e.clientX));
    if (S.zoom && drag.mode !== "scrub") { fitView(); draw(); }
    drag = null;
  };
  timeline.addEventListener("pointerup", endDrag);
  timeline.addEventListener("pointercancel", endDrag);

  function seek(t) {
    player.currentTime = clamp(t, 0, S.dur);
    drawPlayhead();
  }

  // playback loop: keeps the playhead smooth and loops the clip
  function frame() {
    if (S.dur) {
      if (S.loop && !player.paused && player.currentTime >= S.out - 0.5 / S.fps) player.currentTime = S.in;
      drawPlayhead();
    }
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);

  function togglePlay() {
    if (player.paused) {
      if (S.tab === "ascii") setTab("video");
      if (S.loop && (player.currentTime < S.in || player.currentTime >= S.out - 0.05)) player.currentTime = S.in;
      player.play().catch(() => {});
    } else player.pause();
  }

  function toggleLoop(force) {
    S.loop = force ?? !S.loop;
    $("#play-clip").setAttribute("aria-pressed", String(S.loop));
    if (S.loop) {
      if (player.currentTime < S.in || player.currentTime >= S.out) player.currentTime = S.in;
      if (S.tab === "ascii") setTab("video");
      player.play().catch(() => {});
    }
  }

  function toggleZoom() {
    S.zoom = !S.zoom;
    $("#zoom-btn").setAttribute("aria-pressed", String(S.zoom));
    fitView();
    draw();
  }

  const stepFrame = (n) => { player.pause(); seek(player.currentTime + n / S.fps); };

  $("#play-btn").onclick = togglePlay;
  $("#play-clip").onclick = () => toggleLoop();
  $("#zoom-btn").onclick = toggleZoom;
  $("#set-in").onclick = () => setIn(player.currentTime);
  $("#set-out").onclick = () => setOut(player.currentTime);
  $("#step-back").onclick = () => stepFrame(-1);
  $("#step-fwd").onclick = () => stepFrame(1);
  player.addEventListener("click", togglePlay);

  for (const [id, fn] of [["#in-input", setIn], ["#out-input", setOut]]) {
    const el = $(id);
    el.addEventListener("change", () => {
      const t = parseTime(el.value);
      if (t == null || Number.isNaN(t)) { toast("Use a time like 1:23.40 or 83.4", true); draw(); return; }
      fn(t);
      seek(id === "#in-input" ? S.in : S.out);
    });
    el.addEventListener("keydown", (e) => { if (e.key === "Enter") el.blur(); });
  }

  // handles as keyboard sliders
  for (const [id, get, set] of [["#h-in", () => S.in, setIn], ["#h-out", () => S.out, setOut]]) {
    $(id).addEventListener("keydown", (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault(); e.stopPropagation();
      const d = (e.key === "ArrowLeft" ? -1 : 1) * (e.shiftKey ? 1 : 1 / S.fps);
      set(get() + d);
      seek(get());
    });
  }

  document.addEventListener("keydown", (e) => {
    if (!S.dur || e.metaKey || e.ctrlKey || e.altKey) return;
    const tag = (document.activeElement && document.activeElement.tagName) || "";
    if (["INPUT", "SELECT", "TEXTAREA"].includes(tag) && document.activeElement.type !== "range" && document.activeElement.type !== "checkbox") return;
    if (document.activeElement && document.activeElement.type === "range" && e.key.startsWith("Arrow")) return;
    const k = e.key.toLowerCase();
    const map = {
      " ": togglePlay, i: () => setIn(player.currentTime), o: () => setOut(player.currentTime),
      l: () => toggleLoop(), z: toggleZoom, p: () => { setTab("ascii"); requestPreview(); },
      arrowleft: () => (e.shiftKey ? (player.pause(), seek(player.currentTime - 1)) : stepFrame(-1)),
      arrowright: () => (e.shiftKey ? (player.pause(), seek(player.currentTime + 1)) : stepFrame(1)),
      home: () => seek(S.in), end: () => seek(S.out),
    };
    if (map[k]) {
      if (k === " " && document.activeElement && document.activeElement.tagName === "BUTTON") return;
      e.preventDefault();
      map[k]();
    }
  });

  window.addEventListener("resize", draw);

  // ---------------------------------------------------------------- look
  function buildLook() {
    const saved = store.get("look", {});
    const box = $("#look-controls");
    box.innerHTML = "";
    for (const o of S.look) {
      S.values[o.key] = saved[o.key] ?? o.default;
      const div = document.createElement("div");
      div.className = "ctl";
      const id = "look-" + o.key;
      if (o.type === "select") {
        div.innerHTML = `<label for="${id}">${o.label}</label><select id="${id}">${o.options.map(([v, l]) => `<option value="${v}">${l}</option>`).join("")}</select>`;
      } else {
        div.innerHTML = `<label for="${id}">${o.label} <output></output></label>
          <input type="range" id="${id}" min="${o.min}" max="${o.max}" step="${o.step}">`;
      }
      if (o.help) div.insertAdjacentHTML("beforeend", `<div class="help">${o.help}</div>`);
      const input = $("input, select", div), out = $("output", div);
      input.value = S.values[o.key];
      const sync = () => {
        const v = o.type === "select" ? input.value : Number(input.value);
        S.values[o.key] = v;
        if (out) out.textContent = o.type === "int" ? v : (+v).toFixed(o.step < 0.1 ? 2 : o.step < 1 ? 1 : 0);
        div.classList.toggle("changed", v !== o.default);
      };
      sync();
      input.addEventListener("input", () => { sync(); store.set("look", S.values); lookChanged(); });
      box.appendChild(div);
    }
  }

  function lookPayload() {
    const out = {};
    for (const o of S.look) if (S.values[o.key] !== o.default) out[o.key] = S.values[o.key];
    return out;
  }

  let lookTimer;
  function lookChanged() {
    markStale();
    if (!$("#auto-preview").checked || S.tab !== "ascii") return;
    clearTimeout(lookTimer);
    lookTimer = setTimeout(requestPreview, 450);
  }

  $("#reset-look").onclick = () => {
    store.set("look", {});
    buildLook();
    lookChanged();
  };

  // ---------------------------------------------------------------- preview
  function setTab(tab) {
    S.tab = tab;
    $$(".seg button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.view === tab)));
    $("#ascii-pane").hidden = tab !== "ascii";
    if (tab === "ascii") {
      player.pause();
      toggleLoop(false);
      if (currentKey() !== S.preview.key) requestPreview();
    }
  }
  $$(".seg button").forEach((b) => (b.onclick = () => setTab(b.dataset.view)));
  $("#preview-btn").onclick = () => { setTab("ascii"); requestPreview(); };

  const currentKey = () => S.source ? JSON.stringify([S.source.name, (player.currentTime || 0).toFixed(3), lookPayload()]) : null;

  function resetPreview() {
    S.preview.key = null;
    $("#preview-img").removeAttribute("src");
    $("#ascii-empty").hidden = false;
    $("#ascii-badge").hidden = true;
    $("#preview-err").hidden = true;
  }

  function markStale() {
    const badge = $("#ascii-badge");
    if (S.preview.busy || !S.preview.key) return;
    const stale = currentKey() !== S.preview.key;
    badge.classList.toggle("stale", stale);
    badge.textContent = stale
      ? `ASCII at ${fmt(S.preview.t)} · out of date, press P`
      : `ASCII at ${fmt(S.preview.t)}`;
  }

  async function requestPreview() {
    if (!S.source) return;
    if (S.preview.busy) { S.preview.again = true; return; }
    const key = currentKey();
    if (key === S.preview.key) return;
    S.preview.busy = true;
    const badge = $("#ascii-badge");
    badge.hidden = false;
    badge.className = "ascii-badge busy";
    badge.textContent = "Drawing ASCII…";
    $("#preview-err").hidden = true;
    const t = player.currentTime || 0;
    try {
      const r = await api("/api/preview", { source: S.source.name, t, look: lookPayload() });
      // Load into a fresh Image (always fires load, even when cached), then swap in.
      await new Promise((res) => {
        const im = new Image();
        im.onload = im.onerror = res;
        setTimeout(res, 8000);
        im.src = r.url;
      });
      $("#preview-img").src = r.url;
      S.preview.key = key;
      S.preview.t = t;
      $("#ascii-empty").hidden = true;
      badge.className = "ascii-badge";
      badge.title = "Single frame. The full render also trims fixed borders and adds sparkles, smoothing and fades.";
      S.preview.busy = false;
      markStale();
    } catch (e) {
      badge.hidden = true;
      $("#preview-err").textContent = "Preview failed: " + e.message;
      $("#preview-err").hidden = false;
    } finally {
      S.preview.busy = false;
      if (S.preview.again) { S.preview.again = false; requestPreview(); }
    }
  }

  let seekTimer;
  player.addEventListener("seeked", () => {
    if (S.tab !== "ascii") return;
    markStale();
    if (!$("#auto-preview").checked) return;
    clearTimeout(seekTimer);
    seekTimer = setTimeout(requestPreview, 500);
  });

  // ---------------------------------------------------------------- render
  $("#render-btn").onclick = async () => {
    if (!S.source) return;
    const formats = $$('input[name="fmt"]:checked').map((i) => i.value);
    if (!formats.length) return toast("Pick at least one version.", true);
    const publish = $("#publish").checked;
    const name = slug($("#render-name").value || S.source.name);
    if (publish && !confirm(`This saves ${S.site}/assets/video/${name}.mp4 and makes it the homepage video in ${S.site}/index.html. Continue?`)) return;
    const body = {
      source: S.source.name, start: S.in, end: S.out, name, formats, publish,
      draft: $('input[name="quality"]:checked').value === "draft", look: lookPayload(),
      delete_source: $("#delete-source").checked,
    };
    try {
      const job = await api("/api/render", body);
      runRender(job);
    } catch (e) {
      toast(e.message, true);
    }
  };

  async function runRender(job) {
    S.renderBusy = true;
    $("#render-btn").disabled = true;
    $("#result").hidden = true;
    status(`Rendering ${job.title}…`);
    const j = await trackJob(job, $("#render-job"), (done) => showResult(done.result));
    S.renderBusy = false;
    $("#render-btn").disabled = false;
    if (j.status === "done" && j.result.deleted_source) closeSource(j.result.deleted_source);
    status(j.status === "done" ? `Rendered ${job.title}` : j.status === "error" ? "Render failed" : "");
    if (j.status === "done") toast("Render finished");
    refresh();
  }

  // The original was deleted after rendering: leave only the result on screen.
  function closeSource(name) {
    if (S.source && S.source.name === name) {
      S.source = null;
      S.dur = 0;
      player.pause();
      player.removeAttribute("src");
      player.load();
      resetPreview();
      setTab("video");
      $(".editor-grid").hidden = true;
      $("#render-btn").disabled = true;
      $("#render-btn").textContent = "Original deleted";
    }
    store.set("source", null);
    try { localStorage.removeItem("studio:clip:" + name); } catch { /* ignore */ }
  }

  function showResult(res) {
    const el = $("#result");
    const main = res.files.find((f) => f.format === "1080p") || res.files[0];
    el.innerHTML = `
      <video src="${main.url}" controls autoplay muted loop playsinline></video>
      <div class="result-files">
        ${res.files.map((f) => `<a class="btn" href="${f.url}?download=1">Download ${f.format} · ${mb(f.size)}</a>`).join("")}
        ${res.published || !S.site ? "" : `<button class="btn" data-copy="${main.name}">Copy to ${S.site}</button>`}
        <code>${res.files.map((f) => f.path).join("   ")}</code>
      </div>
      ${res.published ? `<p class="muted">Added to ${S.site}/assets/video/ and set as the homepage video.</p>` : ""}`;
    el.hidden = false;
  }

  async function copyToSite(file, overwrite = false) {
    try {
      const r = await api("/api/copy-to-site", { render: file, overwrite });
      toast(`Copied to ${r.path}`);
    } catch (e) {
      if (e.status === 409 && confirm(`${e.message}. Replace it?`)) return copyToSite(file, true);
      if (e.status !== 409) toast(e.message, true);
    }
  }

  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-copy]");
    if (b) copyToSite(b.dataset.copy);
  });

  function renderRenders(list) {
    $("#renders-card").hidden = !list.length;
    $("#renders").innerHTML = list.map((r) => `
      <div class="render-item">
        <video src="${r.url}#t=0.8" muted loop playsinline preload="metadata"></video>
        <div class="meta">
          <div class="name" title="${r.name}">${r.name}</div>
          <div class="row muted">${fmt(r.duration || 0, 1)} · ${mb(r.size)}</div>
          <div class="row"><a class="link" href="${r.url}?download=1">Download</a>${S.site ? `<button class="link" data-copy="${r.name}">Copy to ${S.site}</button>` : ""}</div>
        </div>
      </div>`).join("");
    $$("#renders video").forEach((v) => {
      v.addEventListener("mouseenter", () => v.play().catch(() => {}));
      v.addEventListener("mouseleave", () => v.pause());
    });
  }

  // ---------------------------------------------------------------- boot
  async function refresh() {
    const s = await api("/api/state");
    S.site = s.site;
    $("#publish-row").hidden = !S.site;
    if (S.site) $("#publish-note").textContent = `Saves to ${S.site}/assets/video/ and updates its index.html`;
    fillSources(s.sources);
    renderRenders(s.renders);
    return s;
  }

  (async () => {
    let s;
    try {
      s = await refresh();
    } catch (e) {
      status("Can't reach the studio server. Is ./studio running?");
      return;
    }
    S.look = s.look;
    buildLook();
    const last = store.get("source", null);
    if (last && s.sources.some((x) => x.name === last)) openSource(last, false);
    const running = s.jobs.filter((j) => j.status === "running");
    const r = running.find((j) => j.kind === "render");
    const d = running.find((j) => j.kind === "download" || j.kind === "import");
    if (r) { $("#editor").hidden = !S.source; runRender(r); }
    if (d) trackJob(d, $("#dl-job"), async (done) => { await refresh(); openSource(done.result.source, true); });
  })();
})();
