import email
import imaplib
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urlparse


logger = logging.getLogger(__name__)

_GMAIL_IMAP_HOST = "imap.gmail.com"
_GMAIL_IMAP_PORT = 993


# ---- Round 11 (CHK-R11-A-01): bounded mailbox work ---------------------------------------------
# Every tool launch's OTP / magic-link wait opened its own Gmail session for up to 60 s on the
# event loop's DEFAULT executor (shared with web push and every background sweep). A launch rush
# hit Gmail's per-account limit (15 sessions) - answered with a misleading "update the app
# password" - and starved the background work. Now: at most IMAP_MAX_SESSIONS_PER_MAILBOX
# sessions per mailbox at once (others wait IMAP_MAILBOX_WAIT_SECONDS, then MailboxBusy -> 503
# "busy, retry"), on a dedicated pool of IMAP_MAX_THREADS threads.
import threading as _threading
from concurrent.futures import ThreadPoolExecutor as _ThreadPoolExecutor


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


class MailboxBusy(RuntimeError):
    """Too many sessions on this mailbox right now (ours, or Gmail's own limit) - retry shortly."""


_MAILBOX_SLOTS: dict = {}
_MAILBOX_SLOTS_LOCK = _threading.Lock()
_IMAP_EXECUTOR = _ThreadPoolExecutor(max_workers=_env_int("IMAP_MAX_THREADS", 16, 2), thread_name_prefix="imap")


def _mailbox_slot(email_address: str):
    key = (email_address or "").strip().lower()
    with _MAILBOX_SLOTS_LOCK:
        slot = _MAILBOX_SLOTS.get(key)
        if slot is None:
            slot = _MAILBOX_SLOTS[key] = _threading.BoundedSemaphore(_env_int("IMAP_MAX_SESSIONS_PER_MAILBOX", 3, 1))
    return slot


class _MailboxSession:
    """One slot of this mailbox for the length of a `with` block (raises MailboxBusy)."""

    def __init__(self, email_address: str):
        self.slot = _mailbox_slot(email_address)

    def __enter__(self):
        if not self.slot.acquire(timeout=_env_int("IMAP_MAILBOX_WAIT_SECONDS", 20, 1)):
            raise MailboxBusy("This mailbox is busy with other sign-ins - try again in a few seconds.")
        return self

    def __exit__(self, *exc):
        self.slot.release()
        return False


def is_too_many_connections(exc: BaseException) -> bool:
    """Gmail's own 'Too many simultaneous connections' refusal (not a bad password)."""
    text = str(exc).lower()
    return "too many simultaneous" in text or "too many connections" in text or "[limit]" in text


async def run_imap(fn, *args, **kwargs):
    """Run a mailbox function on the dedicated IMAP pool (never the default executor)."""
    import asyncio
    import functools

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_IMAP_EXECUTOR, functools.partial(fn, *args, **kwargs))


def _decode_mime_header(value: str) -> str:
    parts = decode_header(value or "")
    decoded: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            decoded.append(chunk.decode(charset or "utf-8", errors="ignore"))
        else:
            decoded.append(chunk)
    return "".join(decoded)


class _HtmlStripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data:
            self._parts.append(data)

    def get_text(self) -> str:
        return " ".join(self._parts)


class _HtmlLinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._links: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if (tag or "").lower() != "a":
            return
        for attr_name, attr_value in attrs or []:
            if (attr_name or "").lower() == "href" and attr_value:
                self._links.append(attr_value)

    def get_links(self) -> list[str]:
        return self._links


def _html_to_text(value: str) -> str:
    stripper = _HtmlStripper()
    try:
        stripper.feed(value)
        stripper.close()
        return stripper.get_text()
    except Exception:
        return re.sub(r"<[^>]+>", " ", value or "")


def _extract_links_from_html(value: str) -> list[str]:
    extractor = _HtmlLinkExtractor()
    try:
        extractor.feed(value or "")
        extractor.close()
        return extractor.get_links()
    except Exception:
        return []


def _extract_links_from_text(value: str) -> list[str]:
    return re.findall(r"https?://[^\s<>'\"\)\]]+", value or "", flags=re.IGNORECASE)


def _extract_body(message: Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if message.is_multipart():
        for part in message.walk():
            content_type = part.get_content_type()
            disposition = str(part.get("Content-Disposition", ""))
            if "attachment" in disposition.lower():
                continue

            payload = part.get_payload(decode=True)
            if payload is None:
                continue

            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="ignore")
            if content_type == "text/plain":
                plain_parts.append(text)
            elif content_type == "text/html":
                html_parts.append(_html_to_text(text))
    else:
        payload = message.get_payload(decode=True)
        if payload:
            charset = message.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="ignore")
            if message.get_content_type() == "text/html":
                html_parts.append(_html_to_text(text))
            else:
                plain_parts.append(text)

    return "\n".join(plain_parts) if plain_parts else "\n".join(html_parts)


def _extract_links(message: Message) -> list[str]:
    links: list[str] = []

    def add_link_candidates(candidates: list[str]) -> None:
        for candidate in candidates:
            normalized = (candidate or "").strip()
            if not normalized or normalized in links:
                continue
            links.append(normalized)

    if message.is_multipart():
        for part in message.walk():
            content_type = part.get_content_type()
            disposition = str(part.get("Content-Disposition", ""))
            if "attachment" in disposition.lower():
                continue

            payload = part.get_payload(decode=True)
            if payload is None:
                continue

            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="ignore")
            if content_type == "text/html":
                add_link_candidates(_extract_links_from_html(text))
                add_link_candidates(_extract_links_from_text(_html_to_text(text)))
            elif content_type == "text/plain":
                add_link_candidates(_extract_links_from_text(text))
    else:
        payload = message.get_payload(decode=True)
        if payload:
            charset = message.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="ignore")
            if message.get_content_type() == "text/html":
                add_link_candidates(_extract_links_from_html(text))
                add_link_candidates(_extract_links_from_text(_html_to_text(text)))
            else:
                add_link_candidates(_extract_links_from_text(text))

    return links


def _build_search_criteria(
    *,
    sender_filter: Optional[str],
    subject_pattern: Optional[str],
    since_dt: datetime,
) -> str:
    since_str = since_dt.strftime("%d-%b-%Y")
    criteria = [f'SINCE "{since_str}"']
    if sender_filter:
        criteria.append(f'FROM "{sender_filter}"')
    if subject_pattern:
        criteria.append(f'SUBJECT "{subject_pattern}"')
    return "(" + " ".join(criteria) + ")"


def _quote_imap_value(value: str) -> str:
    return '"' + (value or "").replace("\\", "\\\\").replace('"', '\\"') + '"'


def _build_gmail_recent_query(
    *,
    sender_filter: Optional[str],
    subject_pattern: Optional[str],
    newer_than_minutes: int = 10,
) -> str:
    parts = [f"newer_than:{max(1, newer_than_minutes)}m"]
    if sender_filter:
        parts.append(f"from:({sender_filter})")
    if subject_pattern:
        parts.append(f'subject:"{subject_pattern.replace(chr(34), " ")}"')
    return " ".join(parts)


def _build_gmail_recent_query_variants(
    *,
    sender_filter: Optional[str],
    subject_pattern: Optional[str],
) -> list[str]:
    queries = [
        _build_gmail_recent_query(
            sender_filter=sender_filter,
            subject_pattern=subject_pattern,
        ),
    ]
    if sender_filter or subject_pattern:
        queries.append(_build_gmail_recent_query(sender_filter=sender_filter, subject_pattern=None))
        queries.append(_build_gmail_recent_query(sender_filter=None, subject_pattern=subject_pattern))
        queries.append(_build_gmail_recent_query(sender_filter=None, subject_pattern=None))
    return [query for index, query in enumerate(queries) if query and query not in queries[:index]]


def _gmail_raw_uid_search(mail, query: str) -> list[bytes]:
    if not query:
        return []
    try:
        status, data = mail.uid("SEARCH", None, "X-GM-RAW", _quote_imap_value(query))
    except Exception:
        logger.debug("[OTP IMAP] Gmail raw search failed", exc_info=True)
        return []
    if status != "OK" or not data or not data[0]:
        return []
    return data[0].split()


def _standard_uid_search(mail, criteria: str) -> list[bytes]:
    status, data = mail.uid("SEARCH", None, criteria)
    if status != "OK" or not data or not data[0]:
        return []
    return data[0].split()


def _search_uid_candidates(
    mail,
    *,
    criteria: str,
    raw_queries: list[str],
    collect_all_raw: bool = False,
    after_uid_int: int = 0,
) -> tuple[list[bytes], str]:
    if collect_all_raw:
        combined: dict[int, bytes] = {}
        sources: list[str] = []
        # The extra query variants (and the standard IMAP search below) exist
        # to catch a genuinely NEW email a narrower query variant misses
        # outright - not to keep querying once a candidate newer than the
        # baseline is already in hand. Each variant is its own sequential
        # IMAP round trip, so running all of them unconditionally on every
        # 2-second poll tick (as this used to) adds real, compounding
        # latency for no benefit in the common case where the very first,
        # most specific query already finds the new email. Stopping as soon
        # as a genuinely-newer candidate turns up keeps the exhaustive
        # fallback for when it's actually needed while cutting the typical
        # case from up to 5 round trips down to 1.
        for query in raw_queries:
            uids = _gmail_raw_uid_search(mail, query)
            if not uids:
                continue
            sources.append(f"raw:{query}")
            for uid in uids:
                combined[_uid_int(uid)] = uid
            if after_uid_int and any(uid_int > after_uid_int for uid_int in combined):
                return list(combined.values()), "+".join(sources)
        standard_uids = _standard_uid_search(mail, criteria)
        if standard_uids:
            sources.append(f"imap:{criteria}")
            for uid in standard_uids:
                combined[_uid_int(uid)] = uid
        if combined:
            return list(combined.values()), "+".join(sources)

    for query in raw_queries:
        uids = _gmail_raw_uid_search(mail, query)
        if uids:
            return uids, f"raw:{query}"
    return _standard_uid_search(mail, criteria), f"imap:{criteria}"


def _uid_fetch(mail, uid: bytes, query: str):
    return mail.uid("FETCH", uid, query)


def _uid_int(uid: bytes | str | int) -> int:
    try:
        return int(uid)
    except Exception:
        return 0


def _imap_timeout_seconds() -> float:
    """Round 9 (CHK-ALL-02 / REL-B1-04): a socket timeout on every Gmail IMAP
    connection. Without one, a stalled connection pinned a thread of the shared
    32-thread default executor forever (mailbox_admin_router already had one)."""
    try:
        return max(5.0, float(os.getenv("IMAP_TIMEOUT_SECONDS") or 20))
    except ValueError:
        return 20.0


def _message_datetime(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except Exception:
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _internal_datetime(fetch_metadata) -> Optional[datetime]:
    try:
        raw_metadata = fetch_metadata.decode("utf-8", errors="ignore") if isinstance(fetch_metadata, bytes) else str(fetch_metadata or "")
        match = re.search(r'INTERNALDATE "([^"]+)"', raw_metadata)
        if not match:
            return None
        parsed = parsedate_to_datetime(match.group(1))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        return None


def latest_otp_uid_from_gmail(
    email_address: str,
    app_password: str,
    otp_sender_filter: Optional[str] = None,
    otp_subject_pattern: Optional[str] = None,
    max_age_seconds: int = 120,
) -> Optional[str]:
    cutoff_dt = datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
    since_dt = cutoff_dt - timedelta(days=1)

    mail = None
    session = _MailboxSession(email_address).__enter__()   # round 11 (CHK-R11-A-01)
    try:
        mail = imaplib.IMAP4_SSL(_GMAIL_IMAP_HOST, _GMAIL_IMAP_PORT, timeout=_imap_timeout_seconds())
        mail.login(email_address, app_password)
        mail.select("INBOX")

        criteria = _build_search_criteria(
            sender_filter=otp_sender_filter,
            subject_pattern=otp_subject_pattern,
            since_dt=since_dt,
        )
        raw_queries = _build_gmail_recent_query_variants(
            sender_filter=otp_sender_filter,
            subject_pattern=otp_subject_pattern,
        )
        uids, source = _search_uid_candidates(mail, criteria=criteria, raw_queries=raw_queries)
        if not uids:
            logger.info("[OTP IMAP] baseline found no matching uid for %s", email_address)
            return None
        latest_uid = max((_uid_int(uid) for uid in uids), default=0)
        logger.info("[OTP IMAP] baseline latest uid=%s source=%s for %s", latest_uid, source, email_address)
        return str(latest_uid) if latest_uid > 0 else None
    except imaplib.IMAP4.error:
        logger.exception("[OTP IMAP] IMAP authentication/protocol error for %s", email_address)
        raise
    except Exception:
        logger.exception("[OTP IMAP] Unexpected error while reading mailbox baseline for %s", email_address)
        raise
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass
        session.__exit__(None, None, None)


def _header_addresses(message: Message, *names: str) -> list:
    """The actual e-mail addresses in these headers, lowercased - not the raw
    header text, so a display name or a neighbouring address never matches
    (SEC-NEW-02)."""
    values = [value for name in names for value in (message.get_all(name) or [])]
    return [addr.strip().lower() for _display, addr in getaddresses(values) if addr and "@" in addr]


def _sender_address_matches(message: Message, sender_filter: str) -> bool:
    wanted = sender_filter.strip().lower()
    addresses = _header_addresses(message, "From", "Sender")
    if "@" in wanted:
        return wanted in addresses
    # A bare-domain filter ("openai.com") must match the address's domain or a
    # subdomain of it (ChatGPT codes come from noreply@tm.openai.com), never a
    # mere substring ("evil-notopenai.com").
    return any(
        addr.rsplit("@", 1)[-1] == wanted or addr.rsplit("@", 1)[-1].endswith("." + wanted)
        for addr in addresses
    )


def _message_matches(
    message: Message,
    *,
    sender_filter: Optional[str],
    subject_pattern: Optional[str],
    recipient: Optional[str],
) -> bool:
    """Whether a fetched email is really the one asked for.

    The search widens to looser queries (down to "any email in the last few
    minutes") when the filtered ones find nothing, so a shared inbox hands
    back other tools' mail too. Every candidate is checked here against the
    sender and subject filters, and - when given - the login the code is for,
    so one account never gets another's code."""
    if sender_filter and not _sender_address_matches(message, sender_filter):
        return False
    if subject_pattern and subject_pattern.strip().lower() not in _decode_mime_header(message.get("Subject", "")).lower():
        return False
    if recipient and recipient.strip().lower() not in _header_addresses(
        message, "To", "Cc", "Delivered-To", "X-Original-To", "X-Forwarded-To"
    ):
        return False
    return True


_YEAR_LIKE = re.compile(r"(?:19|20)\d{2}")
_CODE_HINT_BEFORE = re.compile(r"(?:code|otp|passcode|verification|verify|pin)\W{0,3}(?:\w+\W+){0,4}$", re.IGNORECASE)


def _extract_code(pattern: str, subject: str, body: str) -> Optional[str]:
    """The first code `pattern` finds in the subject, then the body. A
    4-digit number that reads as a year (the "© 2026" in a footer) counts
    only right after words like "code" or "verification"."""
    for text in (subject, body):
        for match in re.finditer(pattern, text or ""):
            code = match.group(1) if match.groups() else match.group(0)
            if _YEAR_LIKE.fullmatch(code) and not _CODE_HINT_BEFORE.search(text[max(0, match.start() - 40):match.start()]):
                continue
            return code
    return None


def _normalize_host(value: str) -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        hostname = (parsed.hostname or "").strip().lower()
    except Exception:
        hostname = raw.split("/")[0]
    return hostname[4:] if hostname.startswith("www.") else hostname


def _link_host_matches(candidate_url: str, allowed_host: Optional[str]) -> bool:
    normalized_allowed_host = _normalize_host(allowed_host or "")
    if not normalized_allowed_host:
        return True
    try:
        candidate_host = _normalize_host(urlparse(candidate_url).hostname or "")
    except Exception:
        return False
    return bool(
        candidate_host
        and (
            candidate_host == normalized_allowed_host
            or candidate_host.endswith(f".{normalized_allowed_host}")
        )
    )


def fetch_otp_from_gmail(
    email_address: str,
    app_password: str,
    otp_regex: str,
    otp_sender_filter: Optional[str] = None,
    otp_subject_pattern: Optional[str] = None,
    max_age_seconds: int = 120,
    max_messages: int = 25,
    poll_timeout_seconds: int = 0,
    poll_interval_seconds: int = 2,
    not_before_dt: Optional[datetime] = None,
    after_uid: Optional[str] = None,
    *,
    otp_recipient: Optional[str] = None,
) -> Optional[str]:
    """`otp_recipient`: the login the code is for; an email not addressed to
    it is skipped (a shared inbox gets codes for several accounts)."""
    cutoff_dt = datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
    if not_before_dt is not None:
        cutoff_dt = max(cutoff_dt, not_before_dt.astimezone(timezone.utc))
    since_dt = cutoff_dt - timedelta(days=1)
    pattern = otp_regex or r"\b(\d{4,8})\b"
    deadline = time.monotonic() + max(0, poll_timeout_seconds)
    after_uid_int = _uid_int(after_uid or 0)
    # Round 11 (CHK-R11-A-01): a UID already checked (wrong sender / recipient, no code, too
    # old) is never downloaded again in this wait - it used to be re-fetched in full every poll.
    checked_uids: set = set()

    mail = None
    session = _MailboxSession(email_address).__enter__()
    try:
        mail = imaplib.IMAP4_SSL(_GMAIL_IMAP_HOST, _GMAIL_IMAP_PORT, timeout=_imap_timeout_seconds())
        mail.login(email_address, app_password)
        mail.select("INBOX")

        criteria = _build_search_criteria(
            sender_filter=otp_sender_filter,
            subject_pattern=otp_subject_pattern,
            since_dt=since_dt,
        )
        raw_queries = _build_gmail_recent_query_variants(
            sender_filter=otp_sender_filter,
            subject_pattern=otp_subject_pattern,
        )
        logger.info(
            "[OTP IMAP] polling search=%s rawQueries=%s afterUid=%s cutoff=%s",
            criteria,
            raw_queries,
            after_uid_int,
            cutoff_dt.isoformat(),
        )

        while True:
            message_uids, source = _search_uid_candidates(
                mail,
                criteria=criteria,
                raw_queries=raw_queries,
                collect_all_raw=after_uid_int > 0,
                after_uid_int=after_uid_int,
            )
            if message_uids:
                recent_message_ids = sorted(
                    (uid for uid in message_uids
                     if _uid_int(uid) > after_uid_int and _uid_int(uid) not in checked_uids),
                    key=_uid_int,
                    reverse=True,
                )[: max(1, max_messages)]
                logger.info(
                    "[OTP IMAP] source=%s matched=%s newer=%s latest=%s afterUid=%s",
                    source,
                    len(message_uids),
                    len(recent_message_ids),
                    max((_uid_int(uid) for uid in message_uids), default=0),
                    after_uid_int,
                )
                for msg_id in recent_message_ids:
                    # One combined FETCH per candidate instead of a
                    # header-only probe followed by a conditional second
                    # round trip for the body - BODY.PEEK[] already returns
                    # the full RFC822 message (headers included), so the
                    # separate header fetch bought nothing but an extra
                    # network round trip on every candidate whose code lives
                    # in the body rather than the subject (the common case
                    # for every OTP email seen so far). With a shared mailbox
                    # fielding OTPs for more and more tools over time, more
                    # candidates land in each poll's "newer than afterUid"
                    # window, and that doubled round-trip count per candidate
                    # is what turned a ~20s fetch into 60s - halving it here
                    # halves the poll loop's dominant cost.
                    fetch_status, raw = _uid_fetch(mail, msg_id, "(BODY.PEEK[] INTERNALDATE)")
                    if fetch_status != "OK" or not raw or not raw[0]:
                        continue
                    checked_uids.add(_uid_int(msg_id))

                    message = email.message_from_bytes(raw[0][1])
                    message_dt = _internal_datetime(raw[0][0]) or _message_datetime(message.get("Date", ""))
                    if message_dt and message_dt < (datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)):
                        continue

                    subject = _decode_mime_header(message.get("Subject", ""))
                    logger.debug("[OTP IMAP] checking subject=%r", subject[:60])
                    if not _message_matches(message, sender_filter=otp_sender_filter,
                                            subject_pattern=otp_subject_pattern, recipient=otp_recipient):
                        logger.debug("[OTP IMAP] skipped uid=%s: sender/subject/recipient does not match", msg_id)
                        continue

                    otp = _extract_code(pattern, subject, _extract_body(message))
                    if otp:
                        if not_before_dt is not None and message_dt and message_dt < cutoff_dt:
                            continue
                        logger.info("[OTP IMAP] OTP extracted for %s", email_address)
                        return otp

            if time.monotonic() >= deadline:
                break

            time.sleep(max(1, poll_interval_seconds))

        logger.info("[OTP IMAP] OTP not found for %s within polling window", email_address)
        return None
    except imaplib.IMAP4.error:
        logger.exception("[OTP IMAP] IMAP authentication/protocol error for %s", email_address)
        raise
    except Exception:
        logger.exception("[OTP IMAP] Unexpected error while reading mailbox for %s", email_address)
        raise
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass
        session.__exit__(None, None, None)


_AUTH_LINK_HEADER_FIELDS = "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (DATE FROM SENDER SUBJECT TO CC DELIVERED-TO X-ORIGINAL-TO X-FORWARDED-TO)])"


def _auth_link_from_message(message: Message, compiled_pattern, auth_link_host: Optional[str]) -> Optional[str]:
    links = [link for link in _extract_links(message) if (link or "").lower().startswith("https://")]
    for link in links:
        if not _link_host_matches(link, auth_link_host):
            continue
        if compiled_pattern:
            match = compiled_pattern.search(link)
            if not match:
                continue
            if match.groups():
                candidate = (match.group(1) or "").strip()
                if candidate.lower().startswith("https://"):
                    return candidate
            return link
        return link
    return None


def fetch_auth_link_from_gmail(
    email_address: str,
    app_password: str,
    auth_link_pattern: Optional[str] = None,
    auth_link_host: Optional[str] = None,
    otp_sender_filter: Optional[str] = None,
    otp_subject_pattern: Optional[str] = None,
    max_age_seconds: int = 300,
    recipient: Optional[str] = None,
    not_before_dt: Optional[datetime] = None,
    *,
    poll_timeout_seconds: int = 0,
    poll_interval_seconds: int = 5,
    max_messages: int = 25,
) -> Optional[str]:
    """Round 9 (SEC-B1-06): the same protections the OTP fetch has - the email
    must match the sender / subject filters and (when given) be addressed to the
    login it is for, and arrive after the launch (`not_before_dt`); only https
    links are returned. Before, with a shared inbox one user could be handed
    another account's magic link, and with no link host set any scheme came back.

    Round 11 (SEC-R11-B1-05): this downloaded EVERY message since yesterday in full on each
    of up to 12 polls (a new IMAP login each time) and dropped old ones only after the
    download - tens of MB per launch on a busy shared inbox. Now ONE session polls until
    `poll_timeout_seconds`; each poll looks at the newest `max_messages` UIDs only, reads
    their headers first (date, sender, subject, recipients), stops at the first message
    older than the cutoff, downloads a body only for a matching candidate, and never looks
    at the same UID twice."""
    cutoff_dt = datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
    if not_before_dt is not None:
        cutoff_dt = max(cutoff_dt, not_before_dt.astimezone(timezone.utc))
    since_dt = cutoff_dt - timedelta(days=1)
    compiled_pattern = re.compile(auth_link_pattern, re.IGNORECASE) if (auth_link_pattern or "").strip() else None
    deadline = time.monotonic() + max(0, poll_timeout_seconds)
    checked_uids: set = set()
    too_old_floor = 0          # UIDs at or below this are older than the cutoff (UIDs only grow)

    mail = None
    session = _MailboxSession(email_address).__enter__()
    try:
        mail = imaplib.IMAP4_SSL(_GMAIL_IMAP_HOST, _GMAIL_IMAP_PORT, timeout=_imap_timeout_seconds())
        mail.login(email_address, app_password)
        mail.select("INBOX")

        criteria = _build_search_criteria(
            sender_filter=otp_sender_filter,
            subject_pattern=otp_subject_pattern,
            since_dt=since_dt,
        )
        logger.debug("[AUTH LINK IMAP] search=%s", criteria)
        downloaded = 0
        while True:
            uids = sorted((uid for uid in _standard_uid_search(mail, criteria)
                           if _uid_int(uid) > too_old_floor and _uid_int(uid) not in checked_uids),
                          key=_uid_int, reverse=True)[: max(1, max_messages)]
            for uid in uids:                                   # newest first
                checked_uids.add(_uid_int(uid))
                status, head = _uid_fetch(mail, uid, _AUTH_LINK_HEADER_FIELDS)
                if status != "OK" or not head or not head[0] or not isinstance(head[0], tuple):
                    continue
                header_message = email.message_from_bytes(head[0][1])
                message_dt = _internal_datetime(head[0][0]) or _message_datetime(header_message.get("Date", ""))
                if message_dt and message_dt < cutoff_dt:
                    too_old_floor = max(too_old_floor, _uid_int(uid))
                    break                                      # everything after this one is older still
                if not _message_matches(header_message, sender_filter=otp_sender_filter,
                                        subject_pattern=otp_subject_pattern, recipient=recipient):
                    continue
                status, raw = _uid_fetch(mail, uid, "(BODY.PEEK[])")
                if status != "OK" or not raw or not raw[0] or not isinstance(raw[0], tuple):
                    continue
                downloaded += 1
                link = _auth_link_from_message(email.message_from_bytes(raw[0][1]), compiled_pattern, auth_link_host)
                if link:
                    logger.info("[AUTH LINK IMAP] Auth link extracted for %s (bodies downloaded: %s)", email_address, downloaded)
                    return link
            if time.monotonic() >= deadline:
                break
            time.sleep(max(1, poll_interval_seconds))
        logger.info("[AUTH LINK IMAP] no auth link matched for %s (bodies downloaded: %s)", email_address, downloaded)
        return None
    except imaplib.IMAP4.error:
        logger.exception("[AUTH LINK IMAP] IMAP authentication/protocol error for %s", email_address)
        raise
    except Exception:
        logger.exception("[AUTH LINK IMAP] Unexpected error while reading mailbox for %s", email_address)
        raise
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass
        session.__exit__(None, None, None)
