"""Deterministic context-audit pre-checker (embry0.sandbox.context_audit_check, #899)."""

from __future__ import annotations

import json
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
            "package.json": json.dumps({"scripts": {"build": "vite build", "test": "vitest"}}),
            "Makefile": ".PHONY: lint test\nlint:\n\truff check .\ntest:\n\tpytest\n",
            "CLAUDE.md": (
                "# Instructions\n"
                "- Live file: `src/app.py:1` and `docs/guide.md`\n"
                "- Dead file: `src/missing.py:42`\n"
                "- Live link: [Guide](docs/guide.md#section)\n"
                "- Dead link: [Old](docs/removed.md)\n"
                "- External link ignored: [Site](https://example.invalid/foo.md)\n"
                "- Placeholder ignored: `path/to/file.py` and `src/<name>.py`\n"
                "```bash\n"
                "npm run build\n"
                "npm run ghost-script\n"
                "make lint\n"
                "make deploy-missing\n"
                "```\n"
                "```diff\n"
                "-deleted `src/deleted_in_example_diff.py`\n"
                "```\n"
            ),
        },
    )

    result = check_files(tmp_path, ["CLAUDE.md"])
    assert result["files_scanned"] == 1
    assert result["checked"] >= 8
    findings = {(f["kind"], f["ref"]) for f in result["findings"]}
    assert ("dead_path", "src/missing.py") in findings, f"missing dead_path finding: {result}"
    assert ("dead_link", "docs/removed.md") in findings, f"missing dead_link finding: {result}"
    assert ("missing_script", "ghost-script") in findings, f"missing npm script finding: {result}"
    assert ("missing_make_target", "deploy-missing") in findings, f"missing make target finding: {result}"

    # Verify zero false positives on live refs, external URLs, placeholders, and diff fences.
    refs = {f["ref"] for f in result["findings"]}
    assert "src/app.py" not in refs
    assert "docs/guide.md" not in refs
    assert "build" not in refs
    assert "lint" not in refs
    assert "path/to/file.py" not in refs
    assert "src/deleted_in_example_diff.py" not in refs


def test_cli_reads_paths_from_stdin_and_outputs_json(tmp_path: Path) -> None:
    _init_repo(
        tmp_path,
        {
            "AGENTS.md": "See `lib/gone.ts` for details.\n",
        },
    )
    proc = subprocess.run(
        [sys.executable, "-P", "-s", "-m", "embry0.sandbox.context_audit_check", "--json"],
        input="AGENTS.md\n",
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["files_scanned"] == 1
    assert any(f["kind"] == "dead_path" and f["ref"] == "lib/gone.ts" for f in data["findings"])
