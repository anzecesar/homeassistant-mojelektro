#!/usr/bin/env python3
"""Fail if a secret could be committed.

Checks every file git would commit (tracked, plus untracked files that are not
ignored):
- no .env file other than .env.example,
- no value from the local .env (the real token and meter ID),
- nothing that looks like a Moj Elektro token (32 hex characters).

Runs in CI, in the test suite (tests/test_no_secrets.py) and as the git
pre-commit hook in .githooks, enabled with: git config core.hooksPath .githooks
"""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
TOKEN_PATTERN = re.compile(rb"(?<![0-9a-fA-F])[0-9a-f]{32}(?![0-9a-fA-F])")


def committable_files() -> list[str]:
    output = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    return [name for name in output.decode().split("\0") if name]


def local_secrets() -> set[bytes]:
    env_file = ROOT / ".env"
    if not env_file.exists():
        return set()
    secrets = set()
    for line in env_file.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            value = line.split("=", 1)[1].strip()
            if len(value) >= 6:
                secrets.add(value.encode())
    return secrets


def find_problems() -> list[str]:
    problems = []
    secrets = local_secrets()
    for name in committable_files():
        path = ROOT / name
        base = Path(name).name
        if base.startswith(".env") and base != ".env.example":
            problems.append(f"{name}: environment files must not be committed")
            continue
        if not path.is_file():
            continue
        content = path.read_bytes()
        if any(secret in content for secret in secrets):
            problems.append(f"{name}: contains a value from .env")
        if TOKEN_PATTERN.search(content):
            problems.append(f"{name}: contains what looks like an API token")
    return problems


def main() -> int:
    problems = find_problems()
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
