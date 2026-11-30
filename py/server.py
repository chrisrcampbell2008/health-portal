#!/usr/bin/env python3
"""Medical records service: keeps documents and the notes about them.

Listens on 127.0.0.1 only. serve.py is the way in. Standard library only.

  GET  /status               document count, size, and any file problems
  GET  /docs?q=&deleted=1    list (search words match title, description, file name, date)
  GET  /docs/<id>            one document with its change log
  GET  /docs/<id>/file       the original file, exactly as it was added
  POST /upload?filename=&doc_date=&title=&description=&origin=   body: the raw file
  POST /notes                {"title", "text", "doc_date", "origin"}
  POST /docs/<id>            {"title", "description", "doc_date", "origin"}
  POST /docs/<id>/delete     hide it (never removes the file)
  POST /docs/<id>/restore
  GET  /meta                 the allowed kinds, body parts and statuses for entries
  GET  /entries?q=&kind=&region=&thread=&deleted=1&analysis=1   the organized history
  GET  /entries/<id>
  GET  /workouts?deleted=1   weightlifting log, newest first; GET /workouts/<id>; GET /exercises
  POST /workouts             {"date", "notes", "rows": [{"exercise", "weight_kg", "reps", "sets"}]}
  POST /workouts/<id>        replace the date, notes and rows; /workouts/<id>/delete and /restore
  GET  /sleep?deleted=1      sleep log, newest first; POST /sleep {"date", "bed_time", "wake_time", "quality", "notes"}
  POST /sleep/<id>           change any of those fields; /sleep/<id>/delete and /restore
  GET  /meals?deleted=1      the diet log, newest first; POST /meals {"date", "meal", "what", "calories", "protein_g"}
  POST /meals/<id>           change any of those fields; /meals/<id>/delete and /restore
  GET  /settings             where the owner is eating (prices and food depend on it); POST /settings {"location", "diet_note", "goal_calories", "goal_protein_g", "goal_sodium_mg"}
  GET  /wellbeing?deleted=1  how each day felt, newest first; POST /wellbeing {"date", "mood", "energy", "stress", "feelings", "note"}
  POST /wellbeing/<id>       change any of those fields; /wellbeing/<id>/delete and /restore
  GET  /fitness/state        when the fitness assessment was written and whether numbers changed since
  POST /fitness/run          write a new fitness assessment now (needs the Claude key)
  GET  /activities?deleted=1 running, heavy bag, shadow boxing and swimming sessions, newest first
  POST /activities           {"kind", "date", "duration_min", "distance_m", "intensity", "rounds", "round_min", "avg_hr", "detail", "notes"}
  POST /activities/<id>      change any of those fields; /activities/<id>/delete and /restore
  GET  /analysis/state       when the analysis was last written, how many items changed since, and whether the
                             Claude key is set up
  POST /analysis/run         ask Claude for a new analysis run (sends entry text, not the original files)
  POST /analysis/mark        {"source"} record that an analysis was written outside the page, so the button resets
  POST /entries              create; POST /entries/<id> edit; /entries/<id>/delete and /restore

Every POST needs the header X-Requested-With: records, so another web page cannot make the
owner's browser write here.
"""
import datetime
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analysis  # noqa: E402
import export  # noqa: E402
import store as vault  # noqa: E402

STATE_DIR = os.environ.get("STATE_DIRECTORY") or os.environ.get("STATE_DIR") or "data"
PORT = int(os.environ.get("PORT", "8140"))
ID_RE = re.compile(r"^[0-9a-f]{32}$")
INLINE = ("image/", "application/pdf", "text/plain")

STORE = None
RUN_LOCK = threading.Lock()


def get_store():
    global STORE
    if STORE is None:
        STORE = vault.Store(STATE_DIR)
    return STORE


class Handler(BaseHTTPRequestHandler):
    server_version = "medical-records"

    def log_message(self, fmt, *args):
        pass  # filenames and search words are private, so access lines are not logged

    def reply(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def body(self, limit):
        try:
            n = int(self.headers.get("Content-Length") or "")
        except ValueError:
            self.reply(411, {"error": "Content-Length is required."})
            return None
        if n > limit:
            self.reply(413, {"error": "That is too large."})
            return None
        data = bytearray()
        while len(data) < n:
            chunk = self.rfile.read(min(1 << 20, n - len(data)))
            if not chunk:
                break
            data += chunk
        return bytes(data)

    def json_body(self):
        raw = self.body(64 * 1024)
        if raw is None:
            return None
        try:
            obj = json.loads(raw or b"{}")
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        self.reply(400, {"error": "Bad request."})
        return None

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        parts = [p for p in url.path.split("/") if p]
        st = get_store()
        if parts == ["status"]:
            info = st.counts()
            info["problems"] = st.verify()
            info["backup"] = backup_info()
            return self.reply(200, info)
        if parts == ["export.xlsx"]:
            raw = export.build(st)
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Disposition", 'attachment; filename="health-portal-%s.xlsx"' % datetime.date.today().isoformat())
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)
            return
        if parts == ["meta"]:
            return self.reply(200, {"kinds": list(vault.KINDS), "regions": list(vault.REGIONS),
                                    "statuses": list(vault.STATUSES), "bases": list(vault.BASES),
                                    "feelings": list(vault.Store.FEELINGS)})
        if parts == ["analysis", "state"]:
            info = st.analysis_state()
            info["ready"] = analysis.connection() is not None
            info["running"] = RUN_LOCK.locked()
            return self.reply(200, info)
        if parts == ["workouts"]:
            return self.reply(200, {"workouts": st.list_workouts((q.get("deleted") or ["0"])[0] == "1")})
        if parts == ["sleep"]:
            return self.reply(200, {"sleep": st.list_sleep((q.get("deleted") or ["0"])[0] == "1")})
        if parts == ["settings"]:
            return self.reply(200, st.get_settings())
        if parts == ["wellbeing"]:
            return self.reply(200, {"wellbeing": st.list_wellbeing((q.get("deleted") or ["0"])[0] == "1")})
        if parts == ["meals"]:
            return self.reply(200, {"meals": st.list_meals((q.get("deleted") or ["0"])[0] == "1")})
        if parts == ["fitness", "state"]:
            info = st.fitness_state()
            info["ready"] = analysis.connection() is not None
            info["running"] = RUN_LOCK.locked()
            info["delay_seconds"] = analysis.FITNESS_DELAY
            return self.reply(200, info)
        if parts == ["activities"]:
            return self.reply(200, {"activities": st.list_activities((q.get("deleted") or ["0"])[0] == "1")})
        if parts == ["exercises"]:
            return self.reply(200, {"exercises": st.exercise_names()})
        if len(parts) == 2 and parts[0] == "workouts" and ID_RE.match(parts[1]):
            w = st.get_workout(parts[1])
            return self.reply(200, w) if w else self.reply(404, {"error": "Not found."})
        if parts == ["entries"]:
            one = lambda k: (q.get(k) or [""])[0]  # noqa: E731
            return self.reply(200, {"entries": st.list_entries(one("q"), one("kind") or None, one("region") or None,
                                                               one("thread") or None, one("deleted") == "1",
                                                               one("analysis") == "1")})
        if len(parts) == 2 and parts[0] == "entries" and ID_RE.match(parts[1]):
            e = st.get_entry(parts[1])
            return self.reply(200, e) if e else self.reply(404, {"error": "Not found."})
        if parts == ["docs"]:
            docs = st.list((q.get("q") or [""])[0], (q.get("deleted") or ["0"])[0] == "1")
            return self.reply(200, {"docs": docs})
        if len(parts) >= 2 and parts[0] == "docs" and ID_RE.match(parts[1]):
            if len(parts) == 2:
                doc = st.get(parts[1])
                return self.reply(200, doc) if doc else self.reply(404, {"error": "Not found."})
            if parts[2:] == ["file"]:
                return self.send_file(st, parts[1])
        self.reply(404, {"error": "Not found."})

    def send_file(self, st, doc_id):
        found = st.file_for(doc_id)
        if not found or not os.path.exists(found[0]):
            return self.reply(404, {"error": "Not found."})
        path, mime, filename = found
        size = os.path.getsize(path)
        disposition = "inline" if mime.startswith(INLINE) else "attachment"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", "%s; filename*=UTF-8''%s" % (disposition, urllib.parse.quote(filename)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "sandbox")  # an uploaded file can never run as a page
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def do_POST(self):
        if self.headers.get("X-Requested-With") != "records":
            return self.reply(403, {"error": "Forbidden."})
        url = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        parts = [p for p in url.path.split("/") if p]
        st = get_store()
        try:
            if parts == ["upload"]:
                data = self.body(vault.MAX_BYTES + 1024)
                if data is None:
                    return
                doc, dup = st.add_file(data, q.get("filename", ""), q.get("doc_date"), q.get("description", ""),
                                       q.get("title", ""), q.get("origin", "record"))
                return self.reply(200, {"doc": doc, "duplicate": dup})
            if parts == ["notes"]:
                j = self.json_body()
                if j is None:
                    return
                doc, dup = st.add_note(j.get("title", ""), j.get("text", ""), j.get("doc_date"),
                                       j.get("origin", "self-reported"))
                return self.reply(200, {"doc": doc, "duplicate": dup})
            if parts == ["workouts"]:
                j = self.json_body()
                if j is None:
                    return
                return self.reply(200, st.add_workout(j.get("date"), j.get("rows"), j.get("notes", "")))
            if len(parts) >= 2 and parts[0] == "workouts" and ID_RE.match(parts[1]):
                if len(parts) == 2:
                    j = self.json_body()
                    if j is None:
                        return
                    w = st.update_workout(parts[1], j.get("date"), j.get("rows"), j.get("notes"))
                elif parts[2:] == ["delete"]:
                    w = st.set_workout_deleted(parts[1], vault._now())
                elif parts[2:] == ["restore"]:
                    w = st.set_workout_deleted(parts[1], None)
                else:
                    return self.reply(404, {"error": "Not found."})
                return self.reply(200, w) if w else self.reply(404, {"error": "Not found."})
            if parts == ["activities"]:
                j = self.json_body()
                if j is None:
                    return
                return self.reply(200, st.add_activity(**{k: j.get(k) for k in st.ACTIVITY_FIELDS}))
            if len(parts) >= 2 and parts[0] == "activities" and ID_RE.match(parts[1]):
                if len(parts) == 2:
                    j = self.json_body()
                    if j is None:
                        return
                    a = st.update_activity(parts[1], **{k: j[k] for k in st.ACTIVITY_FIELDS if k in j})
                elif parts[2:] == ["delete"]:
                    a = st.set_activity_deleted(parts[1], vault._now())
                elif parts[2:] == ["restore"]:
                    a = st.set_activity_deleted(parts[1], None)
                else:
                    return self.reply(404, {"error": "Not found."})
                return self.reply(200, a) if a else self.reply(404, {"error": "Not found."})
            if len(parts) == 3 and parts[0] == "docs" and ID_RE.match(parts[1]) and parts[2] == "read":
                conn = analysis.connection()
                if not conn:
                    return self.reply(400, {"error": "Add your AI key in the Help tab first."})
                if not RUN_LOCK.acquire(blocking=False):
                    return self.reply(409, {"error": "The AI is busy with something else. Try again in a minute."})
                try:
                    return self.reply(200, analysis.read_document(st, parts[1], *conn))
                except LookupError:
                    return self.reply(404, {"error": "Not found."})
                except analysis.AnalysisError as e:
                    return self.reply(502, {"error": str(e)})
                finally:
                    RUN_LOCK.release()
            if parts == ["analysis", "mark"]:
                j = self.json_body()
                if j is None:
                    return
                st.record_run(str(j.get("source") or "written outside the page"), "ok", "", int(j.get("items") or 0))
                return self.reply(200, st.analysis_state())
            if parts == ["analysis", "run"]:
                conn = analysis.connection()
                if not conn:
                    return self.reply(400, {"error": "Add your AI key in the Help tab first."})
                if not RUN_LOCK.acquire(blocking=False):
                    return self.reply(409, {"error": "An analysis is already running."})
                try:
                    n = analysis.run(st, *conn)
                except analysis.AnalysisError as e:
                    st.record_run("AI", "failed", str(e))
                    return self.reply(502, {"error": str(e)})
                finally:
                    RUN_LOCK.release()
                return self.reply(200, {"items": n, "state": st.analysis_state()})
            if parts == ["sleep"]:
                j = self.json_body()
                if j is None:
                    return
                return self.reply(200, st.add_sleep(**{k: j.get(k) for k in st.SLEEP_FIELDS}))
            if len(parts) >= 2 and parts[0] == "sleep" and ID_RE.match(parts[1]):
                if len(parts) == 2:
                    j = self.json_body()
                    if j is None:
                        return
                    r = st.update_sleep(parts[1], **{k: j[k] for k in st.SLEEP_FIELDS if k in j})
                elif parts[2:] == ["delete"]:
                    r = st.set_sleep_deleted(parts[1], vault._now())
                elif parts[2:] == ["restore"]:
                    r = st.set_sleep_deleted(parts[1], None)
                else:
                    return self.reply(404, {"error": "Not found."})
                return self.reply(200, r) if r else self.reply(404, {"error": "Not found."})
            if parts == ["settings"]:
                j = self.json_body()
                if j is None:
                    return
                return self.reply(200, st.set_settings(**{k: j.get(k) for k in ("location", "diet_note", "goal_calories", "goal_protein_g", "goal_sodium_mg")}))
            if parts == ["wellbeing"]:
                j = self.json_body()
                if j is None:
                    return
                return self.reply(200, st.add_wellbeing(**{k: j.get(k) for k in st.WELLBEING_FIELDS}))
            if len(parts) >= 2 and parts[0] == "wellbeing" and ID_RE.match(parts[1]):
                if len(parts) == 2:
                    j = self.json_body()
                    if j is None:
                        return
                    r = st.update_wellbeing(parts[1], **{k: j[k] for k in st.WELLBEING_FIELDS if k in j})
                elif parts[2:] == ["delete"]:
                    r = st.set_wellbeing_deleted(parts[1], vault._now())
                elif parts[2:] == ["restore"]:
                    r = st.set_wellbeing_deleted(parts[1], None)
                else:
                    return self.reply(404, {"error": "Not found."})
                return self.reply(200, r) if r else self.reply(404, {"error": "Not found."})
            if parts == ["meals"]:
                j = self.json_body()
                if j is None:
                    return
                return self.reply(200, st.add_meal(**{k: j.get(k) for k in st.MEAL_FIELDS}))
            if len(parts) >= 2 and parts[0] == "meals" and ID_RE.match(parts[1]):
                if len(parts) == 2:
                    j = self.json_body()
                    if j is None:
                        return
                    r = st.update_meal(parts[1], **{k: j[k] for k in st.MEAL_FIELDS if k in j})
                elif parts[2:] == ["delete"]:
                    r = st.set_meal_deleted(parts[1], vault._now())
                elif parts[2:] == ["restore"]:
                    r = st.set_meal_deleted(parts[1], None)
                else:
                    return self.reply(404, {"error": "Not found."})
                return self.reply(200, r) if r else self.reply(404, {"error": "Not found."})
            if parts == ["fitness", "run"]:
                conn = analysis.connection()
                if not conn:
                    return self.reply(400, {"error": "Add your AI key in the Help tab first."})
                if not RUN_LOCK.acquire(blocking=False):
                    return self.reply(409, {"error": "An analysis is already running."})
                try:
                    title = analysis.run_fitness(st, *conn)
                except analysis.AnalysisError as e:
                    return self.reply(502, {"error": str(e)})
                finally:
                    RUN_LOCK.release()
                return self.reply(200, {"title": title, "state": st.fitness_state()})
            if parts == ["entries"]:
                j = self.json_body()
                if j is None:
                    return
                return self.reply(200, st.add_entry(**{k: j.get(k) for k in vault.Store.ENTRY_FIELDS if k in j}))
            if len(parts) >= 2 and parts[0] == "entries" and ID_RE.match(parts[1]):
                if len(parts) == 2:
                    j = self.json_body()
                    if j is None:
                        return
                    e = st.update_entry(parts[1], **{k: j[k] for k in vault.Store.ENTRY_FIELDS if k in j})
                elif parts[2:] == ["delete"]:
                    e = st.set_entry_deleted(parts[1], vault._now())
                elif parts[2:] == ["restore"]:
                    e = st.set_entry_deleted(parts[1], None)
                else:
                    return self.reply(404, {"error": "Not found."})
                return self.reply(200, e) if e else self.reply(404, {"error": "Not found."})
            if len(parts) >= 2 and parts[0] == "docs" and ID_RE.match(parts[1]):
                if len(parts) == 2:
                    j = self.json_body()
                    if j is None:
                        return
                    doc = st.update(parts[1], **{k: j.get(k) for k in vault.EDITABLE})
                elif parts[2:] == ["delete"]:
                    doc = st.delete(parts[1])
                elif parts[2:] == ["restore"]:
                    doc = st.restore(parts[1])
                else:
                    return self.reply(404, {"error": "Not found."})
                return self.reply(200, doc) if doc else self.reply(404, {"error": "Not found."})
        except ValueError as e:
            return self.reply(400, {"error": str(e)})
        self.reply(404, {"error": "Not found."})


def backup_info():
    """When the last successful backup run happened and on how many drives, so the page can say if backups stopped."""
    import glob
    dirs = [d for d in os.environ.get("MEDICAL_BACKUP_DIRS", "backups-unused").split(":") if d]
    newest, drives = 0.0, 0
    for d in dirs:
        # .last-ok is touched on every successful run, since a snapshot is only written when something changed
        times = [os.path.getmtime(f) for f in glob.glob(os.path.join(d, "medical-*.tar.age")) + glob.glob(os.path.join(d, ".last-ok"))]
        if times:
            newest = max(newest, max(times))
            drives += 1
    return {"newest": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(newest)) if newest else None, "drives": drives, "expected": len(dirs)}


def fitness_watcher(every=60):
    """Writes a new fitness assessment a while after the numbers last changed, when a Claude key is set up."""
    while True:
        time.sleep(every)
        conn = analysis.connection()
        if not conn or not RUN_LOCK.acquire(blocking=False):
            continue
        try:
            analysis.fitness_tick(get_store(), conn[0], call=conn[1])
        except Exception as e:  # a failed run must never stop the watcher
            print("fitness assessment failed:", e, file=sys.stderr, flush=True)
        finally:
            RUN_LOCK.release()


if __name__ == "__main__":
    get_store()
    threading.Thread(target=fitness_watcher, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
