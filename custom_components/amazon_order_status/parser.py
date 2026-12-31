"""Pure parsing helpers for Amazon order emails.

Nothing in this module imports Home Assistant, so it can be unit tested
directly against raw messages.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from .const import (
    STATUS_DELIVERED,
    STATUS_ORDERED,
    STATUS_OUT_FOR_DELIVERY,
    STATUS_SHIPPED,
)

# Marketplace domains Amazon sends order mail from (subdomains are accepted too).
_AMAZON_TLDS = (
    "com", "ca", "com.mx", "com.br", "co.uk", "ie", "de", "fr", "it", "es",
    "nl", "se", "pl", "com.be", "com.tr", "ae", "sa", "eg", "in", "sg",
    "co.jp", "com.au", "co.za",
)  # fmt: skip
_AMAZON_DOMAIN_RE = re.compile(
    r"(?:^|\.)amazon\.(?:" + "|".join(re.escape(t) for t in _AMAZON_TLDS) + r")$"
)

# Subject keywords per language, per status. Amazon's subjects start with the
# keyword ("Shipped 1 item: Pet Supplies", 'Shipped: "Item..."'); older and
# Pharmacy mails use a phrase somewhere in the subject.
# "en" is verified against real mail. "de" comes from issue #7, "nl" from
# issue #17 and "fr" is community-supplied; corrections welcome.
SUBJECT_KEYWORDS: dict[str, dict[str, tuple[str, ...]]] = {
    "en": {
        STATUS_DELIVERED: ("delivered",),
        STATUS_OUT_FOR_DELIVERY: ("out for delivery",),
        STATUS_SHIPPED: ("shipped", "dispatched"),
        STATUS_ORDERED: (
            "ordered",
            "successfully placed your order",
            "we've received your order",
            "automatic refill order",
        ),
    },
    "de": {
        STATUS_DELIVERED: ("zugestellt", "geliefert"),
        STATUS_OUT_FOR_DELIVERY: ("in zustellung", "zustellung heute"),
        STATUS_SHIPPED: ("versendet", "versandt"),
        STATUS_ORDERED: ("bestellt",),
    },
    "fr": {
        STATUS_DELIVERED: ("livré", "livrée"),
        STATUS_OUT_FOR_DELIVERY: ("en cours de livraison",),
        STATUS_SHIPPED: ("expédié", "expédiée"),
        STATUS_ORDERED: ("commandé", "commande confirmée"),
    },
    "nl": {
        STATUS_DELIVERED: ("bezorgd", "afgeleverd"),
        STATUS_OUT_FOR_DELIVERY: ("onderweg voor bezorging", "wordt vandaag bezorgd"),
        STATUS_SHIPPED: ("verzonden",),
        STATUS_ORDERED: ("besteld", "bestelling geplaatst"),
    },
}

# Most advanced status first, so "Delivered" wins over "Ordered" when a
# subject mentions both outside the item name. A keyword that is only part of
# a longer keyword's match ("bezorgd" in "wordt vandaag bezorgd") is ignored.
_STATUS_PRIORITY = (
    STATUS_DELIVERED,
    STATUS_OUT_FOR_DELIVERY,
    STATUS_SHIPPED,
    STATUS_ORDERED,
)

# Subjects that mention a status word but report something else entirely.
_NEGATIVE_RE = re.compile(
    r"\b(?:not|n't|unable to|failed to|attempt(?:ed)?|refund(?:ed)?|returns?|"
    r"returned|cancel(?:l?ed|lation)?|delay(?:ed)?|problem|issue|review|rate)\b"
    r"|nicht\b|\bstorniert\b|\berstattung\b|\brembours|\bannul"
    r"|\bniet\b|\bgeannuleerd\b|\bterugbetal|\bvertraagd\b|\bretour",
    re.IGNORECASE,
)

_FORWARD_PREFIX_RE = re.compile(r"^(?:\s*(?:fwd?|fw|re|wg|aw|tr|rv)\s*:\s*)+", re.IGNORECASE)
# Quoted item names: "..." “...” „...“ «...»
_QUOTED_RE = re.compile(r'"[^"]*"|“[^”]*”|„[^“”]*[“”]|«[^»]*»')

# 123-1234567-1234567, or D01-1234567-1234567 for digital orders.
ORDER_ID_RE = re.compile(r"(?<![\w-])((?:\d{3}|D\d{2})-\d{7}-\d{7})(?![\w-])")


def _compile_keywords() -> tuple[
    list[tuple[re.Pattern[str], str]], list[tuple[re.Pattern[str], str]]
]:
    """Build prefix and anywhere-in-subject matchers ordered by status priority."""
    prefix: list[tuple[re.Pattern[str], str]] = []
    anywhere: list[tuple[re.Pattern[str], str]] = []
    for status in _STATUS_PRIORITY:
        words = sorted(
            {kw for table in SUBJECT_KEYWORDS.values() for kw in table.get(status, ())},
            key=len,
            reverse=True,
        )
        alternation = "|".join(re.escape(w) for w in words)
        prefix.append((re.compile(rf"^(?:{alternation})(?!\w)", re.IGNORECASE), status))
        anywhere.append((re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE), status))
    return prefix, anywhere


_PREFIX_MATCHERS, _ANYWHERE_MATCHERS = _compile_keywords()


@dataclass(frozen=True, slots=True)
class ParsedBody:
    """What we need from a full message body."""

    order_ids: tuple[str, ...]
    tracking_url: str | None


def clean_text(value: str | None) -> str:
    """Return a header value that is safe to store and serialise.

    The email package can leave lone surrogates in a string when a header
    declares a charset it does not know; those cannot be written as JSON.
    """
    if not value:
        return ""
    value = value.encode("utf-8", "replace").decode("utf-8")
    return " ".join(value.split())


def sender_address(from_header: str | None) -> str:
    """Return the lower-cased address from a From header ('' if none)."""
    return parseaddr(clean_text(from_header))[1].lower()


def is_amazon_host(host: str | None) -> bool:
    """Return True if a hostname belongs to an Amazon marketplace."""
    return bool(host) and _AMAZON_DOMAIN_RE.search(host.lower()) is not None


def parse_trusted_senders(raw: str | None) -> tuple[str, ...]:
    """Split the 'additional trusted senders' option into normalised entries."""
    if not raw:
        return ()
    entries = (e.strip().lower().lstrip("@") for e in re.split(r"[,;\s]+", raw))
    return tuple(e for e in entries if e)


def is_trusted_sender(from_header: str | None, extra: Iterable[str] = ()) -> bool:
    """Return True if a message is from Amazon or from a user-trusted sender.

    Entries in ``extra`` are either full addresses or bare domains.
    """
    address = sender_address(from_header)
    if "@" not in address:
        return False
    domain = address.rsplit("@", 1)[1]
    if is_amazon_host(domain):
        return True
    for entry in extra:
        if "@" in entry:
            if address == entry:
                return True
        elif domain == entry or domain.endswith("." + entry):
            return True
    return False


def strip_forward_prefix(subject: str) -> str:
    """Remove leading 'Fwd:' / 'Re:' style prefixes."""
    return _FORWARD_PREFIX_RE.sub("", subject).strip()


def status_from_subject(subject: str | None) -> str | None:
    """Determine the order status a subject line reports, if any.

    The item name Amazon quotes in the subject is ignored, so an item called
    "Pre-Ordered ..." cannot change the result.
    """
    subject = strip_forward_prefix(clean_text(subject))
    if not subject:
        return None

    for pattern, status in _PREFIX_MATCHERS:
        if pattern.match(subject):
            return status

    head = _QUOTED_RE.sub(" ", subject)
    if _NEGATIVE_RE.search(head):
        return None

    # (start, end, priority, status) for every keyword found.
    matches = [
        (m.start(), m.end(), priority, status)
        for priority, (pattern, status) in enumerate(_ANYWHERE_MATCHERS)
        for m in pattern.finditer(head)
    ]
    best: tuple[int, str] | None = None
    for start, end, priority, status in matches:
        shadowed = any(
            s <= start and end <= e and (e - s) > (end - start) for s, e, _, _ in matches
        )
        if not shadowed and (best is None or priority < best[0]):
            best = (priority, status)
    return best[1] if best else None


def extract_order_ids(*texts: str | None) -> tuple[str, ...]:
    """Return unique Amazon order IDs found in the given texts, in order."""
    found: dict[str, None] = {}
    for text in texts:
        if text:
            for match in ORDER_ID_RE.findall(text):
                found.setdefault(match)
    return tuple(found)


def _amazon_https_url(href: str | None, _unwrap: bool = True) -> str | None:
    """Return href if it is an https link to an Amazon host, else None.

    Amazon wraps every link in a click-tracking redirect
    (/gp/r.html?...&U=<real url>); the real URL is returned when present.
    """
    if not href:
        return None
    href = href.strip()
    try:
        parts = urlsplit(href)
        hostname = parts.hostname
    except ValueError:
        return None
    if parts.scheme != "https" or not is_amazon_host(hostname):
        return None
    if _unwrap and parts.path.endswith("/gp/r.html"):
        for inner in parse_qs(parts.query).get("U", ()):
            unwrapped = _amazon_https_url(inner, _unwrap=False)
            if unwrapped:
                return unwrapped
    return href


def extract_tracking_url(soup: BeautifulSoup) -> str | None:
    """Return the package tracking link, or failing that the order link.

    Only https links to Amazon hosts are returned, so a crafted message cannot
    put an arbitrary link on a dashboard.
    """
    tracker_link: str | None = None
    order_link: str | None = None
    fallback_link: str | None = None

    for link in soup.find_all("a", href=True):
        href = _amazon_https_url(link["href"])
        if href is None:
            continue
        text = link.get_text(" ", strip=True).lower()

        if "track package" in text:
            return href
        if "progress-tracker" in href:
            # Delivered mails also carry feedback links into the tracker;
            # keep the first one only as a fallback for non-English mail.
            if tracker_link is None:
                tracker_link = href
            continue

        if "your-orders" in href or "order-details" in href:
            if order_link is None and ("view" in text or "edit order" in text):
                order_link = href
            elif fallback_link is None:
                fallback_link = href

    return tracker_link or order_link or fallback_link


def package_link_ids(url: str | None) -> tuple[str | None, str | None]:
    """Return the (order ID, shipment ID) a package tracking link points at.

    Amazon can pack several orders into one package. Each email about that
    package then names only one of the orders in its text, and not always the
    same one, but every email links to the same package tracker.
    """
    if not url:
        return None, None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None, None
    if "progress-tracker" not in parts.path:
        return None, None
    query = parse_qs(parts.query)
    order_ids = extract_order_ids(*query.get("orderId", ()))
    shipment_id = next((value.strip() for value in query.get("shipmentId", ())), "")
    return (order_ids[0] if order_ids else None), (shipment_id or None)


def package_handles(order_ids: Iterable[str], tracking_url: str | None) -> set[str]:
    """Return everything that identifies the package an entry is about.

    Two entries with a handle in common are the same package: they cover the
    same order, link to the same shipment, or one links to the other's order.
    """
    handles = set(order_ids)
    link_order_id, shipment_id = package_link_ids(tracking_url)
    if link_order_id:
        handles.add(link_order_id)
    if shipment_id:
        handles.add(f"shipment:{shipment_id}")
    return handles


def _part_text(part: EmailMessage | None) -> str:
    """Decode a text part, tolerating unknown or wrong charsets."""
    if part is None:
        return ""
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
    except (LookupError, KeyError, ValueError, UnicodeError):
        pass
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        return payload.decode("utf-8", "replace")
    return ""


def parse_message(raw: bytes) -> EmailMessage:
    """Parse raw message (or header block) bytes."""
    return message_from_bytes(raw, policy=policy.default)  # type: ignore[return-value]


def parse_body(msg: EmailMessage, subject: str = "") -> ParsedBody:
    """Extract order IDs and the tracking link from a parsed message."""
    plain = _part_text(msg.get_body(preferencelist=("plain",)))
    html_source = _part_text(msg.get_body(preferencelist=("html",)))

    html_text = ""
    tracking_url = None
    if html_source:
        soup = BeautifulSoup(html_source, "html.parser")
        tracking_url = extract_tracking_url(soup)
        # Order numbers are often split from their label by tags or &nbsp;,
        # so match against rendered text rather than markup.
        html_text = soup.get_text(" ", strip=True)

    return ParsedBody(
        order_ids=extract_order_ids(subject, plain, html_text),
        tracking_url=tracking_url,
    )


def header_datetime(value: str | None) -> datetime | None:
    """Parse a Date header to an aware UTC datetime, or None if unusable."""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(str(value))
    except (TypeError, ValueError, IndexError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
