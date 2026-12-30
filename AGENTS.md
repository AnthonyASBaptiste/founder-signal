# Founder Signal — Agent Development Rules

## 🌿 Branching & Git Worktree Policy
- **Default Branch:** `develop`. All feature, fix, and AI agent PRs MUST target `develop`.
- **Production Branch:** `main`. Reserved strictly for tagged releases — both `vercel.json` (`git.deploymentEnabled: { main: true, develop: false }`) and `render.yaml` (`branch: main`) deploy strictly from `main`, so merging PRs into `develop` will **not** trigger production rebuilds.
- **Branch Naming:** `ab-<type>-<short-description>` (e.g., `ab-feat-deliverable-track-split`, `ab-fix-auth`).
- **Worktree Isolation:** Develop inside `.worktrees/<branch-name>` (`git worktree add .worktrees/<branch-name> -b <branch-name> develop`) and remove after merge (`git worktree remove .worktrees/<branch-name>`). `config.py` automatically falls back to the main repo root's `.env` when running inside `.worktrees/`.

## ⚡ Vercel Build Optimization
- Include `[skip vercel]` in commit messages for minor chores and docs updates.

## 🚀 Releases & Version Bumping
- Single source of truth for version: `founder_signal/__init__.py` (`__version__`), synced to `README.md` and `CHANGELOG.md`.
- Cut a release from a clean `develop` branch:
  ```bash
  python scripts/release.py patch   # or minor / major (supports --dry-run)
  git push origin develop --follow-tags
  git checkout main && git merge --ff-only develop && git push origin main
  ```

## 🧪 Test Runner
- Always run tests with the project virtualenv via `python -m pytest`:
  ```bash
  .venv/bin/python -m pytest -q
  ```
