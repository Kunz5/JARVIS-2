"""File index: names + metadata only, in SQLite FTS5. Built on demand, never by polling.

Scope is the configured roots (Desktop, Documents, Downloads, ...) minus excluded directories.
A full refresh is one os.scandir walk; it yields to the user whenever the machine is busy.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any

from . import paths
from .db import DB

log = logging.getLogger("jarvis.index")

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, name TEXT NOT NULL, ext TEXT, dir TEXT,
  is_dir INTEGER, size INTEGER, mtime REAL, gen INTEGER);
CREATE INDEX IF NOT EXISTS files_mtime ON files(mtime);
CREATE INDEX IF NOT EXISTS files_ext ON files(ext);
CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(tokens, content='', tokenize='unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SPLIT = re.compile(r"[^0-9A-Za-zÀ-￿]+")

KINDS = {
    "pdf": ["pdf"], "pdfs": ["pdf"], "image": ["png", "jpg", "jpeg", "gif", "webp", "bmp", "svg", "heic"],
    "images": ["png", "jpg", "jpeg", "gif", "webp", "bmp", "svg", "heic"], "photos": ["png", "jpg", "jpeg", "heic"],
    "video": ["mp4", "mkv", "mov", "avi", "webm"], "videos": ["mp4", "mkv", "mov", "avi", "webm"],
    "document": ["doc", "docx", "odt", "rtf", "txt", "md", "pdf"],
    "documents": ["doc", "docx", "odt", "rtf", "txt", "md", "pdf"], "docs": ["doc", "docx", "odt", "rtf", "txt", "md"],
    "word": ["doc", "docx"], "spreadsheet": ["xls", "xlsx", "csv", "ods"], "spreadsheets": ["xls", "xlsx", "csv", "ods"],
    "excel": ["xls", "xlsx"], "presentation": ["ppt", "pptx", "key"], "presentations": ["ppt", "pptx", "key"],
    "powerpoint": ["ppt", "pptx"], "slides": ["ppt", "pptx"], "archive": ["zip", "rar", "7z", "tar", "gz"],
    "archives": ["zip", "rar", "7z", "tar", "gz"], "zips": ["zip"], "zip": ["zip"],
    "audio": ["mp3", "wav", "flac", "m4a", "ogg"], "music": ["mp3", "wav", "flac", "m4a", "ogg"],
    "code": ["py", "js", "ts", "java", "c", "cpp", "h", "cs", "go", "rs", "ino", "html", "css"],
    "python": ["py", "ipynb"], "installer": ["exe", "msi"], "installers": ["exe", "msi"],
    "3d": ["stl", "obj", "3mf", "gcode", "step"], "models": ["stl", "obj", "3mf", "step"],
}


def tokens(name: str) -> str:
    """'RoboticsReport_v2-final.pdf' -> 'robotics report v2 final pdf roboticsreport_v2-final.pdf'."""
    parts = [p for p in _SPLIT.split(_CAMEL.sub(" ", name)) if p]
    return " ".join(parts).lower() + " " + name.lower()


class FileIndex:
    def __init__(self, settings: Any):
        self.settings = settings
        self.db = DB(paths.index_path(), SCHEMA)
        self._lock = threading.Lock()
        self.refreshing = False

    # ------------------------------------------------------------------ status
    def stats(self) -> dict:
        n = self.db.one("SELECT COUNT(*) n FROM files")["n"]
        last = self.db.one("SELECT value FROM meta WHERE key='last_refresh'")
        took = self.db.one("SELECT value FROM meta WHERE key='last_duration'")
        return {"files": n, "last_refresh": float(last["value"]) if last else None,
                "last_duration_s": float(took["value"]) if took else None, "refreshing": self.refreshing,
                "roots": self.settings.get("index.roots", [])}

    def is_stale(self) -> bool:
        last = self.db.one("SELECT value FROM meta WHERE key='last_refresh'")
        if not last:
            return True
        return time.time() - float(last["value"]) > float(self.settings.get("index.stale_hours", 12)) * 3600

    # ------------------------------------------------------------------ refresh
    def refresh(self, cancel: threading.Event | None = None, busy: Any = None, progress: Any = None) -> dict:
        """Walk the roots and reconcile. Safe to cancel at any point: a cancelled run only ever
        adds/updates rows, it never deletes (deletion needs a complete walk)."""
        if not self._lock.acquire(blocking=False):
            return {"skipped": "a refresh is already running"}
        self.refreshing = True
        started = time.time()
        try:
            roots = [os.path.abspath(r) for r in self.settings.get("index.roots", []) if os.path.isdir(r)]
            exclude = {e.lower() for e in self.settings.get("index.exclude_dirs", [])}
            limit = int(self.settings.get("index.max_files", 400000))
            gen = time.time_ns() // 1000   # unique per run, even for back-to-back refreshes
            seen = 0
            batch: list[tuple] = []
            c = self.db.conn()
            complete = True
            stack = list(roots)
            visited: set[str] = set()
            while stack:
                if cancel is not None and cancel.is_set():
                    complete = False
                    break
                d = stack.pop()
                key = os.path.normcase(d)
                if key in visited:
                    continue
                visited.add(key)
                try:
                    with os.scandir(d) as it:
                        entries = list(it)
                except OSError:
                    continue
                for e in entries:
                    try:
                        is_dir = e.is_dir(follow_symlinks=False)
                        if is_dir:
                            if e.name.lower() in exclude or e.name.startswith("."):
                                continue
                            if not e.is_symlink():
                                stack.append(e.path)
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    ext = "" if is_dir else os.path.splitext(e.name)[1][1:].lower()
                    batch.append((e.path, e.name, ext, d, int(is_dir), st.st_size, st.st_mtime, gen))
                    seen += 1
                if len(batch) >= 2000:
                    self._flush(c, batch)
                    batch = []
                    if progress:
                        progress(f"indexed {seen:,} items")
                    if busy is not None and busy():
                        time.sleep(0.25)  # the user is doing something heavy: get out of the way
                if seen >= limit:
                    complete = False
                    break
            self._flush(c, batch)
            removed = 0
            if complete:
                c.execute("BEGIN")
                stale = c.execute("SELECT id, name FROM files WHERE gen<>?", (gen,)).fetchall()
                for row in stale:
                    c.execute("INSERT INTO files_fts(files_fts, rowid, tokens) VALUES('delete', ?, ?)",
                              (row["id"], tokens(row["name"])))
                c.execute("DELETE FROM files WHERE gen<>?", (gen,))
                c.execute("COMMIT")
                removed = len(stale)
                self.db.run("INSERT OR REPLACE INTO meta VALUES('last_refresh', ?)", (str(time.time()),))
            took = time.time() - started
            self.db.run("INSERT OR REPLACE INTO meta VALUES('last_duration', ?)", (str(round(took, 2)),))
            return {"indexed": seen, "removed": removed, "complete": complete, "seconds": round(took, 2)}
        finally:
            self.refreshing = False
            self._lock.release()

    def _flush(self, c: Any, batch: list[tuple]) -> None:
        if not batch:
            return
        c.execute("BEGIN")
        for row in batch:
            old = c.execute("SELECT id, name FROM files WHERE path=?", (row[0],)).fetchone()
            if old:
                c.execute("UPDATE files SET size=?, mtime=?, gen=? WHERE id=?", (row[5], row[6], row[7], old["id"]))
            else:
                cur = c.execute("INSERT INTO files(path,name,ext,dir,is_dir,size,mtime,gen) VALUES(?,?,?,?,?,?,?,?)", row)
                c.execute("INSERT INTO files_fts(rowid, tokens) VALUES(?, ?)", (cur.lastrowid, tokens(row[1])))
        c.execute("COMMIT")

    def forget(self, path: str) -> None:
        row = self.db.one("SELECT id, name FROM files WHERE path=?", (path,))
        if row:
            self.db.run("INSERT INTO files_fts(files_fts, rowid, tokens) VALUES('delete', ?, ?)",
                        (row["id"], tokens(row["name"])))
            self.db.run("DELETE FROM files WHERE id=?", (row["id"],))

    # ------------------------------------------------------------------ search
    def search(self, query: str = "", exts: list[str] | None = None, under: str | None = None,
               modified_after: float | None = None, modified_before: float | None = None,
               dirs_only: bool = False, limit: int = 20) -> list[dict]:
        where, params = [], []
        terms = [t for t in _SPLIT.split(_CAMEL.sub(" ", query)) if t]
        sql = "SELECT f.path, f.name, f.ext, f.dir, f.is_dir, f.size, f.mtime FROM files f"
        if terms:
            match = " AND ".join('"' + t.lower().replace('"', "") + '"*' for t in terms)
            sql += " JOIN files_fts ON files_fts.rowid = f.id"
            where.append("files_fts MATCH ?")
            params.append(match)
        if exts:
            where.append(f"f.ext IN ({','.join('?' * len(exts))})")
            params += [e.lower().lstrip(".") for e in exts]
        if under:
            where.append("(f.dir = ? OR f.dir LIKE ? ESCAPE '|')")
            base = os.path.abspath(under)
            params += [base, base.replace("|", "||").replace("%", "|%").replace("_", "|_").rstrip("\\") + "\\%"]
        if modified_after:
            where.append("f.mtime >= ?")
            params.append(modified_after)
        if modified_before:
            where.append("f.mtime <= ?")
            params.append(modified_before)
        if dirs_only:
            where.append("f.is_dir = 1")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY f.mtime DESC LIMIT ?"
        params.append(max(limit * 8, 80) if terms else limit)
        try:
            rows = self.db.all(sql, params)
        except Exception:  # malformed FTS query: degrade to no results rather than fail the palette
            log.exception("index search failed")
            return []
        if terms:
            q = query.lower().strip()
            now = time.time()

            def score(r: dict) -> float:
                name = r["name"].lower()
                stem = os.path.splitext(name)[0]
                s = 0.0
                if stem == q or name == q:
                    s += 100
                elif stem.startswith(q):
                    s += 60
                elif q in name:
                    s += 35
                s += max(0.0, 25 - (now - r["mtime"]) / 86400 / 6)   # recency: fades over ~5 months
                s -= len(name) / 40
                s -= r["path"].count("\\") * 0.8                      # shallower is usually what is meant
                return s

            rows.sort(key=score, reverse=True)
        return rows[:limit]
