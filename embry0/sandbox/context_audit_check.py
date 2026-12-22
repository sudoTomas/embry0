"""Deterministic zero-token pre-checker for context-audit jobs (#899).

Runs inside the sandbox container (stdlib only — no third-party dependencies) to
extract and verify mechanical references across repository instruction files:

1. Relative Markdown links ``[label](path/to/doc.md#anchor)`` (resolved strictly
   relative to the containing instruction file, confined to the repo root)
2. Backticked relative repository file paths `` `src/foo.py:42` ``
3. ``npm run <script>``, ``pnpm run <script>``, ``yarn run <script>`` inside
   fenced code blocks and inline code spans against all repo ``package.json`` files
4. ``make <target>`` inside fenced code blocks and inline code spans against the
   root ``Makefile``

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
import shlex
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote

_MAX_FINDINGS = 200
_MAX_FILE_BYTES = 512_000
_MAX_WALK_FILES = 50_000
_SKIPPED_WALK_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "build", "dist", "vendor", "__pycache__"})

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

_EXACT_FILENAMES = frozenset({"dockerfile", "makefile"})

_PLACEHOLDER_PREFIXES = ("path/to/", "foo/", "bar/", "baz/", "example/", "your-", "my-", "some/")

_FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})([^\n]*)")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_NPM_SCRIPT_RE = re.compile(r"(?:^|[;&|]\s*|\s)(?:npm|pnpm|yarn)\s+run\s+([A-Za-z0-9][A-Za-z0-9:_.-]*)\b")
_MAKE_DEF_RE = re.compile(r"^([A-Za-z0-9_.\s-]+?)\s*:(?!=)")
_MAKE_TARGET_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_MAKE_OTHER_FILE_FLAGS = frozenset({"-C", "-f", "--directory", "--file", "--makefile"})
_MAKE_VALUE_FLAGS = frozenset(
    {"-j", "-l", "-o", "-W", "-I", "--jobs", "--load-average", "--old-file", "--what-if", "--include-dir"}
)
_SHELL_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||[;|])\s*")


def _strip_dot_slash(path: str) -> str:
    """Strip leading exact ``./`` prefixes without corrupting hidden dotfiles or ``../``."""
    while path.startswith("./"):
        path = path[2:]
    return path


def _safe_under_root(root: Path, candidate: Path) -> Path | None:
    """Resolve ``candidate`` and return it only if it lies strictly inside ``root``."""
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root):
        return None
    return resolved


def _read_text_safe(root: Path, candidate: Path) -> str | None:
    resolved = _safe_under_root(root, candidate)
    if resolved is None or not resolved.is_file():
        return None
    try:
        if resolved.stat().st_size > _MAX_FILE_BYTES:
            return None
        raw = resolved.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    return raw.decode("utf-8", errors="replace")


def _repo_files(root: Path) -> set[str]:
    """Walk ``root`` directly (no subprocess) to collect relative file paths within ``root``."""
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in _SKIPPED_WALK_DIRS]
        rel_dir = Path(dirpath).relative_to(root)
        for name in filenames:
            rel = name if rel_dir == Path(".") else (rel_dir / name).as_posix()
            found.add(rel)
            if len(found) >= _MAX_WALK_FILES:
                return found
    return found


def _load_npm_scripts(root: Path, tracked: set[str]) -> set[str] | None:
    candidates = [p for p in tracked if p == "package.json" or p.endswith("/package.json")]
    if not candidates and (root / "package.json").is_file():
        candidates = ["package.json"]
    if not candidates:
        return None
    scripts: set[str] = set()
    found_any = False
    for rel in candidates:
        if "node_modules" in Path(rel).parts:
            continue
        text = _read_text_safe(root, root / rel)
        if text is None:
            continue
        try:
            raw = json.loads(text)
        except ValueError:
            continue
        if isinstance(raw, dict) and isinstance(raw.get("scripts"), dict):
            found_any = True
            scripts.update(str(k) for k in raw["scripts"] if isinstance(k, str))
    return scripts if found_any else None


def _load_make_targets(root: Path) -> set[str] | None:
    text = _read_text_safe(root, root / "Makefile")
    if text is None:
        return None
    targets: set[str] = set()
    for line in text.splitlines():
        if not line or line[0].isspace() or line.startswith("#"):
            continue
        m = _MAKE_DEF_RE.match(line)
        if m:
            for name in m.group(1).split():
                if name and not name.startswith(".") and "%" not in name:
                    targets.add(name)
    return targets


def _link_target_exists(root: Path, inst_parent: Path, raw_path: str) -> bool:
    """Resolve a Markdown link strictly relative to ``inst_parent`` within ``root``."""
    resolved = _safe_under_root(root, inst_parent / raw_path)
    return resolved is not None and resolved.exists()


def _repo_path_exists(root: Path, inst_parent: Path, candidate: str, tracked: set[str]) -> bool:
    norm = _strip_dot_slash(candidate)
    if norm in tracked:
        return True
    under_root = _safe_under_root(root, root / norm)
    if under_root is not None and under_root.exists():
        return True
    under_parent = _safe_under_root(root, inst_parent / norm)
    return under_parent is not None and under_parent.exists()


def _looks_like_repo_path(token: str) -> str | None:
    """Return normalized relative path if ``token`` looks like a repo file path, else None."""
    cleaned = token.strip()
    if not cleaned or any(ch in cleaned for ch in (" ", "\t", "*", "?", "[", "]", "<", ">", "{", "}", "$", "|")):
        return None
    if cleaned.startswith(("/", "~", "git@")) or _SCHEME_RE.match(cleaned):
        return None
    # Strip trailing :line or :line-line or #Lline
    cleaned = re.sub(r"(?::\d+(?:-\d+)?|#L\d+(?:-L?\d+)?)$", "", cleaned)
    cleaned = _strip_dot_slash(cleaned)
    parts = cleaned.split("/")
    if len(parts) < 2 or ".." in parts:
        return None
    lower = cleaned.lower()
    if any(lower.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES):
        return None
    if "your_" in lower or "example_" in lower:
        return None
    basename = parts[-1]
    if basename.lower() in _EXACT_FILENAMES:
        return cleaned
    if "." not in basename:
        return None
    ext = basename.rsplit(".", 1)[-1].lower()
    if ext not in _EXTENSIONS:
        return None
    return cleaned


def _normalize_link_target(target: str) -> str | None:
    cleaned = target.strip().strip("<>")
    if not cleaned or cleaned.startswith("#") or _SCHEME_RE.match(cleaned):
        return None
    if any(ch in cleaned for ch in ("<", ">", "{", "}", "$", "*")):
        return None
    cleaned = unquote(cleaned.split("#", 1)[0].split("?", 1)[0])
    if not cleaned or cleaned.startswith("/"):
        return None
    lower = _strip_dot_slash(cleaned).lower()
    if any(lower.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES):
        return None
    return cleaned


def _closing_backticks(line: str, start: int, length: int) -> int:
    """Index of the first exact run of ``length`` backticks at or after ``start``; -1 if none."""
    i, n = start, len(line)
    while i < n:
        if line[i] != "`":
            i += 1
            continue
        end = i
        while end < n and line[end] == "`":
            end += 1
        if end - i == length:
            return i
        i = end
    return -1


def _scan_inline_elements(line: str) -> list[tuple[str, str]]:
    """Extract non-overlapping CommonMark inline ``code`` spans and Markdown ``link`` targets.

    Code spans inside a Markdown link's ``[label]`` are consumed as part of the link so
    ``[`src/a.py`](src/a.py)`` is checked once as a link, never double-counted as a backtick path,
    and link syntax inside inline code `` `[x](y)` `` is never mistaken for a link.
    """
    elements: list[tuple[str, str]] = []
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            end = i
            while end < n and line[end] == "`":
                end += 1
            tick_len = end - i
            closer = _closing_backticks(line, end, tick_len)
            if closer >= 0:
                elements.append(("code", line[end:closer]))
                i = closer + tick_len
                continue
            i = end
            continue
        if ch == "[" and (i == 0 or line[i - 1] != "!"):
            # Scan balanced label (allowing inline code spans inside [label]).
            j = i + 1
            depth = 1
            while j < n and depth > 0:
                if line[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if line[j] == "`":
                    e = j
                    while e < n and line[e] == "`":
                        e += 1
                    c = _closing_backticks(line, e, e - j)
                    j = c + (e - j) if c >= 0 else e
                    continue
                if line[j] == "[":
                    depth += 1
                elif line[j] == "]":
                    depth -= 1
                j += 1
            if depth == 0 and j < n and line[j] == "(":
                k = j + 1
                pdepth = 1
                while k < n and pdepth > 0:
                    if line[k] == "\\" and k + 1 < n:
                        k += 2
                        continue
                    if line[k] == "(":
                        pdepth += 1
                    elif line[k] == ")":
                        pdepth -= 1
                    k += 1
                if pdepth == 0:
                    raw_dest = line[j + 1 : k - 1].strip()
                    # Strip optional title after whitespace: (target "title")
                    dest = raw_dest.split(None, 1)[0] if raw_dest else ""
                    if dest:
                        elements.append(("link", dest))
                    i = k
                    continue
        i += 1
    return elements


def _extract_make_targets(command_text: str) -> list[str]:
    """Extract target names from ``make`` invocations in a shell snippet or inline code span."""
    stripped = command_text.strip()
    if not stripped or stripped.startswith("#"):
        return []
    targets: list[str] = []
    for segment in _SHELL_SPLIT_RE.split(stripped):
        seg = segment.strip()
        if not seg or seg.startswith("#"):
            continue
        try:
            tokens = shlex.split(seg, comments=True)
        except ValueError:
            tokens = seg.split()
        # Skip leading VAR=val env assignments or sudo/env prefixes.
        idx = 0
        while idx < len(tokens) and ("=" in tokens[idx] or tokens[idx] in ("sudo", "env")):
            idx += 1
        if idx >= len(tokens) or tokens[idx] != "make":
            continue
        idx += 1
        skip_next = False
        other_makefile = False
        seg_targets: list[str] = []
        while idx < len(tokens):
            tok = tokens[idx]
            idx += 1
            if skip_next:
                skip_next = False
                continue
            if tok in _MAKE_OTHER_FILE_FLAGS or tok.startswith(("-C", "-f", "--directory=", "--file=", "--makefile=")):
                other_makefile = True
                break
            if tok in _MAKE_VALUE_FLAGS:
                skip_next = True
                continue
            if tok.startswith("-"):
                continue
            if "=" in tok:
                continue
            if _MAKE_TARGET_TOKEN_RE.fullmatch(tok):
                seg_targets.append(tok)
        if not other_makefile:
            targets.extend(seg_targets)
    return targets


def _extract_npm_scripts(command_text: str) -> list[str]:
    """Extract ``npm/pnpm/yarn run <script>`` names from a shell snippet or inline code span."""
    stripped = command_text.strip()
    if not stripped or stripped.startswith("#"):
        return []
    # Drop trailing shell comment portion if unquoted.
    code_part = stripped.split(" #", 1)[0]
    return [m.group(1) for m in _NPM_SCRIPT_RE.finditer(code_part)]


def check_files(root: Path, rel_paths: Iterable[str]) -> dict[str, Any]:
    """Deterministically verify references across ``rel_paths`` inside ``root``."""
    root = root.resolve()
    tracked = _repo_files(root)
    npm_scripts = _load_npm_scripts(root, tracked)
    make_targets = _load_make_targets(root)

    findings: list[dict[str, Any]] = []
    seen_checks: set[tuple[str, int, str, str]] = set()
    files_scanned = 0
    checked = 0
    resolved = 0

    def evaluate(file_path: str, line_no: int, kind: str, ref: str, is_ok: bool, detail: str) -> None:
        nonlocal checked, resolved
        key = (file_path, line_no, kind, ref)
        if key in seen_checks:
            return
        seen_checks.add(key)
        checked += 1
        if is_ok:
            resolved += 1
        else:
            findings.append({"location": f"{file_path}:{line_no}", "kind": kind, "ref": ref, "detail": detail})

    for raw_rel in rel_paths:
        rel = raw_rel.strip()
        if not rel or Path(rel).is_absolute():
            continue
        full = _safe_under_root(root, root / rel)
        if full is None or not full.is_file():
            continue
        text = _read_text_safe(root, full)
        if text is None:
            continue

        files_scanned += 1
        parent = full.parent
        in_fence_char: str | None = None
        in_fence_len = 0
        fence_lang = ""

        for line_no, line in enumerate(text.splitlines(), start=1):
            fence_match = _FENCE_RE.fullmatch(line)
            if fence_match:
                marker, info = fence_match.group(1), fence_match.group(2)
                if in_fence_char is None:
                    # CommonMark §4.5: backtick fence info strings cannot contain backticks.
                    if marker[0] == "`" and "`" in info:
                        pass
                    else:
                        in_fence_char = marker[0]
                        in_fence_len = len(marker)
                        info_stripped = info.strip().lower()
                        fence_lang = info_stripped.split()[0] if info_stripped else ""
                        continue
                elif marker[0] == in_fence_char and len(marker) >= in_fence_len and not info.strip():
                    in_fence_char = None
                    in_fence_len = 0
                    fence_lang = ""
                    continue

            if in_fence_char is not None:
                if fence_lang in ("diff", "patch"):
                    continue
                if npm_scripts is not None:
                    for script in _extract_npm_scripts(line):
                        evaluate(
                            rel,
                            line_no,
                            "missing_script",
                            script,
                            script in npm_scripts,
                            "script not found in any package.json",
                        )
                if make_targets is not None:
                    for target in _extract_make_targets(line):
                        evaluate(
                            rel,
                            line_no,
                            "missing_make_target",
                            target,
                            target in make_targets,
                            "target not found in root Makefile",
                        )
                continue

            # Outside code fences: scan CommonMark inline elements without cross-contamination.
            for elem_kind, elem_val in _scan_inline_elements(line):
                if elem_kind == "link":
                    target_path = _normalize_link_target(elem_val)
                    if target_path is None:
                        continue
                    evaluate(
                        rel,
                        line_no,
                        "dead_link",
                        target_path,
                        _link_target_exists(root, parent, target_path),
                        "relative Markdown link target does not exist",
                    )
                elif elem_kind == "code":
                    candidate = _looks_like_repo_path(elem_val)
                    if candidate is not None:
                        evaluate(
                            rel,
                            line_no,
                            "dead_path",
                            candidate,
                            _repo_path_exists(root, parent, candidate, tracked),
                            "referenced file path does not exist in repo",
                        )
                    if npm_scripts is not None:
                        for script in _extract_npm_scripts(elem_val):
                            evaluate(
                                rel,
                                line_no,
                                "missing_script",
                                script,
                                script in npm_scripts,
                                "script not found in any package.json",
                            )
                    if make_targets is not None:
                        for target in _extract_make_targets(elem_val):
                            evaluate(
                                rel,
                                line_no,
                                "missing_make_target",
                                target,
                                target in make_targets,
                                "target not found in root Makefile",
                            )

    truncated = max(0, len(findings) - _MAX_FINDINGS)
    return {
        "files_scanned": files_scanned,
        "checked": checked,
        "resolved": resolved,
        "unresolved": len(findings),
        "truncated": truncated,
        "findings": findings[:_MAX_FINDINGS],
    }


def _escape_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("`", "'")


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
        lines.append(
            f"| `{_escape_cell(item['location'])}` | `{item['kind']}` "
            f"| `{_escape_cell(item['ref'])}` | {item['detail']} |"
        )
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
