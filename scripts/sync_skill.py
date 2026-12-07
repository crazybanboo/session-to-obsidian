"""Build, verify, and mirror the self-contained session-to-obsidian skill."""

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None


ROOT = Path(__file__).resolve().parents[1]
NAME = "session-to-obsidian"
DEFAULT_TARGET = Path.home() / ".codex" / "skills" / NAME


def fallback_project_version(project):
    # Mask multiline strings before matching table headers and assignments.
    # Single-line strings and comments are tokens so quotes in them stay inert.
    tokens = re.compile(
        r"""(?s)\"{3}(?:\\.|(?!\"{3}).)*\"{3,5}|'{3}(?:(?!'{3}).)*'{3,5}"""
        r"""|"(?:\\.|[^"\\\n])*"|'[^'\n]*'|#[^\n]*"""
    )
    project = tokens.sub(
        lambda match: '""' if match[0].startswith(('"""', "'''")) else match[0],
        project,
    )
    table = r"^[ \t]*\[{1,2}[^\]\n]+\]{1,2}[ \t]*(?:#[^\n]*)?$"
    section = re.search(r"(?ms)^[ \t]*\[project\][ \t]*(?:#[^\n]*)?\n(.*?)(?=" + table + r"|\Z)", project)
    if section is None:
        return None
    match = re.search(r"""(?m)^[ \t]*version[ \t]*=[ \t]*(?:"([^"\\\n]+)"|'([^'\n]+)')[ \t]*(?:#[^\n]*)?$""",
                      section[1])
    return (match[1] or match[2]) if match else None


def project_version():
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    if tomllib is not None:
        version = tomllib.loads(project).get("project", {}).get("version")
    else:
        version = fallback_project_version(project)

    path = ROOT / "s2o" / "__init__.py"
    module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package_version = next(
        (
            node.value.value
            for node in module.body
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)
        ),
        None,
    )
    if not isinstance(version, str) or not version:
        raise ValueError("Missing project.version in pyproject.toml")
    if version != package_version:
        raise ValueError(f"Version mismatch: pyproject.toml has {version!r}, s2o has {package_version!r}")
    return version


def normalized_text(path):
    return path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def frontmatter_end(lines):
    if lines and lines[0].rstrip(" \t") == "---":
        return next((i for i in range(1, len(lines)) if lines[i].rstrip(" \t") == "---"), None)
    return None


def skill_markdown(version):
    lines = normalized_text(ROOT / "skill" / "SKILL.md").decode("utf-8").split("\n")
    end = frontmatter_end(lines)
    if end is None:
        raise ValueError("skill/SKILL.md must contain YAML frontmatter with metadata.version")

    metadata = next((i for i in range(1, end) if re.fullmatch(r"metadata:[ \t]*(?:#.*)?", lines[i])), None)
    entries = []
    if metadata is not None:
        for i in range(metadata + 1, end):
            line = lines[i]
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line.startswith(" "):
                break
            entries.append((i, len(line) - len(line.lstrip(" "))))

    indent = min((width for _, width in entries), default=0)
    for i, width in entries:
        if width != indent:
            continue
        match = re.fullmatch(
            r"""( +version:[ \t]+)(?:"[^"]+"|'[^']+'|[A-Za-z0-9][A-Za-z0-9._+!-]*)([ \t]*(?:#.*)?)""",
            lines[i],
        )
        if match:
            lines[i] = match[1] + json.dumps(version) + match[2]
            return "\n".join(lines).encode("utf-8")
    raise ValueError("skill/SKILL.md must contain a supported metadata.version scalar in YAML frontmatter")


def git_info():
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, env=env, stderr=subprocess.DEVNULL
        ).decode("ascii").strip()
    except (OSError, subprocess.CalledProcessError):
        commit = "unknown"
    try:
        status = subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=ROOT, env=env, stderr=subprocess.DEVNULL
        )
    except (OSError, subprocess.CalledProcessError):
        status = b""
    return commit, bool(status)


def stage_bundle(bundle, version, commit, dirty):
    scripts = bundle / "scripts"
    scripts.mkdir(parents=True)
    (bundle / ".gitattributes").write_bytes(b"* text=auto eol=lf\n")
    (bundle / "SKILL.md").write_bytes(skill_markdown(version))
    (scripts / "s2o.py").write_bytes(normalized_text(ROOT / "skill" / "scripts" / "s2o.py"))
    package = ROOT / "s2o"
    for directory, subdirs, filenames in os.walk(package):
        if "__pycache__" in subdirs:
            subdirs.remove("__pycache__")
        for name in filenames:
            if name.endswith(".py"):
                source = Path(directory) / name
                destination = scripts / "s2o" / source.relative_to(package)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(normalized_text(source))

    manifest = {
        "name": NAME,
        "version": version,
        "source_commit": commit,
        "source_dirty": dirty,
        "files": file_hashes(bundle)[0],
    }
    (bundle / "MANIFEST.json").write_bytes(
        (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    )


def smoke_test(bundle, cwd, version):
    launcher = bundle / "scripts" / "s2o.py"

    def run(*args):
        result = subprocess.run(
            [sys.executable, "-I", str(launcher), *args], cwd=cwd,
            capture_output=True, encoding="utf-8", errors="replace",
        )
        if result.returncode:
            raise ValueError(f"Smoke test failed for {args[0]} (exit {result.returncode}):\n{result.stderr}{result.stdout}")
        return result.stdout

    if run("--version").strip() != f"s2o {version}":
        raise ValueError("Smoke test returned an unexpected s2o version")

    sample = cwd / "sample-claude.jsonl"
    records = [
        {
            "type": role,
            "sessionId": "s2o-skill-smoke",
            "cwd": str(cwd / "demo-project"),
            "timestamp": f"2026-01-01T00:00:0{index}Z",
            "message": {"role": role, "content": content},
        }
        for index, (role, content) in enumerate(
            [("user", "Explain the sample."), ("assistant", "This is an example session.")]
        )
    ]
    sample.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    vault = cwd / "vault"
    vault.mkdir()
    run("import", str(sample), "--vault", str(vault), "--cluster", "time")
    sessions = vault / "90-Meta" / "sessions"
    claude = sessions / "demo-project" / "Claude"
    if (not any(claude.glob("*/*.md"))
            or not any(claude.glob("*/*.canvas"))
            or not (sessions / "INDEX.md").is_file()):
        raise ValueError("Smoke test did not generate the Claude note, canvas, and INDEX.md")
    headings = (sessions / "INDEX.md").read_text(encoding="utf-8").splitlines()
    if "## demo-project" not in headings or "### Claude" not in headings or "#### 2026-01" not in headings:
        raise ValueError("Smoke test index has no demo-project / Claude / 2026-01 section")
    run("migrate", "--vault", str(vault), "--dry-run")
    if any(path.name == "__pycache__" or path.suffix == ".pyc" for path in bundle.rglob("*")):
        raise ValueError("Smoke test generated bytecode inside the staged skill")


def file_hashes(root):
    """Inventory ordinary files and directories without traversing links or junctions."""
    files = {}
    directories = set()

    def visit(path):
        info = ordinary_stat(path)
        relative = path.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            if path != root:
                directories.add(relative)
            for child in path.iterdir():
                visit(child)
        elif stat.S_ISREG(info.st_mode) and path != root:
            files[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            raise ValueError(f"Expected an ordinary directory or file: {path}")

    if root.exists() or root.is_symlink():
        visit(root)
    return files, directories


def ordinary_stat(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError(f"Refusing to traverse a link or reparse point: {path}")
    return info


def validate_target(target, force, build_only):
    for directory in (*reversed(target.parents), target):
        if directory.parent == directory:
            continue
        try:
            info = ordinary_stat(directory)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Unsafe target path component is not a directory: {directory}")
    resolved = target.resolve()
    skills_root = DEFAULT_TARGET.parent.resolve()
    build_target = ROOT / "dist" / "skill" / NAME
    is_build_target = build_only and target == build_target and resolved == build_target
    if (ROOT.is_relative_to(resolved) or skills_root.is_relative_to(resolved)
            or (resolved.is_relative_to(ROOT) and not is_build_target)):
        raise ValueError(f"Unsafe target would overlap protected source or skills directories: {target}")
    if force:
        return

    owned = False
    manifest = target / "MANIFEST.json"
    if manifest.exists() or manifest.is_symlink():
        ordinary_stat(manifest)
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"Unsafe target manifest in {target}: {error}") from error
        if not isinstance(data, dict) or data.get("name") != NAME:
            raise ValueError(f"Unsafe target: {manifest} does not identify {NAME}")
        owned = True

    markdown = target / "SKILL.md"
    if markdown.exists() or markdown.is_symlink():
        ordinary_stat(markdown)
        lines = markdown.read_text(encoding="utf-8-sig").splitlines()
        end = frontmatter_end(lines)
        if end is not None:
            for line in lines[1:end]:
                key = re.fullmatch(r"""(?:name|"name"|'name')[ \t]*:[ \t]*(.*)""", line)
                if not key:
                    continue
                if not re.fullmatch(r"""(?:session-to-obsidian|"session-to-obsidian"|'session-to-obsidian')(?:[ \t]+#.*)?[ \t]*""", key[1]):
                    raise ValueError(f"Unsafe target: {markdown} names a different skill or has an unsupported name")
                owned = True

    if not owned and resolved.name != NAME:
        raise ValueError(f"Unsafe target: {target}. Use a {NAME} directory, an owned skill, or --force.")


def replace_file(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Replace the directory entry so an existing hard link cannot change another file.
    fd, temporary = tempfile.mkstemp(dir=destination.parent)
    os.close(fd)
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


def compare_bundle(bundle, target, apply, show_details):
    expected, expected_dirs = file_hashes(bundle)
    current, current_dirs = file_hashes(target)
    added = expected.keys() - current.keys()
    updated = {path for path in expected.keys() & current.keys() if expected[path] != current[path]}
    removed = current.keys() - expected.keys()
    stale_dirs = current_dirs - expected_dirs
    unchanged = expected.keys() - added - updated

    if show_details:
        for action, paths in (
            ("added", added), ("updated", updated), ("removed", removed),
            ("removed directory", stale_dirs),
        ):
            for path in sorted(paths):
                print(f"  {action}: {path}")
    if apply:
        expected_paths = {os.path.normcase(path) for path in expected.keys() | expected_dirs}
        blocking_dirs = {path for path in stale_dirs if os.path.normcase(path) in expected_paths}
        blocking_files = {path for path in removed if os.path.normcase(path) in expected_paths}
        # Directory-to-file replacements must also clear the directory's contents.
        for path in removed | stale_dirs:
            if any(parent.as_posix() in blocking_dirs for parent in Path(path).parents):
                (blocking_files if path in removed else blocking_dirs).add(path)
        for path in sorted(blocking_files):
            (target / path).unlink()
        for path in sorted(blocking_dirs, reverse=True):
            (target / path).rmdir()
        changed = added | updated
        manifest = "MANIFEST.json"
        for path in sorted(changed - {manifest}):
            replace_file(bundle / path, target / path)
        for path in sorted(removed - blocking_files):
            (target / path).unlink()
        for path in sorted(stale_dirs - blocking_dirs, reverse=True):
            (target / path).rmdir()
        if manifest in changed:
            replace_file(bundle / manifest, target / manifest)

    print(f"added={len(added)} updated={len(updated)} removed={len(removed)} unchanged={len(unchanged)}"
          f" stale_directories={len(stale_dirs)}")
    return bool(added or updated or removed or stale_dirs)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description=__doc__)
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--target", type=Path, help="skill directory to compare or sync")
    destination.add_argument("--build-only", action="store_true", help="use dist/skill/session-to-obsidian")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="fail if the target differs without writing it")
    mode.add_argument("--dry-run", action="store_true", help="show changes without writing the target")
    parser.add_argument("--no-test", action="store_true", help="skip the isolated smoke test")
    parser.add_argument("--force", action="store_true", help="allow a target with a different name and no skill marker")
    args = parser.parse_args(argv)

    if args.build_only:
        target = ROOT / "dist" / "skill" / NAME
    else:
        target = args.target or Path(os.environ.get("S2O_SKILL_TARGET") or DEFAULT_TARGET)
    target = target.expanduser().absolute()
    apply = not (args.check or args.dry_run)

    try:
        version = project_version()
        if apply:
            validate_target(target, args.force, args.build_only)
        commit, dirty = git_info()
        temp_base = Path(tempfile.gettempdir()).resolve()
        if temp_base.is_relative_to(ROOT):
            temp_base = ROOT.parent
        with tempfile.TemporaryDirectory(prefix="s2o-skill-", dir=temp_base) as temporary:
            cwd = Path(temporary)
            bundle = cwd / NAME
            stage_bundle(bundle, version, commit, dirty)
            if not args.no_test:
                smoke_test(bundle, cwd, version)
            print(f"{NAME} {version} (source commit {commit}) -> {target}")
            drift = compare_bundle(bundle, target, apply, args.check or args.dry_run)
        if apply and not args.build_only:
            print("In myskills, review changes manually with git status and git diff.")
        return int(args.check and drift)
    except (OSError, ValueError, SyntaxError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
