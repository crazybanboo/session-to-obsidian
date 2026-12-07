import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys

import pytest

from s2o import __version__
from s2o.cli import main


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def project(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    shutil.copy2(ROOT / "pyproject.toml", source)
    for directory in ("s2o", "skill", "scripts"):
        shutil.copytree(ROOT / directory, source / directory, ignore=shutil.ignore_patterns("__pycache__"))
    return source


def sync(project, *args):
    return subprocess.run(
        [sys.executable, str(project / "scripts" / "sync_skill.py"), *map(str, args)],
        cwd=project.parent,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


def test_cli_version(capsys):
    for flag in ("--version", "-V"):
        with pytest.raises(SystemExit) as error:
            main([flag])
        assert error.value.code == 0
        assert capsys.readouterr().out == f"s2o {__version__}\n"


def test_build_only(project, monkeypatch):
    elsewhere = project.parent / "must-not-be-created"
    monkeypatch.setenv("S2O_SKILL_TARGET", str(elsewhere))
    monkeypatch.setenv("PYTHONPATH", str(project))
    markdown = '# title\n\nmetadata:\n  version: "body value"\n'
    (project / "skill" / "SKILL.md").write_text(
        '---\nname: session-to-obsidian\nmetadata:\n  version: "old" # tag\n---\n' + markdown,
        encoding="utf-8",
    )
    (project / "s2o" / "__pycache__").mkdir()
    (project / "s2o" / "__pycache__" / "exclude.py").touch()
    (project / "s2o" / "exclude.pyc").touch()
    (project / "s2o" / "exclude.txt").touch()

    result = sync(project, "--build-only")
    assert result.returncode == 0, result.stderr
    assert not elsewhere.exists()

    bundle = project / "dist" / "skill" / "session-to-obsidian"
    assert bundle.joinpath("SKILL.md").read_text(encoding="utf-8") == (
        f'---\nname: session-to-obsidian\nmetadata:\n  version: "{__version__}" # tag\n---\n' + markdown
    )
    assert bundle.joinpath("scripts/s2o/adapters/claude.py").is_file()
    assert not list(bundle.rglob("__pycache__"))
    assert not list(bundle.rglob("exclude.*"))
    manifest_path = bundle / "MANIFEST.json"
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    assert raw.endswith(b"\n")
    assert manifest["version"] == __version__
    assert manifest["name"] == bundle.name
    assert manifest["source_commit"] == "unknown"
    assert manifest["source_dirty"] is False
    assert manifest["files"] == {
        path.relative_to(bundle).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in bundle.rglob("*")
        if path.is_file() and path != manifest_path
    }
    assert raw == (json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def test_sync_idempotence_and_drift(project, tmp_path):
    target = tmp_path / "session-to-obsidian"
    (project / "skill" / "SKILL.md").write_bytes(
        f'---\nname: session-to-obsidian\nmetadata:\n  version: "{__version__}"\n---\n\n# Sample\n'.encode("utf-8")
    )
    result = sync(project, "--target", target)
    assert result.returncode == 0, result.stderr
    markdown = target / "SKILL.md"
    assert markdown.read_bytes() == (project / "skill" / "SKILL.md").read_bytes()
    mtimes = {path: path.stat().st_mtime_ns for path in target.rglob("*") if path.is_file()}

    for args in ((), ("--check",)):
        result = sync(project, "--target", target, *args)
        assert result.returncode == 0, result.stderr
        assert "added=0 updated=0 removed=0 unchanged=" in result.stdout
    assert {path: path.stat().st_mtime_ns for path in mtimes} == mtimes

    stale = target / "legacy" / "notes" / "old.txt"
    stale.parent.mkdir(parents=True)
    stale.touch()
    markdown.write_text("manually edited", encoding="utf-8")

    result = sync(project, "--target", target, "--check")
    assert result.returncode == 1, result.stderr
    assert "updated: SKILL.md" in result.stdout
    assert "removed: legacy/notes/old.txt" in result.stdout

    result = sync(project, "--target", target, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "added=0 updated=1 removed=1" in result.stdout
    assert markdown.read_text(encoding="utf-8") == "manually edited"
    assert stale.is_file()

    result = sync(project, "--target", target)
    assert result.returncode == 0, result.stderr
    assert not (target / "legacy").exists()
    assert markdown.read_bytes() == (project / "skill" / "SKILL.md").read_bytes()


def test_unsafe_target_is_rejected(project, tmp_path):
    unsafe = tmp_path / "skills"
    sibling = unsafe / "another-skill" / "SKILL.md"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("keep me", encoding="utf-8")

    result = sync(project, "--target", unsafe)
    assert result.returncode == 1
    assert "Unsafe target" in result.stderr
    assert sibling.read_text(encoding="utf-8") == "keep me"
    assert not (unsafe / "MANIFEST.json").exists()


def test_version_mismatch_is_rejected(project):
    (project / "s2o" / "__init__.py").write_text('__version__ = "0.0.0"\n', encoding="utf-8")
    result = sync(project, "--build-only", "--no-test")
    assert result.returncode == 1
    assert "Version mismatch" in result.stderr
    assert not (project / "dist").exists()


@pytest.mark.parametrize(("filename", "content"), [
    ("SKILL.md", '---\nname: "archify"\n---\n'),
    ("MANIFEST.json", '{"name": "archify"}'),
    ("MANIFEST.json", "invalid JSON"),
])
def test_sibling_skill_is_protected(project, tmp_path, filename, content):
    target = tmp_path / "session-to-obsidian"
    target.mkdir()
    (target / filename).write_text(content, encoding="utf-8")
    (target / "data.txt").touch()
    before = {path.name: path.read_bytes() for path in target.iterdir()}
    result = sync(project, "--no-test", "--target", target)
    assert result.returncode == 1
    assert "Unsafe target" in result.stderr
    assert {path.name: path.read_bytes() for path in target.iterdir()} == before


def test_source_subdirectory_is_protected_even_with_force(project):
    package = project / "s2o"
    before = {path: path.read_bytes() for path in package.rglob("*.py")}
    result = sync(project, "--no-test", "--target", package, "--force")
    assert result.returncode == 1
    assert "Unsafe target" in result.stderr
    assert {path: path.read_bytes() for path in package.rglob("*.py")} == before


def test_custom_target_cannot_use_build_destination_even_with_force(project):
    target = project / "dist" / "skill" / "session-to-obsidian"
    result = sync(project, "--no-test", "--target", target, "--force")
    assert result.returncode == 1
    assert "Unsafe target" in result.stderr
    assert not target.exists()


def test_build_rejects_linked_destination_ancestor(project, tmp_path):
    redirected = tmp_path / "redirected"
    redirected.mkdir()
    try:
        (project / "dist").symlink_to(redirected, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Directory symlinks unavailable: {error}")
    result = sync(project, "--build-only", "--no-test", "--force")
    assert result.returncode == 1
    assert "link or reparse point" in result.stderr
    assert not list(redirected.iterdir())


def test_build_only_rejects_target(project, tmp_path):
    result = sync(project, "--build-only", "--target", tmp_path / "custom")
    assert result.returncode == 2
    assert "not allowed with argument" in result.stderr


@pytest.mark.parametrize("markdown", [
    "metadata:\n  version: '0.3.0'\n",
    "---\nmetadata:\n  version: '0.3.0'\n",
    "---\nname: session-to-obsidian\n---\n",
    "---\nmetadata:\n  version: [0, 3, 0]\n---\n",
    "---\nmetadata:\n  nested:\n    version: '0.3.0'\n---\n",
])
def test_metadata_version_is_required(project, markdown):
    (project / "skill" / "SKILL.md").write_text(markdown, encoding="utf-8")
    result = sync(project, "--build-only", "--no-test")
    assert result.returncode == 1
    assert "metadata.version" in result.stderr
    assert not (project / "dist").exists()


def test_line_endings_do_not_change_bundle_hashes(project):
    sources = [project / "s2o" / "cli.py", project / "skill" / "SKILL.md", project / "skill" / "scripts" / "s2o.py"]
    canonical = [path.read_bytes().replace(b"\r\n", b"\n") for path in sources]
    for path, data in zip(sources, canonical):
        path.write_bytes(data)
    result = sync(project, "--build-only")
    assert result.returncode == 0, result.stderr
    bundle = project / "dist" / "skill" / "session-to-obsidian"
    manifest = (bundle / "MANIFEST.json").read_bytes()
    for path, data in zip(sources, canonical):
        path.write_bytes(data.replace(b"\n", b"\r", 1).replace(b"\n", b"\r\n"))
    result = sync(project, "--build-only")
    assert result.returncode == 0, result.stderr
    assert (bundle / "MANIFEST.json").read_bytes() == manifest
    for relative in ("scripts/s2o/cli.py", "SKILL.md", "scripts/s2o.py"):
        assert b"\r" not in (bundle / relative).read_bytes()
    isolated = subprocess.run(
        [sys.executable, "-I", str(bundle / "scripts" / "s2o.py"), "--version"],
        cwd=project.parent, capture_output=True, encoding="utf-8", check=True,
    )
    assert isolated.stdout.strip() == f"s2o {__version__}"
    assert not list(bundle.rglob("__pycache__"))


@pytest.mark.skipif(shutil.which("git") is None, reason="Git is needed for the provenance test")
def test_git_provenance(project, tmp_path):
    def git(*args):
        result = subprocess.run(
            ["git", *args], cwd=project, capture_output=True, encoding="utf-8", check=True,
        )
        return result.stdout.strip()

    git("init")
    git("add", ".")
    git("-c", "user.name=Skill Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={tmp_path / 'no-hooks'}",
        "commit", "-m", "Test provenance")
    head = git("rev-parse", "--short", "HEAD")
    target = tmp_path / "session-to-obsidian"
    probe = project / "dirty-probe"
    probe.touch()
    for dirty in (True, False):
        if not dirty:
            probe.unlink()
        result = sync(project, "--target", target, "--no-test")
        assert result.returncode == 0, result.stderr
        manifest = json.loads((target / "MANIFEST.json").read_bytes())
        assert manifest["source_commit"] == head
        assert manifest["source_dirty"] is dirty


@pytest.mark.skipif(shutil.which("git") is None, reason="Git is needed for the checkout test")
def test_autocrlf_checkout_has_no_drift(project, tmp_path):
    repo = tmp_path / "skills"
    repo.mkdir()

    def git(*args):
        result = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, encoding="utf-8", check=True,
        )
        return result.stdout.strip()

    git("init")
    git("config", "core.autocrlf", "true")
    target = repo / "session-to-obsidian"
    result = sync(project, "--target", target)
    assert result.returncode == 0, result.stderr
    git("add", ".")
    git("-c", "user.name=Skill Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={tmp_path / 'no-hooks'}",
        "commit", "-m", "Track bundled skill")
    for path in git("ls-files").splitlines():
        (repo / path).unlink()
    git("checkout-index", "--all", "--force")
    assert (target / ".gitattributes").read_bytes() == b"* text=auto eol=lf\n"
    result = sync(project, "--target", target, "--check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "added=0 updated=0 removed=0" in result.stdout


def test_stale_files_survive_failed_write(tmp_path, monkeypatch):
    sync_script = runpy.run_path(str(ROOT / "scripts" / "sync_skill.py"))
    bundle, target = tmp_path / "bundle", tmp_path / "target"
    bundle.mkdir()
    target.mkdir()
    (bundle / "new").touch()
    old = target / "obsolete" / "old"
    old.parent.mkdir()
    old.touch()

    def failing_replace(source, destination):
        raise OSError("test write failure")

    with monkeypatch.context() as patch:
        patch.setattr("os.replace", failing_replace)
        with pytest.raises(OSError, match="test write failure"):
            sync_script["compare_bundle"](bundle, target, apply=True, show_details=False)
    assert old.is_file()
    assert list(target.iterdir()) == [old.parent]


def test_installed_manifest_survives_failed_payload_write(project, tmp_path, monkeypatch):
    compare = runpy.run_path(str(ROOT / "scripts" / "sync_skill.py"))["compare_bundle"]
    target = tmp_path / "session-to-obsidian"
    result = sync(project, "--target", target, "--no-test")
    assert result.returncode == 0, result.stderr
    old_manifest = (target / "MANIFEST.json").read_bytes()

    launcher = project / "skill" / "scripts" / "s2o.py"
    launcher.write_bytes(launcher.read_bytes() + b"\n# New payload.\n")
    result = sync(project, "--build-only", "--no-test")
    assert result.returncode == 0, result.stderr
    bundle = project / "dist" / "skill" / target.name
    assert (bundle / "MANIFEST.json").read_bytes() != old_manifest

    replace = os.replace

    def fail_payload(source, destination):
        if destination == target / "scripts" / "s2o.py":
            raise OSError("payload locked")
        replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr("os.replace", fail_payload)
        with pytest.raises(OSError, match="payload locked"):
            compare(bundle, target, apply=True, show_details=False)
    assert (target / "MANIFEST.json").read_bytes() == old_manifest


def test_sync_handles_path_kind_conflicts(project, tmp_path):
    target = tmp_path / "session-to-obsidian"
    (target / "SKILL.md" / "stale").mkdir(parents=True)
    (target / "scripts").touch()
    result = sync(project, "--target", target, "--force", "--no-test")
    assert result.returncode == 0, result.stderr
    assert (target / "SKILL.md").is_file()
    assert (target / "scripts" / "s2o.py").is_file()


def test_python_310_version_fallback():
    fallback = runpy.run_path(str(ROOT / "scripts" / "sync_skill.py"))["fallback_project_version"]
    assert fallback((ROOT / "pyproject.toml").read_text(encoding="utf-8")) == __version__
    assert fallback(
        "[other]\n"
        "description = '''\n[project]\nversion = 'wrong'\n'''\n"
        " [project] # comment with '''\n"
        "description = \"[project] # a string\"\n"
        "version = '0.3.0' # release\n"
        "[project.scripts]\nversion = 'wrong'\n"
    ) == "0.3.0"
    assert fallback("[project]\n# version = 'wrong'\n[project.scripts]\nversion = 'wrong'\n") is None
