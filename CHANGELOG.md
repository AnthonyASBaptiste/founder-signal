# Changelog

All notable changes to **Founder Signal** are documented in this file.
This project follows [Semantic Versioning](https://semver.org/) and uses `scripts/release.py` to cut releases from `develop` to `main`.

## [0.1.0] - 2026-12-30

### Features
- Commitment extraction & reconciliation workflow (email, transcripts, voice notes, Obsidian Vault sync).
- Warm editorial cockpit dashboard with `in_progress` tracking, inline status/owner updates, VIP filtering, and learned rule suggestions.
- Bearer-authenticated Agent JSON REST API (`/api/briefing`, `/api/commitments`, `/api/sources`) with `created_by` provenance.
- 2-way Deliverable Track split (`code` vs `non_code`) across models, SQLite/MongoDB ledger, LLM/rule extraction, REST API, and cockpit filter pills.
- `develop` / `main` branching model with `render.yaml` pinned to `main` and automated version-bump release script (`scripts/release.py`).
