"""Zotero Web API client — primary path for reads and writes."""

from __future__ import annotations

import hashlib
import html
import ipaddress
import logging
import math
import re
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlparse

import defusedxml.ElementTree as ElementTree
import httpx

from zotero_mcp import __version__

if TYPE_CHECKING:
    from collections.abc import Callable

    from zotero_mcp.local_client import LocalClient

logger = logging.getLogger(__name__)


_BLOCKED_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]


def _validate_url(url: str) -> None:
    """Validate a URL to prevent SSRF attacks.

    Blocks private/loopback IP ranges and non-HTTPS schemes.

    Raises:
        ValueError: If the URL targets a private network or uses a blocked scheme.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"URL scheme must be http or https, got: {parsed.scheme!r}")

    hostname = parsed.hostname or ""
    # Block obvious internal hostnames
    if hostname in ("localhost", "0.0.0.0"):
        raise ValueError(f"URLs targeting internal hosts are not allowed: {hostname}")

    # Try to parse hostname as IP address and check against blocked ranges
    try:
        addr = ipaddress.ip_address(hostname)
        for network in _BLOCKED_NETWORKS:
            if addr in network:
                raise ValueError(
                    f"URLs targeting private/internal networks are not allowed: {hostname}"
                )
    except ValueError as exc:
        if "not allowed" in str(exc):
            raise
        # Not an IP literal — hostname is a domain name, allow it


WEB_BASE = "https://api.zotero.org"
TRANSLATE_URL = "https://translate.zotero.org/search"
TRANSLATE_WEB_URL = "https://translate.zotero.org/web"
DATACITE_URL = "https://api.datacite.org/dois"
ARXIV_API_URL = "https://export.arxiv.org/api/query"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


def _get_polite_email() -> str:
    """Get polite email from config (lazy to avoid import-time env read)."""
    from zotero_mcp.config import get_config

    return get_config().polite_email


def _is_usable_polite_email(email: str) -> bool:
    """Return True if the polite email is usable with external APIs.

    Unpaywall (and several other polite-pool services) reject placeholder
    domains like example.com with HTTP 422. We treat these as effectively
    unset so callers can skip the API instead of silently failing.
    """
    if not email:
        return False
    low = email.lower().strip()
    placeholder_domains = (
        "@example.com",
        "@example.org",
        "@example.net",
        "@test.com",
        "@localhost",
    )
    return not any(low.endswith(d) for d in placeholder_domains)


# Real package name + version instead of a hardcoded "zotero-mcp/1.0" (ZOT-39):
# "zotero-mcp" is a different project on PyPI, and a frozen version string
# misattributes traffic in polite-pool logs.
_UA_PRODUCT = f"zotero-mcp-plus/{__version__}"


def _polite_user_agent(email: str | None = None) -> str:
    """Return a User-Agent string for polite-pool APIs.

    Includes mailto: only when the email is a real address (placeholder
    domains are omitted). Falls back to a generic string so CrossRef/OpenAlex
    still accept the request.

    Args:
        email: Optional explicit email; when None the configured polite
            email is used (ZOT-39 — lets OpenAlexClient route its
            constructor override through the same placeholder filtering).
    """
    if email is None:
        email = _get_polite_email()
    if _is_usable_polite_email(email):
        return f"{_UA_PRODUCT} (mailto:{email})"
    return _UA_PRODUCT


SEARCH_TIMEOUT = httpx.Timeout(45.0, connect=5.0)  # searches can be slow on large libraries

# Cap any single sleep driven by a server header (Retry-After via
# _retry_request uses its own 30s cap; this one bounds Zotero `Backoff`
# waits, ZOT-40) so a hostile/buggy header can't stall a tool call.
_MAX_BACKOFF_SLEEP = 30.0


# medRxiv/bioRxiv DOI prefixes (medRxiv migrated from 10.1101 to 10.64898)
_PREPRINT_DOI_PREFIXES = ("10.1101/", "10.64898/")


def _is_preprint_doi(doi: str) -> bool:
    """Check if a DOI belongs to bioRxiv or medRxiv."""
    return doi.startswith(_PREPRINT_DOI_PREFIXES)


_ARXIV_DOI_RE = re.compile(r"^10\.48550/arxiv\.([\w.\-/]+)$", re.IGNORECASE)


def _extract_arxiv_id(doi: str) -> str:
    """Return the arXiv identifier if doi is an arXiv DOI, else ''."""
    m = _ARXIV_DOI_RE.match(doi.strip())
    return m.group(1) if m else ""


_ARXIV_ID = r"(?P<id>\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]{2})?/\d{7})(?:v\d+)?"
_ARXIV_INPUT_RES = (
    re.compile(
        rf"^https?://(?:[\w-]+\.)?arxiv\.org/(?:abs|pdf|html|format)/{_ARXIV_ID}"
        r"(?:\.pdf)?/?(?:[?#].*)?$",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.48550/arxiv\.|arxiv:\s*){_ARXIV_ID}$",
        re.IGNORECASE,
    ),
    # A bare new-style ID. PMIDs never contain a dot, so this is unambiguous.
    re.compile(r"^(?P<id>\d{4}\.\d{4,5})(?:v\d+)?$"),
)


def _parse_arxiv_id(value: str) -> str:
    """Return the versionless arXiv ID named by a link, DOI, or ID, else ''.

    Args:
        value: An arxiv.org URL, an arXiv DOI (bare or as a doi.org URL),
            ``arXiv:2504.05278``, or a bare new-style ID.
    """
    for pattern in _ARXIV_INPUT_RES:
        match = pattern.match((value or "").strip())
        if match:
            return match.group("id")
    return ""


def _split_name(name: str) -> dict:
    """Split a display name on its last space into a Zotero author."""
    first, _, last = name.strip().rpartition(" ")
    return {"creatorType": "author", "firstName": first, "lastName": last}


# ---------------------------------------------------------------------------
# Metadata normalization (ZOT-44)
#
# The resolver chain (translation server → PubMed → CrossRef) returns the same
# work spelled differently depending on which source answers first: NLM stores
# journal titles in sentence case with subtitles, CrossRef uses publisher Title
# Case, preprint repositories are never recorded at all, and CrossRef dates
# collapse to a bare year whenever the first date field carries only a year.
# The helpers below normalize whatever the chain produced before it is written
# to Zotero, so the same journal/preprint always lands under one spelling.
# ---------------------------------------------------------------------------

#: Tokens preserved verbatim by :func:`_normalize_publication_title`.
_TITLE_KEEP_TOKENS = {
    "npj",
    "eClinicalMedicine",
    "PLoS",
    "JAMA",
    "BMJ",
    "BMC",
    "IEEE",
    "JMIR",
    "JCO",
    "NEJM",
    "AI",
    "JAMIA",
    "AMIA",
    "UMLS",
    "HL7",
    "ICD",
    "CPT",
    "GI",
    "MICCAI",
    "ACM",
    "ESMO",
    "ASCO",
}

#: Particles lowercased by :func:`_normalize_publication_title` unless first.
_TITLE_LOWER_TOKENS = {
    "a",
    "an",
    "the",
    "and",
    "or",
    "of",
    "for",
    "in",
    "on",
    "at",
    "to",
    "with",
    "from",
    "by",
    "as",
    "vs",
}

#: Hand-verified canonical forms for names the generic rules get wrong.
#: Keys are matched case-insensitively against both the raw name and the
#: rule-generated output (see :func:`_normalize_publication_title`).
_PUBLICATION_TITLE_OVERRIDES: dict[str, str] = {
    "medRxiv : the preprint server for health sciences": "medRxiv",
    "Lancet regional health. Americas": "The Lancet Regional Health: Americas",
    "Cell reports. Medicine": "Cell Reports Medicine",
    "JACC. Case reports": "JACC: Case Reports",
    "Nature reviews. Disease primers": "Nature Reviews Disease Primers",
    "Nature reviews. Gastroenterology & hepatology": (
        "Nature Reviews Gastroenterology & Hepatology"
    ),
    "The Lancet. Digital Health": "The Lancet Digital Health",
    "Mayo Clinic proceedings. Digital health": "Mayo Clinic Proceedings: Digital Health",
    "BMJ (Clinical research ed.)": "BMJ",
    "Lancet (London, England)": "The Lancet",
    "EClinicalMedicine": "eClinicalMedicine",
    "NPJ digital medicine": "npj Digital Medicine",
    "NPJ precision oncology": "npj Precision Oncology",
    "PloS one": "PLoS One",
    "IEEE transactions on bio-medical engineering": ("IEEE Transactions on Biomedical Engineering"),
    "AMIA ... Annual Symposium proceedings. AMIA Symposium": ("AMIA Annual Symposium Proceedings"),
    "iGIE : innovation, investigation and insights": "iGIE",
}


def _override_key(name: str) -> str:
    """Normalize a publication name for override lookup (case/space-insensitive)."""
    return " ".join(name.lower().split())


_PUBLICATION_TITLE_LOOKUP: dict[str, str] = {
    _override_key(k): v for k, v in _PUBLICATION_TITLE_OVERRIDES.items()
}

# NLM appends a descriptive subtitle after a colon, e.g. "Digestive endoscopy :
# official journal of the Japan Gastroenterological Endoscopy Society".
_NLM_SUBTITLE_TAIL = (
    r"(?:the\s+|an?\s+)?"
    r"(?:official|open\s+access|international|peer-reviewed|publication|journal)\b"
)
_NLM_SUBTITLE_RE = re.compile(rf"\s*:\s*(?={_NLM_SUBTITLE_TAIL})", re.IGNORECASE)
# NLM place-of-publication disambiguator, e.g. "(Weinheim, Baden-Wurttemberg, Germany)".
_NLM_PLACE_RE = re.compile(r"\s*\([A-Z][^()]*,\s*[^()]*\)\s*$")
_NLM_PLACE_NAMED_RE = re.compile(
    r"\s*\((?:Philadelphia|Baltimore|New York|London|Clinical research)[^)]*\)\s*$",
    re.IGNORECASE,
)
_SELF_ABBREV_RE = re.compile(r"\s*:\s*([A-Z][A-Z0-9]{2,9})\s*$")


def _is_self_abbreviation(head: str, abbrev: str) -> bool:
    """Check whether abbrev is the initialism of head (e.g. "… Association: JAMIA")."""
    initials = "".join(
        word[0]
        for word in re.findall(r"[A-Za-z]+", head)
        if word.lower() not in _TITLE_LOWER_TOKENS
    ).upper()
    return initials == abbrev.upper()


def _strip_nlm_qualifiers(name: str) -> str:
    """Strip NLM subtitles, place qualifiers and self-abbreviations from a name."""
    stripped = _NLM_PLACE_NAMED_RE.sub("", name)
    stripped = _NLM_SUBTITLE_RE.split(stripped, maxsplit=1)[0]
    stripped = _NLM_PLACE_RE.sub("", stripped)
    match = _SELF_ABBREV_RE.search(stripped)
    if match and _is_self_abbreviation(stripped[: match.start()], match.group(1)):
        stripped = stripped[: match.start()]
    return stripped.strip().rstrip(":").strip()


def _titlecase_publication(name: str) -> str:
    """Apply Title Case with lowercase particles and verbatim acronym tokens."""
    parts = re.split(r"(\s+|[-/])", name)
    out: list[str] = []
    first = True
    for part in parts:
        if not part.strip() or part in ("-", "/"):
            out.append(part)
            continue
        core = part.strip(".,()")
        is_brand = (
            core in _TITLE_KEEP_TOKENS
            or (core.isupper() and len(core) <= 5)
            # mixed-case brand tokens such as "eClinicalMedicine" or "bioRxiv"
            or (not core.islower() and not core.istitle() and core[:1].islower())
        )
        if is_brand:
            out.append(part)
        elif core.lower() in _TITLE_LOWER_TOKENS and not first:
            out.append(part.lower())
        else:
            out.append(part[:1].upper() + part[1:] if part[:1].islower() else part)
        first = False
    return "".join(out)


def _normalize_publication_title(name: str) -> str:
    """Normalize a journal/container name to one canonical spelling.

    Applies, in order: an explicit override table, NLM subtitle/place-qualifier/
    self-abbreviation stripping, then Title Case with lowercase particles and
    verbatim acronym or brand tokens. The override table is consulted again on
    the rule output so hand-verified corrections win over the generic rules.

    Args:
        name: Publication/container name as returned by a metadata source.

    Returns:
        The canonical spelling, or the input unchanged if it is empty.
    """
    if not name or not name.strip():
        return name
    cleaned = " ".join(name.split())
    override = _PUBLICATION_TITLE_LOOKUP.get(_override_key(cleaned))
    if override:
        return override
    result = _titlecase_publication(_strip_nlm_qualifiers(cleaned))
    return _PUBLICATION_TITLE_LOOKUP.get(_override_key(result), result)


#: DOI prefix → preprint repository name (fallback when CrossRef has no institution).
_REPOSITORY_DOI_PREFIXES: tuple[tuple[str, str], ...] = (
    ("10.48550/arxiv", "arXiv"),
    ("10.2139/ssrn", "SSRN"),
)

#: URL host suffix → preprint repository name (last-resort fallback).
_REPOSITORY_HOSTS: tuple[tuple[str, str], ...] = (
    ("arxiv.org", "arXiv"),
    ("medrxiv.org", "medRxiv"),
    ("biorxiv.org", "bioRxiv"),
)


def _repository_from_crossref(work: dict) -> str:
    """Return the preprint server name from a CrossRef ``institution`` entry.

    CrossRef's ``group-title`` on openRxiv records is the *subject collection*
    ("Gastroenterology"), not the server — only ``institution`` is usable here.
    """
    institution = work.get("institution")
    if isinstance(institution, dict):
        institution = [institution]
    if isinstance(institution, list):
        for entry in institution:
            if isinstance(entry, dict):
                name = (entry.get("name") or "").strip()
            else:
                name = str(entry).strip()
            if name:
                return name
    return ""


def _repository_from_doi(doi: str) -> str:
    """Return the preprint repository implied by a DOI prefix, or ''."""
    lowered = (doi or "").strip().lower()
    for prefix, name in _REPOSITORY_DOI_PREFIXES:
        if lowered.startswith(prefix):
            return name
    return ""


def _repository_from_url(url: str) -> str:
    """Return the preprint repository implied by a URL host, or ''."""
    if not url:
        return ""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return ""
    for suffix, name in _REPOSITORY_HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return name
    return ""


def _infer_repository(doi: str = "", url: str = "", work: dict | None = None) -> str:
    """Infer a preprint's repository from CrossRef institution, DOI, then URL."""
    if work is not None:
        name = _repository_from_crossref(work)
        if name:
            return name
    return _repository_from_doi(doi) or _repository_from_url(url)


#: CrossRef date fields, most authoritative first; ties break toward the front.
_CROSSREF_DATE_FIELDS = ("issued", "published-print", "published-online", "created")


def _format_date_parts(parts: list) -> str:
    """Format CrossRef ``date-parts`` as YYYY[-MM[-DD]] with zero-padded parts."""
    formatted: list[str] = []
    for index, part in enumerate(parts[:3]):
        if part is None:
            break
        try:
            value = int(part)
        except (TypeError, ValueError):
            break
        formatted.append(str(value) if index == 0 else f"{value:02d}")
    return "-".join(formatted)


def _best_crossref_date(work: dict) -> str:
    """Pick the most complete CrossRef date across all date-bearing fields.

    CrossRef often carries a year-only ``published-print`` alongside a full
    ``published-online``/``issued`` date. Taking the first field that exists
    (the old behavior) silently discarded month and day.
    """
    best: list = []
    for field in _CROSSREF_DATE_FIELDS:
        date_obj = work.get(field) or {}
        if not isinstance(date_obj, dict):
            continue
        date_parts = date_obj.get("date-parts") or [[]]
        parts = date_parts[0] or []
        if len(parts) > len(best):
            best = list(parts)
    return _format_date_parts(best)


_MONTH_ABBREVS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_MONTH_RE = re.compile(rf"\b({'|'.join(_MONTH_ABBREVS)})", re.IGNORECASE)


def _normalize_month(value: str) -> str:
    """Normalize a PubMed month ("Jan", "1", "01") to a zero-padded number."""
    value = (value or "").strip()
    if not value:
        return ""
    if value.isdigit():
        return f"{int(value):02d}"
    month = _MONTH_ABBREVS.get(value[:3].lower())
    return f"{month:02d}" if month else value


def _parse_medline_date(text: str) -> str:
    """Parse a PubMed ``MedlineDate`` free-text range into YYYY[-MM].

    PubMed omits ``Year``/``Month`` for irregular publication dates and instead
    emits strings like "2015 Jan-Feb" or "1998 Nov-Dec" in ``MedlineDate``.

    Args:
        text: Raw MedlineDate text.

    Returns:
        "YYYY-MM" when a leading month is present, "YYYY" when only a year is,
        or "" when no year can be found.
    """
    if not text:
        return ""
    year_match = re.search(r"\b(\d{4})\b", text)
    if not year_match:
        return ""
    year = year_match.group(1)
    month_match = _MONTH_RE.search(text)
    if month_match:
        return f"{year}-{_MONTH_ABBREVS[month_match.group(1).lower()]:02d}"
    return year


#: Fields a second source may backfill when the first result is sparse.
_ENRICHABLE_FIELDS = (
    "date",
    "publicationTitle",
    "journalAbbreviation",
    "PMID",
    "PMCID",
    "repository",
    "volume",
    "issue",
    "pages",
    "abstractNote",
    "DOI",
    "ISSN",
    "publisher",
    "url",
)

#: Fields the Zotero schema defines on journalArticle alone.
_JOURNAL_ONLY_FIELDS = frozenset({"journalAbbreviation", "PMID", "PMCID"})

#: Fields a preprint does not have; the API rejects an item that carries them.
_PREPRINT_INCOMPATIBLE_FIELDS = _JOURNAL_ONLY_FIELDS | {
    "publicationTitle",
    "publisher",
    "volume",
    "issue",
    "pages",
    "ISSN",
}

_EXTRA_PUBMED_ID_RE = re.compile(r"^(PMID|PMCID):[ \t]*(\S+)[ \t]*(?:\n|$)", re.MULTILINE)
_EXTRA_CITATION_KEY_RE = re.compile(r"^(Citation Key:[ \t]*).*$", re.IGNORECASE | re.MULTILINE)

#: Container-name fields normalized by :func:`_normalize_metadata`.
_CONTAINER_FIELDS = ("publicationTitle", "bookTitle", "proceedingsTitle")

#: Text fields in which a source may leave HTML entities. URLs are excluded:
#: "&lt;" can be a legitimate part of a query string.
_ENTITY_FIELDS = (*_CONTAINER_FIELDS, "title", "abstractNote", "publisher", "series")

#: An entity that ends in a semicolon. ``html.unescape`` alone also rewrites
#: bare names, turning "&copy 2026" into "\u00a9 2026".
_HTML_ENTITY_RE = re.compile(r"&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")

#: Item types on which Zotero names the publisher field differently; the API
#: rejects "publisher" on them. From Zotero's base field mappings (2026-12-28).
#: Preprint is absent on purpose: its counterpart, repository, is the server
#: ("medRxiv"), which is not what sources list as the publisher.
_PUBLISHER_FIELDS = {
    "audioRecording": "label",
    "computerProgram": "company",
    "dataset": "repository",
    "film": "distributor",
    "manuscript": "institution",
    "radioBroadcast": "network",
    "report": "institution",
    "thesis": "university",
    "tvBroadcast": "network",
    "videoRecording": "studio",
}


def _decode_entities(text: str) -> str:
    """Decode HTML entities, including the double-escaped ones CrossRef returns."""
    for _ in range(2):
        text = _HTML_ENTITY_RE.sub(lambda m: html.unescape(m.group(0)), text)
    return text


def _decode_metadata_entities(metadata: dict) -> None:
    """Decode HTML entities in an item's text fields and creator names, in place."""
    for field in _ENTITY_FIELDS:
        if isinstance(metadata.get(field), str):
            metadata[field] = _decode_entities(metadata[field])
    for creator in metadata.get("creators") or []:
        for part in ("firstName", "lastName", "name"):
            if isinstance(creator.get(part), str):
                creator[part] = _decode_entities(creator[part])


def _map_publisher_field(metadata: dict) -> None:
    """Move ``publisher`` to the name the item type uses, keeping any value there."""
    field = _PUBLISHER_FIELDS.get(metadata.get("itemType", ""))
    if field and "publisher" in metadata:
        publisher = metadata.pop("publisher")
        if publisher and not metadata.get(field):
            metadata[field] = publisher


def _fill_preprint_fields(metadata: dict) -> None:
    """Infer a preprint's repository and arXiv archive ID in place, if absent."""
    doi = metadata.get("DOI", "") or ""
    url = metadata.get("url", "") or ""
    if not metadata.get("repository"):
        repository = _infer_repository(doi=doi, url=url)
        if repository:
            metadata["repository"] = _normalize_publication_title(repository)
    arxiv_id = _parse_arxiv_id(doi) or _parse_arxiv_id(url)
    if arxiv_id and not metadata.get("archiveID"):
        metadata["archiveID"] = f"arXiv:{arxiv_id}"


def _promote_pubmed_ids(metadata: dict) -> None:
    """Move ``PMID:``/``PMCID:`` lines from Extra to a journal article's own fields."""
    extra = metadata.get("extra") or ""
    found = dict(_EXTRA_PUBMED_ID_RE.findall(extra))
    if not found:
        return
    for field, value in found.items():
        metadata[field] = metadata.get(field) or value
    remaining = _EXTRA_PUBMED_ID_RE.sub("", extra).strip()
    if remaining:
        metadata["extra"] = remaining
    else:
        del metadata["extra"]


def _normalize_metadata(metadata: dict) -> dict:
    """Normalize a resolved item dict in place (entities, container name, type-specific fields).

    Applies to whichever source answered, including the translation server, so
    the same work is spelled identically regardless of the resolution path.
    """
    if not isinstance(metadata, dict):
        return metadata
    _decode_metadata_entities(metadata)
    _map_publisher_field(metadata)
    for field in _CONTAINER_FIELDS:
        value = metadata.get(field)
        if isinstance(value, str) and value.strip():
            metadata[field] = _normalize_publication_title(value)
    item_type = metadata.get("itemType")
    if item_type == "preprint":
        _fill_preprint_fields(metadata)
        for field in _PREPRINT_INCOMPATIBLE_FIELDS:
            metadata.pop(field, None)
    elif item_type == "journalArticle":
        _promote_pubmed_ids(metadata)
    return metadata


def _fetch_pdf_with_retry(
    url: str,
    *,
    attempts: int = 3,
    backoff: float = 1.5,
    timeout: float = 30.0,
) -> httpx.Response | None:
    """GET a PDF URL, retrying on transient network errors and 5xx."""
    last_exc: Exception | None = None
    for i in range(attempts):
        try:
            resp = httpx.get(url, timeout=timeout, follow_redirects=True)
            if 500 <= resp.status_code < 600:
                last_exc = RuntimeError(f"HTTP {resp.status_code}")
            else:
                return resp
        except httpx.TransportError as exc:
            last_exc = exc
        if i < attempts - 1:
            time.sleep(backoff * (2**i))
    logger.warning("PDF fetch gave up after %d attempts for %s: %s", attempts, url, last_exc)
    return None


def _is_valid_pdf(content: bytes) -> bool:
    """Validate PDF by magic bytes rather than content length."""
    return len(content) >= 5 and content[:5] == b"%PDF-"


def _parse_retry_after(value: str | None, fallback: float) -> float:
    """Parse a Retry-After header to seconds, tolerating HTTP-date values (ZOT-24).

    RFC 7231 allows Retry-After to be either delta-seconds or an HTTP-date. We
    only honor a finite, non-negative numeric form; a date, junk, or a hostile
    value (negative / nan / inf) falls back to ``fallback`` — otherwise
    ``time.sleep(-5)`` / ``time.sleep(nan)`` would crash the retry loop, the
    opposite of hardening it (ZOT-24 review).
    """
    if not value:
        return fallback
    try:
        parsed = float(value)
    except (ValueError, TypeError):
        return fallback
    if not math.isfinite(parsed) or parsed < 0:
        return fallback
    return parsed


def _retry_request(
    fn,
    max_attempts: int = 3,
    base_delay: float = 1.0,
) -> httpx.Response:
    """Call fn() and retry on 429 with exponential backoff.

    Args:
        fn: Zero-argument callable that returns an httpx.Response.
        max_attempts: Maximum number of attempts (including first).
        base_delay: Base sleep in seconds; doubles each retry.

    Returns:
        The successful response.

    Raises:
        httpx.HTTPStatusError: If rate-limited on the final attempt.
    """
    resp = fn()
    for attempt in range(1, max_attempts):
        if resp.status_code != 429:
            return resp
        retry_after = _parse_retry_after(
            resp.headers.get("Retry-After"), base_delay * (2 ** (attempt - 1))
        )
        delay = min(retry_after, 30.0)
        logger.warning(
            "Rate limited (429), retrying in %.1fs (attempt %d/%d)",
            delay,
            attempt,
            max_attempts,
        )
        time.sleep(delay)
        resp = fn()
    if resp.status_code == 429:
        try:
            req = resp.request
        except RuntimeError:
            req = httpx.Request("GET", "")
        raise httpx.HTTPStatusError(
            f"429 Too Many Requests after {max_attempts} attempts",
            request=req,
            response=resp,
        )
    return resp


class ItemVersionConflictError(RuntimeError):
    """A read-modify-write PATCH kept failing with HTTP 412 after a fresh re-read."""


def _describe_write_error(exc: Exception) -> str:
    """One-line, per-item reason for a failed write (bounded API body)."""
    if isinstance(exc, httpx.HTTPStatusError):
        body = (exc.response.text or "").strip().replace("\n", " ")[:200]
        return f"HTTP {exc.response.status_code}: {body}".rstrip(": ")
    return f"{exc.__class__.__name__}: {exc}"


# -- Library-wide duplicate detection helpers (find_duplicates) --

# Item types that are never bibliographic records. Child attachments/notes are
# already excluded by /items/top, but standalone ones are top-level.
_NON_BIBLIOGRAPHIC_TYPES = frozenset({"attachment", "note", "annotation"})
_DEDUP_PAGE_SIZE = 100  # Zotero API max per page
_DOI_INDEX_SECONDS = 60.0
# Desktop only sees a web-created item after it syncs, so remember it meanwhile.
_RECENT_CREATE_SECONDS = 600.0
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_EXTRA_DOI_RE = re.compile(r"^\s*DOI:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_TITLE_STOPWORDS = frozenset(
    {"a", "an", "and", "as", "at", "by", "for", "from", "in", "is", "of", "on", "the", "to", "with"}
)
# Titles shorter than this (in words) are too generic ("Editorial", "Reply to
# letter") for similarity alone to mean "same work".
_MIN_TITLE_WORDS = 3


def _normalize_doi(doi: str) -> str:
    """Canonicalize a DOI for equality tests: strip resolver prefixes, lowercase.

    DOIs are case-insensitive; Zotero stores them verbatim, so ``10.1016/J.GIE...``
    and ``https://doi.org/10.1016/j.gie...`` must compare equal.
    """
    return _DOI_PREFIX_RE.sub("", (doi or "").strip()).strip().lower()


def _normalize_dedup_title(title: str) -> str:
    """Lowercase, strip accents and punctuation, collapse whitespace."""
    import unicodedata

    t = unicodedata.normalize("NFKD", title or "")
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _dedup_record(data: dict) -> dict:
    """Project a raw Zotero item ``data`` dict to the fields dedup needs.

    Item types without a DOI field (e.g. bookSection) keep it as a
    ``DOI: ...`` line in Extra; that is read as a fallback.
    """
    doi = data.get("DOI") or ""
    if not doi:
        m = _EXTRA_DOI_RE.search(data.get("extra") or "")
        doi = m.group(1) if m else ""
    return {
        "key": data.get("key", ""),
        "title": data.get("title", ""),
        "date": data.get("date", ""),
        "item_type": data.get("itemType", ""),
        "doi": _normalize_doi(doi),
    }


def _cluster_by_title(records: list[dict], threshold: float) -> list[dict]:
    """Group records whose normalized titles are near-identical.

    Runs over every parent record, DOI-bearing ones included, so the same
    paper filed under two DOIs (dual publication, or preprint plus journal
    version) is found. Pairs that share one DOI are skipped because the DOI
    phase already reports them.

    Candidate pairs come from blocking on the first and last three
    non-stopword title tokens, so cost stays near-linear for a few thousand
    items instead of O(n^2) SequenceMatcher calls. Within a block, a length
    bound and ``quick_ratio`` prune before the full ratio. A pair whose
    titles carry different numbers ("Global cancer statistics 2020" vs
    "... 2022", "Part 1" vs "Part 2") is never grouped: those are distinct
    works, however similar the wording.

    Args:
        records: Dicts from ``_dedup_record``.
        threshold: Minimum SequenceMatcher ratio (0-1).

    Returns:
        Title-similarity group dicts, in first-seen order.
    """
    from difflib import SequenceMatcher

    norms: list[str] = []
    numbers: list[tuple[str, ...]] = []
    blocks: dict[tuple, list[int]] = {}
    for idx, rec in enumerate(records):
        norm = _normalize_dedup_title(rec["title"])
        norms.append(norm)
        numbers.append(tuple(sorted(re.findall(r"\d+", norm))))
        words = norm.split()
        if len(words) < _MIN_TITLE_WORDS:
            continue
        tokens = [w for w in words if w not in _TITLE_STOPWORDS] or words
        blocks.setdefault(("head", tuple(tokens[:3])), []).append(idx)
        blocks.setdefault(("tail", tuple(tokens[-3:])), []).append(idx)

    parent = list(range(len(records)))

    def _find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    edge_ratio: dict[tuple[int, int], float] = {}
    seen: set[tuple[int, int]] = set()
    for members in blocks.values():
        if len(members) < 2:
            continue
        for pos, i in enumerate(members):
            # One matcher per anchor: SequenceMatcher caches its analysis of
            # seq2, so only seq1 is swapped per candidate.
            sm = SequenceMatcher(None, autojunk=False)
            sm.set_seq2(norms[i])
            for j in members[pos + 1 :]:
                pair = (i, j) if i < j else (j, i)
                if pair in seen:
                    continue
                seen.add(pair)
                if records[i]["doi"] and records[i]["doi"] == records[j]["doi"]:
                    continue
                if numbers[i] != numbers[j]:
                    continue
                a, b = norms[i], norms[j]
                if 2 * min(len(a), len(b)) / (len(a) + len(b)) < threshold:
                    continue
                sm.set_seq1(b)
                if sm.quick_ratio() < threshold:
                    continue
                ratio = sm.ratio()
                if ratio >= threshold:
                    edge_ratio[pair] = ratio
                    parent[_find(i)] = _find(j)

    clusters: dict[int, list[int]] = {_find(i): [] for i, _ in edge_ratio}
    for idx in range(len(records)):
        root = _find(idx)
        if root in clusters:
            clusters[root].append(idx)

    groups: list[dict] = []
    for members in sorted(clusters.values(), key=min):
        member_set = set(members)
        ratios = [r for (i, j), r in edge_ratio.items() if i in member_set and j in member_set]
        dois = sorted({records[i]["doi"] for i in members if records[i]["doi"]})
        groups.append(
            {
                "match_type": "title_similarity",
                "similarity": round(min(ratios), 3),
                # Two or more distinct DOIs behind one title is not proof of a
                # duplicate record: it may be a dual publication (e.g. a joint
                # society guideline in two journals) or a preprint plus its
                # journal version. Flag it for review rather than merging.
                "confidence": "possible_dual_publication" if len(dois) >= 2 else "likely_duplicate",
                "dois": dois,
                "items": [
                    {
                        "key": records[i]["key"],
                        "title": records[i]["title"],
                        "date": records[i]["date"],
                        "doi": records[i]["doi"],
                    }
                    for i in members
                ],
            }
        )
    return groups


class WebClient:
    """Primary client for Zotero Web API — handles reads and writes.

    Reads use the Web API by default. If a LocalClient is provided,
    read-modify-write operations try the local API first (faster,
    no rate limits) before falling back to web reads.
    """

    def __init__(
        self,
        api_key: str,
        user_id: str,
        local_client: LocalClient | None = None,
    ) -> None:
        if not api_key or not user_id:
            raise ValueError(
                "ZOTERO_API_KEY and ZOTERO_USER_ID are required for write operations. "
                "Get your API key at https://www.zotero.org/settings/keys"
            )
        self._api_key = api_key
        self._user_id = user_id
        self._base = f"{WEB_BASE}/users/{user_id}"
        self._local = local_client
        self._web_client = httpx.Client(
            base_url=self._base,
            headers={"Zotero-API-Key": api_key, "Content-Type": "application/json"},
            timeout=TIMEOUT,
        )
        self._translate_client = httpx.Client(timeout=TIMEOUT)
        # DataCite and arXiv lookups; no mailto, neither service asks for one.
        self._arxiv_client = httpx.Client(headers={"User-Agent": _UA_PRODUCT}, timeout=TIMEOUT)
        self._pubmed_client = httpx.Client(
            base_url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils",
            timeout=TIMEOUT,
        )
        from zotero_mcp.config import get_config

        self._ncbi_api_key = get_config().ncbi_api_key
        # Set by the dedup helpers when a duplicate check fails transiently (ZOT-26).
        self._dedup_check_failed = False
        self._doi_lock = threading.Lock()
        self._doi_index: dict[str, dict] = {}
        self._doi_index_expires = 0.0
        self._recent_creates: dict[str, tuple[float, dict]] = {}
        # monotonic deadline from Zotero's `Backoff` header (ZOT-40); reads
        # sleep out any remaining window before hitting the API again.
        self._backoff_until = 0.0

    def close(self) -> None:
        """Close all pooled HTTP clients (ZOT-23).

        Idempotent: ``httpx.Client.close()`` is safe to call more than once.
        Called from an ``atexit`` handler in server.py for clean shutdown.
        """
        for client in (
            self._web_client,
            self._translate_client,
            self._arxiv_client,
            self._pubmed_client,
        ):
            try:
                client.close()
            except Exception:  # pragma: no cover — best-effort cleanup
                pass

    def __enter__(self) -> WebClient:
        return self

    def __exit__(self, *_) -> None:
        self.close()

    # -- Web API read methods (primary read path) --
    # All read GETs go through _read_get (ZOT-40): a Zotero 429 is retried with
    # Retry-After honored via _retry_request, and the separate Zotero `Backoff`
    # header (sent on 2xx when the server is overloaded) is tracked so the next
    # read waits out the window. Write paths do not consult the backoff state.

    def _read_get(
        self,
        path: str,
        *,
        params: dict | None = None,
        timeout: httpx.Timeout | object = httpx.USE_CLIENT_DEFAULT,
    ) -> httpx.Response:
        """GET a Zotero Web API path with 429 retry and Backoff honor (ZOT-40).

        Sleeps out any backoff window a previous response requested, issues the
        GET through ``_retry_request``, then records a new window if this
        response carries a ``Backoff`` header. The state is a single float;
        concurrent readers racing on it at worst sleep slightly long or short,
        so it is deliberately lock-free.
        """
        wait = self._backoff_until - time.monotonic()
        if wait > 0:
            time.sleep(min(wait, _MAX_BACKOFF_SLEEP))
        resp = _retry_request(lambda: self._web_client.get(path, params=params, timeout=timeout))
        backoff = _parse_retry_after(resp.headers.get("Backoff"), 0.0)
        if backoff > 0:
            self._backoff_until = time.monotonic() + min(backoff, _MAX_BACKOFF_SLEEP)
        return resp

    def search_items(
        self,
        query: str,
        limit: int = 25,
        item_type: str | None = None,
        tag: str | None = None,
        start: int = 0,
    ) -> list[dict]:
        """Search items via Web API. Excludes attachments and child notes.

        Args:
            query: Keyword search string.
            limit: Max results (1–100).
            item_type: Filter by Zotero item type, e.g. "journalArticle".
            tag: Filter by tag name (exact match).
            start: Zero-based result offset for pagination (default 0).

        Returns:
            List of item summary dicts.
        """
        from zotero_mcp.local_client import _format_summary

        params: dict = {"q": query, "limit": limit, "itemType": item_type or "-attachment"}
        if tag:
            params["tag"] = tag
        if start:
            params["start"] = start
        path = "/items" if item_type in {"attachment", "note"} else "/items/top"
        resp = self._read_get(path, params=params, timeout=SEARCH_TIMEOUT)
        resp.raise_for_status()
        return [_format_summary(item) for item in resp.json()]

    def items_with_doi(self, doi: str) -> list[dict]:
        """Find items by exact DOI, which Zotero's quick search does not match."""
        from zotero_mcp.local_client import _scan_for_doi

        return _scan_for_doi(self._top_items_page, doi)

    def get_item(self, item_key: str, fmt: str = "json") -> dict | str:
        """Get item metadata or BibTeX via Web API."""
        params = {}
        if fmt == "bibtex":
            params["format"] = "bibtex"
        resp = self._read_get(f"/items/{item_key}", params=params)
        resp.raise_for_status()
        if fmt == "bibtex":
            return resp.text
        data = resp.json()
        return data.get("data", data)

    def get_collections(self) -> list[dict]:
        """List all collections via Web API."""
        resp = self._read_get("/collections")
        resp.raise_for_status()
        return [
            {
                "key": c["data"]["key"],
                "name": c["data"]["name"],
                "parent_key": c["data"].get("parentCollection") or "",
                "num_items": c.get("meta", {}).get("numItems", 0),
            }
            for c in resp.json()
        ]

    def get_collection_items(
        self, collection_key: str, limit: int = 100, start: int = 0
    ) -> list[dict]:
        """Get items in a collection via Web API."""
        from zotero_mcp.local_client import _format_summary

        params: dict = {"limit": limit, "itemType": "-attachment"}
        if start:
            params["start"] = start
        resp = self._read_get(f"/collections/{collection_key}/items/top", params=params)
        resp.raise_for_status()
        return [_format_summary(item) for item in resp.json()]

    def get_children(self, parent_key: str, item_type: str | None = None) -> list[dict]:
        """Get child items via Web API."""
        params = {}
        if item_type:
            params["itemType"] = item_type
        resp = self._read_get(f"/items/{parent_key}/children", params=params or None)
        resp.raise_for_status()
        return [item.get("data", item) for item in resp.json()]

    def get_notes(self, parent_key: str) -> list[dict]:
        """Get child notes via Web API."""
        children = self.get_children(parent_key, item_type="note")
        return [
            {
                "key": data.get("key", ""),
                "note": data.get("note", ""),
                "tags": [t["tag"] for t in data.get("tags", [])],
                "dateModified": data.get("dateModified", ""),
            }
            for data in children
        ]

    def download_attachment(self, attachment_key: str) -> bytes:
        """Download an attachment file from Zotero cloud storage.

        Args:
            attachment_key: Zotero key of the attachment item.

        Returns:
            Raw file bytes.

        Raises:
            httpx.HTTPStatusError: If the download fails (404, 403, etc.).
        """
        resp = self._read_get(f"/items/{attachment_key}/file")
        resp.raise_for_status()
        return resp.content

    def _pubmed_get(self, path: str, params: dict) -> httpx.Response:
        """GET an NCBI eutils endpoint with the API key and 429 retry (ZOT-28).

        NCBI throttles anonymous callers to 3 req/s; an ``NCBI_API_KEY`` raises
        that to 10 and is injected here when configured. Routed through
        ``_retry_request`` so a 429 during bulk resolution is retried instead of
        producing sporadic failures.
        """
        merged = dict(params)
        if self._ncbi_api_key:
            merged["api_key"] = self._ncbi_api_key
        return _retry_request(lambda: self._pubmed_client.get(path, params=merged))

    def resolve_pmid_to_pmcid(self, pmid: str) -> str | None:
        """Convert a PubMed ID to a PubMed Central ID.

        Args:
            pmid: PubMed ID string (digits only).

        Returns:
            PMCID string (e.g. "PMC9046468"), or None if not in PMC.
        """
        try:
            resp = self._pubmed_get(
                "/esearch.fcgi",
                params={"db": "pmc", "term": f"{pmid}[pmid]", "retmode": "json"},
            )
            if resp.status_code == 200:
                ids = resp.json().get("esearchresult", {}).get("idlist", [])
                if ids:
                    return f"PMC{ids[0]}"
        except Exception as exc:
            logger.warning("PMID→PMCID lookup failed for %s: %s", pmid, exc)
        return None

    def check_crossref_updates(self, doi: str) -> dict:
        """Check CrossRef for retractions, corrections, and errata.

        Args:
            doi: DOI to check.

        Returns:
            Dict with has_retraction, retraction_doi, retraction_date,
            and corrections list.
        """
        result: dict = {
            "has_retraction": False,
            "retraction_doi": "",
            "retraction_date": "",
            "corrections": [],
        }

        try:
            resp = httpx.get(
                f"https://api.crossref.org/works/{doi}",
                headers={"User-Agent": _polite_user_agent()},
                timeout=TIMEOUT,
            )
            if resp.status_code != 200:
                return result
            work = resp.json().get("message", {})
        except Exception as exc:
            logger.warning("CrossRef update check failed for %s: %s", doi, exc)
            return result

        updates = work.get("update-to", [])
        for update in updates:
            update_type = update.get("type", "").lower()
            update_doi = update.get("DOI", "")
            date_parts = update.get("updated", {}).get("date-parts", [[]])
            date_str = "-".join(str(p) for p in date_parts[0]) if date_parts[0] else ""

            if update_type == "retraction":
                result["has_retraction"] = True
                result["retraction_doi"] = update_doi
                result["retraction_date"] = date_str
            else:
                result["corrections"].append(
                    {
                        "type": update_type,
                        "doi": update_doi,
                        "date": date_str,
                    }
                )

        return result

    def check_crossref_published(self, doi: str) -> dict:
        """Check CrossRef for a published journal version of a preprint.

        Reads the ``relation.is-preprint-of`` field, which publishers populate
        when a preprint DOI is linked to its final journal article.

        Args:
            doi: DOI to check (typically a bioRxiv/medRxiv DOI starting with 10.1101/ or 10.64898/).

        Returns:
            Dict with published_doi (str | None).
        """
        result: dict = {"published_doi": None}
        try:
            resp = httpx.get(
                f"https://api.crossref.org/works/{doi}",
                headers={"User-Agent": _polite_user_agent()},
                timeout=TIMEOUT,
            )
            if resp.status_code != 200:
                return result
            work = resp.json().get("message", {})
        except Exception as exc:
            logger.warning("CrossRef published-version check failed for %s: %s", doi, exc)
            return result

        for item in work.get("relation", {}).get("is-preprint-of", []):
            if item.get("id-type") == "doi" and item.get("id"):
                result["published_doi"] = item["id"]
                break

        return result

    # -- Read helpers for read-modify-write operations --

    def _read_item(self, item_key: str) -> dict:
        """Read item for read-modify-write: always via the Web API.

        This MUST NOT read from the local API. The returned ``version`` is sent
        back as ``If-Unmodified-Since-Version`` on the subsequent PATCH, and the
        local database carries its *own* version counter that is unrelated to the
        cloud library version (locally 0/1/2 while the cloud item sits at e.g.
        8724). Reading locally therefore made every read-modify-write operation
        fail with HTTP 412 whenever Zotero desktop was running — silently, since
        callers such as ``batch_organize`` only surface a failed-key count. The
        412 retry path re-reads through this same helper, so a local read made
        the retry fail identically instead of recovering.
        """
        # Web API read — see docstring; the local fast path is not valid here.
        result = self.get_item(item_key)
        if isinstance(result, str):
            raise RuntimeError(f"Expected dict for item {item_key}, got BibTeX string")
        return result

    def _library_by_doi(self) -> dict[str, dict]:
        """Map each DOI in the library to its record, rebuilt at most once a minute.

        Zotero's quick search does not match the DOI field, so finding a DOI
        means reading the records. The lock keeps parallel checks to one scan.
        """
        with self._doi_lock:
            if time.monotonic() >= self._doi_index_expires:
                records, _ = self._fetch_dedup_records(None, sys.maxsize)
                self._doi_index = {r["doi"]: r for r in reversed(records) if r["doi"]}
                self._doi_index_expires = time.monotonic() + _DOI_INDEX_SECONDS
            return self._doi_index

    def _remember_created(self, key: str, metadata: dict) -> None:
        """Let the DOI check see an item that desktop has not synced yet."""
        record = _dedup_record({**metadata, "key": key})
        if record["doi"]:
            expires = time.monotonic() + _RECENT_CREATE_SECONDS
            self._recent_creates[record["doi"]] = (expires, record)

    def _forget_dois(self, keys: set[str]) -> None:
        """Stop reporting trashed items as already in the library."""
        self._doi_index_expires = 0.0
        self._recent_creates = {
            doi: entry for doi, entry in self._recent_creates.items() if entry[1]["key"] not in keys
        }

    def _check_duplicate_doi(self, doi: str) -> dict | None:
        """Check if a DOI already exists in the library. Returns its record or None.

        On a transient check failure (timeout/429/network), sets
        ``self._dedup_check_failed`` so the caller can warn the user that the
        no-duplicate guarantee did not hold (ZOT-26), instead of silently
        creating a duplicate.
        """
        self._dedup_check_failed = False
        wanted = _normalize_doi(doi)
        if not wanted:
            return None
        expires, record = self._recent_creates.get(wanted, (0.0, None))
        if record and time.monotonic() < expires:
            return record
        try:
            return self._library_by_doi().get(wanted)
        except Exception as exc:
            logger.warning("Duplicate DOI check failed for %s: %s", doi, exc)
            self._dedup_check_failed = True
        return None

    def _check_duplicate_title(self, title: str, threshold: float = 0.90) -> dict | None:
        """Check if a similar title already exists in the library.

        Normalizes both titles (lowercase, strip punctuation) and uses
        SequenceMatcher for fuzzy comparison.

        Args:
            title: Title to check against library.
            threshold: Minimum similarity ratio (0-1) to consider a match.

        Returns:
            Item summary dict with added 'similarity' field, or None.
        """
        import re as _re
        from difflib import SequenceMatcher

        def _normalize(t: str) -> str:
            t = t.lower().strip()
            t = _re.sub(r"[^\w\s]", "", t)
            t = _re.sub(r"\s+", " ", t)
            return t

        self._dedup_check_failed = False
        normalized = _normalize(title)
        if not normalized:
            return None

        # Search using first few significant words
        search_words = normalized.split()[:4]
        search_query = " ".join(search_words)

        try:
            if self._local:
                results = self._local.search_items(search_query, limit=20)
            else:
                results = self.search_items(search_query, limit=20)
        except Exception as exc:
            logger.warning("Duplicate title check failed for %r: %s", title[:60], exc)
            self._dedup_check_failed = True
            return None

        for item in results:
            existing_normalized = _normalize(item.get("title", ""))
            ratio = SequenceMatcher(None, normalized, existing_normalized).ratio()
            if ratio >= threshold:
                item["similarity"] = round(ratio, 3)
                item["match_type"] = "title_similarity"
                return item

        return None

    def _top_items_page(
        self, collection_key: str | None, start: int, limit: int
    ) -> tuple[list[dict], int | None]:
        """One page of top-level, non-attachment items via the Web API.

        ``/items/top`` drops child attachments and notes server-side, and
        ``itemType=-attachment`` drops standalone attachments (the API honors
        only a single negated type, so notes are filtered by the caller).
        Trashed items are excluded by default on these endpoints.

        Returns:
            (raw item list, ``Total-Results`` header value or None).
        """
        path = f"/collections/{collection_key}/items/top" if collection_key else "/items/top"
        params = {"limit": limit, "start": start, "itemType": "-attachment", "format": "json"}
        resp = self._read_get(path, params=params, timeout=SEARCH_TIMEOUT)
        resp.raise_for_status()
        total = resp.headers.get("Total-Results", "")
        return resp.json(), int(total) if total.isdigit() else None

    def _fetch_dedup_records(
        self, collection_key: str | None, max_items: int
    ) -> tuple[list[dict], dict]:
        """Page through top-level items until ``max_items`` parent records.

        ``max_items`` bounds *bibliographic* records, not raw API rows, so
        attachments and notes can no longer consume the scan budget. Uses the
        local desktop API when available (no rate limits) and restarts on the
        Web API if any local page fails.

        Returns:
            (records from ``_dedup_record``, coverage dict with
            ``scanned_items``, ``total_available``, ``truncated``, ``source``).
        """
        sources: list[tuple[str, Callable]] = []
        if self._local is not None:
            sources.append(("local", self._local.top_items_page))
        sources.append(("web", self._top_items_page))

        for name, fetch_page in sources:
            records: list[dict] = []
            total: int | None = None
            truncated = False
            start = 0
            try:
                while True:
                    page, page_total = fetch_page(collection_key, start, _DEDUP_PAGE_SIZE)
                    if page_total is not None:
                        total = page_total
                    for raw in page:
                        data = raw.get("data", raw) if isinstance(raw, dict) else {}
                        if (data.get("itemType") or "") in _NON_BIBLIOGRAPHIC_TYPES:
                            continue
                        if data.get("deleted") or data.get("parentItem"):
                            continue
                        if len(records) >= max_items:
                            truncated = True
                            break
                        records.append(_dedup_record(data))
                    start += len(page)
                    if truncated or not page:
                        break
                    # Trust Total-Results when present (a server may cap pages
                    # below the requested size); otherwise a short page ends it.
                    if total is not None:
                        if start >= total:
                            break
                    elif len(page) < _DEDUP_PAGE_SIZE:
                        break
            except (RuntimeError, httpx.HTTPError) as exc:
                if name == "web":
                    raise
                logger.debug("find_duplicates: local scan failed (%s); using Web API", exc)
                continue
            return records, {
                "scanned_items": len(records),
                "total_available": total,
                "truncated": truncated,
                "source": name,
            }
        raise AssertionError("unreachable: the web source either returns or raises")

    def find_duplicates(
        self,
        collection_key: str | None = None,
        limit: int = 5000,
        title_threshold: float = 0.85,
    ) -> dict:
        """Scan the library (or one collection) for duplicate parent items.

        Phase 1 groups records by normalized DOI (case-insensitive, resolver
        prefixes stripped). Phase 2 clusters every parent record, DOI-bearing
        ones included, by normalized title similarity. A title cluster whose
        members carry two or more distinct DOIs is flagged
        ``confidence: possible_dual_publication`` rather than reported as a
        certain duplicate.

        History (2026-10-01): the previous version fetched ``limit`` raw rows
        in a single request (the API serves at most 100), let attachments
        consume that budget before filtering them out, and ran title matching
        only on DOI-less items. On a 1,474-item library with 1,636 attachments
        it returned 0 groups while a known same-DOI pair was live.

        Args:
            collection_key: Optional collection to scope the scan.
            limit: Max parent (bibliographic) records to scan.
            title_threshold: Similarity ratio for title matching (0-1).

        Returns:
            Dict with duplicate_groups, total_groups, total_duplicate_items,
            possible_dual_publication_groups, and scan coverage
            (scanned_items, total_available, truncated, source).
        """
        records, coverage = self._fetch_dedup_records(collection_key, limit)

        groups: list[dict] = []

        # Phase 1: exact (normalized) DOI
        doi_map: dict[str, list[dict]] = {}
        for rec in records:
            if rec["doi"]:
                doi_map.setdefault(rec["doi"], []).append(rec)
        for doi, group_items in doi_map.items():
            if len(group_items) >= 2:
                groups.append(
                    {
                        "match_type": "doi",
                        "doi": doi,
                        "confidence": "duplicate",
                        "items": [
                            {"key": r["key"], "title": r["title"], "date": r["date"]}
                            for r in group_items
                        ],
                    }
                )

        # Phase 2: title similarity across all parent records
        title_groups = _cluster_by_title(records, title_threshold)
        groups.extend(title_groups)

        return {
            "duplicate_groups": groups,
            "total_groups": len(groups),
            "total_duplicate_items": sum(len(g["items"]) for g in groups),
            "possible_dual_publication_groups": sum(
                1 for g in title_groups if g["confidence"] == "possible_dual_publication"
            ),
            **coverage,
        }

    def _extract_created_key(self, result: dict) -> str:
        """Extract item key from a Zotero Web API creation response."""
        successful = result.get("successful", result.get("success", {}))
        if not successful:
            raise RuntimeError(f"Failed to create item: {result.get('failed', result)}")
        val = list(successful.values())[0]
        if isinstance(val, dict):
            return val.get("key", val.get("data", {}).get("key", ""))
        return str(val)

    def _apply_collections_and_tags(
        self, metadata: dict, collection_keys: list[str] | None, tags: list[str] | None
    ) -> None:
        """Apply optional collections and tags to item metadata in place."""
        if collection_keys:
            metadata["collections"] = collection_keys
        if tags:
            existing_tags = metadata.get("tags", [])
            for t in tags:
                existing_tags.append({"tag": t})
            metadata["tags"] = existing_tags

    def create_item_from_identifier(
        self,
        identifier: str,
        collection_keys: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        """Resolve identifier via translation server, create item via Web API.

        Checks for duplicate DOI before creating. If found, returns existing
        item with duplicate=True flag.

        Args:
            identifier: PMID, DOI, or PubMed URL.
            collection_keys: Optional collection keys to assign.
            tags: Optional tag strings to add.

        Returns:
            Dict with "key", "title", and optionally "duplicate": True.

        Raises:
            RuntimeError: If translation server or Web API fails.
        """
        metadata = self._resolve_identifier(identifier)

        # Check for duplicate by DOI
        doi = metadata.get("DOI", "")
        existing = self._check_duplicate_doi(doi)
        if existing:
            return {
                "key": existing["key"],
                "title": existing["title"],
                "duplicate": True,
                "message": f"Item already exists in library with DOI {doi}",
            }

        self._apply_collections_and_tags(metadata, collection_keys, tags)

        # Create item via Web API
        resp = _retry_request(lambda: self._web_client.post("/items", json=[metadata]))
        resp.raise_for_status()

        key = self._extract_created_key(resp.json())
        self._remember_created(key, metadata)
        logger.info("Created item %s from identifier %s", key, identifier)
        return self._with_dedup_warning(
            {
                "key": key,
                "title": metadata.get("title", ""),
                "DOI": metadata.get("DOI", ""),
                "date": metadata.get("date", ""),
                "note": "Item created on Zotero web. Sync Zotero desktop to see it locally.",
            }
        )

    def _with_dedup_warning(self, result: dict) -> dict:
        """Annotate a creation result if the duplicate check failed (ZOT-26).

        When the pre-create dedup search errored transiently, the "no duplicate"
        conclusion is not trustworthy. Surfacing this lets the caller/user know
        the item may already exist rather than assuming a clean create.
        """
        if self._dedup_check_failed:
            result = {
                **result,
                "dedup_check_failed": True,
                "dedup_warning": (
                    "Could not verify the item is not a duplicate (the duplicate "
                    "check failed transiently). It may already exist in the library."
                ),
            }
        return result

    def _resolve_identifier(self, identifier: str) -> dict:
        """Resolve PMID/DOI/URL to Zotero item metadata.

        An arXiv identifier goes to DataCite first: arXiv registers its DOIs
        there, so CrossRef never has them. Everything else tries, in order,
        the Zotero translation server, PubMed efetch, and CrossRef. Each
        fallback handles different identifier types and produces
        progressively less rich metadata.

        Whichever source answers first, a sparse result is backfilled from at
        most one further source (see :meth:`_enrich_metadata`), and the merged
        result is normalized via :func:`_normalize_metadata`.
        """
        arxiv_id = _parse_arxiv_id(identifier)
        if arxiv_id:
            metadata = self._resolve_via_arxiv(arxiv_id)
            if metadata:
                return _normalize_metadata(metadata)
            identifier = f"10.48550/arXiv.{arxiv_id}"

        # Try Zotero translation server first (handles everything)
        try:
            resp = self._translate_client.post(
                TRANSLATE_URL,
                content=identifier,
                headers={"Content-Type": "text/plain"},
            )
            resp.raise_for_status()
            items = resp.json()
            if items and len(items) > 0:
                return self._finalize_metadata(items[0], identifier, "translate")
        except (httpx.ConnectError, httpx.HTTPStatusError):
            logger.info("Translation server unavailable, trying fallbacks")
        except Exception:
            logger.info("Translation server error, trying fallbacks")

        # Fallback 1: PubMed efetch (biomedical content, includes preprints)
        metadata = self._resolve_via_pubmed(identifier)
        if metadata:
            return self._finalize_metadata(metadata, identifier, "pubmed")

        # Fallback 2: CrossRef (all DOI-registered content — books, CS, etc.)
        metadata = self._resolve_via_crossref(identifier)
        if metadata:
            return self._finalize_metadata(metadata, identifier, "crossref")

        raise RuntimeError(
            f"No metadata found for identifier '{identifier}'. "
            f"The Zotero translation server may be down. "
            f"Try adding the item manually in Zotero."
        )

    #: Sources consulted for enrichment, in the same order as the resolver chain.
    _ENRICHMENT_CHAIN = ("translate", "pubmed", "crossref")

    def _finalize_metadata(self, metadata: dict, identifier: str, source: str) -> dict:
        """Enrich a resolved result from one further source, then normalize it.

        Args:
            metadata: The metadata dict the winning source produced.
            identifier: The identifier being resolved (for the enrichment query).
            source: Name of the winning source ("translate"/"pubmed"/"crossref").

        Returns:
            The (possibly enriched) metadata dict, normalized in place.
        """
        if self._needs_enrichment(metadata):
            self._enrich_metadata(metadata, identifier, source)
        return _normalize_metadata(metadata)

    @staticmethod
    def _needs_enrichment(metadata: dict) -> bool:
        """Check whether a resolved result is sparse enough to warrant a second source."""
        date = str(metadata.get("date") or "")
        if "-" not in date:  # missing entirely, or year-only
            return True
        if metadata.get("itemType") == "preprint":
            return not metadata.get("repository")
        if not metadata.get("publicationTitle"):
            return True
        return not all(metadata.get(field) for field in ("volume", "issue", "pages"))

    def _enrich_metadata(self, metadata: dict, identifier: str, source: str) -> None:
        """Backfill missing fields from at most one further resolution source.

        Only fields that are absent (or, for ``date``, strictly less complete)
        are filled — a populated field is never overwritten. Bounded to a single
        extra lookup per create so one resolution cannot fan out, and any
        network failure here leaves the original metadata untouched.
        """
        try:
            index = self._ENRICHMENT_CHAIN.index(source)
        except ValueError:  # pragma: no cover - defensive
            return
        next_sources = self._ENRICHMENT_CHAIN[index + 1 :]
        if not next_sources:
            return

        resolver = {
            "pubmed": self._resolve_via_pubmed,
            "crossref": self._resolve_via_crossref,
        }.get(next_sources[0])
        if resolver is None:  # pragma: no cover - defensive
            return

        try:
            extra = resolver(identifier)
        except Exception as exc:  # enrichment is best-effort — never fail the create
            logger.info("Enrichment via %s failed for %s: %s", next_sources[0], identifier, exc)
            return
        if not extra:
            return

        filled = self._merge_metadata(metadata, extra)
        if filled:
            logger.info(
                "Enriched %s metadata from %s: %s",
                source,
                next_sources[0],
                ", ".join(sorted(filled)),
            )

    @staticmethod
    def _merge_metadata(metadata: dict, extra: dict) -> list[str]:
        """Fill missing/less-complete fields of metadata from extra, in place.

        Returns:
            The names of the fields that were filled.
        """
        item_type = metadata.get("itemType")
        if item_type == "preprint":
            skip = _PREPRINT_INCOMPATIBLE_FIELDS
        elif item_type == "journalArticle":
            skip = frozenset()
        else:
            skip = _JOURNAL_ONLY_FIELDS
        filled: list[str] = []
        for field in _ENRICHABLE_FIELDS:
            value = extra.get(field)
            if not value or field in skip:
                continue
            current = metadata.get(field)
            if field == "date":
                # A date is "less complete" when it carries fewer components.
                if str(value).count("-") > str(current or "").count("-"):
                    metadata[field] = value
                    filled.append(field)
                continue
            if not current:
                metadata[field] = value
                filled.append(field)
        return filled

    def _resolve_via_arxiv(self, arxiv_id: str) -> dict | None:
        """Resolve an arXiv ID to preprint metadata.

        DataCite answers first because its records split family and given names.
        arXiv's own API covers papers too new to have a DataCite record.

        Args:
            arxiv_id: Versionless arXiv ID, e.g. ``2504.05278``.

        Returns:
            Zotero preprint metadata, or None if neither service knows the ID.
        """
        doi = f"10.48550/arXiv.{arxiv_id}"
        for source, url, params, parse in (
            ("DataCite", f"{DATACITE_URL}/{doi}", None, self._parse_datacite_arxiv),
            ("arXiv", ARXIV_API_URL, {"id_list": arxiv_id}, self._parse_arxiv_feed),
        ):
            try:
                resp = _retry_request(
                    lambda u=url, p=params: self._arxiv_client.get(u, params=p), max_attempts=2
                )
                resp.raise_for_status()
                found = parse(resp)
            except Exception as exc:
                logger.warning("%s lookup failed for arXiv %s: %s", source, arxiv_id, exc)
                continue
            if found and found["title"]:
                return {
                    "itemType": "preprint",
                    **{k: v for k, v in found.items() if v},
                    "DOI": doi,
                    "url": f"https://arxiv.org/abs/{arxiv_id}",
                    "repository": "arXiv",
                    "archiveID": f"arXiv:{arxiv_id}",
                }
        return None

    @staticmethod
    def _parse_datacite_arxiv(resp: httpx.Response) -> dict:
        """Extract title, creators, abstract, and v1 date from a DataCite record."""
        record = resp.json()["data"]["attributes"]
        creators = []
        for creator in record.get("creators") or []:
            if creator.get("familyName"):
                creators.append(
                    {
                        "creatorType": "author",
                        "firstName": creator.get("givenName") or "",
                        "lastName": creator["familyName"],
                    }
                )
            elif creator.get("name"):
                creators.append({"creatorType": "author", "name": creator["name"]})
        submitted = [
            d["date"] for d in record.get("dates") or [] if d.get("dateType") == "Submitted"
        ]
        abstract = next(
            (
                d.get("description") or ""
                for d in record.get("descriptions") or []
                if d.get("descriptionType") == "Abstract"
            ),
            "",
        )
        titles = record.get("titles") or [{}]
        return {
            "title": " ".join((titles[0].get("title") or "").split()),
            "creators": creators,
            "abstractNote": " ".join(abstract.split()),
            "date": min(submitted)[:10] if submitted else str(record.get("publicationYear") or ""),
        }

    @staticmethod
    def _parse_arxiv_feed(resp: httpx.Response) -> dict | None:
        """Extract title, creators, abstract, and v1 date from an arXiv API feed."""
        ns = {"a": "http://www.w3.org/2005/Atom"}
        entry = ElementTree.fromstring(resp.text).find("a:entry", ns)
        # An unknown ID comes back as HTTP 200 with an "Error" entry.
        if entry is None or "/api/errors" in entry.findtext("a:id", "", ns):
            return None
        return {
            "title": " ".join(entry.findtext("a:title", "", ns).split()),
            "creators": [
                _split_name(name.text) for name in entry.findall("a:author/a:name", ns) if name.text
            ],
            "abstractNote": " ".join(entry.findtext("a:summary", "", ns).split()),
            "date": entry.findtext("a:published", "", ns)[:10],
        }

    def _resolve_via_pubmed(self, identifier: str) -> dict | None:
        """Resolve PMID or DOI via PubMed efetch XML.

        Uses efetch instead of esummary to get abstracts and publication
        types. Maps PubMed publication types to Zotero item types
        (e.g. preprints, conference papers).

        Returns:
            Zotero-compatible item metadata dict with abstractNote, or None.
        """
        pmid = None
        identifier = identifier.strip()

        if re.match(r"^\d+$", identifier):
            pmid = identifier
        elif "pubmed" in identifier.lower() or "ncbi.nlm.nih.gov" in identifier.lower():
            match = re.search(r"(\d{6,})", identifier)
            if match:
                pmid = match.group(1)
        elif identifier.startswith("10.") or "doi.org" in identifier:
            doi = identifier.replace("https://doi.org/", "").replace("http://doi.org/", "")
            try:
                search_resp = self._pubmed_get(
                    "/esearch.fcgi",
                    params={"db": "pubmed", "term": f"{doi}[doi]", "retmode": "json"},
                )
                search_resp.raise_for_status()
                ids = search_resp.json().get("esearchresult", {}).get("idlist", [])
                if ids:
                    pmid = ids[0]
            except Exception:
                return None

        if not pmid:
            return None

        try:
            resp = self._pubmed_get(
                "/efetch.fcgi",
                params={"db": "pubmed", "id": pmid, "rettype": "xml", "retmode": "xml"},
            )
            resp.raise_for_status()
            return self._parse_pubmed_xml(resp.text, pmid)
        except Exception as exc:
            logger.warning("PubMed efetch failed for PMID %s: %s", pmid, exc)
            return None

    @staticmethod
    def _parse_pubmed_xml(xml_text: str, pmid: str) -> dict | None:
        """Parse PubMed efetch XML into Zotero-compatible metadata.

        Args:
            xml_text: Raw XML from efetch.
            pmid: The PubMed ID. Stored, with the PMCID, in the native fields
                of a journalArticle and in Extra for every other item type.

        Returns:
            Zotero item dict with abstractNote, or None on parse failure.
        """
        try:
            root = ElementTree.fromstring(xml_text)
        except ElementTree.ParseError:
            return None

        article = root.find(".//PubmedArticle")
        if article is None:
            return None

        medline = article.find("MedlineCitation")
        if medline is None:
            return None

        art = medline.find("Article")
        if art is None:
            return None

        # Title — itertext() captures text inside nested tags (e.g. <i>, <sub>)
        title_el = art.find("ArticleTitle")
        title = "".join(title_el.itertext()).rstrip(".") if title_el is not None else ""

        # Abstract — concatenate all AbstractText elements (handles
        # structured abstracts with labeled sections like BACKGROUND, METHODS)
        abstract_parts: list[str] = []
        abstract_el = art.find("Abstract")
        if abstract_el is not None:
            for at in abstract_el.findall("AbstractText"):
                label = at.get("Label", "")
                text = "".join(at.itertext()).strip()
                if label and text:
                    abstract_parts.append(f"{label}: {text}")
                elif text:
                    abstract_parts.append(text)
        abstract = "\n".join(abstract_parts)

        # Authors
        creators: list[dict] = []
        author_list = art.find("AuthorList")
        if author_list is not None:
            for author in author_list.findall("Author"):
                last = author.findtext("LastName", "")
                first = author.findtext("ForeName", "")
                group_el = author.find("CollectiveName")
                if last:
                    creators.append({"creatorType": "author", "lastName": last, "firstName": first})
                elif group_el is not None:
                    group = " ".join("".join(group_el.itertext()).split()).rstrip(".")
                    if group:
                        creators.append({"creatorType": "author", "name": group})

        # Journal
        journal_el = art.find("Journal")
        journal_title = ""
        volume = ""
        issue = ""
        date = ""
        issn = ""
        if journal_el is not None:
            journal_title = _normalize_publication_title(journal_el.findtext("Title", ""))
            ji = journal_el.find("JournalIssue")
            if ji is not None:
                volume = ji.findtext("Volume", "")
                issue = ji.findtext("Issue", "")
                pub_date = ji.find("PubDate")
                if pub_date is not None:
                    year = pub_date.findtext("Year", "")
                    if year:
                        month = _normalize_month(pub_date.findtext("Month", ""))
                        day = pub_date.findtext("Day", "")
                        if day.isdigit():
                            day = f"{int(day):02d}"
                        date = "-".join(p for p in [year, month, day] if p)
                    else:
                        # Irregular publication dates carry no Year/Month —
                        # PubMed emits free text like "2015 Jan-Feb" instead.
                        date = _parse_medline_date(pub_date.findtext("MedlineDate", ""))
            issn_el = journal_el.find("ISSN")
            if issn_el is not None:
                issn = issn_el.text or ""

        pages = art.findtext("Pagination/MedlinePgn", "")

        # NLM abbreviation, without periods ("Clin Gastroenterol Hepatol")
        abbreviation = medline.findtext("MedlineJournalInfo/MedlineTA", "") or art.findtext(
            "Journal/ISOAbbreviation", ""
        ).replace(".", "")

        # The article's own IDs. A deeper search would also match the IDs of
        # the papers in its ReferenceList.
        ids = {
            aid.get("IdType"): (aid.text or "").strip()
            for aid in article.findall("PubmedData/ArticleIdList/ArticleId")
        }
        doi = ids.get("doi", "")
        pmcid = ids.get("pmc", "")

        # Publication types -> Zotero item type
        item_type = "journalArticle"
        pub_types: list[str] = []
        pub_type_list = art.find("PublicationTypeList")
        if pub_type_list is not None:
            pub_types = [(pt.text or "").lower() for pt in pub_type_list.findall("PublicationType")]
        if "preprint" in pub_types:
            item_type = "preprint"
        elif any("congress" in pt for pt in pub_types):
            item_type = "conferencePaper"

        result: dict = {
            "itemType": item_type,
            "title": title,
            "creators": creators,
            "date": date,
            "DOI": doi,
            "publicationTitle": journal_title,
            "volume": volume,
            "issue": issue,
            "pages": pages,
            "ISSN": issn,
        }
        if item_type == "journalArticle":
            native = {"PMID": pmid, "PMCID": pmcid, "journalAbbreviation": abbreviation}
            result.update({field: value for field, value in native.items() if value})
        else:
            result["extra"] = f"PMID: {pmid}" + (f"\nPMCID: {pmcid}" if pmcid else "")
        if abstract:
            result["abstractNote"] = abstract

        return result

    def _resolve_via_crossref(self, identifier: str) -> dict | None:
        """Resolve a DOI via CrossRef API.

        Covers all DOI-registered content: journal articles, book chapters,
        conference papers, preprints (arXiv, SSRN), datasets, etc.

        Returns:
            Zotero-compatible item metadata dict, or None.
        """
        identifier = identifier.strip()
        doi = ""
        if identifier.startswith("10."):
            doi = identifier
        elif "doi.org/" in identifier:
            doi = re.sub(r"^https?://doi\.org/", "", identifier)

        if not doi:
            return None

        try:
            resp = httpx.get(
                f"https://api.crossref.org/works/{doi}",
                headers={"User-Agent": _polite_user_agent()},
                timeout=TIMEOUT,
            )
            if resp.status_code != 200:
                return None
            work = resp.json().get("message", {})
            if not work:
                return None
            return self._parse_crossref_work(work, doi)
        except Exception as exc:
            logger.warning("CrossRef resolve failed for %s: %s", identifier, exc)
            return None

    @staticmethod
    def _parse_crossref_work(work: dict, doi: str) -> dict | None:
        """Parse a CrossRef work object into Zotero-compatible metadata.

        Args:
            work: The "message" dict from CrossRef API response.
            doi: The DOI string.

        Returns:
            Zotero item dict, or None if essential fields are missing.
        """
        crossref_type_map: dict[str, str] = {
            "journal-article": "journalArticle",
            "book-chapter": "bookSection",
            "book": "book",
            "proceedings-article": "conferencePaper",
            "posted-content": "preprint",
            "report": "report",
            "dataset": "document",
            "monograph": "book",
            "edited-book": "book",
            "reference-book": "book",
            "dissertation": "thesis",
        }

        cr_type = work.get("type", "")
        item_type = crossref_type_map.get(cr_type, "journalArticle")

        titles = work.get("title", [])
        title = titles[0] if titles else ""
        if not title:
            return None

        creators: list[dict] = []
        for author in work.get("author", []):
            last = author.get("family", "")
            first = author.get("given", "")
            if last:
                creators.append({"creatorType": "author", "lastName": last, "firstName": first})
            elif author.get("name"):  # a group author
                creators.append({"creatorType": "author", "name": author["name"]})

        # Date -- pick the most complete of issued/published-print/
        # published-online/created rather than the first one that exists
        date = _best_crossref_date(work)

        container = work.get("container-title", [])
        publication_title = _normalize_publication_title(container[0]) if container else ""

        # Abstract (CrossRef provides HTML, strip tags for plain text)
        abstract_html = work.get("abstract", "")
        abstract = re.sub(r"<[^>]+>", "", abstract_html).strip() if abstract_html else ""

        volume = work.get("volume", "")
        issue = work.get("issue", "")
        pages = work.get("page", "")
        publisher = work.get("publisher", "")
        issn_list = work.get("ISSN", [])
        issn = issn_list[0] if issn_list else ""
        isbn_list = work.get("ISBN", [])
        isbn = isbn_list[0] if isbn_list else ""

        result: dict = {
            "itemType": item_type,
            "title": title,
            "creators": creators,
            "date": date,
            "DOI": doi,
        }

        if item_type == "preprint":
            # CrossRef records the server in `institution`; `group-title` is the
            # subject collection ("Gastroenterology") and must not be used here.
            repository = _infer_repository(doi=doi, url=work.get("URL", "") or "", work=work)
            if repository:
                result["repository"] = repository

        if publication_title:
            if item_type == "bookSection":
                # A chapter in a series lists the series first, then the book:
                # ["Lecture Notes in Computer Science", "MICCAI 2023"].
                result["bookTitle"] = _normalize_publication_title(container[-1])
                if len(container) > 1:
                    result["series"] = publication_title
            elif item_type == "conferencePaper":
                result["proceedingsTitle"] = publication_title
            else:
                result["publicationTitle"] = publication_title
        if volume:
            result["volume"] = volume
        if issue:
            result["issue"] = issue
        if pages:
            result["pages"] = pages
        if publisher:
            result["publisher"] = publisher
        if issn:
            result["ISSN"] = issn
        if isbn:
            result["ISBN"] = isbn
        if abstract:
            result["abstractNote"] = abstract

        return result

    def create_item_from_url(
        self,
        url: str,
        title: str | None = None,
        collection_keys: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        """Create a Zotero item from a URL.

        An arXiv link is resolved directly. Otherwise tries Zotero's translation
        server /web endpoint to scrape metadata, then identifier resolution if
        a DOI can be extracted from the URL, then a basic webpage item.

        Args:
            url: Web URL (FDA page, preprint, dataset documentation, etc.).
            title: Optional title override. Used in fallback if scraping fails.
            collection_keys: Optional collection keys to assign.
            tags: Optional tag strings to add.

        Returns:
            Dict with "key" and "title". A bare webpage item also carries
            ``metadata_resolved: False`` and a warning.

        Raises:
            RuntimeError: If the URL names a paper (it contains a DOI or arXiv
                ID) but no metadata was found and no title was given. A webpage
                item titled with the URL would look like a successful save.
        """
        from datetime import date

        _validate_url(url)
        # Reset so a prior call's transient dedup failure can't leak into this
        # result on the DOI-less webpage-stub path that runs no dedup check
        # (the pooled client is process-wide) (ZOT-26 review).
        self._dedup_check_failed = False

        arxiv_id = _parse_arxiv_id(url)
        metadata = self._resolve_via_arxiv(arxiv_id) if arxiv_id else None

        # Try translation server /web endpoint (scrapes the page)
        if not metadata:
            try:
                resp = self._translate_client.post(
                    TRANSLATE_WEB_URL,
                    content=url,
                    headers={"Content-Type": "text/plain"},
                )
                resp.raise_for_status()
                items = resp.json()
                if items and len(items) > 0:
                    metadata = items[0]
            except Exception as exc:
                logger.warning("Translation server /web failed for %s: %s", url, exc)

        # Fallback: try to extract a DOI from the URL and resolve it
        extracted_doi = ""
        if not metadata:
            extracted_doi = self._extract_doi_from_url(url)
            if extracted_doi:
                try:
                    metadata = self._resolve_via_pubmed(extracted_doi)
                    if not metadata:
                        metadata = self._resolve_via_crossref(extracted_doi)
                except Exception:
                    pass

        # Final fallback: bare webpage item
        resolved = bool(metadata)
        if not metadata:
            if extracted_doi and not title:
                raise RuntimeError(
                    f"No metadata found for {extracted_doi} (from {url}). Nothing was "
                    "saved. Retry later, or use create_item_manual with the paper's details."
                )
            metadata = {
                "itemType": "webpage",
                "title": title or url,
                "url": url,
                "accessDate": date.today().isoformat(),
                "websiteTitle": "",
            }

        # Ensure the URL is preserved before normalizing — a preprint's
        # repository is inferred from its DOI or host (ZOT-44).
        if not metadata.get("url"):
            metadata["url"] = url
        _normalize_metadata(metadata)

        # Override title if provided
        if title:
            metadata["title"] = title

        # Check for duplicate by DOI
        doi = metadata.get("DOI", "")
        if doi:
            existing = self._check_duplicate_doi(doi)
            if existing:
                return {
                    "key": existing["key"],
                    "title": existing["title"],
                    "duplicate": True,
                    "match_type": "doi",
                    "message": f"Item already exists in library with DOI {doi}",
                }

        self._apply_collections_and_tags(metadata, collection_keys, tags)

        resp = _retry_request(lambda: self._web_client.post("/items", json=[metadata]))
        resp.raise_for_status()

        key = self._extract_created_key(resp.json())
        self._remember_created(key, metadata)
        logger.info("Created item %s from URL %s", key, url)
        result = {
            "key": key,
            "title": metadata.get("title", ""),
            "item_type": metadata.get("itemType", "webpage"),
            "note": "Item created on Zotero web. Sync Zotero desktop to see it locally.",
        }
        if not resolved:
            result["metadata_resolved"] = False
            result["warning"] = (
                "No metadata was found for this URL. The item is a bare webpage "
                "entry with no authors or date; complete it with update_item."
            )
        return self._with_dedup_warning(result)

    @staticmethod
    def _extract_doi_from_url(url: str) -> str:
        """Extract a DOI from common URL patterns.

        Handles doi.org, arxiv.org, biorxiv.org, medrxiv.org, and
        other sites that embed DOIs in their URLs.

        Args:
            url: A web URL.

        Returns:
            DOI string, or empty string if none found.
        """
        # doi.org direct links
        match = re.search(r"doi\.org/(10\.\d{4,}/[^\s?#]+)", url)
        if match:
            return match.group(1)

        # arXiv abstract, PDF, and HTML pages -> arXiv DOI
        arxiv_id = _parse_arxiv_id(url)
        if arxiv_id:
            return f"10.48550/arXiv.{arxiv_id}"

        # bioRxiv / medRxiv
        match = re.search(r"(?:bio|med)rxiv\.org/content/(10\.1101/[^\s?#/]+)", url)
        if match:
            return match.group(1)

        return ""

    def create_item_manual(
        self,
        item_type: str,
        title: str,
        creators: list[dict] | None = None,
        date: str = "",
        url: str = "",
        doi: str = "",
        publication_title: str = "",
        volume: str = "",
        issue: str = "",
        pages: str = "",
        publisher: str = "",
        abstract: str = "",
        extra: str = "",
        collection_keys: list[str] | None = None,
        tags: list[str] | None = None,
        repository: str = "",
        archive_id: str = "",
    ) -> dict:
        """Create a Zotero item with manually provided metadata.

        Use when no identifier or URL can resolve the item automatically.
        Claude can populate fields from context (web search, chat, etc.).

        Args:
            item_type: Zotero item type (journalArticle, report, webpage,
                       document, statute, hearing, etc.).
            title: Item title.
            creators: List of {"creatorType": "author", "firstName": "J", "lastName": "Doe"}.
            date: Publication date (e.g. "2024", "2024-03-15", "March 2024").
            url: URL if applicable.
            doi: DOI if known.
            publication_title: Journal name, report series, etc.
            volume: Volume number.
            issue: Issue number.
            pages: Page range.
            publisher: Publisher or issuing organization. Stored under the
                item type's own field, e.g. institution on a report and
                university on a thesis.
            abstract: Abstract or summary.
            extra: Extra field (for PMID, document numbers, etc.).
            collection_keys: Optional collection keys to assign.
            tags: Optional tag strings to add.
            repository: Preprint server (preprint only). Inferred from the DOI
                or URL for known servers when omitted.
            archive_id: Preprint archive ID, e.g. "arXiv:2504.05278" (preprint
                only). Inferred for arXiv when omitted.

        Returns:
            Dict with "key" and "title".
        """
        self._dedup_check_failed = False  # avoid stale flag leak (ZOT-26 review)
        metadata: dict = {
            "itemType": item_type,
            "title": title,
            "creators": creators or [],
            "date": date,
        }

        # Add optional fields only if provided
        field_mapping = {
            "url": url,
            "DOI": doi,
            "publicationTitle": publication_title,
            "volume": volume,
            "issue": issue,
            "pages": pages,
            "publisher": publisher,
            "abstractNote": abstract,
            "extra": extra,
            "repository": repository,
            "archiveID": archive_id,
        }
        for zotero_field, value in field_mapping.items():
            if value:
                metadata[zotero_field] = value
        _map_publisher_field(metadata)
        if item_type == "preprint":
            _fill_preprint_fields(metadata)

        # Check for duplicates: DOI first, then title similarity
        if doi:
            existing = self._check_duplicate_doi(doi)
            if existing:
                return {
                    "key": existing["key"],
                    "title": existing["title"],
                    "duplicate": True,
                    "match_type": "doi",
                    "message": f"Item already exists in library with DOI {doi}",
                }

        if not doi and title:
            existing = self._check_duplicate_title(title)
            if existing:
                return {
                    "key": existing["key"],
                    "title": existing.get("title", ""),
                    "duplicate": True,
                    "match_type": existing.get("match_type", "title_similarity"),
                    "similarity": existing.get("similarity", 0),
                    "message": "Similar item already exists in library",
                }

        self._apply_collections_and_tags(metadata, collection_keys, tags)

        resp = _retry_request(lambda: self._web_client.post("/items", json=[metadata]))
        resp.raise_for_status()

        key = self._extract_created_key(resp.json())
        self._remember_created(key, metadata)
        return self._with_dedup_warning(
            {
                "key": key,
                "title": title,
                "item_type": item_type,
                "note": "Item created on Zotero web. Sync Zotero desktop to see it locally.",
            }
        )

    def create_note(
        self,
        parent_key: str,
        content: str,
        tags: list[str] | None = None,
    ) -> dict:
        """Create a note attached to a parent item.

        Args:
            parent_key: Zotero item key to attach the note to.
            content: Note content (HTML). Plain text is also accepted.
            tags: Optional tag strings to add to the note.

        Returns:
            Dict with "key" and "parent_key".
        """
        note_data: dict = {
            "itemType": "note",
            "parentItem": parent_key,
            "note": content,
            "tags": [{"tag": t} for t in (tags or [])],
        }

        resp = _retry_request(lambda: self._web_client.post("/items", json=[note_data]))
        resp.raise_for_status()

        key = self._extract_created_key(resp.json())
        logger.info("Created note %s on item %s", key, parent_key)
        return {
            "key": key,
            "parent_key": parent_key,
            "note": "Note created on Zotero web. Sync Zotero desktop to see it locally.",
        }

    def batch_organize(
        self,
        item_keys: list[str],
        tags: list[str] | None = None,
        collection_key: str | None = None,
    ) -> dict:
        """Add tags and/or collection to multiple items in one operation.

        Each item goes through ``_patch_item_rmw``: a Web API read (never
        the local desktop copy, whose version can lag the cloud by thousands),
        a merge of the new tags/collection, and a versioned PATCH that is
        re-read and retried once on HTTP 412.

        Args:
            item_keys: List of Zotero item keys to organize.
            tags: Tags to add to all items (merged with existing tags).
            collection_key: Optional collection to add all items to.

        Returns:
            Dict with counts, ``updated_keys``, ``skipped_keys`` (already in
            the desired state), ``failed_keys``, and ``errors`` mapping each
            failed key to the reason, so a caller can tell exactly which
            writes did not land and why.
        """
        from concurrent.futures import ThreadPoolExecutor

        def _build(item: dict) -> dict:
            patch: dict = {}
            if tags:
                existing_tags = item.get("tags", [])
                existing_tag_names = {t.get("tag", "") for t in existing_tags}
                new_tags = [{"tag": t} for t in tags if t not in existing_tag_names]
                if new_tags:
                    patch["tags"] = existing_tags + new_tags
            if collection_key:
                existing_collections = item.get("collections", [])
                if collection_key not in existing_collections:
                    patch["collections"] = existing_collections + [collection_key]
            return patch

        def _one(key: str) -> tuple[str, str, str]:
            try:
                outcome = self._patch_item_rmw(key, _build)
            except Exception as exc:
                logger.warning("batch_organize: %s failed: %s", key, exc)
                return key, "failed", _describe_write_error(exc)
            return key, outcome["status"], ""

        updated: list[str] = []
        skipped: list[str] = []
        failed: list[str] = []
        errors: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            # pool.map preserves input order in the reported key lists.
            for key, status, error in pool.map(_one, item_keys):
                if status == "updated":
                    updated.append(key)
                elif status == "unchanged":
                    skipped.append(key)
                else:
                    failed.append(key)
                    errors[key] = error

        return {
            "updated_count": len(updated),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "updated_keys": updated,
            "skipped_keys": skipped,
            "failed_keys": failed,
            "errors": errors,
        }

    def _patch_item_rmw(
        self,
        item_key: str,
        build_patch: Callable[[dict], dict],
        item: dict | None = None,
    ) -> dict:
        """Versioned read-modify-write of one item, with one retry on HTTP 412.

        The version sent as ``If-Unmodified-Since-Version`` always comes from
        a Web API read of the item (``_read_item``) or from a caller-supplied
        ``item`` that itself came from the Web API. On 412 the item is re-read
        from the Web API, the patch is rebuilt against the fresh state, and
        the PATCH is retried once. If the fresh state already satisfies the
        change, nothing is written.

        History: the local desktop API (ZOT-44) and the ``get_item`` tool's
        local-first read both return the desktop's last-synced version, seen
        on 2026-09-19 as 2015 against a cloud version of 11549, which the API
        rejects with 412.

        Args:
            item_key: Zotero item key.
            build_patch: Maps the current item data to the PATCH body; an
                empty dict means "already in the desired state".
            item: Optional pre-read Web API item data for the first attempt.

        Returns:
            Dict with ``status`` ("updated" or "unchanged"), ``version`` (the
            library version after the write, or the item version if
            unchanged), ``item`` (data the patch was built from), ``patch``,
            and ``attempts``.

        Raises:
            ItemVersionConflictError: if the retry also returns 412.
            httpx.HTTPStatusError: on any other non-2xx response.
        """
        sent_versions: list[str] = []
        for attempt in (1, 2):
            if item is None or attempt == 2:
                item = self._read_item(item_key)
            raw_version = item.get("version")
            if raw_version in (None, ""):
                raise RuntimeError(
                    f"Zotero Web API returned no version for item {item_key}; "
                    "refusing to write without optimistic locking."
                )
            version = str(raw_version)
            patch = build_patch(item)
            if not patch:
                return {
                    "status": "unchanged",
                    "version": int(version),
                    "item": item,
                    "patch": {},
                    "attempts": attempt,
                }
            sent_versions.append(version)
            resp = _retry_request(
                lambda v=version, p=patch: self._web_client.patch(
                    f"/items/{item_key}",
                    headers={"If-Unmodified-Since-Version": v},
                    json=p,
                )
            )
            if resp.status_code == 412:
                logger.warning(
                    "PATCH %s returned 412 with version %s (attempt %d); re-reading from Web API",
                    item_key,
                    version,
                    attempt,
                )
                continue
            resp.raise_for_status()
            new_version = resp.headers.get("Last-Modified-Version", "")
            return {
                "status": "updated",
                "version": int(new_version) if new_version.isdigit() else int(version),
                "item": item,
                "patch": patch,
                "attempts": attempt,
            }
        raise ItemVersionConflictError(
            f"Version conflict for item {item_key}: the Zotero Web API returned "
            f"HTTP 412 twice (sent versions {', '.join(sent_versions)}), even after "
            "re-reading the item from the Web API. The item is being modified "
            "concurrently (for example by a Zotero desktop sync). Nothing was "
            "written; retry later."
        )

    def create_collection(self, name: str, parent_key: str | None = None) -> dict:
        """Create a new collection (folder) in Zotero.

        Args:
            name: Collection name.
            parent_key: Optional parent collection key for nesting.

        Returns:
            Dict with "key", "name", and "parent_key".
        """
        payload = [{"name": name, "parentCollection": parent_key or False}]
        resp = _retry_request(lambda: self._web_client.post("/collections", json=payload))
        resp.raise_for_status()

        key = self._extract_created_key(resp.json())
        return {
            "key": key,
            "name": name,
            "parent_key": parent_key or "",
            "note": "Collection created on Zotero web. Sync Zotero desktop to see it locally.",
        }

    def add_to_collection(self, item_key: str, collection_key: str) -> dict:
        """Add an existing item to a collection.

        Reads the item from the Web API, appends the collection, and PATCHes
        with the cloud version; a 412 triggers one re-read and retry (see
        ``_patch_item_rmw``).

        Args:
            item_key: Zotero item key.
            collection_key: Collection key to add the item to.

        Returns:
            Dict with item_key, the item's collections after the write (as
            confirmed against the Web API, not the local desktop copy),
            ``status`` ("added" or "already_member"), and ``version``.

        Raises:
            ItemVersionConflictError: if the PATCH 412s again after a re-read.
        """

        def _build(item: dict) -> dict:
            existing = list(item.get("collections", []))
            if collection_key in existing:
                return {}
            return {"collections": existing + [collection_key]}

        outcome = self._patch_item_rmw(item_key, _build)
        collections = outcome["patch"].get("collections") or list(
            outcome["item"].get("collections", [])
        )
        return {
            "item_key": item_key,
            "collections": collections,
            "status": "added" if outcome["status"] == "updated" else "already_member",
            "version": outcome["version"],
            "verified_via": "web_api",
        }

    def update_item(self, item_key: str, fields: dict) -> dict:
        """Update metadata fields on an existing item.

        Uses read-modify-write with the Web API item version for optimistic
        locking. On HTTP 412 the item is re-read from the Web API and the same
        field values are re-applied once (``_patch_item_rmw``); only the named
        fields are written, so concurrent edits to other fields survive. The
        one exception: a new ``citationKey`` also replaces the value of an
        existing ``Citation Key:`` line in Extra, so the two cannot diverge.

        Args:
            item_key: Zotero item key.
            fields: Dict of field names to new values.

        Returns:
            Dict with key, version (from ``Last-Modified-Version``), and
            ``attempts`` (2 means a stale version was refreshed after a 412).

        Raises:
            ItemVersionConflictError: (a RuntimeError) if the retry also 412s.
        """

        def _build(item: dict) -> dict:
            patch = dict(fields)
            if "citationKey" in patch:
                extra = patch.get("extra", item.get("extra")) or ""
                synced = _EXTRA_CITATION_KEY_RE.sub(
                    lambda m: f"{m.group(1)}{patch['citationKey']}", extra
                )
                if synced != extra:
                    patch["extra"] = synced
            return patch

        outcome = self._patch_item_rmw(item_key, _build)
        logger.info("Updated item %s to version %s", item_key, outcome["version"])
        return {"key": item_key, "version": outcome["version"], "attempts": outcome["attempts"]}

    def _library_version(self) -> str:
        """Fetch the current library version for If-Unmodified-Since-Version (ZOT-25).

        Routed through ``_retry_request`` so a 429 on the version probe is
        retried rather than silently yielding version ``"0"`` (which would make
        the subsequent destructive DELETE always 412, or worse act on a stale
        assumption). Raises if the header is missing instead of defaulting.

        Returns:
            The library version string from ``Last-Modified-Version``.

        Raises:
            RuntimeError: if the version header is absent from the response.
        """
        resp = self._read_get("/items", params={"limit": 0})
        resp.raise_for_status()
        version = resp.headers.get("Last-Modified-Version")
        if version is None:
            raise RuntimeError(
                "Could not determine the current Zotero library version "
                "(no Last-Modified-Version header). Aborting destructive operation."
            )
        return version

    def trash_items(self, item_keys: list[str]) -> dict:
        """Move items to the Zotero trash (reversible).

        Sets ``deleted: true`` on each item through a batched ``POST /items``
        write (up to 50 items per request, each object carrying ``key``,
        ``version`` and ``deleted``). That is exactly what Zotero desktop does
        when the user presses Delete: the record stays in the library flagged as
        trashed and can be restored from the Trash view. Items that are already
        in the trash are reported as trashed (the API returns them as
        ``unchanged``); keys the API does not know are reported as failed.

        This method never issues an HTTP ``DELETE``. In the Zotero Web API,
        ``DELETE /items?itemKey=...`` is *permanent* deletion with no trash step.
        The only permanent path in this client is :meth:`empty_trash`.

        History (2026-09-16): the previous implementation used ``DELETE /items``
        while the MCP tool advertised itself as reversible; 909 attachment
        records were permanently removed that way.

        Args:
            item_keys: List of Zotero item keys to trash.

        Returns:
            Dict with ``trashed`` and ``failed`` key lists plus an ``errors``
            mapping of failed key -> reason.
        """
        trashed: list[str] = []
        failed: list[str] = []
        errors: dict[str, str] = {}

        keys = [k.strip() for k in item_keys if k and k.strip()]
        if not keys:
            return {"trashed": trashed, "failed": failed, "errors": errors}

        version = self._library_version()

        for i in range(0, len(keys), 50):
            batch = keys[i : i + 50]

            # Read current per-item versions; the write below is a
            # read-modify-write and each object must carry its own version.
            try:
                read_resp = self._read_get(
                    "/items",
                    params={
                        "itemKey": ",".join(batch),
                        "format": "json",
                        "includeTrashed": 1,
                        "limit": 50,
                    },
                )
                read_resp.raise_for_status()
                versions = {
                    it["data"]["key"]: it["data"].get("version", 0)
                    for it in read_resp.json()
                    if isinstance(it, dict) and "data" in it
                }
            except Exception as exc:
                logger.warning("trash_items: could not read versions for batch: %s", exc)
                for k in batch:
                    failed.append(k)
                    errors[k] = f"version read failed: {exc}"
                continue

            payload: list[dict] = []
            for k in batch:
                if k in versions:
                    payload.append({"key": k, "version": versions[k], "deleted": True})
                else:
                    failed.append(k)
                    errors[k] = "not found in library"
            if not payload:
                continue

            def _write(ver: str, body: list[dict] = payload) -> httpx.Response:
                return self._web_client.post(
                    "/items",
                    json=body,
                    headers={"If-Unmodified-Since-Version": str(ver)},
                )

            try:
                resp = _write(version)
                if resp.status_code == 412:
                    # Library moved on under us (e.g. desktop sync); refresh the
                    # library version once and retry this batch.
                    version = self._library_version()
                    resp = _write(version)
                resp.raise_for_status()
                body = resp.json()
                version = resp.headers.get("Last-Modified-Version", version)
            except Exception as exc:
                logger.warning("trash_items: batch write failed: %s", exc)
                for obj in payload:
                    failed.append(obj["key"])
                    errors[obj["key"]] = f"write failed: {exc}"
                continue

            for idx in body.get("successful", {}):
                trashed.append(payload[int(idx)]["key"])
            for idx in body.get("unchanged", {}):
                trashed.append(payload[int(idx)]["key"])  # already in trash
            self._forget_dois(set(trashed))
            for idx, err in body.get("failed", {}).items():
                k = payload[int(idx)]["key"]
                failed.append(k)
                msg = err.get("message", "") if isinstance(err, dict) else str(err)
                code = err.get("code", "") if isinstance(err, dict) else ""
                errors[k] = f"{code} {msg}".strip() or "rejected by API"

        logger.info("trash_items: %d trashed, %d failed", len(trashed), len(failed))
        return {"trashed": trashed, "failed": failed, "errors": errors}

    def empty_trash(self) -> dict:
        """Permanently delete all items in Zotero trash.

        This is irreversible. The calling tool should confirm with the user
        before invoking this method.

        Returns:
            Dict with status.
        """
        version = self._library_version()

        resp = self._web_client.delete(
            "/items/trash",
            headers={"If-Unmodified-Since-Version": str(version)},
        )
        resp.raise_for_status()
        return {"status": "emptied"}

    def get_all_items_with_dois(self) -> list[dict]:
        """Fetch all library items that have a DOI, paginating through results.

        Uses the Zotero API's ``start`` and ``limit`` params with ``Total-Results``
        header for pagination. Excludes attachments and notes.

        Returns:
            List of dicts with keys: key, DOI, title (from _format_summary).
        """
        from zotero_mcp.local_client import _format_summary

        results: list[dict] = []
        start = 0
        page_size = 100  # Zotero API max per page
        total = None

        while True:
            # Web API only supports single-value itemType negation.
            # Use -attachment to exclude attachments; notes are filtered
            # client-side (they rarely have DOIs anyway).
            params = {
                "limit": page_size,
                "start": start,
                "itemType": "-attachment",
                "format": "json",
            }
            resp = self._read_get(
                "/items/top",
                params=params,
                timeout=SEARCH_TIMEOUT,
            )
            resp.raise_for_status()

            if total is None:
                total = int(resp.headers.get("Total-Results", "0"))

            for item in resp.json():
                if item.get("data", {}).get("itemType") == "note":
                    continue
                summary = _format_summary(item)
                if summary.get("DOI"):
                    results.append(summary)

            start += page_size
            if start >= total:
                break

        return results

    def get_tags(self, prefix: str = "") -> list[str]:
        """Return all tags in the library, optionally filtered by prefix.

        Args:
            prefix: Only return tags starting with this string (case-sensitive).

        Returns:
            Sorted list of tag strings.
        """
        params: dict = {"limit": 100}
        if prefix:
            params["q"] = prefix
        tags: list[str] = []
        start = 0
        while True:
            params["start"] = start
            resp = self._read_get("/tags", params=params)
            resp.raise_for_status()
            page = resp.json()
            if not page:
                break
            tags.extend(t["tag"] for t in page)
            if len(page) < 100:
                break
            start += 100
        return sorted(tags)

    def remove_tag(self, tag: str) -> dict:
        """Remove a tag from every item in the library.

        Args:
            tag: Exact tag name to delete.

        Returns:
            Dict with "tag" and "status".
        """
        version = self._library_version()

        # Zotero deletes tags via DELETE /tags?tag=<url-encoded name> (query
        # param). The /tags/<name> path form is not a valid endpoint and returns
        # 405 Method Not Allowed. httpx percent-encodes the param value.
        resp = self._web_client.delete(
            "/tags",
            params={"tag": tag},
            headers={"If-Unmodified-Since-Version": str(version)},
        )
        resp.raise_for_status()
        logger.info("Removed tag %r from library", tag)
        return {"tag": tag, "status": "removed"}

    def rename_tag(self, old_tag: str, new_tag: str) -> dict:
        """Rename a tag across all items in the library.

        Fetches every item carrying old_tag, replaces the tag name in-place,
        and PATCHes each item. Uses parallel requests for speed.

        Args:
            old_tag: Current tag name.
            new_tag: Replacement tag name.

        Returns:
            Dict with updated count and failed keys.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # Collect all items with this tag
        items: list[dict] = []
        start = 0
        while True:
            resp = self._read_get("/items", params={"tag": old_tag, "limit": 100, "start": start})
            resp.raise_for_status()
            page = resp.json()
            if not page:
                break
            items.extend(page)
            if len(page) < 100:
                break
            start += 100

        updated: list[str] = []
        failed: list[str] = []

        def _build(data: dict) -> dict:
            tags = data.get("tags", [])
            if not any(t.get("tag") == old_tag for t in tags):
                return {}
            return {"tags": [{"tag": new_tag} if t.get("tag") == old_tag else t for t in tags]}

        def _patch_item(item: dict) -> tuple[str, bool]:
            key = item["data"]["key"]
            try:
                # The listing above came from the Web API, so its version is
                # the cloud version; a 412 re-reads and retries once.
                self._patch_item_rmw(key, _build, item=item["data"])
            except Exception as exc:
                logger.warning("rename_tag: %s failed: %s", key, exc)
                return key, False
            return key, True

        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = {pool.submit(_patch_item, item): item for item in items}
            for fut in as_completed(futures):
                key, ok = fut.result()
                (updated if ok else failed).append(key)

        logger.info(
            "Renamed tag %r → %r: %d updated, %d failed",
            old_tag,
            new_tag,
            len(updated),
            len(failed),
        )
        return {
            "old_tag": old_tag,
            "new_tag": new_tag,
            "updated": len(updated),
            "failed": failed,
        }

    def attach_pdf(
        self,
        parent_key: str,
        pdf_path: str | None = None,
        doi: str | None = None,
    ) -> dict:
        """Attach a PDF to an existing Zotero item.

        If pdf_path is provided, uploads that file. Otherwise, tries to find
        a free PDF online using the DOI (via Unpaywall, PMC, bioRxiv).

        Args:
            parent_key: Zotero item key to attach the PDF to.
            pdf_path: Local file path to a PDF. If None, tries auto-download.
            doi: DOI to search for a free PDF. If None and no pdf_path,
                 reads DOI from the parent item.

        Returns:
            Dict with attachment key, filename, and source.

        Raises:
            RuntimeError: If no PDF found and no path provided.
        """
        pdf_bytes: bytes | None = None
        filename: str = ""
        source: str = ""
        blocked_urls: list[str] = []

        if pdf_path:
            # User-provided PDF
            path = Path(pdf_path)
            if not path.exists():
                raise RuntimeError(f"PDF file not found: {pdf_path}")
            pdf_bytes = path.read_bytes()
            filename = path.name
            source = "local_file"
        else:
            # Try to find a free PDF online
            if not doi and self._local:
                try:
                    item = self._local.get_item(parent_key)
                    if isinstance(item, dict):
                        doi = item.get("DOI", "")
                except Exception as exc:
                    logger.warning("Local DOI read failed for %s: %s", parent_key, exc)

            if not doi:
                # A just-created item is not in the desktop copy yet.
                try:
                    doi = self._read_item(parent_key).get("DOI", "")
                except Exception as exc:
                    logger.warning("Cloud DOI read failed for %s: %s", parent_key, exc)

            if doi:
                pdf_bytes, filename, source = self._download_free_pdf(doi, blocked_urls)

        if not pdf_bytes:
            doi_url = f"https://doi.org/{doi}" if doi else ""
            found = (
                "A free PDF is listed at the links in free_pdf_urls but could not "
                "be downloaded automatically (the site may block scripts)."
                if blocked_urls
                else "No free PDF found."
            )
            return {
                "status": "not_found",
                "parent_key": parent_key,
                "doi_url": doi_url,
                "free_pdf_urls": blocked_urls,
                "message": (
                    f"{found} Try navigating to the paper in the "
                    "user's browser (they may have institutional access), "
                    "find the PDF download link, and ask the user to approve "
                    "the download. Then call attach_pdf again with the "
                    "downloaded file path. If no browser tools are available, "
                    "ask the user to provide the PDF file path."
                ),
            }

        from zotero_mcp.config import get_config

        if get_config().uses_linked_attachments:
            return self._attach_linked_file(parent_key, pdf_bytes, filename, source)

        # Step 1: Create attachment item
        attachment_data = [
            {
                "itemType": "attachment",
                "parentItem": parent_key,
                "linkMode": "imported_file",
                "title": filename,
                "contentType": "application/pdf",
                "filename": filename,
            }
        ]
        resp = self._web_client.post("/items", json=attachment_data)
        resp.raise_for_status()
        attach_key = self._extract_created_key(resp.json())

        try:
            # Step 2: Get upload authorization
            md5_hash = hashlib.md5(pdf_bytes).hexdigest()
            file_size = len(pdf_bytes)

            auth_resp = self._web_client.post(
                f"/items/{attach_key}/file",
                headers={
                    "If-None-Match": "*",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                content=urlencode(
                    {
                        "md5": md5_hash,
                        "filename": filename,
                        "filesize": file_size,
                        "mtime": int(time.time() * 1000),
                    }
                ),
            )
            auth_resp.raise_for_status()
            auth_data = auth_resp.json()

            if auth_data.get("exists"):
                return {
                    "status": "exists",
                    "attachment_key": attach_key,
                    "filename": filename,
                    "source": source,
                    "message": "File already exists in Zotero storage.",
                }

            # Step 3: Upload to Zotero storage
            upload_url = auth_data["url"]
            upload_prefix = auth_data.get("prefix", b"")
            upload_suffix = auth_data.get("suffix", b"")
            upload_content_type = auth_data.get("contentType", "application/pdf")

            if isinstance(upload_prefix, str):
                upload_prefix = upload_prefix.encode()
            if isinstance(upload_suffix, str):
                upload_suffix = upload_suffix.encode()

            upload_body = upload_prefix + pdf_bytes + upload_suffix

            upload_resp = httpx.post(
                upload_url,
                content=upload_body,
                headers={"Content-Type": upload_content_type},
                timeout=60.0,
            )
            upload_resp.raise_for_status()

            # Step 4: Register upload
            register_resp = self._web_client.post(
                f"/items/{attach_key}/file",
                headers={
                    "If-None-Match": "*",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                content=urlencode({"upload": auth_data["uploadKey"]}),
            )
            register_resp.raise_for_status()

        except Exception:
            # Clean up orphaned attachment item so it doesn't pollute the library
            try:
                ver_resp = self._read_get("/items", params={"limit": 0})
                version = ver_resp.headers.get("Last-Modified-Version", "0")
                self._web_client.delete(
                    "/items",
                    params={"itemKey": attach_key},
                    headers={"If-Unmodified-Since-Version": version},
                )
                logger.warning("Cleaned up orphan attachment %s after upload failure", attach_key)
            except Exception as cleanup_exc:
                logger.warning(
                    "Failed to clean up orphan attachment %s: %s",
                    attach_key,
                    cleanup_exc,
                )
            raise

        logger.info("Attached PDF %s to item %s (%s)", filename, parent_key, source)
        return {
            "status": "attached",
            "attachment_key": attach_key,
            "parent_key": parent_key,
            "filename": filename,
            "source": source,
            "size_bytes": file_size,
        }

    @staticmethod
    def _resolve_link_destination(base: Path, filename: str, pdf_bytes: bytes) -> tuple[Path, bool]:
        """Pick a stable on-disk path for a linked-file PDF.

        Returns ``(destination, already_present)``. If a file with the same
        name already holds byte-identical content, it is reused rather than
        rewritten, so re-attaching the same PDF is idempotent. If the name is
        taken by *different* content, a numeric suffix is added instead of
        silently overwriting someone else's file.
        """
        safe_name = Path(filename).name or "attachment.pdf"
        candidate = base / safe_name
        if not candidate.exists():
            return candidate, False
        try:
            if candidate.read_bytes() == pdf_bytes:
                return candidate, True
        except OSError:
            pass

        stem, suffix = candidate.stem, candidate.suffix
        for counter in range(1, 1000):
            alt = base / f"{stem}-{counter}{suffix}"
            if not alt.exists():
                return alt, False
            try:
                if alt.read_bytes() == pdf_bytes:
                    return alt, True
            except OSError:
                continue
        # Pathological: 1000 same-named distinct PDFs. Fall back to a digest.
        digest = hashlib.sha256(pdf_bytes).hexdigest()[:12]
        return base / f"{stem}-{digest}{suffix}", False

    def _attach_linked_file(
        self,
        parent_key: str,
        pdf_bytes: bytes,
        filename: str,
        source: str,
    ) -> dict:
        """Write the PDF to local disk and create a linked_file attachment.

        This is the default path. Nothing is uploaded, so the Zotero cloud
        storage quota is never touched and HTTP 413 cannot occur. The
        tradeoff is that linked files do not sync to other devices — the
        item metadata syncs, the bytes stay on this machine.
        """
        from zotero_mcp.config import get_config

        base = Path(get_config().effective_linked_attachment_dir).expanduser()
        base.mkdir(parents=True, exist_ok=True)

        dest, already_present = self._resolve_link_destination(base, filename, pdf_bytes)
        wrote_file = False
        if not already_present:
            dest.write_bytes(pdf_bytes)
            wrote_file = True

        attachment_data = [
            {
                "itemType": "attachment",
                "parentItem": parent_key,
                "linkMode": "linked_file",
                "title": dest.name,
                "contentType": "application/pdf",
                "path": str(dest),
            }
        ]
        try:
            resp = self._web_client.post("/items", json=attachment_data)
            resp.raise_for_status()
            attach_key = self._extract_created_key(resp.json())
        except Exception:
            # Only remove what this call created; never delete a pre-existing file.
            if wrote_file:
                try:
                    dest.unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    logger.warning(
                        "Failed to remove %s after item-create failure: %s", dest, cleanup_exc
                    )
            raise

        logger.info("Linked PDF %s to item %s (%s)", dest, parent_key, source)
        return {
            "status": "attached",
            "attachment_key": attach_key,
            "parent_key": parent_key,
            "filename": dest.name,
            "source": source,
            "size_bytes": len(pdf_bytes),
            "link_mode": "linked_file",
            "path": str(dest),
            "storage": "local",
        }

    @staticmethod
    def _download_first_pdf(urls: list[str | None], blocked_urls: list[str]) -> bytes | None:
        """Return the first URL's content that is a real PDF, trying at most five.

        Args:
            urls: Candidate PDF URLs; blanks, repeats, and already-failed URLs
                are skipped.
            blocked_urls: Receives each URL that did not yield a PDF.
        """
        for url in [u for u in dict.fromkeys(urls) if u and u not in blocked_urls][:5]:
            try:
                _validate_url(url)
            except ValueError as exc:
                logger.warning("Skipping unsafe PDF URL %s: %s", url, exc)
                continue
            resp = _fetch_pdf_with_retry(url)
            if resp is not None and resp.status_code == 200 and _is_valid_pdf(resp.content):
                return resp.content
            blocked_urls.append(url)
        return None

    def _download_free_pdf(
        self, doi: str, blocked_urls: list[str] | None = None
    ) -> tuple[bytes | None, str, str]:
        """Try to find and download a free PDF for a DOI.

        Tries in order: Unpaywall (every listed location), PubMed Central,
        arXiv, bioRxiv/medRxiv, OpenAlex.

        Args:
            doi: DOI to look up.
            blocked_urls: Optional list that receives the free-PDF URLs that
                were found but did not yield a PDF.

        Returns:
            Tuple of (pdf_bytes, filename, source) or (None, "", "") if not found.
        """
        doi = doi.strip()
        if not doi:
            return None, "", ""
        if blocked_urls is None:
            blocked_urls = []

        safe_doi = doi.replace("/", "_").replace(".", "_")

        # 1. Try Unpaywall (finds free legal PDFs for any DOI).
        # Unpaywall rejects placeholder emails (@example.com) with HTTP 422.
        # Skip the call entirely in that case so the user sees PMC/bioRxiv
        # results instead of silently getting `not_found` on every item.
        polite_email = _get_polite_email()
        if not _is_usable_polite_email(polite_email):
            logger.warning(
                "Skipping Unpaywall: ZOTERO_MCP_EMAIL is unset or placeholder "
                "(%r). Set it to your real email to enable free-PDF discovery.",
                polite_email,
            )
        else:
            try:
                resp = httpx.get(
                    f"https://api.unpaywall.org/v2/{doi}",
                    params={"email": polite_email},
                    timeout=TIMEOUT,
                )
                if resp.status_code == 422:
                    logger.warning(
                        "Unpaywall rejected email %r (422). Set ZOTERO_MCP_EMAIL "
                        "to a real address. Response: %s",
                        polite_email,
                        resp.text[:200],
                    )
                elif resp.status_code == 200:
                    data = resp.json()
                    locations = [data.get("best_oa_location"), *(data.get("oa_locations") or [])]
                    content = self._download_first_pdf(
                        [loc.get("url_for_pdf") for loc in locations if loc], blocked_urls
                    )
                    if content:
                        return content, f"{safe_doi}.pdf", "unpaywall"
            except Exception as exc:
                logger.warning("Unpaywall PDF download failed for %s: %s", doi, exc)

        # 2. Try PubMed Central
        if not _is_preprint_doi(doi):  # Skip bioRxiv/medRxiv DOIs for PMC
            try:
                id_resp = self._pubmed_get(
                    "/esearch.fcgi",
                    params={"db": "pmc", "term": f"{doi}[doi]", "retmode": "json"},
                )
                if id_resp.status_code == 200:
                    ids = id_resp.json().get("esearchresult", {}).get("idlist", [])
                    if ids:
                        pmc_id = ids[0]
                        pdf_url = f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{pmc_id}/pdf/"
                        pdf_resp = _fetch_pdf_with_retry(pdf_url)
                        if (
                            pdf_resp is not None
                            and pdf_resp.status_code == 200
                            and _is_valid_pdf(pdf_resp.content)
                        ):
                            return pdf_resp.content, f"PMC{pmc_id}.pdf", "pmc"
            except Exception as exc:
                logger.warning("PMC PDF download failed for %s: %s", doi, exc)

        # 3. Try arXiv — only when the arXiv version is terminal (no published
        # version exists). CrossRef's `relation.is-preprint-of` points to the
        # published DOI when one exists; skip arXiv in that case so the user
        # retrieves the canonical published PDF via institutional access.
        arxiv_id = _extract_arxiv_id(doi)
        if arxiv_id:
            try:
                cr_resp = httpx.get(
                    f"https://api.crossref.org/works/{doi}",
                    headers={"User-Agent": _polite_user_agent()},
                    timeout=15.0,
                )
                has_published_version = False
                if cr_resp.status_code == 200:
                    relation = cr_resp.json().get("message", {}).get("relation", {})
                    if relation.get("is-preprint-of"):
                        has_published_version = True
                if has_published_version:
                    logger.info(
                        "Skipping arXiv for %s: published version exists (CrossRef is-preprint-of)",
                        doi,
                    )
                else:
                    pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
                    pdf_resp = _fetch_pdf_with_retry(pdf_url)
                    if (
                        pdf_resp is not None
                        and pdf_resp.status_code == 200
                        and _is_valid_pdf(pdf_resp.content)
                    ):
                        return pdf_resp.content, f"arXiv_{arxiv_id}.pdf", "arxiv"
            except Exception as exc:
                logger.warning("arXiv PDF download failed for %s: %s", doi, exc)

        # 4. Try bioRxiv/medRxiv
        if _is_preprint_doi(doi):
            for server, host in (
                ("biorxiv", "www.biorxiv.org"),
                ("medrxiv", "www.medrxiv.org"),
            ):
                try:
                    # Detect the latest version via the bioRxiv/medRxiv API
                    api_resp = httpx.get(
                        f"https://api.biorxiv.org/details/{server}/{doi}",
                        timeout=10.0,
                    )
                    version = 1
                    if api_resp.status_code == 200:
                        collection = api_resp.json().get("collection", [])
                        if collection:
                            try:
                                version = int(collection[-1].get("version", 1))
                            except (ValueError, TypeError):
                                version = 1
                    pdf_url = f"https://{host}/content/{doi}v{version}.full.pdf"
                    pdf_resp = _fetch_pdf_with_retry(pdf_url)
                    if (
                        pdf_resp is not None
                        and pdf_resp.status_code == 200
                        and _is_valid_pdf(pdf_resp.content)
                    ):
                        return pdf_resp.content, f"{safe_doi}.pdf", server
                except Exception as exc:
                    logger.warning("%s PDF download failed for %s: %s", server, doi, exc)

        # 5. Try OpenAlex, which lists some publisher PDFs Unpaywall lacks.
        # Skipped for arXiv: step 3 already covered it, or declined on purpose
        # because a published version exists.
        if not arxiv_id:
            try:
                from zotero_mcp.config import get_config

                api_key = get_config().openalex_api_key
                resp = httpx.get(
                    f"https://api.openalex.org/works/doi:{doi}",
                    params={"select": "best_oa_location,locations"},
                    headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
                    timeout=TIMEOUT,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    locations = [data.get("best_oa_location"), *(data.get("locations") or [])]
                    content = self._download_first_pdf(
                        [loc.get("pdf_url") for loc in locations if loc], blocked_urls
                    )
                    if content:
                        return content, f"{safe_doi}.pdf", "openalex"
            except Exception as exc:
                logger.warning("OpenAlex PDF lookup failed for %s: %s", doi, exc)

        return None, "", ""
