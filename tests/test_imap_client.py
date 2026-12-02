"""Tests for the IMAP client, driven through real imaplib against a fake server."""

from __future__ import annotations

import imaplib
from datetime import UTC, datetime

import pytest

from custom_components.amazon_order_status import imap_client
from custom_components.amazon_order_status.imap_client import (
    ImapAuthError,
    ImapConnectionError,
    ImapFolderError,
    ImapSession,
)

from .common import build_message, load_fixture
from .imap_server import FakeImapServer

pytestmark = pytest.mark.enable_socket


class PlainSession(ImapSession):
    """ImapSession without TLS, for talking to the local fake server."""

    def _connect(self) -> imaplib.IMAP4:
        return imaplib.IMAP4(self._host, self._port, timeout=self._timeout)


@pytest.fixture(autouse=True)
def _allow_localhost(socket_enabled):
    """pytest-homeassistant-custom-component blocks sockets by default."""


@pytest.fixture
def server():
    servers: list[FakeImapServer] = []

    def factory(*args, **kwargs) -> FakeImapServer:
        srv = FakeImapServer(*args, **kwargs)
        servers.append(srv)
        return srv

    yield factory
    for srv in servers:
        srv.close()


def _session(srv: FakeImapServer, folder: str | None = None, password: str = "secret"):
    return PlainSession("127.0.0.1", srv.port, "alex@example.com", password, folder, timeout=5)


MESSAGES = {
    3: load_fixture("ordered.eml"),
    5: load_fixture("shipped.eml"),
    9: build_message("Lunch on Friday?", sender="friend@example.org", order_id=None),
}


def test_login_select_and_uid_state(server) -> None:
    srv = server(MESSAGES)
    with _session(srv) as session:
        assert session.uid_validity == 42
        assert session.highest_uid() == 9
        assert session.search_after(5) == [9]
        # "10:*" matches the newest message on a real server; it must be dropped.
        assert session.search_after(9) == []
    assert srv.commands[-1] == "LOGOUT"


def test_highest_uid_without_uidnext(server) -> None:
    srv = server(MESSAGES, send_uidnext=False)
    with _session(srv) as session:
        assert session.highest_uid() == 9


@pytest.mark.parametrize("metadata_after_literal", [False, True])
def test_fetch_headers_is_batched_and_parsed(server, metadata_after_literal: bool) -> None:
    srv = server(MESSAGES, metadata_after_literal=metadata_after_literal)
    with _session(srv) as session:
        headers = session.fetch_headers([3, 5, 9])

    assert [h.uid for h in headers] == [3, 5, 9]
    assert headers[0].subject == "Ordered 1 item: Pet Supplies"
    assert "auto-confirm@amazon.com" in headers[0].sender
    assert headers[0].date == datetime(2026, 11, 21, 17, 12, 43, tzinfo=UTC)
    assert headers[1].internaldate == datetime(2026, 11, 23, 10, 0, 5, tzinfo=UTC)
    # One round-trip for all three, headers only.
    fetches = [c for c in srv.commands if c.startswith("UID FETCH")]
    assert len(fetches) == 1
    assert "3,5,9" in fetches[0]
    assert "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)]" in fetches[0]


def test_fetch_message_peeks_and_mark_seen(server) -> None:
    srv = server(MESSAGES)
    with _session(srv) as session:
        assert session.fetch_message(5) == MESSAGES[5]
        assert session.fetch_message(77) is None
        assert srv.seen == set()
        session.mark_seen(5)
    assert srv.seen == {5}
    assert any("BODY.PEEK[]" in c for c in srv.commands)


def test_search_since_sends_english_date(server) -> None:
    srv = server(MESSAGES)
    with _session(srv) as session:
        session.search_since(datetime(2026, 3, 5, tzinfo=UTC))
    assert "UID SEARCH SINCE 05-Mar-2026" in srv.commands


def test_wrong_password_is_auth_error(server) -> None:
    srv = server(MESSAGES)
    with pytest.raises(ImapAuthError):
        _session(srv, password="wrong").__enter__()


def test_missing_folder_is_folder_error(server) -> None:
    srv = server(MESSAGES)
    with pytest.raises(ImapFolderError):
        _session(srv, folder="No Such Folder").__enter__()
    # The connection is still closed cleanly.
    assert srv.commands[-1] == "LOGOUT"


@pytest.mark.parametrize("folder", ["Amazon Orders", "INBOX/Receipts (2026)", 'Odd "name"'])
def test_folder_names_needing_quotes(server, folder: str) -> None:
    srv = server(MESSAGES, folders=(folder,))
    with _session(srv, folder=folder) as session:
        assert session.folder == folder


def test_blank_folder_means_inbox(server) -> None:
    srv = server(MESSAGES)
    with _session(srv, folder="   ") as session:
        assert session.folder == "INBOX"
    assert "SELECT INBOX" in srv.commands


def test_unreachable_server_is_connection_error(server) -> None:
    srv = server(MESSAGES)
    port = srv.port
    srv.close()
    with pytest.raises(ImapConnectionError):
        PlainSession("127.0.0.1", port, "u", "p", timeout=2).__enter__()


def test_connection_uses_configured_port_and_timeout(monkeypatch) -> None:
    seen = {}

    def fake_ssl(host, port, timeout=None):
        seen.update(host=host, port=port, timeout=timeout)
        raise OSError("stop here")

    monkeypatch.setattr(imap_client.imaplib, "IMAP4_SSL", fake_ssl)
    with pytest.raises(ImapConnectionError):
        ImapSession("mail.example.org", 1993, "u", "p").__enter__()
    assert seen == {"host": "mail.example.org", "port": 1993, "timeout": imap_client.IMAP_TIMEOUT}


@pytest.mark.parametrize(
    ("name", "encoded"),
    [
        ("INBOX", "INBOX"),
        ("Bestellungen & Co", "Bestellungen &- Co"),
        ("Entwürfe", "Entw&APw-rfe"),
        ("日本語", "&ZeVnLIqe-"),
    ],
)
def test_modified_utf7_mailbox_names(name: str, encoded: str) -> None:
    assert imap_client.encode_mailbox_name(name) == encoded


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("08-Feb-2025 18:30:00 +0000", datetime(2025, 2, 8, 18, 30, tzinfo=UTC)),
        ("08-Feb-2025 10:30:00 -0800", datetime(2025, 2, 8, 18, 30, tzinfo=UTC)),
        (" 8-Feb-2025 18:30:00 +0000", datetime(2025, 2, 8, 18, 30, tzinfo=UTC)),
        ("garbage", None),
        ("31-Feb-2025 18:30:00 +0000", None),
    ],
)
def test_parse_internaldate(value: str, expected: datetime | None) -> None:
    assert imap_client.parse_internaldate(value) == expected
