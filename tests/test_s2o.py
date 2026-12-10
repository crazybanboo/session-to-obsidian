"""s2o 單元測試 — 釘住得來不易的邏輯(分群契約 / fence / copilot replay / slug)。
跑法:pip install pytest && pytest
"""
import base64
import json
import os
import sqlite3
import sys
from pathlib import Path

from s2o.parse import Step, clean, parse_records, dump_intents
from s2o.render import demote_headings, escape_html_tags, render, step_heading
from s2o.slugs import title_slug, session_slug
from s2o.cluster import normalize, _extract_json, ClusterError
from s2o.adapters import agy, claude, codex, copilot, detect
from s2o.artifacts import MANIFEST_NAME, Artifact, collect_artifacts, normalize_path, read_manifest
from s2o.index import build_index
from s2o.cli import _under, _read_origin
import pytest


def _artifact_tool(name="Write", path=None, **inp):
    if path is not None:
        inp["file_path"] = str(path)
    return {"type": "tool_use", "name": name, "input": inp}


def _artifact_turn(intent, prose="", *tools, sid="artifacts"):
    return [
        {"sessionId": sid, "message": {"role": "user", "content": intent}},
        {"sessionId": sid, "message": {"role": "assistant",
                                      "content": [*tools, {"type": "text", "text": prose}]}},
    ]


def _write_records(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def _artifact_import_args(vault, source, slug="artifact-session"):
    return ["import", str(source), "--vault", str(vault), "--subdir", "sessions",
            "--cluster", "time", "--project", "Example", "--slug", slug]


def test_agy_formal_artifacts_and_orca_visual_archive(tmp_path, capsys):
    from s2o.cli import main

    home = tmp_path / ".gemini" / "antigravity-cli"
    brain = home / "brain" / "conv-1"
    brain.mkdir(parents=True)
    for directory in ("scratch", ".system_generated"):
        (brain / directory).mkdir()
        (brain / directory / "internal.md").write_text("internal")
    for name, flags in [
        ("sidecar.md", {}), ("hidden.md", {"UserFacing": False}), ("malformed.md", []),
    ]:
        (brain / name).write_text(name)
        (brain / f"{name}.metadata.json").write_text(json.dumps(flags))
    formal = brain / "formal.md"
    formal.write_bytes(b"edited disk draft\r\n")
    visual = tmp_path / ".orca" / "chat-scratch" / "agy" / "guide.html"
    visual.parent.mkdir(parents=True)
    visual.write_bytes(b"<p>final\x00</p>\r\n")
    workspace = tmp_path / "project"
    workspace.mkdir()
    source_code = workspace / "main.py"
    source_code.write_text("workspace")
    (visual.parent / "guide.visual-check.json").write_text("{}")
    prose = (
        '::orca-visual{file="guide.html" title="Guide"}\n'
        f"[Plan]({formal.as_uri()}#L1-L20) and [Visual]({visual})\n"
        f"[Workspace]({source_code.as_uri()})\n"
        f"[Scratch]({(brain / 'scratch/internal.md').as_uri()})\n"
        f"[System]({(brain / '.system_generated/internal.md').as_uri()})"
    )
    conversations = home / "conversations"
    conversations.mkdir()
    source = conversations / "conv-1.db"
    db = _agy_db(source)
    args = [
        {"Path": str(formal), "Content": "initial", "ArtifactMetadata": {"UserFacing": True}},
        {"Path": str(brain / "missing.md"), "Content": "old", "ArtifactMetadata": {}},
        {"Path": str(brain / "missing.md"), "Content": "latest", "ArtifactMetadata": {}},
        {"Path": str(brain / "scratch/internal.md"), "ArtifactMetadata": {}},
        {"Path": str(brain / ".system_generated/internal.md"), "ArtifactMetadata": {}},
        {"Path": str(brain / "hidden.md"), "ArtifactMetadata": {"UserFacing": False}},
        {"Path": str(visual), "Content": "draft"},
        {"Path": str(source_code), "Content": "ordinary workspace source"},
        {"Path": str(visual.parent / "guide.visual-check.json"), "Content": "{}"},
    ]
    calls = [(7, _pb((1, str(i)), (2, "write_file"), (3, json.dumps(inp))))
             for i, inp in enumerate(args)]
    for i, kind, payload in [(0, 14, _pb((19, _pb((2, "Create deliverables"))))),
                             (1, 15, _pb((20, _pb((1, prose), *calls))))]:
        db.execute("INSERT INTO steps (idx, step_type, step_payload) VALUES (?,?,?)", (i, kind, payload))
    db.commit()
    db.close()

    records, meta = agy.load(source)
    assert meta["artifact_dir"] == str(brain)
    steps = parse_records(records)
    assert str(source_code) in steps[0].files
    assert all(event["path"] != str(source_code) for event in steps[0].artifact_events)
    assert not parse_records(records, with_artifacts=False)[0].artifact_events
    assert main(_artifact_import_args(tmp_path, source)) == 0
    folder = tmp_path / "sessions/Example/Agy/artifact-session"
    data = {p.name: p.read_bytes() for p in (folder / "artifacts").iterdir() if p.name != MANIFEST_NAME}
    assert data == {"formal.md": b"edited disk draft\r\n", "missing.md": b"latest",
                    "sidecar.md": b"sidecar.md", "guide.html": b"<p>final\x00</p>\r\n"}
    note = (folder / "artifact-session.md").read_text(encoding="utf-8")
    assert "\n## 产物\n" in note
    assert "> 🌐 **交互页面**：[Guide](artifacts/guide.html)（`guide.html`）" in note
    assert "[Plan](artifacts/formal.md#L1-L20)" in note
    assert "[Visual](artifacts/guide.html)" in note
    assert source_code.as_uri() in note and "::orca-visual" not in note
    assert "4 artifacts" in capsys.readouterr().out
    (brain / "sidecar.md").unlink()
    assert main(_artifact_import_args(tmp_path, source)) == 0
    assert (folder / "artifacts/sidecar.md").read_bytes() == b"sidecar.md"


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_orca_visual_adapter_discovery_and_prose_rewriting(tmp_path, agent):
    from s2o.cli import main

    scratch = tmp_path / "home with spaces/.orca/chat-scratch"
    scoped = scratch / "scoped"
    scoped.mkdir(parents=True)
    page = scoped / "图 50% (draft) [r] #1.html"
    page.write_bytes(b"html")
    scratch_only = scoped / "hint.svg"
    scratch_only.write_bytes(b"svg")
    code_only = scoped / "only-in-code.htm"
    code_only.write_bytes(b"code")
    absolute = f"[page]({page.as_uri()}#section)"
    raw_link = f"[raw](<{str(page).replace('#', '%23')}>)"
    prose = (
        '::orca-visual{file="hint.svg" title="Diagram"}\n'
        f"{absolute}\n{raw_link}\n![preview]({page.as_uri()})\n"
        f"~~~markdown\n{absolute}\n[code]({code_only})\n"
        '::orca-visual{file="only-in-code.htm"}\n~~~\n'
        f"> ~~~markdown\n> {absolute}\n> ~~~\n"
        f"- ~~~markdown\n  {absolute}\n  ~~~\n"
        f"1. Example\n    ~~~markdown\n    {absolute}\n    ~~~\n"
        f"`{absolute}`\n"
        f"``multiline\n{absolute}\n``\n"
        f"[text `]({page.as_uri()})`\n"
        '<proposed_plan>Inline plan</proposed_plan>'
    )
    source = tmp_path / f"{agent}.jsonl"
    if agent == "codex":
        records = [
            {"type": "session_meta", "payload": {"id": "artifact-id",
                                                "hint": str(scratch / "meta")}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                 "content": [{"type": "input_text", "text": "Create"}]}},
            {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec",
                                                 "input": f'write("{scratch_only}")'}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "write_file",
                                                 "arguments": json.dumps({"path": str(page),
                                                                          "content": "draft"})}},
            {"type": "response_item", "payload": {"type": "custom_tool_call_output",
                                                 "output": f'"{scratch / "output"}"'}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                 "content": [{"type": "output_text", "text": prose}]}},
        ]
        adapter = codex
        assert_dirs = [str(scratch / "meta"), str(scoped), str(scratch / "output")]
    else:
        records = [{"type": "attachment", "attachment": {"snapshot": f'ORCA="{scoped}"'}}]
        records.extend(_artifact_turn("Create", prose, _artifact_tool(path=page, content="draft")))
        adapter = claude
        assert_dirs = [str(scoped)]
    _write_records(source, records)
    parsed, meta = adapter.load(source)
    assert meta["scratch_dirs"] == [normalize_path(path) for path in assert_dirs]
    assert main([*_artifact_import_args(tmp_path, source), "--lang", "en"]) == 0
    folder = tmp_path / "sessions/Example" / agent.capitalize() / "artifact-session"
    assert {p.name for p in (folder / "artifacts").iterdir()} == {page.name, scratch_only.name, MANIFEST_NAME}
    assert (folder / "artifacts" / page.name).read_bytes() == b"html"
    note = (folder / "artifact-session.md").read_text(encoding="utf-8")
    portable = "artifacts/图%2050%25%20%28draft%29%20%5Br%5D%20%231.html"
    assert f"[page]({portable}#section)" in note and f"![preview]({portable})" in note
    assert f"[raw]({portable})" in note
    assert f"`{absolute}`" in note and f"~~~markdown\n{absolute}" in note
    assert f"> ~~~markdown\n> {absolute}\n> ~~~" in note
    assert f"- ~~~markdown\n  {absolute}\n  ~~~" in note
    assert f"1. Example\n    ~~~markdown\n    {absolute}\n    ~~~" in note
    assert f"``multiline\n{absolute}\n``" in note
    assert f"[text `]({page.as_uri()})`" in note
    assert '> 🌐 **Interactive page**: [Diagram](artifacts/hint.svg)' in note
    assert '::orca-visual{file="only-in-code.htm"}' in note
    assert "🔧 " in note and "\n📦 " in note
    assert parse_records(parsed)[0].artifact_events


def test_claude_plan_fallback_and_windows_path_normalization(tmp_path):
    plan = tmp_path / ".claude/plans/draft.md"
    windows = r"C:\Users\Dev\.orca\chat-scratch\id\view.svg"
    records = _artifact_turn("Plan", f"[Draft]({plan.as_uri()}#part)",
                             _artifact_tool(path=plan, content="previous plan"))
    records.extend(_artifact_turn("Approve", "",
                                  _artifact_tool("ExitPlanMode", plan="approved plan")))
    records.extend(_artifact_turn("Visual",
                                  r"[raw](c:\Users\Dev\.orca\chat-scratch\id\view.svg#L1)"
                                  "\n[uri](file:///C:/Users/Dev/.orca/chat-scratch/id/view.svg)",
                                  _artifact_tool(path=windows, content="<svg/>")))
    steps = parse_records(records)
    artifacts = collect_artifacts(steps, {})
    assert [(a.saved_name, a.kind, a.step_indices, a.data) for a in artifacts] == [
        ("draft.md", "plan", [0, 1], b"approved plan"),
        ("view.svg", "visual", [2], b"<svg/>"),
    ]
    stats = render(steps, {"topics": [{"name": "Topic", "steps": [1, 2, 3]}]},
                   str(tmp_path / "out"), "note", "", "", artifacts=artifacts)
    note = (tmp_path / "out/note.md").read_text(encoding="utf-8")
    assert stats["artifacts"] == 2
    assert "[Draft](artifacts/draft.md#part)" in note
    assert "[raw](artifacts/view.svg#L1)" in note and "[uri](artifacts/view.svg)" in note
    plan.parent.mkdir(parents=True)
    plan.write_bytes(b"final on disk")
    assert collect_artifacts(steps, {})[0].data == b"final on disk"


def test_plan_approval_consumes_only_the_most_recent_written_plan(tmp_path):
    plan = tmp_path / ".claude/plans/draft.md"
    unrelated = plan.with_name("older.md")
    records = _artifact_turn("Draft", "", _artifact_tool(path=plan, content="draft"),
                             _artifact_tool("Read", unrelated))
    records.extend(_artifact_turn("Approve", "", _artifact_tool("ExitPlanMode", plan="named approval")))
    records.extend(_artifact_turn("Unrelated", "", _artifact_tool("Read", plan),
                                  _artifact_tool("ExitPlanMode", plan="independent approval")))
    artifacts = collect_artifacts(parse_records(records), {})
    assert [(a.saved_name, a.data) for a in artifacts] == [
        ("draft.md", b"named approval"), ("plan.md", b"independent approval"),
    ]
    assert artifacts[1].source_key == "exit_plan:2:0"


def test_bare_visual_resolution_stays_scoped_and_requires_unique_global_match(tmp_path):
    root = tmp_path / ".orca/chat-scratch"
    paths = [root / folder / "same.html" for folder in ("first", "later", "scoped")]
    for stamp, path in zip((100, 200, 300), paths):
        path.parent.mkdir(parents=True)
        path.write_text(str(stamp))
        os.utime(path, (stamp, stamp))
    prose = '::orca-visual{file="same.html"}\n::orca-visual{file="../same.html"}'
    steps = [Step("first", asst=[prose], ts=101), Step("later", asst=[prose], ts=199)]
    scoped = collect_artifacts(steps, {"scratch_dirs": [str(paths[2].parent)]}, chat_scratch_root=root)
    assert [(a.data, a.step_indices) for a in scoped] == [(b"300", [0, 1])]
    nearest = collect_artifacts(steps, {"scratch_dirs": [str(p.parent) for p in paths]}, chat_scratch_root=root)
    assert [(a.saved_name, a.data, a.step_indices) for a in nearest] == [
        ("same.html", b"100", [0]), ("same-2.html", b"200", [1]),
    ]
    render(steps, {"topics": [{"name": "Topic", "steps": [1, 2]}]},
           str(tmp_path / "rendered"), "note", "", "", artifacts=nearest)
    note = (tmp_path / "rendered/note.md").read_text(encoding="utf-8")
    assert "](artifacts/same.html)" in note.split("## #2")[0]
    assert "](artifacts/same-2.html)" in note.split("## #2")[1]
    assert note.count('::orca-visual{file="../same.html"}') == 2
    assert collect_artifacts(steps, {}, chat_scratch_root=root) == []
    paths[0].unlink()
    paths[2].unlink()
    assert collect_artifacts(steps, {"scratch_dirs": [str(paths[0].parent)]}, chat_scratch_root=root) == []
    assert collect_artifacts(steps, {}, chat_scratch_root=root)[0].data == b"200"
    unsupported = paths[1].with_suffix(".json")
    unsupported.write_text("{}")
    directive = f'::orca-visual{{file="{unsupported.as_posix()}"}}\n::orca-visual{{file="same.json"}}'
    assert not collect_artifacts([Step("JSON", asst=[directive])], {}, chat_scratch_root=root)


@pytest.mark.parametrize("scope", ["path", "scoped-pathless", "unscoped-pathless"])
def test_bare_visual_recovers_recorded_identity_without_a_unique_disk_match(tmp_path, scope):
    from s2o.artifacts import manifest_bytes, path_key

    root = tmp_path / ".orca/chat-scratch"
    first, second = root / "first/diagram.html", root / "second/diagram.html"
    other = root / "unrelated/diagram.html"
    folders = [first.parent, second.parent]
    for folder in (*folders, other.parent):
        folder.mkdir(parents=True)
    other.write_bytes(b"other chat")
    if scope == "unscoped-pathless":
        first.write_bytes(b"sibling chat")
    meta = {"scratch_dirs": [str(folder) for folder in folders]} if scope != "unscoped-pathless" else {}
    identity = f"path:{path_key(normalize_path(str(second)))}" if scope == "path" else "visual:diagram.html"
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "diagram-2.html").write_bytes(b"previous archive")
    (archive / MANIFEST_NAME).write_bytes(manifest_bytes({identity: "diagram-2.html"}))
    steps = [Step("Review", asst=['::orca-visual{file="diagram.html"}'])]
    artifacts = collect_artifacts(steps, meta, fallback_dirs=[archive], chat_scratch_root=root)
    assert [(a.saved_name, a.source_key, a.data) for a in artifacts] == [
        ("diagram-2.html", identity, b"previous archive"),
    ]


def test_artifact_size_caps_and_sanitized_collisions(tmp_path, capsys):
    from s2o.artifacts import _MAX_ARTIFACT_BYTES, _safe_name

    scratch = tmp_path / ".orca/chat-scratch/run"
    scratch.mkdir(parents=True)
    oversized = scratch / "oversized.html"
    with oversized.open("wb") as f:
        f.truncate(_MAX_ARTIFACT_BYTES + 1)
    records = _artifact_turn(
        "Files", "",
        _artifact_tool(path=oversized, content="small fallback"),
        _artifact_tool(path=scratch / "big-inline.html", content="x" * (_MAX_ARTIFACT_BYTES + 1)),
        _artifact_tool(path=scratch / "A.md", content="first"),
        _artifact_tool(path=scratch / "elsewhere/a.md", content="second"),
    )
    assert [(a.saved_name, a.data) for a in collect_artifacts(parse_records(records), {})] == [
        ("A.md", b"first"), ("a-2.md", b"second"),
    ]
    assert _safe_name("A<:>.md") == "A.md"
    assert _safe_name("<\x01>") == "artifact.txt"
    assert capsys.readouterr().err.count("⚠ Artifact exceeds 5 MiB:") == 2


def test_artifact_load_rejects_symlinked_sources_and_fallbacks(tmp_path):
    scratch = tmp_path / ".orca/chat-scratch/run"
    scratch.mkdir(parents=True)
    secret = tmp_path / "secret.html"
    secret.write_bytes(b"private")
    redirect = scratch / "redirect.html"
    try:
        redirect.symlink_to(secret)
        (scratch / "redirect-dir").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("filesystem cannot create symlinks")
    records = _artifact_turn(
        "Files", f"[Unsafe]({redirect.as_uri()})",
        _artifact_tool(path=redirect, content="unsafe fallback"),
        _artifact_tool(path=scratch / "redirect-dir/secret.html", content="unsafe parent"),
    )
    steps = parse_records(records)
    fallback = tmp_path / "previous"
    fallback.mkdir()
    (fallback / "redirect.html").write_text("previous archive")
    (fallback / "unavailable.html").symlink_to(secret)
    steps[0].asst += [f"[Unavailable]({scratch / 'unavailable.html'})"]
    artifacts = collect_artifacts(steps, {}, fallback_dirs=[fallback])
    assert not artifacts
    render(steps, {"topics": [{"name": "Topic", "steps": [1]}]},
           str(tmp_path / "safe"), "note", "", "", artifacts=artifacts)
    note = (tmp_path / "safe/note.md").read_text(encoding="utf-8")
    assert f"[Unsafe]({redirect.as_uri()})" in note
    assert "[Unavailable](artifacts/" not in note


def test_artifact_reimport_keeps_groups_and_recovers_old_archive(tmp_path, monkeypatch):
    from s2o import cluster
    from s2o.cli import main

    page = tmp_path / ".orca/chat-scratch/original/visual.html"
    page.parent.mkdir(parents=True)
    page.write_bytes(b"disk export")
    source = tmp_path / "source.jsonl"
    records = _artifact_turn("Make a visual", f"[Visual]({page.as_uri()})\n"
                             '::orca-visual{file="visual.html" title="Visual"}')
    _write_records(source, records)
    args = _artifact_import_args(tmp_path, source)
    args[args.index("time")] = "claude_cli"
    grouping = {"title": "Original", "topics": [{"name": "Stable topic", "steps": [1]}]}
    monkeypatch.setattr(cluster, "cluster", lambda *a, **kw: grouping)
    assert main(args) == 0
    sessions = tmp_path / "sessions"
    folder = sessions / "Example/Claude/artifact-session"
    note = folder / "artifact-session.md"
    old = sessions / "legacy"
    folder.rename(old)
    page.unlink()
    records.extend(_artifact_turn("Follow up", "Done."))
    _write_records(source, records)

    def incremental(steps, previous, **kwargs):
        assert previous == {**grouping, "n": 1}
        assert len(steps) == 2
        return {"title": "Original", "topics": [{"name": "Stable topic", "steps": [1, 2]}]}, 1

    monkeypatch.setattr(cluster, "cluster_incremental", incremental)
    assert main(args) == 0
    assert not old.exists()
    assert (folder / "artifacts/visual.html").read_bytes() == b"disk export"
    contents = note.read_text(encoding="utf-8")
    assert "[Visual](artifacts/visual.html)" in contents
    assert "[[#主题 1 · Stable topic|Stable topic]]" in contents
    assert "## #2 · Follow up" in contents
    assert page.as_uri() not in contents


def test_import_no_artifacts_keeps_original_prose_and_stats(tmp_path, capsys):
    from s2o.cli import main

    page = tmp_path / ".orca/chat-scratch/run/visual.html"
    source = tmp_path / "source.jsonl"
    directive = '::orca-visual{file="visual.html"}'
    _write_records(source, _artifact_turn("Visual", directive,
                                        _artifact_tool(path=page, content="<p>Hi</p>")))
    assert main([*_artifact_import_args(tmp_path, source), "--lang", "en", "--no-artifacts"]) == 0
    note, = (tmp_path / "sessions").rglob("artifact-session.md")
    body = note.read_text(encoding="utf-8")
    assert "> 1 steps · 1 topics · 0 images · Canvas: [[artifact-session.canvas]]" in body
    assert directive in body and "## artifacts" not in body and "📦" not in body
    assert not (note.parent / "artifacts").exists()
    assert " artifacts" not in capsys.readouterr().out


@pytest.mark.parametrize("already_archived", [False, True])
@pytest.mark.parametrize("failure", ["second.html", MANIFEST_NAME])
def test_mixed_artifact_export_restores_files_and_created_directory(tmp_path, monkeypatch, already_archived, failure):
    from s2o import index
    from s2o.cli import main

    scratch = tmp_path / ".orca/chat-scratch/mixed"
    source = tmp_path / "source.jsonl"
    args = _artifact_import_args(tmp_path, source)
    tools = [_artifact_tool(path=scratch / "first.html", content="previous")] if already_archived else []
    _write_records(source, _artifact_turn("First turn", "Prior note", *tools))
    assert main(args) == 0
    note, = (tmp_path / "sessions").rglob("artifact-session.md")
    artifact_dir = note.parent / "artifacts"
    original = {path: path.read_bytes() for path in (note, note.with_suffix(".canvas"))}
    extra = note.parent / "personal.txt"
    extra.write_bytes(b"user file")
    original[extra] = b"user file"
    if already_archived:
        personal_artifact = artifact_dir / "personal.md"
        personal_artifact.write_bytes(b"user artifact")
        original[personal_artifact] = b"user artifact"
        original[artifact_dir / "first.html"] = b"previous"
        original[artifact_dir / MANIFEST_NAME] = (artifact_dir / MANIFEST_NAME).read_bytes()

    _write_records(source, _artifact_turn("Second turn", "New note",
                                        _artifact_tool(path=scratch / "first.html", content="updated"),
                                        _artifact_tool(path=scratch / "second.html", content="new")))
    replace = index.replace_file
    open_path = Path.open
    target = artifact_dir / failure

    def fail_after_replacing_artifact(path, data):
        replace(path, data)
        if path == target and data != original.get(path):
            raise OSError("simulated artifact replacement failure")

    def interrupt_after_creating_artifact(path, mode="r", *args, **kwargs):
        stream = open_path(path, mode, *args, **kwargs)
        if path == target and mode == "xb":
            stream.close()
            raise KeyboardInterrupt
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(index, "replace_file", fail_after_replacing_artifact)
        patch.setattr(Path, "open", interrupt_after_creating_artifact)
        if target in original:
            assert main(args) == 1
        else:
            with pytest.raises(KeyboardInterrupt):
                main(args)
    assert all(path.read_bytes() == data for path, data in original.items())
    assert not (artifact_dir / "second.html").exists()
    assert artifact_dir.exists() == already_archived
    assert main(args) == 0
    assert (artifact_dir / "first.html").read_bytes() == b"updated"
    assert (artifact_dir / "second.html").read_bytes() == b"new"
    assert extra.read_bytes() == b"user file"
    if already_archived:
        assert personal_artifact.read_bytes() == b"user artifact"


def test_mixed_artifact_export_rejects_redirected_destinations(tmp_path):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    args = _artifact_import_args(tmp_path, source)
    _write_records(source, _artifact_turn("First turn"))
    assert main(args) == 0
    note, = (tmp_path / "sessions").rglob("artifact-session.md")
    before = note.read_bytes()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "page.html"
    target.write_bytes(b"outside file")
    artifact_dir = note.parent / "artifacts"
    try:
        artifact_dir.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("filesystem cannot create symlinks")
    page = tmp_path / ".orca/chat-scratch/run/page.html"
    _write_records(source, _artifact_turn("Second turn", "", _artifact_tool(path=page, content="new")))
    assert main(args) == 1
    assert note.read_bytes() == before and target.read_bytes() == b"outside file"
    artifact_dir.unlink()
    artifact_dir.mkdir()
    (artifact_dir / target.name).symlink_to(target)
    assert main(args) == 0
    assert (artifact_dir / target.name).is_symlink() and target.read_bytes() == b"outside file"
    assert (artifact_dir / "page-2.html").read_bytes() == b"new"


def test_migrate_preserves_artifacts_and_index_ignores_archived_markdown(tmp_path, monkeypatch):
    from s2o import index
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    old = sessions / "legacy"
    old_artifacts = old / "artifacts"
    old_artifacts.mkdir(parents=True)
    note = old / "legacy.md"
    original = (b'---\noriginSessionId: "claude-id"\nsource: "claude"\n---\n# Managed\n'
                b'[Plan](artifacts/plan.md)\n![[_attachments/sessions/legacy/shot.png]]\n')
    note.write_bytes(original)
    archived = b'---\noriginSessionId: "not-a-session"\nsource: "claude"\n---\n# Archived plan'
    (old_artifacts / "plan.md").write_bytes(archived)
    attachment = tmp_path / "_attachments/sessions/legacy/shot.png"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"png")
    expected = sessions / "Other/Claude/legacy"
    args = ["migrate", "--vault", str(tmp_path), "--subdir", "sessions", "--no-lookup"]
    replace = index.replace_file

    def fail_after_migration(path, data):
        replace(path, data)
        if path == expected / note.name and data != original:
            raise OSError("simulated migration update failure")

    with monkeypatch.context() as patch:
        patch.setattr(index, "replace_file", fail_after_migration)
        assert main(args) == 1
    assert note.read_bytes() == original
    assert (old_artifacts / "plan.md").read_bytes() == archived
    assert attachment.read_bytes() == b"png"
    assert not expected.exists()
    assert main(args) == 0
    assert not old.exists()
    assert (expected / "artifacts/plan.md").read_bytes() == archived
    assert "[Plan](artifacts/plan.md)" in (expected / note.name).read_text(encoding="utf-8")
    output = (sessions / "INDEX.md").read_text(encoding="utf-8")
    assert "Managed" in output and "Archived plan" not in output


def test_mixed_import_reserves_personal_filename_and_preserves_it_on_dedupe(tmp_path):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    scratch = tmp_path / ".orca/chat-scratch/run"
    args = _artifact_import_args(tmp_path, source)
    _write_records(source, _artifact_turn("First", "", _artifact_tool(path=scratch / "owned.html", content="one")))
    assert main(args) == 0
    note, = (tmp_path / "sessions").rglob("artifact-session.md")
    folder = note.parent / "artifacts"
    personal = folder / "personal.html"
    personal.write_bytes(b"personal")
    records = _artifact_turn("First", "", _artifact_tool(path=scratch / "owned.html", content="two"),
                             _artifact_tool(path=scratch / "personal.html", content="exported"))
    _write_records(source, records)
    assert main(args) == 0
    assert personal.read_bytes() == b"personal"
    assert (folder / "owned.html").read_bytes() == b"two"
    assert (folder / "personal-2.html").read_bytes() == b"exported"
    manifest = (folder / MANIFEST_NAME).read_bytes()
    assert set(read_manifest(folder).values()) == {"owned.html", "personal-2.html"}
    assert main([*args, "--no-artifacts"]) == 0
    assert personal.read_bytes() == b"personal" and (folder / MANIFEST_NAME).read_bytes() == manifest
    assert "## 产物" not in note.read_text(encoding="utf-8")
    args[args.index("Example")] = "Moved"
    assert main(args) == 0
    assert not note.exists() and personal.read_bytes() == b"personal"
    moved, = (tmp_path / "sessions/Moved").rglob("artifact-session.md")
    assert (moved.parent / "artifacts/personal-2.html").read_bytes() == b"exported"
    assert main([*args, "--no-artifacts"]) == 0
    assert not (moved.parent / "artifacts").exists()


@pytest.mark.parametrize("invalid_manifest", [False, True])
def test_mixed_import_cannot_claim_personal_files_from_unowned_directory(tmp_path, invalid_manifest):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    args = _artifact_import_args(tmp_path, source)
    _write_records(source, _artifact_turn("Before"))
    assert main(args) == 0
    note, = (tmp_path / "sessions").rglob("artifact-session.md")
    before = note.read_bytes()
    folder = note.parent / "artifacts"
    folder.mkdir()
    personal = folder / "Page.html"
    personal.write_bytes(b"personal")
    if invalid_manifest:
        (folder / MANIFEST_NAME).write_bytes(b"personal manifest")
    page = tmp_path / ".orca/chat-scratch/run/page.html"
    _write_records(source, _artifact_turn("After", "", _artifact_tool(path=page, content="exported")))
    assert main(args) == int(invalid_manifest)
    assert personal.read_bytes() == b"personal"
    if invalid_manifest:
        assert (folder / MANIFEST_NAME).read_bytes() == b"personal manifest"
        assert note.read_bytes() == before
    else:
        assert (folder / "page-2.html").read_bytes() == b"exported"
        assert set(read_manifest(folder).values()) == {"page-2.html"}


def test_reimport_preserves_same_name_artifact_identities_and_recovers_oversized_sources(tmp_path, capsys):
    from s2o.artifacts import _MAX_ARTIFACT_BYTES
    from s2o.cli import main

    scratch = tmp_path / ".orca/chat-scratch"
    left = scratch / "left/shared.html"
    right = scratch / "right/shared.html"
    for path, data in ((left, b"left"), (right, b"right")):
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
    source = tmp_path / "source.jsonl"
    args = _artifact_import_args(tmp_path, source)
    _write_records(source, _artifact_turn("Export", f"[Left]({left.as_uri()}) [Right]({right.as_uri()})"))
    assert main(args) == 0
    note, = (tmp_path / "sessions").rglob("artifact-session.md")
    folder = note.parent / "artifacts"
    manifest = (folder / MANIFEST_NAME).read_bytes()
    left.unlink()
    with right.open("wb") as f:
        f.truncate(_MAX_ARTIFACT_BYTES + 1)
    _write_records(source, _artifact_turn("Export", f"[Right]({right.as_uri()}) [Left]({left.as_uri()})"))
    assert main(args) == 0
    assert (folder / MANIFEST_NAME).read_bytes() == manifest
    assert (folder / "shared.html").read_bytes() == b"left"
    assert (folder / "shared-2.html").read_bytes() == b"right"
    assert "[Right](artifacts/shared-2.html) [Left](artifacts/shared.html)" in note.read_text(encoding="utf-8")
    output = capsys.readouterr().err
    assert "⚠ Artifact exceeds 5 MiB" in output and "⚠ Kept previous archived copy" in output

    third = scratch / "other/shared.html"
    ambiguous = parse_records(_artifact_turn("Other", f"[Other]({third.as_uri()})"))
    assert not collect_artifacts(ambiguous, {}, fallback_dirs=[folder])
    right.unlink()
    oversized = _artifact_tool(path=right, content="x" * (_MAX_ARTIFACT_BYTES + 1))
    inline = parse_records(_artifact_turn("Inline too large", "", oversized))
    assert collect_artifacts(inline, {}, fallback_dirs=[folder])[0].data == b"right"


def test_fallback_requires_a_valid_manifest_and_missing_does_not_reserve_name(tmp_path):
    from s2o.artifacts import manifest_bytes, path_key

    root = tmp_path / ".orca/chat-scratch"
    first, second = root / "first/same.md", root / "second/same.md"
    second.parent.mkdir(parents=True)
    second.write_bytes(b"available")
    prose = f"[Missing]({first.as_uri()}) [Disk]({second.as_uri()})"
    steps = [Step("Compare", asst=[prose])]
    archive = tmp_path / "previous"
    archive.mkdir()
    (archive / "same.md").write_bytes(b"user content")
    assert [(a.saved_name, a.data) for a in collect_artifacts(steps, {}, fallback_dirs=[archive])] == [
        ("same.md", b"available")
    ]
    missing = [Step("Missing", asst=[f"[First]({first.as_uri()})"])]
    assert not collect_artifacts(missing, {}, fallback_dirs=[archive])
    (archive / MANIFEST_NAME).write_text("invalid manifest", encoding="utf-8")
    assert not collect_artifacts(missing, {}, fallback_dirs=[archive])
    (archive / MANIFEST_NAME).write_bytes(manifest_bytes(
        {f"path:{path_key(normalize_path(str(first)))}": "same.md"}
    ))
    assert collect_artifacts(missing, {}, fallback_dirs=[archive])[0].data == b"user content"


def test_agy_visibility_filters_linked_files_and_latest_tool_decision(tmp_path):
    root = tmp_path / ".gemini/antigravity-cli/brain/run"
    root.mkdir(parents=True)
    hidden_tool, hidden_sidecar, visible = (root / name for name in ("tool.md", "sidecar.md", "visible.md"))
    for path in (hidden_tool, hidden_sidecar, visible):
        path.write_bytes(b"disk")
    (root / "sidecar.md.metadata.json").write_text('{"UserFacing": false}', encoding="utf-8")
    (root / "tool.md.metadata.json").write_text('{"UserFacing": true}', encoding="utf-8")
    prose = " ".join(f"[{path.stem}]({path.as_uri()})" for path in (hidden_tool, hidden_sidecar, visible))
    steps = parse_records(_artifact_turn(
        "Visibility", prose,
        _artifact_tool(path=hidden_tool, ArtifactMetadata={"UserFacing": True}),
        _artifact_tool("Edit", hidden_tool, ArtifactMetadata={"UserFacing": False}),
        _artifact_tool(path=hidden_sidecar, ArtifactMetadata={"UserFacing": True}),
        _artifact_tool(path=visible, ArtifactMetadata={"UserFacing": False}),
        _artifact_tool("Edit", visible, ArtifactMetadata={"UserFacing": True}),
    ))
    artifacts = collect_artifacts(steps, {"artifact_dir": str(root)})
    assert [artifact.saved_name for artifact in artifacts] == ["visible.md"]
    render(steps, {"topics": [{"name": "Topic", "steps": [1]}]}, str(tmp_path / "out"),
           "note", "", "", artifacts=artifacts)
    body = (tmp_path / "out/note.md").read_text(encoding="utf-8")
    assert hidden_tool.as_uri() in body and hidden_sidecar.as_uri() in body
    assert "[visible](artifacts/visible.md)" in body


def test_brain_link_checks_its_sidecar_without_a_recorded_artifact_directory(tmp_path):
    hidden = tmp_path / ".gemini/antigravity-cli/brain/run/hidden.md"
    hidden.parent.mkdir(parents=True)
    hidden.write_bytes(b"private")
    hidden.with_name("hidden.md.metadata.json").write_text('{"UserFacing": false}', encoding="utf-8")
    prose = f"[Hidden]({hidden.as_uri()})"
    assert not collect_artifacts(parse_records(_artifact_turn("Copied session", prose)),
                                 {"artifact_dir": ""})
    curated = _artifact_turn("Explicit decision", prose,
                             _artifact_tool("Edit", hidden, ArtifactMetadata={"UserFacing": True}))
    assert collect_artifacts(parse_records(curated), {"artifact_dir": ""})[0].data == b"private"


def test_pathless_plan_approvals_have_distinct_manifest_identities(tmp_path):
    records = _artifact_turn("Approve one", "", _artifact_tool("ExitPlanMode", plan="first"),
                             _artifact_tool("ExitPlanMode", plan="second"))
    records.extend(_artifact_turn("Approve again", "", _artifact_tool("ExitPlanMode", plan="third")))
    steps = parse_records(records)
    artifacts = collect_artifacts(steps, {})
    assert [(a.saved_name, a.data, a.source_key) for a in artifacts] == [
        ("plan.md", b"first", "exit_plan:0:0"),
        ("plan-2.md", b"second", "exit_plan:0:1"),
        ("plan-3.md", b"third", "exit_plan:1:0"),
    ]


def test_index_skips_legacy_archive_but_keeps_ordinary_artifacts_slug(tmp_path):
    from s2o.artifacts import manifest_bytes
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    legacy = _write_session_note(sessions / "Claude/Claude", "originSessionId: artifacts\nsource: claude")
    directory = legacy.parent / "ARTIFACTS"
    directory.mkdir()
    # The reserved name check must also be case-insensitive.
    fake = directory / "plan.md"
    fake.write_text("---\noriginSessionId: artifacts\nsource: claude\n---\n# Fake artifact note", encoding="utf-8")
    ordinary = _write_session_note(sessions / "Other/Claude/artifacts", "originSessionId: other\nsource: claude")
    assert build_index(sessions)["sessions"] == 2
    assert "Fake artifact note" not in (sessions / "INDEX.md").read_text(encoding="utf-8")
    archive = directory.with_name("artifacts")
    temporary = directory.rename(directory.with_name("archive-before-move"))
    temporary.rename(archive)
    (archive / MANIFEST_NAME).write_bytes(manifest_bytes({"exit_plan:0:0": "plan.md"}))
    source = tmp_path / "source.jsonl"
    _write_records(source, _artifact_turn("Export"))
    assert main(_artifact_import_args(tmp_path, source, slug="reimported")) == 0
    assert not archive.exists() and ordinary.exists() and not legacy.exists()
    assert build_index(sessions)["sessions"] == 2


def test_artifact_reads_allow_redirected_ancestors_and_cli_vault_alias(tmp_path):
    from s2o.cli import main

    real = tmp_path / "real"
    path = real / "home/.orca/chat-scratch/run/page.html"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"local")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("filesystem cannot create directory symlinks")
    source_path = alias / path.relative_to(real)
    source = tmp_path / "source.jsonl"
    _write_records(source, _artifact_turn("Export", f"[Page]({source_path.as_uri()})"))
    assert main(_artifact_import_args(alias, source)) == 0
    exported, = (real / "sessions").rglob("page.html")
    assert exported.read_bytes() == b"local"
    path.unlink()
    assert main(_artifact_import_args(alias, source)) == 0
    assert exported.read_bytes() == b"local"


def test_codex_malformed_payload_type_still_loads_session(tmp_path):
    source = tmp_path / "codex.jsonl"
    _write_records(source, [
        {"type": "response_item", "payload": {"type": ["bad"]}},
        {"type": "event_msg", "payload": {"type": {"bad": "value"}}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Still here"}},
    ])
    records, meta = codex.load(source)
    assert parse_records(records)[0].intent == "Still here" and meta["scratch_dirs"] == []


def test_mixed_export_rolls_back_mkdir_that_completed_before_interrupt(tmp_path, monkeypatch):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    args = _artifact_import_args(tmp_path, source)
    _write_records(source, _artifact_turn("Initial"))
    assert main(args) == 0
    note, = (tmp_path / "sessions").rglob("artifact-session.md")
    (note.parent / "personal").write_bytes(b"personal")
    initial = note.read_bytes()
    dest = note.parent / "artifacts"
    page = tmp_path / ".orca/chat-scratch/run/page.html"
    _write_records(source, _artifact_turn("Export", "", _artifact_tool(path=page, content="new")))
    mkdir = Path.mkdir

    def interrupt_after_mkdir(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path == dest:
            raise KeyboardInterrupt

    monkeypatch.setattr(Path, "mkdir", interrupt_after_mkdir)
    with pytest.raises(KeyboardInterrupt):
        main(args)
    assert not dest.exists() and note.read_bytes() == initial


def test_exclusive_export_rolls_back_artifacts_after_attachment_publish_error(tmp_path, monkeypatch):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    args = [*_artifact_import_args(tmp_path, source), "--images"]
    page = tmp_path / ".orca/chat-scratch/run/page.html"
    _write_records(source, _artifact_turn("Before", "", _artifact_tool(path=page, content="before")))
    assert main(args) == 0
    note, = (tmp_path / "sessions").rglob("artifact-session.md")
    attachment_dir, = (tmp_path / "_attachments").rglob("artifact-session")
    image = attachment_dir / "keep.png"
    image.write_bytes(b"image")
    originals = {p: p.read_bytes() for p in note.parent.rglob("*") if p.is_file()}
    _write_records(source, _artifact_turn("After", "", _artifact_tool(path=page, content="after")))
    rename = Path.rename

    def fail_after_attachments(path, target):
        result = rename(path, target)
        if path.name == "new" and target == attachment_dir:
            assert (note.parent / "artifacts/page.html").read_bytes() == b"after"
            raise OSError("failed after attachment publish")
        return result

    monkeypatch.setattr(Path, "rename", fail_after_attachments)
    assert main(args) == 1
    assert all(p.read_bytes() == data for p, data in originals.items())
    assert image.read_bytes() == b"image"


def test_exclusive_export_preserves_user_file_added_before_backup(tmp_path, monkeypatch):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    args = _artifact_import_args(tmp_path, source)
    page = tmp_path / ".orca/chat-scratch/run/page.html"
    _write_records(source, _artifact_turn("Before", "", _artifact_tool(path=page, content="before")))
    assert main(args) == 0
    note, = (tmp_path / "sessions").rglob("artifact-session.md")
    personal = note.parent / "artifacts/personal.md"
    before = note.read_bytes()
    _write_records(source, _artifact_turn("After", "", _artifact_tool(path=page, content="after")))
    rename = Path.rename

    def create_personal_file_during_backup(path, target):
        if path == note.parent and target.name == "previous":
            personal.write_bytes(b"personal")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", create_personal_file_during_backup)
    assert main(args) == 1
    assert personal.read_bytes() == b"personal" and note.read_bytes() == before


@pytest.mark.parametrize("name", ["../escape.html", r"out\evil.html", "sub/file", "foo..md", "nul\0.md", MANIFEST_NAME])
def test_render_rejects_unsafe_artifact_basename(tmp_path, name):
    artifact = Artifact(name, "", "visual", "Example", b"x", [], set())
    with pytest.raises(ValueError):
        render([], {}, tmp_path / "out", "note", "", "", artifacts=[artifact])
    assert not (tmp_path / "out/artifacts").exists()


@pytest.mark.parametrize("redirect_directory", [False, True])
def test_render_rejects_redirected_artifact_boundary(tmp_path, redirect_directory):
    out = tmp_path / "out"
    out.mkdir()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    target = foreign / "page.html"
    target.write_bytes(b"outside")
    directory = out / "artifacts"
    try:
        if redirect_directory:
            directory.symlink_to(foreign, target_is_directory=True)
        else:
            directory.mkdir()
            (directory / target.name).symlink_to(target)
    except OSError:
        pytest.skip("filesystem cannot create symlinks")
    artifact = Artifact("page.html", "", "visual", "Example", b"x", [], set())
    with pytest.raises(ValueError):
        render([], {}, out, "note", "", "", artifacts=[artifact])
    assert target.read_bytes() == b"outside"


def test_artifact_markdown_comments_mixed_containers_titles_and_fragments(tmp_path):
    path = tmp_path / ".orca/chat-scratch/run/page.html"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"page")
    other = path.with_name("hidden.html")
    other.write_bytes(b"hidden")
    fenced = f"- > ~~~\n  > [Mixed]({path.as_uri()})\n  > ~~~\n"
    comment = (f"<!-- [Comment]({path.as_uri()}) [Hidden]({other.as_uri()})\n"
               '::orca-visual{file="hidden.html"}\n~~~\n-->\n')
    prose = (fenced + comment
             + f'[Title]({path.as_uri()} "a lone ) and note (1)")\n'
             + f"[Fragment](<{path.as_uri()}#my section (1)>)\n"
             + r'::orca-visual{file="page.html" title="Use \\ and \"quotes\""}')
    steps = [Step("Example", asst=[prose])]
    artifacts = collect_artifacts(steps, {})
    assert [a.saved_name for a in artifacts] == ["page.html"]
    assert artifacts[0].title == 'Use \\ and "quotes"'
    render(steps, {"topics": [{"name": "Topic", "steps": [1]}]}, tmp_path / "out", "note",
           "", "", artifacts=artifacts, lang="en")
    body = (tmp_path / "out/note.md").read_text(encoding="utf-8")
    assert fenced in body and comment in body
    assert '[Title](artifacts/page.html "a lone ) and note (1)")' in body
    assert "[Fragment](artifacts/page.html#my%20section%20%281%29)" in body
    assert '> 🌐 **Interactive page**: [Use \\\\ and "quotes"](artifacts/page.html)' in body


# ── parse:NOISE 清理 ──
def test_clean_strips_harness_wrappers():
    assert clean("<task-notification>done</task-notification>hi") == "hi"
    assert clean("<local-command-caveat>x</local-command-caveat>真內容") == "真內容"


def test_clean_keeps_real_content():
    # <br> / traceback 等是使用者貼的真內容,不可清
    assert "<br>" in clean("第一行<br>第二行")


def test_parse_records_skips_noise_only_turns():
    recs = [
        {"timestamp": "", "message": {"role": "user", "content": "<task-notification>x</task-notification>"}},
        {"timestamp": "", "message": {"role": "user", "content": "真的提問"}},
        {"timestamp": "", "message": {"role": "assistant", "content": [{"type": "text", "text": "答"}]}},
    ]
    steps = parse_records(recs)
    assert len(steps) == 1
    assert steps[0].intent == "真的提問"
    assert steps[0].prose == "答"


def test_dump_intents_shape():
    s = Step(intent="q", asst=["助手回答的首句。後面更多。"])
    s.files.update(["/a/b/foo.py", "/c/bar.js"])
    d = dump_intents([s])[0]
    assert d["i"] == 1 and d["intent"] == "q"
    assert d["files"] == ["bar.js", "foo.py"]
    assert d["gist"].startswith("助手回答的首句")


# ── render:demote + fence 配對 ──
def test_demote_out_of_fence_heading():
    assert demote_headings("# 標題") == "**標題**"


def test_demote_preserves_in_fence_comment():
    src = "```bash\n# 這是註解\n```"
    assert demote_headings(src) == src


def test_demote_balances_unclosed_fence():
    # copilot 抓的 code block 常缺收尾 ``` → 應補上,且後面的 # 不被當標題誤判
    out = demote_headings("```\ncode\n# x")
    assert out.endswith("```")
    assert out.count("```") == 2


# ── slugs:跨平台 sanitize ──
def test_title_slug_strips_forbidden():
    assert "/" not in title_slug("a/b:c?d")
    assert "#" not in title_slug("a#b")


def test_title_slug_caps_and_no_partial_latin():
    s = title_slug("flow2code 棄案 tool-call benchmark 很長很長很長很長", width=12)
    assert sum(2 if ord(c) > 0x2E80 else 1 for c in s) <= 12


def test_session_slug_format():
    assert session_slug("2026-04-04T01:00:00Z", "copilot", "標題").startswith("2026-04-04-copilot-")
    assert session_slug("2026-06", "session", "x") == "2026-06-session-x"


# ── cluster:覆蓋率正規化 ──
def test_normalize_coverage_dedupe_sort_sanitize():
    steps = [Step(intent=f"q{i}") for i in range(5)]   # 5 步
    clustering = {"title": "T/x#y", "topics": [
        {"name": "b線", "steps": [3, 2]},
        {"name": "a線", "steps": [1, 2]},               # 2 重複 → 只算第一個遇到的
    ]}
    out = normalize(clustering, steps)
    covered = sorted(s for t in out["topics"] for s in t["steps"])
    assert covered == [1, 2, 3, 4, 5]                   # 不重不漏(4,5 進其他)
    assert out["topics"][0]["steps"][0] == 1            # 按最早步號排
    assert "/" not in out["title"] and "#" not in out["title"]


def test_extract_json_strips_fence():
    assert _extract_json('```json\n{"a":1}\n```') == {"a": 1}
    assert _extract_json('胡言 {"a":1} 亂語') == {"a": 1}


def test_claude_subprocess_round_trips_utf8(tmp_path, monkeypatch):
    from s2o import cluster

    run = cluster.subprocess.run
    # Echo the prompt as raw bytes through a real subprocess, independent of the locale.
    child = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    monkeypatch.setattr(cluster.subprocess, "run",
                        lambda args, **kw: run([sys.executable, "-c", child], **kw))
    monkeypatch.setattr(cluster.tempfile, "mkdtemp", lambda **kw: str(tmp_path))
    monkeypatch.setattr(cluster, "_cleanup_cluster_sessions", lambda path: None)

    result = {"title": "话题分组 🧪"}
    assert cluster._run_claude(json.dumps(result, ensure_ascii=False), None, 10) == result


# ── copilot adapter:append-log replay ──
def test_copilot_replay(tmp_path):
    f = tmp_path / "chat.jsonl"
    f.write_text("\n".join([
        json.dumps({"kind": 0, "v": {"requests": [], "customTitle": "標題T", "creationDate": 1700000000000}}),
        json.dumps({"kind": 2, "k": ["requests"], "v": [
            {"message": {"text": "你好"}, "timestamp": 1700000000000,
             "response": [{"value": "哈囉"}, {"kind": "toolInvocationSerialized",
                          "pastTenseMessage": {"value": "Read foo.py"}}]}
        ]},
    )]), encoding="utf-8")
    records, meta = copilot.load(str(f))
    assert meta["title"] == "標題T"
    assert detect(str(f)) == "copilot"
    steps = parse_records(records)
    assert len(steps) == 1
    assert steps[0].intent == "你好" and steps[0].prose == "哈囉"
    assert "Read" in steps[0].tools


# ── codex adapter:rollout jsonl ──
def test_codex_adapter_filters_injected_and_maps_tools(tmp_path):
    f = tmp_path / "rollout-2026-12-04.jsonl"
    img = base64.b64encode(b"codex-img").decode()
    records_in = [
        {"timestamp": "2026-12-04T00:00:00Z", "type": "session_meta",
         "payload": {"id": "codex-sid", "timestamp": "2026-12-04T00:00:00Z"}},
        {"timestamp": "2026-12-04T00:00:01Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text": "<environment_context>x</environment_context>"}]}},
        {"timestamp": "2026-12-04T00:00:02Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text": "# AGENTS.md\n規則"}]}},
        {"timestamp": "2026-12-04T00:00:03Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text": "第一個問題"}]}},
        {"timestamp": "2026-12-04T00:00:04Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": "回答。"}]}},
        {"timestamp": "2026-12-04T00:00:05Z", "type": "response_item",
         "payload": {"type": "function_call", "name": "read_file", "call_id": "c1",
                     "arguments": json.dumps({"path": "/x/a.py"})}},
        {"timestamp": "2026-12-04T00:00:06Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text": "第二個問題"},
             {"type": "input_image", "image_url": f"data:image/png;base64,{img}"}]}},
    ]
    f.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records_in), encoding="utf-8")

    assert detect(str(f)) == "codex"
    records, meta = codex.load(str(f))
    assert meta["session_id"] == "codex-sid"
    assert meta["date"].startswith("2026-12-04")
    steps = parse_records(records, with_images=True)
    assert len(steps) == 2
    assert steps[0].intent == "第一個問題" and steps[0].prose == "回答。"
    assert "Read" in steps[0].tools and "/x/a.py" in steps[0].files
    assert steps[1].intent == "第二個問題"
    assert len(steps[1].imgs) == 1 and steps[1].imgs[0]["data"] == b"codex-img"


def test_codex_events_restore_visible_turns_without_duplicate_messages(tmp_path):
    def event(kind, **payload):
        return {"type": "event_msg", "payload": {"type": kind, **payload}}

    def message(role, text):
        block_type = "input_text" if role == "user" else "output_text"
        return {"type": "response_item", "payload": {
            "type": "message", "role": role, "content": [{"type": block_type, "text": text}]}}

    prompt = "# AGENTS.md\n请总结这个文件"
    user_item = event("item_completed", item={"type": "UserMessage", "content": [
        {"type": "text", "text": prompt}, {"type": "local_image", "path": "screenshot.png"}]})
    user_copy = message("user", prompt)
    user_copy["payload"]["content"].extend([
        {"type": "input_text", "text": "<image name=example>"},
        {"type": "input_image", "image_url": "data:image/png;base64,aW1hZ2U="},
        {"type": "input_text", "text": "</image>"},
    ])
    logs = [
        {"type": "session_meta", "payload": {"id": "codex-session"}},
        user_copy, user_item,
        message("user", "<skill>\nInjected skill instructions\n</skill>"),
        event("item_completed", item={"type": "AgentMessage", "content": [
            {"type": "Text", "text": "第一条回答"}]}),
        message("assistant", "第一条回答"),
        event("task_complete"),
        event("task_started"),
        event("user_message", message="好"), event("agent_message", message="第二条回答"),
        event("task_complete"),
        event("task_started"),
        event("user_message", message="好"), message("user", "好"),
        message("assistant", "第三条回答"), event("agent_message", message="第三条回答"),
    ]
    path = tmp_path / "rollout.jsonl"
    path.write_text("\n".join(map(json.dumps, logs)) + '\n{"type":', encoding="utf-8")

    records, _ = codex.load(path)
    steps = parse_records(records, with_images=True)
    assert [(step.intent, step.prose) for step in steps] == [
        (prompt, "第一条回答"), ("好", "第二条回答"), ("好", "第三条回答")]
    assert [img["data"] for img in steps[0].imgs] == [b"image"]


# ── agy adapter:SQLite + protobuf ──
def _pb_varint(n):
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _pb(*pairs):
    """極簡 protobuf 編碼:int→varint,str/bytes→length-delimited。"""
    out = b""
    for field, val in pairs:
        if isinstance(val, str):
            val = val.encode()
        if isinstance(val, int):
            out += _pb_varint(field << 3) + _pb_varint(val)
        else:
            out += _pb_varint((field << 3) | 2) + _pb_varint(len(val)) + val
    return out


def _agy_db(path):
    db = sqlite3.connect(str(path))
    db.execute("CREATE TABLE trajectory_meta (trajectory_id text, cascade_id text, "
               "trajectory_type integer, source integer, PRIMARY KEY (trajectory_id))")
    db.execute("CREATE TABLE steps (idx integer, step_type integer NOT NULL DEFAULT 0, "
               "status integer NOT NULL DEFAULT 0, has_subtrajectory numeric NOT NULL DEFAULT false, "
               "metadata blob, error_details blob, permissions blob, task_details blob, "
               "render_info blob, step_payload blob, step_format integer NOT NULL DEFAULT 0, "
               "PRIMARY KEY (idx))")
    db.execute("INSERT INTO trajectory_meta VALUES ('traj-1','conv-1',4,17)")
    return db


def test_agy_adapter_reads_steps_and_detects_sqlite(tmp_path):
    f = tmp_path / "conv-1.db"
    db = _agy_db(f)
    stamp = _pb((1, 1767225600), (2, 0))          # 2026-01-01T00:00:00Z
    meta = _pb((1, stamp))
    img = base64.b64encode(b"agy-img").decode()
    user = _pb((1, 14), (4, 3), (5, meta), (19, _pb(
        (2, "Antigravity 問題"), (5, _pb((1, img), (2, "image/png"))))))
    call = _pb((1, "c1"), (2, "read_file"), (3, json.dumps({"Path": "/y/b.py"})))
    planner = _pb((1, 15), (4, 3), (5, meta), (20, _pb(
        (1, "Antigravity 回答。"), (7, call))))
    other = _pb((1, 132), (4, 3), (5, meta), (140, _pb((1, "tool output"))))
    for idx, (step_type, payload) in enumerate([(14, user), (15, planner), (132, other)]):
        db.execute("INSERT INTO steps (idx, step_type, status, step_payload) VALUES (?,?,?,?)",
                   (idx, step_type, 3, payload))
    db.commit()
    db.close()

    assert detect(str(f)) == "agy"
    records, meta_out = agy.load(str(f))
    assert meta_out["session_id"] == "conv-1"
    assert meta_out["date"].startswith("2026-01-01")
    steps = parse_records(records, with_images=True)
    assert len(steps) == 1
    assert steps[0].intent == "Antigravity 問題"
    assert steps[0].prose == "Antigravity 回答。"
    assert "Read" in steps[0].tools and "/y/b.py" in steps[0].files
    assert len(steps[0].imgs) == 1 and steps[0].imgs[0]["data"] == b"agy-img"


@pytest.mark.parametrize(("step_format", "error"), [
    (99, "步骤 1.*step_format=99"),
    (0, "步骤 1.*truncated protobuf field"),
])
def test_agy_rejects_unsupported_or_truncated_message(tmp_path, step_format, error):
    path = tmp_path / "session.db"
    db = _agy_db(path)
    db.executemany("INSERT INTO steps (idx, step_type, step_format, step_payload) VALUES (?,?,?,?)", [
        (0, 14, 0, _pb((19, _pb((2, "好"))))),
        (1, 15, step_format, b"\xa2\x01\x0a"),
    ])
    db.commit()
    db.close()

    with pytest.raises(ValueError, match=error):
        agy.load(path)


def test_import_scopes_new_ids_and_reuses_legacy_note(tmp_path):
    from s2o.cli import main

    vault = tmp_path / "vault"
    vault.mkdir()
    claude_file = tmp_path / "claude.jsonl"
    claude_file.write_text(json.dumps({
        "sessionId": "conv-1", "message": {"role": "user", "content": "Claude question"}
    }), encoding="utf-8")
    codex_file = tmp_path / "rollout.jsonl"
    codex_file.write_text("\n".join(map(json.dumps, [
        {"type": "session_meta", "payload": {"id": "conv-1"}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Codex question"}},
    ])), encoding="utf-8")
    agy_file = tmp_path / "session.db"
    db = _agy_db(agy_file)
    db.execute("INSERT INTO steps (idx, step_type, step_payload) VALUES (0,14,?)",
               (_pb((19, _pb((2, "AGY question")))),))
    db.commit()
    db.close()
    args = ["--vault", str(vault), "--cluster", "time"]
    for session in (claude_file, codex_file, agy_file):
        assert main(["import", str(session), *args]) == 0

    notes = {_read_origin(note): note for note in vault.glob("90-Meta/sessions/*/*/*/*.md")}
    assert set(notes) == {"conv-1", "codex:conv-1", "agy:conv-1"}
    assert {key: path.parent.parent.name for key, path in notes.items()} == {
        "conv-1": "Claude", "codex:conv-1": "Codex", "agy:conv-1": "Agy",
    }
    old_codex = notes["codex:conv-1"]
    old_codex.write_text(old_codex.read_text(encoding="utf-8").replace(
        'originSessionId: "codex:conv-1"', 'originSessionId: "conv-1"'), encoding="utf-8")
    assert main(["import", str(codex_file), *args, "--source", "codex"]) == 0
    assert {_read_origin(note): note for note in vault.glob("90-Meta/sessions/*/*/*/*.md")} == notes


def test_source_dir_and_infer_source():
    from s2o.adapters import infer_source, source_dir

    for source, folder in (("claude", "Claude"), ("copilot", "Copilot"),
                           ("codex", "Codex"), ("agy", "Agy")):
        assert source_dir(f" {source.upper()} ") == folder
        assert infer_source(source=source.upper(), origin_id="other:x") == source
        assert infer_source(source="../Claude", origin_id=f"{source.upper()}:x") == source
        for prefix in ("", "2026-06-", "2026-12-04-"):
            assert infer_source(slug=f"{prefix}{source.upper()}-title") == source
    for invalid in (None, "unknown", "../codex", "claude/copilot", "codexish"):
        assert source_dir(invalid) == "Other"
        assert infer_source(source=invalid, slug=invalid) is None
    assert infer_source("agy", "codex:x", "claude-demo") == "agy"
    assert infer_source("other", "codex:x", "claude-demo") == "codex"


def test_import_categorizes_agent_and_attachments(tmp_path, monkeypatch):
    from s2o import adapters
    from s2o.cli import main

    src = tmp_path / "session.jsonl"
    src.touch()
    records = [{"type": "user", "message": {"role": "user",
                "content": [{"type": "text", "text": "A question"}, _img_block(b"image")]}}]
    sessions = tmp_path / "90-Meta" / "sessions"
    agents = [("claude", "Claude", "Demo"), ("copilot", "Copilot", "demo"),
              ("codex", "Codex", "demo"), ("agy", "Agy", "Demo")]
    for source, agent, slug in agents:
        monkeypatch.setattr(getattr(adapters, source), "load",
                            lambda path: (records, {"date": "2026-12-04", "session_id": "test"}))
        assert main(["import", str(src), "--vault", str(tmp_path), "--source", source,
                     "--cluster", "time", "--images", "--slug", slug, "--lang", "en"]) == 0
        folder = sessions / "Other" / agent / slug
        link = f"_attachments/sessions/Other/{agent}/{slug}/shot_000.png"
        assert (tmp_path / link).read_bytes() == b"image"
        assert f"![[{link}]]" in (folder / f"{slug}.md").read_text(encoding="utf-8")
        canvas = json.loads((folder / f"{slug}.canvas").read_text(encoding="utf-8"))
        assert [node["file"] for node in canvas["nodes"] if node["type"] == "file"] == [link]
    index = (sessions / "INDEX.md").read_text(encoding="utf-8")
    for _, agent, slug in agents:
        assert "## Other" in index
        assert f"### {agent}" in index
        assert f"[[Other/{agent}/{slug}/{slug}|" in index


def _write_session_note(folder, metadata, body=""):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{folder.name}.md"
    path.write_text(f"---\n{metadata}\n---\n# {folder.name}\n{body}", encoding="utf-8")
    return path


@pytest.mark.parametrize(("name", "expected"), [
    (" . Demo  项目 . ", "Demo 项目"),
    ('a\\b/c:d*e?f"g<h>i|j\nk\rl\tm#n[o]', "abcdefghijklmno"),
    ("..", ""), ("con.txt", ""), ("COM9", ""), ("lPt1.foo", ""), ("NUL", ""),
    ("LPT².txt", ""), ("cOm³", ""), ("COM0", ""), ("lpt0.txt", ""),
    ("a\x00b\x1fc\x7f", "abc"),
])
def test_project_slug(name, expected):
    from s2o.slugs import project_slug

    assert project_slug(name) == expected
    assert project_slug("中文ABC", width=5) == "中文A"
    assert project_slug("CONSOLE", width=3) == ""


def test_resolve_project_from_git_and_workspace_paths(tmp_path):
    from s2o.adapters import resolve_project, repo_name_from_url, uri_to_path

    for url in ("git@host:org/repo.git", "https://host/org/repo.git/",
                "ssh://host:2222/org/nested/repo.git", "org/repo"):
        assert repo_name_from_url(url) == "repo"
    assert uri_to_path("file:///d%3A/my%20work/Main.code-workspace") == "d:/my work/Main"
    assert uri_to_path("file:///home/me/demo") == "/home/me/demo"
    assert resolve_project(cwd="vscode-remote://ssh-remote+server/home/me/orca/workspaces/Main/branch/sub") == "Main"
    assert resolve_project(cwd=r"D:\ORCA\ACP-TEMP\abcd\cwd", candidates=["/home/me/Backup"]) == "Backup"
    assert resolve_project(cwd="D:/", candidates=["/"]) == ""

    common = tmp_path / "Main" / ".git"
    worktree_meta = common / "worktrees" / "feature"
    worktree_meta.mkdir(parents=True)
    (worktree_meta / "commondir").write_text("../..\n", encoding="utf-8")
    worktree = tmp_path / "feature"
    child = worktree / "nested"
    child.mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: ../Main/.git/worktrees/feature\n", encoding="utf-8")
    assert resolve_project(cwd=str(common.parent)) == "Main"
    assert resolve_project(cwd=str(child)) == "Main"
    assert resolve_project(git_repo="org/Explicit.git", cwd=str(child)) == "Explicit"
    common.rename(tmp_path / "Bare.git")
    (worktree / ".git").write_text("gitdir: ../Bare.git/worktrees/feature\n", encoding="utf-8")
    assert resolve_project(cwd=str(child)) == "Bare"


def test_project_lookup_prefers_local_git_and_never_probes_remote_or_relative_paths(tmp_path, monkeypatch):
    from s2o.adapters import repo_name_from_url, resolve_project
    from s2o.slugs import title_slug

    checkout = tmp_path / "orca" / "workspaces" / "Heuristic" / "Local"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.chdir(checkout)
    assert resolve_project(cwd=str(checkout)) == "Local"
    assert resolve_project(cwd=checkout.as_uri()) == "Local"
    assert resolve_project(cwd=".") == ""
    assert repo_name_from_url("git@host:org/my%20repo.git") == "my repo"
    assert title_slug("a\x00b\x1fc\x7f") == "abc"

    def forbidden_resolve(*args, **kwargs):
        pytest.fail("remote path was resolved on the local filesystem")

    remote = checkout.as_uri().replace("file://", "vscode-remote://ssh-remote+host")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", forbidden_resolve)
        assert resolve_project(cwd=remote) == "Heuristic"
        assert resolve_project(cwd="vscode-remote://ssh-remote+host/home/Remote") == "Remote"


def test_adapters_extract_and_lookup_project_metadata(tmp_path, monkeypatch):
    from s2o import adapters

    def inaccessible_home():
        pytest.fail("injected lookup consulted Path.home()")

    monkeypatch.setattr(Path, "home", inaccessible_home)
    rollout = tmp_path / "rollout-one.jsonl"
    meta = {"id": "codex-one", "cwd": "/orca/acp-temp/a/cwd",
            "runtime_workspace_roots": ["/some/Backup"], "git": {"repository_url": "org/Main"}}
    rollout.write_text(json.dumps({"type": "session_meta", "payload": meta}) + "\n", encoding="utf-8")
    _, result = adapters.codex.load(rollout)
    assert (result["cwd"], result["project"]) == (meta["cwd"], "Main")
    assert adapters.lookup_projects("codex", [tmp_path]) == dict.fromkeys(
        ("codex-one", "codex:codex-one", "rollout-one"), "Main")
    meta.pop("git")
    rollout.write_text(json.dumps({"type": "session_meta", "payload": meta}), encoding="utf-8")
    assert adapters.codex.load(rollout)[1]["project"] == "Backup"

    source = tmp_path / "projects" / "Encoded" / "session.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text('{"sessionId": "claude-one"}\n', encoding="utf-8")
    assert adapters.claude.load(source)[1]["project"] == "Encoded"
    with source.open("a", encoding="utf-8") as stream:
        stream.write('{"cwd": "/virtual/Real"}\n')
    assert adapters.claude.load(source)[1]["project"] == "Real"
    assert adapters.lookup_projects("claude", [tmp_path / "projects"]) == {
        "claude-one": "Real", "session": "Real",
    }

    path = tmp_path / "conversation.db"
    db = _agy_db(path)
    metadata = _pb(
        (1, _pb((1, "file:///orca/acp-temp/f/cwd"), (3, _pb((1, "ignored"))))),
        (1, _pb((1, "file:///home/me/no-git"))),
        (1, _pb((1, "file:///home/me/worktree"), (2, "file:///home/me/git-root"),
                (3, _pb((2, "ssh://host/org/AgyRepo.git"))))),
        (7, "file:///home/me/Fallback"),
    )
    db.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
    db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (metadata,))
    db.commit()
    assert adapters.agy.load(path)[1]["project"] == "AgyRepo"
    db.execute("DROP TABLE steps")
    db.commit()
    db.close()
    assert adapters.lookup_projects("agy", tmp_path) == dict.fromkeys(
        ("conv-1", "agy:conv-1", "traj-1", "agy:traj-1", "conversation", "agy:conversation"), "AgyRepo")

    storage = tmp_path / "workspaceStorage"
    chat = storage / "hash" / "chatSessions" / "chat.jsonl"
    chat.parent.mkdir(parents=True)
    workspace = chat.parent.parent / "workspace.json"
    state = {"sessionId": "copilot-one", "sessionResource": "resource", "creationDate": 42, "requests": []}
    chat.write_text(json.dumps({"kind": 0, "v": state}) + "\n", encoding="utf-8")
    assert adapters.copilot.load(chat)[1]["project"] == ""
    workspace.write_text('{"folder": "file:///d%3A/Dev/Desktop"}', encoding="utf-8")
    assert adapters.copilot.load(chat)[1]["project"] == "Desktop"
    workspace.write_text('{"workspace": "vscode-remote://ssh-remote+host/home/Remote.code-workspace"}',
                         encoding="utf-8")
    (chat.parent / "pretty.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    assert adapters.copilot.load(chat)[1]["project"] == "Remote"
    assert adapters.lookup_projects("copilot", [storage]) == dict.fromkeys(
        ("copilot-one", "resource", "42", "copilot-42", "chat", "pretty"), "Remote")


def test_codex_lookup_skips_redirects_unreadable_dirs_and_late_headers(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from s2o import adapters

    home = tmp_path / "custom-codex"
    monkeypatch.setenv("CODEX_HOME", str(home))

    def write(path, sid, project, lead=""):
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"type": "session_meta", "payload": {"id": sid, "cwd": f"/virtual/{project}"}}
        path.write_text(lead + json.dumps(record), encoding="utf-8")

    sessions = home / "sessions"
    archive = home / "archived_sessions"
    write(sessions / "rollout-one.jsonl", "ambiguous", "First")
    write(archive / "rollout-two.jsonl", "ambiguous", "Second")
    write(archive / "rollout-three.jsonl", "ambiguous", "First")
    write(archive / "rollout-archived.jsonl", "archived", "Archive", "\n" * 49)
    write(sessions / "rollout-too-late.jsonl", "late", "Hidden", "\n" * 50)
    write(sessions / "unreadable" / "rollout-unreadable.jsonl", "unreadable", "Hidden")
    write(sessions / "redirected" / "rollout-redirected.jsonl", "redirected", "Hidden")
    write(sessions / "rollout-not-readable.jsonl", "denied-file", "Hidden")
    lstat, iterdir, open_path = Path.lstat, Path.iterdir, Path.open

    def marked(path, *args, **kwargs):
        info = lstat(path, *args, **kwargs)
        if path.name == "redirected":
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
        return info

    def entries(path):
        if path.name == "unreadable":
            raise PermissionError(path)
        if path.name == "redirected":
            pytest.fail("walk followed a reparse point")
        return iterdir(path)

    def read(path, *args, **kwargs):
        if path.name == "rollout-not-readable.jsonl":
            raise PermissionError(path)
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(adapters, "_REPARSE_POINT", 0x400)
    monkeypatch.setattr(Path, "lstat", marked)
    monkeypatch.setattr(Path, "iterdir", entries)
    monkeypatch.setattr(Path, "open", read)
    found = adapters.lookup_projects("codex")
    assert found == {"rollout-one": "First", "rollout-two": "Second", "rollout-three": "First",
                     "archived": "Archive", "codex:archived": "Archive", "rollout-archived": "Archive"}


def test_lookup_ignores_symlinked_source_file_or_directory(tmp_path):
    from s2o.adapters import lookup_projects

    outside = tmp_path / "outside"
    outside.mkdir()
    source = outside / "rollout-outside.jsonl"
    source.write_text('{"type":"session_meta","payload":{"id":"outside","cwd":"/some/project"}}', encoding="utf-8")
    roots = tmp_path / "sessions"
    roots.mkdir()
    file_link = roots / "rollout-link.jsonl"
    dir_link = roots / "linked"
    try:
        file_link.symlink_to(source)
        dir_link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create symlinks")
    assert lookup_projects("codex", [roots, file_link, dir_link / source.name]) == {}


def test_other_adapters_drop_ambiguous_ids_and_copilot_bounds_json_reads(tmp_path):
    from s2o import adapters

    for project in ("First", "Second"):
        claude = tmp_path / "projects" / project / f"{project}.jsonl"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps({"sessionId": "shared", "cwd": f"/virtual/{project}"}),
                          encoding="utf-8")
        agy = tmp_path / f"{project}.db"
        db = _agy_db(agy)
        db.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
        db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)",
                   (_pb((7, f"file:///virtual/{project}")),))
        db.commit()
        db.close()
        chat = tmp_path / "storage" / project / "chatSessions"
        chat.mkdir(parents=True)
        (chat.parent / "workspace.json").write_text(json.dumps({"folder": f"file:///virtual/{project}"}),
                                                     encoding="utf-8")
        (chat / f"{project}.json").write_text('{"sessionId":"shared","creationDate":123}', encoding="utf-8")
    (chat / "huge.json").write_bytes(b'{\n  "sessionId": "huge",\n  "payload": "' + b"x" * (2 * 1024 * 1024) + b'"\n}')
    (chat / "broken.json").write_text("{ malformed json", encoding="utf-8")
    (chat / "array.json").write_text("[]", encoding="utf-8")
    (chat / "large-append.jsonl").write_bytes(
        b'{"kind":0,"v":{"sessionId":"append"}}\n' + b"x" * (2 * 1024 * 1024))

    assert adapters.lookup_projects("claude", tmp_path / "projects") == {"First": "First", "Second": "Second"}
    assert adapters.lookup_projects("agy", tmp_path) == {
        "First": "First", "agy:First": "First", "Second": "Second", "agy:Second": "Second",
    }
    assert adapters.lookup_projects("copilot", tmp_path / "storage") == {
        "First": "First", "Second": "Second", "append": "Second", "large-append": "Second",
    }


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_reimport_reclassifies_project_and_removes_old_attachments(tmp_path, depth):
    from s2o.cli import main
    from s2o.index import read_frontmatter

    source = tmp_path / "source.jsonl"
    _tiny_session(source, "same")
    sessions, assets = tmp_path / "sessions", tmp_path / "assets"
    parts = ("Old", "Claude", "original")[-depth:]
    old = _write_session_note(sessions.joinpath(*parts), "originSessionId: same\nsource: claude")
    image = assets.joinpath(*parts, "old.png")
    image.parent.mkdir(parents=True)
    image.write_bytes(b"old")
    args = ["import", str(source), "--vault", str(tmp_path), "--subdir", "sessions",
            "--attachments", "assets", "--cluster", "time", "--project"]
    for invalid in ("", "..", "a/b", "a\\b", "CON.txt", "LPT².txt", "COM³", "COM0", "\x7f"):
        assert main([*args, invalid]) == 1
        assert old.exists() and image.exists()
    assert main([*args, " New 项目 "]) == 0
    exported = sessions / "New 项目" / "Claude" / "original" / "original.md"
    assert read_frontmatter(exported)["project"] == "New 项目"
    assert not (sessions / parts[0]).exists()
    assert not (assets / parts[0]).exists()
    assert not (assets / "New 项目").exists()


def test_migrate_uses_injected_source_lookup_and_backfills_atomically(tmp_path, monkeypatch):
    from s2o import adapters, index
    from s2o.cli import main

    source_dir = tmp_path / "sources"
    source_dir.mkdir()
    source = source_dir / "rollout-demo.jsonl"
    source.write_text(json.dumps({"type": "session_meta", "payload": {
        "id": "demo", "cwd": "/virtual/FromLookup",
    }}), encoding="utf-8")
    lookup = adapters.lookup_projects
    calls = []

    def lookup_sources(name):
        calls.append(name)
        return lookup(name, search_roots=[source_dir])

    monkeypatch.setattr(adapters, "lookup_projects", lookup_sources)
    sessions = tmp_path / "sessions"
    old_link = "assets/Codex/example/a.png"
    note = _write_session_note(sessions / "Codex" / "example", "originSessionId: CODEX:demo",
                               f"![[{old_link}]]")
    canvas = note.with_suffix(".canvas")
    canvas.write_text(json.dumps({"nodes": [{"type": "file", "file": old_link.replace("/", "\\")}]}),
                      encoding="utf-8")
    image = tmp_path / old_link
    image.parent.mkdir(parents=True)
    image.write_bytes(b"png")
    explicit = _write_session_note(sessions / "codex-explicit",
                                   'originSessionId: codex:demo\nproject: "FromNote"')
    unknown = _write_session_note(sessions / "codex-unknown", "originSessionId: codex:unmatched")
    originals = {path: path.read_bytes() for path in (note, canvas, image, explicit, unknown)}
    args = ["migrate", "--vault", str(tmp_path), "--subdir", "sessions", "--attachments", "assets",
            "--skip-unknown-project"]
    assert main([*args, "--no-lookup", "--dry-run"]) == 0
    assert calls == []
    replace = index.replace_file

    def interrupt_after_backfill(path, data):
        replace(path, data)
        if b'project: "FromLookup"' in data:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(index, "replace_file", interrupt_after_backfill)
        with pytest.raises(KeyboardInterrupt):
            main(args)
    assert all(path.read_bytes() == original for path, original in originals.items())
    assert not (sessions / "FromLookup").exists()
    assert main(args) == 0
    assert calls == ["codex", "codex"]
    new = sessions / "FromLookup" / "Codex" / "example" / note.name
    link = "assets/FromLookup/Codex/example/a.png"
    assert index.read_frontmatter(new)["project"] == "FromLookup"
    assert f"![[{link}]]" in new.read_text(encoding="utf-8")
    assert json.loads(new.with_suffix(".canvas").read_bytes())["nodes"][0]["file"] == link
    assert (tmp_path / link).read_bytes() == b"png"
    assert not note.parent.parent.exists() and not image.parent.parent.exists()
    assert (sessions / "FromNote" / "Codex" / explicit.parent.name / explicit.name).is_file()
    assert unknown.read_bytes() == originals[unknown]
    assert main([arg for arg in args if arg != "--skip-unknown-project"] + ["--no-lookup"]) == 0
    assert index.read_frontmatter(sessions / "Other" / "Codex" / unknown.parent.name / unknown.name) == {
        "originSessionId": "codex:unmatched",
    }


def test_reimport_preserves_mixed_directory_in_place_and_after_reclassification(tmp_path, monkeypatch):
    from s2o import index
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    _tiny_session(source, "owned")
    args = ["import", str(source), "--vault", str(tmp_path), "--subdir", "sessions",
            "--attachments", "assets", "--cluster", "time", "--slug", "original"]
    assert main([*args, "--project", "Current"]) == 0
    folder = tmp_path / "sessions" / "Current" / "Claude" / "original"
    note = folder / "original.md"
    canvas = note.with_suffix(".canvas")
    note.write_bytes(note.read_bytes() + b"\nPrevious contents")
    canvas.write_bytes(canvas.read_bytes() + b"\n")
    original = note.read_bytes()
    prior_canvas = canvas.read_bytes()
    other = folder / "unrelated.md"
    other.write_bytes(b'---\noriginSessionId: "different"\n---\n# Other')
    extra = folder / "personal.txt"
    extra.write_bytes(b"user data")
    nested = folder / "nested"
    nested.mkdir()
    attachment = tmp_path / "assets" / "Current" / "Claude" / "original" / "user.png"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"user image")

    replace = index.replace_file

    def interrupt_after_canvas(path, data):
        replace(path, data)
        if path == canvas and data != prior_canvas:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(index, "replace_file", interrupt_after_canvas)
        with pytest.raises(KeyboardInterrupt):
            main([*args, "--project", "Current"])
    assert note.read_bytes() == original and canvas.read_bytes() == prior_canvas
    assert main([*args, "--project", "Current"]) == 0
    assert b"Previous contents" not in note.read_bytes()
    assert main([*args, "--project", "New"]) == 0
    assert not note.exists() and not canvas.exists()
    assert other.read_bytes().endswith(b"# Other")
    assert extra.read_bytes() == b"user data" and nested.is_dir()
    assert attachment.read_bytes() == b"user image"


def test_migrate_detects_mixed_ids_and_batch_conflicts_in_both_modes(tmp_path, capsys):
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    flat = _write_session_note(sessions / "plain", "originSessionId: flat\nsource: claude")
    old_agent = _write_session_note(sessions / "Claude" / "plain", "originSessionId: old\nsource: claude")
    mixed = _write_session_note(sessions / "mixed", "originSessionId: first\nsource: claude")
    second = mixed.with_name("second.md")
    second.write_text("---\noriginSessionId: second\nsource: claude\n---\n# Other", encoding="utf-8")
    args = ["migrate", "--no-lookup", "--vault", str(tmp_path), "--subdir", "sessions"]
    assert main([*args, "--dry-run"]) == 0
    preview = capsys.readouterr()
    assert "预计移动 1 场 · 跳过 2 场 · 冲突 2 场" in preview.out
    assert "mixed：目录路径冲突" in preview.err and "plain：目标已存在" in preview.err
    assert all(path.exists() for path in (flat, old_agent, mixed, second))
    assert main(args) == 0
    applied = capsys.readouterr()
    assert "已移动 1 场 · 跳过 2 场 · 冲突 2 场" in applied.out
    assert "mixed：目录路径冲突" in applied.err and "plain：目标已存在" in applied.err
    assert all(path.exists() for path in (flat, mixed, second))
    assert not old_agent.exists()


@pytest.mark.parametrize(("source", "project"), [("copilot", "Project"), ("claude", "Different")])
def test_migrate_rejects_same_id_with_different_source_or_project(tmp_path, capsys, source, project):
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    first = _write_session_note(sessions / "mixed",
                                'originSessionId: shared\nsource: claude\nproject: "Project"')
    second = first.with_name("second.md")
    second.write_text(f'---\noriginSessionId: shared\nsource: {source}\nproject: "{project}"\n---\n',
                      encoding="utf-8")
    before = {path: path.read_bytes() for path in (first, second)}
    assert main(["migrate", "--no-lookup", "--vault", str(tmp_path), "--subdir", "sessions"]) == 0
    assert "mixed：目录路径冲突" in capsys.readouterr().err
    assert all(path.read_bytes() == original for path, original in before.items())
    assert not (sessions / "Project").exists()


@pytest.mark.parametrize("slug", ["other", "another"])
def test_migrate_preview_validates_paths_after_planned_sources_are_vacated(tmp_path, capsys, slug):
    from s2o.cli import main

    sessions, assets = tmp_path / "sessions", tmp_path / "assets"
    first = _write_session_note(sessions / "P", "originSessionId: first\nsource: claude\nproject: Q")
    has_image = slug == "another"
    second = _write_session_note(sessions / slug, "originSessionId: second\nsource: claude\nproject: P",
                                 f"![[assets/{slug}/shot.png]]" if has_image else "")
    (first.parent / "Claude").write_bytes(b"user file")
    (assets / "P").mkdir(parents=True)
    (assets / "P" / "Claude").write_bytes(b"old attachment")
    if has_image:
        (assets / slug).mkdir()
        (assets / slug / "shot.png").write_bytes(b"png")
    args = ["migrate", "--no-lookup", "--vault", str(tmp_path), "--subdir", "sessions", "--attachments", "assets"]
    assert main([*args, "--dry-run"]) == 0
    preview = capsys.readouterr()
    assert "预计移动 2 场 · 跳过 0 场 · 冲突 0 场" in preview.out
    assert preview.err == "" and first.exists() and second.exists()
    assert main(args) == 0
    applied = capsys.readouterr()
    assert "已移动 2 场 · 跳过 0 场 · 冲突 0 场" in applied.out
    assert applied.err == ""
    assert (sessions / "Q" / "Claude" / "P" / "Claude").read_bytes() == b"user file"
    assert (assets / "Q" / "Claude" / "P" / "Claude").read_bytes() == b"old attachment"
    dest = sessions / "P" / "Claude" / slug / second.name
    assert dest.is_file()
    if has_image:
        assert f"![[assets/P/Claude/{slug}/shot.png]]" in dest.read_text(encoding="utf-8")


@pytest.mark.parametrize("boundary", ["after-target-mkdir", "after-entry-rename",
                                     "after-source-rmdir", "after-attachment-move"])
def test_migrate_rolls_back_from_disk_state_after_completed_operation(tmp_path, monkeypatch, boundary):
    from s2o import cli

    sessions, assets = tmp_path / "sessions", tmp_path / "assets"
    note = _write_session_note(sessions / "claude-test", "originSessionId: original", "![[assets/claude-test/a.png]]")
    note.with_suffix(".canvas").write_bytes(b'{"nodes":[]}')
    image = assets / note.parent.name / "a.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"png")

    def snapshot():
        return {path.relative_to(tmp_path): path.read_bytes() if path.is_file() else None
                for path in tmp_path.rglob("*")}

    before = snapshot()
    mkdir, rename, rmdir, move = Path.mkdir, Path.rename, Path.rmdir, cli._move_directory
    destination = sessions / "Other" / "Claude" / note.parent.name

    def mkdir_then_interrupt(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path == destination:
            raise KeyboardInterrupt

    def rename_then_interrupt(path, target):
        result = rename(path, target)
        if path == note:
            raise KeyboardInterrupt
        return result

    def rmdir_then_interrupt(path):
        rmdir(path)
        if path == note.parent:
            raise KeyboardInterrupt

    def move_then_interrupt(src, dst):
        move(src, dst)
        if src == image.parent:
            raise KeyboardInterrupt

    args = ["migrate", "--no-lookup", "--vault", str(tmp_path), "--subdir", "sessions", "--attachments", "assets"]
    with monkeypatch.context() as patch:
        if boundary == "after-target-mkdir":
            patch.setattr(Path, "mkdir", mkdir_then_interrupt)
        elif boundary == "after-entry-rename":
            patch.setattr(Path, "rename", rename_then_interrupt)
        elif boundary == "after-source-rmdir":
            patch.setattr(Path, "rmdir", rmdir_then_interrupt)
        else:
            patch.setattr(cli, "_move_directory", move_then_interrupt)
        with pytest.raises(KeyboardInterrupt):
            cli.main(args)
    assert snapshot() == before
    assert cli.main(args) == 0
    moved = sessions / "Other" / "Claude" / note.parent.name / note.name
    assert "![[assets/Other/Claude/claude-test/a.png]]" in moved.read_text(encoding="utf-8")


@pytest.mark.parametrize("closing_line", [25, 100])
def test_migrate_backfills_bom_crlf_frontmatter_and_isolates_lookup_failure(
        tmp_path, monkeypatch, capsys, closing_line):
    from s2o import adapters, index
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    note = _write_session_note(sessions / "claude-late", "originSessionId: late")
    close = closing_line - 1
    lines = ["---", "originSessionId: late", *["# comment"] * (close - 2), "---", "# BOM note", ""]
    note.write_bytes(b"\xef\xbb\xbf" + "\r\n".join(lines).encode())
    broken = _write_session_note(sessions / "codex-broken", "originSessionId: broken")
    calls = []

    def lookup(source):
        calls.append(source)
        if source == "codex":
            raise PermissionError("unreadable Codex source")
        return {"late": "Recovered"}

    monkeypatch.setattr(adapters, "lookup_projects", lookup)
    assert main(["migrate", "--vault", str(tmp_path), "--subdir", "sessions"]) == 0
    moved = sessions / "Recovered" / "Claude" / note.parent.name / note.name
    original_lines = lines[:close] + ['project: "Recovered"'] + lines[close:]
    assert moved.read_bytes() == b"\xef\xbb\xbf" + "\r\n".join(original_lines).encode()
    assert index.read_frontmatter(moved)["project"] == "Recovered"
    assert index.read_frontmatter(sessions / "Other" / "Codex" / broken.parent.name / broken.name) == {
        "originSessionId": "broken",
    }
    assert (sessions / "INDEX.md").read_text(encoding="utf-8").count("BOM note") == 1
    assert calls == ["claude", "codex"]
    assert "codex：项目反查失败" in capsys.readouterr().err


def test_scan_ignores_invalid_agents_and_index_falls_back_to_directory(tmp_path):
    from s2o.index import iter_session_mds

    sessions = tmp_path / "sessions"
    note = _write_session_note(sessions / "Project" / "codex" / "session",
                               'originSessionId: opaque\nproject: "LPT².txt"')
    flat = _write_session_note(sessions / "flat", "originSessionId: actual")
    _write_session_note(flat.parent / "subnotes", "originSessionId: stray")
    _write_session_note(sessions / "Project" / "invalid" / "nested", "originSessionId: stray")
    assert iter_session_mds(sessions) == [(str(note), "Project", "codex"), (str(flat), None, None)]
    assert build_index(sessions)["sessions"] == 2
    contents = (sessions / "INDEX.md").read_text(encoding="utf-8")
    assert "## Project\n\n### Codex" in contents and "## Other" in contents


def test_backfill_keeps_note_indexable_at_frontmatter_byte_limit(tmp_path, monkeypatch):
    from s2o import adapters, index
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    note = _write_session_note(sessions / "claude-limit", "originSessionId: limit")
    header = b"---\noriginSessionId: limit\n#"
    closure = b"\n---\n"
    comment = b"x" * (64 * 1024 - len(header) - len(closure))
    original = header + comment + closure + b"# Byte limit\n"
    note.write_bytes(original)
    monkeypatch.setattr(adapters, "lookup_projects", lambda source: {"limit": "Recovered"})
    assert main(["migrate", "--vault", str(tmp_path), "--subdir", "sessions"]) == 0
    moved = sessions / "Recovered" / "Claude" / note.parent.name / note.name
    assert moved.read_bytes() == original
    assert index.read_frontmatter(moved)["originSessionId"] == "limit"
    assert "## Recovered" in (sessions / "INDEX.md").read_text(encoding="utf-8")


def test_index_groups_project_and_agent_and_disambiguates_same_slug(tmp_path):
    from s2o.index import iter_session_mds

    sessions = tmp_path / "sessions [notes]"
    claude = _write_session_note(sessions / "Project" / "Claude" / "shared", 'originSessionId: "x"\nsource: CLAUDE')
    codex = _write_session_note(sessions / "Codex" / "shared", "originSessionId: opaque")
    early = _write_session_note(sessions / "2026-06-agy-early", "originSessionId: old")
    _write_session_note(sessions / "2026-12-agy-late", "originSessionId: agy:late")
    _write_session_note(sessions / "unknown", "originSessionId: legacy")
    _write_session_note(sessions / ".hidden", "originSessionId: hidden")
    _write_session_note(sessions / "ordinary", "source: claude", "originSessionId: outside frontmatter")
    found = iter_session_mds(sessions)
    assert found[:2] == [(str(claude), "Project", "Claude"), (str(codex), None, "Codex")]
    assert (str(early), None, None) in found
    assert build_index(sessions)["sessions"] == 5
    index = (sessions / "INDEX.md").read_text(encoding="utf-8")
    headings = [line for line in index.splitlines() if line.startswith("##")]
    assert headings == [
        "## Project", "### Claude", "#### 其他",
        "## Other", "### Agy", "#### 2026-06", "#### 2026-12",
        "### Codex", "#### 其他",
        "### Other", "#### 其他",
    ]
    assert "[[Project/Claude/shared/shared|shared]]" in index
    assert "[[Codex/shared/shared|shared]]" in index
    assert "[[2026-06-agy-early|2026-06-agy-early]]" in index
    assert "ordinary" not in index and "hidden" not in index
    assert build_index(sessions, lang="en")["sessions"] == 5
    en_headings = [line for line in (sessions / "INDEX.md").read_text(encoding="utf-8").splitlines()
                   if line.startswith("##")]
    assert "#### Other" in en_headings and "#### 其他" not in en_headings


def test_migrate_previews_and_moves_notes_and_attachments(tmp_path, capsys):
    from s2o.cli import main

    sessions = tmp_path / "sessions [notes]"
    attachments = tmp_path / "assets" / "images"
    slug = "codex-legacy"
    old_link = f"assets/images/{slug}/a.png"
    new_link = f"assets/images/Other/Codex/{slug}/a.png"
    note = _write_session_note(sessions / slug, "originSessionId: codex:1",
                               f"![[{old_link}]]\n[[{old_link}]]")
    canvas = note.with_suffix(".canvas")
    canvas.write_text(json.dumps({"nodes": [{"type": "file", "file": old_link},
                                           {"type": "text", "file": old_link}]}), encoding="utf-8")
    (attachments / slug).mkdir(parents=True)
    (attachments / slug / "a.png").write_bytes(b"image")
    missing = _write_session_note(sessions / "agy-missing", "originSessionId: agy:2",
                                  "![[assets/images/agy-missing/a.png]]")
    existing = _write_session_note(sessions / "Other" / "Claude" / "clash", "originSessionId: existing")
    clash = _write_session_note(sessions / "clash", "originSessionId: clash\nsource: claude")
    att_clash = _write_session_note(sessions / "att-clash", "originSessionId: codex:3")
    (attachments / "att-clash").mkdir()
    (attachments / "Other" / "Codex" / "att-clash").mkdir(parents=True)
    unknown = _write_session_note(sessions / "unknown", "originSessionId: unknown")
    ordinary = _write_session_note(sessions / "ordinary", "source: agy")
    index = sessions / "INDEX.md"
    index.write_text("original index", encoding="utf-8")
    args = ["migrate", "--no-lookup", "--vault", str(tmp_path), "--subdir", sessions.name,
            "--attachments", "assets/images"]

    def snapshot():
        return {path.relative_to(tmp_path): path.read_bytes() if path.is_file() else None
                for path in tmp_path.rglob("*")}

    before = snapshot()
    assert main([*args, "--dry-run"]) == 0
    assert snapshot() == before
    assert "预计移动 2 场" in capsys.readouterr().out

    assert main(args) == 0
    out, err = capsys.readouterr()
    assert "已移动 2 场 · 跳过 3 场 · 冲突 2 场" in out
    assert "缺少本地附件" in err and "无法识别来源" in err
    assert not note.parent.exists() and not (attachments / slug).exists()
    assert (tmp_path / new_link).read_bytes() == b"image"
    imported = sessions / "Other" / "Codex" / slug / note.name
    assert f"![[{new_link}]]\n[[{old_link}]]" in imported.read_text(encoding="utf-8")
    data = json.loads(imported.with_suffix(".canvas").read_text(encoding="utf-8"))
    assert [node["file"] for node in data["nodes"]] == [new_link, old_link]
    moved_missing = sessions / "Other" / "Agy" / missing.parent.name / missing.name
    assert moved_missing.read_bytes() == before[missing.relative_to(tmp_path)]
    for untouched in (existing, clash, att_clash, unknown, ordinary):
        assert untouched.read_bytes() == before[untouched.relative_to(tmp_path)]
    assert (attachments / "att-clash").is_dir()
    assert "### Codex" in index.read_text(encoding="utf-8")

    _write_session_note(sessions / "claude-new", "originSessionId: new")
    saved_index = index.read_bytes()
    assert main([*args, "--no-index"]) == 0
    assert (sessions / "Other" / "Claude" / "claude-new").is_dir()
    assert index.read_bytes() == saved_index


@pytest.mark.parametrize("slug", ["Codex", "legacy-with-nested-attachments"])
def test_legacy_attachment_tree_is_never_deleted_or_moved(tmp_path, capsys, slug):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    source.write_text("\n".join(map(json.dumps, [
        {"type": "session_meta", "payload": {"id": "legacy"}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Question"}},
    ])), encoding="utf-8")
    sessions = tmp_path / "90-Meta" / "sessions"
    legacy = _write_session_note(sessions / slug, "originSessionId: legacy\nsource: CODEX")
    other = tmp_path / "_attachments" / "sessions" / slug / "another" / "shot.png"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"keep")
    vault = ["--vault", str(tmp_path)]
    assert main(["migrate", "--no-lookup", *vault, "--no-index"]) == 0
    assert "跳过 1 场 · 冲突 1 场" in capsys.readouterr().out
    assert legacy.exists()
    assert main(["import", str(source), *vault, "--cluster", "time"]) == 0
    assert not legacy.exists()
    assert (sessions / "Other" / "Codex" / slug / f"{slug}.md").is_file()
    assert other.read_bytes() == b"keep"


def test_failed_import_preserves_flat_note_when_category_is_file(tmp_path):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    _tiny_session(source)
    from s2o.adapters import claude
    _, meta = claude.load(source)
    sessions = tmp_path / "90-Meta" / "sessions"
    note = _write_session_note(sessions / "old", f"originSessionId: {meta['session_id']}\nsource: claude")
    original = note.read_bytes()
    (sessions / "Other").mkdir()
    (sessions / "Other" / "Claude").write_bytes(b"block")
    attachment = tmp_path / "_attachments" / "sessions" / "old" / "shot.png"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"keep")
    assert main(["import", str(source), "--vault", str(tmp_path), "--cluster", "time"]) == 1
    assert note.read_bytes() == original
    assert attachment.read_bytes() == b"keep"


def test_reimport_commit_failure_restores_previous_note_and_attachment(tmp_path, monkeypatch):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    _tiny_session(source)
    args = ["import", str(source), "--vault", str(tmp_path), "--cluster", "time",
            "--slug", "existing", "--images", "--no-index"]
    assert main(args) == 0
    note = tmp_path / "90-Meta" / "sessions" / "Other" / "Claude" / "existing" / "existing.md"
    note.write_bytes(note.read_bytes() + b"\nPrevious note")
    original = note.read_bytes()
    image = tmp_path / "_attachments" / "sessions" / "Other" / "Claude" / "existing" / "keep.png"
    image.write_bytes(b"previous image")
    rename = Path.rename

    def fail_attachment_commit(path, target):
        if path.name == "new" and target == image.parent:
            raise PermissionError(target)
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_attachment_commit)
    assert main(args) == 1
    assert note.read_bytes() == original
    assert image.read_bytes() == b"previous image"
    assert not list(tmp_path.rglob(".s2o-*"))


def test_migration_readonly_note_restores_folders_and_prior_rewrites(tmp_path, monkeypatch):
    import os
    import stat
    from s2o.cli import _move_session

    folder = tmp_path / "sessions" / "demo"
    dst = folder.parent / "Claude" / folder.name
    folder.mkdir(parents=True)
    old_att = tmp_path / "images" / "demo"
    new_att = old_att.parent / "Claude" / old_att.name
    old_att.mkdir(parents=True)
    (old_att / "shot.png").write_bytes(b"image")
    first = folder / "first.md"
    readonly = folder / "readonly.md"
    first.write_bytes(b"first")
    readonly.write_bytes(b"readonly")
    readonly.chmod(stat.S_IREAD)
    replace = os.replace

    def reject_readonly(source, target):
        if target == dst / readonly.name:
            raise PermissionError(target)
        return replace(source, target)

    if sys.platform != "win32":
        monkeypatch.setattr(os, "replace", reject_readonly)
    try:
        with pytest.raises(OSError):
            _move_session(folder, dst, old_att, new_att, True, {
                first.name: (b"first", b"changed"), readonly.name: (b"readonly", b"changed"),
            })
        assert first.read_bytes() == b"first"
        assert readonly.read_bytes() == b"readonly"
        assert (old_att / "shot.png").read_bytes() == b"image"
        assert not dst.parent.exists() and not new_att.parent.exists()
        assert not list(tmp_path.rglob(".s2o-*"))
    finally:
        for path in (readonly, dst / readonly.name):
            if path.exists():
                path.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_migration_restores_both_directories_even_if_file_rollback_fails(tmp_path, monkeypatch):
    from s2o import index
    from s2o.cli import _move_session

    folder = tmp_path / "sessions" / "demo"
    dst = folder.parent / "Claude" / folder.name
    folder.mkdir(parents=True)
    old_att = tmp_path / "images" / "demo"
    new_att = old_att.parent / "Claude" / old_att.name
    old_att.mkdir(parents=True)
    replacement = index.replace_file
    (folder / "first.md").write_bytes(b"original")
    (folder / "second.md").write_bytes(b"original")

    def fail_replacement(path, data):
        if path.name == "second.md" or data == b"original":
            raise PermissionError(path)
        replacement(path, data)

    monkeypatch.setattr(index, "replace_file", fail_replacement)
    with pytest.raises(OSError, match=r"回滚未完成.*first\.md"):
        _move_session(folder, dst, old_att, new_att, True,
                      {"first.md": (b"original", b"updated"), "second.md": (b"original", b"updated")})
    assert (folder / "first.md").read_bytes() == b"updated"
    assert (folder / "second.md").read_bytes() == b"original"
    assert old_att.is_dir()
    assert not dst.parent.exists() and not new_att.parent.exists()


def test_migrate_normalizes_links_and_preserves_fenced_code(tmp_path, capsys):
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    windows_link = r"assets\images/claude-demo\shot.png"
    note = _write_session_note(sessions / "claude-demo", "originSessionId: demo",
                               f"![[{windows_link}]]\n\n~~~md\n![[{windows_link}]]\n~~~\n")
    note.with_suffix(".canvas").write_text(json.dumps({"nodes": [{"type": "file", "file": windows_link}]}))
    (note.parent / "empty.canvas").write_text('{"nodes": []}')
    image = tmp_path / "assets" / "images" / "claude-demo" / "shot.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"image")
    missing = _write_session_note(sessions / "agy-missing", "originSessionId: agy:miss")
    missing.with_suffix(".canvas").write_text(json.dumps({
        "nodes": [{"type": "file", "file": r"assets\images\agy-missing\shot.png"}],
    }))
    bad_notes = []
    for slug, content in (("agy-broken", "{"), ("agy-invalid", '{"nodes": {}}')):
        broken = _write_session_note(sessions / slug, "originSessionId: agy:bad")
        broken.with_suffix(".canvas").write_text(content)
        bad_notes.append(broken)
    args = ["migrate", "--no-lookup", "--vault", str(tmp_path), "--subdir", "sessions",
            "--attachments", r"assets\images", "--no-index"]
    assert main(args) == 1
    error = capsys.readouterr().err
    assert "agy-missing：缺少本地附件" in error
    assert "Canvas JSON 无效" in error and "Canvas nodes 必须" in error
    assert all(path.exists() for path in bad_notes)
    moved = sessions / "Other" / "Claude" / "claude-demo" / note.name
    new_link = "assets/images/Other/Claude/claude-demo/shot.png"
    assert f"![[{new_link}]]\n\n~~~md\n![[{windows_link}]]" in moved.read_text(encoding="utf-8")
    assert json.loads(moved.with_suffix(".canvas").read_bytes())["nodes"][0]["file"] == new_link
    assert (moved.parent / "empty.canvas").read_bytes() == b'{"nodes": []}'
    assert (tmp_path / new_link).read_bytes() == b"image"


def test_migrate_only_rewrites_active_markdown_embeds(tmp_path, capsys):
    from s2o.cli import main

    sessions = tmp_path / "sessions"

    def protected(link):
        return f"`![[{link}]]` and ``![[{link}]]`` and \\![[{link}]] and `continued\n![[{link}]]`"

    old_link = "_attachments/sessions/claude-live/shot.png"
    live = _write_session_note(sessions / "claude-live", "originSessionId: live",
                               f"{protected(old_link)}\n![[{old_link}]]")
    image = tmp_path / old_link
    image.parent.mkdir(parents=True)
    image.write_bytes(b"image")
    ignored_link = "_attachments/sessions/claude-code/shot.png"
    ignored = _write_session_note(sessions / "claude-code", "originSessionId: code", protected(ignored_link))
    original = ignored.read_bytes()
    assert main(["migrate", "--no-lookup", "--vault", str(tmp_path), "--subdir", "sessions", "--no-index"]) == 0
    assert "缺少本地附件" not in capsys.readouterr().err
    moved = sessions / "Other" / "Claude"
    assert (moved / "claude-code" / ignored.name).read_bytes() == original
    assert (moved / "claude-live" / live.name).read_text(encoding="utf-8").endswith(
        protected(old_link) + "\n![[_attachments/sessions/Other/Claude/claude-live/shot.png]]"
    )


@pytest.mark.parametrize("attachments", [
    "sessions/Copilot", "sessions", "sessions/Copilot/flat", "SESSIONS/Copilot",
])
def test_import_and_migrate_reject_overlapping_roots(tmp_path, capsys, attachments):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    _tiny_session(source, sid="same")
    sessions = tmp_path / "sessions"
    old = _write_session_note(sessions / "flat", "originSessionId: same\nsource: claude")
    other = _write_session_note(sessions / "Copilot" / "flat", "originSessionId: other\nsource: copilot")
    before = {old: old.read_bytes(), other: other.read_bytes()}
    args = ["--vault", str(tmp_path), "--subdir", "sessions", "--attachments", attachments]
    assert main(["import", str(source), *args, "--cluster", "time"]) == 1
    assert main(["migrate", "--no-lookup", *args]) == 1
    assert capsys.readouterr().err.count("会话根目录与附件根目录重叠") == 2
    assert all(path.read_bytes() == data for path, data in before.items())
    assert not (sessions / "Claude").exists() and not (sessions / "INDEX.md").exists()


def test_import_preserves_old_note_with_same_id_and_unknown_source(tmp_path, capsys):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    _tiny_session(source, sid="same")
    sessions = tmp_path / "sessions"
    old = _write_session_note(sessions / "custom", 'originSessionId: "same"', "# User notes")
    original = old.read_bytes()
    assert main(["import", str(source), "--vault", str(tmp_path), "--subdir", "sessions",
                 "--cluster", "time"]) == 0
    assert "会话 ID 相同，但无法确定来源" in capsys.readouterr().err
    assert old.read_bytes() == original
    exported, = (sessions / "Other" / "Claude").glob("*/*.md")
    assert exported.parent.name != "custom"
    assert _read_origin(exported) == "same"


def test_export_roots_reject_filesystem_alias_of_existing_ancestor(tmp_path, monkeypatch):
    import os
    from s2o.cli import _export_roots

    sessions = tmp_path / "sessions"
    alias = tmp_path / "alias"
    sessions.mkdir()
    alias.mkdir()
    samefile = os.path.samefile

    def compare(first, second):
        return {first, second} == {sessions, alias} or samefile(first, second)

    monkeypatch.setattr(os.path, "samefile", compare)
    with pytest.raises(ValueError, match="会话根目录与附件根目录重叠"):
        _export_roots(tmp_path, "sessions", "alias/Copilot")


@pytest.mark.parametrize("during_commit", [False, True])
def test_move_session_never_overwrites_empty_destination(tmp_path, monkeypatch, during_commit):
    from s2o.cli import _move_session

    legacy = _write_session_note(tmp_path / "sessions" / "claude-old", "originSessionId: old")
    dst = legacy.parent.parent / "Claude" / legacy.parent.name
    image = tmp_path / "images" / "claude-old" / "shot.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"keep")
    new_att = image.parent.parent / "Claude" / image.parent.name
    new_att.parent.mkdir()

    if during_commit:
        mkdir = Path.mkdir

        def create_competing_target(path, *args, **kwargs):
            if path == new_att:
                mkdir(path)
            return mkdir(path, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", create_competing_target)
    else:
        new_att.mkdir()

    before = legacy.read_bytes()
    with pytest.raises(FileExistsError):
        _move_session(legacy.parent, dst, image.parent, new_att, True, {})
    assert list(new_att.iterdir()) == []
    assert legacy.read_bytes() == before and image.read_bytes() == b"keep"
    assert not dst.exists()


def test_new_import_rolls_back_when_empty_attachment_target_appears(tmp_path, monkeypatch):
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    _tiny_session(source)
    out = tmp_path / "90-Meta" / "sessions" / "Other" / "Claude" / "demo"
    attachment = tmp_path / "_attachments" / "sessions" / "Other" / "Claude" / "demo"
    mkdir = Path.mkdir

    def create_competing_target(path, *args, **kwargs):
        if path == attachment:
            mkdir(path)
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", create_competing_target)
    assert main(["import", str(source), "--vault", str(tmp_path), "--cluster", "time",
                 "--slug", "demo", "--images"]) == 1
    assert list(attachment.iterdir()) == []
    assert not out.exists() and not list(tmp_path.rglob(".s2o-*"))


def test_exclusive_directory_move_restores_entries_after_partial_failure(tmp_path, monkeypatch):
    from s2o.cli import _move_directory

    src = tmp_path / "src"
    src.mkdir()
    dst = tmp_path / "dst"
    (src / "first").write_bytes(b"first")
    (src / "second").write_bytes(b"second")
    rename = Path.rename

    def fail_second(path, target):
        if path == src / "second":
            raise PermissionError(target)
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_second)
    with pytest.raises(PermissionError):
        _move_directory(src, dst)
    assert (src / "first").read_bytes() == b"first"
    assert (src / "second").read_bytes() == b"second"
    assert not dst.exists()


def test_interrupted_migration_rolls_back_and_can_be_retried(tmp_path, monkeypatch):
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    slug = "claude-old"
    old_link = f"_attachments/sessions/{slug}/shot.png"
    note = _write_session_note(sessions / slug, "originSessionId: old", f"![[{old_link}]]")
    canvas = note.with_suffix(".canvas")
    canvas.write_text('{"nodes": []}', encoding="utf-8")
    image = tmp_path / old_link
    image.parent.mkdir(parents=True)
    image.write_bytes(b"keep")
    originals = {path: path.read_bytes() for path in (note, canvas, image)}
    args = ["migrate", "--no-lookup", "--vault", str(tmp_path), "--subdir", "sessions"]
    rename = Path.rename
    calls = 0

    def interrupt_second_rename(path, target):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt("test interrupt")
        return rename(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt_second_rename)
        with pytest.raises(KeyboardInterrupt, match="test interrupt"):
            main(args)
    assert all(path.read_bytes() == original for path, original in originals.items())
    assert not (sessions / "Other").exists()
    assert not (sessions / "INDEX.md").exists()
    assert not (image.parent.parent / "Other").exists()

    assert main(args) == 0
    moved = sessions / "Other" / "Claude" / slug
    new_link = f"_attachments/sessions/Other/Claude/{slug}/shot.png"
    assert f"![[{new_link}]]" in (moved / note.name).read_text(encoding="utf-8")
    assert (moved / canvas.name).read_bytes() == originals[canvas]
    assert (tmp_path / new_link).read_bytes() == originals[image]
    assert not note.parent.exists() and not image.parent.exists()


def test_rollback_preserves_original_interrupt_if_a_restore_fails(capsys):
    from s2o.cli import _rollback

    attempted = []

    def fail():
        raise PermissionError("locked")

    with pytest.raises(KeyboardInterrupt, match="original") as result:
        try:
            raise KeyboardInterrupt("original") from ValueError("cause")
        except BaseException as error:
            _rollback(error, [("first", fail), ("second", lambda: attempted.append("second"))])
            raise

    assert isinstance(result.value.__cause__, ValueError)
    assert attempted == ["second"]
    assert "回滚未完成" in capsys.readouterr().err


def test_unclosed_frontmatter_and_cross_source_matches(tmp_path):
    from s2o.adapters import claude
    from s2o.cli import main

    source = tmp_path / "source.jsonl"
    _tiny_session(source)
    _, meta = claude.load(source)
    identity = f"originSessionId: {meta['session_id']}"
    sessions = tmp_path / "sessions"
    unclosed = sessions / "claude-unclosed" / "claude-unclosed.md"
    unclosed.parent.mkdir(parents=True)
    unclosed.write_text(f"---\n{identity}\nsource: claude\n# Unclosed", encoding="utf-8")
    flat = _write_session_note(sessions / "copilot-old", identity)
    categorized = _write_session_note(sessions / "Copilot" / "INDEX", identity)
    (sessions / "Copilot" / "INDEX.md").write_text("# An ordinary index", encoding="utf-8")
    args = ["--vault", str(tmp_path), "--subdir", "sessions"]
    assert build_index(sessions)["sessions"] == 2
    assert "[[Copilot/INDEX/INDEX|INDEX]]" in (sessions / "INDEX.md").read_text(encoding="utf-8")
    assert main(["import", str(source), *args, "--cluster", "time"]) == 0
    assert all(path.exists() for path in (unclosed, flat, categorized))
    assert main(["migrate", "--no-lookup", *args]) == 0
    assert unclosed.exists()
    assert (sessions / "Other" / "Copilot" / "copilot-old" / flat.name).is_file()


def test_legacy_folder_with_ordinary_nested_markdown_can_migrate(tmp_path):
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    old = _write_session_note(sessions / "agy-legacy", "originSessionId: agy:legacy")
    nested = old.parent / "notes"
    nested.mkdir()
    (nested / "ordinary.md").write_text("# Ordinary", encoding="utf-8")
    assert main(["migrate", "--no-lookup", "--vault", str(tmp_path), "--subdir", "sessions"]) == 0
    assert (sessions / "Other" / "Agy" / old.parent.name / "notes" / "ordinary.md").is_file()


def test_cli_rejects_paths_outside_vault_and_missing_index_directory(tmp_path):
    from s2o.cli import main

    vault = tmp_path / "vault"
    vault.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    source = tmp_path / "source.jsonl"
    _tiny_session(source)
    args = ["--vault", str(vault), "--subdir", "../outside"]
    assert main(["import", str(source), *args, "--cluster", "time"]) == 1
    assert main(["index", *args]) == 1
    assert main(["migrate", "--no-lookup", *args]) == 1
    assert main(["index", "--vault", str(vault)]) == 1
    assert not list(outside.iterdir())


@pytest.mark.parametrize("junction", [False, pytest.param(True, marks=pytest.mark.skipif(
    sys.platform != "win32", reason="Windows directory junction"))])
def test_commands_reject_redirected_vault_components(tmp_path, junction):
    import subprocess
    from s2o.cli import main

    outside = tmp_path / "outside"
    outside.mkdir()
    vault = tmp_path / "vault"
    sessions = vault / "sessions"
    sessions.mkdir(parents=True)
    source = tmp_path / "source.jsonl"
    _tiny_session(source)
    legacy = _write_session_note(sessions / "claude-old", "originSessionId: claude:old")
    redirected = sessions / "Other" / "Claude"
    redirected.parent.mkdir()
    try:
        if junction:
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(redirected), str(outside)],
                                    capture_output=True)
            if result.returncode:
                pytest.skip("Cannot create a directory junction")
        else:
            redirected.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Cannot create a directory symlink")
    args = ["--vault", str(vault), "--subdir", "sessions"]
    assert main(["import", str(source), *args, "--cluster", "time"]) == 1
    assert main(["migrate", "--no-lookup", *args, "--no-index"]) == 1
    assert main(["index", "--vault", str(vault), "--subdir", "sessions/Other/Claude"]) == 1
    assert legacy.exists() and not list(outside.iterdir())


def test_build_index_refuses_redirected_index_file(tmp_path):
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    original = tmp_path / "original.md"
    original.write_bytes(b"keep")
    try:
        (sessions / "INDEX.md").symlink_to(original)
    except OSError:
        pytest.skip("Cannot create a file symlink")
    with pytest.raises(ValueError, match="INDEX.md"):
        build_index(sessions)
    assert main(["index", "--vault", str(tmp_path), "--subdir", "sessions"]) == 1
    assert original.read_bytes() == b"keep"


# ── index:從帶 frontmatter 的 .md 解析標題 ──
def test_build_index_parses_frontmatter(tmp_path):
    sd = tmp_path / "sessions" / "2026-06-19-claude-測試場"
    sd.mkdir(parents=True)
    (sd / "2026-06-19-claude-測試場.md").write_text(
        "---\noriginSessionId: abc\nsource: claude\n---\n\n# 我的標題\n\n"
        "> 3 步 · 2 主題 · 0 圖 · 節點圖見 [[x.canvas]]\n\n## 目錄\n"
        "- [[#主題 1 · 甲|甲]] · 2 步 `#1 #2`\n- [[#主題 2 · 乙|乙]] · 1 步 `#3`\n",
        encoding="utf-8")
    out = build_index(str(tmp_path / "sessions"))
    assert out["sessions"] == 1 and out["topics"] == 2
    idx = (tmp_path / "sessions" / "INDEX.md").read_text(encoding="utf-8")
    assert "我的標題" in idx and "甲 · 乙" in idx


# ── 嚴審修正:健壯性 / 安全 / i18n ──
def test_extract_json_raises_clustererror_on_garbage():
    with pytest.raises(ClusterError):
        _extract_json("完全不是 json 沒有大括號")
    with pytest.raises(ClusterError):
        _extract_json("{壞掉的 json 沒收尾")


def test_normalize_tolerates_dirty_llm_output():
    steps = [Step(intent=f"q{i}") for i in range(3)]
    dirty = {"title": None, "topics": [
        "我不是 dict",                       # 非 dict topic → 跳過
        {"name": "a", "steps": [1, "2", None, 99]},  # 字串/None/越界 step → 過濾
    ]}
    out = normalize(dirty, steps)            # 不 crash
    covered = sorted(s for t in out["topics"] for s in t["steps"])
    assert covered == [1, 2, 3]              # 1 歸 a,2/3 進其他;字串"2"與99被濾
    assert isinstance(out["title"], str)


def test_under_boundary_guard():
    assert _under("/vault/90-Meta/sessions/x", "/vault/90-Meta/sessions")
    assert not _under("/vault/other", "/vault/90-Meta/sessions")
    assert not _under("/etc", "/vault/90-Meta/sessions")
    assert not _under("/vault/90-Meta/sessions", "/vault/90-Meta/sessions")


def test_demote_mixed_fence_not_confused():
    # ~~~ 開的 fence 內出現 ``` 不該被當關閉
    src = "~~~\n```\n# 不是標題(在 ~~~ fence 內)\n~~~"
    assert demote_headings(src) == src


def test_render_i18n_and_frontmatter_escape(tmp_path):
    steps = [Step(intent="q1", asst=["a1"]), Step(intent="q2", asst=["a2"])]
    clustering = {"title": "T", "topics": [{"name": "Topic A", "steps": [1, 2]}]}
    out = str(tmp_path / "s")
    # 惡意 origin_id(含換行/引號)不可破壞 frontmatter
    render(steps, clustering, out, "slug", str(tmp_path / "att"), "_att",
           noimg=True, origin_id='id"x\n---\ninjected: 1', source="claude", lang="en")
    md = (tmp_path / "s" / "slug.md").read_text(encoding="utf-8")
    lines = md.split("\n")
    # 注入被中和:--- 在第 4 行正常關閉、injected 是引號內字串值而非獨立 YAML key
    assert lines[0] == "---" and lines[3] == "---"
    assert lines[1].startswith("originSessionId:") and lines[2].startswith("source:")
    assert _read_origin(str(tmp_path / "s" / "slug.md")) == 'id"x --- injected: 1'
    assert "## Contents" in md and "**Asked**" in md

    render(steps, clustering, out, "slug2", str(tmp_path / "att"), "_att", noimg=True, lang="zh-TW")
    md2 = (tmp_path / "s" / "slug2.md").read_text(encoding="utf-8")
    assert "## 目錄" in md2 and "**我問**" in md2

    render(steps, clustering, out, "slug3", str(tmp_path / "att"), "_att", noimg=True, lang="zh-CN")
    md3 = (tmp_path / "s" / "slug3.md").read_text(encoding="utf-8")
    assert "## 目录" in md3 and "**我问**" in md3 and "# 主题 1 · Topic A" in md3


def test_zh_cn_default_and_prompts():
    from s2o import i18n
    assert i18n.DEFAULT_LANG == "zh-CN"
    assert "zh-CN" in i18n.LANGS
    assert "大陆简体中文" in i18n.cluster_rules("zh-CN")
    assert "大陆简体中文" in i18n.cluster_incremental_rules("zh-CN")
    assert "目錄" not in i18n.L("zh-CN")["contents"]


def test_parse_skips_meta_and_sidechain():
    recs = [
        {"message": {"role": "user", "content": "真提問"}},
        {"isSidechain": True, "message": {"role": "user", "content": "sub-agent 雜訊"}},
        {"isMeta": True, "message": {"role": "user", "content": "meta 雜訊"}},
        {"message": {"role": "assistant", "content": [{"type": "text", "text": "答"}]}},
    ]
    steps = parse_records(recs)
    assert len(steps) == 1 and steps[0].intent == "真提問"


def test_dump_intents_caps_long_intent():
    # 整段貼上的長 prompt 不截會壓過其他訊號,分群模型會照抄裡面的標籤
    d = dump_intents([Step(intent="x" * 5000, asst=["a"])])[0]
    assert len(d["intent"]) == 300


def _tiny_session(path, sid="sid-reimport"):
    recs = [
        {"type": "user", "sessionId": sid, "timestamp": "2026-01-01T00:00:00Z",
         "message": {"role": "user", "content": "第一個問題"}},
        {"type": "assistant", "sessionId": sid, "timestamp": "2026-01-01T00:00:05Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "回答。"}]}},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")


def test_reimport_keeps_folder_name(tmp_path):
    from s2o.cli import main
    src, vault = tmp_path / "s.jsonl", tmp_path / "vault"
    vault.mkdir()
    _tiny_session(src)
    base = ["import", str(src), "--vault", str(vault), "--source", "claude", "--cluster", "time", "--no-index"]
    sessions = vault / "90-Meta" / "sessions" / "Other" / "Claude"

    assert main(base + ["--slug", "my-stable-name"]) == 0
    # 重匯不給 --slug:沿用既有資料夾名,不因重新分群的新標題改名
    assert main(base) == 0
    assert [p.name for p in sessions.iterdir()] == ["my-stable-name"]

    # --rename 才依新標題改名,且舊資料夾被取代(不留重複)
    assert main(base + ["--rename"]) == 0
    names = [p.name for p in sessions.iterdir()]
    assert len(names) == 1 and names[0] != "my-stable-name"


def _img_block(payload: bytes):
    import base64
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                        "data": base64.b64encode(payload).decode()}}


def test_parse_extracts_tool_result_images_and_dedupes():
    # agent 用 Read 打開截圖檔時,圖包在 tool_result 裡;同一張被看兩次只留一份
    recs = [
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "看一下首頁"}, _img_block(b"pasted")]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/x/shot.png"}}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": [_img_block(b"screen")]}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t2", "content": [_img_block(b"screen")]}]}},
    ]
    steps = parse_records(recs, with_images=True)
    assert len(steps) == 1                      # tool_result 不另開步驟
    assert [im["origin"] for im in steps[0].imgs] == ["user", "tool"]
    assert parse_records(recs, with_images=False)[0].imgs == []


def test_render_numbers_user_and_agent_images_separately(tmp_path):
    s = Step(intent="q", asst=["a"])
    s.imgs = [{"ext": "png", "data": b"1", "origin": "tool"},
              {"ext": "png", "data": b"2", "origin": "user"},
              {"ext": "png", "data": b"3", "origin": "tool"}]
    clustering = {"title": "T", "topics": [{"name": "A", "steps": [1]}]}
    att = tmp_path / "att"
    render([s], clustering, str(tmp_path / "s"), "slug", str(att), "_att", noimg=False, lang="zh-TW")
    # 使用者的圖仍從 shot_000 起算,不因 agent 截圖穿插而位移
    assert sorted(p.name for p in att.iterdir()) == ["agent_000.png", "agent_001.png", "shot_000.png"]


# ── 增量分群:續寫的場次沿用舊分組,只替新步驟分群 ──
from s2o import cluster as clustermod


def _steps(*intents):
    return [Step(intent=t, asst=[f"答{t}"]) for t in intents]


def _render_md(tmp_path, steps, clustering):
    render(steps, clustering, str(tmp_path / "s"), "slug", str(tmp_path / "att"), "_att",
           noimg=True, origin_id="sid", source="claude", lang="zh-TW")
    return (tmp_path / "s" / "slug.md").read_text(encoding="utf-8")


def test_load_previous_roundtrip_and_rejects(tmp_path):
    steps = _steps("q1", "q2", "q3")
    md = _render_md(tmp_path, steps, {"title": "總標題", "topics": [
        {"name": "甲", "steps": [1, 3]}, {"name": "乙", "steps": [2]}]})
    prev = clustermod.load_previous(md, steps + _steps("q4"))     # 舊 3 步 + 新 1 步
    assert prev == {"title": "總標題", "n": 3,
                    "topics": [{"name": "甲", "steps": [1, 3]}, {"name": "乙", "steps": [2]}]}
    # 舊步驟對不上(結構變了)→ 不沿用
    assert clustermod.load_previous(md, _steps("x1", "x2", "x3")) is None
    # 舊版是時間分段 → 不沿用,讓它重新做語意分群
    md_time = _render_md(tmp_path, steps, {"title": "T", "topics": [{"name": "第 1 段 01/01", "steps": [1, 2, 3]}]})
    assert clustermod.load_previous(md_time, steps) is None


def test_cluster_incremental_no_new_steps_skips_model(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("沒有新步驟不該呼叫模型")
    monkeypatch.setattr(clustermod, "_run_harness", boom)
    prev = {"title": "T", "n": 2, "topics": [{"name": "甲", "steps": [1, 2]}]}
    out, n_new = clustermod.cluster_incremental(_steps("q1", "q2"), prev, backend="claude", lang="zh-TW")
    assert n_new == 0 and out["topics"] == [{"name": "甲", "steps": [1, 2]}]


def test_cluster_incremental_merges_new_steps(monkeypatch):
    seen = {}

    def fake(prompt, model, timeout):
        seen["prompt"] = prompt
        # 步 3 延續「甲」;步 4 開新主題;步 5 漏掉 → 併進既有的「其他」
        return {"topics": [{"name": "甲", "steps": [3]}, {"name": "丙", "steps": [4, 1]}]}
    monkeypatch.setattr(clustermod, "_run_claude", fake)
    prev = {"title": "T", "n": 2, "topics": [{"name": "甲", "steps": [1]},
                                             {"name": "其他 / 未分類", "steps": [2]}]}
    out, n_new = clustermod.cluster_incremental(
        _steps("q1", "q2", "q3", "q4", "q5"), prev, backend="claude", lang="zh-TW",
    )
    assert n_new == 3 and "existing_topics" in seen["prompt"]
    assert out["title"] == "T"
    assert out["topics"] == [{"name": "甲", "steps": [1, 3]},
                             {"name": "其他 / 未分類", "steps": [2, 5]},   # 舊步 1 不會被新主題搶走
                             {"name": "丙", "steps": [4]}]


@pytest.mark.parametrize("legacy_flat", [False, True])
def test_cli_reimport_keeps_topics_and_only_clusters_new_steps(tmp_path, monkeypatch, legacy_flat):
    from s2o.cli import main
    calls = []

    def fake(prompt, model, timeout):
        calls.append("incr" if "existing_topics" in prompt else "full")
        if "existing_topics" in prompt:
            return {"topics": [{"name": "新任務", "steps": [3]}]}
        return {"title": "第一次的標題", "topics": [{"name": "原本的主題", "steps": [1, 2]}]}
    monkeypatch.setattr(clustermod, "_run_claude", fake)

    def write(n):
        recs = []
        for i in range(1, n + 1):
            recs.append({"type": "user", "sessionId": "sid-x", "message": {"role": "user", "content": f"問題{i}"}})
            recs.append({"type": "assistant", "sessionId": "sid-x",
                         "message": {"role": "assistant", "content": [{"type": "text", "text": f"答{i}"}]}})
        (tmp_path / "s.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs), encoding="utf-8")

    vault = tmp_path / "v"; vault.mkdir()
    base = ["import", str(tmp_path / "s.jsonl"), "--vault", str(vault), "--source", "claude",
            "--cluster", "claude_cli", "--no-index", "--lang", "zh-TW", "--slug", "固定名"]
    write(2); assert main(base) == 0
    sessions = vault / "90-Meta" / "sessions"
    folder = sessions / "Other" / "Claude" / "固定名"
    if legacy_flat:
        folder.rename(sessions / "固定名")
        old_attachments = vault / "_attachments" / "sessions" / "固定名"
        old_attachments.mkdir(parents=True)
        (old_attachments / "old.png").write_bytes(b"old")
    base = base[:-2]
    write(3); assert main(base) == 0          # 續寫 1 步
    assert main(base) == 0                    # 沒有新步驟
    assert calls == ["full", "incr"]          # 第三次完全沒呼叫模型
    md = (folder / "固定名.md").read_text(encoding="utf-8")
    if legacy_flat:
        assert not (sessions / "固定名").exists()
        assert not old_attachments.exists()
    assert "# 第一次的標題" in md and "原本的主題" in md and "新任務" in md
    assert main(base + ["--recluster"]) == 0 and calls[-1] == "full"


# ── render:Obsidian Live Preview 偽 HTML 標籤轉義 ──
def test_escape_html_tags_handles_placeholders_code_and_autolinks():
    src = (
        "reply --id <msg> --item <n> `keep <msg>` ``keep `<n>` `` "
        "<https://example.com> <user@example.com> a < b && x<3 List<String>"
    )
    out = escape_html_tags(src, allow_safe_html=False)
    assert out == (
        "reply --id \\<msg> --item \\<n> `keep <msg>` ``keep `<n>` `` "
        "<https://example.com> <user@example.com> a < b && x<3 List\\<String>"
    )
    # 冪等:重複呼叫不會雙重轉義
    assert escape_html_tags(out, allow_safe_html=False) == out


def test_escape_html_tags_prose_preserves_safe_balanced_html_and_fences():
    src = (
        "第一行<br>第二行<br />\n"
        "<details><summary>展開</summary>\n\n內容 <kbd>Ctrl</kbd>\n</details>\n"
        "```html\n<div><msg>\n```\n"
        "~~~\n<span><n>\n~~~\n"
        "<proposed_plan>\n**標題**\n</proposed_plan>\n"
        "<div><span>未閉合內層</div>\n"
        "<!-- 已閉合註解 -->\n"
        "孤立關閉 </span> 與未閉合 <section> 和 <!-- 未閉合註解"
    )
    out = escape_html_tags(src, allow_safe_html=True)
    assert "第一行<br>第二行<br />" in out
    assert "<details><summary>展開</summary>\n\n內容 <kbd>Ctrl</kbd>\n</details>" in out
    assert "```html\n<div><msg>\n```" in out
    assert "~~~\n<span><n>\n~~~" in out
    assert "\\<proposed_plan>\n**標題**\n\\</proposed_plan>" in out
    assert "<div>\\<span>未閉合內層</div>" in out
    assert "<!-- 已閉合註解 -->" in out
    assert "孤立關閉 \\</span> 與未閉合 \\<section> 和 \\<!-- 未閉合註解" in out
    assert escape_html_tags(out, allow_safe_html=True) == out


def test_render_escapes_html_tags_and_preserves_load_previous(tmp_path):
    steps = [
        Step(
            intent="orca reply --id <msg> --item <n> 請確認",
            asst=["正文 `<msg>` 保留，但裸寫 <n> 與 <proposed_plan>\n**計畫**\n</proposed_plan> 需轉義。"],
        ),
        Step(intent="第二個問題", asst=["正常回答。"]),
    ]
    clustering = {"title": "處理 <msg> 問題", "topics": [
        {"name": "主題甲", "steps": [1]},
        {"name": "主題乙", "steps": [2]},
    ]}
    md = _render_md(tmp_path, steps, clustering)
    assert "# 處理 \\<msg> 問題" in md
    assert f"## #1 · {step_heading(steps[0].intent)}" in md
    assert "> **我問**:orca reply --id \\<msg> --item \\<n> 請確認" in md
    assert "正文 `<msg>` 保留，但裸寫 \\<n> 與 \\<proposed_plan>" in md
    assert "\\</proposed_plan> 需轉義。" in md

    canvas = json.loads((tmp_path / "s" / "slug.canvas").read_text(encoding="utf-8"))
    step0_card = next(n for n in canvas["nodes"] if n["id"] == "step0")["text"]
    assert "\\<msg>" in step0_card and "\\<n>" in step0_card

    # 新版轉義後的筆記可被 load_previous 正常沿用
    prev_new = clustermod.load_previous(md, steps)
    assert prev_new is not None and prev_new["n"] == 2
    assert prev_new["topics"] == [{"name": "主題甲", "steps": [1]}, {"name": "主題乙", "steps": [2]}]

    # 舊版未轉義筆記升級後仍可被 load_previous 正常沿用(不觸發整場重分群)
    legacy_md = md.replace("\\<msg>", "<msg>").replace("\\<n>", "<n>")
    prev_legacy = clustermod.load_previous(legacy_md, steps)
    assert prev_legacy is not None and prev_legacy["n"] == 2


# ── 多 harness 分群探测、执行与外部 --topics 两段式流程 ──
@pytest.mark.parametrize(("env", "expected"), [
    ({"CLAUDECODE": "1"}, "claude"),
    ({"CLAUDE_CODE_ENTRYPOINT": "cli"}, "claude"),
    ({"CODEX_THREAD_ID": "th-123"}, "codex"),
    ({"CODEX_SANDBOX": "workspace-write"}, "codex"),
    ({"ANTIGRAVITY_AGENT": "1"}, "agy"),
    ({"ANTIGRAVITY_CONVERSATION_ID": "conv-1"}, "agy"),
    ({"ORCA_ACP_DIRECT_MCP_AGENT": "antigravity"}, "agy"),
    ({"ORCA_ACP_DIRECT_MCP_AGENT": "codex"}, "codex"),
    ({"ORCA_ACP_DIRECT_MCP_AGENT": "claude-code"}, "claude"),
    ({}, None),
])
def test_detect_host_harness(env, expected):
    assert clustermod.detect_host_harness(env) == expected


def test_resolve_backend_prefers_host_and_falls_back(tmp_path, monkeypatch):
    # 明确指定与别名
    assert clustermod.resolve_backend("claude_cli") == "claude"
    assert clustermod.resolve_backend("codex_cli") == "codex"
    assert clustermod.resolve_backend("agy_cli") == "agy"
    assert clustermod.resolve_backend("time") == "time"

    # 同时装有 claude / codex / agy 时，auto 优先使用当前主智能体 harness
    monkeypatch.setattr(clustermod.shutil, "which", lambda name: f"/bin/{name}")
    assert clustermod.resolve_backend("auto", env={"CODEX_THREAD_ID": "1"}) == "codex"
    assert clustermod.resolve_backend("auto", env={"ANTIGRAVITY_AGENT": "1"}) == "agy"
    assert clustermod.resolve_backend("auto", env={"CLAUDECODE": "1"}) == "claude"
    # 独立终端环境无宿主变量时，选用首个可用 CLI
    assert clustermod.resolve_backend("auto", env={}) == "claude"

    # 当前宿主 CLI 未在 PATH，但 ANTIGRAVITY_AGENTAPI_EXE 指向存在的可执行文件
    fake_agy = tmp_path / "agy.exe"
    fake_agy.write_bytes(b"")
    monkeypatch.setattr(clustermod.shutil, "which", lambda name: "/bin/claude" if name == "claude" else None)
    assert clustermod.resolve_backend(
        "auto", env={"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_AGENTAPI_EXE": str(fake_agy)},
    ) == "agy"

    # 宿主 CLI 缺失时退回本机其他可用 CLI
    assert clustermod.resolve_backend("auto", env={"CODEX_THREAD_ID": "1"}) == "claude"

    # 全部缺失时抛出 ClusterError
    monkeypatch.setattr(clustermod.shutil, "which", lambda name: None)
    with pytest.raises(ClusterError, match="找不到可用的分群 CLI harness"):
        clustermod.resolve_backend("auto", env={})
    with pytest.raises(ClusterError, match="检测到当前主智能体为 codex"):
        clustermod.resolve_backend("auto", env={"CODEX_THREAD_ID": "1"})


def test_run_claude_strips_nested_session_env(tmp_path, monkeypatch):
    seen = {}

    def fake_run(args, **kw):
        seen["args"] = args
        seen["env"] = kw["env"]
        return type("R", (), {"returncode": 0, "stdout": '{"title":"T","topics":[]}', "stderr": ""})()

    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setattr(clustermod.shutil, "which", lambda name: "/bin/claude")
    monkeypatch.setattr(clustermod.subprocess, "run", fake_run)
    monkeypatch.setattr(clustermod.tempfile, "mkdtemp", lambda **kw: str(tmp_path))
    monkeypatch.setattr(clustermod, "_cleanup_cluster_sessions", lambda path: None)

    out = clustermod._run_claude("hello", "sonnet", 30)
    assert out == {"title": "T", "topics": []}
    assert seen["args"] == ["/bin/claude", "-p", "--output-format", "text", "--model", "sonnet"]
    assert "CLAUDECODE" not in seen["env"]
    assert "CLAUDE_CODE_ENTRYPOINT" not in seen["env"]


def test_run_codex_writes_last_message_and_cleans_env(tmp_path, monkeypatch):
    seen = {}
    work = tmp_path / "work"
    work.mkdir()

    def fake_run(args, **kw):
        seen["args"] = args
        seen["input"] = kw["input"]
        seen["env"] = kw["env"]
        out_path = Path(args[args.index("-o") + 1])
        out_path.write_text('{"title":"Codex 主题","topics":[{"name":"甲","steps":[1]}]}', encoding="utf-8")
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setenv("CODEX_THREAD_ID", "th-old")
    monkeypatch.setenv("CODEX_HOME", "/keep-me")
    monkeypatch.setattr(clustermod.shutil, "which", lambda name: "C:/bin/codex.CMD")
    monkeypatch.setattr(clustermod.subprocess, "run", fake_run)
    monkeypatch.setattr(clustermod.tempfile, "mkdtemp", lambda **kw: str(work))

    out = clustermod._run_codex("prompt text", "gpt-5", 45)
    assert out == {"title": "Codex 主题", "topics": [{"name": "甲", "steps": [1]}]}
    assert "--ephemeral" in seen["args"] and "--skip-git-repo-check" in seen["args"]
    assert "-m" in seen["args"] and "gpt-5" in seen["args"] and seen["args"][-1] == "-"
    assert seen["input"] == "prompt text"
    assert "CODEX_THREAD_ID" not in seen["env"] and seen["env"]["CODEX_HOME"] == "/keep-me"
    assert not work.exists()


def test_run_agy_parses_json_response_cleans_db_and_handles_large_prompt(tmp_path, monkeypatch):
    conv_dir = tmp_path / ".gemini" / "antigravity-cli" / "conversations"
    conv_dir.mkdir(parents=True)
    monkeypatch.setattr(clustermod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("ANTIGRAVITY_AGENT", "1")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "parent-conv")
    monkeypatch.setattr(clustermod.shutil, "which", lambda name: "/bin/agy")

    seen_calls = []

    def fake_run(args, **kw):
        cwd = Path(kw["cwd"])
        prompt_file = cwd / "cluster_prompt.txt"
        seen_calls.append({
            "args": args,
            "env": kw["env"],
            "prompt_file_text": prompt_file.read_text(encoding="utf-8") if prompt_file.exists() else None,
        })
        cid = f"temp-conv-{len(seen_calls)}"
        for suf in (".db", ".db-wal", ".db-shm"):
            (conv_dir / f"{cid}{suf}").write_bytes(b"sqlite")
        payload = {
            "conversation_id": cid,
            "status": "SUCCESS",
            "response": '```json\n{"title":"Agy 主题","topics":[{"name":"乙","steps":[1]}]}\n```',
        }
        return type("R", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()

    monkeypatch.setattr(clustermod.subprocess, "run", fake_run)

    # 短 prompt 直接内联传给 -p
    out1 = clustermod._run_agy("short prompt", "gemini-pro", 30)
    assert out1 == {"title": "Agy 主题", "topics": [{"name": "乙", "steps": [1]}]}
    assert seen_calls[0]["prompt_file_text"] is None
    assert "--model" in seen_calls[0]["args"] and "gemini-pro" in seen_calls[0]["args"]
    assert "ANTIGRAVITY_AGENT" not in seen_calls[0]["env"]
    assert not list(conv_dir.glob("temp-conv-1*"))

    # 超长 prompt 走临时文件 cluster_prompt.txt，避免触及命令行长度上限
    huge = "x" * (clustermod._AGY_INLINE_PROMPT_LIMIT + 50)
    out2 = clustermod._run_agy(huge, None, 30)
    assert out2["title"] == "Agy 主题"
    assert seen_calls[1]["prompt_file_text"] == huge
    assert "cluster_prompt.txt" in seen_calls[1]["args"][-1]
    assert not list(conv_dir.glob("temp-conv-2*"))


def test_cli_cluster_routing_host_default_and_explicit_override(tmp_path, monkeypatch, capsys):
    from s2o.cli import main

    used = []

    def fake_harness(backend, prompt, model, timeout):
        used.append((backend, model))
        return {"title": f"由{backend}分群", "topics": [{"name": "主题一", "steps": [1]}]}

    monkeypatch.setattr(clustermod, "_run_harness", fake_harness)
    monkeypatch.setattr(clustermod.shutil, "which", lambda name: f"/bin/{name}")
    for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID",
                "CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_CI",
                "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_TRAJECTORY_ID",
                "ORCA_ACP_DIRECT_MCP_AGENT", "S2O_CLUSTER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "th-live")

    src = tmp_path / "s.jsonl"
    src.write_text("\n".join([
        json.dumps({"type": "user", "sessionId": "sid-route", "message": {"role": "user", "content": "问题1"}}),
        json.dumps({"type": "assistant", "sessionId": "sid-route",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "答1"}]}}),
    ]), encoding="utf-8")
    vault = tmp_path / "v"; vault.mkdir()

    # 未提及时（默认 auto）：使用当前主智能体 harness（codex）
    assert main(["import", str(src), "--vault", str(vault), "--no-index"]) == 0
    assert used[-1] == ("codex", None)
    assert "codex · zh-CN · 由codex分群" in capsys.readouterr().out

    # 明确提及另一 harness（agy）并强制重分群：使用指定的 agy
    assert main(["import", str(src), "--vault", str(vault), "--cluster", "agy",
                 "--model", "fast", "--recluster", "--no-index"]) == 0
    assert used[-1] == ("agy", "fast")
    assert "agy · zh-CN · 由agy分群" in capsys.readouterr().out

    # 0 新步骤续写重导：即使本机没有任何 CLI harness，也直接复用旧分组且不报错，摘要显示 reused
    monkeypatch.setattr(clustermod.shutil, "which", lambda name: None)
    assert main(["import", str(src), "--vault", str(vault), "--no-index"]) == 0
    assert len(used) == 2
    reused_out = capsys.readouterr().out
    assert "没有新步骤，未调用模型" in reused_out
    assert "reused · zh-CN · 由agy分群" in reused_out


def test_two_stage_cluster_prompt_and_external_topics(tmp_path, monkeypatch, capsys):
    from s2o.cli import main

    # 禁用所有内置 CLI，证明两段式流程完全不依赖任何 CLI harness
    monkeypatch.setattr(clustermod.shutil, "which", lambda name: None)
    monkeypatch.setattr(clustermod, "_run_harness", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应调用内置 harness")))

    src = tmp_path / "s.jsonl"
    vault = tmp_path / "v"; vault.mkdir()

    def write(n):
        recs = []
        for i in range(1, n + 1):
            recs.append({"type": "user", "sessionId": "sid-ext", "message": {"role": "user", "content": f"需求{i}"}})
            recs.append({"type": "assistant", "sessionId": "sid-ext",
                         "message": {"role": "assistant", "content": [{"type": "text", "text": f"完成{i}"}]}})
        src.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs), encoding="utf-8")

    write(2)
    prompt_file = tmp_path / "prompt.txt"
    assert main(["cluster-prompt", str(src), "--vault", str(vault), "-o", str(prompt_file)]) == 0
    prompt_text = prompt_file.read_text(encoding="utf-8")
    assert '"n": 2' in prompt_text and "需求1" in prompt_text

    topics_file = tmp_path / "topics.json"
    topics_file.write_text(
        '```json\n{"title": "外部子代理标题", "topics": [{"name": "核心改造", "steps": [1, 2]}]}\n```',
        encoding="utf-8",
    )
    assert main(["import", str(src), "--vault", str(vault), "--topics", str(topics_file), "--slug", "ext-note", "--no-index"]) == 0
    assert "topics · zh-CN · 外部子代理标题" in capsys.readouterr().out

    # 无新步骤时 cluster-prompt 不输出 prompt 并给出提示
    assert main(["cluster-prompt", str(src), "--vault", str(vault)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "没有新步骤" in captured.err

    # 续写 1 步后，cluster-prompt 自动生成增量提示词，--topics 自动增量合并
    write(3)
    assert main(["cluster-prompt", str(src), "--vault", str(vault)]) == 0
    incr_prompt = capsys.readouterr().out
    assert "existing_topics" in incr_prompt and "核心改造" in incr_prompt and "需求3" in incr_prompt

    incr_topics = tmp_path / "incr.json"
    incr_topics.write_text('{"topics": [{"name": "补充测试", "steps": [3]}]}', encoding="utf-8")
    assert main(["import", str(src), "--vault", str(vault), "--topics", str(incr_topics), "--no-index"]) == 0
    out_msg = capsys.readouterr().out
    assert "按外部 --topics 合并 1 个新步骤" in out_msg

    md = (vault / "90-Meta" / "sessions" / "Other" / "Claude" / "ext-note" / "ext-note.md").read_text(encoding="utf-8")
    assert "# 外部子代理标题" in md and "核心改造" in md and "补充测试" in md

    # 无效 --topics JSON 返回退出码 2
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert main(["import", str(src), "--vault", str(vault), "--topics", str(bad), "--no-index"]) == 2


def test_internal_s2ocluster_sessions_are_skipped_and_cleaned(tmp_path, monkeypatch, capsys):
    from s2o import adapters
    from s2o.cli import main

    assert adapters.is_internal_cluster_workspace(r"C:\Users\Lenovo\AppData\Local\Temp\s2oclusterif8425a3")
    assert adapters.is_internal_cluster_workspace("file:///tmp/s2ocluster1234abcd")
    assert adapters.is_internal_cluster_workspace("C--Users-Lenovo-Temp-s2oclusterif8425a3")
    assert not adapters.is_internal_cluster_workspace(r"D:\mycode\toys\session-to-obsidian")

    # 1) Agy 残留的 s2ocluster* 临时 DB：load 标记 internal_cluster，import 与 cluster-prompt 均自动跳过
    conv_dir = tmp_path / ".gemini" / "antigravity-cli" / "conversations"
    conv_dir.mkdir(parents=True)
    monkeypatch.setattr(clustermod.Path, "home", classmethod(lambda cls: tmp_path))

    temp_db = conv_dir / "orphaned-temp.db"
    db = _agy_db(temp_db)
    db.execute("INSERT INTO trajectory_meta VALUES ('t-temp', 'c-temp', 1, 1)")
    db.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
    db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)",
               (_pb((1, _pb((1, "file:///C:/Temp/s2oclusterabcd1234"), (2, r"C:\Temp\s2oclusterabcd1234")))),))
    db.execute("INSERT INTO steps (idx, step_type, step_format, step_payload) VALUES (0, 14, 0, ?)",
               (_pb((19, _pb((2, "你是对话主题分群器")))),))
    db.commit()
    db.close()

    real_db = conv_dir / "real-user.db"
    db2 = _agy_db(real_db)
    db2.execute("INSERT INTO trajectory_meta VALUES ('t-real', 'c-real', 1, 1)")
    db2.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
    db2.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)",
                (_pb((1, _pb((1, "file:///D:/work/real-proj"), (2, r"D:\work\real-proj")))),))
    db2.commit()
    db2.close()

    _, agy_meta = agy.load(str(temp_db))
    assert agy_meta["internal_cluster"] is True and agy_meta["project"] == ""
    assert "c-temp" not in agy.lookup_projects(search_roots=[conv_dir])
    assert agy.lookup_projects(search_roots=[conv_dir])["c-real"] == "real-proj"

    vault = tmp_path / "vault"
    vault.mkdir()
    assert main(["import", str(temp_db), "--vault", str(vault), "--cluster", "time"]) == 0
    assert "跳过 s2o 内部分群临时会话" in capsys.readouterr().err
    assert not (vault / "90-Meta" / "sessions").exists()

    assert main(["cluster-prompt", str(temp_db)]) == 0
    cap = capsys.readouterr()
    assert cap.out == "" and "跳过 s2o 内部分群临时会话" in cap.err

    # 2) Claude 与 Codex 的 s2ocluster* 临时会话也会被自动跳过
    claude_tmp = tmp_path / "claude_tmp.jsonl"
    claude_tmp.write_text(json.dumps({
        "type": "user", "sessionId": "cl-tmp", "cwd": r"C:\Temp\s2ocluster9988aabb",
        "message": {"role": "user", "content": "分群输入"},
    }) + "\n", encoding="utf-8")
    assert main(["import", str(claude_tmp), "--vault", str(vault), "--cluster", "time"]) == 0
    assert "跳过 s2o 内部分群临时会话" in capsys.readouterr().err

    codex_tmp = tmp_path / "codex_tmp.jsonl"
    codex_tmp.write_text("\n".join([
        json.dumps({"type": "session_meta", "payload": {"id": "cx-tmp", "cwd": "/tmp/s2ocluster7766ccdd"}}),
        json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "分群输入"}}),
    ]) + "\n", encoding="utf-8")
    assert main(["import", str(codex_tmp), "--vault", str(vault), "--cluster", "time"]) == 0
    assert "跳过 s2o 内部分群临时会话" in capsys.readouterr().err
    assert not (vault / "90-Meta" / "sessions").exists()

    # 3) _cleanup_agy_conversation 在无 conversation_id 时按唯一 temp cwd 名精准清理，不误删正常 DB
    clustermod._cleanup_agy_conversation(None, tmp_cwd=r"C:\Temp\s2oclusterabcd1234")
    assert not temp_db.exists()
    assert real_db.exists()
