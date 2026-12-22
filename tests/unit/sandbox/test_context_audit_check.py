"""Deterministic context-audit pre-checker (embry0.sandbox.context_audit_check, #899)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from embry0.sandbox.context_audit_check import check_files


def _init_repo(tmp_path: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)


def test_detects_dead_paths_links_npm_scripts_and_make_targets(tmp_path: Path) -> None:
    _init_repo(
        tmp_path,
        {
            "src/app.py": "print('ok')\n",
            "docs/guide.md": "# Guide\n",
            ".github/workflows/ci.yml": "name: ci\n",
            "infra/Dockerfile": "FROM alpine\n",
            "package.json": json.dumps({"scripts": {"build": "vite build", "test": "vitest"}}),
            "Makefile": ".PHONY: lint test\nlint test:\n\truff check .\n",
            "CLAUDE.md": (
                "# Instructions\n"
                "Do not make any changes without tests; make sure CI passes; use npm run in CI.\n"
                "- Live files: `src/app.py:1`, `docs/guide.md`, `.github/workflows/ci.yml`, `infra/Dockerfile`\n"
                "- Dead file: `src/missing.py:42`\n"
                "- Live link: [Guide](docs/guide.md#section)\n"
                "- Dead link: [Old](docs/removed.md)\n"
                "- Code-labeled link (checked once): [`src/also-missing.py`](src/also-missing.py)\n"
                "- External code-labeled link ignored: [`src/remote.py`](https://example.invalid/foo.py)\n"
                "- Link inside inline code ignored: `[Fake](docs/not-a-link.md)`\n"
                "- Double backtick span before path: ``foo`` `src/after-double.py`\n"
                "- Inline triple backticks do not open a fence: ```src/app.py```\n"
                "- Placeholder ignored: `path/to/file.py` and `src/<name>.py`\n"
                "````markdown\n"
                "```bash\n"
                "# nested 3-backtick fence inside 4-backtick block\n"
                "```\n"
                "````\n"
                "- After 4-backtick fence (must still be checked): `src/after-four-ticks.py`\n"
                "```bash\n"
                "# make sure comments are ignored\n"
                "npm run build\n"
                "npm run ghost-script\n"
                "make lint\n"
                "make FOO=bar test\n"
                "make -C sub other-target\n"
                "make -j 4 deploy-missing\n"
                "```\n"
                "```diff\n"
                "-deleted `src/deleted_in_example_diff.py`\n"
                "```\n"
            ),
        },
    )

    result = check_files(tmp_path, ["CLAUDE.md"])
    assert result["files_scanned"] == 1
    assert result["resolved"] + result["unresolved"] == result["checked"], "count arithmetic must hold"
    findings = {(f["kind"], f["ref"]) for f in result["findings"]}
    assert ("dead_path", "src/missing.py") in findings, f"missing dead_path finding: {result}"
    assert ("dead_link", "docs/removed.md") in findings, f"missing dead_link finding: {result}"
    assert ("dead_link", "src/also-missing.py") in findings, f"missing code-labeled link finding: {result}"
    assert ("dead_path", "src/also-missing.py") not in findings, "code-labeled link must not double-count as dead_path"
    assert ("dead_path", "src/after-double.py") in findings, "double-backtick span must not desync parser"
    assert ("dead_path", "src/after-four-ticks.py") in findings, "4-backtick fence must close properly"
    assert ("missing_script", "ghost-script") in findings, f"missing npm script finding: {result}"
    assert ("missing_make_target", "deploy-missing") in findings, f"missing make target finding: {result}"

    # Verify zero false positives on dotfiles, prose, VAR=val, -C, multi-target rules, external links, diffs.
    refs = {f["ref"] for f in result["findings"]}
    for must_not_flag in (
        "src/app.py",
        "docs/guide.md",
        ".github/workflows/ci.yml",
        "infra/Dockerfile",
        "src/remote.py",
        "docs/not-a-link.md",
        "build",
        "lint",
        "test",
        "any",
        "sure",
        "in",
        "FOO",
        "sub",
        "other-target",
        "4",
        "path/to/file.py",
        "src/deleted_in_example_diff.py",
    ):
        assert must_not_flag not in refs, f"false positive on {must_not_flag!r}: {result['findings']}"


def test_relative_links_and_path_traversal_containment(tmp_path: Path) -> None:
    """#899 review fixes:
    1) Nested relative Markdown links resolve strictly against the containing file's directory.
    2) Symlinks and ../ traversals escaping --root are never read or marked resolved.
    """
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    repo = tmp_path / "repo"
    _init_repo(
        repo,
        {
            "README.md": "# Root\n",
            "docs/guide.md": "# Guide\n",
            "docs/sub/CLAUDE.md": (
                "- Wrong relative depth (docs/guide.md exists at root, NOT docs/sub/docs/guide.md): "
                "[Bad](docs/guide.md)\n"
                "- Correct relative link: [Good](../guide.md)\n"
                "- Escaping repo root must NOT resolve: [Escape](../../../outside.txt)\n"
            ),
        },
    )
    escape_link = repo / "ESCAPE.md"
    escape_link.symlink_to(outside)

    result = check_files(repo, ["docs/sub/CLAUDE.md", "ESCAPE.md", "../outside.txt"])
    assert result["files_scanned"] == 1, "symlink/traversal outside repo root must never be scanned"
    findings = {(f["kind"], f["ref"]) for f in result["findings"]}
    assert ("dead_link", "docs/guide.md") in findings, "nested bad relative link must not fall back to repo root"
    assert ("dead_link", "../../../outside.txt") in findings, "link escaping repo root must be flagged dead"
    assert ("dead_link", "../guide.md") not in findings, "valid parent-dir relative link must resolve"


def test_cli_reads_paths_from_stdin_and_outputs_json(tmp_path: Path) -> None:
    _init_repo(
        tmp_path,
        {
            "AGENTS.md": "See `lib/gone.ts` for details.\n",
        },
    )
    repo_root = str(Path(__file__).resolve().parents[3])
    proc = subprocess.run(
        [sys.executable, "-P", "-s", "-m", "embry0.sandbox.context_audit_check", "--json"],
        input="AGENTS.md\n",
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": repo_root},
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["files_scanned"] == 1
    assert any(f["kind"] == "dead_path" and f["ref"] == "lib/gone.ts" for f in data["findings"])
