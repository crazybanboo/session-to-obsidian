"""掃 sessions/<Agent>/<slug>/*.md 與舊 sessions/<slug>/*.md → INDEX.md。
只認帶 s2o frontmatter(originSessionId)的筆記,避免把使用者自己的 .md 誤列入。
"""
from __future__ import annotations
from collections import Counter
from itertools import groupby, islice
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from . import adapters, i18n

_STATS_TAIL = re.compile(r"·\s*[^·]*\[\[.*$")  # 去掉 stats 尾端「· <canvas標籤> [[x.canvas]]」
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


def is_redirected(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def checked_vault_path(vault, path, *, directory=True):
    root = Path(os.path.abspath(vault))
    target = Path(os.path.abspath(path))
    if ".." in Path(path).parts or not target.is_relative_to(root) or target == root:
        raise ValueError(f"路径必须位于 Vault 内：{path}")
    parts = target.relative_to(root).parts
    current = root
    for part in (*parts, None):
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


def read_frontmatter(md_path) -> dict:
    try:
        with open(md_path, encoding="utf-8") as f:
            lines = list(islice(f, 25))
    except (OSError, UnicodeError):
        return {}
    fields = {}
    if not lines or lines[0].strip() != "---":
        return fields
    for ln in lines[1:]:
        if ln.strip() == "---":
            return fields
        key, _, value = ln.partition(":")
        if key in ("originSessionId", "source"):
            value = value.strip()
            if value.startswith('"'):
                try:
                    value = json.loads(value)
                except ValueError:
                    value = value.strip('"')
            elif value.startswith("'") and value.endswith("'"):
                value = value[1:-1].replace("''", "'")
            if isinstance(value, str):
                fields[key] = value
    return {}


def _session_dirs(entries):
    return [e for e in entries if not e.name.startswith(".")
            and e.is_dir(follow_symlinks=False)
            and not is_redirected(e.stat(follow_symlinks=False))]


def _is_note(entry):
    return (entry.name.lower().endswith(".md") and entry.is_file(follow_symlinks=False)
            and not is_redirected(entry.stat(follow_symlinks=False)))


def iter_session_mds(sessions_dir) -> list[tuple[str, str | None]]:
    if not os.path.isdir(sessions_dir):
        return []
    categorized, flat = [], []
    with os.scandir(sessions_dir) as roots:
        for root in _session_dirs(roots):
            with os.scandir(root.path) as entries:
                children = list(entries)
            flat.extend((note.path, None) for note in children if _is_note(note))
            for folder in _session_dirs(children):
                with os.scandir(folder.path) as entries:
                    categorized.extend((note.path, root.name) for note in entries if _is_note(note))
    return sorted(categorized) + sorted(flat)


def build_index(sessions_dir: str, lang: str = i18n.DEFAULT_LANG, *, vault=None) -> dict:
    if vault is None:
        vault = Path(os.path.abspath(sessions_dir)).parent
    sessions_dir = checked_vault_path(vault, sessions_dir)
    index = checked_vault_path(vault, sessions_dir / "INDEX.md", directory=False)
    if not sessions_dir.is_dir():
        raise FileNotFoundError(sessions_dir)
    lab = i18n.L(lang)
    rows = []
    for md, category_dir in iter_session_mds(sessions_dir):
        slug = os.path.basename(md)[:-3]
        fields = read_frontmatter(md)
        origin_id = fields.get("originSessionId")
        if not origin_id:
            continue
        source = adapters.infer_source(fields.get("source"), origin_id, slug)
        agent = adapters.source_dir(source) if source else (category_dir or "Other")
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
                     "ym": ym, "agent": agent, "path": md})

    counts = Counter(r["slug"].casefold() for r in rows)
    rows.sort(key=lambda r: (r["agent"] == "Other", r["agent"],
                             not r["ym"], r["ym"], r["slug"]))
    L = [f"# {lab['idx_title']}\n",
         f"> {lab['idx_auto']} · {len(rows)} {lab['idx_sessions']}\n",
         f"> {lab['idx_recall']}\n",
         "---\n"]
    for agent, agent_rows in groupby(rows, key=lambda r: r["agent"]):
        L.append(f"\n## {agent}")
        for month, month_rows in groupby(agent_rows, key=lambda r: r["ym"]):
            L.append(f"\n### {month or lab['idx_other']}\n")
            for r in month_rows:
                link = r["slug"]
                if link.casefold() == "index" or counts[link.casefold()] > 1:
                    link = os.path.relpath(r["path"], sessions_dir)[:-3].replace(os.sep, "/")
                L.append(f"- [[{link}|{r['title']}]] — {r['stats']}")
                if r["topics"]:
                    L.append(f"  - {lab['idx_topics']}:{' · '.join(r['topics'])}")
    replace_file(index, "\n".join(L).encode("utf-8"))
    return {"sessions": len(rows), "topics": sum(len(r["topics"]) for r in rows)}
