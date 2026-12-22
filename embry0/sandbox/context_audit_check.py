"""Deterministic zero-token pre-checker for context-audit jobs (#899).

Runs inside the sandbox container (stdlib only — no third-party dependencies) to
extract and verify mechanical references across repository instruction files:

1. Relative Markdown links ``[label](path/to/doc.md#anchor)``
2. Backticked relative repository file paths `` `src/foo.py:42` ``
3. ``npm run <script>``, ``pnpm run <script>``, ``yarn run <script>`` against
   all repo ``package.json`` files
4. ``make <target>`` against the root ``Makefile``

Usage inside the sandbox::

    git ls-files -- ... | python3 -P -s -m embry0.sandbox.context_audit_check

Prints a concise coverage summary and unresolved findings list (or JSON with
``--json``) so the context-auditor agent can verify and patch findings directly
instead of spending turns writing throwaway grep scripts.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

_MAX_FINDINGS = 200
_MAX_FILE_BYTES = 512_000

_EXTENSIONS = frozenset(
    {
        "py",
        "pyi",
        "js",
        "mjs",
        "cjs",
        "ts",
        "tsx",
        "jsx",
        "go",
        "rs",
        "java",
        "kt",
        "kts",
        "rb",
        "php",
        "cs",
        "swift",
        "scala",
        "c",
        "h",
        "cpp",
        "hpp",
        "sql",
        "md",
        "mdx",
        "rst",
        "txt",
        "yml",
        "yaml",
        "json",
        "toml",
        "ini",
        "cfg",
        "sh",
        "bash",
        "html",
        "htm",
        "css",
        "scss",
        "vue",
        "svelte",
        "xml",
        "tf",
        "hcl",
        "proto",
        "graphql",
        "dockerfile",
    }
)

_PLACEHOLDER_PREFIXES = ("path/to/", "foo/", "bar/", "baz/", "example/", "your-", "my-", "some/")

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})([^\n]*)$")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_NPM_SCRIPT_RE = re.compile(r"\b(?:npm|pnpm|yarn)\s+run\s+([A-Za-z0-9][A-Za-z0-9:_.-]*)\b")
_MAKE_TARGET_RE = re.compile(r"(?:^|[;&|]\s*|`|\s)make\s+((?:-[A-Za-z0-9]+\s+)*)([A-Za-z0-9][A-Za-z0-9_.-]*)\b")
_MAKE_DEF_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(?!=)")


def _tracked_files(root: Path) -> set[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=True,
            timeout=15,
        )
        return {entry.decode("utf-8", "replace") for entry in proc.stdout.split(b"\x00") if entry}
    except (OSError, subprocess.SubprocessError):
        return set()


def _load_npm_scripts(root: Path, tracked: set[str]) -> set[str] | None:
    candidates = [p for p in tracked if p == "package.json" or p.endswith("/package.json")]
    if not candidates and (root / "package.json").is_file():
        candidates = ["package.json"]
    if not candidates:
        return None
    scripts: set[str] = set()
    found_any = False
    for rel in candidates:
        if "node_modules/" in rel:
            continue
        try:
            raw = json.loads((root / rel).read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict) and isinstance(raw.get("scripts"), dict):
            found_any = True
            scripts.update(str(k) for k in raw["scripts"] if isinstance(k, str))
    return scripts if found_any else None


def _load_make_targets(root: Path) -> set[str] | None:
    makefile = root / "Makefile"
    if not makefile.is_file():
        return None
    targets: set[str] = set()
    try:
        text = makefile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        m = _MAKE_DEF_RE.match(line)
        if m:
            name = m.group(1)
            if not name.startswith("."):
                targets.add(name)
    return targets


def _path_exists(root: Path, inst_parent: Path, raw_path: str, tracked: set[str]) -> bool:
    norm = raw_path.lstrip("./")
    if norm in tracked:
        return True
    if (root / norm).exists():
        return True
    if (inst_parent / raw_path).exists():
        return True
    return False


def _looks_like_repo_path(token: str) -> str | None:
    """Return normalized relative path if ``token`` looks like a repo file path, else None."""
    cleaned = token.strip()
    if not cleaned or any(ch in cleaned for ch in (" ", "\t", "*", "?", "[", "]", "<", ">", "{", "}", "$", "|")):
        return None
    if cleaned.startswith(("/", "~", "http://", "https://", "file://", "mailto:", "git@")):
        return None
    # Strip trailing :line or :line-line or #Lline
    cleaned = re.sub(r"(?::\d+(?:-\d+)?|#L\d+(?:-L?\d+)?)$", "", cleaned)
    cleaned = cleaned.lstrip("./")
    if "/" not in cleaned or ".." in cleaned.split("/"):
        return None
    lower = cleaned.lower()
    if any(lower.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES):
        return None
    if "your_" in lower or "example_" in lower:
        return None
    basename = cleaned.rsplit("/", 1)[-1]
    if "." not in basename:
        return None
    ext = basename.rsplit(".", 1)[-1].lower()
    if ext not in _EXTENSIONS:
        return None
    return cleaned


def _normalize_link_target(target: str) -> str | None:
    cleaned = target.strip().strip("<>")
    if not cleaned or cleaned.startswith(("#", "http://", "https://", "mailto:", "data:", "tel:", "javascript:")):
        return None
    if any(ch in cleaned for ch in ("<", ">", "{", "}", "$", "*")):
        return None
    cleaned = cleaned.split("#", 1)[0].split("?", 1)[0]
    if not cleaned or cleaned.startswith("/"):
        return None
    return cleaned


def check_files(root: Path, rel_paths: Iterable[str]) -> dict[str, Any]:
    """Deterministically verify references across ``rel_paths`` inside ``root``."""
    root = root.resolve()
    tracked = _tracked_files(root)
    npm_scripts = _load_npm_scripts(root, tracked)
    make_targets = _load_make_targets(root)

    findings: list[dict[str, Any]] = []
    seen_finding_keys: set[tuple[str, int, str, str]] = set()
    files_scanned = 0
    checked = 0
    resolved = 0

    def record(file_path: str, line_no: int, kind: str, ref: str, detail: str) -> None:
        key = (file_path, line_no, kind, ref)
        if key in seen_finding_keys:
            return
        seen_finding_keys.add(key)
        findings.append({"location": f"{file_path}:{line_no}", "kind": kind, "ref": ref, "detail": detail})

    for raw_rel in rel_paths:
        rel = raw_rel.strip()
        if not rel:
            continue
        full = root / rel
        if not full.is_file():
            continue
        try:
            if full.stat().st_size > _MAX_FILE_BYTES:
                continue
            lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue

        files_scanned += 1
        parent = full.parent
        in_fence: str | None = None
        fence_lang = ""

        for line_no, line in enumerate(lines, start=1):
            fence_match = _FENCE_RE.match(line)
            if fence_match:
                marker, info = fence_match.group(1), fence_match.group(2).strip().lower()
                if in_fence is None:
                    in_fence = marker[0]
                    fence_lang = info.split()[0] if info else ""
                elif marker[0] == in_fence and not info:
                    in_fence = None
                    fence_lang = ""
                continue

            if in_fence is not None and fence_lang in ("diff", "patch"):
                continue

            # 1. Relative Markdown links (outside code fences)
            if in_fence is None:
                for m in _MD_LINK_RE.finditer(line):
                    target = _normalize_link_target(m.group(1))
                    if target is None:
                        continue
                    checked += 1
                    if _path_exists(root, parent, target, tracked):
                        resolved += 1
                    else:
                        record(rel, line_no, "dead_link", target, "relative Markdown link target does not exist")

            # 2. Backticked relative repo file paths (outside code fences)
            if in_fence is None:
                for m in _BACKTICK_RE.finditer(line):
                    candidate = _looks_like_repo_path(m.group(1))
                    if candidate is None:
                        continue
                    checked += 1
                    if _path_exists(root, parent, candidate, tracked):
                        resolved += 1
                    else:
                        record(rel, line_no, "dead_path", candidate, "referenced file path does not exist in repo")

            # 3. npm / pnpm / yarn scripts
            if npm_scripts is not None:
                for m in _NPM_SCRIPT_RE.finditer(line):
                    script = m.group(1)
                    checked += 1
                    if script in npm_scripts:
                        resolved += 1
                    else:
                        record(rel, line_no, "missing_script", script, "script not found in any package.json")

            # 4. make targets
            if make_targets is not None:
                for m in _MAKE_TARGET_RE.finditer(line):
                    target = m.group(2)
                    if "=" in target:
                        continue
                    checked += 1
                    if target in make_targets:
                        resolved += 1
                    else:
                        record(rel, line_no, "missing_make_target", target, "target not found in root Makefile")

    truncated = max(0, len(findings) - _MAX_FINDINGS)
    return {
        "files_scanned": files_scanned,
        "checked": checked,
        "resolved": resolved,
        "unresolved": len(findings),
        "truncated": truncated,
        "findings": findings[:_MAX_FINDINGS],
    }


def format_report(result: dict[str, Any]) -> str:
    lines = [
        f"Files scanned: {result['files_scanned']}",
        f"References checked: {result['checked']} (resolved: {result['resolved']}, unresolved: {result['unresolved']})",
    ]
    if not result["findings"]:
        lines.append("No unresolved mechanical references found.")
        return "\n".join(lines)
    lines.append("")
    lines.append("| Location | Kind | Reference | Detail |")
    lines.append("|---|---|---|---|")
    for item in result["findings"]:
        lines.append(f"| `{item['location']}` | `{item['kind']}` | `{item['ref']}` | {item['detail']} |")
    if result["truncated"]:
        lines.append(f"\n({result['truncated']} additional findings omitted.)")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic context-audit reference pre-checker.")
    parser.add_argument("files", nargs="*", help="Instruction file paths (reads stdin line-by-line if omitted).")
    parser.add_argument("--root", default=".", help="Repository root directory (default: current directory).")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON instead of a Markdown table.")
    args = parser.parse_args(argv)

    paths = list(args.files)
    if not paths and not sys.stdin.isatty():
        paths = [line.strip() for line in sys.stdin if line.strip()]

    result = check_files(Path(os.fspath(args.root)), paths)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
