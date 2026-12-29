"""Tests for the Founder Signal agent REST API (Bearer auth, provenance, soft/hard delete)."""

from __future__ import annotations

import os
import tempfile

import pytest

from founder_signal.app import create_app
from founder_signal.auth import _reset_cache_for_testing
from founder_signal.config import Config
from founder_signal.ledger import open_ledger
from founder_signal.models import Commitment, Source


@pytest.fixture
def api_app(monkeypatch):
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)

    monkeypatch.setenv("FS_ADMIN_USER", "founder")
    monkeypatch.setenv("FS_ADMIN_PASSWORD", "secret")
    monkeypatch.setenv("FS_API_TOKEN", "zara-super-secret-token")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret-key")
    _reset_cache_for_testing()

    config = Config(ledger_backend="sqlite", ledger_sqlite_path=db_path)
    app = create_app(config)
    app.config["TESTING"] = True

    yield app, config

    _reset_cache_for_testing()
    if os.path.exists(db_path):
        os.unlink(db_path)


def _auth_headers(token: str = "zara-super-secret-token", actor: str = "zara") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Actor": actor,
    }


def test_api_rejects_missing_and_invalid_bearer_tokens_with_401_json(api_app):
    app, _ = api_app
    client = app.test_client()

    # Missing token -> JSON 401 (never HTML 302 redirect)
    resp = client.get("/api/commitments")
    assert resp.status_code == 401
    assert resp.get_json()["success"] is False

    # Wrong token -> JSON 401
    resp = client.get("/api/commitments", headers=_auth_headers(token="wrong-token"))
    assert resp.status_code == 401
    assert resp.get_json()["success"] is False


def test_bearer_token_only_unlocks_api_not_html_admin_pages(api_app):
    app, _ = api_app
    client = app.test_client()

    # Bearer token works on /api/*
    api_resp = client.get("/api/briefing", headers=_auth_headers())
    assert api_resp.status_code == 200
    assert api_resp.get_json()["success"] is True

    # Bearer token must NOT bypass web login on HTML admin pages
    web_resp = client.get("/dashboard", headers=_auth_headers())
    assert web_resp.status_code == 302
    assert "/login" in web_resp.headers["Location"]


def test_create_list_filter_and_provenance_for_zara_vs_email_ingested(api_app):
    app, config = api_app
    client = app.test_client()

    # Seed an email-ingested commitment (no created_by)
    ledger = open_ledger(config)
    try:
        ledger.add_source(Source(id="inbox:email:123", kind="email", title="Grant Email", body="Send deck Friday", extractor="hermes"))
        ledger.add_commitment(
            Commitment(
                id="email-item-1",
                source_id="inbox:email:123",
                description="Send grant deck to Dan",
                owner="Anthony",
                due_date="2026-12-31",
                status="open",
                evidence="Please send the updated deck by Friday.",
            )
        )
    finally:
        ledger.close()

    # Zara creates a commitment via REST API
    resp = client.post(
        "/api/commitments",
        headers=_auth_headers(actor="zara"),
        json={
            "description": "Confirm Ops Log upgrade scope with Adrian De Gannes",
            "owner": "Anthony",
            "due_date": "2026-12-30",
            "evidence": "Alignment meeting scheduled Wed Dec 30 @ 11:00 AM",
            "source_title": "Zara Morning Brief — PLNL",
        },
    )
    assert resp.status_code == 201
    payload = resp.get_json()
    assert payload["success"] is True
    created = payload["commitment"]
    assert created["created_by"] == "zara"
    assert created["source_kind"] == "agent"
    assert created["source_extractor"] == "zara"
    assert created["source_id"].startswith("agent:zara:")

    # Filter specifically by created_by=zara
    zara_only = client.get("/api/commitments?created_by=zara", headers=_auth_headers()).get_json()
    assert zara_only["count"] == 1
    assert zara_only["commitments"][0]["id"] == created["id"]

    # Filter by source_kind=email returns only the email-ingested commitment
    email_only = client.get("/api/commitments?source_kind=email", headers=_auth_headers()).get_json()
    assert email_only["count"] == 1
    assert email_only["commitments"][0]["id"] == "email-item-1"

    # Web dashboard renders Zara provenance badge after web login
    client.post("/login", data={"username": "founder", "password": "secret"})
    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert "🧠 Zara".encode("utf-8") in dash.data

    detail = client.get(f"/commitments/{created['id']}")
    assert detail.status_code == 200
    assert b"Added by zara" in detail.data


def test_patch_and_soft_remove_vs_confirmed_hard_delete(api_app):
    app, config = api_app
    client = app.test_client()

    # Create a junk non-item
    created = client.post(
        "/api/commitments",
        headers=_auth_headers(actor="zara"),
        json={"description": "Newsletter footer unsubscribe link (junk item)"},
    ).get_json()["commitment"]
    cid = created["id"]

    # PATCH updates fields and validates dates
    bad_date = client.patch(
        f"/api/commitments/{cid}",
        headers=_auth_headers(),
        json={"due_date": "not-a-date"},
    )
    assert bad_date.status_code == 400

    patched = client.patch(
        f"/api/commitments/{cid}",
        headers=_auth_headers(),
        json={"status": "ignore", "owner": "Nobody"},
    )
    assert patched.status_code == 200
    assert patched.get_json()["commitment"]["status"] == "ignore"

    # DELETE without confirmation returns 409 and preserves the item
    blocked = client.delete(f"/api/commitments/{cid}", headers=_auth_headers())
    assert blocked.status_code == 409
    assert blocked.get_json()["requires_confirmation"] is True
    assert client.get(f"/api/commitments/{cid}", headers=_auth_headers()).status_code == 200

    # DELETE with confirm=true permanently deletes it and logs audit trail
    deleted = client.delete(
        f"/api/commitments/{cid}",
        headers=_auth_headers(actor="zara"),
        json={"confirm": True, "reason": "false positive non-item"},
    )
    assert deleted.status_code == 200
    body = deleted.get_json()
    assert body["deleted"] is True
    assert body["deleted_by"] == "zara"

    # Item is completely gone
    assert client.get(f"/api/commitments/{cid}", headers=_auth_headers()).status_code == 404

    # Audit trail recorded in processing_log
    ledger = open_ledger(config)
    try:
        logs = ledger.list_processing_logs()
        assert any(l.status == "deleted" and cid in l.filename for l in logs)
    finally:
        ledger.close()


def test_web_ui_hard_delete_requires_confirm_field(api_app):
    app, config = api_app
    client = app.test_client()

    created = client.post(
        "/api/commitments",
        headers=_auth_headers(),
        json={"description": "Spurious dashboard card"},
    ).get_json()["commitment"]
    cid = created["id"]

    client.post("/login", data={"username": "founder", "password": "secret"})

    # Missing confirm_delete=yes refuses deletion
    client.post(f"/commitments/{cid}", data={"action": "hard_delete"})
    assert client.get(f"/api/commitments/{cid}", headers=_auth_headers()).status_code == 200

    # With confirm_delete=yes permanently removes item
    resp = client.post(
        f"/commitments/{cid}",
        data={"action": "hard_delete", "confirm_delete": "yes"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"permanently deleted" in resp.data
    assert client.get(f"/api/commitments/{cid}", headers=_auth_headers()).status_code == 404


def test_api_sources_and_briefing_endpoints(api_app):
    app, _ = api_app
    client = app.test_client()

    client.post(
        "/api/commitments",
        headers=_auth_headers(actor="zara"),
        json={
            "description": "Follow up with Robin on HDR #6235 codes",
            "owner": "Anthony",
            "due_date": "2020-01-01",  # overdue -> lands in do_now
            "source_title": "PLNL Master Tracker",
        },
    )

    brief = client.get("/api/briefing", headers=_auth_headers()).get_json()
    assert brief["success"] is True
    assert brief["counts"]["do_now"] == 1
    assert brief["do_now"][0]["created_by"] == "zara"

    sources = client.get("/api/sources?kind=agent", headers=_auth_headers()).get_json()
    assert sources["success"] is True
    assert sources["count"] == 1
    assert sources["sources"][0]["extractor"] == "zara"
