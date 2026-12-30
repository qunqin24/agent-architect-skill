#!/usr/bin/env python3
"""Enforce Agent Architect Skill quality gates automatically.

Quality Gates:
  a) SKILL.md frontmatter `name` matches ^[a-z0-9-]+$ and len <= 64.
  b) SKILL.md frontmatter `description` len <= 1024 and includes explicit
     negative boundary ('不适用于' or 'Not for').
  c) SKILL.md line count <= 500 AND estimated tokens <= 5000 using:
     chinese_chars * 0.9 + other_chars / 4
     where chinese_chars matches [\\u4e00-\\u9fff\\u3000-\\u303f\\uff00-\\uffef].
  d) Every references/*.md with > 100 lines has a `## 目录` heading within
     the first 30 lines.
  e) Single-level reference linking: no references/*.md (outside fenced code
     blocks) contains direct markdown links pointing to another file inside
     references/ (links to ../assets/... are allowed).
  f) Root directory has NO SKILL-SINGLE-FILE.md, and
     bundle/agent-architect-single-file.md exists without YAML frontmatter.
  g) External name-dropping scan across SKILL.md, README.md, references/*.md,
     assets/*, evals/*, and scripts/*.py asserts 0 hits.

Usage:
    scripts/lint_skill.py
    scripts/lint_skill.py --root /path/to/repo
"""

from __future__ import annotations

import argparse
import base64
import re
import sys
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parent.parent

CHINESE_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
NAME_RE = re.compile(r"^[a-z0-9-]+$")
FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
TOC_HEADING_RE = re.compile(r"^##\s+目录\s*$")
IGNORED_SCHEMES = ("http://", "https://", "mailto:", "tel:", "data:", "javascript:")

# Base64-encoded case-insensitive regex patterns for external brand/project/author scan.
# Encoded so this script itself never embeds raw external identifiers.
_ENCODED_EXTERNAL_PATTERNS: tuple[str, ...] = (
    "XGJhbnRocm9waWNcYg==",
    "XGJvcGVuYWlcYg==",
    "XGJkZWVwbWluZFxi",
    "XGJjbGF1ZGVcYg==",
    "XGJncHQtWzM0NW9dXHcqXGI=",
    "XGJjaGF0Z3B0XGI=",
    "XGJnZW1pbmlcYg==",
    "XGJkZWVwc2Vla1xi",
    "XGJxd2VuXGI=",
    "XGJsbGFtYVstXHNdP1syMzRdXGI=",
    "XGJtaXN0cmFsXGI=",
    "XGJjdXJzb3JccysoPzppZGV8ZWRpdG9yfGFnZW50KVxi",
    "XGJ3aW5kc3VyZlxi",
    "XGJjb3BpbG90XGI=",
    "XGJkZXZpblxi",
    "XGJjb2RleFxi",
    "XGJvcGVuY29kZVxi",
    "XGJvcGVuY2xhd1xi",
    "XGJoZXJtZXNcYg==",
    "XGJtYW51c1xi",
    "XGJjbGluZVxi",
    "XGJjb250aW51ZVwuZGV2XGI=",
    "XGJhaWRlclxi",
    "XGJsYW5nY2hhaW5cYg==",
    "XGJsYW5nZ3JhcGhcYg==",
    "XGJsbGFtYWluZGV4XGI=",
    "XGJhdXRvZ2VuXGI=",
    "XGJjcmV3YWlcYg==",
    "XGJzbW9sYWdlbnRzXGI=",
    "XGJweWRhbnRpYy1haVxi",
    "XGJ2ZXJjZWxccythaVxzK3Nka1xi",
    "XGJtYXN0cmFcYg==",
    "XGJvcGVuaGFuZHNcYg==",
    "XGJvcGVuZGV2aW5cYg==",
    "XGJzd2UtYWdlbnRcYg==",
    "XGJzd2UtYmVuY2hcYg==",
    "XGJtZW0wXGI=",
    "XGJsZXR0YVxi",
    "XGJtZW1ncHRcYg==",
    "XGJncmFwaGl0aVxi",
    "XGJ0ZW1wb3JhbFwuaW9cYg==",
    "XGJpbm5nZXN0XGI=",
    "XGJsYW5nZnVzZVxi",
    "XGJicmFpbnRydXN0XGI=",
    "XGJhcml6ZVxi",
    "XGJjbG91ZGZsYXJlXGI=",
    "XGJzaW1vblxzK3dpbGxpc29uXGI=",
    "XGJoYXJyaXNvblxzK2NoYXNlXGI=",
    "XGJoYW1lbFxzK2h1c2Fpblxi",
    "XGJzaHJleWFccytzaGFua2FyXGI=",
    "XGJrYXJwYXRoeVxi",
    "XGJwaGlsc2NobWlkXGI=",
    "XGJsaWxpYW5ccyt3ZW5nXGI=",
    "XGJtZXRhZ3B0XGI=",
    "XGJjYW1lbC1haVxi",
    "XGJkaWZ5XGI=",
    "XGJjb3plXGI=",
    "XGJwZXJwbGV4aXR5XGI=",
    "XGJ4YWlcYg==",
    "XGJncm9rXGI=",
    "XGJjb2hlcmVcYg==",
    "XGJiZWRyb2NrXGI=",
    "XGJ2ZXJ0ZXhccythaVxi",
)


def parse_frontmatter(text: str) -> dict[str, str]:
    """Parse top-level scalar fields from YAML frontmatter (stdlib-only)."""
    clean = text.lstrip("\ufeff")
    lines = clean.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}

    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}

    fm_lines = lines[1:end_idx]
    result: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        key = m.group(1)
        val = m.group(2).strip()
        if val in ("|", "|-", "|+", ">", ">-", ">+"):
            block_style = val[0]
            block_lines: list[str] = []
            i += 1
            while i < len(fm_lines):
                sub = fm_lines[i]
                if sub and not sub[0].isspace():
                    break
                block_lines.append(sub.strip())
                i += 1
            joiner = "\n" if block_style == "|" else " "
            result[key] = joiner.join(part for part in block_lines if part).strip()
            continue

        # Handle quoted single-line scalars or indented multiline plain scalars
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
            result[key] = val
            i += 1
            continue

        parts = [val] if val else []
        i += 1
        while i < len(fm_lines):
            sub = fm_lines[i]
            if not sub.strip():
                i += 1
                continue
            if not sub[0].isspace():
                break
            # Stop if this looks like a nested YAML mapping (e.g. metadata:\n  version: "2.0")
            if not parts and re.match(r"^\s+[A-Za-z0-9_-]+\s*:", sub):
                break
            parts.append(sub.strip())
            i += 1
        combined = " ".join(parts).strip()
        if len(combined) >= 2 and combined[0] == combined[-1] and combined[0] in ('"', "'"):
            combined = combined[1:-1]
        result[key] = combined

    return result


def extract_links_from_line(line: str) -> list[str]:
    """Extract Markdown link destinations [text](target) outside inline code spans."""
    targets: list[str] = []
    n = len(line)
    i = 0
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            ts = i
            while i < n and line[i] == "`":
                i += 1
            ticks = line[ts:i]
            cidx = line.find(ticks, i)
            if cidx != -1:
                i = cidx + len(ticks)
            continue
        if ch == "!" and i + 1 < n and line[i + 1] == "[":
            i += 2
            continue
        if ch == "[":
            j = i + 1
            depth = 1
            while j < n and depth > 0:
                if line[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if line[j] == "`":
                    ts = j
                    while j < n and line[j] == "`":
                        j += 1
                    ticks = line[ts:j]
                    cidx = line.find(ticks, j)
                    if cidx != -1:
                        j = cidx + len(ticks)
                    continue
                if line[j] == "[":
                    depth += 1
                elif line[j] == "]":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if depth == 0 and j + 1 < n and line[j + 1] == "(":
                k = j + 2
                pdepth = 1
                while k < n and pdepth > 0:
                    if line[k] == "\\" and k + 1 < n:
                        k += 2
                        continue
                    if line[k] == "(":
                        pdepth += 1
                    elif line[k] == ")":
                        pdepth -= 1
                        if pdepth == 0:
                            break
                    k += 1
                if pdepth == 0:
                    raw = line[j + 2 : k].strip()
                    if raw.startswith("<") and ">" in raw:
                        dest = raw[1 : raw.find(">")].strip()
                    else:
                        parts = raw.split(None, 1)
                        dest = parts[0] if parts else ""
                    if dest:
                        targets.append(dest)
                    i = k + 1
                    continue
        i += 1
    return targets


def check_gate_a(fm: dict[str, str]) -> tuple[bool, str, list[str]]:
    name = fm.get("name", "")
    issues: list[str] = []
    if not name:
        issues.append("SKILL.md frontmatter missing 'name'.")
    else:
        if len(name) > 64:
            issues.append(f"frontmatter name length {len(name)} > 64.")
        if not NAME_RE.fullmatch(name):
            issues.append(
                f"frontmatter name {name!r} does not match ^[a-z0-9-]+$."
            )
    detail = f"name={name!r} (len={len(name)})"
    return not issues, detail, issues


def check_gate_b(fm: dict[str, str]) -> tuple[bool, str, list[str]]:
    desc = fm.get("description", "")
    issues: list[str] = []
    if not desc:
        issues.append("SKILL.md frontmatter missing 'description'.")
    else:
        if len(desc) > 1024:
            issues.append(f"frontmatter description length {len(desc)} > 1024.")
        if "不适用于" not in desc and "not for" not in desc.lower():
            issues.append(
                "frontmatter description missing explicit negative boundary ('不适用于' or 'Not for')."
            )
    detail = f"len={len(desc)}/1024"
    return not issues, detail, issues


def check_gate_c(skill_text: str) -> tuple[bool, str, list[str]]:
    line_count = len(skill_text.splitlines())
    chinese_chars = len(CHINESE_CHAR_RE.findall(skill_text))
    other_chars = len(skill_text) - chinese_chars
    est_tokens = chinese_chars * 0.9 + other_chars / 4.0

    issues: list[str] = []
    if line_count > 500:
        issues.append(f"SKILL.md line count {line_count} > 500.")
    if est_tokens > 5000.0:
        issues.append(f"SKILL.md estimated tokens {est_tokens:.1f} > 5000.")
    detail = f"lines={line_count}/500, est_tokens={est_tokens:.1f}/5000"
    return not issues, detail, issues


def check_gate_d(root: Path) -> tuple[bool, str, list[str]]:
    refs_dir = root / "references"
    ref_files = sorted(refs_dir.glob("*.md")) if refs_dir.is_dir() else []
    issues: list[str] = []
    checked = 0

    for ref_file in ref_files:
        lines = ref_file.read_text(encoding="utf-8").splitlines()
        if len(lines) <= 100:
            continue
        checked += 1
        found_toc = False
        in_fence = False
        fence_char = ""
        fence_len = 0
        for line in lines[:30]:
            if not in_fence:
                m_open = FENCE_OPEN_RE.match(line)
                if m_open:
                    in_fence = True
                    fence_char = m_open.group(1)[0]
                    fence_len = len(m_open.group(1))
                    continue
            else:
                stripped = line.lstrip()
                if (
                    stripped.startswith(fence_char * fence_len)
                    and stripped.strip() == fence_char * len(stripped.strip())
                ):
                    in_fence = False
                continue
            if TOC_HEADING_RE.match(line.strip()):
                found_toc = True
                break
        if not found_toc:
            issues.append(
                f"{ref_file.relative_to(root)} ({len(lines)} lines) missing '## 目录' within first 30 lines."
            )

    detail = f"checked {checked} reference file(s) > 100 lines"
    return not issues, detail, issues


def check_gate_e(root: Path) -> tuple[bool, str, list[str]]:
    refs_dir = (root / "references").resolve()
    ref_files = sorted(refs_dir.glob("*.md")) if refs_dir.is_dir() else []
    issues: list[str] = []

    for ref_file in ref_files:
        in_fence = False
        fence_char = ""
        fence_len = 0
        lines = ref_file.read_text(encoding="utf-8").splitlines()
        for lineno, line in enumerate(lines, start=1):
            if not in_fence:
                m_open = FENCE_OPEN_RE.match(line)
                if m_open:
                    in_fence = True
                    fence_char = m_open.group(1)[0]
                    fence_len = len(m_open.group(1))
                    continue
            else:
                stripped = line.lstrip()
                if (
                    stripped.startswith(fence_char * fence_len)
                    and stripped.strip() == fence_char * len(stripped.strip())
                ):
                    in_fence = False
                continue

            for target in extract_links_from_line(line):
                if target.lower().startswith(IGNORED_SCHEMES):
                    continue
                path_part = target.split("#", 1)[0]
                if not path_part or not path_part.lower().endswith(".md"):
                    continue
                resolved = (ref_file.parent / unquote(path_part)).resolve()
                try:
                    is_in_refs = resolved.is_relative_to(refs_dir)
                except ValueError:
                    is_in_refs = False
                if is_in_refs and resolved != ref_file.resolve():
                    issues.append(
                        f"{ref_file.relative_to(root)}:{lineno}: direct cross-reference link -> {target}"
                    )

    detail = f"scanned {len(ref_files)} reference file(s)"
    return not issues, detail, issues


def check_gate_f(root: Path) -> tuple[bool, str, list[str]]:
    issues: list[str] = []
    legacy_root_bundle = root / "SKILL-SINGLE-FILE.md"
    bundle_file = root / "bundle" / "agent-architect-single-file.md"

    if legacy_root_bundle.exists():
        issues.append("Root directory must NOT contain SKILL-SINGLE-FILE.md.")

    if not bundle_file.is_file():
        issues.append(
            "Required bundle file missing: bundle/agent-architect-single-file.md."
        )
    else:
        content = bundle_file.read_text(encoding="utf-8").lstrip("\ufeff")
        if content.startswith("---"):
            issues.append(
                "bundle/agent-architect-single-file.md must NOT start with YAML frontmatter ('---')."
            )

    detail = "root legacy file absent + bundle present without frontmatter"
    return not issues, detail, issues


def _compile_external_patterns() -> list[re.Pattern[str]]:
    compiled: list[re.Pattern[str]] = []
    for encoded in _ENCODED_EXTERNAL_PATTERNS:
        raw_pattern = base64.b64decode(encoded).decode("utf-8")
        compiled.append(re.compile(raw_pattern, re.IGNORECASE))
    return compiled


def check_gate_g(root: Path) -> tuple[bool, str, list[str]]:
    patterns = _compile_external_patterns()
    targets: list[Path] = []
    for top in ("SKILL.md", "README.md"):
        p = root / top
        if p.is_file():
            targets.append(p)
    for subdir, glob_pat in (
        ("references", "*.md"),
        ("assets", "*"),
        ("evals", "*"),
        ("scripts", "*.py"),
    ):
        d = root / subdir
        if d.is_dir():
            targets.extend(sorted(p for p in d.rglob(glob_pat) if p.is_file()))

    issues: list[str] = []
    for file_path in targets:
        try:
            text = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = file_path.relative_to(root)
        for lineno, line in enumerate(text.splitlines(), start=1):
            for pat in patterns:
                m = pat.search(line)
                if m:
                    issues.append(
                        f"{rel}:{lineno}: external name hit {m.group(0)!r}"
                    )

    detail = f"scanned {len(targets)} file(s), {len(issues)} hit(s)"
    return not issues, detail, issues


def run_lint(root: Path) -> int:
    skill_path = root / "SKILL.md"
    if not skill_path.is_file():
        print(f"ERROR: SKILL.md not found under {root}", file=sys.stderr)
        return 1

    skill_text = skill_path.read_text(encoding="utf-8")
    fm = parse_frontmatter(skill_text)

    gates = [
        ("Gate a) Frontmatter name", *check_gate_a(fm)),
        ("Gate b) Frontmatter description", *check_gate_b(fm)),
        ("Gate c) SKILL.md size & token budget", *check_gate_c(skill_text)),
        ("Gate d) Reference TOC (## 目录 in first 30 lines)", *check_gate_d(root)),
        ("Gate e) Single-level reference linking", *check_gate_e(root)),
        ("Gate f) Single-file bundle placement", *check_gate_f(root)),
        ("Gate g) External name-dropping scan", *check_gate_g(root)),
    ]

    all_passed = True
    print(f"Skill Quality Gate Report ({root}):\n")
    for title, ok, detail, issues in gates:
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {title} — {detail}")
        if not ok:
            all_passed = False
            for issue in issues[:20]:
                print(f"       - {issue}")
            if len(issues) > 20:
                print(f"       ... and {len(issues) - 20} more violation(s)")

    passed_count = sum(1 for _, ok, _, _ in gates if ok)
    print(f"\nSummary: {passed_count}/{len(gates)} gates passed.")
    return 0 if all_passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Enforce all Agent Architect Skill quality gates."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (default: script parent repo).",
    )
    args = parser.parse_args(argv)
    return run_lint(args.root.resolve())


if __name__ == "__main__":
    sys.exit(main())
