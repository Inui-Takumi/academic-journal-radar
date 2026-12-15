"""Shared interfaces and errors for paper metadata sources."""

from collections.abc import Iterable
from datetime import date
from typing import Protocol, runtime_checkable

from paper_radar.models import JournalConfig, Paper
from paper_radar.source_models import FetchPage, SourceQuery


class SourceError(RuntimeError):
    """Base error for an upstream source with retry classification."""

    retryable = False


class TemporarySourceError(SourceError):
    """A timeout or upstream fault that may succeed when retried."""

    retryable = True


class SourceRateLimitError(TemporarySourceError):
    """An upstream source rejected a request due to rate limiting."""


class SourceAuthenticationError(SourceError):
    """Credentials are missing, invalid, or not authorized."""


class SourceResponseError(SourceError):
    """An upstream response did not satisfy the adapter contract."""


@runtime_checkable
class SourceFetcher(Protocol):
    """Fetch normalized source pages for one explicitly scoped journal."""

    source_name: str

    def fetch_page(
        self,
        query: SourceQuery,
        cursor: str | None = None,
    ) -> FetchPage: ...


class PaperFetcher(Protocol):
    """Fetch normalized papers for a journal and discovery window."""

    def fetch(
        self,
        journal: JournalConfig,
        since: date,
        until: date,
    ) -> Iterable[Paper]: ...
