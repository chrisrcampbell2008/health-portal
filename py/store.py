"""The document vault behind the medical records app: files and a small database, no HTTP.

An original is stored once, named by its SHA-256, and never changed. Only the notes about it
(title, description, the date it is about) can be edited, and every change is logged. A delete
only hides a document, so a slip never loses a record.
"""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

MAX_BYTES = 40 * 1024 * 1024
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ORIGINS = ("record", "self-reported")  # from a provider, or written from memory
EDITABLE = ("title", "description", "doc_date", "origin")
KINDS = ("condition", "injury", "procedure", "medication", "vaccine", "visit", "measurement", "test", "imaging",
         "family", "lifestyle", "best", "event", "provider", "allergy", "analysis")
REGIONS = ("General", "Head and brain", "Mental health", "Sleep", "Eyes", "Ears", "Nose and throat",
           "Mouth and teeth", "Jaw", "Neck", "Heart and circulation", "Lungs", "Digestive", "Skin",
           "Back and spine", "Shoulder", "Arm and elbow", "Hip and leg", "Knee", "Genitourinary",
           "Immune and infection", "Blood and metabolism")
STATUSES = ("active", "resolved", "past", "planned", "unknown")
BASES = ("record", "self-reported")  # a document shows it, or the owner remembers it
METRIC_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
ENTRY_DATE_RE = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")
HEIC_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1")


def sniff(data):
    """(mime, extension) from the file's own bytes, never from its name or the client's claim."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if data[:4] == b"GIF8":
        return "image/gif", "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    if data[:5] == b"%PDF-":
        return "application/pdf", "pdf"
    if data[4:8] == b"ftyp" and data[8:12] in HEIC_BRANDS:
        return "image/heic", "heic"
    if b"\x00" not in data[:8192]:
        try:
            data.decode("utf-8")
            return "text/plain; charset=utf-8", "txt"
        except UnicodeDecodeError:
            pass
    return None


def clean_name(name):
    name = os.path.basename(str(name or "").replace("\\", "/"))
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    return name[:120] or "unnamed"


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, base):
        self.base = base
        self.files = os.path.join(base, "files")
        os.makedirs(self.files, exist_ok=True)
        self.db_path = os.path.join(base, "records.db")
        self.lock = threading.Lock()
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, sha256 TEXT UNIQUE NOT NULL, filename TEXT NOT NULL,
                    mime TEXT NOT NULL, ext TEXT NOT NULL, size INTEGER NOT NULL,
                    added_at TEXT NOT NULL, doc_date TEXT, title TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT 'record',
                    kind TEXT NOT NULL DEFAULT 'file', deleted_at TEXT, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
                    doc_id TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS entries (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, region TEXT NOT NULL,
                    date TEXT, date_end TEXT, approx INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'unknown',
                    details TEXT NOT NULL DEFAULT '', thread TEXT NOT NULL DEFAULT '', basis TEXT NOT NULL DEFAULT 'self-reported',
                    docs TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT,
                    metric TEXT, value REAL, value2 REAL, unit TEXT);
            """)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS workouts (
                    id TEXT PRIMARY KEY, date TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT);
                CREATE TABLE IF NOT EXISTS activities (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, date TEXT NOT NULL, duration_min REAL, distance_m REAL,
                    intensity INTEGER, rounds INTEGER, round_min REAL, avg_hr INTEGER, detail TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT);
                CREATE TABLE IF NOT EXISTS sleep_log (
                    id TEXT PRIMARY KEY, date TEXT NOT NULL, bed_time TEXT NOT NULL, wake_time TEXT NOT NULL,
                    duration_min INTEGER NOT NULL, quality INTEGER, notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT);
                CREATE TABLE IF NOT EXISTS meals (
                    id TEXT PRIMARY KEY, date TEXT NOT NULL, meal TEXT NOT NULL, what TEXT NOT NULL,
                    calories INTEGER, protein_g INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT);
                CREATE TABLE IF NOT EXISTS wellbeing (
                    id TEXT PRIMARY KEY, date TEXT NOT NULL, mood INTEGER NOT NULL, energy INTEGER, stress INTEGER,
                    feelings TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT);
                CREATE TABLE IF NOT EXISTS lift_sets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, workout_id TEXT NOT NULL, pos INTEGER NOT NULL,
                    exercise TEXT NOT NULL, key TEXT NOT NULL, weight_kg REAL, reps INTEGER NOT NULL, sets INTEGER NOT NULL DEFAULT 1);
            """)
            db.execute("""CREATE TABLE IF NOT EXISTS analysis_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, source TEXT NOT NULL,
                status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', items INTEGER NOT NULL DEFAULT 0)""")
            have_meals = {r[1] for r in db.execute("PRAGMA table_info(meals)")}
            for col, typ in (("est_calories", "INTEGER"), ("est_protein_g", "INTEGER"), ("est_cost", "INTEGER"), ("est_currency", "TEXT"),
                             ("sodium_mg", "INTEGER"), ("est_sodium_mg", "INTEGER")):
                if col not in have_meals:  # Claude's guesses where the owner left a number out, and what a meal cost where they are
                    db.execute("ALTER TABLE meals ADD COLUMN %s %s" % (col, typ))
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            if "nap" not in {r[1] for r in db.execute("PRAGMA table_info(sleep_log)")}:
                db.execute("ALTER TABLE sleep_log ADD COLUMN nap INTEGER NOT NULL DEFAULT 0")
            # Databases made before numbers could be tracked get the new columns.
            have = {r[1] for r in db.execute("PRAGMA table_info(entries)")}
            for col, typ in (("metric", "TEXT"), ("value", "REAL"), ("value2", "REAL"), ("unit", "TEXT")):
                if col not in have:
                    db.execute("ALTER TABLE entries ADD COLUMN %s %s" % (col, typ))

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _path(self, sha, ext):
        return os.path.join(self.files, sha[:2], "%s.%s" % (sha, ext))

    @staticmethod
    def _was(old, new, keys):
        """The change log keeps what a field was as well as what it became, so an edit can always be put back by hand."""
        return json.dumps({k: {"from": old[k], "to": new[k]} for k in keys if old[k] != new[k]}, ensure_ascii=False)[:3000]

    def _log(self, db, doc_id, action, detail=""):
        db.execute("INSERT INTO events (at, doc_id, action, detail) VALUES (?,?,?,?)",
                   (_now(), doc_id, action, detail))

    @staticmethod
    def _check_fields(doc_date, origin):
        if doc_date and not DATE_RE.match(doc_date):
            raise ValueError("The date must look like 2026-11-26.")
        if origin not in ORIGINS:
            raise ValueError("origin must be one of: " + ", ".join(ORIGINS))

    def add_file(self, data, filename, doc_date=None, description="", title="", origin="record", kind="file"):
        """Keep an original. Returns (document, duplicate). A file already held is not stored twice."""
        if not data:
            raise ValueError("The file is empty.")
        if len(data) > MAX_BYTES:
            raise ValueError("The file is too large (limit %d MB)." % (MAX_BYTES // 1048576))
        found = sniff(data)
        if not found:
            raise ValueError("Unsupported file type. Photos (JPEG, PNG, HEIC, WebP, GIF), PDFs and text are accepted.")
        mime, ext = found
        doc_date = (doc_date or "").strip() or None
        self._check_fields(doc_date, origin)
        sha = hashlib.sha256(data).hexdigest()
        with self.lock, self._db() as db:
            row = db.execute("SELECT * FROM documents WHERE sha256=?", (sha,)).fetchone()
            if row:
                self._log(db, row["id"], "duplicate", clean_name(filename))
                return dict(row), True
            path = self._path(sha, ext)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".incoming-")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            except BaseException:
                if os.path.exists(tmp):
                    os.remove(tmp)
                raise
            now = _now()
            doc_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO documents (id, sha256, filename, mime, ext, size, added_at, doc_date, title,"
                " description, origin, kind, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (doc_id, sha, clean_name(filename), mime, ext, len(data), now, doc_date,
                 str(title)[:200], str(description)[:4000], origin, kind, now))
            self._log(db, doc_id, "added", "%s, %d bytes" % (clean_name(filename), len(data)))
            return dict(db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()), False

    def add_note(self, title, text, doc_date=None, origin="self-reported"):
        """A typed note is kept as a text file like any other original."""
        text = str(text or "")
        if not text.strip():
            raise ValueError("The note is empty.")
        stamp = _now()
        body = ("%s\n\n%s\n" % (title.strip(), text.strip())) if title.strip() else text.strip() + "\n"
        # The time goes in the file so two identical notes written at different times stay separate records.
        data = ("[written %s]\n%s" % (stamp, body)).encode("utf-8")
        return self.add_file(data, "note-%s.txt" % stamp.replace(":", ""), doc_date, "", title, origin, "note")

    def get(self, doc_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            if not row:
                return None
            doc = dict(row)
            doc["events"] = [dict(r) for r in db.execute(
                "SELECT at, action, detail FROM events WHERE doc_id=? ORDER BY id", (doc_id,))]
        doc["entries"] = [{"id": e["id"], "title": e["title"], "kind": e["kind"], "date": e["date"]}
                          for e in self.entries_for_doc(doc_id)]
        return doc

    def list(self, q="", deleted=False, limit=300):
        sql = "SELECT * FROM documents WHERE deleted_at IS %s" % ("NOT NULL" if deleted else "NULL")
        args = []
        for word in str(q or "").split()[:8]:
            sql += " AND (title LIKE ? OR description LIKE ? OR filename LIKE ? OR doc_date LIKE ?)"
            args += ["%" + word + "%"] * 4
        sql += " ORDER BY COALESCE(doc_date, substr(added_at,1,10)) DESC, added_at DESC LIMIT ?"
        args.append(max(1, min(int(limit), 1000)))
        with self._db() as db:
            return [dict(r) for r in db.execute(sql, args)]

    def update(self, doc_id, **fields):
        fields = {k: v for k, v in fields.items() if k in EDITABLE and v is not None}
        with self.lock, self._db() as db:
            row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            if not row:
                return None
            merged = dict(row)
            merged.update({k: str(v).strip() for k, v in fields.items()})
            merged["doc_date"] = merged["doc_date"] or None
            self._check_fields(merged["doc_date"], merged["origin"])
            changes = {k: merged[k] for k in fields if merged[k] != row[k]}
            if changes:
                db.execute(
                    "UPDATE documents SET title=?, description=?, doc_date=?, origin=?, updated_at=? WHERE id=?",
                    (merged["title"][:200], merged["description"][:4000], merged["doc_date"],
                     merged["origin"], _now(), doc_id))
                self._log(db, doc_id, "edited", self._was(row, merged, changes))
        return self.get(doc_id)  # after the commit, so it sees the change

    def _set_deleted(self, doc_id, value, action):
        with self.lock, self._db() as db:
            if not db.execute("SELECT 1 FROM documents WHERE id=?", (doc_id,)).fetchone():
                return None
            db.execute("UPDATE documents SET deleted_at=?, updated_at=? WHERE id=?", (value, _now(), doc_id))
            self._log(db, doc_id, action)
        return self.get(doc_id)

    def delete(self, doc_id):
        return self._set_deleted(doc_id, _now(), "deleted")

    def restore(self, doc_id):
        return self._set_deleted(doc_id, None, "restored")

    def file_for(self, doc_id):
        """(path, mime, filename) of the original, or None."""
        with self._db() as db:
            row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
        if not row:
            return None
        return self._path(row["sha256"], row["ext"]), row["mime"], row["filename"]

    def verify(self):
        """Documents whose file is missing or no longer matches its checksum."""
        problems = []
        with self._db() as db:
            rows = db.execute("SELECT id, sha256, ext, filename FROM documents").fetchall()
        for r in rows:
            path = self._path(r["sha256"], r["ext"])
            if not os.path.exists(path):
                problems.append({"id": r["id"], "filename": r["filename"], "problem": "missing"})
                continue
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            if h.hexdigest() != r["sha256"]:
                problems.append({"id": r["id"], "filename": r["filename"], "problem": "changed"})
        return problems

    ENTRY_FIELDS = ("kind", "title", "region", "date", "date_end", "approx", "status", "details", "thread", "basis", "docs",
                    "metric", "value", "value2", "unit")

    def _clean_entry(self, db, f):
        f = dict(f)
        f["title"] = str(f.get("title") or "").strip()[:200]
        if not f["title"]:
            raise ValueError("An entry needs a title.")
        if f.get("kind") not in KINDS:
            raise ValueError("kind must be one of: " + ", ".join(KINDS))
        if f.get("region") not in REGIONS:
            raise ValueError("region must be one of: " + ", ".join(REGIONS))
        if f.get("status", "unknown") not in STATUSES:
            raise ValueError("status must be one of: " + ", ".join(STATUSES))
        if f.get("basis", "self-reported") not in BASES:
            raise ValueError("basis must be one of: " + ", ".join(BASES))
        for k in ("date", "date_end"):
            f[k] = (f.get(k) or "").strip() or None
            if f[k] and not ENTRY_DATE_RE.match(f[k]):
                raise ValueError("A date must look like 2026, 2026-11 or 2026-11-26.")
        f["approx"] = 1 if f.get("approx") else 0
        f["status"] = f.get("status") or "unknown"
        f["basis"] = f.get("basis") or "self-reported"
        f["details"] = str(f.get("details") or "").strip()[:8000]
        f["thread"] = str(f.get("thread") or "").strip()[:80]
        f["metric"] = (str(f.get("metric") or "").strip().lower()) or None
        if f["metric"] and not METRIC_RE.match(f["metric"]):
            raise ValueError("A metric name uses lowercase letters, digits and dashes, like weight or blood-pressure.")
        for k in ("value", "value2"):
            v = f.get(k)
            if v in (None, ""):
                f[k] = None
                continue
            try:
                f[k] = float(v)
            except (TypeError, ValueError):
                raise ValueError("A measurement value must be a number.")
            if f[k] != f[k] or abs(f[k]) > 1e9:
                raise ValueError("A measurement value must be a number.")
        if f["metric"] and f["value"] is None:
            raise ValueError("A measurement needs a value.")
        f["unit"] = (str(f.get("unit") or "").strip()[:20]) or None
        docs = f.get("docs") or []
        if not isinstance(docs, list):
            raise ValueError("docs must be a list of document ids.")
        for d in docs:
            if not db.execute("SELECT 1 FROM documents WHERE id=?", (str(d),)).fetchone():
                raise ValueError("A linked document does not exist.")
        f["docs"] = json.dumps([str(d) for d in docs])
        return f

    @staticmethod
    def _entry(row):
        e = dict(row)
        e["docs"] = json.loads(e["docs"])
        e["approx"] = bool(e["approx"])
        return e

    def add_entry(self, **f):
        with self.lock, self._db() as db:
            f = self._clean_entry(db, f)
            eid, now = uuid.uuid4().hex, _now()
            db.execute("INSERT INTO entries (id, kind, title, region, date, date_end, approx, status, details, thread,"
                       " basis, docs, created_at, updated_at, metric, value, value2, unit)"
                       " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (eid, f["kind"], f["title"], f["region"], f["date"], f["date_end"], f["approx"], f["status"],
                        f["details"], f["thread"], f["basis"], f["docs"], now, now,
                        f["metric"], f["value"], f["value2"], f["unit"]))
            self._log(db, eid, "entry-added", f["title"])
        return self.get_entry(eid)

    def get_entry(self, eid):
        with self._db() as db:
            row = db.execute("SELECT * FROM entries WHERE id=?", (eid,)).fetchone()
            if not row:
                return None
            e = self._entry(row)
            e["events"] = [dict(r) for r in db.execute(
                "SELECT at, action, detail FROM events WHERE doc_id=? ORDER BY id", (eid,))]
            return e

    def list_entries(self, q="", kind=None, region=None, thread=None, deleted=False, analysis=False):
        """Entries newest first. Claude's analysis is a separate kind and only comes back when asked for."""
        sql = "SELECT * FROM entries WHERE deleted_at IS %s" % ("NOT NULL" if deleted else "NULL")
        args = []
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        elif not analysis:
            sql += " AND kind != 'analysis'"
        if region:
            sql += " AND region=?"
            args.append(region)
        if thread:
            sql += " AND thread=?"
            args.append(thread)
        for word in str(q or "").split()[:8]:
            sql += " AND (title LIKE ? OR details LIKE ? OR region LIKE ? OR kind LIKE ? OR thread LIKE ? OR date LIKE ?)"
            args += ["%" + word + "%"] * 6
        sql += " ORDER BY COALESCE(date, '0000') DESC, created_at DESC"
        with self._db() as db:
            return [self._entry(r) for r in db.execute(sql, args)]

    def update_entry(self, eid, **fields):
        with self.lock, self._db() as db:
            row = db.execute("SELECT * FROM entries WHERE id=?", (eid,)).fetchone()
            if not row:
                return None
            old = self._entry(row)
            merged = {k: old[k] for k in self.ENTRY_FIELDS}
            merged.update({k: v for k, v in fields.items() if k in self.ENTRY_FIELDS and v is not None})
            f = self._clean_entry(db, merged)
            changes = {k: merged[k] for k in self.ENTRY_FIELDS if merged[k] != old[k]}
            if changes:
                db.execute("UPDATE entries SET kind=?, title=?, region=?, date=?, date_end=?, approx=?, status=?,"
                           " details=?, thread=?, basis=?, docs=?, updated_at=?, metric=?, value=?, value2=?, unit=? WHERE id=?",
                           (f["kind"], f["title"], f["region"], f["date"], f["date_end"], f["approx"], f["status"],
                            f["details"], f["thread"], f["basis"], f["docs"], _now(),
                            f["metric"], f["value"], f["value2"], f["unit"], eid))
                self._log(db, eid, "entry-edited", self._was(old, merged, changes))
        return self.get_entry(eid)

    def set_entry_deleted(self, eid, value):
        with self.lock, self._db() as db:
            if not db.execute("SELECT 1 FROM entries WHERE id=?", (eid,)).fetchone():
                return None
            db.execute("UPDATE entries SET deleted_at=?, updated_at=? WHERE id=?", (value, _now(), eid))
            self._log(db, eid, "entry-deleted" if value else "entry-restored")
        return self.get_entry(eid)

    def has_measurement(self, metric, date, value):
        """True when a measurement with this metric, day and number is already recorded (so a photo is not entered twice)."""
        with self._db() as db:
            return db.execute("SELECT 1 FROM entries WHERE deleted_at IS NULL AND metric=? AND date=? AND ABS(value-?)<0.0001 LIMIT 1",
                              (metric, date, value)).fetchone() is not None

    def entries_for_doc(self, doc_id):
        with self._db() as db:
            rows = db.execute("SELECT * FROM entries WHERE deleted_at IS NULL AND docs LIKE ? ORDER BY COALESCE(date,'0000') DESC",
                              ('%"' + doc_id + '"%',)).fetchall()
        return [self._entry(r) for r in rows]

    # ---- weightlifting: a workout is a date plus its sets ----
    @staticmethod
    def exercise_key(name):
        return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")[:60]

    def _clean_rows(self, rows):
        if not isinstance(rows, list) or not 1 <= len(rows) <= 40:
            raise ValueError("A workout needs between 1 and 40 lines of sets.")
        out = []
        for i, r in enumerate(rows):
            if not isinstance(r, dict):
                raise ValueError("Each line of sets must have an exercise, weight and reps.")
            name = str(r.get("exercise") or "").strip()[:60]
            key = self.exercise_key(name)
            if not key:
                raise ValueError("Each line needs an exercise name.")
            try:
                w = None if r.get("weight_kg") in (None, "") else float(r["weight_kg"])
                reps, n = int(float(r.get("reps"))), int(float(r.get("sets") or 1))
            except (TypeError, ValueError):
                raise ValueError("Weight, reps and sets must be numbers.")
            if (w is not None and not 0 <= w <= 1000) or not 1 <= reps <= 1000 or not 1 <= n <= 50:
                raise ValueError("A weight, reps or sets value is out of range.")
            out.append((i, name, key, w, reps, n))
        return out

    def _workout(self, db, wid):
        row = db.execute("SELECT * FROM workouts WHERE id=?", (wid,)).fetchone()
        if not row:
            return None
        w = dict(row)
        w["rows"] = [{"exercise": r["exercise"], "key": r["key"], "weight_kg": r["weight_kg"], "reps": r["reps"], "sets": r["sets"]}
                     for r in db.execute("SELECT * FROM lift_sets WHERE workout_id=? ORDER BY pos", (wid,))]
        return w

    def add_workout(self, date, rows, notes=""):
        date = str(date or "").strip()
        if not DATE_RE.match(date):
            raise ValueError("The workout date must look like 2026-11-26.")
        clean = self._clean_rows(rows)
        wid, now = uuid.uuid4().hex, _now()
        with self.lock, self._db() as db:
            db.execute("INSERT INTO workouts (id, date, notes, created_at, updated_at) VALUES (?,?,?,?,?)",
                       (wid, date, str(notes or "").strip()[:2000], now, now))
            db.executemany("INSERT INTO lift_sets (workout_id, pos, exercise, key, weight_kg, reps, sets) VALUES (?,?,?,?,?,?,?)",
                           [(wid,) + c for c in clean])
            self._log(db, wid, "workout-added", date)
        return self.get_workout(wid)

    def get_workout(self, wid):
        with self._db() as db:
            return self._workout(db, wid)

    def list_workouts(self, deleted=False, limit=200):
        with self._db() as db:
            ids = [r[0] for r in db.execute(
                "SELECT id FROM workouts WHERE deleted_at IS %s ORDER BY date DESC, created_at DESC LIMIT ?" % ("NOT NULL" if deleted else "NULL"),
                (max(1, min(int(limit), 2000)),))]
            return [self._workout(db, i) for i in ids]

    def update_workout(self, wid, date=None, rows=None, notes=None):
        with self.lock, self._db() as db:
            cur = self._workout(db, wid)
            if not cur:
                return None
            date = cur["date"] if date is None else str(date).strip()
            if not DATE_RE.match(date):
                raise ValueError("The workout date must look like 2026-11-26.")
            clean = self._clean_rows(rows) if rows is not None else None
            before = json.dumps({"date": cur["date"], "notes": cur["notes"], "rows": cur["rows"]}, ensure_ascii=False)[:3000]
            db.execute("UPDATE workouts SET date=?, notes=?, updated_at=? WHERE id=?",
                       (date, cur["notes"] if notes is None else str(notes).strip()[:2000], _now(), wid))
            if clean is not None:
                db.execute("DELETE FROM lift_sets WHERE workout_id=?", (wid,))
                db.executemany("INSERT INTO lift_sets (workout_id, pos, exercise, key, weight_kg, reps, sets) VALUES (?,?,?,?,?,?,?)",
                               [(wid,) + c for c in clean])
            self._log(db, wid, "workout-edited", "was " + before)
        return self.get_workout(wid)

    def set_workout_deleted(self, wid, value):
        with self.lock, self._db() as db:
            if not db.execute("SELECT 1 FROM workouts WHERE id=?", (wid,)).fetchone():
                return None
            db.execute("UPDATE workouts SET deleted_at=?, updated_at=? WHERE id=?", (value, _now(), wid))
            self._log(db, wid, "workout-deleted" if value else "workout-restored")
        return self.get_workout(wid)

    # ---- running, bag work, shadow boxing and swimming: one row per session ----
    ACTIVITY_KINDS = {"run": "Running", "heavy-bag": "Muay thai heavy bag", "shadow-boxing": "Muay thai shadow boxing",
                      "swim": "Swimming", "cycle": "Cycling"}
    ACTIVITY_FIELDS = ("kind", "date", "duration_min", "distance_m", "intensity", "rounds", "round_min", "avg_hr", "detail", "notes")

    def _clean_activity(self, f):
        kind = str(f.get("kind") or "")
        if kind not in self.ACTIVITY_KINDS:
            raise ValueError("The activity must be one of: %s." % ", ".join(self.ACTIVITY_KINDS))
        date = str(f.get("date") or "").strip()
        if not DATE_RE.match(date):
            raise ValueError("The date must look like 2026-11-26.")

        def number(name, lo, hi, whole=False):
            v = f.get(name)
            if v in (None, ""):
                return None
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ValueError("%s must be a number." % name.replace("_", " ").capitalize())
            if not lo <= v <= hi:
                raise ValueError("%s is out of range." % name.replace("_", " ").capitalize())
            return int(round(v)) if whole else v
        out = {"kind": kind, "date": date, "duration_min": number("duration_min", 0.1, 1440),
               "distance_m": number("distance_m", 1, 300000), "intensity": number("intensity", 1, 10, True),
               "rounds": number("rounds", 1, 100, True), "round_min": number("round_min", 0.5, 60),
               "avg_hr": number("avg_hr", 30, 250, True), "detail": str(f.get("detail") or "").strip()[:80],
               "notes": str(f.get("notes") or "").strip()[:2000]}
        if out["duration_min"] is None and out["rounds"] and out["round_min"]:
            out["duration_min"] = out["rounds"] * out["round_min"]
        if out["duration_min"] is None and out["distance_m"] is None:
            raise ValueError("Give a time or a distance (or rounds and round length).")
        return out

    def _activity(self, db, aid):
        row = db.execute("SELECT * FROM activities WHERE id=?", (aid,)).fetchone()
        return dict(row) if row else None

    def add_activity(self, **fields):
        f = self._clean_activity(fields)
        aid, now = uuid.uuid4().hex, _now()
        with self.lock, self._db() as db:
            db.execute("INSERT INTO activities (id, kind, date, duration_min, distance_m, intensity, rounds, round_min, avg_hr,"
                       " detail, notes, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (aid,) + tuple(f[k] for k in self.ACTIVITY_FIELDS) + (now, now))
            self._log(db, aid, "activity-added", "%s %s" % (f["kind"], f["date"]))
            return self._activity(db, aid)

    def get_activity(self, aid):
        with self._db() as db:
            return self._activity(db, aid)

    def list_activities(self, deleted=False, limit=500):
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM activities WHERE deleted_at IS %s ORDER BY date DESC, created_at DESC LIMIT ?" % ("NOT NULL" if deleted else "NULL"),
                (limit,))]

    def update_activity(self, aid, **fields):
        with self.lock, self._db() as db:
            cur = self._activity(db, aid)
            if not cur:
                return None
            merged = {k: cur[k] for k in self.ACTIVITY_FIELDS}
            merged.update({k: v for k, v in fields.items() if k in self.ACTIVITY_FIELDS})
            f = self._clean_activity(merged)
            db.execute("UPDATE activities SET kind=?, date=?, duration_min=?, distance_m=?, intensity=?, rounds=?, round_min=?,"
                       " avg_hr=?, detail=?, notes=?, updated_at=? WHERE id=?",
                       tuple(f[k] for k in self.ACTIVITY_FIELDS) + (_now(), aid))
            self._log(db, aid, "activity-edited", self._was(cur, f, self.ACTIVITY_FIELDS))
            return self._activity(db, aid)

    def set_activity_deleted(self, aid, value):
        with self.lock, self._db() as db:
            if not self._activity(db, aid):
                return None
            db.execute("UPDATE activities SET deleted_at=?, updated_at=? WHERE id=?", (value, _now(), aid))
            self._log(db, aid, "activity-deleted" if value else "activity-restored")
            return self._activity(db, aid)

    # ---- sleep: one row per sleep, dated by the morning you woke up ----
    SLEEP_FIELDS = ("date", "bed_time", "wake_time", "quality", "notes", "nap")
    TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

    def _clean_sleep(self, f):
        date = str(f.get("date") or "").strip()
        if not DATE_RE.match(date):
            raise ValueError("The date must look like 2026-11-26 (the morning you woke up).")
        bed, wake = str(f.get("bed_time") or "").strip(), str(f.get("wake_time") or "").strip()
        if not self.TIME_RE.match(bed) or not self.TIME_RE.match(wake):
            raise ValueError("Bed time and wake time must look like 23:30 and 07:15.")
        b, w = int(bed[:2]) * 60 + int(bed[3:]), int(wake[:2]) * 60 + int(wake[3:])
        if b == w:
            raise ValueError("Bed time and wake time are the same.")
        dur = w - b if w > b else w + 1440 - b  # a wake time before the bed time means it was the next morning
        if dur > 20 * 60:
            raise ValueError("That is more than 20 hours of sleep. Check the times.")
        q = f.get("quality")
        if q in (None, ""):
            q = None
        else:
            try:
                q = int(float(q))
            except (TypeError, ValueError):
                raise ValueError("Quality must be a number from 1 to 5.")
            if not 1 <= q <= 5:
                raise ValueError("Quality must be a number from 1 to 5.")
        nap = 1 if f.get("nap") in (True, 1, "1", "true") else 0
        if nap and dur > 6 * 60:
            raise ValueError("A nap is up to 6 hours. For longer, log it as a night.")
        return {"date": date, "bed_time": bed, "wake_time": wake, "duration_min": dur, "quality": q, "nap": nap,
                "notes": str(f.get("notes") or "").strip()[:1000]}

    def add_sleep(self, **fields):
        f = self._clean_sleep(fields)
        sid, now = uuid.uuid4().hex, _now()
        with self.lock, self._db() as db:
            db.execute("INSERT INTO sleep_log (id, date, bed_time, wake_time, duration_min, quality, notes, nap, created_at, updated_at)"
                       " VALUES (?,?,?,?,?,?,?,?,?,?)", (sid, f["date"], f["bed_time"], f["wake_time"], f["duration_min"], f["quality"], f["notes"], f["nap"], now, now))
            self._log(db, sid, "nap-added" if f["nap"] else "sleep-added", "%s %s to %s" % (f["date"], f["bed_time"], f["wake_time"]))
            return dict(db.execute("SELECT * FROM sleep_log WHERE id=?", (sid,)).fetchone())

    def get_sleep(self, sid):
        with self._db() as db:
            row = db.execute("SELECT * FROM sleep_log WHERE id=?", (sid,)).fetchone()
            return dict(row) if row else None

    def list_sleep(self, deleted=False, limit=800):
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM sleep_log WHERE deleted_at IS %s ORDER BY date DESC, created_at DESC LIMIT ?" % ("NOT NULL" if deleted else "NULL"), (limit,))]

    def update_sleep(self, sid, **fields):
        with self.lock, self._db() as db:
            row = db.execute("SELECT * FROM sleep_log WHERE id=?", (sid,)).fetchone()
            if not row:
                return None
            merged = {k: row[k] for k in self.SLEEP_FIELDS}
            merged.update({k: v for k, v in fields.items() if k in self.SLEEP_FIELDS})
            f = self._clean_sleep(merged)
            db.execute("UPDATE sleep_log SET date=?, bed_time=?, wake_time=?, duration_min=?, quality=?, notes=?, nap=?, updated_at=? WHERE id=?",
                       (f["date"], f["bed_time"], f["wake_time"], f["duration_min"], f["quality"], f["notes"], f["nap"], _now(), sid))
            self._log(db, sid, "sleep-edited", self._was(row, f, self.SLEEP_FIELDS))
            return dict(db.execute("SELECT * FROM sleep_log WHERE id=?", (sid,)).fetchone())

    def set_sleep_deleted(self, sid, value):
        with self.lock, self._db() as db:
            if not db.execute("SELECT 1 FROM sleep_log WHERE id=?", (sid,)).fetchone():
                return None
            db.execute("UPDATE sleep_log SET deleted_at=?, updated_at=? WHERE id=?", (value, _now(), sid))
            self._log(db, sid, "sleep-deleted" if value else "sleep-restored")
            return dict(db.execute("SELECT * FROM sleep_log WHERE id=?", (sid,)).fetchone())

    # ---- small settings, such as where the owner is eating (prices and food depend on it) ----
    SETTING_DEFAULTS = {"location": "", "diet_note": "", "goal_calories": "", "goal_protein_g": "", "goal_sodium_mg": ""}
    GOAL_LIMITS = {"goal_calories": 10000, "goal_protein_g": 500, "goal_sodium_mg": 20000}
    GOAL_FIELDS = ("diet_note", "goal_calories", "goal_protein_g", "goal_sodium_mg")

    def get_settings(self):
        """The settings, plus "sources": for each diet goal, "owner" if the owner wrote it or "claude" if Analyze suggested it."""
        with self._db() as db:
            rows = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM settings")}
        out = dict(self.SETTING_DEFAULTS, **{k: v for k, v in rows.items() if k in self.SETTING_DEFAULTS})
        out["sources"] = {k: rows["src:" + k] for k in self.GOAL_FIELDS if rows.get("src:" + k) in ("owner", "claude") and out[k]}
        return out

    def _clean_goal(self, key, value):
        if key == "diet_note":
            return str(value).strip()[:800]
        v = str(value).strip()
        if not v:
            return ""
        try:
            n = int(round(float(v)))
        except ValueError:
            raise ValueError("A diet goal must be a number.")
        if not 1 <= n <= self.GOAL_LIMITS[key]:
            raise ValueError("A diet goal is out of range.")
        return str(n)

    def set_settings(self, **fields):
        """The owner changes settings. Only what is given and different changes. A goal the owner writes becomes theirs
        (Analyze never overwrites it), and one they clear is blank again, so Analyze may suggest it."""
        cur = self.get_settings()
        writes = {}
        if fields.get("location") is not None:
            loc = str(fields["location"]).strip()[:80]
            if not loc:
                raise ValueError("Write where you are, like Paris, France.")
            writes["location"] = loc
        for k in self.GOAL_FIELDS:
            if fields.get(k) is None:
                continue
            v = self._clean_goal(k, fields[k])
            if v != cur[k]:
                writes[k] = v
                writes["src:" + k] = "owner" if v else ""
        with self.lock, self._db() as db:
            for k, v in writes.items():
                if v == "" and k.startswith("src:"):
                    db.execute("DELETE FROM settings WHERE key=?", (k,))
                else:
                    db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
        return self.get_settings()

    def suggest_goals(self, **fields):
        """Analyze suggests diet goals. Only blank goals, or ones it suggested before, are filled. The owner's are never touched.
        Anything unusable is skipped, since a suggestion is a bonus."""
        cur = self.get_settings()
        writes = {}
        for k in self.GOAL_FIELDS:
            v = fields.get(k)
            if v in (None, "") or cur["sources"].get(k) == "owner":
                continue
            try:
                v = self._clean_goal(k, v)
            except ValueError:
                continue
            if v:
                writes[k] = v
                writes["src:" + k] = "claude"
        with self.lock, self._db() as db:
            for k, v in writes.items():
                db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
        return self.get_settings()

    # ---- diet: what was eaten, one row per meal or snack, with optional rough calories and protein ----
    MEAL_KINDS = ("breakfast", "lunch", "dinner", "snack", "drink")
    MEAL_FIELDS = ("date", "meal", "what", "calories", "protein_g", "sodium_mg")

    def _clean_meal(self, f):
        date = str(f.get("date") or "").strip()
        if not DATE_RE.match(date):
            raise ValueError("The date must look like 2026-11-26.")
        meal = str(f.get("meal") or "")
        if meal not in self.MEAL_KINDS:
            raise ValueError("The meal must be one of: %s." % ", ".join(self.MEAL_KINDS))
        what = str(f.get("what") or "").strip()[:500]
        if not what:
            raise ValueError("Write what was eaten.")

        def number(name, hi):
            v = f.get(name)
            if v in (None, ""):
                return None
            try:
                v = int(round(float(v)))
            except (TypeError, ValueError):
                raise ValueError("%s must be a number." % name.replace("_g", "").replace("_mg", "").capitalize())
            if not 0 <= v <= hi:
                raise ValueError("%s is out of range." % name.replace("_g", "").replace("_mg", "").capitalize())
            return v
        return {"date": date, "meal": meal, "what": what, "calories": number("calories", 6000), "protein_g": number("protein_g", 400),
                "sodium_mg": number("sodium_mg", 20000)}

    def add_meal(self, **fields):
        f = self._clean_meal(fields)
        mid, now = uuid.uuid4().hex, _now()
        with self.lock, self._db() as db:
            db.execute("INSERT INTO meals (id, date, meal, what, calories, protein_g, sodium_mg, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                       (mid, f["date"], f["meal"], f["what"], f["calories"], f["protein_g"], f["sodium_mg"], now, now))
            self._log(db, mid, "meal-added", "%s %s: %s" % (f["date"], f["meal"], f["what"][:60]))
            return dict(db.execute("SELECT * FROM meals WHERE id=?", (mid,)).fetchone())

    def list_meals(self, deleted=False, limit=1500):
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM meals WHERE deleted_at IS %s ORDER BY date DESC, created_at DESC LIMIT ?" % ("NOT NULL" if deleted else "NULL"), (limit,))]

    def update_meal(self, mid, **fields):
        with self.lock, self._db() as db:
            row = db.execute("SELECT * FROM meals WHERE id=?", (mid,)).fetchone()
            if not row:
                return None
            merged = {k: row[k] for k in self.MEAL_FIELDS}
            merged.update({k: v for k, v in fields.items() if k in self.MEAL_FIELDS})
            f = self._clean_meal(merged)
            # A guess belongs to the words it was made from, and is dropped once the owner gives the real number.
            same = f["what"] == row["what"]
            est_c = row["est_calories"] if same and f["calories"] is None else None
            est_p = row["est_protein_g"] if same and f["protein_g"] is None else None
            est_m, est_cur = (row["est_cost"], row["est_currency"]) if same else (None, None)
            est_s = row["est_sodium_mg"] if same and f["sodium_mg"] is None else None
            db.execute("UPDATE meals SET date=?, meal=?, what=?, calories=?, protein_g=?, sodium_mg=?, est_calories=?, est_protein_g=?, est_sodium_mg=?, est_cost=?, est_currency=?, updated_at=? WHERE id=?",
                       (f["date"], f["meal"], f["what"], f["calories"], f["protein_g"], f["sodium_mg"], est_c, est_p, est_s, est_m, est_cur, _now(), mid))
            self._log(db, mid, "meal-edited", self._was(row, f, self.MEAL_FIELDS))
            return dict(db.execute("SELECT * FROM meals WHERE id=?", (mid,)).fetchone())

    def set_meal_deleted(self, mid, value):
        with self.lock, self._db() as db:
            if not db.execute("SELECT 1 FROM meals WHERE id=?", (mid,)).fetchone():
                return None
            db.execute("UPDATE meals SET deleted_at=?, updated_at=? WHERE id=?", (value, _now(), mid))
            self._log(db, mid, "meal-deleted" if value else "meal-restored")
            return dict(db.execute("SELECT * FROM meals WHERE id=?", (mid,)).fetchone())

    def meals_needing_estimates(self, limit=40):
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM meals WHERE deleted_at IS NULL AND ((calories IS NULL AND est_calories IS NULL)"
                " OR (protein_g IS NULL AND est_protein_g IS NULL) OR (sodium_mg IS NULL AND est_sodium_mg IS NULL) OR est_cost IS NULL) ORDER BY date DESC, created_at DESC LIMIT ?", (limit,))]

    def set_meal_estimates(self, mid, calories, protein_g, cost=None, currency=None, sodium_mg=None):
        """Save Claude's guesses. They fill only the numbers the owner left blank and never change updated_at,
        so filling them in does not make the analysis look out of date."""
        with self.lock, self._db() as db:
            row = db.execute("SELECT * FROM meals WHERE id=? AND deleted_at IS NULL", (mid,)).fetchone()
            if not row:
                return False
            ec = calories if row["calories"] is None and calories is not None and 0 <= calories <= 6000 else row["est_calories"]
            ep = protein_g if row["protein_g"] is None and protein_g is not None and 0 <= protein_g <= 400 else row["est_protein_g"]
            es = sodium_mg if row["sodium_mg"] is None and sodium_mg is not None and 0 <= sodium_mg <= 20000 else row["est_sodium_mg"]
            cur = str(currency or "").strip().upper()
            if cost is not None and 0 <= cost <= 10000000 and re.fullmatch(r"[A-Z]{3}", cur):
                em, ecur = cost, cur
            else:
                em, ecur = row["est_cost"], row["est_currency"]
            db.execute("UPDATE meals SET est_calories=?, est_protein_g=?, est_sodium_mg=?, est_cost=?, est_currency=? WHERE id=?", (ec, ep, es, em, ecur, mid))
            self._log(db, mid, "meal-estimated", "about %s kcal, %s g protein, %s mg sodium, %s %s" % (ec, ep, es, em, ecur))
            return True

    def recent_diet_days(self, days=14):
        """{date: {"calories", "protein_g", "meals": [..]}} for the newest days that have meals logged."""
        out = {}
        for m in self.list_meals(limit=600):
            d = out.setdefault(m["date"], {"calories": 0, "protein_g": 0, "sodium_mg": 0, "cost": 0, "currency": None, "meals": []})
            if m["est_cost"] is not None and d["currency"] in (None, m["est_currency"]):
                d["cost"] += m["est_cost"]
                d["currency"] = m["est_currency"]
            d["meals"].append(m)
            c = m["calories"] if m["calories"] is not None else m["est_calories"]
            p = m["protein_g"] if m["protein_g"] is not None else m["est_protein_g"]
            sod = m["sodium_mg"] if m["sodium_mg"] is not None else m["est_sodium_mg"]
            d["calories"] += c or 0
            d["protein_g"] += p or 0
            d["sodium_mg"] += sod or 0
            if ((m["calories"] is None and m["est_calories"] is not None) or (m["protein_g"] is None and m["est_protein_g"] is not None)
                    or (m["sodium_mg"] is None and m["est_sodium_mg"] is not None)):
                d["estimated"] = True
        return {k: out[k] for k in sorted(out, reverse=True)[:days]}

    # ---- wellbeing: how the day felt (mood, energy, stress 1 to 5), the feelings, and a note ----
    FEELINGS = ("calm", "happy", "grateful", "content", "peaceful", "relaxed", "loving", "connected", "hopeful", "excited",
                "motivated", "inspired", "confident", "proud", "playful", "aroused", "energetic", "hyper", "focused", "on task",
                "hyperfocused", "jittery", "wired", "restless",
                "tired", "mentally drained", "bored", "foggy", "scattered", "distracted", "forgetful", "stuck",
                "unmotivated", "impulsive", "discouraged", "worried", "anxious", "nervous", "stressed", "overwhelmed", "burned out",
                "frustrated", "irritable", "angry", "bitter", "sensitive", "sad", "lonely", "guilty", "numb")
    WELLBEING_FIELDS = ("date", "mood", "energy", "stress", "feelings", "note")

    def _clean_wellbeing(self, f):
        date = str(f.get("date") or "").strip()
        if not DATE_RE.match(date):
            raise ValueError("The date must look like 2026-11-26.")

        def scale(name, required=False):
            v = f.get(name)
            if v in (None, ""):
                if required:
                    raise ValueError("Pick how your mood was, 1 to 5.")
                return None
            try:
                v = int(float(v))
            except (TypeError, ValueError):
                raise ValueError("%s must be a number from 1 to 5." % name.capitalize())
            if not 1 <= v <= 5:
                raise ValueError("%s must be a number from 1 to 5." % name.capitalize())
            return v
        raw = f.get("feelings") or []
        if isinstance(raw, str):
            raw = [x for x in raw.split(",") if x.strip()]
        feelings = []
        for x in raw:
            x = str(x).strip().lower()
            if x not in self.FEELINGS:
                raise ValueError("Unknown feeling: %s." % x[:30])
            if x not in feelings:
                feelings.append(x)
        return {"date": date, "mood": scale("mood", True), "energy": scale("energy"), "stress": scale("stress"),
                "feelings": ",".join(feelings), "note": str(f.get("note") or "").strip()[:1500]}

    def add_wellbeing(self, **fields):
        f = self._clean_wellbeing(fields)
        wid, now = uuid.uuid4().hex, _now()
        with self.lock, self._db() as db:
            db.execute("INSERT INTO wellbeing (id, date, mood, energy, stress, feelings, note, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                       (wid, f["date"], f["mood"], f["energy"], f["stress"], f["feelings"], f["note"], now, now))
            self._log(db, wid, "wellbeing-added", "%s mood %d" % (f["date"], f["mood"]))
            return dict(db.execute("SELECT * FROM wellbeing WHERE id=?", (wid,)).fetchone())

    def list_wellbeing(self, deleted=False, limit=800):
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM wellbeing WHERE deleted_at IS %s ORDER BY date DESC, created_at DESC LIMIT ?" % ("NOT NULL" if deleted else "NULL"), (limit,))]

    def update_wellbeing(self, wid, **fields):
        with self.lock, self._db() as db:
            row = db.execute("SELECT * FROM wellbeing WHERE id=?", (wid,)).fetchone()
            if not row:
                return None
            merged = {k: row[k] for k in self.WELLBEING_FIELDS}
            merged.update({k: v for k, v in fields.items() if k in self.WELLBEING_FIELDS})
            f = self._clean_wellbeing(merged)
            db.execute("UPDATE wellbeing SET date=?, mood=?, energy=?, stress=?, feelings=?, note=?, updated_at=? WHERE id=?",
                       (f["date"], f["mood"], f["energy"], f["stress"], f["feelings"], f["note"], _now(), wid))
            self._log(db, wid, "wellbeing-edited", self._was(row, f, self.WELLBEING_FIELDS))
            return dict(db.execute("SELECT * FROM wellbeing WHERE id=?", (wid,)).fetchone())

    def set_wellbeing_deleted(self, wid, value):
        with self.lock, self._db() as db:
            if not db.execute("SELECT 1 FROM wellbeing WHERE id=?", (wid,)).fetchone():
                return None
            db.execute("UPDATE wellbeing SET deleted_at=?, updated_at=? WHERE id=?", (value, _now(), wid))
            self._log(db, wid, "wellbeing-deleted" if value else "wellbeing-restored")
            return dict(db.execute("SELECT * FROM wellbeing WHERE id=?", (wid,)).fetchone())

    def exercise_names(self):
        with self._db() as db:
            return [{"key": r["key"], "exercise": r["exercise"], "n": r["n"]} for r in db.execute(
                "SELECT s.key, MIN(s.exercise) exercise, COUNT(*) n FROM lift_sets s JOIN workouts w ON w.id=s.workout_id"
                " WHERE w.deleted_at IS NULL GROUP BY s.key ORDER BY n DESC")]

    # ---- analysis runs: when the analysis was last written, and whether anything changed since ----
    def record_run(self, source, status="ok", detail="", items=0, at=None):
        """at is when the run started, so anything added while it was running still counts as a change."""
        with self.lock, self._db() as db:
            db.execute("INSERT INTO analysis_runs (at, source, status, detail, items) VALUES (?,?,?,?,?)",
                       (at or _now(), str(source)[:80], status, str(detail)[:500], int(items)))

    def analysis_state(self):
        """The last good run and how many facts or documents changed after it. Analysis entries do not count."""
        with self._db() as db:
            last = db.execute("SELECT * FROM analysis_runs WHERE status='ok' ORDER BY id DESC LIMIT 1").fetchone()
            at = last["at"] if last else ""
            n = db.execute("SELECT COUNT(*) FROM entries WHERE kind != 'analysis' AND (created_at > ? OR updated_at > ?)",
                           (at, at)).fetchone()[0]
            n += db.execute("SELECT COUNT(*) FROM documents WHERE added_at > ? OR updated_at > ?", (at, at)).fetchone()[0]
            n += db.execute("SELECT COUNT(*) FROM workouts WHERE created_at > ? OR updated_at > ?", (at, at)).fetchone()[0]
            n += db.execute("SELECT COUNT(*) FROM activities WHERE created_at > ? OR updated_at > ?", (at, at)).fetchone()[0]
            n += db.execute("SELECT COUNT(*) FROM sleep_log WHERE created_at > ? OR updated_at > ?", (at, at)).fetchone()[0]
            n += db.execute("SELECT COUNT(*) FROM meals WHERE created_at > ? OR updated_at > ?", (at, at)).fetchone()[0]
            n += db.execute("SELECT COUNT(*) FROM wellbeing WHERE created_at > ? OR updated_at > ?", (at, at)).fetchone()[0]
        return {"last_run": dict(last) if last else None, "changes": n, "stale": last is None or n > 0}

    def fitness_state(self):
        """The latest fitness assessment and when numbers, workouts or sessions last changed after it."""
        with self._db() as db:
            last = db.execute("SELECT id, title, thread, created_at FROM entries WHERE kind='analysis' AND thread LIKE 'fitness-%'"
                              " AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 1").fetchone()
            at = last["created_at"] if last else ""
            times = [r[0] for r in (
                db.execute("SELECT MAX(updated_at) FROM entries WHERE metric IS NOT NULL AND kind != 'analysis' AND updated_at > ?", (at,)).fetchone(),
                db.execute("SELECT MAX(updated_at) FROM workouts WHERE updated_at > ?", (at,)).fetchone(),
                db.execute("SELECT MAX(updated_at) FROM activities WHERE updated_at > ?", (at,)).fetchone()) if r[0]]
        changed = max(times) if times else None
        return {"last": dict(last) if last else None, "changed_at": changed, "pending": changed is not None}

    def facts_text(self):
        """The record as plain lines for the analysis step: facts only, no analysis, no insurance."""
        out = []
        for e in reversed(self.list_entries()):
            if e["thread"] == "insurance":
                continue
            num = ""
            if e["metric"] and e["value"] is not None:
                num = " [%s=%g%s%s]" % (e["metric"], e["value"], "/%g" % e["value2"] if e["value2"] is not None else "",
                                       " " + e["unit"] if e["unit"] else "")
            out.append("%s%s | %s | %s | %s | %s | %s%s | %s" % (
                e["date"] or "undated", "~" if e["approx"] else "", e["kind"], e["region"], e["status"],
                "from a record" if e["basis"] == "record" else "self-reported", e["title"], num, e["details"]))
        wk = self.list_workouts(limit=60)
        if wk:
            out.append("WORKOUTS (most recent first, weights in kg; each line is exercise weight x reps x sets):")
            for w in wk:
                out.append("%s | %s%s" % (w["date"], "; ".join("%s %s x %d x %d" % (r["exercise"], "bodyweight" if r["weight_kg"] is None else "%g" % r["weight_kg"], r["reps"], r["sets"]) for r in w["rows"]),
                                         " | " + w["notes"] if w["notes"] else ""))
        acts = self.list_activities(limit=80)
        if acts:
            out.append("ACTIVITY SESSIONS (most recent first; distance in metres, intensity 1 easy to 10 all-out):")
            for a in acts:
                bits = ["%g min" % a["duration_min"] if a["duration_min"] else "", "%g m" % a["distance_m"] if a["distance_m"] else "",
                        "%d rounds of %g min" % (a["rounds"], a["round_min"]) if a["rounds"] and a["round_min"] else "",
                        "intensity %d" % a["intensity"] if a["intensity"] else "", "avg heart rate %d" % a["avg_hr"] if a["avg_hr"] else "",
                        a["detail"], a["notes"]]
                out.append("%s | %s | %s" % (a["date"], self.ACTIVITY_KINDS[a["kind"]], "; ".join(b for b in bits if b)))
        rows = self.list_sleep(limit=45)
        nights = [n for n in rows if not n["nap"]][:30]
        naps = [n for n in rows if n["nap"]][:15]
        if nights:
            out.append("SLEEP (last nights first; date is the morning woken up; bed time, wake time, hours, quality 1 poor to 5 great):")
            for n in nights:
                out.append("%s | %s to %s | %.1f h%s%s" % (n["date"], n["bed_time"], n["wake_time"], n["duration_min"] / 60,
                                                         " | quality %d" % n["quality"] if n["quality"] else "", " | " + n["notes"] if n["notes"] else ""))
        days = self.recent_diet_days(14)
        cfg = self.get_settings()
        src = cfg["sources"]

        def mark(k, text):
            return "%s [%s]" % (text, "set by the owner, keep as is" if src.get(k) == "owner" else "suggested earlier, may be updated" if src.get(k) == "claude" else "blank, fill in")
        out.append("DIET GOALS (note first, then the daily targets): " + "; ".join([
            "note: " + mark("diet_note", cfg["diet_note"] or "none"),
            mark("goal_calories", "about %s kcal a day" % cfg["goal_calories"] if cfg["goal_calories"] else "no calorie goal"),
            mark("goal_protein_g", "at least %s g protein a day" % cfg["goal_protein_g"] if cfg["goal_protein_g"] else "no protein goal"),
            mark("goal_sodium_mg", "at most %s mg sodium a day" % cfg["goal_sodium_mg"] if cfg["goal_sodium_mg"] else "no sodium goal")]))
        if days:
            out.append("DIET (what was eaten, newest day first; calories and protein are the owner's own rough numbers, blank if not given):")
            for date, d in days.items():
                out.append("%s | total about %s kcal, %s g protein, %s mg sodium%s%s" % (date, d["calories"] or "?", d["protein_g"] or "?", d["sodium_mg"] or "?",
                                                                         " (some numbers are estimates)" if d.get("estimated") else "",
                                                                         ", about %d %s spent on food" % (d["cost"], d["currency"]) if d["currency"] else ""))
                for m in d["meals"]:
                    cal = "%d kcal" % m["calories"] if m["calories"] is not None else "~%d kcal estimated" % m["est_calories"] if m["est_calories"] is not None else ""
                    pro = "%d g protein" % m["protein_g"] if m["protein_g"] is not None else "~%d g protein estimated" % m["est_protein_g"] if m["est_protein_g"] is not None else ""
                    sod = "%d mg sodium" % m["sodium_mg"] if m["sodium_mg"] is not None else "~%d mg sodium estimated" % m["est_sodium_mg"] if m["est_sodium_mg"] is not None else ""
                    cost = "~%d %s est." % (m["est_cost"], m["est_currency"]) if m["est_cost"] is not None else ""
                    out.append("  %s: %s%s" % (m["meal"], m["what"], " (" + ", ".join(x for x in (cal, pro, sod, cost) if x) + ")" if cal or pro or sod or cost else ""))
        mood = self.list_wellbeing(limit=30)
        if mood:
            out.append("WELLBEING (the owner's own check-ins, newest first; mood, energy and stress are 1 to 5, where 5 is great mood, high energy, high stress):")
            for w in mood:
                out.append("%s | mood %d%s%s%s%s" % (w["date"], w["mood"], ", energy %d" % w["energy"] if w["energy"] else "",
                                                   ", stress %d" % w["stress"] if w["stress"] else "",
                                                   " | " + w["feelings"].replace(",", ", ") if w["feelings"] else "", " | " + w["note"] if w["note"] else ""))
        if naps:
            out.append("NAPS (daytime sleep, not counted in the nights above; date, start, end, hours):")
            for n in naps:
                out.append("%s | %s to %s | %.1f h%s" % (n["date"], n["bed_time"], n["wake_time"], n["duration_min"] / 60, " | " + n["notes"] if n["notes"] else ""))
        return "\n".join(out)

    def changed_titles(self, since, limit=60):
        with self._db() as db:
            rows = db.execute("SELECT title FROM entries WHERE kind != 'analysis' AND deleted_at IS NULL AND"
                              " (created_at > ? OR updated_at > ?) ORDER BY created_at LIMIT ?", (since, since, limit)).fetchall()
            docs = db.execute("SELECT COALESCE(NULLIF(title,''), filename) t FROM documents WHERE deleted_at IS NULL AND"
                              " (added_at > ? OR updated_at > ?) LIMIT ?", (since, since, limit)).fetchall()
        return [r[0] for r in rows] + ["(document) " + r[0] for r in docs]

    def counts(self):
        with self._db() as db:
            row = db.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes FROM documents WHERE deleted_at IS NULL").fetchone()
        return {"documents": row["n"], "bytes": row["bytes"]}
