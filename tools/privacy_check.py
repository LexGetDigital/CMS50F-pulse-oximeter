"""Block personal health data from entering the repository.

The repo's standard is zero personal data: only synthetic data, and anything
derived from it. This check is a safety net for that rule (see "Privacy" in
CLAUDE.md); it can't recognise every leak, so still read the staged diff.

Install as hooks (from the repo root):
    python tools/privacy_check.py --install

Usage:
    python tools/privacy_check.py            check staged files (pre-commit)
    python tools/privacy_check.py --msg FILE check a commit message (commit-msg)

Extra personal terms (names, places, anything you never want committed) go in
the untracked file .git/info/privacy-patterns, one regular expression per line.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

# Files that hold recordings or exports, whatever their content.
DATA_FILES = re.compile(
    r"(^|/)(exports/|[^/]*\.(db|db-journal|sqlite3?|csv|json|spo2?|spor)$|oximetry_[^/]*$)",
    re.IGNORECASE)

# Phrases that usually mean a result from a real recording is being quoted.
PHRASES = [
    r"\breal (night|recording|session|data)s?\b(?!\s+lives)",
    r"\b(first|second|third|last|this|that|my|your) (real )?night\b",
    r"\bnight\s*#?\d+\b",
    r"\bmy (spo2|spo₂|oxygen|pulse|heart rate|sleep|data|recording)\b",
    r"\b(on|from|in) (the user's|my) (data|recording|night)s?\b",
]

# Lines in these files describe the rule itself, so they may mention it.
SELF = {"tools/privacy_check.py"}


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True).stdout


def patterns() -> list[re.Pattern]:
    pats = [re.compile(p, re.IGNORECASE) for p in PHRASES]
    local = Path(git("rev-parse", "--git-dir").strip()) / "info" / "privacy-patterns"
    if local.exists():
        for line in local.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                pats.append(re.compile(line, re.IGNORECASE))
    return pats


def scan_text(label: str, text: str, pats: list[re.Pattern]) -> list[str]:
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        for p in pats:
            if p.search(line):
                out.append(f"{label}:{n}: matches /{p.pattern}/: {line.strip()[:100]}")
    return out


def check_staged() -> list[str]:
    problems = []
    pats = patterns()
    files = [f for f in git("diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines() if f]
    for f in files:
        if DATA_FILES.search(f):
            problems.append(f"{f}: data/export file; recordings never go in the repo")
            continue
        if f in SELF:
            continue
        # only the lines being added
        diff = git("diff", "--cached", "-U0", "--", f)
        added = "\n".join(l[1:] for l in diff.splitlines()
                          if l.startswith("+") and not l.startswith("+++"))
        problems += scan_text(f, added, pats)
    return problems


def install() -> None:
    hooks = Path(git("rev-parse", "--git-path", "hooks").strip())
    hooks.mkdir(parents=True, exist_ok=True)
    for name, args in (("pre-commit", ""), ("commit-msg", ' --msg "$1"')):
        h = hooks / name
        h.write_text(f'#!/bin/sh\nexec python tools/privacy_check.py{args}\n', encoding="utf-8", newline="\n")
        h.chmod(0o755)
        print(f"installed {h}")


def main(argv: list[str]) -> int:
    if argv[:1] == ["--install"]:
        install()
        return 0
    if argv[:1] == ["--msg"]:
        text = Path(argv[1]).read_text(encoding="utf-8", errors="replace")
        text = "\n".join(l for l in text.splitlines() if not l.startswith("#"))
        problems = scan_text("commit message", text, patterns())
    else:
        problems = check_staged()
    if problems:
        print("privacy_check: possible personal data (see 'Privacy' in CLAUDE.md):", file=sys.stderr)
        for p in problems:
            print("  " + p, file=sys.stderr)
        print("Remove it, or if it's a false alarm, reword it. Don't bypass with --no-verify.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
