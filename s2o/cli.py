"""s2o CLI:把一场 Claude Code / Copilot / Codex / Antigravity session 导入 Obsidian。

  s2o import <file> --vault <vault根> [--lang en|zh-TW] [--cluster auto|claude|codex|agy|time] [--topics <json>] ...
  s2o cluster-prompt <file> [--vault <vault根>] [--lang en|zh-TW] [-o <prompt.txt>]
  s2o index --vault <vault根>
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from . import __version__, adapters, cluster as clustermod, i18n, index as indexmod, parse, render
from . import artifacts as artifactsmod
from .slugs import project_slug, session_slug

_RESERVED_CATEGORIES = {name.lower() for name in adapters.SOURCE_DIRS.values()}
_MARKDOWN_EMBED_TOKEN = re.compile(r"\\[\\!`]|`+|!\[\[")


def _paths(vault, subdir, attachments, project, agent, slug):
    return (os.path.join(vault, subdir, project, agent, slug),
            os.path.join(vault, attachments.replace("\\", "/"), project, agent, slug),
            "/".join(p for p in (_attachment_prefix(attachments), project, agent) if p))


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


def _layout_parents(sessions_dir, notes):
    parents = set()
    for md, project, agent in notes:
        if agent is not None and _read_origin(md):
            parent = Path(md).parent.parent
            parents.add(_relative_key(parent, sessions_dir))
            if project is not None:
                parents.add(_relative_key(parent.parent, sessions_dir))
    return parents


def _relative_key(path, root):
    return tuple(part.casefold() for part in path.relative_to(root).parts)


def _exists_after_moves(path, vacated):
    return path not in vacated and not any(parent in vacated for parent in path.parents) and path.exists()


def _matching_sessions(sessions_dir, origin_id, source, legacy_id):
    matches = {}
    ambiguous = set()
    notes = indexmod.iter_session_mds(sessions_dir)
    layout_parents = _layout_parents(sessions_dir, notes)
    for md, project, agent in notes:
        folder = Path(md).parent
        found_id, found_source = _session_identity(md, agent)
        if not found_id or found_id not in (origin_id, legacy_id):
            continue
        if found_source is None:
            print(f"⚠ 保留旧笔记 {md}：会话 ID 相同，但无法确定来源", file=sys.stderr)
            ambiguous.add(folder)
        elif found_source == source and (folder not in matches or Path(md).stem == folder.name):
            protected_parent = _relative_key(folder, sessions_dir) in layout_parents
            matches[folder] = (md, project, agent, protected_parent)
    return ({folder: match for folder, match in matches.items()
             if not any(protected.is_relative_to(folder) for protected in ambiguous)}, layout_parents)


def _regular_file(path):
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and not indexmod.is_redirected(info)


def _regular_directory(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and not indexmod.is_redirected(info)


def _exclusive_session(folder, note):
    owned = {note, note.with_suffix(".canvas")}
    for entry in folder.iterdir():
        if entry.name == "artifacts" and _regular_directory(entry):
            manifest = artifactsmod.read_manifest(entry)
            if manifest is not None:
                names = {*manifest.values(), artifactsmod.MANIFEST_NAME}
                if all(child.name in names and _regular_file(child) for child in entry.iterdir()):
                    continue
        if entry not in owned or not _regular_file(entry):
            return False
    return True


def _mixed_session_ids(folder, agent):
    ids = set()
    for entry in folder.iterdir():
        if entry.suffix.lower() == ".md" and _regular_file(entry):
            fields = indexmod.read_frontmatter(entry)
            if origin := fields.get("originSessionId"):
                source = (fields.get("source", "").strip().casefold()
                          or adapters.infer_source(origin_id=origin, slug=folder.name)
                          or adapters.infer_source(agent))
                ids.add((origin, source, fields.get("project", "").strip()))
                if len(ids) > 1:
                    return True
    return False


def _ambiguous_attachment(path, root, layout_parents):
    key = _relative_key(path, root)
    return (key in layout_parents
            or (len(key) == 1 and key[0] in _RESERVED_CATEGORIES | {"other"})
            or (path.is_dir() and any(indexmod.is_redirected(child.lstat()) or child.is_dir()
                                      for child in path.iterdir())))


def _prune_parents(vault, directory, root):
    while directory != root:
        try:
            indexmod.checked_vault_path(vault, directory)
            directory.rmdir()
        except (ValueError, OSError):
            break
        directory = directory.parent


def _dedupe(matches, layout_parents, vault, sessions_dir, attachments, out_dir, attach_abs) -> list[str]:
    removed = []
    layout_parents.update(_relative_key(parent, sessions_dir)
                          for parent in (out_dir.parent, out_dir.parent.parent))
    for folder, (md, project, agent, protected_parent) in matches.items():
        if folder == out_dir:
            removed.append(folder.name)
            continue
        att = attachments.joinpath(*(name for name in (project, agent, folder.name) if name))
        indexmod.checked_vault_path(vault, folder)
        old_note = Path(md)
        if protected_parent or out_dir.is_relative_to(folder) or not _exclusive_session(folder, old_note):
            old_note.unlink()
            old_canvas = old_note.with_suffix(".canvas")
            if os.path.lexists(old_canvas) and _regular_file(old_canvas):
                old_canvas.unlink()
            removed.append(folder.name)
            continue
        shutil.rmtree(folder)
        _prune_parents(vault, folder.parent, sessions_dir)
        removed.append(folder.name)
        if (out_dir.is_relative_to(att) or attach_abs.is_relative_to(att)
                or not _under(att, attachments) or not os.path.lexists(att)):
            continue
        try:
            indexmod.checked_vault_path(vault, att)
        except ValueError:
            continue
        if att.is_dir() and not _ambiguous_attachment(att, attachments, layout_parents):
            shutil.rmtree(att)
            _prune_parents(vault, att.parent, attachments)
    return removed


def _previous_clustering(matches, steps):
    """同源舊筆記的分組(對不上目前步驟就回 None)。"""
    for md, *_ in matches.values():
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
    entries = [entry.name for entry in sorted(source.iterdir())]
    created = False
    target_existed = os.path.lexists(target)
    try:
        try:
            target.mkdir(exist_ok=False)
            created = True
        except KeyboardInterrupt:
            # mkdir can reach disk before Python can record its return.
            if not target_existed:
                try:
                    info = target.lstat()
                    created = stat.S_ISDIR(info.st_mode) and not indexmod.is_redirected(info)
                except OSError:
                    pass
            raise
        for name in entries:
            (source / name).rename(target / name)
        source.rmdir()
    except BaseException as error:
        if not created:
            raise
        actions = [(source, lambda: source.mkdir(exist_ok=True))]
        for name in reversed(entries):
            entry, destination = source / name, target / name
            if os.path.lexists(destination) and not os.path.lexists(entry):
                actions.append((destination, lambda entry=entry, destination=destination: destination.rename(entry)))
        if target.is_dir():
            actions.append((target, target.rmdir))
        _rollback(error, actions)
        raise


def _render_export(steps, clustering, out_dir, slug, attach_abs, attach_rel, a,
                   origin_id, source, project, replacing, mixed, preserve_attachments=False,
                   artifacts=None):
    stages, backups, moves, file_updates, new_images = [], {}, [], [], []
    created_dirs = []
    targets = [out_dir]
    if a.images or (replacing and attach_abs.exists() and not preserve_attachments):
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
                              noimg=not a.images, origin_id=origin_id, source=source, lang=a.lang,
                              project=project, artifacts=artifacts)
        try:
            for target, new in staged.items():
                if mixed and target == out_dir:
                    continue
                if target == attach_abs and preserve_attachments:
                    if new.is_dir():
                        for image in sorted(new.iterdir()):
                            destination = attach_abs / image.name
                            if os.path.lexists(destination):
                                if not _regular_file(destination) or destination.read_bytes() != image.read_bytes():
                                    raise FileExistsError(f"附件目标内容冲突：{destination}")
                            else:
                                with destination.open("xb") as stream:
                                    new_images.append(destination)
                                    stream.write(image.read_bytes())
                    continue
                if replacing and os.path.lexists(target):
                    backup = new.with_name("previous")
                    backups[target] = backup
                    target.rename(backup)
                    if target == out_dir and not _exclusive_session(backup, backup / f"{slug}.md"):
                        raise FileExistsError(f"会话目录在导出时发生变化：{target}")
                if new.exists():
                    moves.append((target, new))
                    if replacing:
                        new.rename(target)
                    else:
                        _move_directory(new, target)
            if mixed:
                files = [Path(f"{slug}{suffix}") for suffix in (".md", ".canvas")]
                staged_artifacts = staged[out_dir] / "artifacts"
                if staged_artifacts.is_dir():
                    dest = indexmod.checked_vault_path(a.vault, out_dir / "artifacts")
                    if not dest.exists():
                        try:
                            dest.mkdir(exist_ok=False)
                            created_dirs.append(dest)
                        except KeyboardInterrupt:
                            if dest not in created_dirs and _regular_directory(dest):
                                created_dirs.append(dest)
                            raise
                    prior = artifactsmod.read_manifest(dest)
                    manifest_path = dest / artifactsmod.MANIFEST_NAME
                    if prior is None and os.path.lexists(manifest_path):
                        raise ValueError(f"无法更新无效的产物清单：{manifest_path}")
                    prior = prior or {}
                    exported = artifactsmod.read_manifest(staged_artifacts)
                    if exported is None:
                        raise ValueError(f"无效的产物清单：{staged_artifacts}")
                    owned = set(prior.values())
                    replaced = {name.casefold() for name in exported.values()}
                    retained = {key: name for key, name in prior.items()
                                if name.casefold() not in replaced and os.path.lexists(dest / name)}

                    def update_artifact(path, content, can_replace):
                        path = indexmod.checked_vault_path(a.vault, path, directory=False)
                        if os.path.lexists(path):
                            if not can_replace:
                                raise FileExistsError(f"产物与用户文件冲突：{path}")
                            file_updates.append((path, path.read_bytes()))
                            indexmod.replace_file(path, content)
                        else:
                            created_here = False
                            try:
                                with path.open("xb") as stream:
                                    file_updates.append((path, None))
                                    created_here = True
                                    stream.write(content)
                            except KeyboardInterrupt:
                                if not created_here and os.path.lexists(path) and (path, None) not in file_updates:
                                    file_updates.append((path, None))
                                raise

                    for name in sorted(exported.values()):
                        update_artifact(dest / name, (staged_artifacts / name).read_bytes(), name in owned)
                    update_artifact(manifest_path, artifactsmod.manifest_bytes(retained | exported),
                                    artifactsmod.read_manifest(dest) is not None)
                for relative in files:
                    path = indexmod.checked_vault_path(a.vault, out_dir / relative, directory=False)
                    original = path.read_bytes() if path.exists() else None
                    file_updates.append((path, original))
                    indexmod.replace_file(path, (staged[out_dir] / relative).read_bytes())
        except BaseException as error:
            restore = Path.rename if replacing else _move_directory
            _rollback(error, [
                *((path, lambda path=path, original=original: _restore_file(path, original))
                  for path, original in reversed(file_updates)),
                *((path, path.rmdir) for path in reversed(created_dirs)),
                *((path, path.unlink) for path in reversed(new_images)),
                *((target, lambda target=target, new=new: restore(target, new))
                  for target, new in reversed(moves) if target.exists() and not new.exists()),
                *((backup, lambda target=target, backup=backup: backup.rename(target))
                  for target, backup in reversed(list(backups.items())) if backup.exists()),
            ])
            raise
        for backup in backups.values():
            shutil.rmtree(backup)
        return stats
    finally:
        for stage in stages:
            if not (stage / "previous").exists():
                shutil.rmtree(stage)


def _load_session_steps(file_path: str, source_opt: str, *, with_images: bool = False,
                        with_artifacts: bool = False):
    records, meta = adapters.load(file_path, source_opt)
    steps = parse.parse_records(records, with_images=with_images, with_artifacts=with_artifacts)
    origin_id = (meta.get("session_id") or os.path.splitext(os.path.basename(file_path))[0]).strip()
    source = meta.get("source", "session")
    legacy_id = None
    if source in ("codex", "agy"):
        legacy_id = origin_id
        origin_id = f"{source}:{origin_id}"
    return steps, meta, origin_id, source, legacy_id


def _load_topics_input(topics_arg: str) -> dict:
    if topics_arg == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(topics_arg).read_text(encoding="utf-8")
    return clustermod._extract_json(raw)


def cmd_cluster_prompt(a) -> int:
    if not os.path.isfile(a.file):
        print(f"找不到 session 文件：{a.file}", file=sys.stderr)
        return 1
    if a.vault is not None and not os.path.isdir(a.vault):
        print(f"--vault 不是有效目录：{a.vault}", file=sys.stderr)
        return 1
    try:
        steps, meta, origin_id, source, legacy_id = _load_session_steps(
            a.file, a.source, with_images=False,
        )
    except Exception as e:
        print(f"读取/解析失败（{a.source}）：{e}", file=sys.stderr)
        return 1
    if meta.get("internal_cluster"):
        print(f"↷ 跳过 s2o 内部分群临时会话：{a.file}", file=sys.stderr)
        return 0
    if not steps:
        print("没有可导入的步骤（空 session？）", file=sys.stderr)
        return 1

    prev = None
    if a.vault and not a.recluster:
        try:
            sessions_dir = indexmod.checked_vault_path(Path(a.vault), Path(a.vault) / a.subdir)
            matches, _ = _matching_sessions(sessions_dir, origin_id, source, legacy_id)
            prev = _previous_clustering(matches, steps)
        except (OSError, ValueError) as error:
            print(f"读取既有笔记失败：{error}", file=sys.stderr)
            return 1

    if prev:
        prompt = clustermod.build_incremental_prompt(steps, prev, lang=a.lang)
        if prompt is None:
            print("没有新步骤，无需重新分群，可直接运行 s2o import（不会调用模型）", file=sys.stderr)
            return 0
    else:
        prompt = clustermod.build_prompt(steps, lang=a.lang)

    if a.output:
        try:
            out_path = Path(a.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(prompt, encoding="utf-8")
        except OSError as error:
            print(f"写入 prompt 失败：{error}", file=sys.stderr)
            return 1
    else:
        sys.stdout.write(prompt + "\n")
    return 0


def cmd_import(a) -> int:
    if not os.path.isfile(a.file):
        print(f"找不到 session 文件：{a.file}", file=sys.stderr)
        return 1
    if not os.path.isdir(a.vault):
        print(f"--vault 不是有效目录：{a.vault}", file=sys.stderr)
        return 1
    a.vault = str(Path(a.vault).resolve())
    try:
        steps, meta, origin_id, source, legacy_id = _load_session_steps(
            a.file, a.source, with_images=a.images, with_artifacts=not a.no_artifacts,
        )
    except Exception as e:
        print(f"读取/解析失败（{a.source}）：{e}", file=sys.stderr)
        return 1
    if meta.get("internal_cluster"):
        print(f"↷ 跳过 s2o 内部分群临时会话：{a.file}", file=sys.stderr)
        return 0
    if a.project is not None:
        project = project_slug(a.project)
        if not project or any(char in a.project for char in "/\\:"):
            print(f"无效的项目文件夹名：{a.project}", file=sys.stderr)
            return 1
    else:
        project = adapters.project_dir(meta.get("project"))
    if not steps:
        print("没有可导入的步骤（空 session？）", file=sys.stderr)
        return 1

    try:
        sessions_dir, attachment_root = _export_roots(a.vault, a.subdir, a.attachments)
        if not a.no_index:
            indexmod.checked_vault_path(a.vault, sessions_dir / "INDEX.md", directory=False)
        matches, layout_parents = _matching_sessions(sessions_dir, origin_id, source, legacy_id)
    except (OSError, ValueError) as error:
        print(f"导入失败：{error}", file=sys.stderr)
        return 1

    clustering = None
    used_backend = clustermod.normalize_backend(a.cluster)
    if a.topics:
        try:
            external = _load_topics_input(a.topics)
        except (OSError, UnicodeError) as error:
            print(f"读取 --topics 失败：{error}", file=sys.stderr)
            return 1
        except clustermod.ClusterError as error:
            print(f"解析 --topics 失败：{error}", file=sys.stderr)
            return 2
        prev = None if a.recluster else _previous_clustering(matches, steps)
        if prev and clustermod.is_incremental_result(external, prev):
            clustering, n_new = clustermod.merge_incremental(steps, prev, external, lang=a.lang)
            print("  （沿用既有分组；" + (f"按外部 --topics 合并 {n_new} 个新步骤）" if n_new
                                       else "没有新步骤）"))
        else:
            clustering = clustermod.normalize(external, steps, lang=a.lang)
        used_backend = "topics"
    else:
        requested = used_backend
        # 续写的场次:沿用旧分组,只替新步骤分群,主题名才不会每次同步都整批改掉
        if requested != "time" and not a.recluster:
            prev = _previous_clustering(matches, steps)
            if prev:
                if prev["n"] >= len(steps):
                    clustering, _ = clustermod.merge_incremental(steps, prev, None, lang=a.lang)
                    used_backend = "reused"
                    print("  （沿用既有分组；没有新步骤，未调用模型）")
                else:
                    try:
                        resolved = clustermod.resolve_backend(requested)
                        used_backend = resolved
                        clustering, n_new = clustermod.cluster_incremental(
                            steps, prev, backend=resolved, model=a.model, timeout=a.timeout, lang=a.lang)
                        print(f"  （沿用既有分组；只替 {n_new} 个新步骤分群）")
                    except clustermod.ClusterError as e:
                        clustering, _ = clustermod.merge_incremental(steps, prev, None, lang=a.lang)
                        used_backend = "reused"
                        print(f"⚠ 新步骤分群失败：{e}\n  → 沿用既有分组，新步骤先归「其他」", file=sys.stderr)
        if clustering is None:
            if requested == "time":
                clustering = clustermod.cluster(steps, backend="time", lang=a.lang)
                used_backend = "time"
            else:
                try:
                    resolved = clustermod.resolve_backend(requested)
                    used_backend = resolved
                    clustering = clustermod.cluster(steps, backend=resolved, model=a.model,
                                                    timeout=a.timeout, lang=a.lang)
                except clustermod.ClusterError as e:
                    if not a.no_fallback:
                        print(f"⚠ 分群（{used_backend}）失败：{e}\n  → 退回时间分段（--cluster time）", file=sys.stderr)
                        clustering = clustermod.cluster(steps, backend="time", lang=a.lang)
                        used_backend = "time"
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
        out, att, attach_rel = _paths(a.vault, a.subdir, a.attachments, project, agent_dir, slug)
        out_dir = indexmod.checked_vault_path(a.vault, out)
        if out_dir.exists() and (out_dir not in matches
                                 or Path(matches[out_dir][0]) != out_dir / f"{slug}.md"):
            slug = f"{slug}-{hashlib.sha1(origin_id.encode()).hexdigest()[:6]}"
            out, att, attach_rel = _paths(a.vault, a.subdir, a.attachments, project, agent_dir, slug)
            out_dir = indexmod.checked_vault_path(a.vault, out)
        attach_abs = indexmod.checked_vault_path(a.vault, att)
        replacing = out_dir in matches and Path(matches[out_dir][0]) == out_dir / f"{slug}.md"
        mixed = replacing and not _exclusive_session(out_dir, Path(matches[out_dir][0]))
        ambiguous_attachments = attach_abs.exists() and _ambiguous_attachment(
            attach_abs, attachment_root, layout_parents)
        if ambiguous_attachments and a.images and not mixed:
            raise ValueError(f"附件目录包含子目录或链接：{attach_abs}")
        preserve_attachments = attach_abs.exists() and (mixed or ambiguous_attachments)
        artifacts = None
        if not a.no_artifacts:
            fallback_dirs = []
            for folder in sorted(matches, key=lambda folder: folder != out_dir):
                directory = folder / "artifacts"
                try:
                    directory = indexmod.checked_vault_path(a.vault, directory)
                except ValueError:
                    continue
                if _regular_directory(directory):
                    fallback_dirs.append(directory)
            existing = out_dir / "artifacts"
            reserved = set()
            if mixed and _regular_directory(existing):
                manifest = artifactsmod.read_manifest(existing) or {}
                owned = set(manifest.values())
                reserved = {path.name for path in existing.iterdir()
                            if path.name not in owned or not _regular_file(path)}
            artifacts = artifactsmod.collect_artifacts(steps, meta, fallback_dirs=fallback_dirs,
                                                       reserved_names=reserved)
        stats = _render_export(steps, clustering, out_dir, slug, attach_abs, attach_rel, a,
                               origin_id, source, project, replacing=replacing, mixed=mixed,
                               preserve_attachments=preserve_attachments, artifacts=artifacts)
        removed = _dedupe(matches, layout_parents, a.vault, sessions_dir, attachment_root, out_dir, attach_abs)
    except (OSError, ValueError) as error:
        print(f"导入失败：{error}", file=sys.stderr)
        return 1
    if removed:
        print(f"  （取代同源旧版：{', '.join(removed)}）")
    print(f"✓ {project}/{agent_dir}/{slug}")
    artifact_stats = f" · {stats['artifacts']} artifacts" if stats["artifacts"] else ""
    print(f"  {stats['steps']} steps · {stats['topics']} topics · {stats['images']} img · "
          f"{used_backend} · {a.lang} · {title}{artifact_stats}")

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
    try:
        for target in (dst, new_att) if move_attachments else (dst,):
            missing = []
            parent = target.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                try:
                    directory.mkdir()
                    created.append(directory)
                except FileExistsError:
                    if not directory.is_dir():
                        raise
        _move_directory(folder, dst)
        if move_attachments:
            _move_directory(old_att, new_att)
        for name, (original, updated) in updates.items():
            path = dst / name
            attempted.append((path, original))
            indexmod.replace_file(path, updated)
    except BaseException as error:
        actions = [
            (f"{folder / path.name} / {path}",
             lambda path=path, original=original: _restore_file(path, original))
            for path, original in reversed(attempted)
        ]
        if move_attachments and new_att.is_dir() and not os.path.lexists(old_att):
            actions.append((new_att, lambda: _move_directory(new_att, old_att)))
        if dst.is_dir() and not os.path.lexists(folder):
            actions.append((dst, lambda: _move_directory(dst, folder)))
        actions.extend((directory, directory.rmdir) for directory in reversed(created))
        _rollback(error, actions)
        raise


def _restore_file(path, original):
    if original is None:
        path.unlink(missing_ok=True)
    elif path.read_bytes() != original:
        indexmod.replace_file(path, original)


def _backfill_project(note, updates, project):
    if note.name in updates:
        original, updated = updates[note.name]
    else:
        original = updated = note.read_bytes()
    if not (bounds := indexmod.frontmatter_bounds(updated)):
        return
    start, end = bounds
    if any(line.partition(b":")[0] == b"project" for line in updated[start:end].splitlines()):
        return
    newline = b"\r\n" if updated[:start].endswith(b"\r\n") else b"\n"
    field = f"project: {json.dumps(project, ensure_ascii=False)}".encode() + newline
    backfilled = updated[:end] + field + updated[end:]
    # Keep an existing note readable if the additional field would exceed the byte budget.
    if indexmod.frontmatter_bounds(backfilled):
        updates[note.name] = original, backfilled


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
    reserved_sessions, reserved_attachments = set(), set()
    vacated = set()
    layout_parents = _layout_parents(sessions_dir, notes)
    lookups = {}
    for md, project_folder, old_agent in notes:
        folder = Path(md).parent
        if project_folder is not None or folder in seen:
            continue
        fields = indexmod.read_frontmatter(md)
        origin_id = fields.get("originSessionId")
        if not origin_id:
            continue
        seen.add(folder)
        slug = folder.name
        source = adapters.infer_source(fields.get("source"), origin_id, slug) or adapters.infer_source(old_agent)
        if source is None:
            print(f"⚠ {slug}：无法识别来源，跳过", file=sys.stderr)
            skipped += 1
            continue
        agent = adapters.source_dir(source)
        project = project_slug(fields.get("project", ""))
        from_lookup = False
        if not project and not a.no_lookup:
            if source not in lookups:
                try:
                    lookups[source] = adapters.lookup_projects(source)
                except Exception as error:
                    print(f"⚠ {source}：项目反查失败：{error}", file=sys.stderr)
                    lookups[source] = {}
            namespace, separator, raw_id = origin_id.partition(":")
            if not separator or namespace.casefold() != source:
                raw_id = origin_id
            project = project_slug(lookups[source].get(origin_id) or lookups[source].get(raw_id, ""))
            from_lookup = bool(project)
        if not project:
            if a.skip_unknown_project:
                print(f"⚠ {slug}：无法识别项目，跳过", file=sys.stderr)
                skipped += 1
                continue
            project = "Other"
            print(f"⚠ {slug}：无法识别项目，归入 Other", file=sys.stderr)
        dst = sessions_dir / project / agent / slug
        old_parts = (old_agent, slug) if old_agent else (slug,)
        new_parts = (project, agent, slug)
        old_att, new_att = attachments.joinpath(*old_parts), attachments.joinpath(*new_parts)
        old_prefix = "/".join(filter(None, (prefix, *old_parts))) + "/"
        new_prefix = "/".join(filter(None, (prefix, *new_parts))) + "/"
        try:
            dst = indexmod.checked_vault_path(vault, dst, directory=None, vacated=vacated)
            old_att = indexmod.checked_vault_path(vault, old_att, directory=None, vacated=vacated)
            new_att = indexmod.checked_vault_path(vault, new_att, directory=None, vacated=vacated)
            move_attachments = _exists_after_moves(old_att, vacated)
            if (_mixed_session_ids(folder, old_agent) or _relative_key(folder, sessions_dir) in layout_parents
                    or dst.is_relative_to(folder)
                    or new_att.is_relative_to(old_att)
                    or (move_attachments and (not old_att.is_dir()
                                              or _ambiguous_attachment(old_att, attachments, layout_parents)))):
                print(f"⚠ {slug}：目录路径冲突，跳过", file=sys.stderr)
                skipped += 1
                conflicts += 1
                continue
            dst_key = _relative_key(dst, sessions_dir)
            att_key = _relative_key(new_att, attachments)
            note_conflict = _exists_after_moves(dst, vacated) or dst_key in reserved_sessions
            att_conflict = att_key in reserved_attachments or (
                move_attachments and _exists_after_moves(new_att, vacated))
            if note_conflict or att_conflict:
                conflict = dst if note_conflict else new_att
                print(f"⚠ {slug}：目标已存在 {conflict}，跳过", file=sys.stderr)
                skipped += 1
                conflicts += 1
                continue
            updates, missing = _attachment_updates(folder, old_prefix, new_prefix, move_attachments)
            if from_lookup and "project" not in fields:
                _backfill_project(Path(md), updates, project)
            if missing:
                print(f"⚠ {slug}：缺少本地附件，请检查外部同步附件", file=sys.stderr)
            if not a.dry_run:
                _move_session(folder, dst, old_att, new_att, move_attachments, updates)
                _prune_parents(vault, folder.parent, sessions_dir)
                if old_agent:
                    _prune_parents(vault, old_att.parent, attachments)
            else:
                vacated.add(folder)
                if move_attachments:
                    vacated.add(old_att)
            reserved_sessions.add(dst_key)
            reserved_attachments.add(att_key)
            layout_parents.update(_relative_key(parent, sessions_dir)
                                  for parent in (dst.parent, dst.parent.parent))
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
        print(f"{'预览' if a.dry_run else '✓'} {slug} → {project}/{agent}/{slug}"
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
    env_cluster = os.environ.get("S2O_CLUSTER") or "auto"
    p = argparse.ArgumentParser(prog="s2o", description="Claude Code / Copilot / Codex / Antigravity session → Obsidian topic recap")
    p.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, *, require_vault: bool = True):
        sp.add_argument("--vault", default=env_vault, required=require_vault and env_vault is None,
                        help="Obsidian vault root (or set env S2O_VAULT)")
        sp.add_argument("--subdir", default="90-Meta/sessions", help="where sessions live (vault-relative)")
        sp.add_argument("--lang", default=env_lang, choices=i18n.LANGS,
                        help=f"output language (default {env_lang}; or env S2O_LANG)")

    pi = sub.add_parser("import", help="import one session")
    pi.add_argument("file", help="session file (Claude/Copilot/Codex jsonl, or Antigravity .db)")
    common(pi)
    pi.add_argument("--source", default="auto",
                    choices=["auto", "claude", "copilot", "codex", "agy"])
    pi.add_argument("--cluster", default=env_cluster, choices=list(clustermod.CLUSTER_CHOICES),
                    help="clustering backend: auto (host harness or first available CLI), claude (alias claude_cli), codex, agy, or time")
    pi.add_argument("--topics", default=None,
                    help="pre-computed clustering JSON path (or '-' for stdin); skips CLI harness call")
    pi.add_argument("--model", default=None, help="model for the selected CLI harness backend")
    pi.add_argument("--timeout", type=int, default=180, help="CLI harness timeout seconds")
    pi.add_argument("--no-fallback", action="store_true", help="don't fall back to time on CLI harness failure")
    pi.add_argument("--attachments", default="_attachments/sessions", help="where images go (vault-relative)")
    pi.add_argument("--images", action="store_true", help="extract screenshots (default: text-only)")
    pi.add_argument("--no-artifacts", action="store_true", help="skip archiving session artifacts")
    pi.add_argument("--slug", default=None, help="override auto name (<date>-<source>-<title>)")
    pi.add_argument("--project", help="override the detected project directory")
    pi.add_argument("--recluster", action="store_true",
                    help="re-cluster the whole session instead of keeping the existing topic grouping")
    pi.add_argument("--rename", action="store_true",
                    help="on re-import, rename the folder from the new title (default: keep the existing name)")
    pi.add_argument("--no-index", action="store_true", help="don't rebuild INDEX.md after import")
    pi.set_defaults(func=cmd_import)

    pp = sub.add_parser("cluster-prompt", help="export clustering prompt for an external subagent or custom harness")
    pp.add_argument("file", help="session file (Claude/Copilot/Codex jsonl, or Antigravity .db)")
    common(pp, require_vault=False)
    pp.add_argument("--source", default="auto",
                    choices=["auto", "claude", "copilot", "codex", "agy"])
    pp.add_argument("--recluster", action="store_true",
                    help="generate full clustering prompt even if an existing note is found")
    pp.add_argument("-o", "--output", default=None, help="write prompt to file instead of stdout")
    pp.set_defaults(func=cmd_cluster_prompt)

    px = sub.add_parser("index", help="rebuild INDEX.md")
    common(px)
    px.set_defaults(func=cmd_index)

    pm = sub.add_parser("migrate", help="move legacy sessions into project and agent directories")
    common(pm)
    pm.add_argument("--attachments", default="_attachments/sessions", help="where images go (vault-relative)")
    pm.add_argument("--dry-run", action="store_true", help="preview without changing files")
    pm.add_argument("--skip-unknown-project", action="store_true", help="keep sessions with unknown projects in place")
    pm.add_argument("--no-lookup", action="store_true", help="skip local source session lookup")
    pm.add_argument("--no-index", action="store_true", help="don't rebuild INDEX.md after migration")
    pm.set_defaults(func=cmd_migrate)

    a = p.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())
