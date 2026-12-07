"""s2o 單元測試 — 釘住得來不易的邏輯(分群契約 / fence / copilot replay / slug)。
跑法:pip install pytest && pytest
"""
import base64
import json
import sqlite3
import sys
from pathlib import Path

from s2o.parse import Step, clean, parse_records, dump_intents
from s2o.render import demote_headings, escape_html_tags, render, step_heading
from s2o.slugs import title_slug, session_slug
from s2o.cluster import normalize, _extract_json, ClusterError
from s2o.adapters import agy, codex, copilot, detect
from s2o.index import build_index
from s2o.cli import _under, _read_origin
import pytest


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

    notes = {_read_origin(note): note for note in vault.glob("90-Meta/sessions/*/*/*.md")}
    assert set(notes) == {"conv-1", "codex:conv-1", "agy:conv-1"}
    assert {key: path.parent.parent.name for key, path in notes.items()} == {
        "conv-1": "Claude", "codex:conv-1": "Codex", "agy:conv-1": "Agy",
    }
    old_codex = notes["codex:conv-1"]
    old_codex.write_text(old_codex.read_text(encoding="utf-8").replace(
        'originSessionId: "codex:conv-1"', 'originSessionId: "conv-1"'), encoding="utf-8")
    assert main(["import", str(codex_file), *args, "--source", "codex"]) == 0
    assert {_read_origin(note): note for note in vault.glob("90-Meta/sessions/*/*/*.md")} == notes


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
        folder = sessions / agent / slug
        link = f"_attachments/sessions/{agent}/{slug}/shot_000.png"
        assert (tmp_path / link).read_bytes() == b"image"
        assert f"![[{link}]]" in (folder / f"{slug}.md").read_text(encoding="utf-8")
        canvas = json.loads((folder / f"{slug}.canvas").read_text(encoding="utf-8"))
        assert [node["file"] for node in canvas["nodes"] if node["type"] == "file"] == [link]
    index = (sessions / "INDEX.md").read_text(encoding="utf-8")
    for _, agent, slug in agents:
        assert f"## {agent}\n\n### Other" in index
        assert f"[[{agent}/{slug}/{slug}|" in index


def _write_session_note(folder, metadata, body=""):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{folder.name}.md"
    path.write_text(f"---\n{metadata}\n---\n# {folder.name}\n{body}", encoding="utf-8")
    return path


def test_index_groups_agent_month_and_disambiguates_same_slug(tmp_path):
    from s2o.index import iter_session_mds

    sessions = tmp_path / "sessions [notes]"
    claude = _write_session_note(sessions / "Claude" / "shared", 'originSessionId: "x"\nsource: CLAUDE')
    codex = _write_session_note(sessions / "Codex" / "shared", "originSessionId: opaque")
    early = _write_session_note(sessions / "2026-06-agy-early", "originSessionId: old")
    _write_session_note(sessions / "2026-12-agy-late", "originSessionId: agy:late")
    _write_session_note(sessions / "unknown", "originSessionId: legacy")
    _write_session_note(sessions / ".hidden", "originSessionId: hidden")
    _write_session_note(sessions / "ordinary", "source: claude", "originSessionId: outside frontmatter")
    found = iter_session_mds(sessions)
    assert found[:2] == [(str(claude), "Claude"), (str(codex), "Codex")]
    assert (str(early), None) in found
    assert build_index(sessions)["sessions"] == 5
    index = (sessions / "INDEX.md").read_text(encoding="utf-8")
    headings = [line for line in index.splitlines() if line.startswith("##")]
    assert headings == ["## Agy", "### 2026-06", "### 2026-12", "## Claude", "### 其他",
                        "## Codex", "### 其他", "## Other", "### 其他"]
    assert "[[Claude/shared/shared|shared]]" in index
    assert "[[Codex/shared/shared|shared]]" in index
    assert "[[2026-06-agy-early|2026-06-agy-early]]" in index
    assert "ordinary" not in index and "hidden" not in index


def test_migrate_previews_and_moves_notes_and_attachments(tmp_path, capsys):
    from s2o.cli import main

    sessions = tmp_path / "sessions [notes]"
    attachments = tmp_path / "assets" / "images"
    slug = "codex-legacy"
    old_link = f"assets/images/{slug}/a.png"
    new_link = f"assets/images/Codex/{slug}/a.png"
    note = _write_session_note(sessions / slug, "originSessionId: codex:1",
                               f"![[{old_link}]]\n[[{old_link}]]")
    canvas = note.with_suffix(".canvas")
    canvas.write_text(json.dumps({"nodes": [{"type": "file", "file": old_link},
                                           {"type": "text", "file": old_link}]}), encoding="utf-8")
    (attachments / slug).mkdir(parents=True)
    (attachments / slug / "a.png").write_bytes(b"image")
    missing = _write_session_note(sessions / "agy-missing", "originSessionId: agy:2",
                                  "![[assets/images/agy-missing/a.png]]")
    existing = _write_session_note(sessions / "Claude" / "clash", "originSessionId: existing")
    clash = _write_session_note(sessions / "clash", "originSessionId: clash\nsource: claude")
    att_clash = _write_session_note(sessions / "att-clash", "originSessionId: codex:3")
    (attachments / "att-clash").mkdir()
    (attachments / "Codex" / "att-clash").mkdir(parents=True)
    unknown = _write_session_note(sessions / "unknown", "originSessionId: unknown")
    ordinary = _write_session_note(sessions / "ordinary", "source: agy")
    index = sessions / "INDEX.md"
    index.write_text("original index", encoding="utf-8")
    args = ["migrate", "--vault", str(tmp_path), "--subdir", sessions.name,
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
    imported = sessions / "Codex" / slug / note.name
    assert f"![[{new_link}]]\n[[{old_link}]]" in imported.read_text(encoding="utf-8")
    data = json.loads(imported.with_suffix(".canvas").read_text(encoding="utf-8"))
    assert [node["file"] for node in data["nodes"]] == [new_link, old_link]
    moved_missing = sessions / "Agy" / missing.parent.name / missing.name
    assert moved_missing.read_bytes() == before[missing.relative_to(tmp_path)]
    for untouched in (existing, clash, att_clash, unknown, ordinary):
        assert untouched.read_bytes() == before[untouched.relative_to(tmp_path)]
    assert (attachments / "att-clash").is_dir()
    assert "## Codex" in index.read_text(encoding="utf-8")

    _write_session_note(sessions / "claude-new", "originSessionId: new")
    saved_index = index.read_bytes()
    assert main([*args, "--no-index"]) == 0
    assert (sessions / "Claude" / "claude-new").is_dir()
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
    assert main(["migrate", *vault, "--no-index"]) == 0
    assert "跳过 1 场 · 冲突 1 场" in capsys.readouterr().out
    assert legacy.exists()
    assert main(["import", str(source), *vault, "--cluster", "time"]) == 0
    assert not legacy.exists()
    assert (sessions / "Codex" / slug / f"{slug}.md").is_file()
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
    (sessions / "Claude").write_bytes(b"block")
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
    note = tmp_path / "90-Meta" / "sessions" / "Claude" / "existing" / "existing.md"
    note.write_bytes(note.read_bytes() + b"\nPrevious note")
    original = note.read_bytes()
    image = tmp_path / "_attachments" / "sessions" / "Claude" / "existing" / "keep.png"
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
    args = ["migrate", "--vault", str(tmp_path), "--subdir", "sessions",
            "--attachments", r"assets\images", "--no-index"]
    assert main(args) == 1
    error = capsys.readouterr().err
    assert "agy-missing：缺少本地附件" in error
    assert "Canvas JSON 无效" in error and "Canvas nodes 必须" in error
    assert all(path.exists() for path in bad_notes)
    moved = sessions / "Claude" / "claude-demo" / note.name
    new_link = "assets/images/Claude/claude-demo/shot.png"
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
    assert main(["migrate", "--vault", str(tmp_path), "--subdir", "sessions", "--no-index"]) == 0
    assert "缺少本地附件" not in capsys.readouterr().err
    moved = sessions / "Claude"
    assert (moved / "claude-code" / ignored.name).read_bytes() == original
    assert (moved / "claude-live" / live.name).read_text(encoding="utf-8").endswith(
        protected(old_link) + "\n![[_attachments/sessions/Claude/claude-live/shot.png]]"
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
    assert main(["migrate", *args]) == 1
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
    exported, = (sessions / "Claude").glob("*/*.md")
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
    out = tmp_path / "90-Meta" / "sessions" / "Claude" / "demo"
    attachment = tmp_path / "_attachments" / "sessions" / "Claude" / "demo"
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
    args = ["migrate", "--vault", str(tmp_path), "--subdir", "sessions"]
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
    assert not (sessions / "Claude").exists()
    assert not (sessions / "INDEX.md").exists()
    assert not (image.parent.parent / "Claude").exists()

    assert main(args) == 0
    moved = sessions / "Claude" / slug
    new_link = f"_attachments/sessions/Claude/{slug}/shot.png"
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
    assert main(["migrate", *args]) == 0
    assert unclosed.exists()
    assert (sessions / "Copilot" / "copilot-old" / flat.name).is_file()


def test_legacy_folder_with_ordinary_nested_markdown_can_migrate(tmp_path):
    from s2o.cli import main

    sessions = tmp_path / "sessions"
    old = _write_session_note(sessions / "agy-legacy", "originSessionId: agy:legacy")
    nested = old.parent / "notes"
    nested.mkdir()
    (nested / "ordinary.md").write_text("# Ordinary", encoding="utf-8")
    assert main(["migrate", "--vault", str(tmp_path), "--subdir", "sessions"]) == 0
    assert (sessions / "Agy" / old.parent.name / "notes" / "ordinary.md").is_file()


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
    assert main(["migrate", *args]) == 1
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
    redirected = sessions / "Claude"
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
    assert main(["migrate", *args, "--no-index"]) == 1
    assert main(["index", "--vault", str(vault), "--subdir", "sessions/Claude"]) == 1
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
    sessions = vault / "90-Meta" / "sessions" / "Claude"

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
    monkeypatch.setattr(clustermod, "_run_claude", boom)
    prev = {"title": "T", "n": 2, "topics": [{"name": "甲", "steps": [1, 2]}]}
    out, n_new = clustermod.cluster_incremental(_steps("q1", "q2"), prev, lang="zh-TW")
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
    out, n_new = clustermod.cluster_incremental(_steps("q1", "q2", "q3", "q4", "q5"), prev, lang="zh-TW")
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
            "--no-index", "--lang", "zh-TW", "--slug", "固定名"]
    write(2); assert main(base) == 0
    sessions = vault / "90-Meta" / "sessions"
    folder = sessions / "Claude" / "固定名"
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
