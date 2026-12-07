"""s2o CLI:把一場 Claude Code / Copilot / Codex / Antigravity session 匯入 Obsidian。

  s2o import <file> --vault <vault根> [--lang en|zh-TW] [--cluster claude_cli|time] ...
  s2o index --vault <vault根>
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from . import __version__, adapters, cluster as clustermod, i18n, index as indexmod, parse, render
from .slugs import session_slug

_RESERVED_CATEGORIES = {name.lower() for name in adapters.SOURCE_DIRS.values()}
_MARKDOWN_EMBED_TOKEN = re.compile(r"\\[\\!`]|`+|!\[\[")


def _paths(vault, subdir, attachments, agent_dir, slug):
    return (os.path.join(vault, subdir, agent_dir, slug),
            os.path.join(vault, attachments.replace("\\", "/"), agent_dir, slug),
            "/".join(p for p in (_attachment_prefix(attachments), agent_dir) if p))


def _attachment_prefix(attachments):
    return attachments.replace("\\", "/").strip("/")


def _same_as_ancestor(directory, descendant):
    if not directory.exists():
        return False
    for candidate in (descendant, *descendant.parents):
        try:
            if os.path.samefile(directory, candidate):
                return True
        except FileNotFoundError:
            continue
    return False


def _export_roots(vault, subdir, attachments):
    vault = Path(vault)
    sessions_dir = indexmod.checked_vault_path(vault, vault / subdir)
    attachment_root = indexmod.checked_vault_path(vault, vault / attachments.replace("\\", "/"))
    keys = tuple(os.path.normcase(path) for path in (sessions_dir, attachment_root))
    folded = tuple(key.casefold() for key in keys)
    if (os.path.commonpath(keys) in keys or os.path.commonpath(folded) in folded
            or _same_as_ancestor(sessions_dir, attachment_root)
            or _same_as_ancestor(attachment_root, sessions_dir)):
        raise ValueError(f"会话根目录与附件根目录重叠：{sessions_dir} / {attachment_root}")
    return sessions_dir, attachment_root


def _read_origin(md_path) -> str | None:
    return indexmod.read_frontmatter(md_path).get("originSessionId")


def _session_identity(md_path, category_dir):
    fields = indexmod.read_frontmatter(md_path)
    found_id = fields.get("originSessionId")
    found_source = fields.get("source")
    if found_source is None:
        found_source = adapters.infer_source(
            origin_id=found_id, slug=Path(md_path).parent.name,
        ) or adapters.infer_source(category_dir)
    else:
        found_source = found_source.strip().lower()
    return found_id, found_source


def _matches_session(md_path, origin_id, source, legacy_id, category_dir=None) -> bool:
    found_id, found_source = _session_identity(md_path, category_dir)
    return bool(found_id) and found_source == source and found_id in (origin_id, legacy_id)


def _under(child, parent) -> bool:
    """child 確實在 parent 之下(去重刪檔的安全邊界,防誤刪 vault 外)。"""
    try:
        for resolve in (os.path.abspath, os.path.realpath):
            c, p = (os.path.normcase(resolve(path)) for path in (child, parent))
            if c == p or os.path.commonpath([c, p]) != p:
                return False
        return True
    except (OSError, ValueError):
        return False


def _category_roots(notes):
    return {category.casefold() for md, category in notes if category is not None
            and category.casefold() in _RESERVED_CATEGORIES | {"other"} and _read_origin(md)}


def _matching_sessions(sessions_dir, origin_id, source, legacy_id):
    matches = {}
    ambiguous = set()
    notes = indexmod.iter_session_mds(sessions_dir)
    category_roots = _category_roots(notes)
    for md, category_dir in notes:
        folder = Path(md).parent
        found_id, found_source = _session_identity(md, category_dir)
        if not found_id or found_id not in (origin_id, legacy_id):
            continue
        if found_source is None:
            print(f"⚠ 保留旧笔记 {md}：会话 ID 相同，但无法确定来源", file=sys.stderr)
            ambiguous.add(folder)
        elif folder not in matches and _matches_session(md, origin_id, source, legacy_id, category_dir):
            category_root = category_dir is None and folder.name.casefold() in category_roots
            matches[folder] = (md, category_dir, category_root)
    return {folder: match for folder, match in matches.items()
            if not any(protected.is_relative_to(folder) for protected in ambiguous)}


def _ambiguous_flat_attachment(path):
    return (path.name.lower() in _RESERVED_CATEGORIES | {"other"}
            or (path.is_dir() and any(child.is_dir() for child in path.iterdir())))


def _dedupe(matches, vault, attachments, out_dir, attach_abs) -> list[str]:
    removed = []
    for folder, (md, category, category_root) in matches.items():
        if folder == out_dir:
            removed.append(folder.name)
            continue
        att = (attachments / category if category else attachments) / folder.name
        indexmod.checked_vault_path(vault, folder)
        if category_root or out_dir.is_relative_to(folder):
            old_note = Path(md)
            old_note.unlink()
            old_canvas = old_note.with_suffix(".canvas")
            if old_canvas.is_file():
                old_canvas.unlink()
        else:
            shutil.rmtree(folder)
        removed.append(folder.name)
        if (out_dir.is_relative_to(att) or attach_abs.is_relative_to(att)
                or not _under(att, attachments) or not os.path.lexists(att)):
            continue
        try:
            indexmod.checked_vault_path(vault, att)
        except ValueError:
            continue
        if category or not _ambiguous_flat_attachment(att):
            shutil.rmtree(att)
    return removed


def _previous_clustering(matches, steps):
    """同源舊筆記的分組(對不上目前步驟就回 None)。"""
    for md, _, _ in matches.values():
        try:
            with open(md, encoding="utf-8") as f:
                previous = clustermod.load_previous(f.read(), steps)
            if previous:
                return previous
        except (OSError, UnicodeError):
            continue
    return None


def _rollback(error, actions):
    failures = []
    for path, restore in actions:
        try:
            restore()
        except OSError as exc:
            failures.append(f"{path}: {exc}")
    if failures:
        message = f"回滚未完成，检查这些路径：{'；'.join(failures)}"
        if isinstance(error, OSError):
            raise OSError(f"{error}；{message}") from error
        print(message, file=sys.stderr)


def _move_directory(source, target):
    """在目标不存在时提交目录，失败时保留或恢复源文件。"""
    target.mkdir(exist_ok=False)
    moved = []
    try:
        for entry in sorted(source.iterdir()):
            destination = target / entry.name
            entry.rename(destination)
            moved.append((entry, destination))
        source.rmdir()
    except BaseException as error:
        actions = [(destination, lambda entry=entry, destination=destination: destination.rename(entry))
                   for entry, destination in reversed(moved)]
        actions.append((target, target.rmdir))
        _rollback(error, actions)
        raise


def _render_export(steps, clustering, out_dir, slug, attach_abs, attach_rel, a,
                   origin_id, source, replacing):
    stages, backups, committed = [], {}, []
    targets = [out_dir]
    if a.images or (replacing and attach_abs.exists()):
        targets.append(attach_abs)
    try:
        staged = {}
        for target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            stage = Path(tempfile.mkdtemp(prefix=".s2o-", dir=target.parent))
            stages.append(stage)
            staged[target] = stage / "new"
        stats = render.render(steps, clustering, str(staged[out_dir]), slug,
                              str(staged.get(attach_abs, attach_abs)), attach_rel,
                              noimg=not a.images, origin_id=origin_id, source=source, lang=a.lang)
        try:
            for target, new in staged.items():
                if replacing and os.path.lexists(target):
                    backup = new.with_name("previous")
                    target.rename(backup)
                    backups[target] = backup
                if new.exists():
                    if replacing:
                        new.rename(target)
                    else:
                        _move_directory(new, target)
                    committed.append((target, new))
        except BaseException as error:
            restore = Path.rename if replacing else _move_directory
            _rollback(error, [
                *((target, lambda target=target, new=new: restore(target, new))
                  for target, new in reversed(committed)),
                *((backup, lambda target=target, backup=backup: backup.rename(target))
                  for target, backup in reversed(list(backups.items()))),
            ])
            raise
        for backup in backups.values():
            shutil.rmtree(backup)
        return stats
    finally:
        for stage in stages:
            if not (stage / "previous").exists():
                shutil.rmtree(stage)


def cmd_import(a) -> int:
    if not os.path.isfile(a.file):
        print(f"找不到 session 文件：{a.file}", file=sys.stderr)
        return 1
    if not os.path.isdir(a.vault):
        print(f"--vault 不是有效目录：{a.vault}", file=sys.stderr)
        return 1
    try:
        records, meta = adapters.load(a.file, a.source)
    except Exception as e:
        print(f"读取/解析失败（{a.source}）：{e}", file=sys.stderr)
        return 1
    steps = parse.parse_records(records, with_images=a.images)
    if not steps:
        print("没有可导入的步骤（空 session？）", file=sys.stderr)
        return 1

    origin_id = (meta.get("session_id") or os.path.splitext(os.path.basename(a.file))[0]).strip()
    source = meta.get("source", "session")
    legacy_id = None
    if source in ("codex", "agy"):
        legacy_id = origin_id
        origin_id = f"{source}:{origin_id}"
    try:
        sessions_dir, attachment_root = _export_roots(a.vault, a.subdir, a.attachments)
        if not a.no_index:
            indexmod.checked_vault_path(a.vault, sessions_dir / "INDEX.md", directory=False)
        matches = _matching_sessions(sessions_dir, origin_id, source, legacy_id)
    except (OSError, ValueError) as error:
        print(f"导入失败：{error}", file=sys.stderr)
        return 1
    backend = a.cluster
    clustering = None
    # 續寫的場次:沿用舊分組,只替新步驟分群,主題名才不會每次同步都整批改掉
    if backend == "claude_cli" and not a.recluster:
        prev = _previous_clustering(matches, steps)
        if prev:
            try:
                clustering, n_new = clustermod.cluster_incremental(
                    steps, prev, model=a.model, timeout=a.timeout, lang=a.lang)
                print("  （沿用既有分组；" + (f"只替 {n_new} 个新步骤分群）" if n_new
                                           else "没有新步骤，未调用模型）"))
            except clustermod.ClusterError as e:
                clustering, _ = clustermod.cluster_incremental(steps, prev, lang=a.lang, use_model=False)
                print(f"⚠ 新步骤分群失败：{e}\n  → 沿用既有分组，新步骤先归「其他」", file=sys.stderr)
    if clustering is None:
        try:
            clustering = clustermod.cluster(steps, backend=backend, model=a.model,
                                            timeout=a.timeout, lang=a.lang)
        except clustermod.ClusterError as e:
            if backend == "claude_cli" and not a.no_fallback:
                print(f"⚠ 分群（{backend}）失败：{e}\n  → 退回时间分段（--cluster time）", file=sys.stderr)
                clustering = clustermod.cluster(steps, backend="time", lang=a.lang)
            else:
                print(f"分群失败：{e}", file=sys.stderr)
                return 2

    title = clustering["title"]
    # 重匯預設沿用既有資料夾名:重新分群會產生新標題,跟著改名會讓 wikilink 與外部引用全部失效。
    # 要用新標題命名就加 --rename,或直接給 --slug。
    if a.slug:
        slug = a.slug
    elif matches and not a.rename:
        slug = next(iter(matches)).name
    else:
        slug = session_slug(meta.get("date", ""), source, title)

    agent_dir = adapters.source_dir(source)
    try:
        if slug in (".", "..") or any(char in slug for char in "/\\:"):
            raise ValueError(f"无效的会话文件夹名：{slug}")
        out, att, attach_rel = _paths(a.vault, a.subdir, a.attachments, agent_dir, slug)
        out_dir = indexmod.checked_vault_path(a.vault, out)
        if out_dir.exists() and out_dir not in matches:
            slug = f"{slug}-{hashlib.sha1(origin_id.encode()).hexdigest()[:6]}"
            out, att, attach_rel = _paths(a.vault, a.subdir, a.attachments, agent_dir, slug)
            out_dir = indexmod.checked_vault_path(a.vault, out)
        attach_abs = indexmod.checked_vault_path(a.vault, att)
        if any((out_dir.is_relative_to(old) and old != out_dir.parent) or attach_abs.is_relative_to(old)
               for old in matches if old != out_dir):
            raise ValueError("目标目录位于待清理的旧笔记目录内")
        stats = _render_export(steps, clustering, out_dir, slug, attach_abs, attach_rel, a,
                               origin_id, source, replacing=out_dir in matches)
        removed = _dedupe(matches, a.vault, attachment_root, out_dir, attach_abs)
    except (OSError, ValueError) as error:
        print(f"导入失败：{error}", file=sys.stderr)
        return 1
    if removed:
        print(f"  （取代同源旧版：{', '.join(removed)}）")
    print(f"✓ {agent_dir}/{slug}")
    print(f"  {stats['steps']} steps · {stats['topics']} topics · {stats['images']} img · "
          f"{backend} · {a.lang} · {title}")

    if not a.no_index:
        return cmd_index(a)
    return 0


def cmd_index(a) -> int:
    try:
        ix = indexmod.build_index(os.path.join(a.vault, a.subdir), lang=a.lang, vault=a.vault)
    except (OSError, ValueError) as error:
        print(f"索引写入失败：{error}", file=sys.stderr)
        return 1
    print(f"✓ INDEX.md: {ix['sessions']} sessions · {ix['topics']} topics")
    return 0


def _active_embeds(text, old_link):
    offset = 0
    while token := _MARKDOWN_EMBED_TOKEN.search(text, offset):
        offset = token.end()
        if token[0].startswith("`"):
            offset = render._find_code_span_end(text, offset, len(token[0]), len(text)) or offset
        elif token[0] == "![[" and (embed := old_link.match(text, token.start())):
            yield embed
            offset = embed.end()


def _update_markdown(text, old_link, new_prefix, move_attachments):
    updated, prose = [], []
    missing = False

    def flush_prose():
        nonlocal missing
        block = "".join(prose)
        plain_start = 0
        for embed in _active_embeds(block, old_link):
            if not move_attachments:
                missing = True
                break
            path, separator, alias = embed[1].partition("|")
            path = path.replace("\\", "/")
            updated.append(block[plain_start:embed.start()])
            updated.append(f"![[{new_prefix}{path}{separator}{alias}]]")
            plain_start = embed.end()
        updated.append(block[plain_start:])
        prose.clear()

    fence = None
    for line in text.splitlines(keepends=True):
        fence, marker = render._fence_transition(line, fence)
        if fence or marker:
            flush_prose()
            updated.append(line)
        else:
            prose.append(line)
    flush_prose()
    return "".join(updated), missing


def _attachment_updates(folder, old_prefix, new_prefix, move_attachments):
    old_link = re.compile(r"!\[\[" + r"[/\\]".join(
        re.escape(part) for part in old_prefix.split("/")
    ) + r"([^\]\r\n]*)\]\]")
    updates = {}
    missing = False
    for path in folder.iterdir():
        if indexmod.is_redirected(path.lstat()) or not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix == ".md":
            original = path.read_bytes()
            markdown, missing_embeds = _update_markdown(
                original.decode("utf-8"), old_link, new_prefix, move_attachments,
            )
            missing |= missing_embeds
            updated = markdown.encode("utf-8")
            if updated != original:
                updates[path.name] = original, updated
        elif suffix == ".canvas":
            original = path.read_bytes()
            try:
                canvas = json.loads(original)
            except ValueError as error:
                raise ValueError(f"{path}: Canvas JSON 无效：{error}") from error
            nodes = canvas.get("nodes") if isinstance(canvas, dict) else None
            if not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes):
                raise ValueError(f"{path}: Canvas nodes 必须是对象列表")
            changed = False
            for node in nodes:
                link = node.get("file")
                if node.get("type") != "file" or not isinstance(link, str):
                    continue
                link = link.replace("\\", "/")
                if link.startswith(old_prefix):
                    if move_attachments:
                        node["file"] = new_prefix + link[len(old_prefix):]
                        changed = True
                    else:
                        missing = True
            if changed:
                updates[path.name] = (original, json.dumps(canvas, ensure_ascii=False, indent=2).encode())
    return updates, missing


def _move_session(folder, dst, old_att, new_att, move_attachments, updates):
    created = []
    attempted = []
    folder_moved = False
    attachment_moved = False
    try:
        for target in (dst, new_att) if move_attachments else (dst,):
            try:
                target.parent.mkdir()
                created.append(target.parent)
            except FileExistsError:
                if not target.parent.is_dir():
                    raise
        _move_directory(folder, dst)
        folder_moved = True
        if move_attachments:
            _move_directory(old_att, new_att)
            attachment_moved = True
        for name, (original, updated) in updates.items():
            path = dst / name
            indexmod.replace_file(path, updated)
            attempted.append((path, original))
    except BaseException as error:
        actions = [
            (f"{folder / path.name} / {path}",
             lambda path=path, original=original: indexmod.replace_file(path, original))
            for path, original in reversed(attempted)
        ]
        if attachment_moved:
            actions.append((new_att, lambda: _move_directory(new_att, old_att)))
        if folder_moved:
            actions.append((dst, lambda: _move_directory(dst, folder)))
        actions.extend((directory, directory.rmdir) for directory in reversed(created))
        _rollback(error, actions)
        raise


def cmd_migrate(a) -> int:
    vault = Path(a.vault)
    try:
        sessions_dir, attachments = _export_roots(vault, a.subdir, a.attachments)
        if not sessions_dir.is_dir():
            raise FileNotFoundError(f"目录不存在：{sessions_dir}")
        if not a.dry_run and not a.no_index:
            indexmod.checked_vault_path(vault, sessions_dir / "INDEX.md", directory=False)
        notes = indexmod.iter_session_mds(sessions_dir)
    except (OSError, ValueError) as error:
        print(f"迁移失败：{error}", file=sys.stderr)
        return 1
    prefix = _attachment_prefix(a.attachments)
    moved = skipped = conflicts = errors = 0
    seen = set()
    category_roots = _category_roots(notes)
    for md, category in notes:
        folder = Path(md).parent
        if category is not None or folder in seen:
            continue
        fields = indexmod.read_frontmatter(md)
        origin_id = fields.get("originSessionId")
        if not origin_id:
            continue
        seen.add(folder)
        slug = folder.name
        source = adapters.infer_source(fields.get("source"), origin_id, slug)
        if source is None:
            print(f"⚠ {slug}：无法识别来源，跳过", file=sys.stderr)
            skipped += 1
            continue
        agent = adapters.source_dir(source)
        dst = sessions_dir / agent / slug
        old_att, new_att = attachments / slug, attachments / agent / slug
        root_prefix = f"{prefix}/" if prefix else ""
        old_prefix = f"{root_prefix}{slug}/"
        new_prefix = f"{root_prefix}{agent}/{slug}/"
        try:
            dst = indexmod.checked_vault_path(vault, dst, directory=None)
            old_att = indexmod.checked_vault_path(vault, old_att, directory=None)
            new_att = indexmod.checked_vault_path(vault, new_att, directory=None)
            move_attachments = old_att.exists()
            if (slug.casefold() in category_roots or dst.is_relative_to(folder)
                    or (move_attachments and (not old_att.is_dir() or _ambiguous_flat_attachment(old_att)))):
                print(f"⚠ {slug}：目录路径冲突，跳过", file=sys.stderr)
                skipped += 1
                conflicts += 1
                continue
            if dst.exists() or (move_attachments and new_att.exists()):
                conflict = dst if dst.exists() else new_att
                print(f"⚠ {slug}：目标已存在 {conflict}，跳过", file=sys.stderr)
                skipped += 1
                conflicts += 1
                continue
            updates, missing = _attachment_updates(folder, old_prefix, new_prefix, move_attachments)
            if missing:
                print(f"⚠ {slug}：缺少本地附件，请检查外部同步附件", file=sys.stderr)
            if not a.dry_run:
                _move_session(folder, dst, old_att, new_att, move_attachments, updates)
        except FileExistsError as e:
            print(f"⚠ {slug}：目标已存在 {e}，跳过", file=sys.stderr)
            skipped += 1
            conflicts += 1
            continue
        except (OSError, ValueError) as e:
            print(f"⚠ {slug}：迁移失败：{e}", file=sys.stderr)
            skipped += 1
            errors += 1
            continue
        print(f"{'预览' if a.dry_run else '✓'} {slug} → {agent}/{slug}"
              + ("（含附件）" if move_attachments else ""))
        moved += 1

    if not a.dry_run and not a.no_index and cmd_index(a):
        errors += 1
    print(f"{'预计移动' if a.dry_run else '已移动'} {moved} 场 · 跳过 {skipped} 场 · 冲突 {conflicts} 场")
    return int(errors > 0)


def main(argv=None) -> int:
    # Windows 管線/舊版 PowerShell 以 locale(如 cp936)輸出,✓/⚠ 會讓 print 直接爆掉。
    # 統一成 UTF-8:終端與重導向都能安全輸出中文與符號。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    env_vault = os.environ.get("S2O_VAULT")
    env_lang = os.environ.get("S2O_LANG", i18n.DEFAULT_LANG)
    p = argparse.ArgumentParser(prog="s2o", description="Claude Code / Copilot / Codex / Antigravity session → Obsidian topic recap")
    p.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--vault", default=env_vault, required=env_vault is None,
                        help="Obsidian vault root (or set env S2O_VAULT)")
        sp.add_argument("--subdir", default="90-Meta/sessions", help="where sessions live (vault-relative)")
        sp.add_argument("--lang", default=env_lang, choices=i18n.LANGS,
                        help=f"output language (default {env_lang}; or env S2O_LANG)")

    pi = sub.add_parser("import", help="import one session")
    pi.add_argument("file", help="session file (Claude/Copilot/Codex jsonl, or Antigravity .db)")
    common(pi)
    pi.add_argument("--source", default="auto",
                    choices=["auto", "claude", "copilot", "codex", "agy"])
    pi.add_argument("--cluster", default="claude_cli", choices=["claude_cli", "time"],
                    help="clustering backend (claude_cli = host Claude headless; time = time-segment fallback)")
    pi.add_argument("--model", default=None, help="model for claude_cli backend (default: your CC setting)")
    pi.add_argument("--timeout", type=int, default=180, help="claude_cli timeout seconds")
    pi.add_argument("--no-fallback", action="store_true", help="don't fall back to time on claude_cli failure")
    pi.add_argument("--attachments", default="_attachments/sessions", help="where images go (vault-relative)")
    pi.add_argument("--images", action="store_true", help="extract screenshots (default: text-only)")
    pi.add_argument("--slug", default=None, help="override auto name (<date>-<source>-<title>)")
    pi.add_argument("--recluster", action="store_true",
                    help="re-cluster the whole session instead of keeping the existing topic grouping")
    pi.add_argument("--rename", action="store_true",
                    help="on re-import, rename the folder from the new title (default: keep the existing name)")
    pi.add_argument("--no-index", action="store_true", help="don't rebuild INDEX.md after import")
    pi.set_defaults(func=cmd_import)

    px = sub.add_parser("index", help="rebuild INDEX.md")
    common(px)
    px.set_defaults(func=cmd_index)

    pm = sub.add_parser("migrate", help="move legacy sessions into agent directories")
    common(pm)
    pm.add_argument("--attachments", default="_attachments/sessions", help="where images go (vault-relative)")
    pm.add_argument("--dry-run", action="store_true", help="preview without changing files")
    pm.add_argument("--no-index", action="store_true", help="don't rebuild INDEX.md after migration")
    pm.set_defaults(func=cmd_migrate)

    a = p.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())
