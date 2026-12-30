"""Authentication for Founder Signal — single founder sign-in.

Protects the commitment ledger (which may contain email contents) behind a
login gate. Credentials are configured via environment variables:

    FS_ADMIN_USER        admin username (required)
    FS_ADMIN_PASSWORD    admin password (required)
    FLASK_SECRET_KEY     session signing secret (required)
    FS_SESSION_SECURE    set "true" to send session cookie only over HTTPS
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, session, url_for
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_user,
    logout_user,
)
from werkzeug.security import check_password_hash, generate_password_hash

auth_bp = Blueprint("auth", __name__, template_folder="../web/templates")

login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Please sign in to access Founder Signal."
login_manager.login_message_category = "info"
login_manager.session_protection = "strong"

_admin_user_cache = None


def _reset_cache_for_testing() -> None:
    """Clear the cached admin user so env var changes are picked up (tests only)."""
    global _admin_user_cache
    _admin_user_cache = None


@dataclass(frozen=True)
class AdminUser(UserMixin):
    """Single founder admin account."""

    id: str
    username: str
    password_hash: str

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)


def _admin_user() -> AdminUser | None:
    """Build (once) the single admin user from environment variables."""
    global _admin_user_cache
    if _admin_user_cache is not None:
        return _admin_user_cache
    username = os.environ.get("FS_ADMIN_USER")
    password = os.environ.get("FS_ADMIN_PASSWORD")
    if not username or not password:
        return None
    _admin_user_cache = AdminUser(
        id="admin",
        username=username,
        password_hash=generate_password_hash(password),
    )
    return _admin_user_cache


@login_manager.user_loader
def load_user(user_id: str) -> AdminUser | None:
    user = _admin_user()
    if user and user.id == user_id:
        return user
    return None


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        user = _admin_user()
        if not user:
            flash(
                "Authentication is not configured on this server. "
                "Set FS_ADMIN_USER and FS_ADMIN_PASSWORD.",
                "error",
            )
            return render_template("login.html"), 503

        if username == user.username and user.check_password(password):
            login_user(user, remember=True)
            session.permanent = True
            next_url = request.args.get("next") or url_for("dashboard")
            flash("Signed in successfully.", "success")
            return redirect(next_url)

        flash("Invalid username or password.", "error")

    return render_template("login.html")


@auth_bp.route("/logout")
def logout():
    logout_user()
    session.clear()
    flash("Signed out.", "info")
    return redirect(url_for("auth.login"))


def is_auth_enabled() -> bool:
    """Return True if single-founder web login credentials are configured."""
    return _admin_user() is not None


def _expected_api_token(app) -> str:
    """Resolve the configured API Bearer token from app config or environment."""
    return (app.config.get("FS_API_TOKEN") or os.environ.get("FS_API_TOKEN") or "").strip()


def _valid_bearer_token(expected: str) -> bool:
    """Validate Authorization: Bearer <token> against expected token in constant time."""
    if not expected:
        return False
    auth_header = request.headers.get("Authorization", "").strip()
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    provided = parts[1].strip()
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def init_app(app) -> None:
    """Initialize Flask-Login and register the auth blueprint on the app."""
    login_manager.init_app(app)
    app.register_blueprint(auth_bp)

    @app.before_request
    def _require_login():
        g.api_authenticated = False
        g.api_actor = None

        # Allow auth routes, static files, the public landing page, and the error handler.
        if request.endpoint in (
            "auth.login",
            "auth.logout",
            "static",
            "index",
        ) or (request.endpoint and request.endpoint.startswith("auth.")):
            return

        is_api = request.path.startswith("/api/")
        expected_token = _expected_api_token(app)

        # Bearer token unlocks /api/* endpoints only (never HTML admin pages).
        if is_api and _valid_bearer_token(expected_token):
            g.api_authenticated = True
            actor = (request.headers.get("X-Actor") or "").strip().lower()
            g.api_actor = actor or "api"
            return

        if current_user.is_authenticated:
            g.api_actor = "web"
            return

        # When neither admin login nor API token is configured (local dev mode), bypass login.
        has_admin = _admin_user() is not None
        has_api_token = bool(expected_token)
        if not has_admin and not has_api_token:
            return

        if is_api:
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("auth.login", next=request.path))
