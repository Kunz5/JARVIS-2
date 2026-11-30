"""File tools: search, read, organise. Nothing is deleted permanently and nothing is overwritten
without approval; every move is journaled so it can be undone."""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shutil
import time
import zipfile
from typing import Any

from .. import win32
from ..index import KINDS
from ..permissions import PermissionDenied, Tier, check_path
from . import Ctx, Result, ToolError, tool

_EXEC_EXT = {".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".msi", ".lnk", ".scr", ".com", ".hta",
             ".wsf", ".jar", ".reg", ".py", ".pyw", ".sh", ".url", ".cpl", ".msc", ".appref-ms"}
_TEXT_LIMIT = 2_000_000

CATEGORIES = {
    "Documents": ["pdf", "doc", "docx", "odt", "rtf", "txt", "md", "epub"],
    "Spreadsheets": ["xls", "xlsx", "csv", "ods"],
    "Presentations": ["ppt", "pptx", "key"],
    "Images": ["png", "jpg", "jpeg", "gif", "webp", "bmp", "svg", "heic", "ico"],
    "Videos": ["mp4", "mkv", "mov", "avi", "webm"],
    "Audio": ["mp3", "wav", "flac", "m4a", "ogg"],
    "Archives": ["zip", "rar", "7z", "tar", "gz"],
    "Installers": ["exe", "msi", "apk"],
    "Code": ["py", "js", "ts", "java", "c", "cpp", "h", "cs", "go", "rs", "ino", "html", "css", "json", "ipynb"],
    "3D": ["stl", "obj", "3mf", "gcode", "step"],
}
_EXT_CATEGORY = {e: c for c, exts in CATEGORIES.items() for e in exts}


def _guard(ctx: Ctx, path: str, write: bool = False) -> str:
    try:
        return check_path(ctx.rt.settings, path, write, ctx.origin)
    except PermissionDenied as e:
        raise ToolError(str(e), "permission")


def _entry(path: str) -> dict:
    st = os.stat(path)
    return {"path": path, "name": os.path.basename(path), "is_dir": os.path.isdir(path),
            "size": st.st_size, "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))}


def _fmt(rows: list[dict]) -> list[dict]:
    return [{"path": r["path"], "name": r["name"], "is_dir": bool(r["is_dir"]), "size": r["size"],
             "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["mtime"]))} for r in rows]


# ---------------------------------------------------------------- search / read
@tool("file_search", "Search the file index by name. Optional filters: kind (pdf, images, documents, "
      "code, ...), extensions, folder, modified within N days. Returns newest/best matches first.",
      Tier.READ, group="files",
      params={"query": {"type": "string", "default": ""}, "kind": {"type": "string"},
              "extensions": {"type": "array", "items": {"type": "string"}},
              "folder": {"type": "string"}, "modified_within_days": {"type": "number", "minimum": 0},
              "folders_only": {"type": "boolean", "default": False},
              "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 200}})
def file_search(ctx: Ctx, query: str = "", kind: str | None = None, extensions: list | None = None,
                folder: str | None = None, modified_within_days: float | None = None,
                folders_only: bool = False, limit: int = 20) -> Result:
    idx = ctx.rt.index
    if idx.stats()["files"] == 0:
        ctx.progress("building the file index for the first time")
        idx.refresh(cancel=ctx.cancel, progress=ctx.progress)
    exts = [str(e) for e in (extensions or [])]
    if kind:
        if kind.lower() not in KINDS:
            raise ToolError(f"unknown kind '{kind}'. Known: {', '.join(sorted(KINDS))}", "invalid_input")
        exts += KINDS[kind.lower()]
    under = _guard(ctx, folder) if folder else None
    after = time.time() - modified_within_days * 86400 if modified_within_days else None
    rows = idx.search(query, exts or None, under, after, None, folders_only, limit)
    rows = [r for r in rows if os.path.exists(r["path"])]
    if ctx.origin in ("ai", "agent"):
        from ..permissions import is_sensitive
        rows = [r for r in rows if not is_sensitive(r["path"])]
    return Result({"count": len(rows), "results": _fmt(rows)}, verified=True,
                  evidence=f"{len(rows)} existing file(s) matched")


@tool("file_list", "List the contents of a folder.", Tier.READ, group="files",
      params={"path": {"type": "string"}, "limit": {"type": "integer", "default": 200, "maximum": 2000}},
      required=["path"])
def file_list(ctx: Ctx, path: str, limit: int = 200) -> Result:
    p = _guard(ctx, path)
    if not os.path.isdir(p):
        raise ToolError(f"not a folder: {p}", "not_found")
    items = []
    with os.scandir(p) as it:
        for e in sorted(it, key=lambda x: (not x.is_dir(), x.name.lower())):
            try:
                st = e.stat()
            except OSError:
                continue
            items.append({"name": e.name, "is_dir": e.is_dir(), "size": st.st_size,
                          "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
            if len(items) >= limit:
                break
    return Result({"path": p, "count": len(items), "items": items}, verified=True, evidence="folder read")


@tool("file_read", "Read a text file (UTF-8; binary files are refused). Use max_chars/offset for large files.",
      Tier.READ, group="files",
      params={"path": {"type": "string"}, "max_chars": {"type": "integer", "default": 20000, "maximum": 100000},
              "offset": {"type": "integer", "default": 0, "minimum": 0}}, required=["path"])
def file_read(ctx: Ctx, path: str, max_chars: int = 20000, offset: int = 0) -> Result:
    p = _guard(ctx, path)
    if not os.path.isfile(p):
        raise ToolError(f"no such file: {p}", "not_found")
    size = os.path.getsize(p)
    with open(p, "rb") as f:
        head = f.read(4096)
        if b"\x00" in head:
            raise ToolError("this looks like a binary file; only text files can be read", "invalid_input")
        f.seek(0)
        data = f.read(min(size, _TEXT_LIMIT))
    text = data.decode("utf-8", errors="replace")
    chunk = text[offset:offset + max_chars]
    return Result({"path": p, "size": size, "offset": offset, "returned_chars": len(chunk),
                   "truncated": offset + max_chars < len(text), "content": chunk},
                  verified=True, evidence=f"read {len(chunk)} chars")


@tool("file_grep", "Search inside text files under a folder for a literal string or regex. "
      "Bounded: skips binaries and big files, stops after max_matches.", Tier.READ, group="files", timeout=90,
      params={"folder": {"type": "string"}, "pattern": {"type": "string"}, "regex": {"type": "boolean", "default": False},
              "glob": {"type": "string", "default": "*"},
              "max_matches": {"type": "integer", "default": 50, "maximum": 500}},
      required=["folder", "pattern"])
def file_grep(ctx: Ctx, folder: str, pattern: str, regex: bool = False, glob: str = "*", max_matches: int = 50) -> Result:
    root = _guard(ctx, folder)
    if not os.path.isdir(root):
        raise ToolError(f"not a folder: {root}", "not_found")
    try:
        rx = re.compile(pattern if regex else re.escape(pattern), re.IGNORECASE)
    except re.error as e:
        raise ToolError(f"bad regex: {e}", "invalid_input")
    exclude = {e.lower() for e in ctx.rt.settings.get("index.exclude_dirs", [])}
    matches, scanned = [], 0
    for dirpath, dirs, files in os.walk(root):
        ctx.check_cancel()
        dirs[:] = [d for d in dirs if d.lower() not in exclude and not d.startswith(".")]
        for name in files:
            if not fnmatch.fnmatch(name.lower(), glob.lower()):
                continue
            fp = os.path.join(dirpath, name)
            try:
                if os.path.getsize(fp) > 1_500_000:
                    continue
                with open(fp, "rb") as f:
                    raw = f.read()
            except OSError:
                continue
            if b"\x00" in raw[:2048]:
                continue
            scanned += 1
            for n, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    matches.append({"path": fp, "line": n, "text": line.strip()[:240]})
                    if len(matches) >= max_matches:
                        return Result({"matches": matches, "files_scanned": scanned, "truncated": True},
                                      verified=True, evidence=f"{len(matches)} match(es)")
    return Result({"matches": matches, "files_scanned": scanned, "truncated": False},
                  verified=True, evidence=f"{len(matches)} match(es) in {scanned} file(s)")


# ---------------------------------------------------------------- open / reveal
def _open_tier(rt: Any, args: dict) -> Tier:
    ext = os.path.splitext(str(args.get("path", "")))[1].lower()
    return Tier.CONSEQUENTIAL if ext in _EXEC_EXT else Tier.REVERSIBLE


@tool("file_open", "Open a file or folder with its default application. Opening anything executable "
      "(exe, scripts, shortcuts) needs approval.", Tier.REVERSIBLE, group="files", tier_fn=_open_tier,
      params={"path": {"type": "string"}}, required=["path"],
      explain=lambda rt, a: {"summary": f"Run {a['path']}", "affected": [a["path"]],
                             "risk": "This file is executable; opening it runs code.", "reversible": False})
def file_open(ctx: Ctx, path: str) -> Result:
    p = _guard(ctx, path)
    if not os.path.exists(p):
        raise ToolError(f"no such file or folder: {p}", "not_found")
    before = {w["hwnd"] for w in win32.list_windows()}
    fg = win32.foreground_hwnd()
    try:
        os.startfile(p)  # noqa: S606 — ShellExecute "open"; tier/approval already enforced by the engine
    except OSError as e:
        raise ToolError(f"Windows could not open it: {e.strerror or e}", "external")
    ok, why = _await_window(ctx, before, fg, 5.0)
    return Result({"opened": p}, verified=ok, evidence=why)


def _await_window(ctx: Ctx, before: set[int], fg_before: int, seconds: float) -> tuple[bool, str]:
    """Evidence that something actually appeared: a new top-level window or a foreground change."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if ctx.cancel.wait(0.25):
            break
        now = win32.list_windows()
        new = [w for w in now if w["hwnd"] not in before]
        if new:
            return True, f"new window: {new[0]['title'][:80]} ({new[0]['process']})"
        fg = win32.foreground_hwnd()
        if fg and fg != fg_before:
            title = next((w["title"] for w in now if w["hwnd"] == fg), "")
            return True, f"foreground changed to: {title[:80]}"
    return False, "no new window appeared within the wait"


@tool("file_reveal", "Show a file or folder in File Explorer, selected.", Tier.REVERSIBLE, group="files",
      params={"path": {"type": "string"}}, required=["path"])
def file_reveal(ctx: Ctx, path: str) -> Result:
    import subprocess
    p = _guard(ctx, path)
    if not os.path.exists(p):
        raise ToolError(f"no such file or folder: {p}", "not_found")
    subprocess.Popen(["explorer.exe", f"/select,{p}"])  # noqa: S603 — fixed binary, validated path
    return Result({"revealed": p}, verified=None, evidence="Explorer asked to select the item")


# ---------------------------------------------------------------- create / write
def _write_tier(rt: Any, args: dict) -> Tier:
    p = os.path.abspath(os.path.expanduser(str(args.get("path", ""))))
    return Tier.CONSEQUENTIAL if os.path.exists(p) else Tier.REVERSIBLE


@tool("file_write", "Create a text file. Overwriting an existing file needs approval and keeps a backup.",
      Tier.REVERSIBLE, group="files", tier_fn=_write_tier,
      params={"path": {"type": "string"}, "content": {"type": "string", "maxLength": 2_000_000}},
      required=["path", "content"],
      explain=lambda rt, a: {"summary": f"Overwrite {a['path']}", "affected": [a["path"]],
                             "risk": "Existing contents are replaced (a backup copy is kept).", "reversible": True})
def file_write(ctx: Ctx, path: str, content: str) -> Result:
    from .. import paths as jpaths
    p = _guard(ctx, path, write=True)
    backup = None
    if os.path.isdir(p):
        raise ToolError("that path is a folder", "invalid_input")
    if os.path.exists(p):
        backup = str(jpaths.sub("backups") / f"{int(time.time())}_{os.path.basename(p)}")
        shutil.copy2(p, backup)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".jarvis-tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    os.replace(tmp, p)
    with open(p, "r", encoding="utf-8", newline="") as f:
        ok = f.read() == content
    return Result({"path": p, "bytes": os.path.getsize(p), "backup": backup}, verified=ok,
                  evidence="file re-read and contents match" if ok else "contents differ after write")


@tool("folder_create", "Create a folder (and parents).", Tier.REVERSIBLE, group="files",
      params={"path": {"type": "string"}}, required=["path"])
def folder_create(ctx: Ctx, path: str) -> Result:
    p = _guard(ctx, path, write=True)
    os.makedirs(p, exist_ok=True)
    return Result({"path": p}, verified=os.path.isdir(p), evidence="folder exists")


# ---------------------------------------------------------------- move / copy / delete
def _unique(dst: str) -> str:
    if not os.path.exists(dst):
        return dst
    stem, ext = os.path.splitext(dst)
    n = 2
    while os.path.exists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


def _move_one(ctx: Ctx, src: str, dst: str) -> str:
    s, d = _guard(ctx, src, write=True), _guard(ctx, dst, write=True)
    if not os.path.exists(s):
        raise ToolError(f"no such file: {s}", "not_found")
    if os.path.isdir(d):
        d = os.path.join(d, os.path.basename(s))
    d = _unique(d)  # never overwrite
    os.makedirs(os.path.dirname(d), exist_ok=True)
    shutil.move(s, d)
    ctx.rt.db.run("INSERT INTO journal(task_id,ts,op,src,dst) VALUES(?,?,?,?,?)",
                  (ctx.task_id, time.time(), "move", s, d))
    ctx.rt.index.forget(s)
    return d


@tool("file_move", "Move or rename one file/folder. Never overwrites (adds ' (2)'). Undoable with file_undo.",
      Tier.REVERSIBLE, group="files",
      params={"source": {"type": "string"}, "destination": {"type": "string"}}, required=["source", "destination"])
def file_move(ctx: Ctx, source: str, destination: str) -> Result:
    d = _move_one(ctx, source, destination)
    ok = os.path.exists(d) and not os.path.exists(os.path.abspath(os.path.expanduser(source)))
    return Result({"moved_to": d}, verified=ok, evidence="destination exists and source is gone" if ok else "unexpected state")


@tool("file_copy", "Copy one file. Never overwrites.", Tier.REVERSIBLE, group="files",
      params={"source": {"type": "string"}, "destination": {"type": "string"}}, required=["source", "destination"])
def file_copy(ctx: Ctx, source: str, destination: str) -> Result:
    s, d = _guard(ctx, source), _guard(ctx, destination, write=True)
    if not os.path.isfile(s):
        raise ToolError(f"no such file: {s}", "not_found")
    if os.path.isdir(d):
        d = os.path.join(d, os.path.basename(s))
    d = _unique(d)
    os.makedirs(os.path.dirname(d), exist_ok=True)
    shutil.copy2(s, d)
    ok = os.path.getsize(d) == os.path.getsize(s)
    return Result({"copied_to": d}, verified=ok, evidence="copy exists with matching size")


@tool("file_batch_move", "Move many files in one approved operation. Each item is {source, destination}. "
      "Always needs approval; journaled and undoable with file_undo.", Tier.CONSEQUENTIAL, group="files", timeout=600,
      params={"moves": {"type": "array", "maxItems": 5000, "items": {"type": "object"}}}, required=["moves"],
      explain=lambda rt, a: {
          "summary": f"Move {len(a['moves'])} file(s)",
          "affected": [f"{m.get('source')}  →  {m.get('destination')}" for m in a["moves"][:400]],
          "risk": "Files change location. Nothing is deleted or overwritten; the whole batch can be undone.",
          "reversible": True})
def file_batch_move(ctx: Ctx, moves: list) -> Result:
    done, errors = [], []
    for i, m in enumerate(moves):
        ctx.check_cancel()
        if not isinstance(m, dict) or "source" not in m or "destination" not in m:
            errors.append({"item": i, "error": "each move needs source and destination"})
            continue
        try:
            done.append({"source": m["source"], "destination": _move_one(ctx, str(m["source"]), str(m["destination"]))})
        except (ToolError, OSError) as e:
            errors.append({"source": m.get("source"), "error": str(e)})
        if i % 25 == 0:
            ctx.progress(f"moved {len(done)} of {len(moves)}")
    present = sum(1 for d in done if os.path.exists(d["destination"]))
    if not done and errors:
        raise ToolError(f"no files could be moved: {errors[0]['error']}", "external")
    return Result({"moved": len(done), "failed": len(errors), "errors": errors[:50], "undo_task_id": ctx.task_id},
                  verified=present == len(done) and not errors,
                  evidence=f"{present}/{len(done)} destinations exist; {len(errors)} failed")


@tool("file_undo", "Undo the file moves made by a previous task (most recent first).", Tier.CONSEQUENTIAL,
      group="files", timeout=600, params={"task_id": {"type": "string"}}, required=["task_id"],
      explain=lambda rt, a: {"summary": f"Undo file moves from task {a['task_id']}", "reversible": True,
                             "affected": [f"{r['dst']}  →  {r['src']}" for r in rt.db.all(
                                 "SELECT src,dst FROM journal WHERE task_id=? AND undone=0 ORDER BY id DESC LIMIT 400",
                                 (a["task_id"],))]})
def file_undo(ctx: Ctx, task_id: str) -> Result:
    rows = ctx.rt.db.all("SELECT * FROM journal WHERE task_id=? AND undone=0 ORDER BY id DESC", (task_id,))
    if not rows:
        raise ToolError("nothing to undo for that task", "not_found")
    restored, errors = 0, []
    for r in rows:
        ctx.check_cancel()
        try:
            if not os.path.exists(r["dst"]):
                raise OSError("moved file is no longer there")
            if os.path.exists(r["src"]):
                raise OSError("something now exists at the original location")
            os.makedirs(os.path.dirname(r["src"]), exist_ok=True)
            shutil.move(r["dst"], r["src"])
            ctx.rt.db.run("UPDATE journal SET undone=1 WHERE id=?", (r["id"],))
            restored += 1
        except OSError as e:
            errors.append({"path": r["dst"], "error": str(e)})
    return Result({"restored": restored, "failed": len(errors), "errors": errors[:50]},
                  verified=not errors, evidence=f"{restored} file(s) back at their original paths")


@tool("file_delete", "Send a file or folder to the Recycle Bin (recoverable). Always needs approval.",
      Tier.DESTRUCTIVE, group="files", params={"path": {"type": "string"}}, required=["path"],
      explain=lambda rt, a: {"summary": f"Delete {a['path']} (to Recycle Bin)", "affected": [a["path"]],
                             "risk": "Removed from its folder. Recoverable from the Recycle Bin until that is emptied.",
                             "reversible": True})
def file_delete(ctx: Ctx, path: str) -> Result:
    p = _guard(ctx, path, write=True)
    if not os.path.exists(p):
        raise ToolError(f"no such file or folder: {p}", "not_found")
    try:
        win32.recycle(p)
    except OSError as e:
        raise ToolError(str(e), "external")
    ctx.rt.index.forget(p)
    gone = not os.path.exists(p)
    return Result({"recycled": p}, verified=gone, evidence="path no longer exists" if gone else "path still exists")


# ---------------------------------------------------------------- organise
def _hash(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _dupes(ctx: Ctx, files: list[str]) -> list[list[str]]:
    by_size: dict[int, list[str]] = {}
    for f in files:
        try:
            by_size.setdefault(os.path.getsize(f), []).append(f)
        except OSError:
            pass
    groups = []
    for size, same in by_size.items():
        if size == 0 or len(same) < 2:
            continue
        by_hash: dict[str, list[str]] = {}
        for f in same:
            ctx.check_cancel()
            try:
                by_hash.setdefault(_hash(f), []).append(f)
            except OSError:
                pass
        groups += [sorted(g, key=lambda p: (len(os.path.basename(p)), os.path.getmtime(p))) for g in by_hash.values() if len(g) > 1]
    return groups


@tool("file_duplicates", "Find byte-identical duplicate files in a folder (size, then SHA-256). Read-only.",
      Tier.READ, group="files", timeout=300,
      params={"folder": {"type": "string"}, "recursive": {"type": "boolean", "default": False}}, required=["folder"])
def file_duplicates(ctx: Ctx, folder: str, recursive: bool = False) -> Result:
    root = _guard(ctx, folder)
    if not os.path.isdir(root):
        raise ToolError(f"not a folder: {root}", "not_found")
    files = []
    for dirpath, dirs, names in os.walk(root):
        files += [os.path.join(dirpath, n) for n in names]
        if not recursive:
            break
    groups = _dupes(ctx, files)
    wasted = sum(os.path.getsize(g[0]) * (len(g) - 1) for g in groups)
    return Result({"groups": groups[:200], "group_count": len(groups), "wasted_bytes": wasted},
                  verified=True, evidence=f"hashed candidates among {len(files)} file(s)")


@tool("folder_organize_plan", "Propose (do not perform) an organisation of a folder's loose files into "
      "category subfolders, with duplicates listed separately. Feed `moves` to file_batch_move to apply.",
      Tier.READ, group="files", timeout=300,
      params={"folder": {"type": "string"}, "older_than_days": {"type": "number", "default": 0, "minimum": 0}},
      required=["folder"])
def folder_organize_plan(ctx: Ctx, folder: str, older_than_days: float = 0) -> Result:
    root = _guard(ctx, folder, write=True)
    if not os.path.isdir(root):
        raise ToolError(f"not a folder: {root}", "not_found")
    cutoff = time.time() - older_than_days * 86400
    loose = []
    with os.scandir(root) as it:
        for e in it:
            if e.is_file() and not e.name.startswith(".") and e.name.lower() != "desktop.ini":
                if e.name.endswith((".crdownload", ".part", ".tmp")):
                    continue  # downloads still in flight
                if older_than_days and e.stat().st_mtime > cutoff:
                    continue
                loose.append(e.path)
    moves, summary = [], {}
    for f in sorted(loose):
        cat = _EXT_CATEGORY.get(os.path.splitext(f)[1][1:].lower(), "Other")
        moves.append({"source": f, "destination": os.path.join(root, cat, os.path.basename(f))})
        summary[cat] = summary.get(cat, 0) + 1
    dup = _dupes(ctx, loose)
    return Result({"folder": root, "file_count": len(loose), "by_category": summary, "moves": moves,
                   "duplicate_groups": dup[:100],
                   "note": "Nothing has been changed. Duplicates are reported only; none are deleted."},
                  verified=True, evidence=f"planned {len(moves)} move(s); folder untouched")


@tool("archive_extract", "Extract a .zip into a new folder next to it (or a given folder). "
      "Refuses entries that would escape the destination.", Tier.REVERSIBLE, group="files", timeout=600,
      params={"path": {"type": "string"}, "destination": {"type": "string"}}, required=["path"])
def archive_extract(ctx: Ctx, path: str, destination: str | None = None) -> Result:
    src = _guard(ctx, path)
    if not zipfile.is_zipfile(src):
        raise ToolError("only .zip archives are supported", "invalid_input")
    dest = _guard(ctx, destination or _unique(os.path.splitext(src)[0]), write=True)
    base = os.path.realpath(dest)
    with zipfile.ZipFile(src) as z:
        infos = z.infolist()
        if sum(i.file_size for i in infos) > 20 * 1024 ** 3 or len(infos) > 100_000:
            raise ToolError("archive is too large to extract automatically", "invalid_input")
        for i in infos:
            target = os.path.realpath(os.path.join(base, i.filename))
            if not (target == base or target.startswith(base + os.sep)):
                raise ToolError(f"archive entry escapes the destination: {i.filename}", "permission")
        os.makedirs(base, exist_ok=True)
        for n, i in enumerate(infos):
            ctx.check_cancel()
            z.extract(i, base)
            if n % 200 == 0:
                ctx.progress(f"extracted {n} of {len(infos)}")
    count = sum(len(f) for _, _, f in os.walk(base))
    return Result({"extracted_to": base, "files": count}, verified=count > 0 or not infos,
                  evidence=f"{count} file(s) present in destination")


@tool("pdf_merge", "Combine several PDF files into one new PDF, in the order given. Never overwrites.",
      Tier.REVERSIBLE, group="files", timeout=300,
      params={"paths": {"type": "array", "items": {"type": "string"}, "maxItems": 300},
              "output": {"type": "string"}}, required=["paths", "output"])
def pdf_merge(ctx: Ctx, paths: list, output: str) -> Result:
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:
        raise ToolError("PDF support is not installed", "unavailable")
    if not output.lower().endswith(".pdf"):
        output += ".pdf"
    dest = _unique(_guard(ctx, output, write=True))
    writer, pages, skipped = PdfWriter(), 0, []
    for p in paths:
        ctx.check_cancel()
        src = _guard(ctx, str(p))
        try:
            reader = PdfReader(src)
            for page in reader.pages:
                writer.add_page(page)
            pages += len(reader.pages)
        except Exception as e:  # noqa: BLE001 — a broken or encrypted file is reported, the rest still merge
            skipped.append({"path": src, "error": str(e)[:120]})
    if not pages:
        raise ToolError("none of the files could be read as PDFs", "invalid_input")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        writer.write(f)
    ok = len(PdfReader(dest).pages) == pages
    return Result({"saved_to": dest, "pages": pages, "files_merged": len(paths) - len(skipped), "skipped": skipped},
                  verified=ok, evidence=f"new PDF has {pages} pages" if ok else "page count does not match")


@tool("send_to_phone", "Send a file from this laptop to the user's phone (their paired Telegram chat).",
      Tier.REVERSIBLE, group="files", private=True, timeout=180,
      params={"path": {"type": "string"}, "caption": {"type": "string", "maxLength": 900}}, required=["path"])
def send_to_phone(ctx: Ctx, path: str, caption: str = "") -> Result:
    p = _guard(ctx, path)
    if not os.path.isfile(p):
        raise ToolError(f"no such file: {p}", "not_found")
    if os.path.getsize(p) > 49 * 1024 * 1024:
        raise ToolError("Telegram only accepts files up to 50 MB", "invalid_input")
    try:
        ctx.rt.telegram.send_file(p, caption)
    except RuntimeError as e:
        raise ToolError(str(e), "external")
    return Result({"sent": os.path.basename(p), "bytes": os.path.getsize(p)}, verified=True, evidence="Telegram accepted the file")
