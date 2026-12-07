"""s2o 單元測試 — 釘住得來不易的邏輯(分群契約 / fence / copilot replay / slug)。
跑法:pip install pytest && pytest
"""
import base64
import json
import sqlite3
import sys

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

    notes = {_read_origin(note): note for note in vault.glob("90-Meta/sessions/*/*.md")}
    assert set(notes) == {"conv-1", "codex:conv-1", "agy:conv-1"}
    old_codex = notes["codex:conv-1"]
    old_codex.write_text(old_codex.read_text(encoding="utf-8").replace(
        'originSessionId: "codex:conv-1"', 'originSessionId: "conv-1"'), encoding="utf-8")
    assert main(["import", str(codex_file), *args, "--source", "codex"]) == 0
    assert {_read_origin(note): note for note in vault.glob("90-Meta/sessions/*/*.md")} == notes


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
    sessions = vault / "90-Meta" / "sessions"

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


def test_cli_reimport_keeps_topics_and_only_clusters_new_steps(tmp_path, monkeypatch):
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
    write(3); assert main(base) == 0          # 續寫 1 步
    assert main(base) == 0                    # 沒有新步驟
    assert calls == ["full", "incr"]          # 第三次完全沒呼叫模型
    md = (vault / "90-Meta" / "sessions" / "固定名" / "固定名.md").read_text(encoding="utf-8")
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
