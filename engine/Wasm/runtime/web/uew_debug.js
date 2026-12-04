// Debug panel: \ or Insert shows it. Live numbers, switches that apply on reload, and tools that save a log, dump the
// green threads or capture a frame to a file.
(() => {
  if (typeof ENVIRONMENT_IS_PTHREAD != "undefined" && ENVIRONMENT_IS_PTHREAD) return;   // page-side only; worker threads skip it
  if (typeof window === "undefined" || typeof document === "undefined") return;
  const q = new URLSearchParams(location.search);
  if (q.get("capture") === "1") window.uewCaptureFrame = 1 << 30;

  // every console line, so the whole session can be saved even when the console drops or truncates it
  const lines = [];
  window.uwLog = lines;   // the whole session log, reachable from the browser console
  // a trap in the game's code ends its green thread as a rejected promise, which the console shows once and drops
  addEventListener("unhandledrejection", e => {
    const r = e.reason;
    console.error("[uncaught] " + (r && r.stack ? r.stack.split("\n").slice(0, 12).join(" | ") : String(r)));
  });
  const keep = (args) => {
    lines.push(`${(performance.now() / 1000).toFixed(1)} ${Array.from(args).map(a => typeof a === "string" ? a : String(a)).join(" ")}`);
    if (lines.length > 200000) lines.splice(0, 50000);
  };
  // ?logpost=1: every line also goes to the local server (unitywasm serve writes session.log), queued by the browser at
  // once, so it arrives even when the page stops responding afterwards
  const post = q.get("logpost") === "1" && navigator.sendBeacon ? l => navigator.sendBeacon("/__log", l) : null;
  for (const k of ["log", "warn", "error"]) {
    const orig = console[k].bind(console);
    console[k] = (...a) => { keep(a); if (post) post(lines[lines.length - 1]); orig(...a); };
  }

  const save = (name, text, type) => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type }));
    a.download = name;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  };
  const stamp = () => new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);

  const SWITCHES = [
    ["swvideo", "Software video decoding"],
    ["syncshaders", "Compile shaders when first drawn"],
    ["skipshaders", "Drop draws while shaders compile (can lose effects)"],
    ["syncreadback", "Wait for every GPU readback"],
    ["noresolve", "Skip ResolveSubresource"],
    ["capture", "Enable frame capture"],
    ["monolog", "Unity Mono: log assembly loading"],
    ["monojit", "Unity Mono: keep the JIT (slow, for comparison)"],
    ["memdebug", "Log big memory reservations"],
    ["tracering", "Keep the last system calls for crash reports"],
  ];

  let panel = null, timer = 0;

  // UE developer console: the runtime attaches UE's own console to the game viewport once the engine is up, so it retries
  // until then. The result line comes from the runtime log.
  const conAuto = () => { try { return localStorage.getItem("uewConsole") === "1"; } catch (e) { return false; } };
  let conTimer = 0;
  const console_on = (say) => {
    if (conTimer) return;
    let tries = 0;
    const go = () => {
      if (!window.Module || !Module._uew_ue_console) return;
      const ok = Module._uew_ue_console();
      const last = lines.filter(l => l.includes("[ue console]")).pop() || "";
      say && say(last.replace(/.*\[ue console\] /, "UE console: "));
      if (ok || ++tries > 60) { clearInterval(conTimer); conTimer = 0; }
    };
    conTimer = setInterval(go, 3000);
    go();
  };
  // after a reload the panel may never be opened: start it from here when asked to
  const css = `#uewdbg{position:fixed;right:12px;top:12px;z-index:10;width:380px;max-height:calc(100% - 24px);display:flex;flex-direction:column;
    background:#0b0b0c;color:#d4d4d8;border:1px solid #2a2a2e;border-radius:8px;box-shadow:0 12px 32px #000a;
    font:12px/1.45 "Segoe UI",system-ui,sans-serif;overflow:hidden}
    #uewdbg .hd{display:flex;align-items:center;gap:8px;padding:10px 12px;border-bottom:1px solid #1f1f23;background:#111113}
    #uewdbg .hd b{font:600 13px "Segoe UI",system-ui,sans-serif;color:#f4f4f5;letter-spacing:.2px}
    #uewdbg .hd .tag{font:10px ui-monospace,Consolas,monospace;color:#71717a;border:1px solid #2a2a2e;border-radius:4px;padding:0 5px}
    #uewdbg .hd .x{margin-left:auto;color:#71717a;font-size:11px}
    #uewdbg .tabs{display:flex;border-bottom:1px solid #1f1f23;background:#0f0f11}
    #uewdbg .tabs button{flex:1;background:none;border:0;border-bottom:2px solid transparent;color:#8b8b93;padding:8px 0;
      font:500 12px "Segoe UI",system-ui,sans-serif;cursor:pointer;margin:0;border-radius:0}
    #uewdbg .tabs button:hover{color:#d4d4d8;background:#151518}
    #uewdbg .tabs button.on{color:#f4f4f5;border-bottom-color:#a1a1aa}
    #uewdbg .pg{display:none;padding:10px 12px;overflow:auto}#uewdbg .pg.on{display:block}
    #uewdbg h4{margin:10px 0 6px;font:600 10px "Segoe UI",system-ui,sans-serif;color:#71717a;text-transform:uppercase;letter-spacing:.8px}
    #uewdbg h4:first-child{margin-top:0}
    #uewdbg .btn{font:12px "Segoe UI",system-ui,sans-serif;margin:0 6px 6px 0;padding:5px 10px;background:#18181b;color:#e4e4e7;
      border:1px solid #2e2e33;border-radius:5px;cursor:pointer}
    #uewdbg .btn:hover{background:#232327;border-color:#3f3f46}#uewdbg .btn.on{background:#3f3f46;border-color:#52525b}
    #uewdbg label{display:flex;align-items:center;gap:8px;margin:4px 0;cursor:pointer;color:#c4c4cc}
    #uewdbg input[type=checkbox]{accent-color:#a1a1aa}
    #uewdbg pre{white-space:pre-wrap;margin:0;color:#a1a1aa;font:11px/1.5 ui-monospace,Consolas,monospace}
    #uewdbg .card{background:#111113;border:1px solid #1f1f23;border-radius:6px;padding:8px 10px;margin-bottom:8px}
    #uewdbg .msg{margin-top:6px;color:#a1a1aa;font:11px ui-monospace,Consolas,monospace;min-height:14px}`;

  const build = () => {
    const st = document.createElement("style");
    st.textContent = css;
    document.head.appendChild(st);
    panel = document.createElement("div");
    panel.id = "uewdbg";
    panel.innerHTML = `<div class="hd"><b>UnityKit</b><span class="tag">debug</span><span class="x">\ / Insert</span></div>
      <div class="tabs"><button data-tab="ov" class="on">Overview</button><button data-tab="sw">Switches</button><button data-tab="tl">Tools</button><button data-tab="sv">Saves</button></div>
      <div class="pg on" data-pg="ov">
        <h4>Live</h4><div class="card"><pre id="uewdbg-live">…</pre></div>
        <h4>Game speed</h4>${[1, 2, 4, 8].map(v => `<button class="btn" data-speed="${v}">${v}x</button>`).join("")}
        <h4>Recent hitches</h4><div class="card"><pre id="uewdbg-hitch"></pre></div></div>
      <div class="pg" data-pg="sw"><h4>Apply on reload</h4>
        ${SWITCHES.map(([k, t]) => `<label><input type="checkbox" data-k="${k}" ${q.get(k) === "1" ? "checked" : ""}> ${t}</label>`).join("")}
        <div style="margin-top:8px"><button class="btn" id="uewdbg-reload">Reload with these</button></div></div>
      <div class="pg" data-pg="tl"><h4>Diagnostics</h4>
        <button class="btn" id="uewdbg-log">Save log</button><button class="btn" id="uewdbg-thr">Dump threads</button><button class="btn" id="uewdbg-cap">Capture frame</button></div>
      <div class="pg" data-pg="sv"><h4>Save folder</h4>
        <button class="btn" id="uewdbg-sexp">Export saves</button><button class="btn" id="uewdbg-simp">Import saves</button>
        <input id="uewdbg-sfile" type="file" accept=".json" style="display:none"></div>
      <div class="msg" id="uewdbg-msg" style="padding:0 12px 10px"></div>`;
    for (const t of panel.querySelectorAll(".tabs button")) t.onclick = () => {
      for (const b of panel.querySelectorAll(".tabs button")) b.classList.toggle("on", b === t);
      for (const p of panel.querySelectorAll(".pg")) p.classList.toggle("on", p.dataset.pg === t.dataset.tab);
    };
    document.body.appendChild(panel);
    for (const ev of ["mousedown", "mouseup", "click", "keydown", "keyup", "wheel"]) panel.addEventListener(ev, e => e.stopPropagation());
    const msg = t => { panel.querySelector("#uewdbg-msg").textContent = t; };
    for (const b of panel.querySelectorAll("button[data-speed]")) b.onclick = () => {
      if (!window.Module || !Module._uew_set_speed) return msg("game not running yet");
      Module._uew_set_speed(+b.dataset.speed);
      window.uewSpeed = +b.dataset.speed;
      for (const o of panel.querySelectorAll("button[data-speed]")) o.classList.toggle("on", o === b);
      msg(`game speed ${b.dataset.speed}x`);
    };
    panel.querySelector("#uewdbg-reload").onclick = () => {
      const p = new URLSearchParams(location.search);
      for (const box of panel.querySelectorAll("input[data-k]")) box.checked ? p.set(box.dataset.k, "1") : p.delete(box.dataset.k);
      location.search = p.toString();
    };
    panel.querySelector("#uewdbg-log").onclick = () => { save(`unitykit-log-${stamp()}.txt`, lines.join("\n"), "text/plain"); msg(`saved ${lines.length} lines`); };
    panel.querySelector("#uewdbg-thr").onclick = () => {
      if (!window.Module || !Module._uew_threads) return msg("game not running yet");
      Module._uew_threads();
      msg("thread list written to the log (Save log to keep it)");
    };
    // the whole save folder (game saves and settings) as one JSON file, and back
    panel.querySelector("#uewdbg-sexp").onclick = () => {
      const root = window.Module && Module.uewSave;
      if (!root || typeof FS === "undefined") return msg("no save folder");
      const out = {};
      const walk = d => {
        for (const n of FS.readdir(d)) {
          if (n === "." || n === "..") continue;
          const p = d + "/" + n;
          if (FS.isDir(FS.stat(p).mode)) walk(p);
          else { const b = FS.readFile(p); let s = ""; for (let i = 0; i < b.length; i += 32768) s += String.fromCharCode.apply(null, b.subarray(i, i + 32768)); out[p.slice(root.length + 1)] = btoa(s); }
        }
      };
      walk(root);
      save(`unitykit-saves-${stamp()}.json`, JSON.stringify(out), "application/json");
      msg(`exported ${Object.keys(out).length} files`);
    };
    const pick = panel.querySelector("#uewdbg-sfile");
    panel.querySelector("#uewdbg-simp").onclick = () => pick.click();
    pick.onchange = async () => {
      const f = pick.files[0];
      if (!f) return;
      const root = Module.uewSave, files = JSON.parse(await f.text());
      for (const [rel, b64] of Object.entries(files)) {
        const p = root + "/" + rel, bin = atob(b64), a = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) a[i] = bin.charCodeAt(i);
        FS.mkdirTree(p.slice(0, p.lastIndexOf("/")));
        FS.writeFile(p, a);
      }
      msg(`imported ${Object.keys(files).length} files; reloading`);
      FS.syncfs(false, () => location.reload());
    };
    panel.querySelector("#uewdbg-cap").onclick = () => {
      const g = window.Module && Module.uewg;
      if (!g) return msg("game not running yet");
      if (q.get("capture") !== "1") return msg("tick 'Enable frame capture' and reload first");
      Module.uewgCaptured = null;
      window.uewCaptureFrame = g.frames + 3;
      msg("capturing…");
      const wait = setInterval(() => {
        if (!Module.uewgCaptured) return;
        clearInterval(wait);
        save(`unitykit-frame-${stamp()}.json`, JSON.stringify(Module.uewgCaptured), "application/json");
        msg("frame saved");
      }, 250);
    };
  };

  let lastN = 0, lastT = performance.now();
  const refresh = () => {
    if (!panel || panel.style.display === "none") return;
    const now = performance.now(), n = (window.Module && Module.uewPresents) || 0;
    const fps = (n - lastN) * 1000 / Math.max(1, now - lastT);
    lastN = n; lastT = now;
    const g = window.Module && Module.uewg, V = window.Module && Module.uewVpx;
    const gpu = (lines.find(l => l.includes("[webgpu] GPU:")) || "").replace(/.*GPU: /, "").replace(/;.*/, "") || "?";
    const heap = typeof HEAPU8 !== "undefined" ? (HEAPU8.length / 1048576).toFixed(0) + " MB" : "?";
    panel.querySelector("#uewdbg-live").textContent =
      `fps       ${fps.toFixed(0)}\nframes    ${n}\ngpu       ${gpu}` +
      (g && g.lost ? `\nGPU DEVICE LOST (${g.lost.reason}): reload the page` : "") +
      `\nshaders   ${g ? g.pendingPipes || 0 : 0} compiling, ${g && g.skip ? g.skip.nopipe : 0} draws skipped` +
      `\nspeed     ${window.uewSpeed || 1}x` +
      `\nvideo     ${V ? `hardware, ${V.s.size} open stream(s)` : q.get("swvideo") === "1" ? "software (switch)" : "software"}` +
      `\nmemory    ${heap}`;
    panel.querySelector("#uewdbg-hitch").textContent = lines.filter(l => l.includes("[hitch]") || l.includes("[watchdog]")).slice(-6).join("\n") || "none";
  };

  const toggle = () => {
    if (!panel) build();
    else panel.style.display = panel.style.display === "none" ? "" : "none";
    clearInterval(timer);
    if (panel.style.display !== "none") { refresh(); timer = setInterval(refresh, 500); }
  };
  addEventListener("keydown", e => {
    if (window.Module && Module.uewDebugPanel === false) return;
    if (e.code === "Backslash" || e.code === "Insert") { toggle(); e.preventDefault(); e.stopImmediatePropagation(); }
  }, true);
  addEventListener("keyup", e => { if (window.Module && Module.uewDebugPanel === false) return; if (e.code === "Backslash" || e.code === "Insert") { e.preventDefault(); e.stopImmediatePropagation(); } }, true);
})();
