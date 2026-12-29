"""Pre-landing review regression tests for auth, API inbox dedup, and audio transcription."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from founder_signal.app import create_app
from founder_signal.auth import _reset_cache_for_testing
from founder_signal.config import Config
from founder_signal.inbox import InboxWatcher, _transcribe_audio
from founder_signal.ledger import open_ledger


def _make_app(monkeypatch, db_path: str, *, admin_user: str | None = "founder", admin_pass: str | None = "secret", api_token: str | None = "review-secret-token"):
    if admin_user is not None:
        monkeypatch.setenv("FS_ADMIN_USER", admin_user)
    else:
        monkeypatch.delenv("FS_ADMIN_USER", raising=False)
    if admin_pass is not None:
        monkeypatch.setenv("FS_ADMIN_PASSWORD", admin_pass)
    else:
        monkeypatch.delenv("FS_ADMIN_PASSWORD", raising=False)
    if api_token is not None:
        monkeypatch.setenv("FS_API_TOKEN", api_token)
    else:
        monkeypatch.delenv("FS_API_TOKEN", raising=False)
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret-key")
    _reset_cache_for_testing()

    config = Config(ledger_backend="sqlite", ledger_sqlite_path=db_path)
    app = create_app(config)
    app.config["TESTING"] = False
    app.config["PROPAGATE_EXCEPTIONS"] = False
    return app, config


# Review Finding 1 — founder_signal/auth.py:175
def test_html_admin_routes_do_not_bypass_auth_when_only_api_token_is_set(monkeypatch):
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        app, _ = _make_app(monkeypatch, db_path, admin_user=None, admin_pass=None, api_token="only-api-token")
        client = app.test_client()

        # When FS_API_TOKEN is set (even without admin creds), HTML admin routes must NOT bypass auth
        resp_dash = client.get("/dashboard")
        assert resp_dash.status_code == 302
        assert "/login" in resp_dash.headers["Location"]

        resp_settings = client.post("/settings", data={"action": "clear_ledger"})
        assert resp_settings.status_code == 302
        assert "/login" in resp_settings.headers["Location"]
    finally:
        _reset_cache_for_testing()
        if os.path.exists(db_path):
            os.unlink(db_path)


# Review Finding 2 — founder_signal/auth.py:136
def test_non_ascii_bearer_token_returns_401_json_not_500(monkeypatch):
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        app, _ = _make_app(monkeypatch, db_path)
        client = app.test_client()

        # Simulate WSGI ISO-8859-1 decoded non-ASCII byte in Authorization header
        resp = client.get("/api/commitments", headers={"Authorization": "Bearer h\xe9llo"})
        assert resp.status_code == 401
        assert resp.is_json
        assert resp.get_json()["success"] is False
    finally:
        _reset_cache_for_testing()
        if os.path.exists(db_path):
            os.unlink(db_path)


# Review Finding 3 — founder_signal/app.py:610
def test_api_created_commitment_source_title_does_not_cause_inbox_watcher_to_unlink_file(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "ledger.db")
        inbox_dir = Path(tmpdir) / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)

        app, _ = _make_app(monkeypatch, db_path)
        client = app.test_client()

        # Agent creates commitment whose source_title matches a filename later dropped in inbox
        r = client.post(
            "/api/commitments",
            headers={"Authorization": "Bearer review-secret-token", "X-Actor": "zara"},
            json={
                "description": "Agent note",
                "source_title": "meeting_notes.txt",
            },
        )
        assert r.status_code == 201

        # Drop an actual unprocessed user file with the same name into the inbox
        inbox_file = inbox_dir / "meeting_notes.txt"
        inbox_file.write_text("I will send the signed contract to Sarah by 2026-12-31.", encoding="utf-8")

        cfg = Config(ledger_backend="sqlite", ledger_sqlite_path=db_path, inbox_folder=str(inbox_dir))
        watcher = InboxWatcher(cfg)
        try:
            processed = watcher.scan()
            assert processed == 1, "InboxWatcher skipped and unlinked unprocessed file due to API log filename collision"
        finally:
            watcher.close()
        _reset_cache_for_testing()


# Review Finding 4 — founder_signal/inbox.py:72
def test_transcribe_audio_does_not_return_stale_transcript_for_different_file_with_same_stem(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        transcripts_dir = Path(tmpdir) / "transcripts"
        transcripts_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("FOUNDER_SIGNAL_TRANSCRIPTS_DIR", str(transcripts_dir))

        audio_dir = Path(tmpdir) / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)

        # Pre-existing cached transcript for an older recording.m4a (different content / no matching hash)
        (transcripts_dir / "recording.md").write_text(
            "# recording\n\n- **Source:** `recording.m4a`\n- **SHA256:** `0000000000000000`\n\n---\n\nOLD STALE TRANSCRIPT\n",
            encoding="utf-8",
        )

        new_audio = audio_dir / "recording.m4a"
        new_audio.write_bytes(b"BRAND_NEW_AUDIO_BYTES_DIFFERENT_CONTENT")

        # Mock whisper CLI producing a fresh transcript for the new audio
        def fake_run(cmd, *args, **kwargs):
            if "whisper" in str(cmd[0]):
                out_dir = Path(cmd[cmd.index("--output_dir") + 1])
                (out_dir / "recording.txt").write_text("NEW FRESH TRANSCRIPT", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="12.0\n", stderr="")

        with (
            patch("founder_signal.inbox.TRANSCRIPTS_DIR", transcripts_dir),
            patch("founder_signal.inbox.shutil.which", return_value="/usr/bin/whisper"),
            patch("founder_signal.inbox.os.path.isfile", return_value=True),
            patch("founder_signal.inbox.os.access", return_value=True),
            patch("founder_signal.inbox.subprocess.run", side_effect=fake_run),
        ):
            text = _transcribe_audio(new_audio)
            assert text == "NEW FRESH TRANSCRIPT"
            # Verify the new transcript was written into the configured transcripts_dir without overwriting the old one
            saved_files = list(transcripts_dir.glob("recording*.md"))
            assert len(saved_files) == 2
            assert "OLD STALE TRANSCRIPT" in (transcripts_dir / "recording.md").read_text(encoding="utf-8")


# Review Finding 5 — founder_signal/inbox.py:106 & :71
def test_transcribe_audio_falls_back_to_cpu_on_any_cuda_error_and_survives_unwritable_transcripts_dir(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        monkeypatch.setenv("FOUNDER_SIGNAL_TRANSCRIPTS_DIR", str(Path(tmpdir) / "readonly_transcripts"))
        audio_file = Path(tmpdir) / "cpu_fallback.m4a"
        audio_file.write_bytes(b"AUDIO_DATA_FOR_CPU_FALLBACK")

        calls = []

        def fake_run(cmd, *args, **kwargs):
            calls.append((cmd, kwargs))
            if "whisper" in str(cmd[0]):
                if "--device" in cmd and cmd[cmd.index("--device") + 1] == "cuda":
                    # Non-OOM CUDA failure (e.g. CPU-only host / Render)
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="", stderr="AssertionError: Torch not compiled with CUDA enabled"
                    )
                out_dir = Path(cmd[cmd.index("--output_dir") + 1])
                (out_dir / "cpu_fallback.txt").write_text("CPU TRANSCRIBED TEXT", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            # ffprobe must pass a timeout
            assert "timeout" in kwargs, "ffprobe subprocess.run must set a timeout"
            return subprocess.CompletedProcess(cmd, 0, stdout="5.0\n", stderr="")

        orig_mkdir = Path.mkdir

        def fail_transcripts_mkdir(self, *args, **kwargs):
            if "readonly_transcripts" in str(self):
                raise PermissionError("Read-only file system")
            return orig_mkdir(self, *args, **kwargs)

        with (
            patch.object(Path, "mkdir", fail_transcripts_mkdir),
            patch("founder_signal.inbox.shutil.which", return_value="/usr/bin/whisper"),
            patch("founder_signal.inbox.os.path.isfile", return_value=True),
            patch("founder_signal.inbox.os.access", return_value=True),
            patch("founder_signal.inbox.subprocess.run", side_effect=fake_run),
        ):
            text = _transcribe_audio(audio_file)
            assert text == "CPU TRANSCRIBED TEXT"
            whisper_calls = [c for c, _ in calls if "whisper" in str(c[0])]
            assert len(whisper_calls) == 2
            assert whisper_calls[1][whisper_calls[1].index("--device") + 1] == "cpu"


def test_transcribe_audio_handles_non_utf8_cache_permission_error_and_inline_frontmatter_dashes(monkeypatch):
    import hashlib
    from founder_signal.inbox import _extract_transcript_body

    # 1. YAML frontmatter containing inline '---' must not leak metadata header
    raw_hash = hashlib.sha256(b"AUDIO").hexdigest()
    md = (
        "---\n"
        "title: Q1 --- Q2 Sync\n"
        "---\n"
        "# sync\n\n"
        f"- **SHA256:** `{raw_hash}`\n\n"
        "---\n\n"
        "Actual transcript body.\n"
    )
    assert _extract_transcript_body(md) == "Actual transcript body."

    # 2. Invalid UTF-8 bytes in a cached .md file must not crash _transcribe_audio
    with tempfile.TemporaryDirectory() as tmpdir:
        transcripts_dir = Path(tmpdir) / "transcripts"
        transcripts_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("FOUNDER_SIGNAL_TRANSCRIPTS_DIR", str(transcripts_dir))

        (transcripts_dir / "bad_enc.md").write_bytes(b"\xff\xfe invalid utf8")
        audio_file = Path(tmpdir) / "bad_enc.m4a"
        audio_file.write_bytes(b"AUDIO_BYTES")

        def fake_run(cmd, *args, **kwargs):
            if "whisper" in str(cmd[0]):
                out_dir = Path(cmd[cmd.index("--output_dir") + 1])
                (out_dir / "bad_enc.txt").write_text("RECOVERED TEXT", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="3.0\n", stderr="")

        with (
            patch("founder_signal.inbox.shutil.which", return_value="/usr/bin/whisper"),
            patch("founder_signal.inbox.os.path.isfile", return_value=True),
            patch("founder_signal.inbox.os.access", return_value=True),
            patch("founder_signal.inbox.subprocess.run", side_effect=fake_run),
        ):
            assert _transcribe_audio(audio_file) == "RECOVERED TEXT"

        # 3. PermissionError raised by candidate_md.is_file() must not abort transcription
        orig_is_file = Path.is_file

        def deny_transcript_stat(self, *args, **kwargs):
            if str(transcripts_dir) in str(self):
                raise PermissionError("Permission denied")
            return orig_is_file(self, *args, **kwargs)

        with (
            patch.object(Path, "is_file", deny_transcript_stat),
            patch("founder_signal.inbox.shutil.which", return_value="/usr/bin/whisper"),
            patch("founder_signal.inbox.os.path.isfile", return_value=True),
            patch("founder_signal.inbox.os.access", return_value=True),
            patch("founder_signal.inbox.subprocess.run", side_effect=fake_run),
        ):
            assert _transcribe_audio(audio_file) == "RECOVERED TEXT"

