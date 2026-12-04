"""s2o 單元測試 — 釘住得來不易的邏輯(分群契約 / fence / copilot replay / slug)。
跑法:pip install pytest && pytest
"""
import json

from s2o.parse import Step, clean, parse_records, dump_intents
from s2o.render import demote_headings, render
from s2o.slugs import title_slug, session_slug
from s2o.cluster import normalize, _extract_json, ClusterError
from s2o.adapters import copilot, detect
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
