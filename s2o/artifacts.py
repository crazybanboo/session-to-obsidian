"""Discover and archive user-facing session artifacts."""
from __future__ import annotations

import json
import ntpath
import os
import posixpath
import re
import stat
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

_MAX_ARTIFACT_BYTES = 5 * 1024 * 1024
MANIFEST_NAME = ".s2o-manifest.json"
_VISUAL_SUFFIXES = {".html", ".htm", ".svg", ".md"}
_DRIVE = re.compile(r"^[A-Za-z]:[/\\]")
_SCRATCH_DIR = re.compile(r"^(.*?/\.orca/chat-scratch/[^/]+)(?:/|$)", re.I)
_BRAIN_FILE = re.compile(r"/\.gemini/antigravity-cli/brain/[^/]+/([^/]+)$", re.I)
_PLAN_FILE = re.compile(r"/\.claude/plans/[^/]+\.md$", re.I)
_METADATA_SUFFIX = ".metadata.json"
_BRAIN_INTERNAL = re.compile(r"/antigravity-cli/brain/[^/]+/(?:scratch|\.system_generated)(?:/|$)", re.I)
_SCRATCH_IN_TEXT = re.compile(
    r"""(?<![\w./\\])(?:file://[^\s/'"<>\\]*[/\\]|[a-z]:[/\\]|[/\\]{1,2})"""
    r"""[^\s"'<>|();=\x60]*?\.orca[/\\]+chat-scratch[/\\]+[^\s/\\'"<>|();=,\x60{}\[\]#?]+""",
    re.I,
)
_QUOTED_TEXT = re.compile(r"""(?:"([^"\r\n]+)"|'([^'\r\n]+)'|<([^<>\r\n]+)>)""")


@dataclass
class Artifact:
    saved_name: str
    source_path: str
    kind: str
    title: str
    data: bytes
    step_indices: list[int]
    aliases: set[str]
    _visual_references: set[tuple[int, str]] = field(default_factory=set, repr=False, compare=False)
    source_key: str = ""


@dataclass
class _Candidate:
    path: str
    kind: str
    name: str
    title: str = ""
    content: str | None = None
    steps: set[int] = field(default_factory=set)
    aliases: set[str] = field(default_factory=set)
    visual_references: set[tuple[int, str]] = field(default_factory=set)


def _is_windows(path: str) -> bool:
    return bool(_DRIVE.match(path) or path.startswith(("//", "\\\\")))


def normalize_path(raw: str, *, decode: bool = False) -> str:
    """Normalize absolute paths lexically without resolving filesystem links."""
    if raw[:7].lower() == "file://":
        try:
            uri = urlsplit(raw)
        except ValueError:
            return ""
        raw = unquote(uri.path)
        if re.fullmatch(r"[A-Za-z]:", uri.netloc):
            raw = uri.netloc + raw
        elif uri.netloc and uri.netloc.lower() != "localhost":
            raw = f"//{uri.netloc}{raw}"
        elif raw.startswith("/") and _DRIVE.match(raw[1:]):
            raw = raw[1:]
    elif decode:
        raw = unquote(raw)
    if "\0" in raw:
        return ""
    if _is_windows(raw):
        return ntpath.normpath(raw).replace("\\", "/")
    if raw.startswith("/"):
        return posixpath.normpath(raw)
    return ""


def path_key(path: str) -> str:
    return path.casefold() if _is_windows(path) else path


def link_target(target: str) -> tuple[str, str]:
    path, separator, fragment = target.partition("#")
    return normalize_path(path, decode=True), separator + fragment


def scratch_dir(path: str) -> str:
    match = _SCRATCH_DIR.match(path)
    return match[1] if match else ""


def scratch_dirs_in(value):
    """Yield scratch directories in structured records and embedded tool strings."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(reversed(item.values()))
        elif isinstance(item, list):
            stack.extend(reversed(item))
        elif isinstance(item, str) and ".orca" in item.lower():
            matches = []
            for match in _QUOTED_TEXT.finditer(item):
                quoted = next(group for group in match.groups() if group is not None)
                if directory := scratch_dir(normalize_path(quoted)):
                    matches.append((match.start(), directory))
            for match in _SCRATCH_IN_TEXT.finditer(item):
                if directory := scratch_dir(normalize_path(match[0])):
                    matches.append((match.start(), directory))
            if not any(char in item for char in "\r\n\"'<>"):
                if directory := scratch_dir(normalize_path(item)):
                    matches.append((0, directory))
            for _, directory in sorted(matches):
                yield directory


def relevant_event(tool, path, metadata) -> bool:
    if tool == "ExitPlanMode" or metadata is not None:
        return True
    if not isinstance(path, str):
        return False
    spelling = "/" + path.replace("\\", "/").lower().lstrip("/")
    return any(marker in spelling for marker in
               ("/.orca/chat-scratch/", "/.claude/plans/", "/antigravity-cli/brain/"))


def _excluded(path: str) -> bool:
    return path.lower().endswith(_METADATA_SUFFIX) or bool(_BRAIN_INTERNAL.search(path))


def _scratch_file(path: str) -> bool:
    return bool((directory := scratch_dir(path)) and path != directory)


def _path_kind(path: str) -> str:
    if not path or _excluded(path):
        return ""
    if _scratch_file(path) and Path(path).suffix.lower() in _VISUAL_SUFFIXES:
        return "visual"
    if _PLAN_FILE.search(path):
        return "plan"
    if _BRAIN_FILE.search(path):
        return "doc"
    return ""


def _safe_name(name: str) -> str:
    name = re.split(r"[/\\]", name)[-1].replace("..", "")
    name = "".join(c for c in name if c not in '<>:"/\\|?*'
                   and unicodedata.category(c) not in {"Cc", "Cs"})
    name = re.sub(r"[\s.]+$", "", name.lstrip())
    if (name.casefold() in {".git", MANIFEST_NAME} or
            re.fullmatch(r"(?i:CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³])", name.split(".")[0])):
        name = "_" + name
    return name or "artifact.txt"


def _unique_name(name: str, used: set[str]) -> str:
    safe = _safe_name(name)
    stem, ext = posixpath.splitext(safe)
    result, number = safe, 2
    while result.casefold() in used:
        result = f"{stem}-{number}{ext}"
        number += 1
    return result


def safe_saved_name(name: str) -> bool:
    return isinstance(name, str) and _safe_name(name) == name


def manifest_bytes(entries: dict[str, str]) -> bytes:
    return (json.dumps({"version": 1, "entries": [
        {"saved_name": name, "source_key": key} for key, name in sorted(entries.items())
    ]}, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def read_manifest(directory: Path) -> dict[str, str] | None:
    """Return owned filenames by source identity, or None for an absent or invalid manifest."""
    try:
        data = _read_regular(directory / MANIFEST_NAME)
        obj = json.loads(data) if data is not None else None
    except (OSError, ValueError, RecursionError):
        return None
    if (not isinstance(obj, dict) or type(obj.get("version")) is not int or obj["version"] != 1
            or not isinstance(obj.get("entries"), list)):
        return None
    entries, names = {}, set()
    for entry in obj["entries"]:
        if not isinstance(entry, dict):
            return None
        name, key = entry.get("saved_name"), entry.get("source_key")
        if (not safe_saved_name(name) or not isinstance(key, str) or not key
                or key in entries or name.casefold() in names):
            return None
        entries[key] = name
        names.add(name.casefold())
    return entries


def _local_path(path: str) -> Path | None:
    if not path or (_is_windows(path) and os.name != "nt"):
        return None
    result = Path(path)
    return result if result.is_absolute() else None


def _directory(path: Path) -> bool:
    from .index import is_redirected

    try:
        info = path.lstat()
        return not is_redirected(info) and stat.S_ISDIR(info.st_mode)
    except (OSError, ValueError):
        return False


def _regular_info(path: Path, root: Path | None = None):
    from .index import is_redirected

    parents = [path.parent]
    if root is not None:
        parents.extend(parent for parent in path.parent.parents if parent.is_relative_to(root))
    for parent in reversed(parents):
        info = parent.lstat()
        if is_redirected(info) or not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Not an ordinary directory: {parent}")
    info = path.lstat()
    if is_redirected(info) or not stat.S_ISREG(info.st_mode):
        raise OSError(f"Not an ordinary file: {path}")
    return info


def _too_large(path):
    print(f"⚠ Artifact exceeds 5 MiB: {path}", file=sys.stderr)
    raise ValueError("artifact exceeds size limit")


def _read_regular(path: Path, root: Path | None = None) -> bytes | None:
    try:
        info = _regular_info(path, root)
    except FileNotFoundError:
        return None
    if info.st_size > _MAX_ARTIFACT_BYTES:
        _too_large(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
            raise OSError(f"File changed while opening: {path}")
        data = stream.read(_MAX_ARTIFACT_BYTES + 1)
    if len(data) > _MAX_ARTIFACT_BYTES:
        _too_large(path)
    return data


def _load(candidate: _Candidate, key: str, fallback) -> bytes | None:
    rejected = False
    try:
        if (path := _local_path(candidate.path)) is not None:
            directory = scratch_dir(candidate.path)
            root = _local_path(posixpath.dirname(directory)) if directory else None
            if (data := _read_regular(path, root)) is not None:
                return data
        if candidate.content is not None:
            data = candidate.content.encode("utf-8")
            if len(data) > _MAX_ARTIFACT_BYTES:
                _too_large(candidate.path or candidate.name)
            return data
    except (OSError, ValueError):
        rejected = True
    for directory, entries in fallback:
        if key not in entries:
            continue
        name = entries[key]
        try:
            if (data := _read_regular(directory / name)) is not None:
                if rejected:
                    print(f"⚠ Kept previous archived copy: {directory / name}", file=sys.stderr)
                return data
        except (OSError, ValueError):
            continue
    return None


def _read_metadata(sidecar: Path) -> dict | None:
    try:
        data = _read_regular(sidecar)
        metadata = json.loads(data) if data is not None else None
    except (OSError, ValueError, RecursionError):
        return None
    return metadata if isinstance(metadata, dict) else None


def _sidecar_artifacts(artifact_dir):
    if not artifact_dir:
        return
    directory = Path(artifact_dir)
    if not _directory(directory):
        return
    try:
        sidecars = sorted(directory.glob(f"*{_METADATA_SUFFIX}"))
    except OSError:
        return
    for sidecar in sidecars:
        name = sidecar.name[:-len(_METADATA_SUFFIX)]
        if name in {"", ".", "..", "scratch", ".system_generated"} or _excluded(name):
            continue
        if (metadata := _read_metadata(sidecar)) is not None:
            yield normalize_path(str(directory / name)), metadata.get("UserFacing") is False


def _bare_matches(paths, root):
    matches = []
    for path in paths:
        try:
            info = _regular_info(path, root or path.parent.parent)
        except (OSError, ValueError):
            continue
        matches.append((info.st_mtime, str(path)))
    return matches


def _resolve_bare(name, directories, current_paths, root, timestamp, prior_names) -> str | None:
    pathless_key = f"visual:{name.casefold()}"
    if directories:
        scoped_paths = [posixpath.join(directory, name) for directory in directories]
        matches = _bare_matches((path for raw in scoped_paths if (path := _local_path(raw)) is not None),
                                None)
        if matches:
            def rank(match):
                mtime, path = match
                return (-mtime if timestamp is None else abs(mtime - timestamp), path)

            return normalize_path(min(matches, key=rank)[1])
        prior_paths = [path for path in scoped_paths if f"path:{path_key(path)}" in prior_names]
        if len(prior_paths) == 1:
            return prior_paths[0]
        if pathless_key in prior_names:
            return ""
        if len(current_paths) == 1:
            return current_paths[0]
        if len(directories) == 1:
            return posixpath.join(next(iter(directories)), name)
        return ""
    if _directory(root):
        try:
            matches = _bare_matches((folder / name for folder in root.iterdir()), root)
            if len(matches) == 1:
                return normalize_path(matches[0][1])
            if len(matches) > 1 and pathless_key not in prior_names:
                return None
        except OSError:
            pass
    return ""


def collect_artifacts(steps, meta, *, fallback_dirs=(), chat_scratch_root=None,
                      reserved_names=()) -> list[Artifact]:
    """Collect artifacts and their step associations before rendering."""
    from .parse import epoch
    from .render import artifact_references

    candidates: dict[str, _Candidate] = {}
    directories = {}
    visibility = {}
    for raw in meta.get("scratch_dirs") or ():
        if directory := scratch_dir(normalize_path(raw)):
            directories.setdefault(path_key(directory), directory)
    root = (Path(chat_scratch_root) if chat_scratch_root is not None
            else Path.home() / ".orca" / "chat-scratch")

    def add(path, kind, index=None, raw="", *, name="", key=""):
        key = f"path:{path_key(path)}" if path else key
        if key not in candidates:
            candidates[key] = _Candidate(path, kind, name or posixpath.basename(path))
        candidate = candidates[key]
        if index is not None:
            candidate.steps.add(index)
        candidate.aliases.update(alias for alias in (path, raw) if alias)
        return candidate

    references = []
    tool_references = []
    last_plan = ""
    for i, step in enumerate(steps):
        approval = 0
        for event in step.artifact_events:
            tool, raw = event["tool"], event["path"] or ""
            path = normalize_path(raw)
            if directory := scratch_dir(path):
                directories.setdefault(path_key(directory), directory)
            kind = _path_kind(path)
            if kind == "plan" and tool in {"Write", "Edit"}:
                last_plan = path
            if tool == "ExitPlanMode" and (plan := event["content"]) and plan.strip():
                candidate = add(last_plan, "plan", i, name="" if last_plan else "plan.md",
                                key=f"exit_plan:{i}:{approval}")
                approval += 1
                candidate.content = plan
                last_plan = ""
            elif path and tool in {"Write", "Edit"} and not _excluded(path):
                metadata = event["artifact_meta"]
                if isinstance(metadata, dict) and isinstance(metadata.get("UserFacing"), bool):
                    visibility[path_key(path)] = metadata["UserFacing"]
                if kind in {"visual", "plan"} or isinstance(metadata, dict):
                    candidate = add(path, kind or "artifact", i, raw)
                    if tool == "Write" and event["content"] is not None:
                        candidate.content = event["content"]
            if path:
                tool_references.append((i, path, raw))
        for _, _, raw, title in artifact_references(step.prose):
            path = (normalize_path(raw, decode=True) if title is not None
                    else link_target(raw)[0])
            if directory := scratch_dir(path):
                directories.setdefault(path_key(directory), directory)
            if title is not None:
                references.append((i, raw, title, path))
            elif kind := _path_kind(path):
                add(path, kind, i, raw)

    for path, hidden in _sidecar_artifacts(meta.get("artifact_dir")):
        if path:
            add(path, "doc")
            if hidden:
                visibility[path_key(path)] = False

    fallback = []
    prior_names = {}
    for directory in map(Path, fallback_dirs):
        entries = read_manifest(directory)
        if entries is None:
            continue
        fallback.append((directory, entries))
        for key, name in entries.items():
            prior_names.setdefault(key, []).append(name)

    visual_paths = {}
    for candidate in candidates.values():
        if candidate.kind == "visual" and candidate.path:
            visual_paths.setdefault(candidate.name, []).append(candidate.path)
    session_timestamp = epoch(meta.get("date", ""))
    for i, raw, title, path in references:
        if Path(path or raw).suffix.lower() not in _VISUAL_SUFFIXES:
            continue
        if path:
            if not _scratch_file(path) or _excluded(path):
                continue
        elif (raw and not any(char in raw for char in "/\\\0") and ".." not in raw
              and not _excluded(raw)):
            timestamp = steps[i].ts if steps[i].ts is not None else session_timestamp
            path = _resolve_bare(raw, directories.values(), visual_paths.get(raw, ()), root,
                                 timestamp, prior_names)
            if path is None:
                continue
        else:
            continue
        candidate = add(path, "visual", i, raw, name="" if path else raw,
                        key=f"visual:{raw.casefold()}")
        if title:
            candidate.title = title
        candidate.visual_references.add((i, raw))

    for i, path, raw in tool_references:
        if f"path:{path_key(path)}" in candidates:
            add(path, "", i, raw)

    available = {}
    for key, candidate in candidates.items():
        source_key = path_key(candidate.path)
        if source_key not in visibility and _BRAIN_FILE.search(candidate.path):
            if (path := _local_path(candidate.path)) is not None:
                metadata = _read_metadata(path.with_name(path.name + _METADATA_SUFFIX))
                if metadata is not None and metadata.get("UserFacing") is False:
                    visibility[source_key] = False
        if visibility.get(source_key) is False:
            continue
        data = _load(candidate, key, fallback)
        if data is not None:
            available[key] = data

    used = {name.casefold() for name in reserved_names}
    reused = {}
    for key in available:
        for name in prior_names.get(key, ()):
            if name.casefold() not in used:
                reused[key] = name
                used.add(name.casefold())
                break
    archived = []
    for key, data in available.items():
        candidate = candidates[key]
        name = reused.get(key) or _unique_name(candidate.name, used)
        used.add(name.casefold())
        archived.append(Artifact(name, candidate.path, candidate.kind,
                                 candidate.title or candidate.name, data,
                                 sorted(candidate.steps), candidate.aliases,
                                 candidate.visual_references, key))
    return archived
