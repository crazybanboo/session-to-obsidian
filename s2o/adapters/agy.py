"""Google Antigravity CLI(agy)conversation store → Claude Code 格式 records。

`~/.gemini/antigravity-cli/conversations/<conversation-id>.db` 是一場對話的 SQLite:

- `trajectory_meta`:trajectory_id / cascade_id (conversation ID)。
- `steps`:idx、step_type、status、step_payload(protobuf)。

只解兩種 step(其餘是工具結果/書籤/系統訊息,筆記不需要):

- type 14 `USER_INPUT`   → payload field 19 `{2: text, 5: images{1: base64, 2: mime}}`
- type 15 `PLANNER_RESPONSE` → payload field 20
  `{1: text, 3: thinking, 7: tool calls{1: id, 2: name, 3: args_json}}`

時間戳在 payload field 5(CortexStepMetadata)的 field 1,
即 `google.protobuf.Timestamp {1: seconds, 2: nanos}`。
"""
from __future__ import annotations
import json
import os
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from contextlib import closing

from . import (
    _lookup_files, _record_project, is_internal_cluster_workspace,
    is_temp_workspace, resolve_project,
)

STEP_USER_INPUT = 14
STEP_PLANNER_RESPONSE = 15

# AGY 工具名 → 類 Claude 工具名(只影響筆記顯示)
_TOOL = {
    "run_command": "Bash", "read_file": "Read", "write_file": "Write",
    "edit_file": "Edit", "list_directory": "LS", "grep_search": "Grep",
    "search_web": "WebSearch", "read_url": "WebFetch",
    "ask_question": "AskUserQuestion", "update_steps": "TodoWrite",
    "manage_task": "TaskStop",
}


def _varint(buf: bytes, i: int):
    n = 0
    for shift in range(0, 70, 7):
        if i >= len(buf):
            raise ValueError("truncated varint")
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if b < 0x80:
            return n, i
    raise ValueError("varint too long")


def _fields(buf: bytes) -> dict[int, list]:
    """protobuf wire format → {field: [values]};只留 varint 與 length-delimited。"""
    out = defaultdict(list)
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        field, wt = key >> 3, key & 7
        if not field:
            raise ValueError("invalid protobuf field number")
        if wt == 0:
            val, i = _varint(buf, i)
        elif wt == 2:
            size, i = _varint(buf, i)
            val = buf[i:i + size]
            i += size
        elif wt == 1:
            val = buf[i:i + 8]
            i += 8
        elif wt == 5:
            val = buf[i:i + 4]
            i += 4
        else:
            raise ValueError(f"unsupported wire type {wt}")
        if i > len(buf):
            raise ValueError("truncated protobuf field")
        out[field].append(val)
    return out


def _sub(fields: dict, field: int) -> bytes | None:
    vals = fields.get(field) or []
    return vals[0] if vals and isinstance(vals[0], bytes) else None


def _str(fields: dict, field: int) -> str:
    val = _sub(fields, field)
    return val.decode("utf-8", "replace") if val is not None else ""


def _uint(fields: dict, field: int) -> int | None:
    vals = fields.get(field) or []
    return vals[0] if vals and isinstance(vals[0], int) else None


def _iso(fields: dict) -> str:
    """metadata field 1 → ISO-8601 UTC;缺欄位回空字串。"""
    stamp = _sub(fields, 1)
    if stamp is None:
        return ""
    tf = _fields(stamp)
    secs = _uint(tf, 1)
    if secs is None:
        return ""
    nanos = _uint(tf, 2) or 0
    try:
        dt = datetime.fromtimestamp(secs, tz=timezone.utc).replace(
            microsecond=nanos // 1000)
    except (OverflowError, OSError, ValueError):
        return ""
    return dt.isoformat().replace("+00:00", "Z")


def _args(raw: str) -> dict:
    try:
        val = json.loads(raw or "{}")
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def _toolname(name: str) -> str:
    return _TOOL.get((name or "").lower(), name or "Tool")


def _user_text(input_fields: dict) -> str:
    text = _str(input_fields, 2).strip()
    if text:
        return text
    for item in input_fields.get(3) or []:      # items[].text
        if isinstance(item, bytes):
            text = _str(_fields(item), 1).strip()
            if text:
                return text
    return _str(input_fields, 1).strip()


def _workspace_info(db) -> tuple[str, bool]:
    try:
        row = db.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'").fetchone()
        fields = _fields(row[0]) if row and isinstance(row[0], bytes) else {}
    except (sqlite3.Error, ValueError):
        return "", False
    workspaces = []
    for item in fields.get(1, []):
        if not isinstance(item, bytes):
            continue
        try:
            workspace = _fields(item)
            uri, root = _str(workspace, 1), _str(workspace, 2)
            if is_internal_cluster_workspace(uri) or is_internal_cluster_workspace(root):
                return "", True
            if is_temp_workspace(uri):
                continue
            git = _fields(_sub(workspace, 3) or b"")
        except ValueError:
            continue
        workspaces.append((bool(git or root), uri, root, git))
    for _, uri, root, git in sorted(workspaces, key=lambda item: not item[0]):
        project = (resolve_project(git_repo=_str(git, 2))
                   or resolve_project(git_repo=_str(git, 1))
                   or resolve_project(cwd=root, candidates=[uri]))
        if project:
            return project, False
    extra = [value.decode("utf-8", "replace")
             for value in fields.get(7, []) if isinstance(value, bytes)]
    if any(is_internal_cluster_workspace(value) for value in extra):
        return "", True
    return resolve_project(candidates=extra), False


def _workspace_project(db):
    return _workspace_info(db)[0]


def _meta_rows(db):
    return db.execute("select trajectory_id, cascade_id from trajectory_meta").fetchall()


def lookup_projects(search_roots=None) -> dict[str, str]:
    defaults = (Path.home() / ".gemini" / "antigravity-cli" / "conversations",) if search_roots is None else ()
    result = {}
    for path in _lookup_files(search_roots, defaults, "*.db"):
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                ids = {str(value) for row in _meta_rows(db) for value in row if value}
                project = _workspace_project(db)
        except (OSError, sqlite3.Error):
            continue
        if project:
            for sid in ids | {path.stem}:
                _record_project(result, project, sid, f"agy:{sid}")
    return {sid: project for sid, project in result.items() if project}


def load(src_path):
    """→ (records, meta)。session_id = conversation(cascade)id;date = 第一個步驟時間。"""
    source = Path(src_path).resolve()
    uri = source.as_uri() + "?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True)
        try:
            meta_rows = _meta_rows(db)
            project, internal_cluster = _workspace_info(db)
            rows = db.execute(
                "select idx, step_type, step_format, step_payload from steps "
                "where step_type in (?, ?) order by idx",
                (STEP_USER_INPUT, STEP_PLANNER_RESPONSE)).fetchall()
        finally:
            db.close()
    except sqlite3.Error as e:
        raise ValueError(f"不是 Antigravity CLI conversation DB：{e}") from e

    records = []
    date = ""
    for idx, step_type, step_format, payload in rows:
        if step_format != 0:
            raise ValueError(f"Antigravity CLI 步骤 {idx} 使用不支持的编码 step_format={step_format}")
        try:
            top = _fields(payload or b"")
            body = _sub(top, 19 if step_type == STEP_USER_INPUT else 20)
            if body is None:
                raise ValueError("缺少消息内容字段")
            body_fields = _fields(body)
            ts = _iso(_fields(_sub(top, 5) or b""))
        except (TypeError, ValueError) as e:
            raise ValueError(f"无法解码 Antigravity CLI 步骤 {idx}：{e}") from e
        if ts and not date:
            date = ts

        if step_type == STEP_USER_INPUT:
            ui = body_fields
            text = _user_text(ui)
            imgs = []
            for image in ui.get(5) or []:
                if not isinstance(image, bytes):
                    continue
                im = _fields(image)
                data = _str(im, 1)
                if data:
                    imgs.append({"type": "image", "source": {
                        "type": "base64", "media_type": _str(im, 2) or "image/png",
                        "data": data}})
            if not text and not imgs:
                continue
            blocks = [{"type": "text", "text": text or "[image]"}] + imgs
            records.append({"timestamp": ts, "message": {"role": "user", "content": blocks}})

        elif step_type == STEP_PLANNER_RESPONSE:
            planner = body_fields
            content = []
            text = _str(planner, 1)
            if text.strip():
                content.append({"type": "text", "text": text})
            for call in planner.get(7) or []:
                if not isinstance(call, bytes):
                    continue
                cf = _fields(call)
                name = _str(cf, 2)
                if not name:
                    continue
                inp = _args(_str(cf, 3))
                if "Path" in inp:
                    inp.setdefault("file_path", inp["Path"])
                content.append({"type": "tool_use", "name": _toolname(name), "input": inp})
            if content:
                records.append({"timestamp": ts,
                                "message": {"role": "assistant", "content": content}})

    sid = next((str(r[1]) for r in meta_rows if r and r[1]), "") or \
        next((str(r[0]) for r in meta_rows if r and r[0]), "") or \
        os.path.splitext(os.path.basename(src_path))[0]
    if not date:
        try:
            date = datetime.fromtimestamp(os.path.getmtime(src_path), tz=timezone.utc) \
                .isoformat().replace("+00:00", "Z")
        except OSError:
            date = ""
    artifact_dir = ""
    if source.parent.name == "conversations" and sid not in {".", ".."} and not any(
        char in sid for char in "/\\:\0"
    ):
        artifact_dir = str(source.parent.parent / "brain" / sid)
    return records, {"date": date, "title": "", "session_id": sid,
                     "project": project, "internal_cluster": internal_cluster,
                     "artifact_dir": artifact_dir}
