"""Journal-scoped OpenAlex works adapter."""

import json
import os
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from paper_radar.fetchers.base import SourceRateLimitError, SourceResponseError
from paper_radar.models import normalize_identifier, normalize_issn
from paper_radar.source_models import (
    AuthorIdentity,
    Authorship,
    ExternalIdentifier,
    FetchPage,
    InstitutionIdentity,
    SourceQuery,
    SourceRecord,
)

BASE_URL = "https://api.openalex.org/works"
Transport = Callable[[str, Mapping[str, str], float], Mapping[str, Any]]


class OpenAlexError(SourceResponseError):
    """Raised when OpenAlex cannot return a usable works page."""


class OpenAlexFetcher:
    """Fetch OpenAlex works filtered to one journal ISSN and publication window."""

    source_name = "openalex"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        per_page: int = 100,
        timeout: float = 20.0,
        transport: Transport | None = None,
    ) -> None:
        if not 1 <= per_page <= 100:
            raise ValueError("OpenAlex per_page must be between 1 and 100")
        if timeout <= 0:
            raise ValueError("OpenAlex timeout must be positive")
        self.api_key = normalize_identifier(api_key)
        self.per_page = per_page
        self.timeout = timeout
        self._transport = transport or _request_json

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        **kwargs: Any,
    ) -> "OpenAlexFetcher":
        """Build a fetcher from local environment configuration."""
        values = os.environ if env is None else env
        return cls(api_key=values.get("OPENALEX_API_KEY"), **kwargs)

    def fetch_page(
        self,
        query: SourceQuery,
        cursor: str | None = None,
    ) -> FetchPage:
        page_size = min(self.per_page, query.limit or self.per_page)
        params = {
            "filter": (
                f"primary_location.source.issn:{query.journal.issn},"
                f"from_publication_date:{query.since.isoformat()},"
                f"to_publication_date:{query.until.isoformat()}"
            ),
            "per_page": str(page_size),
            "cursor": cursor or "*",
        }
        headers = {"User-Agent": "PaperRadar/2.0"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = self._transport(
            f"{BASE_URL}?{urlencode(params)}",
            headers,
            self.timeout,
        )
        results = payload.get("results")
        meta = payload.get("meta")
        if not isinstance(results, list) or not isinstance(meta, Mapping):
            raise OpenAlexError("OpenAlex response is missing results or meta")
        records = tuple(
            record
            for item in results
            if isinstance(item, Mapping)
            if (record := _record_from_work(item, query.journal.issn)) is not None
        )
        next_cursor = meta.get("next_cursor")
        has_more = len(results) >= page_size and isinstance(next_cursor, str)
        return FetchPage(
            records=records,
            next_cursor=next_cursor if has_more else None,
            has_more=has_more,
            raw_count=len(results),
            rejected_count=len(results) - len(records),
        )


def _request_json(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
) -> Mapping[str, Any]:
    try:
        with urlopen(Request(url, headers=dict(headers)), timeout=timeout) as response:
            payload = json.load(response)
    except HTTPError as error:
        if error.code == 429:
            raise SourceRateLimitError("OpenAlex rate limit exceeded") from error
        raise OpenAlexError(f"OpenAlex HTTP error: {error.code}") from error
    except (URLError, TimeoutError) as error:
        raise OpenAlexError(f"OpenAlex request failed: {error}") from error
    if not isinstance(payload, Mapping):
        raise OpenAlexError("OpenAlex response must be a JSON object")
    return payload


def _record_from_work(
    item: Mapping[str, Any],
    configured_issn: str,
) -> SourceRecord | None:
    source_id = _string(item.get("id"))
    title = _string(item.get("display_name")) or _string(item.get("title"))
    if source_id is None or title is None:
        return None
    identifiers = _identifiers(item)
    primary_location = item.get("primary_location")
    location = primary_location if isinstance(primary_location, Mapping) else {}
    source = location.get("source")
    venue = source if isinstance(source, Mapping) else {}
    return SourceRecord(
        source="openalex",
        source_id=source_id,
        title=title,
        authorships=_authorships(item.get("authorships")),
        journal=_string(venue.get("display_name")),
        issns=_issns(venue, configured_issn),
        published_at=_date(item.get("publication_date")),
        abstract=_abstract(item.get("abstract_inverted_index")),
        identifiers=identifiers,
        url=_string(location.get("landing_page_url"))
        or _identifier_value(identifiers, "doi"),
        item_type=_string(item.get("type")),
        discovered_at=datetime.now(UTC),
        source_updated_at=_datetime(item.get("updated_date")),
    )


def _identifiers(item: Mapping[str, Any]) -> tuple[ExternalIdentifier, ...]:
    identifiers: list[ExternalIdentifier] = []
    values = item.get("ids")
    ids = values if isinstance(values, Mapping) else {}
    for kind in ("openalex", "doi", "pmid", "pmcid"):
        if value := _string(
            ids.get(kind) or (item.get("doi") if kind == "doi" else None)
        ):
            identifiers.append(
                ExternalIdentifier(kind, _strip_identifier_url(kind, value))
            )
    return tuple(identifiers)


def _authorships(value: Any) -> tuple[Authorship, ...]:
    if not isinstance(value, list):
        return ()
    result: list[Authorship] = []
    for position, item in enumerate(value, 1):
        if not isinstance(item, Mapping):
            continue
        raw_author = item.get("author")
        author = raw_author if isinstance(raw_author, Mapping) else {}
        name = _string(author.get("display_name"))
        if name is None:
            continue
        identifiers = []
        if value := _string(author.get("id")):
            identifiers.append(ExternalIdentifier("openalex", value))
        if value := _string(author.get("orcid")):
            identifiers.append(
                ExternalIdentifier("orcid", value.removeprefix("https://orcid.org/"))
            )
        result.append(
            Authorship(
                author=AuthorIdentity(name, identifiers=tuple(identifiers)),
                position=position,
                institutions=_institutions(item.get("institutions")),
                corresponding=bool(item.get("is_corresponding")),
            )
        )
    return tuple(result)


def _institutions(value: Any) -> tuple[InstitutionIdentity, ...]:
    if not isinstance(value, list):
        return ()
    result: list[InstitutionIdentity] = []
    for item in value:
        if not isinstance(item, Mapping) or not (
            name := _string(item.get("display_name"))
        ):
            continue
        identifiers = []
        if value := _string(item.get("id")):
            identifiers.append(ExternalIdentifier("openalex", value))
        if value := _string(item.get("ror")):
            identifiers.append(ExternalIdentifier("ror", value))
        result.append(
            InstitutionIdentity(
                name,
                tuple(identifiers),
                _string(item.get("country_code")),
            )
        )
    return tuple(result)


def _abstract(value: Any) -> str | None:
    if not isinstance(value, Mapping):
        return None
    positioned: list[tuple[int, str]] = []
    for word, positions in value.items():
        if isinstance(word, str) and isinstance(positions, list):
            positioned.extend(
                (position, word) for position in positions if isinstance(position, int)
            )
    return " ".join(word for _, word in sorted(positioned)) or None


def _issns(venue: Mapping[str, Any], configured_issn: str) -> tuple[str, ...]:
    result = [configured_issn]
    for value in venue.get("issn", []):
        if not isinstance(value, str):
            continue
        try:
            normalized = normalize_issn(value)
        except ValueError:
            continue
        if normalized not in result:
            result.append(normalized)
    return tuple(result)


def _strip_identifier_url(kind: str, value: str) -> str:
    prefixes = {
        "doi": "https://doi.org/",
        "pmid": "https://pubmed.ncbi.nlm.nih.gov/",
        "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/",
    }
    return value.removeprefix(prefixes.get(kind, "")).rstrip("/")


def _identifier_value(
    identifiers: tuple[ExternalIdentifier, ...],
    kind: str,
) -> str | None:
    value = next((item.value for item in identifiers if item.kind == kind), None)
    return f"https://doi.org/{value}" if kind == "doi" and value else value


def _string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
