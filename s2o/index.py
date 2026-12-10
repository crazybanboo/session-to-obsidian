"""掃三代 session 目錄並重建 INDEX.md。
只認帶 s2o frontmatter(originSessionId)的筆記,避免把使用者自己的 .md 誤列入。
"""
from __future__ import annotations
from collections import Counter
from itertools import groupby
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from . import adapters, i18n
from .slugs import project_slug

_STATS_TAIL = re.compile(r"·\s*[^·]*\[\[.*$")  # 去掉 stats 尾端「· <canvas標籤> [[x.canvas]]」
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_FRONTMATTER_BYTES = 64 * 1024
_AGENT_DIRS = {*adapters.SOURCE_DIRS, "other"}


def is_redirected(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def checked_vault_path(vault, path, *, directory=True, vacated=()):
    root = Path(os.path.abspath(vault))
    target = Path(os.path.abspath(path))
    if ".." in Path(path).parts or not target.is_relative_to(root) or target == root:
        raise ValueError(f"路径必须位于 Vault 内：{path}")
    parts = target.relative_to(root).parts
    current = root
    for part in (*parts, None):
        if current in vacated:
            break
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if is_redirected(info):
            raise ValueError(f"路径包含链接或重解析点：{current}")
        if (part is not None or directory is True) and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"路径不是目录：{current}")
        if part is None:
            if directory is False and not stat.S_ISREG(info.st_mode):
                raise ValueError(f"路径不是普通文件：{current}")
            break
        current /= part
    return target


def replace_file(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".s2o-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            os.replace(temporary, path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def frontmatter_bounds(data: bytes) -> tuple[int, int] | None:
    """Return the byte offsets after the opener and before the closing delimiter."""
    lines = data[:_FRONTMATTER_BYTES].splitlines(keepends=True)
    if not lines or lines[0].removeprefix(b"\xef\xbb\xbf").strip() != b"---":
        return None
    start = offset = len(lines[0])
    for line in lines[1:]:
        if line.strip() == b"---":
            if (offset + len(line) == _FRONTMATTER_BYTES and len(data) > _FRONTMATTER_BYTES
                    and not line.endswith((b"\n", b"\r"))):
                return None
            return start, offset
        offset += len(line)
    return None


def read_frontmatter(md_path) -> dict:
    try:
        with open(md_path, "rb") as f:
            data = f.read(_FRONTMATTER_BYTES + 1)
        if not (bounds := frontmatter_bounds(data)):
            return {}
        start, end = bounds
        lines = data[start:end].decode("utf-8").splitlines()
    except (OSError, UnicodeError):
        return {}
    fields = {}
    for ln in lines:
        key, _, value = ln.partition(":")
        if key in ("originSessionId", "source", "project"):
            value = value.strip()
            if value.startswith('"'):
                try:
                    value = json.loads(value)
                except ValueError:
                    if key == "project":
                        continue
                    value = value.strip('"')
            elif value.startswith("'") and value.endswith("'"):
                value = value[1:-1].replace("''", "'")
            elif key == "project" and (
                not value or value.startswith(("[", "{", "'", "|", ">"))
                or value.casefold() in ("true", "false", "null", "~")
                or re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?", value, re.I)
            ):
                continue
            if isinstance(value, str):
                fields[key] = value
    return fields


def _session_dirs(entries):
    return [e for e in entries if not e.name.startswith(".")
            and e.is_dir(follow_symlinks=False)
            and not is_redirected(e.stat(follow_symlinks=False))]


def _is_note(entry):
    return (not entry.name.startswith(".") and entry.name.lower().endswith(".md")
            and entry.is_file(follow_symlinks=False)
            and not is_redirected(entry.stat(follow_symlinks=False)))


def iter_session_mds(sessions_dir) -> list[tuple[str, str | None, str | None]]:
    rows = [[], [], []]

    def scan(directory, parts):
        with os.scandir(directory) as stream:
            entries = list(stream)
        notes = []
        if (len(parts) == 1
                or len(parts) >= 2 and parts[-2].casefold() in _AGENT_DIRS):
            project = parts[0] if len(parts) == 3 else None
            agent = parts[-2] if len(parts) >= 2 else None
            notes = [note for note in entries if _is_note(note)]
            rows[len(parts) - 1].extend((note.path, project, agent) for note in notes)
        if len(parts) < 3:
            for child in _session_dirs(entries):
                if len(parts) == 2 and parts[-1].casefold() not in _AGENT_DIRS:
                    continue
                if child.name.casefold() == "artifacts" and any(
                    read_frontmatter(note.path).get("originSessionId") for note in notes
                ):
                    continue
                scan(child.path, (*parts, child.name))

    try:
        info = os.lstat(sessions_dir)
    except FileNotFoundError:
        return []
    if stat.S_ISDIR(info.st_mode) and not is_redirected(info):
        scan(sessions_dir, ())
    return [row for level in reversed(rows) for row in sorted(level)]


def build_index(sessions_dir: str, lang: str = i18n.DEFAULT_LANG, *, vault=None) -> dict:
    if vault is None:
        vault = Path(os.path.abspath(sessions_dir)).parent
    sessions_dir = checked_vault_path(vault, sessions_dir)
    index = checked_vault_path(vault, sessions_dir / "INDEX.md", directory=False)
    if not sessions_dir.is_dir():
        raise FileNotFoundError(sessions_dir)
    lab = i18n.L(lang)
    rows = []
    for md, project_dir, agent_dir in iter_session_mds(sessions_dir):
        slug = os.path.basename(md)[:-3]
        fields = read_frontmatter(md)
        origin_id = fields.get("originSessionId")
        if not origin_id:
            continue
        source = adapters.infer_source(fields.get("source"), origin_id, slug)
        agent = adapters.source_dir(source or agent_dir)
        project = project_slug(fields.get("project", "")) or project_slug(project_dir or "") or "Other"
        try:
            with open(md, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except (OSError, UnicodeError):
            continue
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
        body = lines[end + 1:]
        title = next((l[2:].strip() for l in body if l.startswith("# ")), slug)
        stats = next((_STATS_TAIL.sub("", l[2:]).strip()
                      for l in body if l.startswith("> ") and ("步" in l or "step" in l)), "")
        topics = [m.group(1) for l in body if l.startswith("- [[#")
                  for m in [re.search(r"\|([^\]]+)\]\]", l)] if m]
        m = re.match(r"(\d{4})-(0[1-9]|1[0-2])(?:-|$)", slug)
        ym = f"{m.group(1)}-{m.group(2)}" if m else ""
        rows.append({"slug": slug, "title": title, "stats": stats, "topics": topics,
                     "project": project, "agent": agent, "ym": ym, "path": md})

    counts = Counter(r["slug"].casefold() for r in rows)
    rows.sort(key=lambda r: (r["project"] == "Other", r["project"].casefold(), r["project"],
                             r["agent"] == "Other", r["agent"],
                             not r["ym"], r["ym"], r["slug"]))
    L = [f"# {lab['idx_title']}\n",
         f"> {lab['idx_auto']} · {len(rows)} {lab['idx_sessions']}\n",
         f"> {lab['idx_recall']}\n",
         "---\n"]
    for project, project_rows in groupby(rows, key=lambda r: r["project"]):
        L.append(f"\n## {project}")
        for agent, agent_rows in groupby(project_rows, key=lambda r: r["agent"]):
            L.append(f"\n### {agent}")
            for month, month_rows in groupby(agent_rows, key=lambda r: r["ym"]):
                L.append(f"\n#### {month or lab['idx_other']}\n")
                for r in month_rows:
                    link = r["slug"]
                    if link.casefold() == "index" or counts[link.casefold()] > 1:
                        link = os.path.relpath(r["path"], sessions_dir)[:-3].replace(os.sep, "/")
                    L.append(f"- [[{link}|{r['title']}]] — {r['stats']}")
                    if r["topics"]:
                        L.append(f"  - {lab['idx_topics']}:{' · '.join(r['topics'])}")
    replace_file(index, "\n".join(L).encode("utf-8"))
    return {"sessions": len(rows), "topics": sum(len(r["topics"]) for r in rows)}
