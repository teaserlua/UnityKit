import functools
import os
import re
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MIME = {
    ".wasm": "application/wasm", ".js": "text/javascript", ".html": "text/html", ".css": "text/css",
    ".json": "application/json", ".txt": "text/plain", ".png": "image/png", ".ico": "image/x-icon",
}


class Handler(SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, **MIME}

    def end_headers(self):
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Document-Policy", "js-profiling")   # lets the page sample itself (?prof, the debug panel)
        self.send_header("Accept-Ranges", "bytes")
        super().end_headers()

    ranges = True

    def send_head(self):
        m = self.ranges and re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        path = self.translate_path(self.path)
        if not m or not os.path.isfile(path):
            return super().send_head()
        size = os.path.getsize(path)
        start = int(m.group(1))
        end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
        if start > end:
            self.send_error(416)
            return None
        f = open(path, "rb")
        f.seek(start)
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self._left = end - start + 1
        return f

    def copyfile(self, src, dst):
        left = getattr(self, "_left", None)
        if left is None:
            return super().copyfile(src, dst)
        self._left = None
        while left:
            b = src.read(min(left, 1 << 20))
            if not b:
                break
            dst.write(b)
            left -= len(b)

    def do_POST(self):
        """UnityWasm: /__log takes the page's log lines (?logpost=1) and appends them to session.log beside the build,
        so a page that stops responding still leaves its log behind"""
        p = self.path.split("?")[0]
        if p in ("/__shaderpack", "/__bootplan"):
            # UnityWasm dev server: a page opened with ?record=1 saves the shaders/pipelines the game compiled
            # (shaderpack.json, uew_warm.js) and the file blocks it read in order (bootplan.txt, uew_files.js) beside
            # index.html, so the published build compiles and downloads them up front
            n = int(self.headers.get("Content-Length", "0") or 0)
            data = self.rfile.read(min(n, 256 << 20))
            out = Path(self.directory) / ("shaderpack.json" if p == "/__shaderpack" else "bootplan.txt")
            tmp = out.with_name(out.name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(out)
            self.send_response(204)
            self.end_headers()
            return
        m = re.fullmatch(r"/__dump/([A-Za-z0-9_.-]{1,80})", p)
        if m:
            # UnityWasm dev server: the page saves a file beside the build (e.g. the decrypted IL2CPP metadata it
            # finds in the game's memory) into <build>/dumps/
            n = int(self.headers.get("Content-Length", "0") or 0)
            d = Path(self.directory).parent / "dumps"
            d.mkdir(exist_ok=True)
            with open(d / m.group(1), "wb") as f:
                left = n
                while left:
                    b = self.rfile.read(min(left, 8 << 20))
                    if not b:
                        break
                    f.write(b)
                    left -= len(b)
            self.send_response(204)
            self.end_headers()
            return
        if p != "/__log":
            self.send_error(404)
            return
        n = int(self.headers.get("Content-Length", "0") or 0)
        data = self.rfile.read(min(n, 8 << 20))
        with open(Path(self.directory).parent / "session.log", "ab") as f:
            f.write(data if data.endswith(b"\n") else data + b"\n")
        self.send_response(204)
        self.end_headers()

    def log_message(self, fmt, *args):
        if self.server.verbose:
            super().log_message(fmt, *args)


def make_server(root, port=8080, verbose=False):
    handler = functools.partial(Handler, directory=str(Path(root).resolve()))
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    srv.verbose = verbose
    srv.daemon_threads = True
    return srv


def serve(root, port=8080):
    srv = make_server(root, port, verbose=True)
    print(f"Serving {root} at http://localhost:{srv.server_port}/  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def background(root, port=0):
    srv = make_server(root, port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
