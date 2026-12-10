"""Claude Code 原生 session(jsonl)— 本來就是 Claude 格式,讀進來即可。"""
from __future__ import annotations
import json
from itertools import islice
from pathlib import Path

from . import _lookup_files, _record_project, is_internal_cluster_workspace, resolve_project
from ..artifacts import path_key, scratch_dirs_in
from ..parse import read_jsonl, session_id


def _project(src_path, cwd):
    parent = Path(src_path).parent
    fallback = str(parent) if not cwd and parent.parent.name == "projects" else None
    return resolve_project(cwd=cwd or fallback)


def lookup_projects(search_roots=None) -> dict[str, str]:
    defaults = (Path.home() / ".claude" / "projects",) if search_roots is None else ()
    result = {}
    pattern = "*/*.jsonl" if search_roots is None else "**/*.jsonl"
    for path in _lookup_files(search_roots, defaults, pattern):
        sid = cwd = ""
        try:
            with path.open(encoding="utf-8") as stream:
                for line in islice(stream, 50):
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(record, dict):
                        sid = sid or record.get("sessionId")
                        candidate = record.get("cwd")
                        if not cwd and isinstance(candidate, str) and candidate.strip():
                            cwd = candidate
                        if sid and cwd:
                            break
        except (OSError, UnicodeError):
            continue
        if project := _project(path, cwd):
            _record_project(result, project, path.stem, sid if isinstance(sid, str) else "")
    return {sid: project for sid, project in result.items() if project}


def load(src_path):
    """→ (records, meta)。meta.date = 第一筆 timestamp;session_id 供去重;title 留空。"""
    records = read_jsonl(src_path)
    date = ""
    scratch_dirs = {}
    for r in records:
        if not isinstance(r, dict):
            continue
        date = date or r.get("timestamp") or ""
        for directory in scratch_dirs_in(r):
            scratch_dirs.setdefault(path_key(directory), directory)
    cwd = next((r["cwd"] for r in records
                if isinstance(r, dict) and isinstance(r.get("cwd"), str) and r["cwd"].strip()), "")
    internal = (is_internal_cluster_workspace(cwd)
                or is_internal_cluster_workspace(Path(src_path).parent.name))
    return records, {"date": date, "title": "", "session_id": session_id(records),
                     "project": "" if internal else _project(src_path, cwd),
                     "internal_cluster": internal,
                     "scratch_dirs": list(scratch_dirs.values())}
