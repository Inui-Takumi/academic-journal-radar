"""Parallel journal discovery and deterministic cross-source grouping."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import TYPE_CHECKING

from paper_radar.fetchers.base import SourceFetcher
from paper_radar.models import Paper
from paper_radar.source_models import Authorship, SourceQuery, SourceRecord

if TYPE_CHECKING:
    from paper_radar.database import PaperDatabase


@dataclass(frozen=True, slots=True)
class SourceDiscoveryResult:
    """All accepted records or an isolated error from one source."""

    source_name: str
    records: tuple[SourceRecord, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class DiscoverySummary:
    """Parallel source outcomes and deduplicated canonical groups."""

    results: tuple[SourceDiscoveryResult, ...]
    groups: tuple[tuple[SourceRecord, ...], ...]

    @property
    def partial(self) -> bool:
        return any(result.error for result in self.results) and any(
            result.records for result in self.results
        )


@dataclass(frozen=True, slots=True)
class MergedPaper:
    """A canonical paper plus field-level provenance from one source group."""

    paper: Paper
    authorships: tuple[Authorship, ...]
    sources: tuple[str, ...]
    field_sources: dict[str, str]


@dataclass(frozen=True, slots=True)
class PersistenceSummary:
    """Counts produced while persisting deduplicated discovery groups."""

    groups: int
    inserted_papers: int
    inserted_source_records: int


def discover_journal(
    fetchers: tuple[SourceFetcher, ...],
    query: SourceQuery,
) -> DiscoverySummary:
    """Query every source concurrently and isolate adapter failures."""
    if not fetchers:
        return DiscoverySummary((), ())
    outcomes: list[SourceDiscoveryResult] = []
    with ThreadPoolExecutor(max_workers=len(fetchers)) as executor:
        futures = {
            executor.submit(_collect_records, fetcher, query): fetcher
            for fetcher in fetchers
        }
        for future in as_completed(futures):
            fetcher = futures[future]
            try:
                outcomes.append(
                    SourceDiscoveryResult(fetcher.source_name, future.result())
                )
            except Exception as error:  # noqa: BLE001 - source isolation boundary
                outcomes.append(
                    SourceDiscoveryResult(
                        fetcher.source_name,
                        error=str(error) or type(error).__name__,
                    )
                )
    outcomes.sort(key=lambda item: item.source_name)
    records = tuple(record for result in outcomes for record in result.records)
    return DiscoverySummary(tuple(outcomes), group_source_records(records))


def group_source_records(
    records: tuple[SourceRecord, ...],
) -> tuple[tuple[SourceRecord, ...], ...]:
    """Group records by stable identifiers, then a strict bibliographic key."""
    groups: list[list[SourceRecord]] = []
    key_to_group: dict[tuple[str, str], int] = {}
    for record in records:
        keys = _record_keys(record)
        matching = {key_to_group[key] for key in keys if key in key_to_group}
        if matching:
            group_index = min(matching)
            groups[group_index].append(record)
            for other_index in sorted(matching - {group_index}, reverse=True):
                groups[group_index].extend(groups[other_index])
                groups[other_index] = []
                for key, value in tuple(key_to_group.items()):
                    if value == other_index:
                        key_to_group[key] = group_index
        else:
            group_index = len(groups)
            groups.append([record])
        for key in keys:
            key_to_group[key] = group_index
    return tuple(tuple(group) for group in groups if group)


def persist_discovery(
    database: PaperDatabase,
    summary: DiscoverySummary,
) -> PersistenceSummary:
    """Fuse and persist every group while keeping each source record auditable."""
    inserted_papers = 0
    inserted_source_records = 0
    for group in summary.groups:
        merged = fuse_source_group(group)
        inserted_papers += int(database.add_paper(merged.paper))
        for record in group:
            inserted_source_records += int(
                database.save_source_record(record, paper=merged.paper)
            )
    return PersistenceSummary(
        groups=len(summary.groups),
        inserted_papers=inserted_papers,
        inserted_source_records=inserted_source_records,
    )


def fuse_source_group(group: tuple[SourceRecord, ...]) -> MergedPaper:
    """Select complete fields deterministically without discarding provenance."""
    if not group:
        raise ValueError("Source record group must not be empty")
    ranked = sorted(group, key=_record_quality, reverse=True)
    primary = ranked[0]
    authors_record = max(group, key=lambda item: _authorship_quality(item.authorships))
    abstract_record = max(group, key=lambda item: len(item.abstract or ""))
    publication_records = [item for item in group if item.published_at]
    publication_record = (
        min(publication_records, key=lambda item: item.published_at)  # type: ignore[arg-type]
        if publication_records
        else primary
    )
    doi = _first_identifier(group, "doi")
    pmid = _first_identifier(group, "pmid")
    discovered_at = min(item.discovered_at for item in group)
    paper = Paper(
        title=primary.title,
        authors=tuple(
            authorship.author.name for authorship in authors_record.authorships
        ),
        journal=primary.journal,
        published_at=publication_record.published_at,
        abstract=abstract_record.abstract,
        doi=doi,
        pmid=pmid,
        source=primary.source,
        source_id=primary.source_id,
        url=f"https://doi.org/{doi}" if doi else primary.url,
        discovered_at=discovered_at,
    )
    return MergedPaper(
        paper=paper,
        authorships=authors_record.authorships,
        sources=tuple(dict.fromkeys(item.source for item in group)),
        field_sources={
            "title": primary.source,
            "journal": primary.source,
            "authors": authors_record.source,
            "abstract": abstract_record.source,
            "published_at": publication_record.source,
        },
    )


def _collect_records(
    fetcher: SourceFetcher,
    query: SourceQuery,
) -> tuple[SourceRecord, ...]:
    records: list[SourceRecord] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while query.limit is None or len(records) < query.limit:
        page = fetcher.fetch_page(query, cursor)
        remaining = None if query.limit is None else query.limit - len(records)
        records.extend(page.records if remaining is None else page.records[:remaining])
        if not page.has_more:
            break
        if page.next_cursor is None or page.next_cursor in seen_cursors:
            raise ValueError(f"{fetcher.source_name} returned a repeated cursor")
        seen_cursors.add(page.next_cursor)
        cursor = page.next_cursor
    return tuple(records)


def _record_keys(record: SourceRecord) -> tuple[tuple[str, str], ...]:
    keys = [
        (identifier.kind, identifier.value)
        for identifier in record.identifiers
        if identifier.kind in {"doi", "pmid", "pmcid", "arxiv"}
    ]
    if record.authorships and record.published_at:
        title = re.sub(r"\W+", " ", record.title.casefold()).strip()
        author = re.sub(
            r"\W+",
            " ",
            record.authorships[0].author.name.casefold(),
        ).strip()
        keys.append(("bibliographic", f"{title}|{author}|{record.published_at.year}"))
    keys.append((f"source:{record.source}", record.source_id))
    return tuple(keys)


def _record_quality(record: SourceRecord) -> tuple[int, str, str]:
    score = 0
    score += 20 if record.identifier("doi") else 0
    score += 20 if record.abstract else 0
    score += min(len(record.authorships), 10)
    score += 10 if any(item.institutions for item in record.authorships) else 0
    score += 5 if record.published_at else 0
    score += 5 if record.journal else 0
    return score, record.source, record.source_id


def _authorship_quality(authorships: tuple[Authorship, ...]) -> tuple[int, int]:
    return sum(len(item.institutions) for item in authorships), len(authorships)


def _first_identifier(group: tuple[SourceRecord, ...], kind: str) -> str | None:
    return next(
        (value for record in group if (value := record.identifier(kind)) is not None),
        None,
    )
