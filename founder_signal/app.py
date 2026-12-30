"""Flask web interface for Founder Signal.

Inspect the commitment ledger, review proposed changes, and confirm actions.
The agent proposes; the user confirms.
"""

from __future__ import annotations

import os
import re
import shutil
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional
from flask import Flask, g, jsonify, render_template, request, redirect, url_for, flash

from .config import Config
from .extraction import classify_track
from .ledger import open_ledger
from .models import Commitment, ProcessingLog, Source
from .reconciliation import reconcile, build_pending_change
from .briefing import generate_briefing
from .notifications import notify_morning_briefing, send_discord_alert
from . import auth


def _allowed_file(filename: str, config: Config) -> bool:
    ext = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    allowed = {e.strip().lower() for e in config.upload_extensions.split(",")}
    return ext in allowed


def _process_source(source, config: Config, use_llm: bool = False) -> tuple[int, list, object]:
    """Run extraction + reconciliation for a source, add commitments to ledger.

    Returns (new_commitment_count, issues, extraction_result).
    """
    from .extraction import extract, to_commitments

    ledger = open_ledger(config)
    try:
        result = extract(source, use_llm=use_llm, config=config)
        source.extractor = result.extractor
        ledger.add_source(source)
        proposed = to_commitments(result, source.id)
        reconciliation = reconcile(
            ledger, proposed, within_days=config.briefing_coming_up_days
        )
        for c in reconciliation.new_commitments:
            ledger.add_commitment(c)
        for issue in reconciliation.issues:
            if issue.kind == "change" and issue.proposed is not None:
                existing_c = ledger.get_commitment(issue.commitment_id)
                if existing_c:
                    existing_c.pending_change = build_pending_change(existing_c, issue.proposed, issue.description)
                    ledger.update_commitment(existing_c)
        return len(reconciliation.new_commitments), reconciliation.issues, result
    finally:
        ledger.close()


def _extract_sender_from_source(source: Optional[Source]) -> Optional[str]:
    """Extract sender email or domain identifier from source metadata for rule suggestions."""
    if not source:
        return None
    text = f"{source.title}\n{source.body}"
    match = re.search(r"[\w.+-]+@[\w-]+\.[a-zA-Z0-9-.]+", text)
    if match:
        return match.group(0).lower()
    if "@" in source.id:
        match = re.search(r"[\w.+-]+@[\w-]+\.[a-zA-Z0-9-.]+", source.id)
        if match:
            return match.group(0).lower()
    return None


def create_app(config: Config | None = None) -> Flask:
    template_folder = os.path.join(os.path.dirname(__file__), "web", "templates")
    app = Flask(__name__, template_folder=template_folder)
    config = config or Config.from_env()
    app.config["SECRET_KEY"] = config.flask_secret_key
    app.config["MAX_CONTENT_LENGTH"] = config.max_upload_mb * 1024 * 1024
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = config.session_cookie_secure
    app.config["PERMANENT_SESSION_LIFETIME"] = 7 * 24 * 60 * 60  # 7 days
    app.config["FS_API_TOKEN"] = config.fs_api_token

    auth.init_app(app)

    @app.errorhandler(404)
    def not_found_error(error):
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "Not found"}), 404
        return error

    @app.errorhandler(405)
    def method_not_allowed_error(error):
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "Method not allowed"}), 405
        return error

    @app.errorhandler(413)
    def request_entity_too_large(error):
        msg = f"File too large. Maximum allowed upload size is {config.max_upload_mb} MB."
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": msg}), 413
        flash(msg, "error")
        return redirect(url_for("dashboard"))

    @app.route("/")
    def index():
        """Public product landing page."""
        return render_template("landing.html", auth_enabled=auth.is_auth_enabled())

    @app.route("/dashboard")
    def dashboard():
        ledger = open_ledger(config)
        try:
            settings = ledger.get_settings()
            due_soon_days = int(settings.get("due_soon_days", config.briefing_coming_up_days or 3))
            briefing = generate_briefing(ledger, coming_up_days=due_soon_days)
            commitments = ledger.list_commitments()
            sources = {s.id: s for s in ledger.list_sources()}
        finally:
            ledger.close()

        # Group commitments by source_id for topic/email grouping
        groups = []
        ungrouped = []
        for c in commitments:
            src = sources.get(c.source_id)
            if src:
                groups.append((src, c))
            else:
                ungrouped.append(c)

        # Build ordered list of (source, [commitments]) tuples
        source_groups: dict[str, tuple[Source, list[Commitment]]] = {}
        for src, c in groups:
            if src.id not in source_groups:
                source_groups[src.id] = (src, [])
            source_groups[src.id][1].append(c)

        # Sort groups by source received_at (newest first), then by commitment due date
        ordered_groups = sorted(
            source_groups.values(),
            key=lambda item: (
                item[0].received_at.isoformat() if item[0].received_at else "",
                item[0].created_at.isoformat(),
            ),
            reverse=True,
        )

        inbox_path = Path(os.path.expanduser(config.inbox_folder))
        needs_trans_dir = inbox_path / "needs_transcription"
        needs_transcription_count = (
            len([f for f in needs_trans_dir.iterdir() if f.is_file()])
            if needs_trans_dir.exists()
            else 0
        )

        # Categorize for the Small Daily Action List (Item 2)
        active_commitments = [c for c in commitments if c.status in ("open", "in_progress")]
        pending_proposals = [c for c in active_commitments if c.pending_change]
        proposal_ids = {c.id for c in pending_proposals}
        do_now = [c for c in briefing.do_now if c.id not in proposal_ids]
        do_now_ids = {c.id for c in do_now}

        # New commitments: active commitments needing attention not in do_now or proposals
        new_commitments = [
            c for c in active_commitments
            if c.id not in proposal_ids and c.id not in do_now_ids
        ]

        # History / Settled: done, ignore, waiting, deferred
        history_commitments = [
            c for c in commitments
            if c.status in ("done", "ignore", "waiting", "deferred")
        ]

        # Filter predictability & rule suggestions (Items 1 & 6)
        excluded_count = settings.get("excluded_count", 0)
        pending_rules = [
            r for r in settings.get("suggested_rules", [])
            if r.get("status") == "pending"
        ]

        return render_template(
            "index.html",
            briefing=briefing,
            commitments=commitments,
            do_now=do_now,
            pending_proposals=pending_proposals,
            new_commitments=new_commitments,
            history_commitments=history_commitments,
            pending_rules=pending_rules,
            excluded_count=excluded_count,
            settings=settings,
            source_groups=ordered_groups,
            ungrouped_commitments=ungrouped,
            needs_transcription_count=needs_transcription_count,
        )

    @app.route("/commitments/<commitment_id>", methods=["GET", "POST"])
    def commitment_detail(commitment_id):
        ledger = open_ledger(config)
        try:
            commitment = ledger.get_commitment(commitment_id)
            if not commitment:
                flash("Commitment not found.", "error")
                return redirect(url_for("dashboard"))
            source = ledger.get_source(commitment.source_id)
            if request.method == "POST":
                action = request.form.get("action")
                if action == "update":
                    commitment.description = request.form.get("description", commitment.description)
                    owner_select = request.form.get("owner_select")
                    if owner_select == "__custom__":
                        commitment.owner = (request.form.get("owner_custom") or "").strip() or None
                    elif owner_select is not None:
                        commitment.owner = owner_select.strip() or None
                    else:
                        commitment.owner = request.form.get("owner") or None
                    commitment.due_date = request.form.get("due_date") or None
                    st = request.form.get("status")
                    if st in ("open", "in_progress", "done", "waiting", "deferred", "ignore"):
                        commitment.status = st
                    if "track" in request.form:
                        raw_track = (request.form.get("track") or "").strip().lower()
                        if raw_track in ("code", "non_code"):
                            commitment.track = raw_track
                        elif raw_track == "":
                            commitment.track = None
                    commitment.evidence = request.form.get("evidence", commitment.evidence)
                    ledger.update_commitment(commitment)
                    flash("Commitment updated.", "success")
                elif action == "confirm":
                    # Mark as confirmed (still open, but acknowledged).
                    ledger.update_commitment(commitment)
                    flash("Commitment confirmed.", "success")
                elif action == "accept_proposal":
                    if commitment.pending_change:
                        p = commitment.pending_change
                        if "due_date" in p and p["due_date"] is not None:
                            commitment.due_date = p["due_date"]
                        if "owner" in p and p["owner"] is not None:
                            commitment.owner = p["owner"]
                        if p.get("evidence"):
                            commitment.evidence = p["evidence"]
                        commitment.pending_change = None
                        ledger.update_commitment(commitment)
                        flash("Proposed change accepted and applied.", "success")
                elif action == "reject_proposal":
                    commitment.pending_change = None
                    ledger.update_commitment(commitment)
                    flash("Proposed change rejected.", "info")
                elif action == "hard_delete":
                    if request.form.get("confirm_delete") != "yes":
                        flash("Permanent delete requires confirmation.", "error")
                        return redirect(url_for("commitment_detail", commitment_id=commitment_id))
                    if not ledger.delete_commitment(commitment_id):
                        flash("Commitment was already deleted.", "info")
                        return redirect(url_for("dashboard"))
                    ledger.add_processing_log(
                        ProcessingLog(
                            id=f"delete:{commitment_id}:{uuid.uuid4().hex[:8]}",
                            filename=f"hard_delete:{commitment_id}",
                            kind="audit",
                            source_id=commitment.source_id,
                            status="deleted",
                            commitment_count=0,
                            error_message=f"Deleted by web UI: {commitment.description[:120]}",
                        )
                    )
                    flash("Item permanently deleted from ledger.", "success")
                    return redirect(url_for("dashboard"))
                return redirect(url_for("commitment_detail", commitment_id=commitment_id))
        finally:
            ledger.close()
        return render_template("commitment.html", commitment=commitment, source=source)

    @app.route("/commitments/<commitment_id>/status", methods=["POST"])
    def commitment_status(commitment_id):
        """Quick status change: mark done, ignore, reopen, etc."""
        ledger = open_ledger(config)
        try:
            commitment = ledger.get_commitment(commitment_id)
            if not commitment:
                flash("Commitment not found.", "error")
                return redirect(url_for("dashboard"))
            new_status = request.form.get("status")
            if new_status not in ("open", "in_progress", "done", "waiting", "deferred", "ignore"):
                flash("Invalid status.", "error")
                return redirect(url_for("commitment_detail", commitment_id=commitment_id))
            commitment.status = new_status
            ledger.update_commitment(commitment)

            if new_status == "ignore":
                source = ledger.get_source(commitment.source_id)
                sender = _extract_sender_from_source(source)
                if sender:
                    ledger.record_dismissal(sender, title=source.title if source else None)

            flash(f"Commitment marked as {new_status}.", "success")
        finally:
            ledger.close()
        return redirect(request.form.get("next") or url_for("dashboard"))

    @app.route("/api/commitments/<commitment_id>/status", methods=["POST"])
    def api_commitment_status(commitment_id):
        """Asynchronous JSON status update endpoint for instant optimistic UI."""
        ledger = open_ledger(config)
        try:
            commitment = ledger.get_commitment(commitment_id)
            if not commitment:
                return {"success": False, "error": "Commitment not found"}, 404
            data = request.get_json(silent=True) or request.form
            new_status = data.get("status")
            if new_status not in ("open", "in_progress", "done", "waiting", "deferred", "ignore"):
                return {"success": False, "error": "Invalid status"}, 400
            commitment.status = new_status
            ledger.update_commitment(commitment)

            suggested_rule = None
            if new_status == "ignore":
                source = ledger.get_source(commitment.source_id)
                sender = _extract_sender_from_source(source)
                if sender:
                    suggested_rule = ledger.record_dismissal(sender, title=source.title if source else None)

            return {
                "success": True,
                "id": commitment_id,
                "status": new_status,
                "suggested_rule": suggested_rule,
            }
        finally:
            ledger.close()

    @app.route("/api/commitments/<commitment_id>/owner", methods=["POST"])
    def api_commitment_owner(commitment_id):
        """Asynchronous quick owner assignment from dashboard or detail."""
        ledger = open_ledger(config)
        try:
            commitment = ledger.get_commitment(commitment_id)
            if not commitment:
                return {"success": False, "error": "Commitment not found"}, 404
            data = request.get_json(silent=True) or request.form
            new_owner = (data.get("owner") or "").strip() or None
            commitment.owner = new_owner
            ledger.update_commitment(commitment)
            return {
                "success": True,
                "id": commitment_id,
                "owner": commitment.owner,
            }
        finally:
            ledger.close()

    @app.route("/api/commitments/<commitment_id>/track", methods=["POST"])
    def api_commitment_track(commitment_id):
        """Asynchronous quick track assignment ('code' | 'non_code' | '') from dashboard."""
        ledger = open_ledger(config)
        try:
            commitment = ledger.get_commitment(commitment_id)
            if not commitment:
                return jsonify({"success": False, "error": "Commitment not found"}), 404
            data = request.get_json(silent=True) or request.form
            raw_track = (data.get("track") or "").strip().lower()
            if raw_track == "":
                commitment.track = None
            elif raw_track in _VALID_TRACKS:
                commitment.track = raw_track
            else:
                return jsonify({"success": False, "error": f"Invalid track: {raw_track}"}), 400
            ledger.update_commitment(commitment)
            return jsonify({
                "success": True,
                "id": commitment_id,
                "track": commitment.track,
            })
        finally:
            ledger.close()

    @app.route("/api/commitments/backfill_tracks", methods=["POST"])
    def api_backfill_tracks():
        """Auto-classify all commitments whose track is unassigned (supports dry_run)."""
        data = request.get_json(silent=True) or {}
        dry_run = bool(data.get("dry_run"))
        ledger = open_ledger(config)
        try:
            commitments = ledger.list_commitments()
            counts = {"code": 0, "non_code": 0}
            updated = 0
            for c in commitments:
                if c.track in _VALID_TRACKS:
                    continue
                assigned = classify_track(c.description, c.evidence)
                counts[assigned] += 1
                updated += 1
                if not dry_run:
                    c.track = assigned
                    ledger.update_commitment(c)
            return jsonify({
                "success": True,
                "dry_run": dry_run,
                "updated": updated,
                "counts": counts,
            })
        finally:
            ledger.close()

    @app.route("/api/commitments/<commitment_id>/update", methods=["POST"])
    def api_commitment_update(commitment_id):
        """Fast asynchronous update endpoint for edit view."""
        ledger = open_ledger(config)
        try:
            commitment = ledger.get_commitment(commitment_id)
            if not commitment:
                return {"success": False, "error": "Commitment not found"}, 404
            data = request.get_json(silent=True) or request.form
            
            if "description" in data and data.get("description"):
                commitment.description = data["description"].strip()
                
            owner_select = data.get("owner_select")
            if owner_select == "__custom__":
                commitment.owner = (data.get("owner_custom") or "").strip() or None
            elif owner_select is not None:
                commitment.owner = owner_select.strip() or None
            elif "owner" in data:
                commitment.owner = (data.get("owner") or "").strip() or None
                
            if "due_date" in data:
                commitment.due_date = (data.get("due_date") or "").strip() or None
                
            if "status" in data:
                st = data.get("status")
                if st in ("open", "in_progress", "done", "waiting", "deferred", "ignore"):
                    commitment.status = st

            if "track" in data:
                raw_track = (data.get("track") or "").strip().lower()
                if raw_track in ("code", "non_code"):
                    commitment.track = raw_track
                elif raw_track == "":
                    commitment.track = None

            if "evidence" in data:
                commitment.evidence = data.get("evidence") or ""
                
            ledger.update_commitment(commitment)
            return {
                "success": True,
                "id": commitment_id,
                "commitment": commitment.to_dict(),
            }
        finally:
            ledger.close()

    @app.route("/api/commitments/<commitment_id>/accept_proposal", methods=["POST"])
    def api_accept_proposal(commitment_id):
        """Accept a proposed change in-place without page reload."""
        ledger = open_ledger(config)
        try:
            commitment = ledger.get_commitment(commitment_id)
            if not commitment:
                return {"success": False, "error": "Commitment not found"}, 404
            if not commitment.pending_change:
                return {"success": False, "error": "No pending change"}, 400
            p = commitment.pending_change
            if "due_date" in p and p["due_date"] is not None:
                commitment.due_date = p["due_date"]
            if "owner" in p and p["owner"] is not None:
                commitment.owner = p["owner"]
            if p.get("evidence"):
                commitment.evidence = p["evidence"]
            commitment.pending_change = None
            ledger.update_commitment(commitment)
            return {
                "success": True,
                "id": commitment_id,
                "due_date": commitment.due_date,
                "owner": commitment.owner,
            }
        finally:
            ledger.close()

    @app.route("/api/commitments/<commitment_id>/reject_proposal", methods=["POST"])
    def api_reject_proposal(commitment_id):
        """Reject a proposed change in-place without page reload."""
        ledger = open_ledger(config)
        try:
            commitment = ledger.get_commitment(commitment_id)
            if not commitment:
                return {"success": False, "error": "Commitment not found"}, 404
            commitment.pending_change = None
            ledger.update_commitment(commitment)
            return {"success": True, "id": commitment_id}
        finally:
            ledger.close()

    @app.route("/api/rules/<rule_id>/accept", methods=["POST"])
    def api_accept_rule(rule_id):
        """Accept a suggested rule learned from user dismissals."""
        ledger = open_ledger(config)
        try:
            ok = ledger.accept_suggested_rule(rule_id)
            if not ok:
                return {"success": False, "error": "Rule not found or already processed"}, 404
            return {"success": True, "rule_id": rule_id}
        finally:
            ledger.close()

    @app.route("/api/rules/<rule_id>/dismiss", methods=["POST"])
    def api_dismiss_rule(rule_id):
        """Dismiss a suggested rule without applying it."""
        ledger = open_ledger(config)
        try:
            ok = ledger.dismiss_suggested_rule(rule_id)
            if not ok:
                return {"success": False, "error": "Rule not found or already processed"}, 404
            return {"success": True, "rule_id": rule_id}
        finally:
            ledger.close()

    @app.route("/api/settings/reset_excluded", methods=["POST"])
    def api_reset_excluded():
        """Reset excluded message counter (strict JSON API endpoint)."""
        ledger = open_ledger(config)
        try:
            ledger.reset_excluded_count()
            return jsonify({"success": True, "excluded_count": 0})
        finally:
            ledger.close()

    # ── Agent / Automation JSON REST API ──────────────────────────────────────
    _VALID_STATUSES = ("open", "in_progress", "done", "waiting", "deferred", "ignore")
    _VALID_DIRECTIONS = ("user_committing", "user_requested", "third_party")
    _VALID_TRACKS = ("code", "non_code")
    _ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

    def _serialize_commitment(c: Commitment, sources_map: dict[str, Source]) -> dict:
        data = c.to_dict()
        src = sources_map.get(c.source_id)
        data["source_title"] = src.title if src else None
        data["source_kind"] = src.kind if src else None
        data["source_extractor"] = src.extractor if src else None
        return data

    def _opt_str(data: dict, key: str) -> tuple[bool, Optional[str]]:
        val = data.get(key)
        if val is None:
            return True, None
        if not isinstance(val, str):
            return False, None
        cleaned = val.strip()
        return True, (cleaned or None)

    def _validate_iso_date(val: object) -> tuple[bool, Optional[str]]:
        if val is None or val == "":
            return True, None
        if not isinstance(val, str):
            return False, None
        cleaned = val.strip()
        if not cleaned:
            return True, None
        if not _ISO_DATE_RE.match(cleaned):
            return False, None
        try:
            date.fromisoformat(cleaned)
            return True, cleaned
        except ValueError:
            return False, None

    @app.route("/api/briefing", methods=["GET"])
    def api_briefing():
        """Return structured morning briefing JSON for agents and automations."""
        ledger = open_ledger(config)
        try:
            settings = ledger.get_settings()
            days_arg = request.args.get("days")
            try:
                due_soon_days = int(days_arg) if days_arg is not None and days_arg != "" else int(settings.get("due_soon_days", config.briefing_coming_up_days or 7))
            except ValueError:
                return jsonify({"success": False, "error": "days must be an integer"}), 400
            if due_soon_days < 0 or due_soon_days > 365:
                return jsonify({"success": False, "error": "days must be between 0 and 365"}), 400
            briefing = generate_briefing(ledger, coming_up_days=due_soon_days, config=config)
            sources_map = {s.id: s for s in ledger.list_sources()}
            active_items = [c for c in ledger.list_commitments() if c.status in ("open", "in_progress")]
            track_counts = {
                "code": sum(1 for c in active_items if c.track == "code"),
                "non_code": sum(1 for c in active_items if c.track == "non_code"),
                "unassigned": sum(1 for c in active_items if c.track not in _VALID_TRACKS),
            }
            return jsonify({
                "success": True,
                "summary": briefing.summary,
                "generated_at": briefing.generated_at.isoformat(),
                "coming_up_days": due_soon_days,
                "counts": {
                    "do_now": len(briefing.do_now),
                    "coming_up": len(briefing.coming_up),
                    "waiting_on": len(briefing.waiting_on),
                    "needs_clarification": len(briefing.needs_clarification),
                },
                "track_counts": track_counts,
                "do_now": [_serialize_commitment(c, sources_map) for c in briefing.do_now],
                "coming_up": [_serialize_commitment(c, sources_map) for c in briefing.coming_up],
                "waiting_on": [_serialize_commitment(c, sources_map) for c in briefing.waiting_on],
                "needs_clarification": [_serialize_commitment(c, sources_map) for c in briefing.needs_clarification],
            })
        finally:
            ledger.close()

    @app.route("/api/commitments", methods=["GET", "POST"])
    def api_commitments():
        """List commitments (with optional filters) or create a new commitment with provenance."""
        ledger = open_ledger(config)
        try:
            if request.method == "GET":
                status_filter = (request.args.get("status") or "").strip().lower()
                if status_filter and status_filter != "all":
                    if status_filter not in _VALID_STATUSES:
                        return jsonify({"success": False, "error": f"Invalid status: {status_filter}"}), 400
                    commitments = ledger.list_commitments(status=status_filter)
                else:
                    commitments = ledger.list_commitments()

                sources_map = {s.id: s for s in ledger.list_sources()}
                created_by_filter = (request.args.get("created_by") or "").strip().lower()
                owner_filter = (request.args.get("owner") or "").strip().lower()
                source_kind_filter = (request.args.get("source_kind") or "").strip().lower()
                track_filter = (request.args.get("track") or "").strip().lower()
                if track_filter and track_filter not in ("all", "unassigned", *_VALID_TRACKS):
                    return jsonify({"success": False, "error": f"Invalid track: {track_filter}"}), 400
                q = (request.args.get("q") or "").strip().lower()

                filtered = []
                for c in commitments:
                    src = sources_map.get(c.source_id)
                    if created_by_filter and (c.created_by or "").strip().lower() != created_by_filter:
                        continue
                    if owner_filter and owner_filter not in (c.owner or "").strip().lower():
                        continue
                    if source_kind_filter and (src.kind.lower() if src else "") != source_kind_filter:
                        continue
                    if track_filter and track_filter != "all":
                        if track_filter == "unassigned":
                            if c.track in _VALID_TRACKS:
                                continue
                        elif (c.track or "").strip().lower() != track_filter:
                            continue
                    if q:
                        haystack = f"{c.description} {c.evidence or ''} {c.owner or ''} {src.title if src else ''}".lower()
                        if q not in haystack:
                            continue
                    filtered.append(_serialize_commitment(c, sources_map))

                return jsonify({
                    "success": True,
                    "count": len(filtered),
                    "commitments": filtered,
                })

            # POST: create a commitment with explicit agent/source provenance
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"success": False, "error": "JSON body required"}), 400

            str_fields = {}
            for field_name in (
                "description",
                "status",
                "direction",
                "track",
                "created_by",
                "source_id",
                "source_kind",
                "source_title",
                "source_body",
                "owner",
                "decision",
                "follow_up",
                "evidence",
            ):
                ok_str, parsed_str = _opt_str(data, field_name)
                if not ok_str:
                    return jsonify({"success": False, "error": f"{field_name} must be a string"}), 400
                str_fields[field_name] = parsed_str

            description = str_fields["description"]
            if not description:
                return jsonify({"success": False, "error": "description is required"}), 400

            status = (str_fields["status"] or "open").lower()
            if status not in _VALID_STATUSES:
                return jsonify({"success": False, "error": f"Invalid status: {status}"}), 400

            direction = str_fields["direction"]
            if direction is not None and direction not in _VALID_DIRECTIONS:
                return jsonify({"success": False, "error": f"Invalid direction: {direction}"}), 400

            raw_track = str_fields["track"]
            if raw_track is not None:
                track = raw_track.lower()
                if track not in _VALID_TRACKS:
                    return jsonify({"success": False, "error": f"Invalid track: {raw_track}"}), 400
            else:
                track = classify_track(description, str_fields["evidence"] or "")

            ok_due, due_date = _validate_iso_date(data.get("due_date"))
            if not ok_due:
                return jsonify({"success": False, "error": "due_date must be ISO YYYY-MM-DD"}), 400

            actor = (str_fields["created_by"] or getattr(g, "api_actor", None) or "api").strip().lower() or "api"
            source_id = str_fields["source_id"] or ""
            source_kind = str_fields["source_kind"] or "agent"
            source_title = str_fields["source_title"] or f"Added by {actor}"
            evidence = str_fields["evidence"] or ""
            source_body = str_fields["source_body"] or evidence or description
            now = datetime.now(timezone.utc)

            if source_id:
                existing_source = ledger.get_source(source_id)
                if existing_source:
                    source = existing_source
                else:
                    source = Source(
                        id=source_id,
                        kind=source_kind,
                        title=source_title,
                        body=source_body,
                        received_at=now,
                        created_at=now,
                        extractor=actor,
                    )
                    ledger.add_source(source)
            else:
                source_id = f"agent:{actor}:{uuid.uuid4().hex[:12]}"
                source = Source(
                    id=source_id,
                    kind=source_kind,
                    title=source_title,
                    body=source_body,
                    received_at=now,
                    created_at=now,
                    extractor=actor,
                )
                ledger.add_source(source)

            commitment = Commitment(
                id=uuid.uuid4().hex[:12],
                source_id=source.id,
                description=description,
                owner=str_fields["owner"],
                due_date=due_date,
                direction=direction,
                decision=str_fields["decision"],
                follow_up=str_fields["follow_up"],
                status=status,
                evidence=evidence,
                created_by=actor,
                track=track,
                created_at=now,
                updated_at=now,
            )
            ledger.add_commitment(commitment)
            ledger.add_processing_log(
                ProcessingLog(
                    id=f"api-add:{commitment.id}",
                    filename=f"api:{source.title}",
                    kind=source.kind,
                    source_id=source.id,
                    received_at=now,
                    processed_at=now,
                    status="ok",
                    commitment_count=1,
                )
            )
            return jsonify({
                "success": True,
                "commitment": _serialize_commitment(commitment, {source.id: source}),
                "source": source.to_dict(),
            }), 201
        finally:
            ledger.close()

    @app.route("/api/commitments/<commitment_id>", methods=["GET", "PATCH", "DELETE"])
    def api_commitment_item(commitment_id):
        """Get, update, or confirmation-gated hard-delete a single commitment."""
        ledger = open_ledger(config)
        try:
            commitment = ledger.get_commitment(commitment_id)
            if not commitment:
                return jsonify({"success": False, "error": "Commitment not found"}), 404

            source = ledger.get_source(commitment.source_id)
            sources_map = {source.id: source} if source else {}

            if request.method == "GET":
                return jsonify({
                    "success": True,
                    "commitment": _serialize_commitment(commitment, sources_map),
                    "source": source.to_dict() if source else None,
                })

            if request.method == "PATCH":
                data = request.get_json(silent=True)
                if not isinstance(data, dict):
                    return jsonify({"success": False, "error": "JSON body required"}), 400

                for field_name in (
                    "description",
                    "owner",
                    "direction",
                    "track",
                    "decision",
                    "follow_up",
                    "evidence",
                    "status",
                ):
                    if field_name in data:
                        ok_str, _ = _opt_str(data, field_name)
                        if not ok_str:
                            return jsonify({"success": False, "error": f"{field_name} must be a string"}), 400

                if "description" in data:
                    _, desc = _opt_str(data, "description")
                    if not desc:
                        return jsonify({"success": False, "error": "description cannot be empty"}), 400
                    commitment.description = desc
                if "owner" in data:
                    _, commitment.owner = _opt_str(data, "owner")
                if "due_date" in data:
                    ok_due, due_date = _validate_iso_date(data.get("due_date"))
                    if not ok_due:
                        return jsonify({"success": False, "error": "due_date must be ISO YYYY-MM-DD"}), 400
                    commitment.due_date = due_date
                if "direction" in data:
                    _, direction = _opt_str(data, "direction")
                    if direction is not None and direction not in _VALID_DIRECTIONS:
                        return jsonify({"success": False, "error": f"Invalid direction: {direction}"}), 400
                    commitment.direction = direction
                if "track" in data:
                    _, raw_track = _opt_str(data, "track")
                    if raw_track is None:
                        commitment.track = None
                    else:
                        new_track = raw_track.lower()
                        if new_track not in _VALID_TRACKS:
                            return jsonify({"success": False, "error": f"Invalid track: {raw_track}"}), 400
                        commitment.track = new_track
                if "decision" in data:
                    _, commitment.decision = _opt_str(data, "decision")
                if "follow_up" in data:
                    _, commitment.follow_up = _opt_str(data, "follow_up")
                if "evidence" in data:
                    _, ev = _opt_str(data, "evidence")
                    commitment.evidence = ev or ""
                suggested_rule = None
                if "status" in data:
                    _, raw_status = _opt_str(data, "status")
                    new_status = (raw_status or "").lower()
                    if new_status not in _VALID_STATUSES:
                        return jsonify({"success": False, "error": f"Invalid status: {new_status}"}), 400
                    commitment.status = new_status
                    if new_status == "ignore":
                        sender = _extract_sender_from_source(source)
                        if sender:
                            suggested_rule = ledger.record_dismissal(sender, title=source.title if source else None)

                ledger.update_commitment(commitment)
                return jsonify({
                    "success": True,
                    "commitment": _serialize_commitment(commitment, sources_map),
                    "suggested_rule": suggested_rule,
                })

            # DELETE: permanent hard-delete requires explicit confirmation (confirm=true)
            raw_body = request.get_json(silent=True)
            if raw_body is not None and not isinstance(raw_body, dict):
                return jsonify({"success": False, "error": "JSON body must be an object"}), 400
            body = raw_body or {}
            confirmed = (
                (request.args.get("confirm") or "").strip().lower() == "true"
                or body.get("confirm") is True
            )
            if not confirmed:
                return jsonify({
                    "success": False,
                    "requires_confirmation": True,
                    "error": (
                        "Hard delete permanently removes this item and requires explicit confirmation "
                        "(pass ?confirm=true or JSON {\"confirm\": true}). For soft removal, update "
                        "status to 'ignore' or 'done'."
                    ),
                    "commitment": _serialize_commitment(commitment, sources_map),
                }), 409

            ok_actor, parsed_actor = _opt_str(body, "actor")
            if not ok_actor:
                return jsonify({"success": False, "error": "actor must be a string"}), 400
            ok_reason, parsed_reason = _opt_str(body, "reason")
            if not ok_reason:
                return jsonify({"success": False, "error": "reason must be a string"}), 400

            actor = (parsed_actor or getattr(g, "api_actor", None) or "api").strip().lower() or "api"
            reason = parsed_reason or "hard delete via API"
            deleted_snapshot = _serialize_commitment(commitment, sources_map)
            if not ledger.delete_commitment(commitment_id):
                return jsonify({"success": False, "error": "Commitment not found"}), 404
            ledger.add_processing_log(
                ProcessingLog(
                    id=f"delete:{commitment_id}:{uuid.uuid4().hex[:8]}",
                    filename=f"hard_delete:{commitment_id}",
                    kind="audit",
                    source_id=commitment.source_id,
                    status="deleted",
                    commitment_count=0,
                    error_message=f"Deleted by {actor} ({reason}): {commitment.description[:120]}",
                )
            )
            return jsonify({
                "success": True,
                "deleted": True,
                "id": commitment_id,
                "deleted_by": actor,
                "commitment": deleted_snapshot,
            })
        finally:
            ledger.close()

    @app.route("/api/sources", methods=["GET"])
    def api_sources():
        """List ingested sources (emails, voice notes, transcripts, agent entries)."""
        ledger = open_ledger(config)
        try:
            kind_filter = (request.args.get("kind") or "").strip().lower()
            extractor_filter = (request.args.get("extractor") or "").strip().lower()
            q = (request.args.get("q") or "").strip().lower()
            try:
                limit = min(max(int(request.args.get("limit", "50")), 1), 200)
            except ValueError:
                return jsonify({"success": False, "error": "limit must be an integer"}), 400

            results = []
            for s in ledger.list_sources():
                if kind_filter and (s.kind or "").lower() != kind_filter:
                    continue
                if extractor_filter and (s.extractor or "").lower() != extractor_filter:
                    continue
                if q and q not in f"{s.title} {s.id}".lower():
                    continue
                d = s.to_dict()
                d["body_preview"] = (s.body or "")[:240]
                del d["body"]
                results.append(d)
                if len(results) >= limit:
                    break

            return jsonify({"success": True, "count": len(results), "sources": results})
        finally:
            ledger.close()

    @app.route("/ingest", methods=["GET", "POST"])
    def ingest():
        if request.method == "POST":
            kind = request.form.get("kind", "text")
            title = request.form.get("title") or "Web Upload"
            body = request.form.get("body", "")
            use_llm = config.use_llm

            inbox_path = Path(os.path.expanduser(config.inbox_folder))
            inbox_path.mkdir(parents=True, exist_ok=True)

            if "file" in request.files and request.files["file"].filename:
                file = request.files["file"]
                safe_name = "".join(c if c.isalnum() or c in "-_. " else "_" for c in file.filename)
                saved_path = inbox_path / safe_name
                file.save(str(saved_path))
                title = file.filename
                ext = saved_path.suffix.lower()

                if ext in {".mp3", ".wav", ".m4a", ".ogg", ".aac"}:
                    kind = "voice-note"
                    from .inbox import _transcribe_audio
                    transcript = _transcribe_audio(saved_path)
                    if transcript:
                        body = transcript
                    else:
                        flash("Audio uploaded, but local transcription failed. Saved to inbox.", "warning")
                        return redirect(url_for("dashboard"))
                elif ext == ".pdf":
                    kind = "document"
                    from .inbox import _extract_pdf_text
                    pdf_text = _extract_pdf_text(saved_path)
                    if pdf_text:
                        body = pdf_text
                    else:
                        flash("Could not extract text from uploaded PDF.", "error")
                        return redirect(url_for("dashboard"))
                else:
                    try:
                        body = saved_path.read_text(encoding="utf-8", errors="replace")
                    except Exception as exc:
                        flash(f"Error reading file: {exc}", "error")
                        return redirect(url_for("dashboard"))

                saved_path.unlink(missing_ok=True)

            if not body or not body.strip():
                flash("No text content provided for ingestion.", "error")
                return redirect(url_for("ingest"))

            source_id = f"web:{kind}:{title}:{int(datetime.now(timezone.utc).timestamp())}"
            source = Source(id=source_id, kind=kind, title=title, body=body)

            try:
                new_count, issues, result = _process_source(source, config, use_llm=use_llm)
                flash(f"Ingested '{title}': {new_count} commitment(s) extracted.", "success")
                return redirect(url_for("dashboard"))
            except Exception as exc:
                flash(f"Ingestion error: {exc}", "error")
                return redirect(url_for("ingest"))

        return render_template("ingest.html")

    @app.route("/settings", methods=["GET", "POST"])
    def settings_view():
        ledger = open_ledger(config)
        try:
            settings = ledger.get_settings()
            if request.method == "POST":
                actions = request.form.getlist("action")
                if len(set(actions)) > 1:
                    flash("Invalid request: conflicting actions received.", "error")
                    return redirect(url_for("settings_view"))
                action = actions[0] if actions else None
                if not action:
                    flash("No valid action specified in request.", "error")
                    return redirect(url_for("settings_view"))
                if action == "save":
                    vip_emails = [e.strip().lower() for e in request.form.get("vip_emails", "").splitlines() if e.strip()]
                    vip_domains = [d.strip().lower().lstrip("@") for d in request.form.get("vip_domains", "").splitlines() if d.strip()]
                    vip_keywords = [k.strip() for k in request.form.get("vip_keywords", "").splitlines() if k.strip()]
                    discord_target = request.form.get("discord_alerts_target", "discord:alerts-and-logs").strip()
                    app_url = request.form.get("app_url", "https://founder-signal.builtbyanthony.tech").strip()

                    # Scan rules
                    only_scan_vip = bool(request.form.get("only_scan_vip"))
                    include_directly_addressed = bool(request.form.get("include_directly_addressed"))
                    auto_ignore_bulk = bool(request.form.get("auto_ignore_bulk"))

                    # Categorized VIP People list
                    vip_people = []
                    # 1. Co-founders
                    cofounder_names = request.form.getlist("cofounder_name")
                    cofounder_emails = request.form.getlist("cofounder_email")
                    for name, email in zip(cofounder_names, cofounder_emails):
                        clean_e = email.strip().lower()
                        if clean_e:
                            vip_people.append({"name": name.strip() or "Co-founder", "role": "co-founder", "email": clean_e})
                            if clean_e not in vip_emails:
                                vip_emails.append(clean_e)

                    # 2. Mentors
                    mentor_names = request.form.getlist("mentor_name")
                    mentor_emails = request.form.getlist("mentor_email")
                    for name, email in zip(mentor_names, mentor_emails):
                        clean_e = email.strip().lower()
                        if clean_e:
                            vip_people.append({"name": name.strip() or "Mentor", "role": "mentor", "email": clean_e})
                            if clean_e not in vip_emails:
                                vip_emails.append(clean_e)

                    # 3. Key Partners / Accelerators
                    partner_names = request.form.getlist("partner_name")
                    partner_domains = request.form.getlist("partner_domain")
                    for name, domain in zip(partner_names, partner_domains):
                        clean_d = domain.strip().lower().lstrip("@")
                        if clean_d:
                            vip_people.append({"name": name.strip() or "Partner", "role": "key partner", "domain": clean_d})
                            if clean_d not in vip_domains:
                                vip_domains.append(clean_d)

                    # Digest & schedule settings
                    digest_enabled = bool(request.form.get("digest_enabled"))
                    digest_time = request.form.get("digest_time", "08:00").strip()
                    digest_threshold_only = bool(request.form.get("digest_threshold_only"))
                    try:
                        due_soon_days = int(request.form.get("due_soon_days") or 3)
                    except ValueError:
                        due_soon_days = 3
                    due_soon_days = max(1, min(14, due_soon_days))

                    try:
                        check_interval_mins = int(request.form.get("check_interval_mins") or 15)
                    except ValueError:
                        check_interval_mins = 15
                    check_interval_mins = max(5, min(180, check_interval_mins))

                    current_settings = ledger.get_settings()
                    current_settings["vip_people"] = vip_people
                    current_settings["vip_emails"] = vip_emails
                    current_settings["vip_domains"] = vip_domains
                    current_settings["vip_keywords"] = vip_keywords
                    current_settings["only_scan_vip"] = only_scan_vip
                    current_settings["include_directly_addressed"] = include_directly_addressed
                    current_settings["auto_ignore_bulk"] = auto_ignore_bulk
                    current_settings["digest_enabled"] = digest_enabled
                    current_settings["digest_time"] = digest_time
                    current_settings["digest_threshold_only"] = digest_threshold_only
                    current_settings["due_soon_days"] = due_soon_days
                    current_settings["check_interval_mins"] = check_interval_mins
                    current_settings["discord_alerts_target"] = discord_target
                    current_settings["app_url"] = app_url

                    ledger.update_settings(current_settings)
                    flash("Settings saved successfully.", "success")
                elif action == "reset_excluded":
                    ledger.reset_excluded_count()
                    flash("Excluded message counter reset to 0.", "info")
                elif action == "remove_exclusion":
                    pattern = request.form.get("pattern", "").lower().strip()
                    if pattern:
                        if "@" in pattern:
                            ex = settings.get("excluded_senders", [])
                            if pattern in ex:
                                ex.remove(pattern)
                        else:
                            ex = settings.get("excluded_domains", [])
                            if pattern in ex:
                                ex.remove(pattern)
                        ledger.update_settings(settings)
                        flash(f"Removed '{pattern}' from exclusion list.", "info")
                elif action == "test_discord":
                    from .notifications import send_discord_alert
                    target = request.form.get("discord_alerts_target", "discord:alerts-and-logs").strip()
                    ok = send_discord_alert("🔔 [Founder Signal] Test notification from settings page.", target=target)
                    if ok:
                        flash(f"Test alert sent to {target}!", "success")
                    else:
                        flash(f"Failed to send test alert to {target}.", "error")
                elif action == "test_digest":
                    due_days = int(settings.get("due_soon_days", 3))
                    briefing = generate_briefing(ledger, coming_up_days=due_days)
                    commitments = ledger.list_commitments()
                    pending_proposals_count = len([c for c in commitments if c.status == "open" and c.pending_change])
                    target = request.form.get("discord_alerts_target") or settings.get("discord_alerts_target")
                    app_url = request.form.get("app_url") or settings.get("app_url")
                    ok = notify_morning_briefing(
                        briefing,
                        target=target,
                        app_url=app_url,
                        threshold_only=False,
                        pending_proposals_count=pending_proposals_count,
                    )
                    if ok:
                        flash(f"Test morning briefing sent to {target}!", "success")
                    else:
                        flash(f"Failed to send briefing to {target}.", "error")
                elif action == "clear_ledger":
                    ledger.clear_ledger()
                    flash("Ledger cleared successfully. All past commitments and sources removed.", "info")
                else:
                    flash(f"Unrecognized action '{action}'.", "error")
                return redirect(url_for("settings_view"))
        finally:
            ledger.close()
        return render_template("settings.html", settings=settings)

    @app.route("/briefing")
    def briefing_view():
        ledger = open_ledger(config)
        try:
            briefing = generate_briefing(ledger, coming_up_days=config.briefing_coming_up_days)
        finally:
            ledger.close()
        return render_template("briefing.html", briefing=briefing)

    @app.route("/log")
    def processing_log():
        ledger = open_ledger(config)
        try:
            logs = ledger.list_processing_logs()
        finally:
            ledger.close()
        return render_template("log.html", logs=logs)

    return app


def main():
    config = Config.from_env()
    app = create_app(config)
    app.run(host=config.web_host, port=config.web_port, debug=True)


if __name__ == "__main__":
    main()
