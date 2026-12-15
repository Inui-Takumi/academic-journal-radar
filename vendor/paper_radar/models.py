"""Domain models used by Paper Radar."""

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "http://dx.doi.org/",
    "doi:",
)
ISSN_PATTERN = re.compile(r"^\d{4}-\d{3}[\dX]$")


def normalize_doi(value: str | None) -> str | None:
    """Return a DOI in a consistent form suitable for deduplication."""
    if value is None:
        return None

    normalized = value.strip().lower()
    for prefix in DOI_PREFIXES:
        if normalized.startswith(prefix):
            normalized = normalized.removeprefix(prefix).strip()
            break
    return normalized or None


def normalize_identifier(value: str | None) -> str | None:
    """Strip an optional external identifier and convert blanks to ``None``."""
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def normalize_issn(value: str) -> str:
    """Normalize and validate an ISSN, including its check digit."""
    compact = value.strip().upper().replace("-", "")
    if len(compact) != 8:
        raise ValueError("ISSN must contain eight characters")

    normalized = f"{compact[:4]}-{compact[4:]}"
    if not ISSN_PATTERN.fullmatch(normalized):
        raise ValueError("ISSN must use the format 1234-567X")

    total = sum(
        int(digit) * weight
        for digit, weight in zip(compact[:7], range(8, 1, -1), strict=False)
    )
    remainder = (11 - total % 11) % 11
    expected = "X" if remainder == 10 else str(remainder)
    if compact[-1] != expected:
        raise ValueError("ISSN check digit is invalid")
    return normalized


@dataclass(frozen=True, slots=True)
class JournalConfig:
    """A journal selected for tracking."""

    name: str
    issn: str
    enabled: bool = True

    def __post_init__(self) -> None:
        name = self.name.strip()
        if not name:
            raise ValueError("Journal name must not be blank")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "issn", normalize_issn(self.issn))


def normalize_terms(values: tuple[str, ...]) -> tuple[str, ...]:
    """Normalize, deduplicate, and preserve the order of matching terms."""
    terms: list[str] = []
    seen: set[str] = set()
    for value in values:
        term = " ".join(value.strip().lower().split())
        if term and term not in seen:
            terms.append(term)
            seen.add(term)
    return tuple(terms)


@dataclass(frozen=True, slots=True)
class TopicConfig:
    """An explainable topic-matching configuration."""

    name: str
    keywords: tuple[str, ...]
    synonyms: tuple[str, ...] = ()
    minimum_score: int = 4
    title_weight: int = 3
    abstract_weight: int = 1
    enabled: bool = True
    required_terms: tuple[str, ...] = ()
    excluded_terms: tuple[str, ...] = ()
    synonym_groups: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self) -> None:
        name = self.name.strip()
        keywords = normalize_terms(self.keywords)
        synonyms = normalize_terms(self.synonyms)
        synonyms = tuple(term for term in synonyms if term not in keywords)
        required_terms = normalize_terms(self.required_terms)
        excluded_terms = normalize_terms(self.excluded_terms)
        synonym_groups_list: list[tuple[str, ...]] = []
        grouped_terms: set[str] = set()
        for values in self.synonym_groups:
            group = normalize_terms(values)
            if len(group) < 2:
                raise ValueError("Synonym group must contain at least two terms")
            overlap = grouped_terms.intersection(group)
            if overlap:
                raise ValueError(
                    "Synonym term cannot belong to multiple groups: "
                    + ", ".join(sorted(overlap))
                )
            synonym_groups_list.append(group)
            grouped_terms.update(group)
        synonym_groups = tuple(synonym_groups_list)

        if not name:
            raise ValueError("Topic name must not be blank")
        if not keywords:
            raise ValueError("Topic must have at least one keyword")
        if self.minimum_score < 1:
            raise ValueError("Topic minimum_score must be at least 1")
        if self.title_weight < 1 or self.abstract_weight < 1:
            raise ValueError("Topic weights must be at least 1")

        object.__setattr__(self, "name", name)
        object.__setattr__(self, "keywords", keywords)
        object.__setattr__(self, "synonyms", synonyms)
        object.__setattr__(self, "required_terms", required_terms)
        object.__setattr__(self, "excluded_terms", excluded_terms)
        object.__setattr__(self, "synonym_groups", synonym_groups)

    @property
    def terms(self) -> tuple[str, ...]:
        """Return keywords and synonyms in scoring order."""
        return normalize_terms(
            self.required_terms
            + self.keywords
            + self.synonyms
            + tuple(term for group in self.synonym_groups for term in group)
        )


@dataclass(frozen=True, slots=True)
class PaperMatch:
    """A stored topic decision with enough paper context for reporting."""

    paper_title: str
    topic_name: str
    matched: bool
    score: int
    title_hits: tuple[str, ...] = ()
    abstract_hits: tuple[str, ...] = ()
    excluded_reason: str | None = None
    abstract_missing: bool = False
    normalized_score: float = 0.0
    field_coverage: float = 0.0
    required_hits: tuple[str, ...] = ()
    unmet_required_terms: tuple[str, ...] = ()
    excluded_hits: tuple[str, ...] = ()
    filter_version: str | None = None


@dataclass(frozen=True, slots=True)
class FetchRunRecord:
    """Persisted state of one daily metadata retrieval run."""

    id: int
    status: str
    window_since: date
    window_until: date
    fetched: int = 0
    inserted: int = 0
    duplicates: int = 0
    matched: int = 0
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ReportRecord:
    """Persisted daily or weekly report metadata."""

    id: int
    report_type: str
    period_start: date
    period_end: date
    timezone: str
    status: str
    paper_count: int
    delivery_status: str
    delivery_error: str | None = None


@dataclass(frozen=True, slots=True)
class Paper:
    """A normalized research paper independent of any particular data source."""

    title: str
    authors: tuple[str, ...] = ()
    journal: str | None = None
    published_at: date | None = None
    abstract: str | None = None
    doi: str | None = None
    pmid: str | None = None
    source: str | None = None
    source_id: str | None = None
    url: str | None = None
    discovered_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        """Normalize input and enforce the minimum identity requirements."""
        title = self.title.strip()
        if not title:
            raise ValueError("Paper title must not be blank")

        authors = tuple(author.strip() for author in self.authors if author.strip())
        doi = normalize_doi(self.doi)
        pmid = normalize_identifier(self.pmid)
        source = normalize_identifier(self.source)
        source_id = normalize_identifier(self.source_id)

        if source_id and not source:
            raise ValueError("Paper source is required when source_id is provided")
        if not (doi or pmid or (source and source_id)):
            raise ValueError("Paper must have a DOI, PMID, or source identifier")
        if self.discovered_at.tzinfo is None:
            raise ValueError("Paper discovered_at must include timezone information")

        object.__setattr__(self, "title", title)
        object.__setattr__(self, "authors", authors)
        object.__setattr__(self, "journal", normalize_identifier(self.journal))
        object.__setattr__(self, "abstract", normalize_identifier(self.abstract))
        object.__setattr__(self, "doi", doi)
        object.__setattr__(self, "pmid", pmid)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "source_id", source_id)
        object.__setattr__(self, "url", normalize_identifier(self.url))


@dataclass(frozen=True, slots=True)
class ReportPaper:
    """A paper and its topic evidence as included in a report."""

    paper: Paper
    matches: tuple[PaperMatch, ...]
    summary_title_zh: str | None = None
    summary_takeaway: str | None = None
    summary_abstract_zh: str | None = None
    summary_evidence_level: str | None = None


@dataclass(frozen=True, slots=True)
class WeeklyStats:
    """Structured distributions for one weekly report."""

    journal_counts: tuple[tuple[str, int], ...] = ()
    topic_counts: tuple[tuple[str, int], ...] = ()
    daily_counts: tuple[tuple[date, int], ...] = ()


@dataclass(frozen=True, slots=True)
class DashboardStats:
    """Summary metrics for the Streamlit dashboard."""

    fetched: int = 0
    inserted: int = 0
    matched_papers: int = 0
    sent_reports: int = 0
    journal_counts: tuple[tuple[str, int], ...] = ()
