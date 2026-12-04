// Web Port: make the StreamingAssets data files readable with System.IO.
//
// Unity WebGL sets Application.streamingAssetsPath to an http:// URL and serves those files over HTTP,
// so every File.ReadAllText / File.Exists / Directory.GetFiles under it throws
// "Could not find a part of the path /http:/host/StreamingAssets/...". This script downloads the small
// data files (JSON/TXT/CSV - listed in StreamingAssets/port-fs-index.json) before Unity's main() runs
// and writes them into the WebGL file system at the exact path the game computes from
// Application.streamingAssetsPath, so synchronous reads and directory scans both work.
//
// It is started from the loader's preRun (see webport_split.py) because the game touches these files
// while it initialises, before the first scene loads. A run dependency keeps main() waiting until the
// files are in place, the same way Unity's own .data loader works.
(function () {
  var DEPENDENCY = 'webPortStreamingAssets';
  var WORKERS = 6;

  function fsRootFor(url) {
    // "http://localhost:3000/StreamingAssets" -> "/http:/localhost:3000/StreamingAssets"
    return ('/' + url).replace(/\/{2,}/g, '/').replace(/\/$/, '');
  }

  function ensureDirs(module, dirPath) {
    var segments = dirPath.split('/');
    var parent = '/';
    for (var i = 0; i < segments.length; i++) {
      var name = segments[i];
      if (!name) {
        continue;
      }
      try {
        module.FS_createPath(parent, name, true, true);
      } catch (e) {
        // already present
      }
      parent = parent === '/' ? '/' + name : parent + '/' + name;
    }
    return parent;
  }

  function writeFile(module, root, relativePath, bytes) {
    var slash = relativePath.lastIndexOf('/');
    var dir = slash < 0 ? '' : relativePath.substring(0, slash);
    var name = relativePath.substring(slash + 1);
    try {
      var parent = dir ? ensureDirs(module, root + '/' + dir) : ensureDirs(module, root);
      module.FS_createDataFile(parent, name, bytes, true, true, true);
    } catch (e) {
      console.warn('[Web Port] could not mirror StreamingAssets/' + relativePath + ': ' + e);
    }
  }

  window.webPortMirrorStreamingAssets = function (module) {
    var base = module.streamingAssetsUrl;
    var roots = [fsRootFor(base)];
    if (roots[0] !== '/StreamingAssets') {
      roots.push('/StreamingAssets');
    }

    if (module.addRunDependency) {
      module.addRunDependency(DEPENDENCY);
    }
    var finished = false;
    function release() {
      if (finished) {
        return;
      }
      finished = true;
      if (module.removeRunDependency) {
        module.removeRunDependency(DEPENDENCY);
      }
    }

    if (!base || !module.FS_createDataFile) {
      console.warn('[Web Port] streaming asset mirror unavailable - the game will not see StreamingAssets files.');
      release();
      return Promise.resolve();
    }

    var indexUrl = base + '/port-fs-index.json';
    var started = performance.now();
    var written = 0;
    var failed = 0;

    return fetch(indexUrl, { cache: 'no-cache' }).then(function (response) {
      if (!response.ok) {
        throw new Error('HTTP ' + response.status + ' for ' + indexUrl);
      }
      return response.json();
    }).then(function (index) {
      var files = (index && index.files) || [];
      var queue = files.slice();
      function next() {
        var entry = queue.shift();
        if (!entry) {
          return Promise.resolve();
        }
        var rel = typeof entry === 'string' ? entry : entry.path;
        return fetch(base + '/' + encodeURI(rel), { cache: 'no-cache' }).then(function (response) {
          if (!response.ok) {
            throw new Error('HTTP ' + response.status);
          }
          return response.arrayBuffer();
        }).then(function (buffer) {
          var bytes = new Uint8Array(buffer);
          for (var r = 0; r < roots.length; r++) {
            writeFile(module, roots[r], rel, bytes);
          }
          written++;
        }).catch(function (error) {
          failed++;
          console.warn('[Web Port] could not download StreamingAssets/' + rel + ': ' + error);
        }).then(next);
      }
      var workers = [];
      for (var i = 0; i < WORKERS; i++) {
        workers.push(next());
      }
      return Promise.all(workers).then(function () {
        var seconds = ((performance.now() - started) / 1000).toFixed(1);
        console.log('[Web Port] StreamingAssets data files ready: ' + written + '/' + files.length +
                    ' in ' + seconds + 's' + (failed ? ' (' + failed + ' failed)' : '') +
                    ' -> ' + roots[0]);
      });
    }).catch(function (error) {
      console.warn('[Web Port] streaming asset mirror failed: ' + error);
    }).then(release, release);
  };
})();
