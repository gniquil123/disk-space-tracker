import argparse
import ctypes
import json
import mimetypes
import os
import secrets
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from disk_tracker import filesystem as fs
from disk_tracker.scanner import Scanner
from disk_tracker.store import Store


class InstanceLock:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.file = (directory / "app.lock").open("a+b")
        try:
            if self.file.seek(0, os.SEEK_END) == 0:
                self.file.write(b"0")
                self.file.flush()
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.file.close()
            raise RuntimeError("此数据目录已被另一个磁盘空间侦探占用，请在原窗口操作。") from error

    def close(self):
        self.file.close()


class Application:
    def __init__(self, data_dir):
        self.instance_lock = InstanceLock(Path(data_dir))
        try:
            self.store = Store(data_dir)
        except Exception:
            self.instance_lock.close()
            raise
        self.scanner = Scanner(self.store)
        self.token = secrets.token_urlsafe(32)
        self.web_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "web"
        self.drive_list = fs.drives()
        self.server = None
        self.migration_thread = None
        if self.store.pending_migration:
            self.migration_thread = threading.Thread(target=self._migrate, name="store-migrate",
                                                     daemon=True)
            self.migration_thread.start()

    def _migrate(self):
        try:
            self.store.migrate()
        except Exception as error:
            self.store.migration = {"phase": "failed", "processed": 0, "total": 0,
                                    "error": str(error)}

    def state(self):
        return {"drives": self.drive_list,
                "snapshots": self.store.snapshots() if self.store.ready else [],
                "job": self.scanner.state(), "data_dir": str(self.store.data_dir),
                "migration": dict(self.store.migration) if self.store.migration else None}

    def open_location(self, snapshot_id, relative):
        snapshot = self.store.snapshot(snapshot_id)
        self.store.entry(snapshot_id, relative)
        full = os.path.abspath(os.path.join(snapshot["root"], *relative.split("/")))
        if not fs.inside(full, snapshot["root"]):
            raise ValueError("路径超出了扫描目录。")
        if not os.path.exists(fs.native_path(full)):
            raise ValueError("这个路径目前已经不存在，不能在资源管理器中定位。")
        if os.name != "nt":
            raise ValueError("资源管理器定位功能仅适用于 Windows。")
        subprocess.Popen([os.path.join(os.environ["WINDIR"], "explorer.exe"), "/select," + full])
        return {"ok": True}

    def close(self):
        self.scanner.cancel()
        if self.scanner.thread:
            self.scanner.thread.join()
        self.instance_lock.close()


def make_server(app, port=0):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, format, *args):
            pass

        def send_content(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; "
                             "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def json(self, status, payload):
            self.send_content(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                              "application/json; charset=utf-8")

        def trusted(self, authenticated=False):
            expected = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != expected:
                self.json(403, {"error": "请通过程序提供的本机地址访问。"})
                return False
            origin = self.headers.get("Origin")
            if origin and origin != f"http://{expected}":
                self.json(403, {"error": "不接受跨站点请求。"})
                return False
            if authenticated:
                given = self.headers.get("Authorization", "")
                if not secrets.compare_digest(given, "Bearer " + app.token):
                    self.json(401, {"error": "访问令牌无效，请使用启动程序打开的页面。"})
                    return False
            return True

        def do_GET(self):
            url = urlsplit(self.path)
            if not self.trusted(url.path.startswith("/api/")):
                return
            try:
                if url.path == "/api/state":
                    self.json(200, app.state())
                elif url.path == "/api/view":
                    query = parse_qs(url.query, keep_blank_values=True)
                    def value(key, default=""):
                        return query.get(key, [default])[0]
                    before = int(value("before")) if value("before") else None
                    result = app.store.view(int(value("after")), before, mode=value("mode", "folders"),
                                            parent=value("parent"), metric=value("metric", "allocated"),
                                            depth=int(value("depth", "5")), offset=int(value("offset", "0")),
                                            search=value("search"), filter_mode=value("filter", "growth"),
                                            min_delta=int(value("min_delta", "0")))
                    self.json(200, result)
                elif url.path in ("/", "/app.js", "/styles.css"):
                    file = app.web_dir / ("index.html" if url.path == "/" else url.path[1:])
                    content_type = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}[file.suffix]
                    self.send_content(200, file.read_bytes(), content_type + "; charset=utf-8")
                elif url.path == "/favicon.ico":
                    self.send_content(204, b"", "image/x-icon")
                else:
                    self.json(404, {"error": "页面不存在。"})
            except (ValueError, OSError) as error:
                self.json(503 if not app.store.ready else 400, {"error": str(error)})
            except Exception:
                self.json(500, {"error": "读取快照失败，请检查数据目录是否可读及磁盘剩余空间。"})

        def do_POST(self):
            if not self.trusted(True):
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192 or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    raise ValueError("请求必须是有效且不超过 8 KB 的 JSON。")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("请求参数必须是对象。")
                path = urlsplit(self.path).path
                if path == "/api/scans":
                    result = {"id": app.scanner.start(data.get("root"), data.get("label", ""),
                                                     data.get("depth", 7))}
                elif path == "/api/cancel":
                    app.scanner.cancel()
                    result = {"ok": True}
                elif path == "/api/star":
                    result = {"ok": True,
                              "snapshot": app.store.set_starred(int(data["id"]),
                                                                bool(data.get("starred", True)))}
                elif path == "/api/delete":
                    result = app.store.delete_snapshot(int(data["id"]))
                    result["ok"] = True
                elif path == "/api/open":
                    relative = data.get("path", "")
                    if not isinstance(relative, str):
                        raise ValueError("路径必须是字符串。")
                    result = app.open_location(int(data["snapshot"]), relative)
                elif path == "/api/shutdown":
                    if app.scanner.active():
                        self.json(409, {"error": "扫描仍在运行，请先取消扫描并等待停止。"})
                        return
                    self.json(200, {"ok": True})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return
                else:
                    self.json(404, {"error": "接口不存在。"})
                    return
                self.json(200, result)
            except (ValueError, TypeError, KeyError, OSError) as error:
                self.json(503 if not app.store.ready else 400, {"error": str(error)})
            except Exception:
                self.json(500, {"error": "操作失败，请检查数据目录权限及剩余空间。"})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    app.server = server
    return server


def main():
    parser = argparse.ArgumentParser(description="磁盘空间侦探：本地磁盘快照与差异比较")
    default_dir = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    parser.add_argument("--data-dir", type=Path, default=default_dir / "data")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    app = Application(args.data_dir.absolute())
    try:
        server = make_server(app, args.port)
        url = f"http://127.0.0.1:{server.server_port}/#token={app.token}"
        if sys.stdout:
            print(json.dumps({"url": url, "data_dir": str(app.store.data_dir)}, ensure_ascii=True), flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        app.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        if os.name == "nt" and not sys.stderr:
            ctypes.windll.user32.MessageBoxW(None, str(error), "磁盘空间侦探无法启动", 0x10)
        else:
            raise
