"""Normalized contracts shared by publisher and academic data sources."""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from paper_radar.models import (
    JournalConfig,
    Paper,
    normalize_doi,
    normalize_identifier,
    normalize_issn,
)


@dataclass(frozen=True, slots=True)
class ExternalIdentifier:
    """A normalized identifier attached to a source record or canonical paper."""

    kind: str
    value: str

    def __post_init__(self) -> None:
        kind = self.kind.strip().lower()
        value = self.value.strip()
        if not kind or not value:
            raise ValueError("External identifier kind and value must not be blank")
        if kind == "doi":
            value = normalize_doi(value) or ""
        if not value:
            raise ValueError("External identifier value must not be blank")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "value", value)


@dataclass(frozen=True, slots=True)
class InstitutionIdentity:
    """A structured institution with optional stable external identifiers."""

    name: str
    identifiers: tuple[ExternalIdentifier, ...] = ()
    country_code: str | None = None

    def __post_init__(self) -> None:
        name = " ".join(self.name.strip().split())
        if not name:
            raise ValueError("Institution name must not be blank")
        country_code = normalize_identifier(self.country_code)
        if country_code is not None:
            country_code = country_code.upper()
            if len(country_code) != 2 or not country_code.isalpha():
                raise ValueError("Institution country_code must use two letters")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "country_code", country_code)


@dataclass(frozen=True, slots=True)
class AuthorIdentity:
    """A normalized author independent of a specific source payload."""

    name: str
    given_name: str | None = None
    family_name: str | None = None
    identifiers: tuple[ExternalIdentifier, ...] = ()

    def __post_init__(self) -> None:
        name = " ".join(self.name.strip().split())
        if not name:
            raise ValueError("Author name must not be blank")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "given_name", normalize_identifier(self.given_name))
        object.__setattr__(
            self,
            "family_name",
            normalize_identifier(self.family_name),
        )


@dataclass(frozen=True, slots=True)
class Authorship:
    """An author's ordered contribution and institution relationships."""

    author: AuthorIdentity
    position: int
    institutions: tuple[InstitutionIdentity, ...] = ()
    corresponding: bool = False

    def __post_init__(self) -> None:
        if self.position < 1:
            raise ValueError("Authorship position must be at least 1")


@dataclass(frozen=True, slots=True)
class SourceQuery:
    """A journal-scoped discovery request shared by every source adapter."""

    journal: JournalConfig
    since: date
    until: date
    limit: int | None = None

    def __post_init__(self) -> None:
        if self.since > self.until:
            raise ValueError("Source query start date must not be after end date")
        if self.limit is not None and self.limit < 1:
            raise ValueError("Source query limit must be at least 1")


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """One normalized upstream record before deterministic cross-source merging."""

    source: str
    source_id: str
    title: str
    authorships: tuple[Authorship, ...] = ()
    journal: str | None = None
    issns: tuple[str, ...] = ()
    published_at: date | None = None
    abstract: str | None = None
    identifiers: tuple[ExternalIdentifier, ...] = ()
    url: str | None = None
    item_type: str | None = None
    discovered_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    source_updated_at: datetime | None = None

    def __post_init__(self) -> None:
        source = normalize_identifier(self.source)
        source_id = normalize_identifier(self.source_id)
        title = " ".join(self.title.strip().split())
        if source is None or source_id is None:
            raise ValueError("Source record source and source_id must not be blank")
        if not title:
            raise ValueError("Source record title must not be blank")
        if self.discovered_at.tzinfo is None:
            raise ValueError("Source record discovered_at must include timezone")
        if self.source_updated_at is not None and self.source_updated_at.tzinfo is None:
            raise ValueError("Source record source_updated_at must include timezone")

        issns: list[str] = []
        for value in self.issns:
            normalized = normalize_issn(value)
            if normalized not in issns:
                issns.append(normalized)

        identifiers: list[ExternalIdentifier] = []
        seen_identifiers: set[tuple[str, str]] = set()
        for identifier in self.identifiers:
            key = (identifier.kind, identifier.value)
            if key not in seen_identifiers:
                identifiers.append(identifier)
                seen_identifiers.add(key)

        object.__setattr__(self, "source", source)
        object.__setattr__(self, "source_id", source_id)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "journal", normalize_identifier(self.journal))
        object.__setattr__(self, "issns", tuple(issns))
        object.__setattr__(self, "abstract", normalize_identifier(self.abstract))
        object.__setattr__(self, "identifiers", tuple(identifiers))
        object.__setattr__(self, "url", normalize_identifier(self.url))
        object.__setattr__(self, "item_type", normalize_identifier(self.item_type))

    def identifier(self, kind: str) -> str | None:
        """Return the first identifier of a requested kind."""
        normalized_kind = kind.strip().lower()
        return next(
            (
                identifier.value
                for identifier in self.identifiers
                if identifier.kind == normalized_kind
            ),
            None,
        )

    def to_paper(self) -> Paper:
        """Convert the source record to the legacy canonical paper input."""
        return Paper(
            title=self.title,
            authors=tuple(authorship.author.name for authorship in self.authorships),
            journal=self.journal,
            published_at=self.published_at,
            abstract=self.abstract,
            doi=self.identifier("doi"),
            pmid=self.identifier("pmid"),
            source=self.source,
            source_id=self.source_id,
            url=self.url,
            discovered_at=self.discovered_at,
        )


@dataclass(frozen=True, slots=True)
class FetchPage:
    """One source page plus pagination and observability metadata."""

    records: tuple[SourceRecord, ...] = ()
    next_cursor: str | None = None
    has_more: bool = False
    raw_count: int = 0
    rejected_count: int = 0
    request_id: str | None = None
    source_updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.raw_count < len(self.records):
            raise ValueError("Fetch page raw_count must cover accepted records")
        if self.rejected_count < 0:
            raise ValueError("Fetch page rejected_count must not be negative")
        if self.has_more and not normalize_identifier(self.next_cursor):
            raise ValueError("Fetch page next_cursor is required when has_more")
        if self.source_updated_at is not None and self.source_updated_at.tzinfo is None:
            raise ValueError("Fetch page source_updated_at must include timezone")
        object.__setattr__(self, "next_cursor", normalize_identifier(self.next_cursor))
        object.__setattr__(self, "request_id", normalize_identifier(self.request_id))

    @property
    def accepted_count(self) -> int:
        """Return the number of normalized records in this page."""
        return len(self.records)
