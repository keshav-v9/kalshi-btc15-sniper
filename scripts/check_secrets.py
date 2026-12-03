#!/usr/bin/env python3
"""Refuse commits that would leak secrets or personal details (this repo is public).

Runs as the git pre-commit hook (.githooks/pre-commit; enable once per clone with
`git config core.hooksPath .githooks`) and checks the *staged* version of every added or
changed file. Reports file:line and the rule that fired, never the matched text.

    python3 scripts/check_secrets.py            # staged changes (what the hook runs)
    python3 scripts/check_secrets.py --all      # every tracked + untracked, non-ignored file

A false alarm can be committed anyway with `git commit --no-verify`, after checking it by eye.
"""

from __future__ import annotations

import re
import subprocess
import sys

# Files that must never be committed, whatever they contain.
BLOCKED_PATH = re.compile(
    r"(^|/)(\.env(\.(?!example$).*)?|[^/]*\.(pem|key|p12|pfx)|[^/]*\.sqlite[^/]*|KILL)$|^(data|\.vscode)/"
)

RULES: list[tuple[str, re.Pattern[str]]] = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Discord bot token", re.compile(r"\b[MN][A-Za-z\d]{23,28}\.[\w-]{6}\.[\w-]{27,}")),
    ("Discord webhook URL", re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[\w-]+")),
    ("Telegram bot token", re.compile(r"\b\d{8,10}:[\w-]{35}\b")),
    ("secret value in env style", re.compile(
        r"\b(KALSHI_KEY_ID|DISCORD_BOT_TOKEN|DISCORD_USER_ID|DISCORD_WEBHOOK_URL|TELEGRAM_BOT_TOKEN|TELEGRAM_CHAT_ID)"
        r"\s*=\s*[^\s#<]+")),
    ("UUID (Kalshi key IDs look like this)",
     re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")),
    ("personal email address", re.compile(r"[\w.+-]+@(gmail|yahoo|outlook|hotmail|icloud|proton)\.(com|me)", re.I)),
    ("home folder path", re.compile(r"/Users/[A-Za-z][\w.-]*/|/home/(?!sniper/)[A-Za-z][\w.-]*/")),
]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def _files(all_files: bool) -> list[str]:
    if all_files:
        return [p for p in _git("ls-files", "-co", "--exclude-standard").splitlines() if p]
    return [p for p in _git("diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines() if p]


def _content(path: str, all_files: bool) -> str:
    if all_files:
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                return f.read()
        except OSError:
            return ""
    return _git("show", f":{path}")


def scan(all_files: bool = False) -> list[str]:
    problems = []
    for path in _files(all_files):
        if BLOCKED_PATH.search(path):
            problems.append(f"{path}: this kind of file must never be committed")
            continue
        for n, line in enumerate(_content(path, all_files).splitlines(), 1):
            for rule, pat in RULES:
                if pat.search(line):
                    problems.append(f"{path}:{n}: looks like a {rule}")
    return problems


def main() -> int:
    problems = scan(all_files="--all" in sys.argv[1:])
    if not problems:
        return 0
    print("Commit blocked: possible secret or personal info (values not shown):", file=sys.stderr)
    for p in problems:
        print(f"  {p}", file=sys.stderr)
    print("Remove it, or if it is truly harmless: git commit --no-verify", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
