"""jsonl(Claude Code 格式)→ 結構化步驟。無 LLM。

一個「步驟」= 一次使用者提問 + 其後助手的完整敘述 + 用到的工具/檔案/截圖。
抽圖只存原始 bytes 在 Step 上,實際寫檔交給 render(解耦輸出)。
"""
from __future__ import annotations
import json
import re
from dataclasses import dataclass, field

from .artifacts import relevant_event

NOISE = re.compile(
    r"<(system-reminder|ide_opened_file|ide_selection|command-name|command-message"
    r"|command-args|local-command-stdout|local-command-stderr|local-command-caveat"
    r"|task-notification)[\s\S]*?</\1>",
    re.I,
)


def clean(t: str) -> str:
    return NOISE.sub("", t or "").strip()


def blocks(c):
    if isinstance(c, list):
        return c
    if isinstance(c, str):
        return [{"type": "text", "text": c}]
    return []


def oneline(t: str) -> str:
    return re.sub(r"\s+", " ", t).strip()


def epoch(ts: str):
    try:
        from datetime import datetime
        return datetime.fromisoformat((ts or "").replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


@dataclass
class Step:
    intent: str
    asst: list = field(default_factory=list)      # 助手文字片段
    tools: list = field(default_factory=list)
    files: set = field(default_factory=set)
    imgs: list = field(default_factory=list)       # [{"ext":, "data": bytes, "origin": "user"|"tool"}]
    ts: float | None = None
    artifact_events: list = field(default_factory=list)

    @property
    def prose(self) -> str:
        return "\n\n".join(self.asst).strip()

    @property
    def excerpt(self) -> str:
        return oneline(self.prose)[:300]


def parse_records(records, *, with_images: bool = False,
                  with_artifacts: bool = True) -> list[Step]:
    """records = 可疊代的 Claude 格式訊息(dict,含 message.role/content、timestamp)。"""
    steps: list[Step] = []
    cur: Step | None = None
    seen_tool_imgs: set = set()   # 同一張截圖常被 Read 好幾次,只留一份
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if rec.get("isMeta") or rec.get("isSidechain"):   # 跳過 hook/sub-agent 側鏈/meta 記錄
            continue
        msg = rec.get("message") or {}
        role = msg.get("role") or rec.get("type")
        bs = blocks(msg.get("content"))
        if role == "user":
            text = " ".join(
                clean(b.get("text", ""))
                for b in bs
                if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            imgs_here = [b for b in bs if isinstance(b, dict) and b.get("type") == "image"]
            # agent 看過的圖(Read 打開的截圖檔、瀏覽器截圖)包在 tool_result 裡,不在第一層
            tool_imgs = [x for b in bs
                         if isinstance(b, dict) and b.get("type") == "tool_result"
                         and isinstance(b.get("content"), list)
                         for x in b["content"] if isinstance(x, dict) and x.get("type") == "image"]
            if text:
                cur = Step(intent=text, ts=epoch(rec.get("timestamp", "")))
                steps.append(cur)
            if cur is not None and with_images:
                import base64
                import hashlib
                for origin, group in (("user", imgs_here), ("tool", tool_imgs)):
                    for im in group:
                        src = im.get("source") or {}
                        data = src.get("data")
                        if not data:
                            continue
                        ext = src.get("media_type", "image/png").split("/")[-1].replace("jpeg", "jpg")
                        try:
                            raw = base64.b64decode(data)
                        except Exception:
                            continue
                        if origin == "tool":
                            h = hashlib.sha1(raw).hexdigest()
                            if h in seen_tool_imgs:
                                continue
                            seen_tool_imgs.add(h)
                        cur.imgs.append({"ext": ext, "data": raw, "origin": origin})
        elif role == "assistant" and cur is not None:
            for b in bs:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    t = clean(b.get("text", ""))
                    if t:
                        cur.asst.append(t)
                elif b.get("type") == "tool_use":
                    name = b.get("name", "?")
                    cur.tools.append(name)
                    inp = b.get("input")
                    if not isinstance(inp, dict):
                        continue
                    fp = inp.get("file_path") or inp.get("path") or inp.get("notebook_path")
                    if isinstance(fp, str) and fp:
                        cur.files.add(fp)
                    else:
                        fp = ""
                    metadata = inp.get("ArtifactMetadata")
                    if with_artifacts and relevant_event(name, fp, metadata):
                        content = next((inp[key] for key in ("Content", "content", "plan")
                                        if isinstance(inp.get(key), str)), None)
                        cur.artifact_events.append({"tool": name, "path": fp,
                                                    "artifact_meta": metadata, "content": content})
    return steps


def session_id(records) -> str:
    """Claude 原生 record 帶 sessionId(每筆都同一個);用來做穩定去重 key。"""
    for rec in records:
        if isinstance(rec, dict) and rec.get("sessionId"):
            return str(rec["sessionId"])
    return ""


def read_jsonl(path) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


def dump_intents(steps: list[Step]) -> list[dict]:
    """給分群 agent 的精簡輸入:提問 + 該步檔名(basename)+ 助手首句 gist。
    純提問在 context-dependent 步驟(「這是連結」)會誤判 → files/gist 是便宜的消歧訊號。"""
    import os
    out = []
    for i, s in enumerate(steps):
        files = sorted({os.path.basename(f) for f in s.files})[:6]
        gist = oneline(s.prose)[:160]
        # intent 也要截:整段貼上的長 prompt(例如另一場的步驟清單)不截會壓過其他訊號,
        # 分群模型會直接照抄裡面的標籤當主題名。300 字對正常追問綽綽有餘。
        d = {"i": i + 1, "intent": oneline(s.intent)[:300]}
        if files:
            d["files"] = files
        if gist:
            d["gist"] = gist
        out.append(d)
    return out
