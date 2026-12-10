"""來源偵測 + 載入。回傳 (records[Claude格式], meta{date,title})。"""
from __future__ import annotations
import json
import os
import re
import stat
from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ..slugs import project_slug

SOURCE_DIRS = {"claude": "Claude", "copilot": "Copilot", "codex": "Codex", "agy": "Agy"}
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_SLUG_SOURCE_RE = re.compile(
    rf"^(?:\d{{4}}-\d{{2}}(?:-\d{{2}})?-)?({'|'.join(SOURCE_DIRS)})(?:-|$)",
    re.IGNORECASE,
)


def uri_to_path(raw: str | None) -> str:
    if not isinstance(raw, str):
        return ""
    path = raw.strip()
    if "://" in path:
        try:
            uri = urlsplit(path)
        except ValueError:
            return ""
        if uri.scheme not in ("file", "vscode-remote"):
            return ""
        path = unquote(uri.path)
        if uri.scheme == "file" and uri.netloc.lower() not in ("", "localhost"):
            path = f"//{uri.netloc}{path}"
        elif re.match(r"^/[a-z]:", path, re.IGNORECASE):
            path = path[1:]
    return path.removesuffix(".code-workspace")


_INTERNAL_CLUSTER_SEGMENT_RE = re.compile(r"(?:^|-)s2ocluster[a-z0-9_]{4,}$", re.IGNORECASE)


def is_temp_workspace(path: str | None) -> bool:
    normalized = uri_to_path(path).replace("\\", "/").casefold().strip("/")
    return bool(re.search(r"(?:^|/)orca/acp-temp/(?:[^/]+/)*cwd$", normalized))


def is_internal_cluster_workspace(path: str | None) -> bool:
    """识别 s2o 自身 headless 分群使用的临时工作区（prefix='s2ocluster'）。"""
    normalized = uri_to_path(path).replace("\\", "/").strip("/")
    if not normalized:
        return False
    return any(_INTERNAL_CLUSTER_SEGMENT_RE.search(part) for part in normalized.split("/"))


def repo_name_from_url(url: str | None) -> str:
    if not isinstance(url, str):
        return ""
    path = url.strip()
    if "://" in path:
        try:
            path = urlsplit(path).path
        except ValueError:
            return ""
    elif ":" in path:
        path = path.split(":", 1)[1]
    return unquote(path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")


def git_repo_name_from_path(raw: str | None) -> str:
    path = uri_to_path(raw)
    if not path:
        return ""
    orca = re.search(r"(?:^|/)orca/workspaces/([^/]+)/[^/]+", path.replace("\\", "/"), re.IGNORECASE)
    if raw.strip().lower().startswith("vscode-remote://") or not Path(path).is_absolute():
        return orca[1] if orca else ""
    try:
        current = Path(path).resolve(strict=True)
        if not current.is_dir():
            current = current.parent
        for directory in (current, *current.parents)[:20]:
            marker = directory / ".git"
            if marker.is_dir():
                return directory.name
            if marker.is_file():
                key, _, value = marker.read_text(encoding="utf-8").partition(":")
                if key != "gitdir" or not value.strip():
                    continue
                gitdir = (directory / value.strip()).resolve(strict=True)
                common = gitdir / "commondir"
                if common.is_file():
                    gitdir = (gitdir / common.read_text(encoding="utf-8").strip()).resolve(strict=True)
                if gitdir.name == ".git":
                    return gitdir.parent.name
                if gitdir.name.endswith(".git"):
                    return gitdir.name.removesuffix(".git")
    except (OSError, RuntimeError, ValueError):
        pass
    return orca[1] if orca else ""


def resolve_project(*, git_repo: str | None = None, cwd: str | None = None,
                    candidates: list[str] | None = None) -> str:
    if project := project_slug(repo_name_from_url(git_repo)):
        return project
    for raw in (cwd, *(candidates or [])):
        path = uri_to_path(raw)
        if not path or is_temp_workspace(path):
            continue
        basename = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if re.fullmatch(r"[a-z]:", basename, re.IGNORECASE):
            basename = ""
        if project := project_slug(git_repo_name_from_path(raw)) or project_slug(basename):
            return project
    return ""


def project_dir(project: str | None) -> str:
    return project_slug(project or "") or "Other"


def _ordinary_mode(path):
    try:
        info = path.lstat()
    except OSError:
        return 0
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        return 0
    return info.st_mode


def _lookup_files(search_roots, defaults, pattern):
    roots = defaults if search_roots is None else search_roots
    if isinstance(roots, (str, Path)):
        roots = (roots,)

    def walk(directory, parts):
        if parts[0] == "**":
            yield from walk(directory, parts[1:])
        try:
            children = sorted(directory.iterdir())
        except OSError:
            return
        for child in children:
            if not fnmatch(child.name, parts[0]):
                continue
            mode = _ordinary_mode(child)
            if len(parts) == 1 and stat.S_ISREG(mode):
                yield child
            elif len(parts) > 1 and stat.S_ISDIR(mode):
                yield from walk(child, parts if parts[0] == "**" else parts[1:])

    for value in roots:
        root = Path(os.path.abspath(value))
        if any(not stat.S_ISDIR(_ordinary_mode(parent)) for parent in reversed(root.parents)):
            continue
        mode = _ordinary_mode(root)
        if stat.S_ISREG(mode):
            yield root
        elif stat.S_ISDIR(mode):
            yield from walk(root, pattern.split("/"))


def _record_project(result, project, *ids):
    for sid in ids:
        if sid and result.setdefault(sid, project) != project:
            result[sid] = ""


def lookup_projects(source: str, search_roots=None) -> dict[str, str]:
    return _adapter(source).lookup_projects(search_roots=search_roots)


def source_dir(source: str | None) -> str:
    return SOURCE_DIRS.get((source or "").strip().lower(), "Other")


def infer_source(source: str | None = None, origin_id: str | None = None,
                 slug: str | None = None) -> str | None:
    key = (source or "").strip().lower()
    if key in SOURCE_DIRS:
        return key
    prefix, sep, _ = (origin_id or "").strip().lower().partition(":")
    if sep and prefix in SOURCE_DIRS:
        return prefix
    match = _SLUG_SOURCE_RE.match((slug or "").strip())
    return match.group(1).lower() if match else None


def detect(src_path) -> str:
    """依檔頭嗅來源:
    - SQLite(`SQLite format 3`)→ Antigravity CLI conversation .db
    - 首行有 kind 鍵 → Copilot append-log
    - 首行 type=session_meta → Codex rollout
    - 其餘 → Claude 原生
    整檔 pretty-printed JSON(VS Code version-3 chat 匯出)首行為 `{` 無法逐行解析,
    改讀整檔判斷是否為 Copilot session(有 requests[])。"""
    with open(src_path, "rb") as f:
        if f.read(16).startswith(b"SQLite format 3\x00"):
            return "agy"
    with open(src_path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                o = json.loads(line)
            except Exception:
                try:
                    with open(src_path, encoding="utf-8") as g:
                        obj = json.load(g)
                    if isinstance(obj, dict) and "requests" in obj:
                        return "copilot"
                except Exception:
                    pass
                return "claude"
            if not isinstance(o, dict):
                return "claude"
            if "kind" in o:
                return "copilot"
            if o.get("type") == "session_meta" and isinstance(o.get("payload"), dict):
                return "codex"
            return "claude"
    return "claude"


def load(src_path, source: str = "auto"):
    if source == "auto":
        source = detect(src_path)
    records, meta = _adapter(source).load(src_path)
    meta["source"] = source
    return records, meta


# Keep the adapter modules available through this package.
from . import agy, claude, codex, copilot

_ADAPTERS = {"claude": claude, "copilot": copilot, "codex": codex, "agy": agy}


def _adapter(source):
    if source not in _ADAPTERS:
        raise ValueError(f"未知来源：{source}（支持 claude / copilot / codex / agy / auto）")
    return _ADAPTERS[source]
