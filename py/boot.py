"""Runs inside the phone's browser (Pyodide). Gives the portal's own server code a way to be called without a network,
and lets it reach the AI service through the browser. The portal logic is the same code as on a computer."""
import email.message
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

sys.path.insert(0, "/app")
os.environ["STATE_DIR"] = "/data/store"
import ai  # noqa: E402
import analysis  # noqa: E402
import server  # noqa: E402

STORE_DIR = "/data/store"
ai.DATA_DIR[0] = "/data"
analysis.connection = ai.connection
BACKUP_MARK = "/data/backup.json"


def backup_info():
    """When he last saved a backup copy off the phone, so the page can nudge him."""
    try:
        with open(BACKUP_MARK, encoding="utf-8") as f:
            return {"newest": json.load(f)["at"], "drives": 1, "expected": 1}
    except (OSError, ValueError, KeyError):
        return {"newest": None, "drives": 0, "expected": 1}


server.backup_info = backup_info
for k, v in (json.loads(os.environ.get("PHONE_TEST_URLS", "{}"))).items():
    ai.URLS[k] = v


class _Resp:
    def __init__(self, text):
        self._b = text.encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def urlopen(req, timeout=None):
    """urllib has no sockets in the browser, so send the request with the browser's own (blocking) XHR from the worker."""
    import js
    x = js.XMLHttpRequest.new()
    try:
        x.open(req.get_method(), req.full_url, False)
        for k, v in req.header_items():
            x.setRequestHeader(k, v)
        x.send(req.data.decode("utf-8") if req.data else None)
    except Exception as e:
        raise urllib.error.URLError(str(e))
    if x.status == 0:
        raise urllib.error.URLError("network")
    if x.status >= 400:
        raise urllib.error.HTTPError(req.full_url, x.status, "error", email.message.Message(), io.BytesIO(str(x.responseText).encode("utf-8")))
    return _Resp(str(x.responseText))


urllib.request.urlopen = urlopen


class Handler(server.Handler):
    """The portal's server, called directly with a method, a path and a body instead of over a socket."""

    def __init__(self, method, path, headers, body):
        self.command, self.path, self.request_version = method, path, "HTTP/1.1"
        self.client_address = ("127.0.0.1", 0)
        self.requestline = "%s %s HTTP/1.1" % (method, path)
        self.headers = email.message.Message()
        for k, v in headers.items():
            self.headers[k] = v
        self.headers["Content-Length"] = str(len(body))
        self.rfile, self.wfile = io.BytesIO(body), io.BytesIO()
        self.close_connection = True

    def do_GET(self):
        if self.path.split("?")[0] == "/ai":
            return self.reply(200, ai.public_state())
        if self.path.split("?")[0] == "/backup.zip":
            return self.send_backup()
        return super().do_GET()

    def do_POST(self):
        if self.headers.get("X-Requested-With") != "records":
            return self.reply(403, {"error": "Forbidden."})
        path = self.path.split("?")[0]
        try:
            if path == "/ai":
                j = self.json_body()
                return None if j is None else self.reply(200, ai.update(j.get("provider"), j.get("model"), j.get("key")))
            if path == "/ai/remove":
                return self.reply(200, ai.remove_key())
            if path == "/ai/test":
                problem = ai.test()
                return self.reply(200, {"ok": problem is None, "message": problem or "Connected. The AI answered."})
            if path == "/backup/mark":
                with open(BACKUP_MARK, "w", encoding="utf-8") as f:
                    json.dump({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, f)
                return self.reply(200, backup_info())
            if path == "/restore":
                return self.restore()
        except ValueError as e:
            return self.reply(400, {"error": str(e)})
        return super().do_POST()

    def send_backup(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            server.get_store()
            tmp = os.path.join(tempfile.mkdtemp(), "records.db")
            src = sqlite3.connect(os.path.join(STORE_DIR, "records.db"))
            dst = sqlite3.connect(tmp)
            src.backup(dst)
            src.close()
            dst.close()
            z.write(tmp, "records.db")
            for root, _, names in os.walk(os.path.join(STORE_DIR, "files")):
                for n in names:
                    full = os.path.join(root, n)
                    z.write(full, os.path.relpath(full, STORE_DIR))
        raw = buf.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Content-Disposition", 'attachment; filename="health-portal-backup.zip"')
        self.end_headers()
        self.wfile.write(raw)

    def restore(self):
        raw = self.body(300 * 1024 * 1024)
        if raw is None:
            return
        try:
            z = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile:
            return self.reply(400, {"error": "That is not a Health Portal backup file."})
        names = z.namelist()
        if "records.db" not in names or any(n.startswith(("/", "\\")) or ".." in n.split("/") or not (n == "records.db" or n.startswith("files/")) for n in names):
            return self.reply(400, {"error": "That is not a Health Portal backup file."})
        stage = tempfile.mkdtemp()
        z.extractall(stage)
        try:
            ok = sqlite3.connect(os.path.join(stage, "records.db")).execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        except sqlite3.DatabaseError:
            ok = False
        if not ok:
            shutil.rmtree(stage, ignore_errors=True)
            return self.reply(400, {"error": "That backup file is damaged, so nothing was changed."})
        shutil.rmtree(STORE_DIR, ignore_errors=True)
        shutil.move(stage, STORE_DIR)
        server.STORE = None
        server.get_store()
        return self.reply(200, {"ok": True})


def handle(method, path, headers_json, body_path):
    """Called from the worker. The body comes in a file and the answer goes out in one, to avoid copying big photos around."""
    body = b""
    if body_path:
        with open(body_path, "rb") as f:
            body = f.read()
        os.remove(body_path)
    h = Handler(method, path, json.loads(headers_json), body)
    try:
        server.get_store()
        if method == "GET":
            h.do_GET()
        else:
            h.do_POST()
    except Exception as e:  # a bug must show up as a message, not a frozen page
        h.wfile = io.BytesIO()
        h._headers_buffer = []
        h.reply(500, {"error": "Something went wrong inside the app: %s" % e})
    raw = h.wfile.getvalue()
    head, _, payload = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    hdrs = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        hdrs[k.strip().lower()] = v.strip()
    with open("/tmp/resp.bin", "wb") as f:
        f.write(payload)
    return json.dumps({"status": status, "headers": hdrs})
