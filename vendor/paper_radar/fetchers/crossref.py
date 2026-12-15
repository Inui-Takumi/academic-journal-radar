"""Crossref REST API client."""

import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime
from html import unescape
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from paper_radar.fetchers.base import SourceResponseError
from paper_radar.models import (
    JournalConfig,
    Paper,
    normalize_identifier,
    normalize_issn,
)
from paper_radar.source_models import (
    AuthorIdentity,
    Authorship,
    ExternalIdentifier,
    FetchPage,
    InstitutionIdentity,
    SourceQuery,
    SourceRecord,
)

BASE_URL = "https://api.crossref.org"
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
TAG_PATTERN = re.compile(r"<[^>]+>")


class CrossrefError(SourceResponseError):
    """Raised when Crossref cannot return a usable response."""


Transport = Callable[[str, Mapping[str, str], float], Mapping[str, Any]]


class CrossrefFetcher:
    """Fetch journal metadata from Crossref using cursor pagination."""

    source_name = "crossref"

    def __init__(
        self,
        *,
        mailto: str | None = None,
        rows: int = 100,
        max_items: int = 500,
        timeout: float = 20.0,
        max_retries: int = 2,
        transport: Transport | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        if not 1 <= rows <= 1000:
            raise ValueError("Crossref rows must be between 1 and 1000")
        if timeout <= 0:
            raise ValueError("Crossref timeout must be positive")
        if max_items < 1:
            raise ValueError("Crossref max_items must be at least 1")
        if max_retries < 0:
            raise ValueError("Crossref max_retries must not be negative")

        self.mailto = normalize_identifier(mailto)
        self.rows = rows
        self.max_items = max_items
        self.timeout = timeout
        self.max_retries = max_retries
        self._transport = transport or _request_json
        self._sleeper = sleeper

    def fetch(
        self,
        journal: JournalConfig,
        since: date,
        until: date,
    ) -> Iterable[Paper]:
        """Yield papers first registered with Crossref in an inclusive window."""
        query = SourceQuery(journal=journal, since=since, until=until)
        cursor: str | None = None
        yielded = 0
        while yielded < self.max_items:
            remaining = self.max_items - yielded
            page_query = SourceQuery(
                journal=query.journal,
                since=query.since,
                until=query.until,
                limit=remaining,
            )
            page = self.fetch_page(page_query, cursor)
            for record in page.records:
                yield record.to_paper()
                yielded += 1
                if yielded >= self.max_items:
                    return
            if not page.has_more:
                break
            cursor = page.next_cursor

    def fetch_page(
        self,
        query: SourceQuery,
        cursor: str | None = None,
    ) -> FetchPage:
        """Fetch one normalized Crossref page for a journal-scoped query."""
        page_rows = min(self.rows, query.limit or self.rows)
        params = {
            "filter": (
                f"from-created-date:{query.since.isoformat()},"
                f"until-created-date:{query.until.isoformat()},"
                "type:journal-article"
            ),
            "rows": str(page_rows),
            "cursor": cursor or "*",
            "select": (
                "DOI,title,author,container-title,published-print,"
                "published-online,issued,abstract,URL,alternative-id,"
                "ISSN,type,created,indexed"
            ),
        }
        if self.mailto:
            params["mailto"] = self.mailto

        payload = self._request_page(query.journal.issn, params)
        message = payload.get("message")
        if not isinstance(message, Mapping):
            raise CrossrefError("Crossref response is missing message data")
        items = message.get("items")
        if not isinstance(items, list):
            raise CrossrefError("Crossref response is missing an items list")

        records = tuple(
            record
            for item in items
            if isinstance(item, Mapping)
            if (record := _source_record_from_item(item, query.journal)) is not None
        )
        has_more = len(items) >= page_rows
        next_cursor = message.get("next-cursor")
        if has_more and (not isinstance(next_cursor, str) or not next_cursor):
            raise CrossrefError("Crossref response is missing the next cursor")
        return FetchPage(
            records=records,
            next_cursor=next_cursor if has_more else None,
            has_more=has_more,
            raw_count=len(items),
            rejected_count=len(items) - len(records),
        )

    def _request_page(
        self,
        issn: str,
        params: Mapping[str, str],
    ) -> Mapping[str, Any]:
        url = f"{BASE_URL}/journals/{issn}/works?{urlencode(params)}"
        headers = {"User-Agent": "PaperRadar/0.1 (+https://github.com/)"}

        for attempt in range(self.max_retries + 1):
            try:
                payload = self._transport(url, headers, self.timeout)
                if payload.get("status") != "ok":
                    raise CrossrefError("Crossref returned a non-ok status")
                return payload
            except HTTPError as error:
                if (
                    error.code not in RETRYABLE_STATUS_CODES
                    or attempt == self.max_retries
                ):
                    raise CrossrefError(f"Crossref HTTP error: {error.code}") from error
            except (TimeoutError, URLError) as error:
                if attempt == self.max_retries:
                    raise CrossrefError(
                        "Crossref request failed after retries"
                    ) from error
            self._sleeper(2**attempt)

        raise AssertionError("Crossref retry loop exited unexpectedly")


def _request_json(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
) -> Mapping[str, Any]:
    """Retrieve and decode one JSON response with the standard library."""
    request = Request(url, headers=dict(headers))
    with urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    if not isinstance(payload, Mapping):
        raise CrossrefError("Crossref response must be a JSON object")
    return payload


def _source_record_from_item(
    item: Mapping[str, Any],
    journal: JournalConfig,
) -> SourceRecord | None:
    title = _first_string(item.get("title"))
    doi = _string(item.get("DOI"))
    alternative_id = _first_string(item.get("alternative-id"))
    if not title or not (doi or alternative_id):
        return None

    source_id = doi or alternative_id
    identifiers = [ExternalIdentifier("source", source_id)]
    if doi:
        identifiers.append(ExternalIdentifier("doi", doi))
    return SourceRecord(
        source="crossref",
        source_id=source_id,
        title=title,
        authorships=_authorships(item.get("author")),
        journal=_first_string(item.get("container-title")) or journal.name,
        issns=_issns(item.get("ISSN"), journal.issn),
        published_at=_publication_date(item),
        abstract=_clean_abstract(_string(item.get("abstract"))),
        identifiers=tuple(identifiers),
        url=_string(item.get("URL")) or (f"https://doi.org/{doi}" if doi else None),
        item_type=_string(item.get("type")),
        discovered_at=datetime.now(UTC),
    )


def _publication_date(item: Mapping[str, Any]) -> date | None:
    for field in ("published-online", "published-print", "issued"):
        value = item.get(field)
        if not isinstance(value, Mapping):
            continue
        date_parts = value.get("date-parts")
        if not isinstance(date_parts, list) or not date_parts:
            continue
        parts = date_parts[0]
        if not isinstance(parts, list) or not parts:
            continue
        try:
            year = int(parts[0])
            month = int(parts[1]) if len(parts) > 1 else 1
            day = int(parts[2]) if len(parts) > 2 else 1
            return date(year, month, day)
        except (TypeError, ValueError):
            continue
    return None


def _authorships(value: Any) -> tuple[Authorship, ...]:
    if not isinstance(value, list):
        return ()

    authorships: list[Authorship] = []
    for position, author in enumerate(value, 1):
        if not isinstance(author, Mapping):
            continue
        given_name = _string(author.get("given"))
        family_name = _string(author.get("family"))
        name = " ".join(part for part in (given_name, family_name) if part)
        if name:
            identifiers = ()
            if orcid := _string(author.get("ORCID")):
                identifiers = (
                    ExternalIdentifier(
                        "orcid", orcid.removeprefix("https://orcid.org/")
                    ),
                )
            authorships.append(
                Authorship(
                    author=AuthorIdentity(
                        name=name,
                        given_name=given_name,
                        family_name=family_name,
                        identifiers=identifiers,
                    ),
                    position=position,
                    institutions=_institutions(author.get("affiliation")),
                )
            )
    return tuple(authorships)


def _institutions(value: Any) -> tuple[InstitutionIdentity, ...]:
    if not isinstance(value, list):
        return ()
    institutions: list[InstitutionIdentity] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        if name := _string(item.get("name")):
            institutions.append(InstitutionIdentity(name=name))
    return tuple(institutions)


def _issns(value: Any, configured_issn: str) -> tuple[str, ...]:
    issns = [configured_issn]
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, str):
                continue
            try:
                normalized = normalize_issn(item)
            except ValueError:
                continue
            if normalized not in issns:
                issns.append(normalized)
    return tuple(issns)


def _clean_abstract(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = unescape(TAG_PATTERN.sub(" ", value))
    return " ".join(cleaned.split()) or None


def _first_string(value: Any) -> str | None:
    if isinstance(value, list) and value:
        return _string(value[0])
    return None


def _string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
