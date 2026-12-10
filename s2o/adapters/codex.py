"""OpenAI Codex CLI session rollout(jsonl)→ Claude Code 格式 records。

`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`,每行 `{timestamp, type, payload}`:

- `session_meta`:session id / 起始時間。
- `response_item`:真正的模型對話。`message`(user/assistant/developer)、
  `function_call` / `custom_tool_call`(工具呼叫)、`*_output`(工具結果)、`reasoning`。
- `event_msg`:可见的用户和助手消息，可能与 `response_item` 重复。

使用者訊息裡混有 harness 注入的環境資訊(`<environment_context>`、AGENTS.md…
以 user 角色寫入),要濾掉,否則會被當成一步提問。
"""
from __future__ import annotations
import json
import os
import re
from itertools import islice
from pathlib import Path

from . import _lookup_files, _record_project, is_internal_cluster_workspace, resolve_project
from ..artifacts import path_key, scratch_dirs_in
from ..parse import read_jsonl

# Codex 以 user 角色注入的系統內容(不是使用者真的打的字)
_INJECTED = (
    "<environment_context>",
    "<user_instructions>",
    "<collaboration_mode>",
    "<skills_instructions>",
    "<skill>",
    "<permissions instructions>",
    "<recommended_plugins>",
    "<multi_agent",
    "<subagent_notification>",
    "<task>",
    "# AGENTS.md",
)

# Codex 工具名 → 類 Claude 工具名(只影響筆記顯示)
_TOOL = {
    "exec": "Bash", "shell": "Bash", "shell_command": "Bash",
    "container.exec": "Bash", "local_shell": "Bash",
    "apply_patch": "Edit", "edit_file": "Edit", "write_file": "Write",
    "read_file": "Read", "list_directory": "LS", "list_dir": "LS",
    "grep": "Grep", "search": "Grep", "web_search": "WebSearch",
}
_IMAGE_TAG = re.compile(r"</?image\b[^>]*>", re.I)
_DATA_URL = re.compile(r"^data:([^;,]+);base64,(.*)$", re.S)
_TURN_BOUNDARY = {"task_started", "turn_started", "task_complete", "turn_complete", "turn_aborted"}


def _toolname(name: str) -> str:
    return _TOOL.get((name or "").lower(), name or "Tool")


def _args(raw):
    """function_call.arguments 是 JSON 字串;custom_tool_call.input 可能是 JS 字串。"""
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str):
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def _image_block(block) -> dict | None:
    url = block.get("image_url")
    m = _DATA_URL.match(url) if isinstance(url, str) else None
    if not m:
        return None
    return {"type": "image", "source": {"type": "base64",
                                        "media_type": m.group(1), "data": m.group(2)}}


def _message(kind, payload):
    """Return role, text, inline images, and the message's representation."""
    if kind == "event_msg":
        event_type = payload.get("type")
        if event_type in ("user_message", "agent_message"):
            role = "user" if event_type == "user_message" else "assistant"
            text = payload.get("message")
            if not isinstance(text, str) or not text.strip():
                text = "[image]" if payload.get("images") or payload.get("local_images") else ""
            return role, text.strip(), [], "event"
        if event_type != "item_completed":
            return None
        item = payload.get("item") or {}
        if not isinstance(item, dict):
            return None
        role = {"UserMessage": "user", "AgentMessage": "assistant"}.get(item.get("type"))
        if role is None:
            return None
        content = item.get("content") or []
        text = _text(content, ("text", "Text"))
        if not text and role == "user" and any(
            isinstance(block, dict) and block.get("type") in ("image", "local_image")
            for block in content
        ):
            text = "[image]"
        return role, text, [], "item"

    if kind != "response_item" or payload.get("type") != "message":
        return None
    role = payload.get("role")
    if role not in ("user", "assistant"):
        return None
    content = payload.get("content") or []
    if role == "assistant":
        return role, _text(content, ("output_text",)), [], "response"
    image_blocks = [block for block in content
                    if isinstance(block, dict) and block.get("type") == "input_image"]
    text = _text(content, ("input_text",))
    if image_blocks:
        text = _IMAGE_TAG.sub("", text).strip()
    images = [image for block in image_blocks if (image := _image_block(block))]
    return role, text or ("[image]" if image_blocks else ""), images, "response"


def _text(content, types):
    return "\n".join(
        block["text"] for block in content
        if isinstance(block, dict) and block.get("type") in types
        and isinstance(block.get("text"), str)
    ).strip()


def _record(role, blocks, timestamp):
    return {"timestamp": timestamp, "message": {"role": role, "content": blocks}}


def _workspace(payload):
    git = payload.get("git")
    roots = payload.get("runtime_workspace_roots")
    cwd = payload.get("cwd")
    project = resolve_project(git_repo=git.get("repository_url") if isinstance(git, dict) else None,
                              cwd=cwd, candidates=roots if isinstance(roots, list) else None)
    return cwd or "", project


def lookup_projects(search_roots=None) -> dict[str, str]:
    defaults = ()
    if search_roots is None:
        configured = os.environ.get("CODEX_HOME")
        home = Path(configured).expanduser() if configured else Path.home() / ".codex"
        defaults = (home / "sessions", home / "archived_sessions")
    result = {}
    for path in _lookup_files(search_roots, defaults, "**/rollout-*.jsonl"):
        try:
            with path.open(encoding="utf-8") as stream:
                for line in islice(stream, 50):
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(record, dict) or record.get("type") != "session_meta":
                        continue
                    payload = record.get("payload")
                    if isinstance(payload, dict):
                        _, project = _workspace(payload)
                        if project:
                            sid = payload.get("id") or payload.get("session_id") or path.stem
                            _record_project(result, project, str(sid), f"codex:{sid}", path.stem)
                    break
        except (OSError, UnicodeError):
            continue
    return {sid: project for sid, project in result.items() if project}


def load(src_path):
    """→ (records, meta)。meta.date = session_meta 起始時間;session_id = Codex session id。"""
    records = []
    date = sid = cwd = project = ""
    scratch_dirs = {}
    pending = None

    def flush():
        nonlocal pending
        if pending is not None:
            role, text, images, timestamp, origins = pending
            if role != "user" or origins != {"response"} or not text.startswith(_INJECTED):
                records.append(_record(role, [{"type": "text", "text": text}, *images], timestamp))
            pending = None

    for rec in read_jsonl(src_path):
        if not isinstance(rec, dict):
            continue
        typ = rec.get("type")
        q = rec.get("payload") or {}
        if not isinstance(q, dict):
            continue
        ts = rec.get("timestamp") or ""
        qt = q.get("type")
        if not isinstance(qt, str):
            qt = ""
        if (typ == "session_meta" or typ == "response_item"
                and (qt in {"function_call", "custom_tool_call", "custom_tool_call_output"}
                     or qt == "message" and q.get("role") == "assistant")):
            # Decode structured arguments before scanning them, particularly Windows paths.
            raw = q.get("arguments") if qt == "function_call" else q.get("input")
            for directory in scratch_dirs_in(_args(raw) or q):
                scratch_dirs.setdefault(path_key(directory), directory)
        if typ == "session_meta":
            sid = sid or str(q.get("id") or q.get("session_id") or "")
            date = date or q.get("timestamp") or ts
            workspace, resolved = _workspace(q)
            cwd, project = cwd or workspace, project or resolved
            continue
        message = _message(typ, q)
        if message:
            role, text, images, origin = message
            if not text:
                continue
            # Codex can persist a visible message both as an event and as a model item.
            # Match adjacent copies from distinct representations within one turn.
            if pending is not None:
                old_role, old_text, old_images, old_ts, origins = pending
                if role == old_role and text == old_text and origin not in origins:
                    timestamp = (ts or old_ts) if origin != "response" else (old_ts or ts)
                    pending = (role, text, images or old_images, timestamp, origins | {origin})
                    continue
            flush()
            pending = (role, text, images, ts, {origin})
        elif typ == "event_msg" and qt in _TURN_BOUNDARY:
            flush()
        elif typ == "response_item" and qt in ("function_call", "custom_tool_call"):
            flush()
            name = q.get("name") or "Tool"
            inp = _args(q.get("arguments") if qt == "function_call" else q.get("input"))
            if "Path" in inp:
                inp.setdefault("file_path", inp["Path"])
            records.append(_record("assistant", [
                {"type": "tool_use", "name": _toolname(name), "input": inp}], ts))
    flush()
    if not sid:
        sid = os.path.splitext(os.path.basename(src_path))[0]
    first_user = next((r["message"]["content"][0]["text"] for r in records
                       if r["message"]["role"] == "user"), "")
    internal = is_internal_cluster_workspace(cwd)
    return records, {"date": date, "title": first_user[:50].strip(), "session_id": sid,
                     "cwd": cwd, "project": "" if internal else project,
                     "internal_cluster": internal,
                     "scratch_dirs": list(scratch_dirs.values())}
