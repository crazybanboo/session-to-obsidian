"""语义主题分群：提问清单 → {title, topics}。

后端：
- auto：优先探测当前主智能体宿主 harness（claude / codex / agy），探测不到则选用本机首个可用 CLI。
- claude（兼容别名 claude_cli）：新起 headless `claude -p`。
- codex（兼容别名 codex_cli）：新起 headless `codex exec --ephemeral`。
- agy（兼容别名 agy_cli）：新起 headless `agy --output-format json -p`。
- time：纯时间间隔分段，完全不用 LLM 的降级模式。

同时支持两段式外部化分群（`build_prompt` / `build_incremental_prompt` + `--topics`），
便于无独立 headless CLI 的宿主（如 VS Code Copilot Chat）新起隔离 subagent 完成分群。

契约：每步恰好一主题（不重不漏）；主题可非连续；复合提问不拆归主导线；
主题按最早步号排；tiny 场（同一事）就 1 主题。详见 SPEC。
"""
from __future__ import annotations
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import i18n
from .parse import Step, dump_intents, oneline
from .render import step_heading

GAP = 1200  # time fallback:步间隔 > 20 分钟 = 换段
FORBID_LINK = re.compile(r"[#\[\]|]")  # Obsidian 链接/标题不安全字符(`/` 在标题保留、文件名才清)
HARNESSES = ("claude", "codex", "agy")
BACKEND_ALIASES = {
    "claude_cli": "claude",
    "codex_cli": "codex",
    "agy_cli": "agy",
}
CLUSTER_CHOICES = ("auto", *HARNESSES, "time", *BACKEND_ALIASES)
_AGY_INLINE_PROMPT_LIMIT = 20000
_SAFE_CONV_ID = re.compile(r"^[A-Za-z0-9._-]+$")
_ORCA_AGENT_MAP = {
    "claude": "claude",
    "claude-code": "claude",
    "claude_code": "claude",
    "codex": "codex",
    "agy": "agy",
    "antigravity": "agy",
}


class ClusterError(RuntimeError):
    pass


def _sanitize(s: str) -> str:
    return FORBID_LINK.sub("", (s or "")).replace("/", "、").replace("\\", "、").strip()


def _extract_json(text: str) -> dict:
    t = (text or "").strip()
    t = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", t).strip()
    try:
        return json.loads(t)
    except Exception:
        pass
    a, b = t.find("{"), t.rfind("}")
    if a >= 0 and b > a:
        try:
            return json.loads(t[a:b + 1])
        except Exception:
            pass
    raise ClusterError("分群输出不是合法 JSON")


def normalize(clustering: dict, steps: list[Step], lang: str = i18n.DEFAULT_LANG,
              sanitize_names: bool = True) -> dict:
    """保證覆蓋率:漏的步驟丟『其他』;主題按最早步號排;清理名稱與標題。容忍髒 LLM 輸出。"""
    if not isinstance(clustering, dict):
        clustering = {}
    n = len(steps)
    raw, assigned = [], set()
    for t in clustering.get("topics", []) or []:
        if not isinstance(t, dict):
            continue
        idxs = sorted({s for s in (t.get("steps") or [])
                       if isinstance(s, int) and 1 <= s <= n and s not in assigned})
        for s in idxs:
            assigned.add(s)
        if idxs:
            name = str(t.get("name") or "")
            raw.append({"name": (_sanitize(name) if sanitize_names else name.strip()) or "untitled",
                        "steps": idxs})
    leftover = [s for s in range(1, n + 1) if s not in assigned]
    if leftover:
        raw.append({"name": i18n.L(lang)["other"], "steps": leftover})
    raw.sort(key=lambda g: g["steps"][0])
    title = _sanitize(str(clustering.get("title") or "")) or \
        (oneline(steps[0].intent)[:24] if steps else "session")
    return {"title": title, "topics": raw}


def normalize_backend(backend: str | None) -> str:
    key = (backend or "auto").strip().lower()
    return BACKEND_ALIASES.get(key, key)


def _find_harness_exe(harness: str, env: dict[str, str] | None = None) -> str | None:
    found = shutil.which(harness)
    if found:
        return found
    if harness == "agy":
        environ = os.environ if env is None else env
        candidate = (environ.get("ANTIGRAVITY_AGENTAPI_EXE") or "").strip()
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def detect_host_harness(env: dict[str, str] | None = None) -> str | None:
    """探测当前进程是否运行在某个已知主智能体宿主环境内。"""
    environ = os.environ if env is None else env
    if any(environ.get(k) for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID")):
        return "claude"
    if any(environ.get(k) for k in ("CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_CI")):
        return "codex"
    if any(environ.get(k) for k in ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_TRAJECTORY_ID")):
        return "agy"
    orca_agent = (environ.get("ORCA_ACP_DIRECT_MCP_AGENT") or "").strip().lower()
    if orca_agent in _ORCA_AGENT_MAP:
        return _ORCA_AGENT_MAP[orca_agent]
    return None


def resolve_backend(backend: str = "auto", env: dict[str, str] | None = None) -> str:
    norm = normalize_backend(backend)
    if norm == "time" or norm in HARNESSES:
        return norm
    if norm != "auto":
        raise ClusterError(f"未知分群后端：{backend}（支持 auto / claude / codex / agy / time）")
    host = detect_host_harness(env)
    if host and _find_harness_exe(host, env):
        return host
    for candidate in HARNESSES:
        if _find_harness_exe(candidate, env):
            return candidate
    if host:
        raise ClusterError(
            f"检测到当前主智能体为 {host}，但本机找不到 `{host}` CLI（也未找到其他可用 harness："
            f"{', '.join(HARNESSES)}）；可安装对应 CLI、用 cluster-prompt + --topics 交由隔离 subagent 分群，或改用 --cluster time"
        )
    raise ClusterError(
        f"找不到可用的分群 CLI harness（已检测 {', '.join(HARNESSES)}）；"
        "可安装其一、用 cluster-prompt + --topics 交由隔离 subagent 分群，或改用 --cluster time"
    )


def build_prompt(steps: list[Step], lang: str = i18n.DEFAULT_LANG) -> str:
    payload = {"n": len(steps), "steps": dump_intents(steps)}
    return i18n.cluster_rules(lang) + "\n\n## 輸入\n" + json.dumps(payload, ensure_ascii=False)


def build_incremental_prompt(steps: list[Step], prev: dict, lang: str = i18n.DEFAULT_LANG) -> str | None:
    n_old, n = prev["n"], len(steps)
    if n <= n_old:
        return None
    topics = [{"name": t["name"], "steps": [s for s in t["steps"] if 1 <= s <= n_old]}
              for t in prev["topics"]]
    existing = [{"name": t["name"],
                 "examples": [oneline(steps[s - 1].intent)[:60] for s in t["steps"][:3]]}
                for t in topics]
    payload = {"existing_topics": existing, "new_steps": dump_intents(steps)[n_old:]}
    return i18n.cluster_incremental_rules(lang) + "\n\n## 輸入\n" + json.dumps(payload, ensure_ascii=False)


def _child_env(strip_exact: tuple[str, ...] = (), strip_prefixes: tuple[str, ...] = ()) -> dict[str, str]:
    return {
        k: v for k, v in os.environ.items()
        if k not in strip_exact and not any(k.startswith(prefix) for prefix in strip_prefixes)
    }


def _run_claude(prompt: str, model: str | None, timeout: int) -> dict:
    # prompt 走 stdin,不走 argv:大场 dump 会超过 ARG_MAX(Argument list too long)。
    exe = _find_harness_exe("claude") or "claude"
    cmd = [exe, "-p", "--output-format", "text"]
    if model:
        cmd += ["--model", model]
    # headless `claude -p` 会把这次呼叫存成一场 session 到 ~/.claude/projects/<cwd 编码>/,
    # 污染使用者的 session picker。改在抛弃式 temp cwd 执行,结束后连那个 project 夹一起清掉。
    tmp_cwd = tempfile.mkdtemp(prefix="s2ocluster")
    env = _child_env(strip_exact=("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID"))
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, encoding="utf-8",
                           timeout=timeout, cwd=tmp_cwd, env=env)
    except FileNotFoundError:
        raise ClusterError("找不到 `claude` CLI（需要本机安装 Claude Code；可切换 --cluster codex/agy/auto 或 --cluster time）")
    except subprocess.TimeoutExpired:
        raise ClusterError(f"claude -p 超时（>{timeout}s）")
    finally:
        _cleanup_cluster_sessions(tmp_cwd)
    if r.returncode != 0:
        raise ClusterError(f"claude -p 失败（exit {r.returncode}）：{(r.stderr or '')[:200]}")
    return _extract_json(r.stdout)


def _cleanup_cluster_sessions(tmp_cwd: str) -> None:
    """清掉 headless 分群留下的痕迹:Claude Code 依 cwd 编码落在 ~/.claude/projects 的 session 夹
    + temp cwd 本身。用唯一前缀 glob 比对,免去重现 Claude 的路径编码规则(且顺手清掉残留)。"""
    try:
        for p in (Path.home() / ".claude" / "projects").glob("*s2ocluster*"):
            shutil.rmtree(p, ignore_errors=True)
    except Exception:
        pass
    shutil.rmtree(tmp_cwd, ignore_errors=True)


def _run_codex(prompt: str, model: str | None, timeout: int) -> dict:
    exe = _find_harness_exe("codex") or "codex"
    tmp_cwd = tempfile.mkdtemp(prefix="s2ocluster")
    out_file = Path(tmp_cwd) / "last_message.txt"
    cmd = [
        exe, "exec", "--ephemeral", "--skip-git-repo-check",
        "-s", "read-only", "-o", str(out_file),
    ]
    if model:
        cmd += ["-m", model]
    cmd.append("-")
    env = _child_env(strip_exact=("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX"))
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, encoding="utf-8",
                           timeout=timeout, cwd=tmp_cwd, env=env)
        if r.returncode != 0:
            raise ClusterError(f"codex exec 失败（exit {r.returncode}）：{(r.stderr or r.stdout or '')[:200]}")
        text = out_file.read_text(encoding="utf-8").strip() if out_file.is_file() else ""
        return _extract_json(text or r.stdout)
    except FileNotFoundError:
        raise ClusterError("找不到 `codex` CLI（需要本机安装 Codex CLI；可切换 --cluster claude/agy/auto 或 --cluster time）")
    except subprocess.TimeoutExpired:
        raise ClusterError(f"codex exec 超时（>{timeout}s）")
    finally:
        shutil.rmtree(tmp_cwd, ignore_errors=True)


def _unlink_agy_db(conv_dir: Path, stem: str) -> None:
    for suffix in (".db", ".db-wal", ".db-shm"):
        try:
            (conv_dir / f"{stem}{suffix}").unlink(missing_ok=True)
        except OSError:
            pass


def _cleanup_agy_conversation(conversation_id: str | None, tmp_cwd: str | None = None) -> None:
    conv_dir = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
    if conversation_id and _SAFE_CONV_ID.fullmatch(conversation_id):
        _unlink_agy_db(conv_dir, conversation_id)
        return
    if not tmp_cwd or not conv_dir.is_dir():
        return
    # 若 agy 超时或异常退出未打印 conversation_id，按本次唯一的 temp cwd 目录名兜底精准清理
    import sqlite3
    from contextlib import closing
    marker = Path(tmp_cwd).name.encode("utf-8")
    if not marker:
        return
    for db_path in conv_dir.glob("*.db"):
        matched = False
        try:
            with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'").fetchone()
                matched = bool(row and isinstance(row[0], bytes) and marker in row[0])
        except (OSError, sqlite3.Error):
            continue
        if matched:
            _unlink_agy_db(conv_dir, db_path.stem)


def _run_agy(prompt: str, model: str | None, timeout: int) -> dict:
    exe = _find_harness_exe("agy") or "agy"
    tmp_cwd = tempfile.mkdtemp(prefix="s2ocluster")
    env = _child_env(strip_prefixes=("ANTIGRAVITY_",))
    conv_id = None
    try:
        use_file = len(prompt) > _AGY_INLINE_PROMPT_LIMIT or exe.lower().endswith((".cmd", ".bat"))
        if use_file:
            (Path(tmp_cwd) / "cluster_prompt.txt").write_text(prompt, encoding="utf-8")
            arg_prompt = (
                "Read cluster_prompt.txt in the current working directory and follow all instructions inside it. "
                "Output ONLY the requested JSON."
            )
        else:
            arg_prompt = prompt
        cmd = [exe, "--output-format", "json", "--disable-slash-commands"]
        if model:
            cmd += ["--model", model]
        cmd += ["-p", arg_prompt]
        r = subprocess.run(cmd, capture_output=True, encoding="utf-8",
                           timeout=timeout, cwd=tmp_cwd, env=env)
        wrapper = None
        try:
            parsed = json.loads((r.stdout or "").strip())
            if isinstance(parsed, dict):
                wrapper = parsed
                conv_id = parsed.get("conversation_id")
        except Exception:
            pass
        if r.returncode != 0:
            detail = (wrapper.get("error") if isinstance(wrapper, dict) else None) or r.stderr or r.stdout or ""
            raise ClusterError(f"agy -p 失败（exit {r.returncode}）：{str(detail)[:200]}")
        if isinstance(wrapper, dict) and "response" in wrapper:
            if str(wrapper.get("status") or "").upper() == "ERROR":
                raise ClusterError(f"agy -p 失败：{str(wrapper.get('error') or '')[:200]}")
            return _extract_json(str(wrapper.get("response") or ""))
        return _extract_json(r.stdout)
    except FileNotFoundError:
        raise ClusterError("找不到 `agy` CLI（需要本机安装 Antigravity CLI；可切换 --cluster claude/codex/auto 或 --cluster time）")
    except subprocess.TimeoutExpired:
        raise ClusterError(f"agy -p 超时（>{timeout}s）")
    finally:
        _cleanup_agy_conversation(conv_id, tmp_cwd=tmp_cwd)
        shutil.rmtree(tmp_cwd, ignore_errors=True)


def _run_harness(backend: str, prompt: str, model: str | None, timeout: int) -> dict:
    resolved = resolve_backend(backend)
    if resolved == "claude":
        return _run_claude(prompt, model, timeout)
    if resolved == "codex":
        return _run_codex(prompt, model, timeout)
    if resolved == "agy":
        return _run_agy(prompt, model, timeout)
    raise ClusterError(f"后端 {resolved} 不支持模型分群调用")


def _cluster_time(steps: list[Step], lang: str) -> dict:
    from datetime import datetime
    phase_fmt = i18n.L(lang)["phase"]
    phases, ph, last = [], [], None
    for i, s in enumerate(steps):
        if ph and s.ts and last and (s.ts - last) > GAP:
            phases.append(ph)
            ph = []
        ph.append(i + 1)
        last = s.ts or last
    if ph:
        phases.append(ph)
    topics = []
    for pi, idxs in enumerate(phases):
        when = ""
        ts0 = steps[idxs[0] - 1].ts
        if ts0:
            when = datetime.fromtimestamp(ts0).strftime("%m/%d %H:%M")
        topics.append({"name": f"{phase_fmt.format(n=pi + 1)} {when}".strip(), "steps": idxs})
    return {"title": oneline(steps[0].intent)[:24] if steps else "session", "topics": topics}


def cluster(steps: list[Step], backend: str = "auto", model: str | None = None,
            timeout: int = 180, lang: str = i18n.DEFAULT_LANG) -> dict:
    if not steps:
        return {"title": "(empty)", "topics": []}
    resolved = resolve_backend(backend)
    if resolved == "time":
        return normalize(_cluster_time(steps, lang), steps, lang)
    prompt = build_prompt(steps, lang)
    return normalize(_run_harness(resolved, prompt, model, timeout), steps, lang)


# ── 增量分群:續寫的場次沿用舊分組,只替新步驟分群(主題名不再每次同步都變) ──
_TOC_RE = re.compile(r"^- \[\[#[^|\]]*\|(.+?)\]\] · \d+ \S+ `([^`]*)`\s*$")
_STEP_RE = re.compile(r"^## #(\d+) · (.*)$")
_PHASE_RE = re.compile(r"^(第 ?\d+ ?段|Phase \d+)")


def load_previous(md_text: str, steps: list[Step]) -> dict | None:
    """從既有筆記讀回 {title, topics, n}。舊步驟必須跟這次解析出的步驟逐一對得上
    (步驟標題 = 提問前 100 字),否則代表結構變了 → None,讓呼叫端整場重新分群。
    舊版是時間分段(分群失敗時的降級)也回 None,不要永遠卡在時間分段。"""
    lines = md_text.split("\n")
    title, topics, heads = None, [], {}
    in_front = bool(lines) and lines[0].strip() == "---"
    for i, ln in enumerate(lines):
        if in_front:
            if i > 0 and ln.strip() == "---":
                in_front = False
            continue
        if title is None and ln.startswith("# "):
            title = ln[2:].strip()
            continue
        m = _TOC_RE.match(ln)
        if m:
            nums = [int(x) for x in re.findall(r"#(\d+)", m.group(2))]
            if nums:
                topics.append({"name": m.group(1).strip(), "steps": nums})
            continue
        m = _STEP_RE.match(ln)
        if m:
            heads[int(m.group(1))] = m.group(2)
    if not topics or not heads:
        return None
    if all(_PHASE_RE.match(t["name"]) for t in topics):
        return None
    n_old = max(heads)
    if n_old > len(steps):
        return None
    mism = sum(
        1 for k, h in heads.items()
        if h not in (oneline(steps[k - 1].intent)[:100], step_heading(steps[k - 1].intent))
    )
    if mism > max(1, n_old // 50):          # 容忍 ≤2%(清理規則小幅調整),再多就視為結構改變
        return None
    return {"title": title or "", "topics": topics, "n": n_old}


def is_incremental_result(data: dict, prev: dict | None) -> bool:
    """判断外部 --topics JSON 是否为增量分群输出（只覆盖 prev['n'] 之后的新步骤且无总标题）。"""
    if not isinstance(data, dict) or not prev:
        return False
    if str(data.get("title") or "").strip():
        return False
    raw_topics = data.get("topics")
    if not isinstance(raw_topics, list):
        return False
    step_nums = [
        s for t in raw_topics
        if isinstance(t, dict)
        for s in (t.get("steps") or [])
        if isinstance(s, int)
    ]
    return not step_nums or all(s > prev["n"] for s in step_nums)


def merge_incremental(steps: list[Step], prev: dict, out: dict | None,
                      lang: str = i18n.DEFAULT_LANG) -> tuple[dict, int]:
    """将新步骤的分群结果合并进既有的 prev 分组。"""
    n_old, n = prev["n"], len(steps)
    topics = [{"name": t["name"], "steps": [s for s in t["steps"] if 1 <= s <= n_old]}
              for t in prev["topics"]]
    new_idx = list(range(n_old + 1, n + 1))
    by = {t["name"]: t for t in topics}
    taken = set()
    if new_idx and isinstance(out, dict):
        for t in out.get("topics") or []:
            if not isinstance(t, dict):
                continue
            idxs = [s for s in (t.get("steps") or [])
                    if isinstance(s, int) and n_old < s <= n and s not in taken]
            if not idxs:
                continue
            taken.update(idxs)
            name = _sanitize(str(t.get("name") or "")) or "untitled"
            if name in by:
                by[name]["steps"] += idxs
            else:
                by[name] = {"name": name, "steps": idxs}
                topics.append(by[name])
    if new_idx:
        leftover = [s for s in new_idx if s not in taken]
        if leftover:                       # 漏的新步骤并进既有的「其他」,不另开同名主题
            other = i18n.L(lang)["other"]
            hit = next((t for t in topics if t["name"] in (other, _sanitize(other))), None)
            if hit is None:
                hit = {"name": other, "steps": []}
                topics.append(hit)
            hit["steps"] += leftover
    # 旧主题名原样保留(它们本来就是安全的);模型给的新名字上面已经清理过
    return normalize({"title": prev["title"], "topics": topics}, steps, lang,
                     sanitize_names=False), len(new_idx)


def cluster_incremental(steps: list[Step], prev: dict, backend: str = "auto",
                        model: str | None = None, timeout: int = 180,
                        lang: str = i18n.DEFAULT_LANG, use_model: bool = True) -> tuple[dict, int]:
    """沿用 prev 的分组;只把新增步骤(prev['n'] 之后)交给模型归类。回传 (分群, 新步骤数)。
    没有新步骤时完全不呼叫模型。"""
    out = None
    if use_model:
        prompt = build_incremental_prompt(steps, prev, lang)
        if prompt is not None:
            out = _run_harness(backend, prompt, model, timeout)
    return merge_incremental(steps, prev, out, lang=lang)

