"""來源偵測 + 載入。回傳 (records[Claude格式], meta{date,title})。"""
from __future__ import annotations
import json
from . import agy, claude, codex, copilot


def detect(src_path) -> str:
    """依檔頭嗅來源:
    - SQLite(`SQLite format 3`)→ Antigravity CLI conversation .db
    - 首行有 kind 鍵 → Copilot append-log
    - 首行 type=session_meta → Codex rollout
    - 其餘 → Claude 原生
    整檔 pretty-printed JSON(VS Code version-3 chat 匯出)首行為 `{` 無法逐行解析,
    改讀整檔判斷是否為 Copilot session(有 requests[])。"""
    with open(src_path, "rb") as f:
        if f.read(16).startswith(b"SQLite format 3\x00"):
            return "agy"
    with open(src_path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                o = json.loads(line)
            except Exception:
                try:
                    with open(src_path, encoding="utf-8") as g:
                        obj = json.load(g)
                    if isinstance(obj, dict) and "requests" in obj:
                        return "copilot"
                except Exception:
                    pass
                return "claude"
            if not isinstance(o, dict):
                return "claude"
            if "kind" in o:
                return "copilot"
            if o.get("type") == "session_meta" and isinstance(o.get("payload"), dict):
                return "codex"
            return "claude"
    return "claude"


def load(src_path, source: str = "auto"):
    if source == "auto":
        source = detect(src_path)
    mod = {"claude": claude, "copilot": copilot, "codex": codex, "agy": agy}.get(source)
    if mod is None:
        raise ValueError(f"未知来源：{source}（支持 claude / copilot / codex / agy / auto）")
    records, meta = mod.load(src_path)
    meta["source"] = source
    return records, meta
