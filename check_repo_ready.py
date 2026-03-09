#!/usr/bin/env python3
"""Preflight checks before sharing this repo with coworkers."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

REQUIRED_FILES = [
    ROOT / ".gitignore",
    ROOT / ".env.example",
    ROOT / "config.py",
    ROOT / "setup_user.py",
    ROOT / "README.md",
    ROOT / "docs" / "SETUP.md",
    ROOT / "docs" / "OPENCLAW.md",
]

SUSPECT_PATTERNS = [
    re.compile(r"-----BEGIN (?:RSA |EC |DSA )?PRIVATE KEY-----"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{35}"),
    re.compile(r"(?i)openai[_-]?api[_-]?key\s*[=:]\s*['\"][^'\"]+['\"]"),
    re.compile(r"(?i)smtp[_-]pass\s*[=:]\s*['\"][^'\"]+['\"]"),
    re.compile(r"(?i)password\s*[=:]\s*['\"][^'\"]+['\"]"),
]

IGNORE_SCAN_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    "data",
    "logs",
    "state",
}

TEXT_SUFFIXES = {".py", ".md", ".txt", ".json", ".yaml", ".yml", ".ini", ".cfg", ".toml", ".sh"}


def in_git_repo() -> bool:
    result = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=ROOT, capture_output=True, text=True)
    return result.returncode == 0 and result.stdout.strip() == "true"


def git_check_ignored(path: Path) -> bool:
    if not in_git_repo():
        return True
    result = subprocess.run(["git", "check-ignore", str(path)], cwd=ROOT, capture_output=True, text=True)
    return result.returncode == 0


def scan_for_secrets() -> list[str]:
    hits: list[str] = []
    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        if any(part in IGNORE_SCAN_DIRS for part in p.parts):
            continue
        if p.name == ".env":
            continue
        if p.suffix.lower() not in TEXT_SUFFIXES:
            continue

        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        for pattern in SUSPECT_PATTERNS:
            if pattern.search(text):
                hits.append(str(p.relative_to(ROOT)))
                break
    return sorted(set(hits))


def main() -> int:
    errors: list[str] = []
    warnings: list[str] = []

    env_path = ROOT / ".env"
    if not env_path.exists():
        errors.append("Missing .env (run: python setup_user.py)")
    else:
        if not git_check_ignored(env_path):
            errors.append(".env exists but does not appear ignored by git")

    for f in REQUIRED_FILES:
        if not f.exists():
            errors.append(f"Missing required file: {f.relative_to(ROOT)}")

    for folder in [ROOT / "data", ROOT / "logs", ROOT / "state"]:
        if not folder.exists():
            warnings.append(f"Missing runtime folder (will be auto-created): {folder.relative_to(ROOT)}")

    secret_hits = scan_for_secrets()
    if secret_hits:
        errors.append("Potential hardcoded secrets found in: " + ", ".join(secret_hits))

    print("Repo preflight check")
    print(f"Root: {ROOT}")

    if errors:
        print("\nFAIL")
        for e in errors:
            print(f"- {e}")
    else:
        print("\nPASS: no blocking issues detected.")

    if warnings:
        print("\nWarnings")
        for w in warnings:
            print(f"- {w}")

    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
