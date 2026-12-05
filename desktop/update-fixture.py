"""Serve a signed Desktop test package over loopback, with optional download faults."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import time


ARCHIVE = "AnalitikWorkspace-win-x64.zip"
ASSETS = ("manifest.json", "manifest.sig", ARCHIVE)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("tag", help="Release tag, for example v91.0.2")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--chunk-delay", type=float, default=0)
    parser.add_argument("--fault", choices=("disconnect", "archive", "signature", "unknown-size"))
    args = parser.parse_args()
    origin = f"http://127.0.0.1:{args.port}"
    prefix = f"/releases/download/{args.tag}/"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/releases/latest":
                payload = json.dumps({"tag_name": args.tag, "draft": False, "prerelease": False,
                                      "assets": [{"name": name, "browser_download_url": origin + prefix + name}
                                                 for name in ASSETS]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path not in {prefix + name for name in ASSETS}:
                self.send_error(404)
                return
            name = self.path.removeprefix(prefix)
            source = args.package / name
            is_archive = name == ARCHIVE
            self.send_response(200)
            if not (is_archive and args.fault == "unknown-size"):
                self.send_header("Content-Length", str(source.stat().st_size))
            self.end_headers()
            with source.open("rb") as file:
                first = True
                while chunk := file.read(256 * 1024):
                    if first and ((is_archive and args.fault == "archive") or
                                  (name == "manifest.sig" and args.fault == "signature")):
                        chunk = bytes([chunk[0] ^ 1]) + chunk[1:]
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    if is_archive and args.fault == "disconnect":
                        return
                    if is_archive:
                        time.sleep(args.chunk_delay)
                    first = False

    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(origin + "/releases/latest", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
