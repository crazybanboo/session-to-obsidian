"""s2o CLI:把一場 Claude Code / Copilot / Codex / Antigravity session 匯入 Obsidian。

  s2o import <file> --vault <vault根> [--lang en|zh-TW] [--cluster claude_cli|time] ...
  s2o index --vault <vault根>
"""
from __future__ import annotations
import argparse
import glob
import hashlib
import json
import os
import shutil
import sys

from . import __version__, adapters, cluster as clustermod, i18n, index as indexmod, parse, render
from .slugs import session_slug


def _paths(vault, subdir, attachments, slug):
    return (os.path.join(vault, subdir, slug),
            os.path.join(vault, attachments, slug),
            attachments)


def _read_identity(md_path) -> dict:
    fields = {}
    try:
        with open(md_path, encoding="utf-8") as f:
            if f.readline().strip() != "---":
                return fields
            for _ in range(25):
                ln = f.readline()
                if not ln or ln.strip() == "---":
                    break
                key, _, value = ln.partition(":")
                if key in ("originSessionId", "source"):
                    value = value.strip()
                    try:
                        fields[key] = json.loads(value)
                    except ValueError:
                        fields[key] = value.strip('"')
    except (OSError, UnicodeError):
        pass
    return fields


def _read_origin(md_path) -> str | None:
    return _read_identity(md_path).get("originSessionId")


def _matches_session(md_path, origin_id, source, legacy_id) -> bool:
    fields = _read_identity(md_path)
    found_id = fields.get("originSessionId")
    found_source = fields.get("source")
    return (found_id == origin_id and found_source in (None, source)) or (
        legacy_id is not None and found_id == legacy_id and found_source == source
    )


def _folder_origin(folder) -> str | None:
    """folder 內第一個 .md 的 originSessionId(無則 None)。"""
    mds = glob.glob(os.path.join(folder, "*.md"))
    return _read_origin(mds[0]) if mds else None


def _under(child, parent) -> bool:
    """child 確實在 parent 之下(去重刪檔的安全邊界,防誤刪 vault 外)。"""
    try:
        return os.path.commonpath([os.path.abspath(child), os.path.abspath(parent)]) == \
            os.path.abspath(parent)
    except Exception:
        return False


def _dedupe(sessions_dir, vault, attachments, origin_id, source, legacy_id) -> list[str]:
    """匯入前先刪同源舊資料夾(免標題變動產生重複)。只刪 sessions_dir 之下的。"""
    if not origin_id:
        return []
    removed = []
    for md in glob.glob(os.path.join(sessions_dir, "*", "*.md")):
        if not _matches_session(md, origin_id, source, legacy_id):
            continue
        folder = os.path.dirname(md)
        slug = os.path.basename(folder)
        att = os.path.join(vault, attachments, slug)
        if _under(folder, sessions_dir):
            shutil.rmtree(folder, ignore_errors=True)
            if _under(att, os.path.join(vault, attachments)):
                shutil.rmtree(att, ignore_errors=True)
            removed.append(slug)
    return removed


def _previous_clustering(sessions_dir, origin_id, source, legacy_id, steps):
    """同源舊筆記的分組(對不上目前步驟就回 None)。"""
    for md in glob.glob(os.path.join(sessions_dir, "*", "*.md")):
        if _matches_session(md, origin_id, source, legacy_id):
            try:
                with open(md, encoding="utf-8") as f:
                    return clustermod.load_previous(f.read(), steps)
            except Exception:
                return None
    return None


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
    sessions_dir = os.path.join(a.vault, a.subdir)
    backend = a.cluster
    clustering = None
    # 續寫的場次:沿用舊分組,只替新步驟分群,主題名才不會每次同步都整批改掉
    if backend == "claude_cli" and not a.recluster:
        prev = _previous_clustering(sessions_dir, origin_id, source, legacy_id, steps)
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
    removed = _dedupe(sessions_dir, a.vault, a.attachments, origin_id, source, legacy_id)
    # 重匯預設沿用既有資料夾名:重新分群會產生新標題,跟著改名會讓 wikilink 與外部引用全部失效。
    # 要用新標題命名就加 --rename,或直接給 --slug。
    if a.slug:
        slug = a.slug
    elif removed and not a.rename:
        slug = removed[0]
    else:
        slug = session_slug(meta.get("date", ""), source, title)

    out_dir, attach_abs, attach_rel = _paths(a.vault, a.subdir, a.attachments, slug)
    if _folder_origin(out_dir) not in (None, origin_id):     # 不同場撞同標題 → 加後綴
        slug = f"{slug}-{hashlib.sha1(origin_id.encode()).hexdigest()[:6]}"
        out_dir, attach_abs, attach_rel = _paths(a.vault, a.subdir, a.attachments, slug)

    stats = render.render(steps, clustering, out_dir, slug, attach_abs, attach_rel,
                          noimg=not a.images, origin_id=origin_id, source=source, lang=a.lang)
    if removed:
        print(f"  （取代同源旧版：{', '.join(removed)}）")
    print(f"✓ {slug}")
    print(f"  {stats['steps']} steps · {stats['topics']} topics · {stats['images']} img · "
          f"{backend} · {a.lang} · {title}")

    if not a.no_index:
        ix = indexmod.build_index(sessions_dir, lang=a.lang)
        print(f"  INDEX.md: {ix['sessions']} sessions · {ix['topics']} topics")
    return 0


def cmd_index(a) -> int:
    ix = indexmod.build_index(os.path.join(a.vault, a.subdir), lang=a.lang)
    print(f"✓ INDEX.md: {ix['sessions']} sessions · {ix['topics']} topics")
    return 0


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

    a = p.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())
