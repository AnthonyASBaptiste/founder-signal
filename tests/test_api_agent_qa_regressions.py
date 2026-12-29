"""QA regression tests for the Founder Signal agent REST API and Bearer auth."""

from __future__ import annotations

import os
import tempfile

import pytest

from founder_signal.app import create_app
from founder_signal.auth import _reset_cache_for_testing
from founder_signal.config import Config


@pytest.fixture
def qa_api_app(monkeypatch):
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)

    monkeypatch.setenv("FS_ADMIN_USER", "founder")
    monkeypatch.setenv("FS_ADMIN_PASSWORD", "secret")
    monkeypatch.setenv("FS_API_TOKEN", "qa-secret-token")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret-key")
    _reset_cache_for_testing()

    config = Config(ledger_backend="sqlite", ledger_sqlite_path=db_path)
    app = create_app(config)
    app.config["TESTING"] = False
    app.config["PROPAGATE_EXCEPTIONS"] = False

    yield app, config

    _reset_cache_for_testing()
    if os.path.exists(db_path):
        os.unlink(db_path)


def _headers(token: str = "qa-secret-token", actor: str = "zara", scheme: str = "Bearer") -> dict[str, str]:
    return {
        "Authorization": f"{scheme} {token}",
        "X-Actor": actor,
    }


# Regression: ISSUE-001 — Non-string JSON fields and non-object DELETE body return 400 JSON instead of 500
def test_api_rejects_non_string_fields_and_non_object_delete_body_with_400(qa_api_app):
    app, _ = qa_api_app
    client = app.test_client()

    # POST with non-string fields must return 400 JSON (never 500 AttributeError)
    for bad_payload in (
        {"description": 123},
        {"description": ["not", "a", "string"]},
        {"description": "valid", "owner": 123},
        {"description": "valid", "status": 123},
        {"description": "valid", "evidence": ["list"]},
        {"description": "valid", "created_by": 99},
        {"description": "valid", "source_id": 99},
        {"description": "valid", "source_kind": 99},
        {"description": "valid", "source_title": 99},
        {"description": "valid", "source_body": 99},
        {"description": "valid", "decision": 99},
        {"description": "valid", "follow_up": 99},
        {"description": "valid", "direction": 99},
    ):
        resp = client.post("/api/commitments", headers=_headers(), json=bad_payload)
        assert resp.status_code == 400, f"Expected 400 for {bad_payload}, got {resp.status_code}"
        assert resp.is_json
        assert resp.get_json()["success"] is False

    # Create a valid commitment for PATCH & DELETE checks
    cid = client.post(
        "/api/commitments",
        headers=_headers(),
        json={"description": "Valid item"},
    ).get_json()["commitment"]["id"]

    for bad_patch in (
        {"description": 123},
        {"owner": 123},
        {"status": 123},
        {"evidence": ["x"]},
        {"decision": 123},
        {"follow_up": 123},
        {"direction": 123},
    ):
        resp = client.patch(f"/api/commitments/{cid}", headers=_headers(), json=bad_patch)
        assert resp.status_code == 400, f"Expected 400 for PATCH {bad_patch}, got {resp.status_code}"
        assert resp.is_json
        assert resp.get_json()["success"] is False

    # DELETE with non-object JSON payload must return 400 JSON (never 500 AttributeError)
    for raw_body in ('"yes"', "[]", "123"):
        resp = client.delete(
            f"/api/commitments/{cid}",
            headers=_headers(),
            data=raw_body,
            content_type="application/json",
        )
        assert resp.status_code == 400, f"Expected 400 for DELETE body {raw_body}, got {resp.status_code}"
        assert resp.is_json
        assert resp.get_json()["success"] is False

    # DELETE with non-string actor/reason must return 400 JSON
    resp = client.delete(
        f"/api/commitments/{cid}",
        headers=_headers(),
        json={"confirm": True, "actor": 123},
    )
    assert resp.status_code == 400
    assert resp.is_json
    assert resp.get_json()["success"] is False


# Regression: ISSUE-002 — /api/briefing?days= validates bounds (0..365) instead of crashing with OverflowError
def test_api_briefing_validates_days_bounds(qa_api_app):
    app, _ = qa_api_app
    client = app.test_client()

    # Seed an item with a future due date so _is_coming_up executes timedelta(days=within_days)
    client.post(
        "/api/commitments",
        headers=_headers(),
        json={"description": "Future item", "due_date": "2027-01-15"},
    )

    for bad_days in ("9999999999", "-5", "366"):
        resp = client.get(f"/api/briefing?days={bad_days}", headers=_headers())
        assert resp.status_code == 400, f"Expected 400 for days={bad_days}, got {resp.status_code}"
        assert resp.is_json
        assert resp.get_json()["success"] is False

    ok = client.get("/api/briefing?days=0", headers=_headers())
    assert ok.status_code == 200
    assert ok.get_json()["coming_up_days"] == 0


# Regression: ISSUE-003 — Whitespace-only provenance/metadata fields fall back to defaults
def test_api_whitespace_provenance_falls_back_to_defaults(qa_api_app):
    app, _ = qa_api_app
    client = app.test_client()

    resp = client.post(
        "/api/commitments",
        headers=_headers(actor="zara"),
        json={
            "description": "Whitespace fallback check",
            "created_by": "   ",
            "source_kind": "   ",
            "source_title": "   ",
        },
    )
    assert resp.status_code == 201
    c = resp.get_json()["commitment"]
    assert c["created_by"] == "zara"
    assert c["source_kind"] == "agent"
    assert c["source_title"] == "Added by zara"
    assert c["source_id"].startswith("agent:zara:")

    del_resp = client.delete(
        f"/api/commitments/{c['id']}",
        headers=_headers(actor="zara"),
        json={"confirm": True, "actor": "   ", "reason": "   "},
    )
    assert del_resp.status_code == 200
    assert del_resp.get_json()["deleted_by"] == "zara"


# Regression: ISSUE-004 — due_date enforces strict YYYY-MM-DD format
def test_api_due_date_enforces_strict_yyyy_mm_dd(qa_api_app):
    app, _ = qa_api_app
    client = app.test_client()

    for bad_date in ("20261230", "2026-W52-1", "2026-12-30T10:00:00", 20261230):
        resp = client.post(
            "/api/commitments",
            headers=_headers(),
            json={"description": "Bad date test", "due_date": bad_date},
        )
        assert resp.status_code == 400, f"Expected 400 for due_date={bad_date!r}, got {resp.status_code}"
        assert resp.is_json
        assert resp.get_json()["success"] is False

    good = client.post(
        "/api/commitments",
        headers=_headers(),
        json={"description": "Good date test", "due_date": " 2026-12-30 "},
    )
    assert good.status_code == 201
    assert good.get_json()["commitment"]["due_date"] == "2026-12-30"


# Regression: ISSUE-005 — auth supports Config.fs_api_token and case-insensitive Bearer scheme
def test_api_auth_supports_config_token_and_case_insensitive_bearer(monkeypatch):
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        monkeypatch.setenv("FS_ADMIN_USER", "founder")
        monkeypatch.setenv("FS_ADMIN_PASSWORD", "secret")
        monkeypatch.delenv("FS_API_TOKEN", raising=False)
        monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret-key")
        _reset_cache_for_testing()

        config = Config(
            ledger_backend="sqlite",
            ledger_sqlite_path=db_path,
            fs_api_token="config-only-token",
        )
        app = create_app(config)
        app.config["TESTING"] = True
        client = app.test_client()

        # Works with Config.fs_api_token even when env var is unset
        resp = client.get("/api/briefing", headers=_headers(token="config-only-token"))
        assert resp.status_code == 200

        # Works with lowercase 'bearer' scheme per RFC 6750 / RFC 7235
        resp_lower = client.get(
            "/api/briefing",
            headers=_headers(token="config-only-token", scheme="bearer"),
        )
        assert resp_lower.status_code == 200
    finally:
        _reset_cache_for_testing()
        if os.path.exists(db_path):
            os.unlink(db_path)


# Regression: ISSUE-006 — HTTP errors on /api/* return JSON instead of HTML or 302 redirects
def test_api_http_errors_return_json(qa_api_app):
    app, _ = qa_api_app
    client = app.test_client()

    r404 = client.get("/api/does-not-exist", headers=_headers())
    assert r404.status_code == 404
    assert r404.is_json
    assert r404.get_json()["success"] is False

    r405 = client.put("/api/commitments", headers=_headers())
    assert r405.status_code == 405
    assert r405.is_json
    assert r405.get_json()["success"] is False
