"""Global pytest fixtures for Founder Signal."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _disable_live_notifications(monkeypatch):
    """Prevent test runs from firing real Discord or Linux desktop notifications."""
    monkeypatch.setenv("FOUNDER_SIGNAL_DISABLE_NOTIFICATIONS", "1")
