"""Tests for the 2-way Deliverable Track split (code vs non_code)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from founder_signal.app import create_app
from founder_signal.config import Config
from founder_signal.extraction import classify_track
from founder_signal.ledger import SQLiteLedger, open_ledger
from founder_signal.models import Commitment, Source


def _authed_headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-secret-token"}


def test_classify_track_splits_code_and_non_code():
    assert classify_track("Liaise with graphic artist on logo quote and SVG exports") == "non_code"
    assert classify_track("Follow up with Omni Caricom on Grant Award Letter") == "non_code"
    assert classify_track("Schedule call with Bellina on legal budget and incorporation") == "non_code"
    assert classify_track("Fix admin cohort creation payload bug in Go API endpoint") == "code"
    assert classify_track("Deploy updated backend service to Cloud Run after pytest passes") == "code"
    assert classify_track("Add SQLite migration for track column in ledger schema") == "code"


def test_sqlite_ledger_migrates_legacy_db_and_persists_track(tmp_path):
    db_path = tmp_path / "legacy.db"
    # Create a legacy commitments table without the `track` column
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE sources (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            received_at TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE commitments (
            id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            description TEXT NOT NULL,
            owner TEXT,
            due_date TEXT,
            decision TEXT,
            follow_up TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            evidence TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    ledger = SQLiteLedger(str(db_path))
    now = datetime.now(timezone.utc)
    src = Source(id="s1", kind="email", title="Vendor quote", body="Please confirm quote", created_at=now)
    ledger.add_source(src)
    c = Commitment(
        id="c1",
        source_id="s1",
        description="Lock design partner quote within $672 budget",
        owner="Anthony Baptiste",
        track="non_code",
        created_at=now,
        updated_at=now,
    )
    ledger.add_commitment(c)

    loaded = ledger.get_commitment("c1")
    assert loaded is not None
    assert loaded.track == "non_code"

    loaded.track = "code"
    ledger.update_commitment(loaded)
    reloaded = ledger.get_commitment("c1")
    assert reloaded is not None
    assert reloaded.track == "code"
    ledger.close()


def test_api_track_create_filter_patch_and_briefing_counts(tmp_path, monkeypatch):
    monkeypatch.setenv("FS_API_TOKEN", "test-secret-token")
    monkeypatch.delenv("FS_ADMIN_USER", raising=False)
    monkeypatch.delenv("FS_ADMIN_PASSWORD", raising=False)

    cfg = Config(ledger_backend="sqlite", ledger_sqlite_path=str(tmp_path / "api.db"))
    app = create_app(cfg)
    client = app.test_client()

    # 1. Explicit non_code commitment
    r1 = client.post(
        "/api/commitments",
        headers=_authed_headers(),
        json={
            "description": "Follow up with graphic artist on Vali avatar states",
            "owner": "Anthony Baptiste",
            "due_date": "2027-01-08",
            "track": "non_code",
        },
    )
    assert r1.status_code == 201
    c1 = r1.get_json()["commitment"]
    assert c1["track"] == "non_code"

    # 2. Auto-classified code commitment (track omitted)
    r2 = client.post(
        "/api/commitments",
        headers=_authed_headers(),
        json={
            "description": "Fix JWT_SECRET migration to GCP Secret Manager in API backend",
            "owner": "Anthony Baptiste",
            "due_date": "2027-02-01",
        },
    )
    assert r2.status_code == 201
    c2 = r2.get_json()["commitment"]
    assert c2["track"] == "code"

    # 3. Invalid track rejected with 400
    r_bad = client.post(
        "/api/commitments",
        headers=_authed_headers(),
        json={"description": "Bad track item", "track": "invalid_track"},
    )
    assert r_bad.status_code == 400

    # 4. Filter GET /api/commitments?track=...
    r_non_code = client.get("/api/commitments?track=non_code", headers=_authed_headers())
    assert r_non_code.status_code == 200
    assert r_non_code.get_json()["count"] == 1
    assert r_non_code.get_json()["commitments"][0]["id"] == c1["id"]

    r_code = client.get("/api/commitments?track=code", headers=_authed_headers())
    assert r_code.status_code == 200
    assert r_code.get_json()["count"] == 1
    assert r_code.get_json()["commitments"][0]["id"] == c2["id"]

    # 5. Briefing includes track_counts
    r_brief = client.get("/api/briefing", headers=_authed_headers())
    assert r_brief.status_code == 200
    assert r_brief.get_json()["track_counts"] == {"code": 1, "non_code": 1, "unassigned": 0}

    # 6. PATCH track update
    r_patch = client.patch(
        f"/api/commitments/{c2['id']}",
        headers=_authed_headers(),
        json={"track": "non_code"},
    )
    assert r_patch.status_code == 200
    assert r_patch.get_json()["commitment"]["track"] == "non_code"


def test_dashboard_and_edit_ui_render_track_split(tmp_path, monkeypatch):
    from founder_signal import auth

    monkeypatch.delenv("FS_ADMIN_USER", raising=False)
    monkeypatch.delenv("FS_ADMIN_PASSWORD", raising=False)
    auth._reset_cache_for_testing()

    cfg = Config(ledger_backend="sqlite", ledger_sqlite_path=str(tmp_path / "ui.db"))
    ledger = open_ledger(cfg)
    now = datetime.now(timezone.utc)
    ledger.add_source(Source(id="src-ui", kind="email", title="Conecta", body="Body", created_at=now))
    ledger.add_commitment(
        Commitment(
            id="c-ui-1",
            source_id="src-ui",
            description="Liaise with payment provider on TTD/USD merchant onboarding",
            owner="Anthony Baptiste",
            track="non_code",
            created_at=now,
            updated_at=now,
        )
    )
    ledger.close()

    app = create_app(cfg)
    client = app.test_client()

    dash = client.get("/dashboard")
    assert dash.status_code == 200
    html = dash.get_data(as_text=True)
    assert 'id="track-filter-bar"' in html
    assert 'data-track="non_code"' in html
    assert "Non-Code" in html

    detail = client.get("/commitments/c-ui-1")
    assert detail.status_code == 200
    assert 'id="field-track"' in detail.get_data(as_text=True)

    upd = client.post(
        "/api/commitments/c-ui-1/update",
        json={"description": "Wire payment provider SDK in Go", "track": "code", "status": "open"},
    )
    assert upd.status_code == 200
    assert upd.get_json()["commitment"]["track"] == "code"

    # Briefing renders track filter bar and item track attribute
    brief = client.get("/briefing")
    assert brief.status_code == 200
    bhtml = brief.get_data(as_text=True)
    assert 'id="briefing-track-filter-bar"' in bhtml
    assert 'data-track="code"' in bhtml


def test_api_in_progress_inline_track_and_backfill(tmp_path, monkeypatch):
    from founder_signal import auth

    monkeypatch.setenv("FS_API_TOKEN", "test-secret-token")
    monkeypatch.delenv("FS_ADMIN_USER", raising=False)
    monkeypatch.delenv("FS_ADMIN_PASSWORD", raising=False)
    auth._reset_cache_for_testing()

    cfg = Config(ledger_backend="sqlite", ledger_sqlite_path=str(tmp_path / "qa.db"))
    ledger = open_ledger(cfg)
    now = datetime.now(timezone.utc)
    ledger.add_source(Source(id="s-bf", kind="email", title="Legacy", body="Body", created_at=now))
    ledger.add_commitment(
        Commitment(
            id="legacy-vendor",
            source_id="s-bf",
            description="Follow up with graphic artist on invoice and logo quote",
            owner="Anthony Baptiste",
            track=None,
            created_at=now,
            updated_at=now,
        )
    )
    ledger.add_commitment(
        Commitment(
            id="legacy-code",
            source_id="s-bf",
            description="Fix backend API bug and deploy migration",
            owner="Anthony Baptiste",
            status="in_progress",
            track=None,
            created_at=now,
            updated_at=now,
        )
    )
    ledger.close()

    app = create_app(cfg)
    client = app.test_client()

    # 1. GET ?status=in_progress works (no longer 400)
    r_ip = client.get("/api/commitments?status=in_progress", headers=_authed_headers())
    assert r_ip.status_code == 200
    assert r_ip.get_json()["count"] == 1
    assert r_ip.get_json()["commitments"][0]["id"] == "legacy-code"

    # 2. PATCH to in_progress works
    r_patch_ip = client.patch(
        "/api/commitments/legacy-vendor",
        headers=_authed_headers(),
        json={"status": "in_progress"},
    )
    assert r_patch_ip.status_code == 200
    assert r_patch_ip.get_json()["commitment"]["status"] == "in_progress"

    # 3. Backfill dry_run previews without mutating
    r_dry = client.post(
        "/api/commitments/backfill_tracks",
        headers=_authed_headers(),
        json={"dry_run": True},
    )
    assert r_dry.status_code == 200
    assert r_dry.get_json()["updated"] == 2
    assert r_dry.get_json()["counts"] == {"code": 1, "non_code": 1}

    # 4. Backfill real run persists tracks
    r_bf = client.post(
        "/api/commitments/backfill_tracks",
        headers=_authed_headers(),
        json={},
    )
    assert r_bf.status_code == 200
    assert r_bf.get_json()["updated"] == 2

    # 5. Inline /track toggle endpoint works
    r_inline = client.post(
        "/api/commitments/legacy-vendor/track",
        headers=_authed_headers(),
        json={"track": "code"},
    )
    assert r_inline.status_code == 200
    assert r_inline.get_json()["track"] == "code"


def test_reconciliation_owner_alias_and_unconfigured_login_ux(tmp_path, monkeypatch):
    from founder_signal import auth
    from founder_signal.reconciliation import _owner_match

    now = datetime.now(timezone.utc)
    a = Commitment(id="a", source_id="s1", description="Send headshot", owner="Anthony Baptiste", created_at=now, updated_at=now)
    b = Commitment(id="b", source_id="s2", description="Send headshot", owner="Anthony", created_at=now, updated_at=now)
    c = Commitment(id="c", source_id="s3", description="Send headshot", owner="Tishana Simon", created_at=now, updated_at=now)
    assert _owner_match(a, b) is True
    assert _owner_match(a, c) is False

    # Unconfigured auth: landing links to /dashboard, /login returns 503 with single error alert
    monkeypatch.delenv("FS_ADMIN_USER", raising=False)
    monkeypatch.delenv("FS_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("FS_API_TOKEN", raising=False)
    auth._reset_cache_for_testing()

    cfg = Config(ledger_backend="sqlite", ledger_sqlite_path=str(tmp_path / "login.db"))
    app = create_app(cfg)
    client = app.test_client()

    landing = client.get("/")
    assert landing.status_code == 200
    assert "Open Cockpit" in landing.get_data(as_text=True)

    login_post = client.post("/login", data={"username": "u", "password": "p"})
    assert login_post.status_code == 503
    login_html = login_post.get_data(as_text=True)
    assert login_html.count("Authentication is not configured on this server.") == 1


def test_vercel_wsgi_entrypoint_imports():
    from api.index import app as vercel_app

    assert vercel_app is not None

