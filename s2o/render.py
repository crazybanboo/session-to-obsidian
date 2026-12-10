"""steps + 分群結果 → Obsidian:依主題分區的 .md(頂部 TOC)+ 主題分組彩色 Canvas + 截圖。

硬規則(得來不易,勿動):
- 助手敘述裡的 ATX 標題會污染 Obsidian Outline → demote 成粗體(fence 內的 `# 註解` 保留)。
- Copilot 抓的 code block 常被工具呼叫打斷、缺收尾 ``` → 每步 fence 強制配對,免 Obsidian 全域 parity 錯亂吞後文。
- 裸寫的未閉合 HTML 類標籤(如 `<msg>`、`<n>`、`<proposed_plan>`)會讓 Obsidian Live Preview 誤判為未閉合 HTML 區塊而吞掉後續所有標題/格式 → code span/fence 與 autolink 之外的不安全標籤一律轉義為 `\\<...>`。
"""
from __future__ import annotations
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from . import i18n, index
from .artifacts import MANIFEST_NAME, Artifact, link_target, manifest_bytes, path_key, safe_saved_name
from .parse import Step, oneline

PCOLORS = ["1", "2", "3", "4", "5", "6"]  # 紅橙黃綠青紫,循環
GX, STEPW, IMGW = 40, 460, 300
_PHASE_RE = re.compile(r"^(第 ?\d+ ?段|Phase \d+)")

_AUTOLINK_RE = re.compile(
    r"<(?:(?:https?|ftp|ftps|file|ws|wss|ssh|git|obsidian)://[^\s<>]+|"
    r"mailto:[^\s<>]+|"
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)>",
    re.I,
)
_CLOSE_TAG_RE = re.compile(r"</([A-Za-z][A-Za-z0-9_.:-]*)\s*>")
_OPEN_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9_.:-]*)(?:\s[^<>]*?)?(/?)>")
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\n")
_ARTIFACT_TOKEN = re.compile(r"\\.|[\x60\[]|<!--|(?m:^[ \t]{0,3}::orca-visual\{)")
_VISUAL_LINE = re.compile(r"[ \t]{0,3}::orca-visual\{([^\r\n]*)\}[ \t]*(?=\r?$)", re.M)
_VISUAL_ATTRIBUTE = re.compile(r"""(\w+)=(?:"((?:\\["\\]|[^"])*)"|'([^']*)')""")
_LINK_LABEL_TOKEN = re.compile(r"\\.|[\x60\[\]]")
_LINK_TITLE_END = re.compile(r"""\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\([^()]*\))\s*\)""")
_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_QUOTE_PREFIX = re.compile(r"^[ \t]{0,3}>[ \t]?")
_LIST_PREFIX = re.compile(r"^[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]{1,4}")

_SAFE_VOID_TAGS = frozenset({"br", "hr", "wbr", "img"})
_SAFE_PAIRED_TAGS = frozenset({
    "details", "summary", "kbd", "sub", "sup", "mark", "u", "s", "del", "ins",
    "small", "strong", "em", "b", "i", "code", "pre", "span", "div", "p", "a",
    "table", "thead", "tbody", "tr", "th", "td", "ul", "ol", "li", "blockquote",
    "center", "figure", "figcaption",
})


def _fence_transition(ln: str, fence: tuple[str, int] | None) -> tuple[tuple[str, int] | None, bool]:
    """判斷單行是否開啟或關閉 CommonMark fenced code block。回傳 (新狀態, 本行是否為圍欄行)。"""
    m = _FENCE_OPEN_RE.match(ln)
    if not m:
        return fence, False
    seq, rest = m.group(1), m.group(2)
    ch, length = seq[0], len(seq)
    if fence is None:
        if ch == "`" and "`" in rest:   # 反引號圍欄的 info string 不可含反引號(其實是行內 code span)
            return None, False
        return (ch, length), True
    if ch == fence[0] and length >= fence[1] and not rest.strip():
        return None, True
    return fence, False


def _find_code_span_end(t: str, start: int, ticks: int, limit: int) -> int | None:
    """在 [start, limit) 內尋找剛好 ticks 個反引號的閉合處(不跨空行)。"""
    bm = _BLANK_LINE_RE.search(t, start, limit)
    end_bound = bm.start() if bm else limit
    i = start
    while i < end_bound:
        if t[i] == "`":
            j = i
            while j < end_bound and t[j] == "`":
                j += 1
            if j - i == ticks:
                return j
            i = j
        else:
            i += 1
    return None


def _strip_container(line, container):
    for part in container:
        if part is None:
            if not (quote_prefix := _QUOTE_PREFIX.match(line)):
                return None
            line = line[quote_prefix.end():]
        elif line.startswith(" " * part) or not line.strip():
            line = line[part:]
        else:
            return None
    return line


def _fence_lines(lines):
    """Track fenced code inside block quotes and list items."""
    fence, container, list_container = None, (), ()
    block_comment = False
    for ln in lines:
        line = ln.rstrip("\r\n").expandtabs(4)
        candidate = _strip_container(line, container) if fence else None
        if candidate is None:
            fence = None
            candidate = _strip_container(line, list_container)
            if candidate is None:
                list_container = ()
                candidate = line
            container = list_container
            while True:
                if prefix := _QUOTE_PREFIX.match(candidate):
                    container += (None,)
                elif prefix := _LIST_PREFIX.match(candidate):
                    container += (prefix.end(),)
                    list_container = container
                else:
                    break
                candidate = candidate[prefix.end():]
            if block_comment or candidate.lstrip().startswith("<!--"):
                block_comment = "-->" not in candidate
                yield ln, False, None
                continue
        nxt_fence, marker = _fence_transition(candidate, fence)
        yield ln, marker or fence is not None, nxt_fence if not container else None
        fence = nxt_fence


def _prose_segments(t: str):
    """Yield spans of text outside fenced code blocks."""
    pos = 0
    seg_start: int | None = None
    for ln, is_code, _ in _fence_lines(t.splitlines(keepends=True)):
        if is_code:
            if seg_start is not None:
                yield seg_start, pos
                seg_start = None
        elif seg_start is None:
            seg_start = pos
        pos += len(ln)
    if seg_start is not None:
        yield seg_start, pos


def _link_destination(t, start, limit):
    """Return the destination span and path of an inline Markdown link."""
    end_line = t.find("\n", start, limit)
    if end_line != -1:
        limit = end_line
    depth, start = 1, start + 1
    while token := _LINK_LABEL_TOKEN.search(t, start, limit):
        start = token.end()
        if token[0] == "[":
            depth += 1
        elif token[0] == "]":
            depth -= 1
            if depth == 0:
                break
        elif token[0] == "\x60":
            while start < limit and t[start] == "\x60":
                start += 1
            closing = _find_code_span_end(t, start, start - token.start(), limit)
            if closing is not None:
                start = closing
    if depth or start >= limit or t[start] != "(":
        return None
    start += 1
    while start < limit and t[start] in " \t":
        start += 1
    if start == limit:
        return None
    if t[start] == "<":
        end = t.find(">", start + 1, limit)
        if end != -1 and (_LINK_TITLE_END.match(t, end + 1, limit)
                          or re.match(r"\s*\)", t[end + 1:limit])):
            return start, end + 1, t[start + 1:end]
        return None
    depth = 0
    for end in range(start, limit):
        if not depth and t[end] in " \t" and _LINK_TITLE_END.match(t, end, limit):
            return start, end, t[start:end]
        if t[end] == "(":
            depth += 1
        elif t[end] == ")":
            if depth == 0:
                destination = t[start:end].rstrip()
                return start, start + len(destination), destination
            depth -= 1
    return None


def artifact_references(t: str):
    """Yield (start, end, target, directive title) for active artifact references."""
    if "[" not in t and "::orca-visual" not in t:
        return
    comment_end = 0
    for start, limit in _prose_segments(t):
        start = max(start, comment_end)
        while token := _ARTIFACT_TOKEN.search(t, start, limit):
            start = token.end()
            if token[0] == "\x60":
                while start < limit and t[start] == "\x60":
                    start += 1
                closing = _find_code_span_end(t, start, start - token.start(), limit)
                if closing is not None:
                    start = closing
            elif token[0] == "<!--":
                closing = t.find("-->", start)
                comment_end = len(t) if closing == -1 else closing + 3
                start = comment_end
            elif token[0] == "[":
                if destination := _link_destination(t, token.start(), limit):
                    first, last, target = destination
                    yield first, last, target, None
                    start = last
            elif token[0].lstrip().startswith("::orca-visual"):
                if directive := _VISUAL_LINE.match(t, token.start(), limit):
                    attrs = {key: re.sub(r'\\(["\\])', r'\1', double) if double else single
                             for key, double, single in _VISUAL_ATTRIBUTE.findall(directive[1])}
                    if raw := attrs.get("file"):
                        yield directive.start(), directive.end(), raw, attrs.get("title", "")
                        start = directive.end()


def _artifact_url(name: str) -> str:
    return "artifacts/" + "".join(quote(c, safe="-_.~") if c.isascii() or c.isspace() else c
                                  for c in name)


def _artifact_label(title: str) -> str:
    return re.sub(r"([\\\[\]<>\x60])", r"\\\1", oneline(title))


def _artifact_link(artifact: Artifact, *, filename: bool = False) -> str:
    label = _artifact_label(artifact.saved_name if filename else artifact.title)
    return f"[{label}]({_artifact_url(artifact.saved_name)})"


def _artifact_annotation(text: str, lab: dict) -> str:
    return f" ({text})" if lab["artifacts"] == "artifacts" else f"（{text}）"


def _artifact_code(name: str) -> str:
    ticks = "\x60" * (1 + max((len(run) for run in re.findall(r"\x60+", name)), default=0))
    pad = " " if name.startswith("\x60") or name.endswith("\x60") else ""
    return f"{ticks}{pad}{name}{pad}{ticks}"


def rewrite_artifact_links(text: str, path_map: dict[str, Artifact],
                           visual_map: dict[str, Artifact], lab: dict) -> str:
    if not path_map and not visual_map:
        return text
    pieces, previous = [], 0
    for start, end, raw, title in artifact_references(text):
        if title is not None:
            artifact = visual_map.get(raw)
            if not artifact:
                continue
            display = title or artifact.title
            link = f"[{_artifact_label(display)}]({_artifact_url(artifact.saved_name)})"
            colon = ": " if lab["artifacts"] == "artifacts" else "："
            replacement = f"> 🌐 **{lab['artifact_visual']}**{colon}{link}"
            if display != artifact.saved_name:
                replacement += _artifact_annotation(_artifact_code(artifact.saved_name), lab)
        else:
            path, fragment = link_target(raw)
            artifact = path_map.get(path_key(path)) or path_map.get(path)
            if not artifact:
                continue
            fragment = fragment.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
            replacement = _artifact_url(artifact.saved_name) + fragment
        pieces.extend((text[previous:start], replacement))
        previous = end
    return "".join((*pieces, text[previous:]))


def escape_html_tags(t: str, *, allow_safe_html: bool = True) -> str:
    """轉義會破壞 Obsidian Live Preview 的裸 HTML 類標籤(跳過 fenced code / inline code / autolink / 已轉義)。

    - allow_safe_html=False:用於標題、提問引用、Canvas 卡片,所有非 autolink 標籤與註解一律轉義。
    - allow_safe_html=True:用於助手正文,保留 `<br>`/`<hr>` 等 void 標籤與成對閉合的常見 HTML 標籤,
      其餘未閉合標籤、未閉合 `<!--` 註解與非標準標籤(如 `<msg>`、`<n>`、`<proposed_plan>`)一律轉義。
    """
    if not t or "<" not in t:
        return t

    escape_at: set[int] = set()
    # (char_offset, kind, tag_name_lower), 只收集 allow_safe_html=True 時需檢查配對的標籤
    tags: list[tuple[int, str, str]] = []

    for s_start, s_end in _prose_segments(t):
        i = s_start
        while i < s_end:
            ch = t[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                j = i
                while j < s_end and t[j] == "`":
                    j += 1
                close = _find_code_span_end(t, j, j - i, s_end)
                i = close if close is not None else j
                continue
            if ch == "<":
                if t.startswith("<!--", i):
                    if allow_safe_html:
                        end_cmt = t.find("-->", i + 4, s_end)
                        if end_cmt != -1:
                            i = end_cmt + 3
                            continue
                    escape_at.add(i)
                    i += 4
                    continue
                m = _AUTOLINK_RE.match(t, i, s_end)
                if m:
                    i = m.end()
                    continue
                m = _CLOSE_TAG_RE.match(t, i, s_end)
                if m and not _BLANK_LINE_RE.search(m.group(0)):
                    name = m.group(1).lower()
                    if allow_safe_html and name in _SAFE_PAIRED_TAGS:
                        tags.append((i, "close", name))
                    else:
                        escape_at.add(i)
                    i = m.end()
                    continue
                m = _OPEN_TAG_RE.match(t, i, s_end)
                if m and not _BLANK_LINE_RE.search(m.group(0)):
                    name = m.group(1).lower()
                    if allow_safe_html and name in _SAFE_VOID_TAGS:
                        pass
                    elif allow_safe_html and name in _SAFE_PAIRED_TAGS:
                        tags.append((i, "open", name))
                    else:
                        escape_at.add(i)
                    i = m.end()
                    continue
            i += 1

    if allow_safe_html and tags:
        stack: list[tuple[int, str]] = []
        for offset, kind, name in tags:
            if kind == "open":
                stack.append((offset, name))
            else:
                match_idx = next((idx for idx in range(len(stack) - 1, -1, -1) if stack[idx][1] == name), None)
                if match_idx is None:
                    escape_at.add(offset)
                else:
                    for unclosed_off, _ in stack[match_idx + 1:]:
                        escape_at.add(unclosed_off)
                    del stack[match_idx:]
        for unclosed_off, _ in stack:
            escape_at.add(unclosed_off)

    if not escape_at:
        return t

    out, last = [], 0
    for idx in sorted(escape_at):
        out.append(t[last:idx])
        out.append("\\")
        last = idx
    out.append(t[last:])
    return "".join(out)


def step_heading(intent: str) -> str:
    """步驟二級標題文字(前 100 字 + 轉義不安全標籤);供 render 與 cluster.load_previous 共用。"""
    return escape_html_tags(oneline(intent)[:100], allow_safe_html=False)


def _dwidth(s: str) -> int:
    """顯示寬度:CJK/全形算 2,半形算 1(canvas 高度估算才不會低估溢出)。"""
    return sum(2 if ord(c) > 0x2E80 else 1 for c in s)


def demote_headings(t: str) -> str:
    out, fence = [], None
    for ln, is_code, fence in _fence_lines(t.split("\n")):
        if not is_code:
            m = re.match(r"\s*#{1,6}\s+(.*\S)\s*$", ln)
            if m:
                out.append(f"**{m.group(1)}**")
                continue
        out.append(ln)
    if fence is not None:
        out.append(fence[0] * fence[1])
    return "\n".join(out)


def _heading(gi: int, name: str, lab: dict) -> str:
    return name if _PHASE_RE.match(name) else f"{lab['topic']} {gi + 1} · {name}"


def _write_images(steps, groups_idx, attach_abs, noimg):
    if noimg:
        return {}, 0
    os.makedirs(attach_abs, exist_ok=True)
    # 使用者貼的圖 shot_NNN、agent 看過的圖 agent_NNN,分開編號:
    # 舊版只有 shot_,分開編號才能讓重匯後既有的 shot_ 編號不位移。
    out, n = {}, {"user": 0, "tool": 0}
    for i in sorted({i for idxs in groups_idx for i in idxs}):
        for im in steps[i].imgs:
            origin = im.get("origin", "user")
            prefix = "agent" if origin == "tool" else "shot"
            fn = f"{prefix}_{n[origin]:03d}.{im['ext']}"
            with open(os.path.join(attach_abs, fn), "wb") as f:
                f.write(im["data"])
            out.setdefault(i, []).append(fn)
            n[origin] += 1
    return out, n["user"] + n["tool"]


def render(steps: list[Step], clustering: dict, out_dir: str, slug: str,
           attach_abs: str, attach_rel: str, noimg: bool = True,
           origin_id: str = "", source: str = "", lang: str = i18n.DEFAULT_LANG,
           project: str = "", artifacts: list[Artifact] | None = None) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    lab = i18n.L(lang)
    title = clustering.get("title") or slug
    groups = [{"name": t["name"], "idxs": [s - 1 for s in t["steps"]]}
              for t in clustering.get("topics", [])]
    imgmap, img_n = _write_images(steps, [g["idxs"] for g in groups], attach_abs, noimg)
    headings = [_heading(gi, g["name"], lab) for gi, g in enumerate(groups)]
    artifacts = artifacts or []
    artifact_n = len(artifacts)
    path_map, visual_map, step_visuals, step_artifacts = {}, {}, {}, {}
    if artifacts:
        directory = Path(out_dir) / "artifacts"
        index.checked_vault_path(out_dir, directory)
        entries, names = {}, set()
        for artifact in artifacts:
            name = artifact.saved_name
            if not safe_saved_name(name) or name.casefold() in names:
                raise ValueError(f"Invalid artifact filename: {name!r}")
            names.add(name.casefold())
            key = artifact.source_key or (f"path:{path_key(artifact.source_path)}"
                                          if artifact.source_path else f"artifact:{name.casefold()}")
            if key in entries:
                raise ValueError(f"Duplicate artifact identity: {key!r}")
            entries[key] = name
        for name in (*entries.values(), MANIFEST_NAME):
            index.checked_vault_path(out_dir, directory / name, directory=False)
        directory.mkdir(exist_ok=True)
        for artifact in artifacts:
            index.replace_file(directory / artifact.saved_name, artifact.data)
            if artifact.source_path:
                path_map[path_key(artifact.source_path)] = artifact
            if artifact.kind == "visual":
                if artifact._visual_references:
                    for step_index, raw in artifact._visual_references:
                        step_visuals.setdefault(step_index, {})[raw] = artifact
                else:
                    for alias in artifact.aliases:
                        visual_map[alias] = artifact
            for step_index in artifact.step_indices:
                step_artifacts.setdefault(step_index, []).append(artifact)
        index.replace_file(directory / MANIFEST_NAME, manifest_bytes(entries))

    # ── Canvas:每組一彩色 group 框,框內步驟直排,截圖掛右側 ──
    nodes, edges, Y, prev = [], [], 0, None
    for gi, g in enumerate(groups):
        y = Y + 50
        maxx = GX + STEPW
        for i in g["idxs"]:
            s = steps[i]
            intent = oneline(s.intent)
            intent = escape_html_tags((intent[:64] + "…") if len(intent) > 64 else intent,
                                      allow_safe_html=False)
            exc = escape_html_tags(s.excerpt or lab["tool_only"], allow_safe_html=False)
            toolset = sorted(set(s.tools))
            foot = (f"\n\n🔧 {', '.join(toolset[:5])}" if toolset else "") + \
                   (f" · 📄{len(s.files)}" if s.files else "")
            txt = f"**#{i + 1}. {intent}**\n\n{exc}{'…' if len(s.excerpt) >= 300 else ''}{foot}"
            h = max(120, (_dwidth(txt) // 40 + txt.count(chr(10)) + 2) * 26)
            nid = f"step{i}"
            nodes.append({"id": nid, "type": "text", "x": GX, "y": y, "width": STEPW,
                          "height": h, "color": PCOLORS[gi % 6], "text": txt})
            if prev:
                edges.append({"id": f"e{i}", "fromNode": prev, "toNode": nid,
                              "fromSide": "bottom", "toSide": "top"})
            ix = GX + STEPW + 50
            for j, fn in enumerate(imgmap.get(i, [])):
                nodes.append({"id": f"img{i}_{j}", "type": "file",
                              "file": f"{attach_rel}/{slug}/{fn}", "x": ix, "y": y,
                              "width": IMGW, "height": 200})
                ix += IMGW + 30
            maxx = max(maxx, ix)
            y += max(h, 220 if imgmap.get(i) else 0) + 40
            prev = nid
        nodes.insert(0, {"id": f"grp{gi}", "type": "group", "x": 0, "y": Y, "width": maxx + 40,
                         "height": (y - Y) + 30,
                         "label": f"{headings[gi]} · {len(g['idxs'])} {lab['steps']}",
                         "color": PCOLORS[gi % 6]})
        Y = y + 90
    with open(os.path.join(out_dir, f"{slug}.canvas"), "w", encoding="utf-8") as f:
        json.dump({"nodes": nodes, "edges": edges}, f, ensure_ascii=False)

    # ── 回顧筆記:frontmatter(供去重/溯源,值一律 escape 防注入)+ TOC + 主題分區 ──
    L = []
    if origin_id:
        oid = json.dumps(origin_id.replace("\n", " ").replace("\r", " "), ensure_ascii=False)
        src = json.dumps(source or "unknown", ensure_ascii=False)
        L += ["---", f"originSessionId: {oid}", f"source: {src}"]
        if project:
            project_clean = project.replace("\n", " ").replace("\r", " ")
            L.append(f"project: {json.dumps(project_clean, ensure_ascii=False)}")
        L += ["---", ""]
    artifact_stats = f" · {artifact_n} {lab['artifacts']}" if artifact_n else ""
    L += [f"# {escape_html_tags(title, allow_safe_html=False)}\n",
          f"> {len(steps)} {lab['steps']} · {len(groups)} {lab['topics']} · {img_n} {lab['images']}"
          f"{artifact_stats} · {lab['canvas']} [[{slug}.canvas]]\n",
          f"## {lab['contents']}\n"]
    for gi, g in enumerate(groups):
        nums = " ".join(f"#{i + 1}" for i in g["idxs"])
        L.append(f"- [[#{headings[gi]}|{g['name']}]] · {len(g['idxs'])} {lab['steps']} `{nums}`")
    if artifacts:
        L.append(f"\n## {lab['artifacts']}\n")
        for artifact in artifacts:
            icon = "🌐" if artifact.kind == "visual" else "📄"
            details = []
            if artifact.title != artifact.saved_name:
                details.append(_artifact_code(artifact.saved_name))
            if artifact.step_indices:
                details.append(" ".join(f"#{i + 1}" for i in artifact.step_indices))
            suffix = _artifact_annotation(" · ".join(details), lab) if details else ""
            L.append(f"- {icon} {_artifact_link(artifact)}{suffix}")
    L.append("\n---\n")
    for gi, g in enumerate(groups):
        L.append(f"\n# {headings[gi]}\n")
        for i in g["idxs"]:
            s = steps[i]
            L.append(f"## #{i + 1} · {step_heading(s.intent)}")
            L.append(f"> **{lab['asked']}**:{escape_html_tags(oneline(s.intent), allow_safe_html=False)}\n")
            prose = rewrite_artifact_links(s.prose, path_map, visual_map | step_visuals.get(i, {}), lab)
            L.append(escape_html_tags(demote_headings(prose), allow_safe_html=True)
                     if prose else f"_{lab['tool_only']}_")
            meta = []
            if s.tools:
                meta.append(f"🔧 {', '.join(sorted(set(s.tools)))}")
            if s.files:
                fl = sorted(s.files)
                meta.append("📄 " + ", ".join("`" + os.path.basename(f) + "`" for f in fl[:10]) +
                            (" …" if len(fl) > 10 else ""))
            if meta:
                L.append("\n" + " · ".join(meta))
            if i in step_artifacts:
                links = " · ".join(_artifact_link(artifact, filename=True)
                                   for artifact in step_artifacts[i])
                L.append(("" if meta else "\n") + "📦 " + links)
            for fn in imgmap.get(i, []):
                L.append(f"\n![[{attach_rel}/{slug}/{fn}]]")
            L.append("\n---")
    with open(os.path.join(out_dir, f"{slug}.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(L))
    return {"steps": len(steps), "topics": len(groups), "images": img_n, "artifacts": artifact_n}
