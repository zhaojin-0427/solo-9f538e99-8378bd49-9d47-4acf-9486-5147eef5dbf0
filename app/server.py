"""HTTP API for the device tree (DTB v17) management service.

Standard library only.  Mutations are serialized by the store lock; downloads
stream from an open file snapshot taken under the lock, so a board modified or
deleted mid-download does not disturb an in-flight response.
"""

from __future__ import annotations

import json
import os
import resource
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

from .store import Store, StoreError, MAX_UPLOAD

CHUNK = 64 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = "DeviceTreeService/1.0"

    # ---------------------------------------------------------------- helpers

    def _send_json(self, status: int, payload):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status: int, reason: str, detail: str = ""):
        self._send_json(status, {"error": True, "status": status,
                                 "reason": reason, "detail": detail})

    def _store(self) -> Store:
        return self.server.store  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # quiet structured logging
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise StoreError(422, "bad_parameter", "invalid Content-Length")
        if length <= 0:
            raise StoreError(422, "empty_body", "no request body")
        if length > MAX_UPLOAD:
            raise StoreError(413, "payload_too_large",
                             "body exceeds %d bytes" % MAX_UPLOAD)
        return self.rfile.read(length)

    def _read_json(self):
        raw = self._read_body()
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StoreError(422, "bad_json", str(exc))

    # ------------------------------------------------------------- dispatch

    def do_GET(self):
        try:
            self._route("GET")
        except StoreError as exc:
            self._send_error(exc.status, exc.reason, exc.detail)
        except Exception as exc:  # pragma: no cover - defensive
            self._send_error(500, "internal_error", str(exc))

    def do_PUT(self):
        try:
            self._route("PUT")
        except StoreError as exc:
            self._send_error(exc.status, exc.reason, exc.detail)
        except Exception as exc:  # pragma: no cover
            self._send_error(500, "internal_error", str(exc))

    def do_POST(self):
        try:
            self._route("POST")
        except StoreError as exc:
            self._send_error(exc.status, exc.reason, exc.detail)
        except Exception as exc:  # pragma: no cover
            self._send_error(500, "internal_error", str(exc))

    def do_DELETE(self):
        try:
            self._route("DELETE")
        except StoreError as exc:
            self._send_error(exc.status, exc.reason, exc.detail)
        except Exception as exc:  # pragma: no cover
            self._send_error(500, "internal_error", str(exc))

    def _route(self, method: str):
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.split("/") if p != ""]
        qs = parse_qs(parsed.query)
        store = self._store()

        if parts == ["health"] and method == "GET":
            self._send_json(200, {"status": "ok"})
            return
        if parts == ["stats"] and method == "GET":
            self._send_json(200, self._stats())
            return
        if parts == ["volume"] and method == "GET":
            self._send_json(200, store.volume())
            return
        if parts == ["pids"] and method == "GET":
            self._send_json(200, store.pids())
            return
        if parts == ["boards"] and method == "GET":
            self._send_json(200, {"boards": store.list_boards()})
            return

        if len(parts) >= 2 and parts[0] == "boards":
            name = parts[1]
            if len(parts) == 2:
                if method == "GET":
                    self._send_json(200, store.get_board(name))
                elif method == "PUT":
                    self._put_board(store, name)
                elif method == "DELETE":
                    self._send_json(200, store.delete_board(name))
                else:
                    self._send_error(405, "method_not_allowed", method)
                return
            if len(parts) == 3 and parts[2] == "derive":
                if method in ("PUT", "POST"):
                    parent = qs.get("parent", [None])[0]
                    if not parent:
                        raise StoreError(422, "bad_parameter",
                                         "query parameter 'parent' is required")
                    patch = self._read_json()
                    self._send_json(200,
                                    store.derive(name, parent, patch))
                else:
                    self._send_error(405, "method_not_allowed", method)
                return
            if len(parts) == 3 and parts[2] == "dtb" and method == "GET":
                self._stream_dtb(store, name)
                return
            if len(parts) == 3 and parts[2] == "nodes" and method == "GET":
                self._get_node(store, name, qs)
                return

        self._send_error(404, "route_not_found", parsed.path)

    # ------------------------------------------------------------ endpoints

    def _put_board(self, store: Store, name: str):
        body = self._read_body()
        rec = store.register_base(name, body)
        self._send_json(200, rec)

    def _get_node(self, store: Store, name: str, qs):
        if "path" in qs:
            path = qs["path"][0]
            self._send_json(200, store.node_by_path(name, path))
        elif "phandle" in qs:
            raw = qs["phandle"][0]
            try:
                ph = int(raw, 0)
            except ValueError:
                raise StoreError(422, "bad_parameter",
                                 "phandle must be hex/decimal integer")
            self._send_json(200, store.node_by_phandle(name, ph))
        else:
            raise StoreError(422, "bad_parameter",
                             "require ?path=/... or ?phandle=0x...")

    def _stream_dtb(self, store: Store, name: str):
        # Snapshot: open the materialized file under the lock; everything after
        # that runs without the lock and survives concurrent change/delete.
        fh = store.open_dtb(name)
        try:
            size = os.fstat(fh.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.device-tree.dtb")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition",
                             'attachment; filename="%s.dtb"' % name)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                chunk = fh.read(CHUNK)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            fh.close()

    @staticmethod
    def _stats():
        ru = resource.getrusage(resource.RUSAGE_SELF)
        rss_kb = ru.ru_maxrss  # Linux: kilobytes
        try:
            with open("/proc/self/statm", "r") as fh:
                pages = int(fh.read().split()[1])
            current_rss = pages * resource.getpagesize()
        except OSError:
            current_rss = rss_kb * 1024
        return {"rss_max_bytes": rss_kb * 1024,
                "rss_current_bytes": current_rss}


def build_server(data_dir: str, host: str = "0.0.0.0", port: int = 8080):
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.store = Store(data_dir)  # type: ignore[attr-defined]
    return httpd


def main():
    data_dir = os.environ.get("DTS_DATA_DIR", "/data")
    host = os.environ.get("DTS_HOST", "0.0.0.0")
    port = int(os.environ.get("DTS_PORT", "8080"))
    httpd = build_server(data_dir, host, port)
    sys.stderr.write("device-tree service listening on %s:%d data=%s\n"
                     % (host, port, data_dir))
    httpd.serve_forever()


if __name__ == "__main__":
    main()
