# Founder Signal

> **Version:** `v0.1.0` · **Default Branch:** `develop` · **Production Deploy Branch:** `main` (Vercel / Render)

A specialist agent for founders who receive more information, requests, and opportunities than they have time to process.

Founder Signal is a **commitment extraction and reconciliation workflow** — not a dashboard wrapped around an LLM. You drop in source material (email text, voice-note transcripts, meeting transcripts), the Founder Signal skill extracts commitments/deadlines/owners/decisions/follow-ups, reconciles them against a persistent commitment ledger, and emits a tiny action briefing:

**Do now · Coming up · Waiting on someone · Needs clarification**

## The flow

1. **Give Founder Signal the source material** — accelerator emails, co-founder messages, voice notes, meeting transcripts.
2. **Founder Signal skill** — extracts commitments, deadlines, owners, decisions, and promised follow-ups, each anchored to verbatim source evidence.
3. **Reconcile against existing commitments** — detects changes, duplicates, missing details, and approaching deadlines; retains source evidence.
4. **Deliver a tiny action brief** — Do now · Coming up · Waiting on someone · Needs clarification.

## Safety

The agent **proposes** changes; it never sends messages, accepts commitments, or marks tasks complete without your confirmation.

## First version

- **Input:** Drop in email text, a voice note audio file, or a meeting transcript file. No OAuth, no multi-account integrations.
- **Agent:** Hermes runs a dedicated Founder Signal skill with explicit instructions and structured outputs.
- **Memory:** Persistent commitment ledger (SQLite by default; MongoDB Atlas optional) with source references, due dates, status, and last-updated timestamps.
- **Output:** Concise morning briefing, with optional on-demand review.
- **Interface:** Small web UI to inspect the ledger and confirm proposed actions.

## Project structure


founder_signal/
  __init__.py        Package + config
  config.py          Environment-driven configuration
  models.py          Source + Commitment data models
  ledger.py          SQLite + MongoDB Atlas ledger backends
  extraction.py      Founder Signal skill (structured extraction)
  reconciliation.py  Change/duplicate/missing-detail/deadline detection
  briefing.py        Morning briefing (Do now · Coming up · …)
  cli.py             CLI ingestion point
  app.py             Flask web UI
  web/templates/     HTML templates
tests/               Test suite
deploy/              systemd service + timer for periodic heartbeat


## Setup

bash
# Clone the repository
git clone https://github.com/AnthonyASBaptiste/founder-signal.git
cd founder-signal

# Install dependencies
pip install -r requirements.txt

# Copy env config
cp .env.example .env
# Edit .env: set MONGODB_URI for MongoDB Atlas (default: SQLite),
# FOUNDER_NAME / FOUNDER_EMAIL, and per-account founder identity if needed.


## Ingestion — three ways

### 1. Web UI (type-specific inputs)

bash
python run.py
# Open http://127.0.0.1:5000
# Click "Ingest"


| Type | Input | What happens |
|------|-------|--------------|
| **Email** | Paste text | Extracted for commitments immediately |
| **Meeting transcript** | File upload (.txt= .md) | Read as text, extracted for commitments |
| **Voice note** | Audio file upload (.mp3= .wav= .m4a= .ogg= .aac) | Saved to inbox folder; flagged "transcription needed" |

### 2. Inbox folder (drop files here)

Default: ~/Downloads/founder-signal-inbox (override with FOUNDER_SIGNAL_INBOX).

Drop .txt= .md= or audio files into this folder. Run the watcher to process them:

bash
# Scan once
python -m founder_signal.cli scan

# Watch continuously (polls every 60s)
python -m founder_signal.cli watch


### 3. CLI ingestion

bash
# Pipe email text or a transcript
cat email.txt | python -m founder_signal.cli --kind email --title "Accelerator update"

# Or pass a file
python -m founder_signal.cli transcript.txt --kind transcript --title "Weekly sync"


### 4. Heartbeat (fetch new email via himalaya)

Fetches new email from configured himalaya accounts and processes them:

bash
python -m founder_signal.cli heartbeat --accounts zoho,gmail


## Periodic heartbeat (systemd timer)

deploy/founder-signal-heartbeat.timer runs the heartbeat every 15 minutes:

bash
sudo cp deploy/founder-signal-heartbeat.service deploy/founder-signal-heartbeat.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now founder-signal-heartbeat.timer


Before enabling, edit deploy/founder-signal-heartbeat.service to set
WorkingDirectory to your Founder Signal checkout and EnvironmentFile to
your .env location. The paths are intentionally not hard-coded to a
specific machine — adjust them for your environment.

The service runs python -m founder_signal.cli heartbeat --accounts zoho,gmail.
Edit the --accounts list in the service file or override via CLI args.

## Web UI

The web UI lets you:
- View the commitment ledger and morning briefing.
- Filter active deliverables using the **2-Way Deliverable Track** pills (**All Active · 🤝 Non-Code · 💻 Code**) so service-provider follow-ups, vendor quotes, legal/grant admin, and GTM tasks don't get buried under programming work.
- Ingest new source material via the type-specific form.
- Open each commitment to review/edit its description, owner, due date, status, deliverable track (`non_code` / `code`), and verbatim evidence.
- Mark commitments as `in_progress` / `done` / `ignore` / `waiting` / `deferred` / reopen (ignored items are hidden from open views).
- Confirm proposed changes (nothing is applied without your action).

## Deliverable Track Split (2-Way: `non_code` vs `code`)

Every commitment supports a `track` field (`"non_code"` or `"code"`):
- **`non_code`** — service provider liaison, vendor quotes/invoices, legal/incorporation, grants, design briefs, customer/founder outreach, meetings, and operational follow-ups.
- **`code`** — programming, bug fixes, PRs, deployments, APIs, databases, CI/CD, and infrastructure work.

During extraction (both LLM and offline rule-based fallback), Founder Signal automatically classifies each commitment's `track`, and you can override it anytime from the Edit Commitment page or via the REST API.

## Agent JSON REST API

Trusted agents and automations can authenticate with `Authorization: Bearer <FS_API_TOKEN>` (configured in `.env`):

| Endpoint | Methods | Purpose |
|---|---|---|
| `/api/briefing` | `GET` | Structured morning briefing (`do_now`, `coming_up`, `waiting_on`, `needs_clarification`) plus `track_counts` (`code`, `non_code`, `unassigned`). |
| `/api/commitments` | `GET`, `POST` | List commitments (filter by `status`, `track=code\|non_code\|unassigned`, `owner`, `created_by`, `source_kind`, `q`) or create a commitment with explicit `created_by` provenance and optional `track` (auto-classified if omitted). Supports `in_progress` status. |
| `/api/commitments/<id>` | `GET`, `PATCH`, `DELETE` | Inspect, update (including `track`, `status`, `owner`, `due_date`), or confirmation-gated hard-delete (`?confirm=true`). |
| `/api/commitments/<id>/track` | `POST` | Fast inline track assignment (`{"track": "non_code" \| "code" \| ""}`). |
| `/api/commitments/backfill_tracks` | `POST` | Auto-classify all unassigned commitments into `non_code` vs `code` (pass `{"dry_run": true}` to preview). |
| `/api/sources` | `GET` | List ingested sources. |

## Deploying to Vercel (No Sleep / Instant Wake)

Render's free tier spins down idle web services. Founder Signal's web cockpit and JSON REST API are stateless over **MongoDB Atlas** and deploy cleanly to **Vercel Python Serverless Functions** via [`api/index.py`](api/index.py) and [`vercel.json`](vercel.json):

1. Import `AnthonyASBaptiste/founder-signal` in Vercel (set **Production Branch** to `main`).
2. `vercel.json` pins `git.deploymentEnabled` to `main: true, develop: false` so routine PR merges to `develop` **never** consume Vercel build minutes.
3. Configure these Environment Variables in Vercel (Production):
   - `LEDGER_BACKEND=mongodb`
   - `MONGODB_URI=<your-atlas-uri>`
   - `MONGODB_DATABASE=founder_signal`
   - `FLASK_SECRET_KEY=<strong-random-secret>`
   - `FS_ADMIN_USER=<username>`
   - `FS_ADMIN_PASSWORD=<password>`
   - `FS_API_TOKEN=<bearer-token-for-agents>`
   - `FOUNDER_SIGNAL_USE_LLM=false` (extraction runs locally via Ollama; Vercel serves the cockpit + API)
   - *(Note: `FS_SESSION_COOKIE_SECURE` defaults to `true` and `FOUNDER_SIGNAL_INBOX` defaults to `/tmp/founder-signal-inbox` automatically when `VERCEL=1`.)*
4. Keep local email heartbeat (`himalaya`) and local Whisper/Ollama ingestion running on your workstation via systemd — both write directly to the shared MongoDB Atlas ledger.

## Branching & Release Workflow

Founder Signal follows the same `develop` → `main` release discipline as Research Navigator so merging routine PRs does **not** trigger production rebuilds:

- **Default Branch (`develop`):** All feature, fix, and agent PRs (`ab-<type>-<short-description>`) target `develop`.
- **Production Branch (`main`):** Reserved strictly for tagged releases. Both `vercel.json` (`git.deploymentEnabled`) and `render.yaml` (`branch: main`) only deploy from `main`.
- **Vercel Build Optimization:** Include `[skip vercel]` in commit messages for minor chores/docs when pushing to `main`.
- **Cutting a Release:** From a clean `develop` branch, run:
  ```bash
  python scripts/release.py patch   # or minor / major (supports --dry-run)
  git push origin develop --follow-tags
  git checkout main && git merge --ff-only develop && git push origin main
  ```
  The release script bumps `__version__` in `founder_signal/__init__.py`, syncs the version line in `README.md`, updates `CHANGELOG.md`, commits `chore(release): vX.Y.Z`, and creates annotated tag `vX.Y.Z`.

## Configuration (.env)

| Variable | Default | Description |
|---|---|---|
| LEDGER_BACKEND | sqlite | sqlite (local demo) or mongodb (MongoDB Atlas) |
| LEDGER_SQLITE_PATH | data/founder_signal.db | SQLite database path |
| MONGODB_URI | — | MongoDB Atlas connection string |
| MONGODB_DATABASE | founder_signal | Database name |
| HERMES_SKILL_HOST | 127.0.0.1 | Hermes skill server host |
| HERMES_SKILL_PORT | 8765 | Hermes skill server port |
| HERMES_SKILL_ENDPOINT | http://127.0.0.1:8765/skills/founder-signal | Hermes skill invoke endpoint |
| WEB_HOST / WEB_PORT | 127.0.0.1 / 5000 | Web UI bind address |
| BRIEFING_COMING_UP_DAYS | 7 | Days ahead for "Coming up" |
| FOUNDER_SIGNAL_INBOX | ~/Downloads/founder-signal-inbox | Inbox folder for dropped files |
| FOUNDER_SIGNAL_MAX_UPLOAD_MB | 25 | Max web upload size in MB |
| FOUNDER_SIGNAL_UPLOAD_EXTENSIONS | txt,md,mp3,wav,m4a,ogg,aac | Allowed upload extensions |
| OPENAI_API_KEY | — | Enables OpenAI-based extraction |
| OLLAMA_HOST | http://localhost:11434 | Local Ollama host for privacy-first extraction |
| FOUNDER_SIGNAL_MODEL | gemma4:e2b-it-qat | Ollama model to use |
| FOUNDER_SIGNAL_USE_LLM | false | Set true to enable LLM extraction (Ollama or OpenAI) |
| FOUNDER_NAME | Anthony | Founder name (used to identify commitments directed at you) |
| FOUNDER_EMAIL | — | Founder email |
| FOUNDER_NAME_<ACCOUNT> | — | Per-account founder name override (e.g. FOUNDER_NAME_ZOHO) |
| FOUNDER_EMAIL_<ACCOUNT> | — | Per-account founder email override (e.g. FOUNDER_EMAIL_ZOHO) |

Per-account founder identity lets you use different founder names/emails for different himalaya accounts (e.g. zoho vs gmail). The account key is uppercased with - and . replaced by _.

## Running tests

bash
pip install pytest
python -m pytest tests/ -v


## Demo

A scripted, judge-ready demo runs the full workflow offline (no API keys):

bash
FOUNDER_NAME=Anthony bash demo/demo.sh


See demo/DEMO.md for the walkthrough, sample data, and effort-saved estimate.

## Hackathon

This is a submission for **Hacktoberfest Week 3 — theme: Slow and Steady**. The focus is a durable, local-first commitment ledger and reconciliation workflow rather than a flashy dashboard.

## License

MIT
