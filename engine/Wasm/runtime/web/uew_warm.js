// UnityWasm shader warm-up. Loaded by the page before game.js.
//
// The page asks for the GPU device right away (instead of after the game code has compiled) and, while the code
// downloads and compiles, compiles every shader and pipeline listed in shaderpack.json. The runtime (uew_webgpu.js)
// takes that device and, when the game asks for a shader, layout or pipeline that is already compiled, uses it
// instead of compiling it mid-game (the hitch the first time an effect appears).
//
// ?record=1 builds the pack: everything the game creates is added to it and saved to the server (serve.py --record)
// every few seconds, so playing through the game once fills it.
(() => {
  const q = new URLSearchParams(location.search);
  const W = window.uewWarm = {
    shaders: new Map(),      // WGSL code -> GPUShaderModule
    layouts: new Map(),      // layout JSON -> { pl, bgls }
    pipes: new Map(),        // key -> { p: pipeline | null, wait: Promise }
    total: 0, done: 0, failed: 0,
    recording: q.get("record") === "1",
    pack: { v: 1, shaders: [], layouts: [], pipes: [] },
  };
  const codeIdx = new Map(), layoutIdx = new Map(), pipeSeen = new Set();
  let dirty = false;

  W.key = (kind, layoutText, vs, ps, rest) => kind + "\u0001" + layoutText + "\u0001" + vs + "\u0001" + (ps || "") + "\u0001" + rest;

  // the same device the runtime would ask for (features and limits kept in step with uewg_init)
  W.gpu = (async () => {
    if (!navigator.gpu) return null;
    const adapter = await navigator.gpu.requestAdapter({ powerPreference: "high-performance" });
    if (!adapter) return null;
    const want = ["texture-compression-bc", "texture-compression-bc-sliced-3d", "float32-filterable", "float32-blendable", "rg11b10ufloat-renderable", "depth32float-stencil8",
      "depth-clip-control", "indirect-first-instance", "texture-formats-tier1", "texture-formats-tier2", "texture-component-swizzle", "bgra8unorm-storage", "dual-source-blending"];
    if (window.uewGpuProfile || /[?&]gpuprof=1(&|$)/.test(location.search)) want.push("timestamp-query");
    const features = want.filter(f => adapter.features.has(f));
    const L = adapter.limits, req = {};
    for (const k of ["maxSampledTexturesPerShaderStage", "maxSamplersPerShaderStage", "maxStorageBuffersPerShaderStage", "maxStorageTexturesPerShaderStage",
      "maxUniformBuffersPerShaderStage", "maxBindingsPerBindGroup", "maxInterStageShaderVariables", "maxColorAttachmentBytesPerSample", "maxBufferSize",
      "maxStorageBufferBindingSize", "maxDynamicUniformBuffersPerPipelineLayout", "maxComputeWorkgroupStorageSize", "maxComputeInvocationsPerWorkgroup",
      "maxTextureArrayLayers", "maxTextureDimension2D", "maxVertexAttributes", "maxVertexBuffers", "maxComputeWorkgroupSizeX", "maxComputeWorkgroupSizeY",
      "maxComputeWorkgroupSizeZ", "maxComputeWorkgroupsPerDimension", "maxTextureDimension3D", "maxTextureDimension1D", "maxBindGroups"]) if (k in L) req[k] = L[k];
    try {
      const device = await adapter.requestDevice({ requiredFeatures: features, requiredLimits: req });
      return { adapter, device, features };
    } catch (e) { console.log("[warm] requestDevice failed: " + e.message); return null; }
  })();

  const addShader = (device, code) => {
    let m = W.shaders.get(code);
    if (!m) { m = device.createShaderModule({ code }); m.__code = code; W.shaders.set(code, m); }
    return m;
  };
  const addLayout = (device, text) => {
    let l = W.layouts.get(text);
    if (!l) {
      const bgls = JSON.parse(text).map(entries => device.createBindGroupLayout({ entries }));
      l = { pl: device.createPipelineLayout({ bindGroupLayouts: bgls }), bgls, __text: text };
      W.layouts.set(text, l);
    }
    return l;
  };

  // compile the pack: all shader modules first, then the pipelines on the browser's compile threads, a few at a time
  W.ready = (async () => {
    const gpu = await W.gpu;
    let pack = null;
    try { const r = await fetch("shaderpack.json", { cache: "no-cache" }); if (r.ok) pack = await r.json(); } catch (e) {}
    if (!gpu || !pack || pack.v !== 1) return;
    const { device } = gpu;
    W.pack = pack;
    pack.shaders.forEach((c, i) => codeIdx.set(c, i));
    pack.layouts.forEach((t, i) => layoutIdx.set(t, i));
    W.total = pack.pipes.length;
    const mods = pack.shaders.map(c => addShader(device, c));
    const lays = pack.layouts.map(t => addLayout(device, t));
    const t0 = performance.now();
    let next = 0;
    const one = async () => {
      while (next < pack.pipes.length) {
        const [kind, li, vi, pi, rest] = pack.pipes[next++];
        const k = W.key(kind, pack.layouts[li], pack.shaders[vi], pi >= 0 ? pack.shaders[pi] : "", rest);
        pipeSeen.add(k);
        const e = { p: null };
        try {
          if (kind === "c") {
            e.wait = device.createComputePipelineAsync({ layout: lays[li].pl, compute: { module: mods[vi], entryPoint: "main" } });
          } else {
            const d = JSON.parse(rest);
            e.wait = device.createRenderPipelineAsync({
              layout: lays[li].pl,
              vertex: { module: mods[vi], entryPoint: "main", buffers: d.buffers },
              fragment: pi >= 0 ? { module: mods[pi], entryPoint: "main", targets: d.targets } : undefined,
              primitive: d.primitive, depthStencil: d.depth, multisample: { mask: d.sampleMask >>> 0 },
            });
          }
          W.pipes.set(k, e);
          e.p = await e.wait;
        } catch (err) { W.pipes.delete(k); W.failed++; }
        W.done++;
      }
    };
    await Promise.all(Array.from({ length: 12 }, one));
    console.log(`[warm] ${W.done - W.failed}/${W.total} pipelines (${pack.shaders.length} shaders) compiled in ${((performance.now() - t0) / 1000).toFixed(1)} s`);
  })();

  // recording: the runtime reports each shader, layout and pipeline it creates
  W.noteShader = code => { if (W.recording && !codeIdx.has(code)) { codeIdx.set(code, W.pack.shaders.push(code) - 1); dirty = true; } };
  W.noteLayout = text => { if (W.recording && !layoutIdx.has(text)) { layoutIdx.set(text, W.pack.layouts.push(text) - 1); dirty = true; } };
  W.notePipe = (kind, layoutText, vs, ps, rest) => {
    if (!W.recording) return;
    const k = W.key(kind, layoutText, vs, ps, rest);
    if (pipeSeen.has(k)) return;
    W.noteShader(vs); if (ps) W.noteShader(ps); W.noteLayout(layoutText);
    pipeSeen.add(k);
    W.pack.pipes.push([kind, layoutIdx.get(layoutText), codeIdx.get(vs), ps ? codeIdx.get(ps) : -1, rest]);
    dirty = true;
  };
  if (W.recording) {
    const save = () => {
      if (!dirty) return;
      dirty = false;
      const body = JSON.stringify(W.pack);
      fetch("__shaderpack", { method: "POST", body, keepalive: body.length < 60000 })
        .then(r => console.log(`[warm] saved pack: ${W.pack.pipes.length} pipelines, ${W.pack.shaders.length} shaders (${r.status})`))
        .catch(e => console.log("[warm] save failed: " + e.message));
    };
    setInterval(save, 5000);
    addEventListener("pagehide", save);
    W.save = save;
  }
})();
