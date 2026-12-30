#!/usr/bin/env python3
"""Release helper for Founder Signal.

Mirrors the Research Navigator develop -> main release ceremony without requiring Node/npm:
1. Bumps __version__ in founder_signal/__init__.py
2. Syncs the version badge/line in README.md
3. Prepends commits since the last tag to CHANGELOG.md
4. Commits `chore(release): vX.Y.Z` and creates annotated git tag `vX.Y.Z`

Usage:
    python scripts/release.py patch          # 0.1.0 -> 0.1.1
    python scripts/release.py minor          # 0.1.0 -> 0.2.0
    python scripts/release.py major          # 0.1.0 -> 1.0.0
    python scripts/release.py minor --dry-run
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INIT_FILE = ROOT / "founder_signal" / "__init__.py"
README_FILE = ROOT / "README.md"
CHANGELOG_FILE = ROOT / "CHANGELOG.md"

VERSION_RE = re.compile(r'__version__\s*=\s*"(\d+)\.(\d+)\.(\d+)"')
README_VERSION_RE = re.compile(r"(\*\*Version:\*\*\s*`v?)(\d+\.\d+\.\d+)(`)")


def _run(cmd: list[str], check: bool = True) -> str:
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {res.stderr.strip()}")
    return res.stdout.strip()


def read_current_version() -> tuple[int, int, int]:
    text = INIT_FILE.read_text(encoding="utf-8")
    m = VERSION_RE.search(text)
    if not m:
        raise RuntimeError(f"Could not find __version__ in {INIT_FILE}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def bump_version(current: tuple[int, int, int], part: str) -> str:
    major, minor, patch = current
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    if part == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"Unsupported bump part: {part}")


def collect_commits_since_last_tag() -> list[str]:
    last_tag = _run(["git", "describe", "--tags", "--abbrev=0"], check=False)
    rev_range = f"{last_tag}..HEAD" if last_tag else "HEAD"
    raw = _run(["git", "log", rev_range, "--pretty=format:- %s (%h)"], check=False)
    return [line for line in raw.splitlines() if line.strip()]


def update_files(new_version: str, commits: list[str]) -> None:
    init_text = INIT_FILE.read_text(encoding="utf-8")
    INIT_FILE.write_text(
        VERSION_RE.sub(f'__version__ = "{new_version}"', init_text, count=1),
        encoding="utf-8",
    )

    if README_FILE.exists():
        readme_text = README_FILE.read_text(encoding="utf-8")
        if README_VERSION_RE.search(readme_text):
            README_FILE.write_text(
                README_VERSION_RE.sub(rf"\g<1>{new_version}\g<3>", readme_text, count=1),
                encoding="utf-8",
            )

    today = date.today().isoformat()
    bullet_block = "\n".join(commits) if commits else "- Maintenance release"
    new_section = f"## [{new_version}] - {today}\n\n{bullet_block}\n\n"

    if CHANGELOG_FILE.exists():
        changelog_text = CHANGELOG_FILE.read_text(encoding="utf-8")
        marker = "\n## ["
        idx = changelog_text.find(marker)
        if idx != -1:
            updated = changelog_text[: idx + 1] + new_section + changelog_text[idx + 1 :]
        else:
            updated = changelog_text.rstrip() + "\n\n" + new_section
    else:
        updated = f"# Changelog\n\n{new_section}"
    CHANGELOG_FILE.write_text(updated, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Cut a versioned Founder Signal release.")
    parser.add_argument("part", choices=["patch", "minor", "major"], help="SemVer component to bump")
    parser.add_argument("--dry-run", action="store_true", help="Preview version and commits without modifying files")
    parser.add_argument("--allow-any-branch", action="store_true", help="Skip the develop branch check")
    args = parser.parse_args()

    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    if not args.allow_any_branch and branch != "develop":
        print(f"Error: releases must be cut from 'develop' (current branch: '{branch}').", file=sys.stderr)
        return 1

    dirty = _run(["git", "status", "--porcelain"])
    if dirty and not args.dry_run:
        print("Error: working tree is not clean. Commit or stash changes first.", file=sys.stderr)
        return 1

    current = read_current_version()
    new_version = bump_version(current, args.part)
    commits = collect_commits_since_last_tag()

    print(f"Current version: {current[0]}.{current[1]}.{current[2]}")
    print(f"Next version:    {new_version}")
    print(f"Commits included ({len(commits)}):")
    for line in commits[:15]:
        print(f"  {line}")

    if args.dry_run:
        print("\nDry run complete — no files modified.")
        return 0

    update_files(new_version, commits)
    _run(["git", "add", str(INIT_FILE), str(README_FILE), str(CHANGELOG_FILE)])
    _run(["git", "commit", "-m", f"chore(release): v{new_version}"])
    _run(["git", "tag", "-a", f"v{new_version}", "-m", f"Release v{new_version}"])

    print(f"\nRelease v{new_version} committed and tagged on '{branch}'.")
    print("Next steps to deploy to production (Vercel / Render):")
    print("  git push origin develop --follow-tags")
    print("  git checkout main && git merge --ff-only develop && git push origin main")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
