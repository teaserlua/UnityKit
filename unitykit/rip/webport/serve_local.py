# Serves the WebGL build folder for local testing.
#
#   python serve_local.py [folder] [port]
#       (default: the ScamWithYourFriends-Port build folder found by walking up from this script, 3000)
#
# Differences from `python -m http.server` that matter for a Unity WebGL build:
#   - .wasm / .js get the right content types (the loader only uses the streaming
#     instantiation path when the server says application/wasm),
#   - no caching, so a rebuilt file is picked up on refresh,
#   - `Service-Worker-Allowed: /`, so sw.js can claim the whole folder,
#   - binds 127.0.0.1 only: nothing on the network can see it.
import functools
import http.server
import mimetypes
import os
import socketserver
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def find_build_folder():
    """The notes live in Downloads/ScamWithYourFriends-port-notes while the build sits in
    a sibling Downloads/AssetRipper_export_*/ScamWithYourFriends-Port, so walk up the tree and
    look for it instead of assuming a fixed depth."""
    here = HERE
    for _ in range(6):
        direct = os.path.join(here, "ScamWithYourFriends-Port")
        if os.path.isdir(direct):
            return direct
        candidates = []
        if os.path.isdir(here):
            for name in os.listdir(here):
                if not name.startswith("AssetRipper_export_"):
                    continue
                nested = os.path.join(here, name, "ScamWithYourFriends-Port")
                if os.path.isdir(nested):
                    candidates.append(nested)
        if candidates:
            return max(candidates, key=os.path.getmtime)
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    return os.path.join(os.path.dirname(os.path.dirname(HERE)), "ScamWithYourFriends-Port")


DEFAULT_ROOT = find_build_folder()

root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ROOT
port = int(sys.argv[2]) if len(sys.argv) > 2 else 3000

mimetypes.add_type("application/wasm", ".wasm")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/octet-stream", ".unityweb")
mimetypes.add_type("application/json", ".json")


class Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, ".wasm": "application/wasm"}

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Service-Worker-Allowed", "/")
        super().end_headers()

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))
        sys.stderr.flush()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if not os.path.isdir(root):
    sys.exit("no such folder: " + root)
if not os.path.isfile(os.path.join(root, "index.html")):
    sys.exit("no index.html in " + root + " - is that the WebGL build folder?")

print("serving %s on http://localhost:%d" % (root, port), flush=True)
with Server(("127.0.0.1", port), functools.partial(Handler, directory=root)) as httpd:
    httpd.serve_forever()
