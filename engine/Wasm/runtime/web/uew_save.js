// The save folder lives in IndexedDB so progress and settings survive reloads.
(() => {
  if (typeof ENVIRONMENT_IS_PTHREAD != "undefined" && ENVIRONMENT_IS_PTHREAD) return;   // page-side only; worker threads skip it
  const dir = Module.uewSave;
  if (!dir) return;
  let busy = false;
  const flush = () => {
    if (busy) return;
    busy = true;
    FS.syncfs(false, e => { busy = false; if (e) err(`[save] ${e}`); });
  };
  Module.preRun = [].concat(Module.preRun || []);
  Module.preRun.push(() => {
    FS.mkdirTree(dir);
    FS.mount(IDBFS, {}, dir);
    addRunDependency("uew-save");
    FS.syncfs(true, e => {
      if (e) err(`[save] ${e}`);
      // tests: window.uewSeedFiles = { "path/under/the/save/folder": base64 } puts files in place before the game starts
      const seed = typeof window !== "undefined" && window.uewSeedFiles;
      if (seed) for (const [rel, b64] of Object.entries(seed)) {
        const p = dir + "/" + rel, bin = atob(b64), a = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) a[i] = bin.charCodeAt(i);
        FS.mkdirTree(p.slice(0, p.lastIndexOf("/")));
        FS.writeFile(p, a);
      }
      // graphics preset by device (UE3 games): ?quality=low|medium|high or localStorage "uewQuality" pick one by hand;
      // otherwise school Chromebooks, phones and small machines get low. Written when the pick changes or is missing,
      // so what the player sets in the game's own menu stays until then
      const tiers = Module.uewTiers || {};
      if (Object.keys(tiers).length) {
        let tier = new URLSearchParams(location.search).get("quality");
        try { tier = tier || localStorage.getItem("uewQuality"); } catch (_) {}
        if (!tiers[tier]) {
          const cores = navigator.hardwareConcurrency || 4, mem = navigator.deviceMemory || 8, ua = navigator.userAgent || "";
          tier = /CrOS|Android|iPhone|iPad|Mobile/.test(ua) || cores <= 4 || mem <= 4 ? "low" : cores <= 8 || mem < 8 ? "medium" : "high";
        }
        const files = tiers[tier] || {}, mark = dir + "/.uewasm-quality";
        // the preset's name and a hash of its text: a build with different settings for the same preset installs them again
        let h = 2166136261;
        const all = JSON.stringify(files);
        for (let i = 0; i < all.length; i++) h = Math.imul(h ^ all.charCodeAt(i), 16777619);
        const stamp = tier + ":" + (h >>> 0).toString(16);
        let prev = "";
        try { prev = FS.readFile(mark, { encoding: "utf8" }); } catch (_) {}
        const missing = Object.keys(files).some(rel => { try { FS.stat(dir + "/" + rel); return false; } catch (_) { return true; } });
        if (prev !== stamp || missing) {
          for (const [rel, text] of Object.entries(files)) {
            const p = dir + "/" + rel;
            FS.mkdirTree(p.slice(0, p.lastIndexOf("/")));
            FS.writeFile(p, text);
          }
          FS.writeFile(mark, stamp);
        }
        Module.uewQuality = tier;
        out(`[unitykit] graphics preset: ${tier}${prev === stamp && !missing ? "" : " (applied)"}`);
      }
      // UE3: Rocket League's "High Quality" / "Quality" render detail draws team colours wrong through the D3D9 path (orange
      // comes out neon green), so the player's own settings file is put back to Performance detail on each start
      // (?hq=1 skips this, to test)
      if (Object.keys(tiers).length && !new URLSearchParams(location.search).has("hq")) {
        const force = Module.uewForceSettings || { bAllowHighQualityMaterials: "False", DetailMode: "0" };
        const walk = (d, depth) => {
          let names = [];
          try { names = FS.readdir(d); } catch (_) { return; }
          for (const n of names) {
            if (n === "." || n === "..") continue;
            const p = d + "/" + n;
            let st;
            try { st = FS.stat(p); } catch (_) { continue; }
            if (FS.isDir(st.mode)) { if (depth < 10) walk(p, depth + 1); continue; }
            if (!/SystemSettings\.ini$/i.test(n) || /^Default/i.test(n)) continue;
            let text;
            try { text = FS.readFile(p, { encoding: "utf8" }); } catch (_) { continue; }
            const lines = text.split(/\r?\n/);
            let inSec = false, changed = false;
            const seen = new Set();
            let secEnd = -1;
            for (let i = 0; i < lines.length; i++) {
              const l = lines[i].trim();
              if (l.startsWith("[")) { if (inSec) { secEnd = i; inSec = false; } if (l.toLowerCase() === "[systemsettings]") inSec = true; continue; }
              if (!inSec) continue;
              const m = /^([A-Za-z_]\w*)\s*=(.*)$/.exec(l);
              if (m && Object.prototype.hasOwnProperty.call(force, m[1])) {
                seen.add(m[1]);
                if (m[2].trim() !== force[m[1]]) { lines[i] = m[1] + "=" + force[m[1]]; changed = true; }
              }
            }
            const add = Object.keys(force).filter(k => !seen.has(k)).map(k => k + "=" + force[k]);
            if (add.length && (secEnd >= 0 || inSec)) { lines.splice(secEnd >= 0 ? secEnd : lines.length, 0, ...add); changed = true; }
            if (changed) { FS.writeFile(p, lines.join("\r\n")); out(`[unitykit] ${n}: render detail set to Performance`); }
          }
        };
        walk(dir, 0);
      }
      // settings the build asks for (Unreal quality, say): a marked block put back at the end of the file on each start.
      // A repeated key's last value wins, so it outranks what the game saved there itself
      for (const [rel, text] of Object.entries(Module.uewSeed || {})) {
        const p = dir + "/" + rel, b = "; UnityWasm begin\n", e = "; UnityWasm end\n";
        let old = "";
        try { old = FS.readFile(p, { encoding: "utf8" }).replace(/\r\n/g, "\n"); } catch (_) {}
        const i = old.indexOf(b), j = old.indexOf(e);
        if (i >= 0 && j > i) old = old.slice(0, i) + old.slice(j + e.length);
        FS.mkdirTree(p.slice(0, p.lastIndexOf("/")));
        FS.writeFile(p, old + (old && !old.endsWith("\n") ? "\n" : "") + b + text + e);
      }
      removeRunDependency("uew-save");
      setInterval(flush, 5000);
      addEventListener("pagehide", flush);
      addEventListener("visibilitychange", () => { if (document.visibilityState == "hidden") flush(); });
    });
  });
})();
