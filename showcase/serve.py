#!/usr/bin/env python3
"""Lightweight Range-capable static HTTP server for Toco Lab Showcase (enables instant <video> seeking)."""
from __future__ import annotations

import http.server
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


class RangeHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(REPO_ROOT), **kwargs)

    def log_message(self, format, *args):
        try:
            super().log_message(format, *args)
        except OSError:
            pass

    def send_head(self):
        path = self.translate_path(self.path)
        if os.path.isdir(path):
            return super().send_head()
        if not os.path.exists(path):
            self.send_error(404, "File not found")
            return None

        range_hdr = self.headers.get("Range")
        if not range_hdr:
            ctype = self.guess_type(path)
            f = open(path, "rb")
            fs = os.fstat(f.fileno())
            self.send_response(200)
            self.send_header("Content-type", ctype)
            self.send_header("Content-Length", str(fs.st_size))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self._range_remaining = None
            return f

        m = RANGE_RE.match(range_hdr.strip())
        if not m:
            self.send_error(416, "Invalid Range")
            return None

        ctype = self.guess_type(path)
        f = open(path, "rb")
        file_len = os.fstat(f.fileno()).st_size
        start_s, end_s = m.groups()
        if start_s == "":
            suffix = int(end_s)
            start = max(0, file_len - suffix)
            end = file_len - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else file_len - 1
        end = min(end, file_len - 1)
        if start > end or start >= file_len:
            f.close()
            self.send_error(416, "Requested Range Not Satisfiable")
            return None

        length = end - start + 1
        f.seek(start)
        self.send_response(206)
        self.send_header("Content-type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{file_len}")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self._range_remaining = length
        return f

    def copyfile(self, source, outputfile):
        rem = getattr(self, "_range_remaining", None)
        if rem is None:
            return super().copyfile(source, outputfile)
        bufsize = 64 * 1024
        while rem > 0:
            chunk = source.read(min(bufsize, rem))
            if not chunk:
                break
            outputfile.write(chunk)
            rem -= len(chunk)


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8788
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), RangeHTTPRequestHandler)
    print(f"Toco Lab Showcase listening on http://localhost:{port}/showcase/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
