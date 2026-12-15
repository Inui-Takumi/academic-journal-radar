"""Journal-scoped PubMed E-utilities adapter."""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from paper_radar.fetchers.base import SourceResponseError
from paper_radar.models import normalize_identifier
from paper_radar.source_models import (
    AuthorIdentity,
    Authorship,
    ExternalIdentifier,
    FetchPage,
    InstitutionIdentity,
    SourceQuery,
    SourceRecord,
)

BASE_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
Transport = Callable[[str, Mapping[str, str], float], str]


class PubMedError(SourceResponseError):
    """Raised when PubMed cannot return a usable search or XML response."""


class PubMedFetcher:
    """Search PubMed by ISSN and Entrez date, then fetch structured XML."""

    source_name = "pubmed"

    def __init__(
        self,
        *,
        email: str | None = None,
        api_key: str | None = None,
        retmax: int = 100,
        timeout: float = 20.0,
        transport: Transport | None = None,
    ) -> None:
        if not 1 <= retmax <= 200:
            raise ValueError("PubMed retmax must be between 1 and 200")
        if timeout <= 0:
            raise ValueError("PubMed timeout must be positive")
        self.email = normalize_identifier(email)
        self.api_key = normalize_identifier(api_key)
        self.retmax = retmax
        self.timeout = timeout
        self._transport = transport or _request_text

    def fetch_page(
        self,
        query: SourceQuery,
        cursor: str | None = None,
    ) -> FetchPage:
        retstart = _cursor(cursor)
        retmax = min(self.retmax, query.limit or self.retmax)
        common = {"tool": "paper-radar"}
        if self.email:
            common["email"] = self.email
        if self.api_key:
            common["api_key"] = self.api_key
        search_params = {
            **common,
            "db": "pubmed",
            "term": f'"{query.journal.issn}"[ISSN]',
            "datetype": "edat",
            "mindate": query.since.strftime("%Y/%m/%d"),
            "maxdate": query.until.strftime("%Y/%m/%d"),
            "retmode": "json",
            "retstart": str(retstart),
            "retmax": str(retmax),
            "sort": "pub_date",
        }
        search_text = self._get("esearch.fcgi", search_params)
        try:
            search = json.loads(search_text)
            result = search["esearchresult"]
            ids = result["idlist"]
            count = int(result["count"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise PubMedError("PubMed ESearch response is invalid") from error
        if not isinstance(ids, list) or not all(
            isinstance(value, str) for value in ids
        ):
            raise PubMedError("PubMed ESearch idlist is invalid")

        records: tuple[SourceRecord, ...] = ()
        raw_count = len(ids)
        if ids:
            xml = self._get(
                "efetch.fcgi",
                {
                    **common,
                    "db": "pubmed",
                    "id": ",".join(ids),
                    "retmode": "xml",
                },
            )
            records = _parse_articles(xml, query.journal.issn)
        next_start = retstart + len(ids)
        has_more = next_start < count and bool(ids)
        return FetchPage(
            records=records,
            next_cursor=str(next_start) if has_more else None,
            has_more=has_more,
            raw_count=raw_count,
            rejected_count=raw_count - len(records),
        )

    def _get(self, endpoint: str, params: Mapping[str, str]) -> str:
        return self._transport(
            f"{BASE_URL}/{endpoint}?{urlencode(params)}",
            {"User-Agent": "PaperRadar/2.0"},
            self.timeout,
        )


def _request_text(url: str, headers: Mapping[str, str], timeout: float) -> str:
    try:
        with urlopen(Request(url, headers=dict(headers)), timeout=timeout) as response:
            return response.read().decode("utf-8")
    except (HTTPError, URLError, TimeoutError) as error:
        raise PubMedError(f"PubMed request failed: {error}") from error


def _parse_articles(xml: str, configured_issn: str) -> tuple[SourceRecord, ...]:
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as error:
        raise PubMedError("PubMed EFetch XML is invalid") from error
    records = []
    for article in root.findall(".//PubmedArticle"):
        if record := _record_from_article(article, configured_issn):
            records.append(record)
    return tuple(records)


def _record_from_article(
    article: ElementTree.Element,
    configured_issn: str,
) -> SourceRecord | None:
    pmid = _element_text(article.find(".//MedlineCitation/PMID"))
    title = _element_text(article.find(".//Article/ArticleTitle"))
    if not pmid or not title:
        return None
    identifiers = [ExternalIdentifier("pmid", pmid)]
    for item in article.findall(".//PubmedData/ArticleIdList/ArticleId"):
        kind = item.attrib.get("IdType", "").lower()
        value = _element_text(item)
        if kind in {"doi", "pmc", "pmcid"} and value:
            identifiers.append(
                ExternalIdentifier("pmcid" if kind in {"pmc", "pmcid"} else kind, value)
            )
    abstract_parts = [
        text
        for node in article.findall(".//Article/Abstract/AbstractText")
        if (text := _element_text(node))
    ]
    issn = _element_text(article.find(".//Article/Journal/ISSN"))
    issns = (configured_issn,) if not issn else (configured_issn, issn)
    doi = next((item.value for item in identifiers if item.kind == "doi"), None)
    return SourceRecord(
        source="pubmed",
        source_id=pmid,
        title=title,
        authorships=_authorships(article),
        journal=_element_text(article.find(".//Article/Journal/Title")),
        issns=issns,
        published_at=_publication_date(article),
        abstract=" ".join(abstract_parts) or None,
        identifiers=tuple(identifiers),
        url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
        if not doi
        else f"https://doi.org/{doi}",
        item_type="journal-article",
        discovered_at=datetime.now(UTC),
    )


def _authorships(article: ElementTree.Element) -> tuple[Authorship, ...]:
    result = []
    for position, node in enumerate(article.findall(".//Article/AuthorList/Author"), 1):
        given = _element_text(node.find("ForeName"))
        family = _element_text(node.find("LastName"))
        name = " ".join(value for value in (given, family) if value)
        name = name or _element_text(node.find("CollectiveName"))
        if not name:
            continue
        identifiers = tuple(
            ExternalIdentifier("orcid", value)
            for item in node.findall("Identifier")
            if item.attrib.get("Source", "").upper() == "ORCID"
            if (value := _element_text(item))
        )
        institutions = tuple(
            InstitutionIdentity(value)
            for item in node.findall("AffiliationInfo/Affiliation")
            if (value := _element_text(item))
        )
        result.append(
            Authorship(
                AuthorIdentity(name, given, family, identifiers),
                position,
                institutions,
            )
        )
    return tuple(result)


def _publication_date(article: ElementTree.Element) -> date | None:
    node = article.find(".//Article/ArticleDate")
    if node is None:
        node = article.find(".//Article/Journal/JournalIssue/PubDate")
    if node is None:
        return None
    year = _element_text(node.find("Year"))
    month = _element_text(node.find("Month")) or "1"
    day = _element_text(node.find("Day")) or "1"
    month_names = [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ]
    months = {name: index for index, name in enumerate(month_names, 1)}
    try:
        month_number = months.get(
            month[:3].title(),
            int(month) if month.isdigit() else 1,
        )
        return date(int(year or ""), month_number, int(day))
    except ValueError:
        return None


def _element_text(node: ElementTree.Element | None) -> str | None:
    if node is None:
        return None
    value = " ".join("".join(node.itertext()).split())
    return value or None


def _cursor(value: str | None) -> int:
    try:
        cursor = int(value or "0")
    except ValueError as error:
        raise ValueError("PubMed cursor must be a non-negative integer") from error
    if cursor < 0:
        raise ValueError("PubMed cursor must be a non-negative integer")
    return cursor
