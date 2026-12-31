"""Tests for the pure email parsing helpers."""

from __future__ import annotations

import json

import pytest

from custom_components.amazon_order_status import parser

from .common import ORDER_1, ORDER_2, build_message, load_fixture


@pytest.mark.parametrize(
    ("fixture", "status", "order_id", "url_part"),
    [
        ("ordered.eml", "Ordered", ORDER_1, "/your-orders/order-details?orderID=" + ORDER_1),
        ("shipped.eml", "Shipped", ORDER_1, "/progress-tracker/package?"),
        ("delivered.eml", "Delivered", ORDER_2, "/progress-tracker/package?"),
    ],
)
def test_real_format_emails(fixture: str, status: str, order_id: str, url_part: str) -> None:
    """Emails in Amazon's current format parse end to end."""
    msg = parser.parse_message(load_fixture(fixture))
    subject = parser.clean_text(msg["Subject"])

    assert parser.is_trusted_sender(msg["From"])
    assert parser.status_from_subject(subject) == status

    body = parser.parse_body(msg, subject)
    assert body.order_ids == (order_id,)
    # The click-tracking redirect is unwrapped to the real Amazon URL.
    assert body.tracking_url.startswith("https://www.amazon.com/")
    assert "/gp/r.html" not in body.tracking_url
    assert url_part in body.tracking_url


def test_tracking_link_keeps_shipment_parameters() -> None:
    body = parser.parse_body(parser.parse_message(load_fixture("shipped.eml")))
    assert f"orderId={ORDER_1}" in body.tracking_url
    assert "shipmentId=EXAMPLESHIP1" in body.tracking_url


def test_delivered_prefers_track_package_over_feedback_links() -> None:
    body = parser.parse_body(parser.parse_message(load_fixture("delivered.eml")))
    assert "intent=feedback" not in body.tracking_url


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Ordered 1 item: Pet Supplies", "Ordered"),
        ("Shipped 1 item: Pet Supplies", "Shipped"),
        ("Delivered 5 items: Computer Accessories, Computers", "Delivered"),
        ('Ordered: "Widget, Blue, 2 Pack..."', "Ordered"),
        ('Shipped: "Widget..." and 1 more item', "Shipped"),
        ('Out for delivery: "Widget..."', "Out for delivery"),
        ('Delivered: "Widget..."', "Delivered"),
        # UK wording (issue #12)
        ("Dispatched: 'Widget...'", "Shipped"),
        # The item name must not influence the status
        ('Delivered: "Pre-Ordered Collector Edition..."', "Delivered"),
        ('Shipped: "Delivered Fresh Dog Food..."', "Shipped"),
        ('Ordered: "Shipped & Delivered Board Game"', "Ordered"),
        # Older phrasing and Amazon Pharmacy
        ('Your Amazon.com order of "Widget" has shipped!', "Shipped"),
        ("You've successfully placed your order", "Ordered"),
        ("We've received your order", "Ordered"),
        ("We're preparing your automatic refill order", "Ordered"),
        # Forwarded mail
        ("Fwd: Shipped 1 item: Pet Supplies", "Shipped"),
        ('FW: RE: Delivered: "Widget"', "Delivered"),
        # German (issue #7) and French
        ("Bestellt: „Widget…“", "Ordered"),
        ("Versendet: „Widget…“", "Shipped"),
        ("In Zustellung: „Widget…“", "Out for delivery"),
        ("Zugestellt: „Widget…“", "Delivered"),
        ("Expédié : « Widget… »", "Shipped"),
        ("Livré : « Widget… »", "Delivered"),
        # Dutch (issue #17)
        ("Besteld: ‘Widget...’", "Ordered"),
        ("Verzonden: ‘Widget...’", "Shipped"),
        ('Onderweg voor bezorging: "Widget..." en 1 ander item', "Out for delivery"),
        ("Bezorgd: ‘Widget...’", "Delivered"),
        ("Bezorgd: ‘Niet storen deurhanger...’", "Delivered"),
        # A keyword inside a longer keyword of another status does not count
        ("Je pakket wordt vandaag bezorgd", "Out for delivery"),
        # Things that are not status updates
        ("Je pakket kon niet worden bezorgd", None),
        ("Je bestelling is geannuleerd", None),
        ("Terugbetaling voor je bestelde artikel", None),
        ("Your package could not be delivered", None),
        ("Your refund for the undelivered item", None),
        ("Delivery attempted: action needed", None),
        ("Your order has been cancelled", None),
        ("Rate your delivered package", None),
        ('Your Amazon.com order of "Widget" has been refunded', None),
        ("Black Friday deals are here", None),
        ("", None),
        (None, None),
    ],
)
def test_status_from_subject(subject: str | None, expected: str | None) -> None:
    assert parser.status_from_subject(subject) == expected


@pytest.mark.parametrize(
    ("sender", "extra", "trusted"),
    [
        ('"Amazon.com" <shipment-tracking@amazon.com>', (), True),
        ("auto-confirm@amazon.co.uk", (), True),
        ("versandbestaetigung@amazon.de", (), True),
        ("no-reply@pharmacy.amazon.com", (), True),
        ("orders@ebay.com", (), False),
        ('"Amazon.com" <phish@amazon.com.evil.example>', (), False),
        ('"shipment-tracking@amazon.com" <phish@evil.example>', (), False),
        ("phish@notamazon.com", (), False),
        ("phish@amazon.example", (), False),
        ("", (), False),
        (None, (), False),
        ("partner@example.org", ("partner@example.org",), True),
        ("other@example.org", ("partner@example.org",), False),
        ("anyone@mail.example.org", ("example.org",), True),
        ("anyone@badexample.org", ("example.org",), False),
    ],
)
def test_is_trusted_sender(sender: str | None, extra: tuple[str, ...], trusted: bool) -> None:
    assert parser.is_trusted_sender(sender, extra) is trusted


def test_parse_trusted_senders() -> None:
    assert parser.parse_trusted_senders(" Partner@Example.org, @example.net;foo.example ") == (
        "partner@example.org",
        "example.net",
        "foo.example",
    )
    assert parser.parse_trusted_senders("") == ()
    assert parser.parse_trusted_senders(None) == ()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Order # 112-1234567-1234567", ("112-1234567-1234567",)),
        ("Order #‫112-1234567-1234567", ("112-1234567-1234567",)),
        ("Bestellnr. 028-1234567-1234567.", ("028-1234567-1234567",)),
        ("Digital order D01-1234567-1234567", ("D01-1234567-1234567",)),
        ("112-1234567-1234567 and 112-1234567-1234567 again", ("112-1234567-1234567",)),
        # Not Amazon order numbers
        ("Your eBay order number: 12-34567-89012 has shipped", ()),
        ("reorder 2026-12-02", ()),
        ("Purchase ID 1234567890", ()),
        ("call 1-800-555-1234", ()),
        ("ref 9112-1234567-12345678", ()),
    ],
)
def test_extract_order_ids(text: str, expected: tuple[str, ...]) -> None:
    assert parser.extract_order_ids(text) == expected


@pytest.mark.parametrize(
    "markup",
    [
        "Order # <b>112-1234567-1234567</b>",
        "Order #&nbsp;112-1234567-1234567",
        "<span>Order #</span> <span>&#x202B;112-1234567-1234567</span>",
    ],
)
def test_order_id_found_through_html_markup(markup: str) -> None:
    """Issue #12: tags and entities between the label and the number."""
    raw = build_message("Shipped: x", order_id=None, html=f"<html><body>{markup}</body></html>")
    body = parser.parse_body(parser.parse_message(raw))
    assert body.order_ids == ("112-1234567-1234567",)


@pytest.mark.parametrize(
    "href",
    [
        "https://evil.example/progress-tracker/package?orderId=1",
        "http://www.amazon.com/progress-tracker/package?orderId=1",
        "https://www.amazon.com.evil.example/progress-tracker/package",
        "javascript:alert(1)",
        "https://www.amazon.com/gp/r.html?U=https%3A%2F%2Fevil.example%2Fprogress-tracker",
    ],
)
def test_untrusted_links_are_not_used_as_destination(href: str) -> None:
    raw = build_message("Shipped: x", html=f'<a href="{href}">Track package</a>')
    url = parser.parse_body(parser.parse_message(raw)).tracking_url
    assert url is None or url.startswith("https://www.amazon.com/gp/r.html")


def test_headers_with_unknown_charset_are_safe_to_store() -> None:
    raw = (
        b"From: shipment-tracking@amazon.com\r\n"
        b"Subject: =?unknown-8bit?B?U2hpcHBlZDog/w==?=\r\n"
        b"Date: not a date\r\n\r\nbody\r\n"
    )
    msg = parser.parse_message(raw)
    subject = parser.clean_text(msg["Subject"])
    json.dumps(subject).encode("utf-8")  # must not raise
    assert parser.header_datetime(msg["Date"]) is None


def test_body_with_unknown_charset_is_still_read() -> None:
    raw = (
        b"From: shipment-tracking@amazon.com\r\nSubject: Shipped\r\n"
        b'Content-Type: text/plain; charset="x-no-such-charset"\r\n\r\n'
        b"Order # 112-1234567-1234567\r\n"
    )
    body = parser.parse_body(parser.parse_message(raw))
    assert body.order_ids == ("112-1234567-1234567",)


def test_package_link_ids() -> None:
    url = (
        "https://www.amazon.com/progress-tracker/package?_encoding=UTF8"
        "&orderId=111-0000002-0000002&packageIndex=0&shipmentId=EXAMPLESHIP1&vt=X"
    )
    assert parser.package_link_ids(url) == ("111-0000002-0000002", "EXAMPLESHIP1")
    # Order pages say nothing about which package an order travels in.
    assert parser.package_link_ids(
        "https://www.amazon.com/your-orders/order-details?orderID=111-0000002-0000002"
    ) == (None, None)
    assert parser.package_link_ids(
        "https://www.amazon.com/progress-tracker/package?orderId=junk"
    ) == (
        None,
        None,
    )
    assert parser.package_link_ids(None) == (None, None)
    assert parser.package_link_ids("https://[bad") == (None, None)
