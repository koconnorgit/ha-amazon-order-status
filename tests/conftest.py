"""Fixtures for Home Assistant level tests."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from .common import FakeMailbox, FakeSession


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load the integration from custom_components."""


@pytest.fixture
def mailbox() -> FakeMailbox:
    """A fake mailbox the coordinator talks to instead of a real IMAP server."""
    box = FakeMailbox()
    with patch(
        "custom_components.amazon_order_status.coordinator.ImapSession",
        side_effect=lambda host, port, username, password, folder: FakeSession(box, folder),
    ) as factory:
        box.session_factory = factory
        yield box
